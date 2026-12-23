"""Synchronous ORM execution bridge for monolith in-process self-calls."""

from __future__ import annotations

import logging

from sqlalchemy import delete, func, select, update


def query_sync(request) -> dict:
    """Execute an internal query synchronously against the shared monolith DB."""
    from ..service.db import get_sync_session_factory
    from ..service.internal_api import InternalRouter
    from ..service.monolith_backend import _model_for

    model = _model_for(request.entity)
    handler = InternalRouter(model, get_sync_session_factory())

    if getattr(request, "aggregate", None):
        return _query_sync_aggregate(request, handler, get_sync_session_factory())

    return _query_sync_rows(request, model, handler, get_sync_session_factory())


def mutate_sync(operation: str, request) -> dict:
    """Execute an internal mutation synchronously against the shared monolith DB."""
    from ..service.db import get_sync_session_factory
    from ..service.internal_api import InternalRouter
    from ..service.monolith_backend import _model_for
    from ..viewsets.base import apply_declarative_mutation_guard

    apply_declarative_mutation_guard(request.entity, operation, request.data)
    model = _model_for(request.entity)
    handler = InternalRouter(model, get_sync_session_factory())

    with get_sync_session_factory()() as session:
        if operation == "create":
            return _mutate_sync_create(request, model, handler, session)
        if operation in ("update", "rewrite"):
            return _mutate_sync_update(operation, request, model, handler, session)
        if operation == "delete":
            return _mutate_sync_delete(request, model, handler, session)
        raise ValueError(f"unknown operation {operation}")


def _publish_event_sync(request_entity: str, operation: str, rows: list) -> None:
    """Publish declared Redis model events synchronously (best-effort)."""
    from ..service.monolith_backend import _EVENTS_MAP

    events = _EVENTS_MAP.get(request_entity)
    if not events or not rows or not events.should_publish(operation):
        return
    try:
        from ..messaging.events import publish_model_event_sync

        for row in rows:
            publish_model_event_sync(events, operation, row)
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).warning(
            "mutate_sync(%s): event publish failed for operation=%s: %s",
            request_entity,
            operation,
            exc,
        )


def _query_sync_aggregate(request, handler, session_factory) -> dict:
    with session_factory() as session:
        group_cols = [(n, handler._resolve_column(n)) for n in (request.group_by or [])]
        select_cols = [col.label(name) for name, col in group_cols]

        agg_outputs = []
        for spec in request.aggregate:
            out_key = spec.output_key
            if spec.fn == "count" and not spec.field:
                expr = func.count().label(out_key)
            else:
                expr = getattr(func, spec.fn)(handler._resolve_column(spec.field)).label(out_key)
            select_cols.append(expr)
            agg_outputs.append((out_key, spec.fn))

        stmt = handler._apply_filters(
            select(*select_cols),
            request.filters,
            include_inactive=getattr(request, "include_inactive", False),
        )
        for _n, col in group_cols:
            stmt = stmt.group_by(col)
        if request.offset:
            stmt = stmt.offset(request.offset)
        if request.limit:
            stmt = stmt.limit(request.limit)

        items = []
        for row in session.execute(stmt).all():
            mapping = row._mapping
            item = {name: mapping[name] for name, _c in group_cols}
            for out_key, fn in agg_outputs:
                val = mapping[out_key]
                item[out_key] = 0 if (val is None and fn == "count") else val
            items.append(item)
        return {
            "items": items,
            "total": len(items),
            "limit": request.limit,
            "offset": request.offset,
        }


def _query_sync_rows(request, model, handler, session_factory) -> dict:
    with session_factory() as session:
        incl = getattr(request, "include_inactive", False)
        stmt = handler._apply_filters(select(model), request.filters, include_inactive=incl)
        count_src = handler._apply_filters(
            select(model.id), request.filters, include_inactive=incl
        )
        total = session.execute(select(func.count()).select_from(count_src.subquery())).scalar() or 0

        for order in request.order:
            col = getattr(model, order.field, None)
            if col is not None:
                stmt = stmt.order_by(col.desc() if order.dir == "desc" else col.asc())
        if request.offset:
            stmt = stmt.offset(request.offset)
        if request.limit:
            stmt = stmt.limit(request.limit)
        rows = session.execute(stmt).scalars().all()
        items = [handler._model_to_dict(r, request.fields) for r in rows]
        return {
            "items": items,
            "total": total,
            "limit": request.limit,
            "offset": request.offset,
        }


def _mutate_sync_create(request, model, handler, session) -> dict:
    data = handler._coerce_data(request.data)
    inst = model(**data)
    session.add(inst)
    session.commit()
    session.refresh(inst)
    fields = request.response or list(request.data.keys()) + ["id"]
    result = {"items": [handler._model_to_dict(inst, fields)], "count": 1}
    _publish_event_sync(request.entity, "create", [inst])
    return result


def _mutate_sync_update(operation: str, request, model, handler, session) -> dict:
    data = handler._coerce_data(request.data)
    stmt = handler._apply_filters_to_update(update(model), request.filters).values(**data)
    res = session.execute(stmt)
    session.commit()
    sel = handler._apply_filters(select(model), request.filters, include_inactive=True)
    rows = session.execute(sel).scalars().all()
    fields = request.response or list(request.data.keys()) + ["id"]
    result = {
        "items": [handler._model_to_dict(r, fields) for r in rows],
        "count": res.rowcount,
    }
    _publish_event_sync(request.entity, operation, list(rows))
    return result


def _mutate_sync_delete(request, model, handler, session) -> dict:
    from ..service.monolith_backend import _EVENTS_MAP

    events = _EVENTS_MAP.get(request.entity)
    snapshots: list[dict] = []
    if events and events.should_publish("delete"):
        sel = handler._apply_filters(select(model), request.filters, include_inactive=True)
        rows = session.execute(sel).scalars().all()
        snapshots = [handler._model_to_dict(r, events.payload_fields) for r in rows]
    stmt = handler._apply_filters_to_delete(delete(model), request.filters)
    res = session.execute(stmt)
    session.commit()
    _publish_event_sync(request.entity, "delete", snapshots)
    return {"items": [], "count": res.rowcount}

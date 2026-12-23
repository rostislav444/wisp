"""
Internal API router for Supergraph services.

Provides generic CRUD endpoints that services can mount:
- POST /internal/query - Query records
- POST /internal/create - Create record
- POST /internal/update - Partial update (PATCH)
- POST /internal/rewrite - Full replace (PUT)
- POST /internal/delete - Delete records

Usage:
    from supergraph.service import create_internal_router

    internal_router = create_internal_router(
        model=Person,
        db_session=get_db,
    )
    app.include_router(internal_router, prefix="/person")
"""

from __future__ import annotations


import logging
from datetime import date, datetime
from typing import Any, Callable, List, Optional, TypeVar, TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select, update, delete, func, inspect, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase

from supergraph.core.query_types import (
    InternalQueryRequest,
    InternalQueryResponse,
    InternalMutationRequest,
    InternalMutationResponse,
    NormalizedFilter,
)
from supergraph.viewsets.base import apply_declarative_mutation_guard, get_viewset_for_entity

if TYPE_CHECKING:  # pragma: no cover
    from supergraph.messaging.events import EventConfig

logger = logging.getLogger(__name__)


ModelT = TypeVar("ModelT", bound=DeclarativeBase)


class InternalRouter:
    """
    Factory for creating internal API routers for SQLAlchemy models.
    """

    def __init__(
        self,
        model: type[ModelT],
        get_session: Callable[[], AsyncSession],
        events: Optional["EventConfig"] = None,
        entity_name: Optional[str] = None,
    ):
        self.model = model
        self.get_session = get_session
        # EventConfig wiring (ADR inventory/004 A2, wave-1-nomenclature):
        # when a ViewSet declares `events`, create/update/rewrite/delete
        # publish a Redis event after successful commit. `events` stays
        # None for the overwhelming majority of models — zero behavior
        # change unless a ViewSet opts in.
        self.events = events
        self.entity_name = entity_name or model.__name__

    async def _publish_event(self, operation: str, rows: list[Any]) -> None:
        """Publish a model event for `operation` if `self.events` opts in.

        Best-effort: any failure (build payload, Redis unreachable, ...) is
        logged as a warning and swallowed — the mutation already committed
        and must not be rolled back or reported as failed because of a
        downstream event-publishing problem. Publishes once per row.

        `rows` are live ORM instances for create/update/rewrite (still
        attached, safe to `getattr` after commit). For delete, `rows` are
        pre-fetched BEFORE the bulk DELETE + commit (see `_handle_delete`)
        so their attributes are still readable at publish time — no post-
        commit refresh is attempted (the row is gone from the DB by then).
        """
        if not self.events or not rows:
            return
        if not self.events.should_publish(operation):
            return
        try:
            import os

            from supergraph.messaging.events import publish_model_event

            # `publish_model_event` → `redis_publish` → `get_redis_client()`,
            # whose global singleton is populated by `init_redis()` — never
            # called on the mutation-handling path (only some read-side
            # caches/RPC helpers touch it). Passing redis_url explicitly
            # here means every call constructs its own RedisClient the
            # first time (cheap; `redis.asyncio.from_url` doesn't connect
            # until first use) instead of depending on unrelated startup
            # code having run first. Default mirrors
            # `create_service_app(redis_url=...)`'s own fallback.
            redis_url = os.getenv("REDIS_URL", "redis://redis:6379")
            for row in rows:
                await publish_model_event(self.events, operation, row, redis_url=redis_url)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "InternalRouter(%s): event publish failed for operation=%s: %s",
                self.entity_name, operation, exc,
            )

    def create_router(self, prefix: str = "") -> APIRouter:
        """Create FastAPI router with all internal endpoints."""
        router = APIRouter(prefix=prefix)

        @router.post("/internal/query")
        async def internal_query(
            request: InternalQueryRequest,
            session: AsyncSession = Depends(self.get_session),
        ) -> InternalQueryResponse:
            return await self._handle_query(request, session)

        @router.post("/internal/create")
        async def internal_create(
            request: InternalMutationRequest,
            session: AsyncSession = Depends(self.get_session),
        ) -> InternalMutationResponse:
            return await self._handle_create(request, session)

        @router.post("/internal/update")
        async def internal_update(
            request: InternalMutationRequest,
            session: AsyncSession = Depends(self.get_session),
        ) -> InternalMutationResponse:
            return await self._handle_update(request, session)

        @router.post("/internal/rewrite")
        async def internal_rewrite(
            request: InternalMutationRequest,
            session: AsyncSession = Depends(self.get_session),
        ) -> InternalMutationResponse:
            return await self._handle_rewrite(request, session)

        @router.post("/internal/delete")
        async def internal_delete(
            request: InternalMutationRequest,
            session: AsyncSession = Depends(self.get_session),
        ) -> InternalMutationResponse:
            return await self._handle_delete(request, session)

        return router

    async def _handle_query(
        self,
        request: InternalQueryRequest,
        session: AsyncSession,
    ) -> InternalQueryResponse:
        """Handle query request."""
        # Aggregation path: collapse rows into sum/count/avg/min/max (+ group_by)
        # in native SQL. Filters (incl. cross-entity) apply identically.
        if request.aggregate:
            return await self._handle_aggregate_query(request, session)

        # Build base query
        stmt = select(self.model)

        # Apply filters (+ ADR platform/015 live-rows-only default)
        stmt = self._apply_filters(
            stmt, request.filters, include_inactive=request.include_inactive
        )

        # Apply order
        for order in request.order:
            column = getattr(self.model, order.field, None)
            if column is not None:
                if order.dir == "desc":
                    stmt = stmt.order_by(column.desc())
                else:
                    stmt = stmt.order_by(column.asc())

        # Count total before pagination
        count_stmt = select(func.count()).select_from(stmt.subquery())
        total_result = await session.execute(count_stmt)
        total = total_result.scalar() or 0

        # Apply pagination
        if request.offset:
            stmt = stmt.offset(request.offset)
        if request.limit:
            stmt = stmt.limit(request.limit)

        # Execute
        result = await session.execute(stmt)
        rows = result.scalars().all()

        # Convert to dicts with requested fields
        items = []
        for row in rows:
            item = self._model_to_dict(row, request.fields)
            items.append(item)

        return InternalQueryResponse(
            items=items,
            total=total,
            limit=request.limit,
            offset=request.offset,
        )

    def _resolve_column(self, name: str):
        """Return a real mapped column by name, or raise 400.

        Guards the aggregate path against arbitrary SQL: only actual model
        columns are addressable (no hybrids/relationships/expressions).
        """
        mapper = inspect(self.model)
        column = mapper.columns.get(name)
        if column is None:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown column '{name}' for {self.model.__name__}",
            )
        return getattr(self.model, name)

    async def _handle_aggregate_query(
        self,
        request: InternalQueryRequest,
        session: AsyncSession,
    ) -> InternalQueryResponse:
        """Handle an aggregate query: func.sum/count/avg/min/max + GROUP BY.

        Builds an aggregate select INSTEAD of select(self.model), reusing the
        exact same filter translation (incl. cross-entity + value coercion) so
        aggregation behaves identically to row fetch under filters.

        Response rows live in `items`: one dict per group with the group_by
        columns plus each aggregate's alias; a single summary row when no
        group_by. Limitations: expand/relations over an aggregate are
        meaningless (the gateway plans them but they have nothing to attach to);
        empty sets yield NULL for sum/avg/min/max and 0 for count.
        """
        # Group-by columns (labelled by their own name so the row mapping is
        # keyed predictably). Unknown names → 400.
        group_cols = [(name, self._resolve_column(name)) for name in request.group_by]
        select_cols = [col.label(name) for name, col in group_cols]

        # Aggregate columns.
        agg_outputs: list[tuple[str, str]] = []  # (output_key, fn)
        for spec in request.aggregate:
            out_key = spec.output_key
            if spec.fn == "count" and not spec.field:
                agg_expr = func.count().label(out_key)
            else:
                if not spec.field:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Aggregate '{spec.fn}' requires a field",
                    )
                column = self._resolve_column(spec.field)
                agg_expr = getattr(func, spec.fn)(column).label(out_key)
            select_cols.append(agg_expr)
            agg_outputs.append((out_key, spec.fn))

        stmt = select(*select_cols)

        # Same filters as the row path (cross-entity + coercion included), and
        # the same ADR platform/015 visibility default — a SUM over a register
        # must count exactly the rows the list would show.
        stmt = self._apply_filters(
            stmt, request.filters, include_inactive=request.include_inactive
        )

        # GROUP BY on the real columns.
        for _name, col in group_cols:
            stmt = stmt.group_by(col)

        # Optional pagination over groups (low priority, but cheap & sensible).
        if request.offset:
            stmt = stmt.offset(request.offset)
        if request.limit:
            stmt = stmt.limit(request.limit)

        result = await session.execute(stmt)
        rows = result.all()

        items: list[dict[str, Any]] = []
        for row in rows:
            mapping = row._mapping
            item: dict[str, Any] = {}
            for name, _col in group_cols:
                item[name] = mapping[name]
            for out_key, fn in agg_outputs:
                value = mapping[out_key]
                # count over an empty set is 0, not NULL; other aggregates stay
                # None (documented) so callers can distinguish "no rows".
                if value is None and fn == "count":
                    value = 0
                item[out_key] = value
            items.append(item)

        return InternalQueryResponse(
            items=items,
            total=len(items),
            limit=request.limit,
            offset=request.offset,
        )

    async def _run_mutation_guard(
        self,
        operation: str,
        request: InternalMutationRequest,
        session: AsyncSession,
    ) -> None:
        """Consult this entity's ViewSet-declared mutation policy (if any)
        before `operation` touches the database. THE choke point for the
        gap this exists to close: every dispatcher that ends up calling
        `_handle_create/_handle_update/_handle_rewrite/_handle_delete` —
        this service's own FastAPI routes (`create_router`,
        `UnifiedInternalRouter`, both used by distributed mode AND by any
        direct HTTP caller of this service), and monolith's
        `monolith_backend.mutate()` (calls these methods in-process) — goes
        through here first. See `supergraph.viewsets.base.ModelViewSet` for
        the two-layer guard contract (declarative attrs + `check_mutation`
        hook) and its docstring banner for why this was needed at all
        (bulk Core UPDATE/DELETE never fires ORM `before_update`/
        `before_delete` events).

        No-op for every entity without a registered ViewSet, and for every
        ViewSet that doesn't declare a guard — i.e. the default, unchanged
        behavior for the ~340 existing bare `ModelViewSet` subclasses.
        """
        apply_declarative_mutation_guard(self.entity_name, operation, request.data)
        viewset_cls = get_viewset_for_entity(self.entity_name)
        if viewset_cls is not None:
            await viewset_cls.check_mutation(operation, request, session, self)

    async def _handle_create(
        self,
        request: InternalMutationRequest,
        session: AsyncSession,
    ) -> InternalMutationResponse:
        """Handle create request."""
        await self._run_mutation_guard("create", request, session)

        # Coerce data types to match model columns
        coerced_data = self._coerce_data(request.data)

        # Create new instance
        instance = self.model(**coerced_data)
        session.add(instance)
        await session.commit()
        await session.refresh(instance)

        # Return created item
        response_fields = request.response or list(request.data.keys()) + ["id"]
        item = self._model_to_dict(instance, response_fields)

        await self._publish_event("create", [instance])

        return InternalMutationResponse(items=[item], count=1)

    async def _handle_update(
        self,
        request: InternalMutationRequest,
        session: AsyncSession,
    ) -> InternalMutationResponse:
        """Handle partial update request (PATCH semantics)."""
        await self._run_mutation_guard("update", request, session)

        if not request.filters:
            raise HTTPException(status_code=400, detail="Filters required for update")

        # Coerce data types
        coerced_data = self._coerce_data(request.data)

        # Build update statement
        stmt = update(self.model)
        stmt = self._apply_filters_to_update(stmt, request.filters)
        stmt = stmt.values(**coerced_data)

        # Execute update
        result = await session.execute(stmt)
        await session.commit()

        # Fetch updated items.
        # 🪤 ADR platform/015: `include_inactive=True` on purpose. This re-read
        # exists to return WHAT WAS JUST WRITTEN; the mutation's own filters
        # already decided the row set. Applying the live-rows default here
        # would make `update {"is_active": false}` come back with an empty
        # `items` — the row would vanish from the response of the very call
        # that deactivated it. Same reasoning in `_handle_rewrite`/`_handle_delete`.
        select_stmt = select(self.model)
        select_stmt = self._apply_filters(
            select_stmt, request.filters, include_inactive=True
        )
        fetch_result = await session.execute(select_stmt)
        rows = fetch_result.scalars().all()

        response_fields = request.response or list(request.data.keys()) + ["id"]
        items = [self._model_to_dict(row, response_fields) for row in rows]

        await self._publish_event("update", list(rows))

        return InternalMutationResponse(items=items, count=result.rowcount)

    async def _handle_rewrite(
        self,
        request: InternalMutationRequest,
        session: AsyncSession,
    ) -> InternalMutationResponse:
        """Handle full replace request (PUT semantics)."""
        await self._run_mutation_guard("rewrite", request, session)

        if not request.filters:
            raise HTTPException(status_code=400, detail="Filters required for rewrite")

        # First fetch existing records. ADR platform/015: a rewrite targets the
        # rows its filters name, alive or not (see `_handle_update`'s note) —
        # otherwise reactivating an archived row would 404.
        select_stmt = select(self.model)
        select_stmt = self._apply_filters(
            select_stmt, request.filters, include_inactive=True
        )
        fetch_result = await session.execute(select_stmt)
        rows = fetch_result.scalars().all()

        if not rows:
            raise HTTPException(status_code=404, detail="No records found to rewrite")

        # Coerce data types
        coerced_data = self._coerce_data(request.data)

        # Update each record with full replacement
        items = []
        for row in rows:
            # Reset all fields to data values
            for key, value in coerced_data.items():
                if hasattr(row, key):
                    setattr(row, key, value)
            items.append(row)

        await session.commit()

        response_fields = request.response or list(request.data.keys()) + ["id"]
        result_items = [self._model_to_dict(row, response_fields) for row in items]

        await self._publish_event("rewrite", items)

        return InternalMutationResponse(items=result_items, count=len(items))

    async def _handle_delete(
        self,
        request: InternalMutationRequest,
        session: AsyncSession,
    ) -> InternalMutationResponse:
        """Handle delete request."""
        await self._run_mutation_guard("delete", request, session)

        if not request.filters:
            raise HTTPException(status_code=400, detail="Filters required for delete")

        # Pre-fetch rows about to be deleted — the bulk DELETE below goes
        # straight to SQL (no ORM instances loaded), so it's the only chance
        # to have model instances to build an event payload from. Only
        # actually fetched when a ViewSet declared `events` for "delete" —
        # skip the extra SELECT for the (default) no-events case.
        #
        # Snapshotted into PLAIN DICTS (not left as ORM instances) because
        # after `session.commit()` below, SQLAlchemy's default
        # expire_on_commit=True marks every attached instance stale; the row
        # is already gone from the DB by then, so any getattr() to build the
        # event payload would issue a SELECT that finds nothing and raises
        # (ObjectDeletedError) instead of quietly falling back. A dict
        # snapshot needs no session/identity map and can't expire.
        snapshots_to_delete: list[dict[str, Any]] = []
        if self.events and self.events.should_publish("delete"):
            # ADR platform/015: snapshot exactly the rows the DELETE below will
            # remove — that statement carries no visibility default, so this
            # read must not either, or the event payload would miss archived rows.
            select_stmt = select(self.model)
            select_stmt = self._apply_filters(
                select_stmt, request.filters, include_inactive=True
            )
            fetch_result = await session.execute(select_stmt)
            rows = fetch_result.scalars().all()
            fields = self.events.payload_fields
            snapshots_to_delete = [self._model_to_dict(row, fields) for row in rows]

        # Build delete statement
        stmt = delete(self.model)
        stmt = self._apply_filters_to_delete(stmt, request.filters)

        # Execute delete
        result = await session.execute(stmt)
        await session.commit()

        await self._publish_event("delete", snapshots_to_delete)

        return InternalMutationResponse(items=[], count=result.rowcount)

    def _coerce_filter_value(self, field: str, value: Any) -> Any:
        """
        Coerce filter value to match the column type.

        Handles string-to-int conversion for integer columns, etc.

        For date/datetime columns: JSON has no native date type, so the
        frontend must send ISO strings. Postgres' asyncpg driver refuses to
        compare a date column to a varchar parameter, so we convert here
        before the SQL builder sees the value.
        """
        if value is None:
            return value

        mapper = inspect(self.model)
        column = mapper.columns.get(field)
        if column is None:
            return value

        col_type = column.type.__class__.__name__.lower()

        # Integer columns - convert str to int
        if col_type in ('integer', 'biginteger', 'smallinteger'):
            if isinstance(value, str):
                try:
                    return int(value)
                except (ValueError, TypeError):
                    return value
            elif isinstance(value, list):
                # For "in" operator
                return [int(v) if isinstance(v, str) and v.isdigit() else v for v in value]

        # Float columns
        elif col_type in ('float', 'numeric', 'decimal'):
            if isinstance(value, str):
                try:
                    return float(value)
                except (ValueError, TypeError):
                    return value

        # String / varchar / text columns — coerce numbers to str so asyncpg
        # doesn't bind $1::INTEGER against a varchar column. Critical for the
        # accounting/billing/catalogue/integrations services where
        # `company_id` is String but frontends often pass the Company.id
        # integer directly.
        elif col_type in ('string', 'varchar', 'text', 'unicode', 'unicodetext'):
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return str(value)
            if isinstance(value, list):
                return [
                    str(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v
                    for v in value
                ]

        # Date columns — accept "YYYY-MM-DD" or full ISO datetime strings
        elif col_type == 'date':
            from datetime import date as _date, datetime as _dt
            if isinstance(value, str):
                try:
                    # Strip optional time part: "2026-04-01T00:00:00" → "2026-04-01"
                    return _date.fromisoformat(value.split("T", 1)[0])
                except (ValueError, TypeError):
                    return value
            if isinstance(value, list):
                return [
                    self._coerce_filter_value(field, v) if isinstance(v, str) else v
                    for v in value
                ]

        # Boolean columns — accept 1/0, "true"/"false", "1"/"0".
        #
        # JSON has a native boolean, but callers legitimately arrive with the
        # other spellings: HTTP query strings are text ("?is_active=true"),
        # and integer 1/0 is what a caller sends after meeting a column that
        # used to be INTEGER. asyncpg refuses both against a bool column
        # ("operator does not exist: boolean = integer") — the exact mirror of
        # the varchar/date mismatches the branches above already absorb.
        #
        # 🪤 Historically this branch did NOT exist: boolean columns fell
        # through untouched, so the mismatch surfaced as HTTP 500 instead of a
        # coercion. Anything unrecognised is still returned AS IS (same
        # fallthrough as before), so no existing query changes meaning — only
        # requests that previously 500'd now resolve.
        elif col_type == 'boolean':
            def _as_bool(v):
                if isinstance(v, bool):
                    return v
                if isinstance(v, int):  # 1/0 — bool is handled above
                    return v != 0
                if isinstance(v, str):
                    low = v.strip().lower()
                    if low in ('true', '1', 't', 'yes'):
                        return True
                    if low in ('false', '0', 'f', 'no'):
                        return False
                return v  # unrecognised — leave untouched

            if isinstance(value, list):
                return [_as_bool(v) for v in value]
            return _as_bool(value)

        # Datetime / timestamp columns — accept ISO strings, also "YYYY-MM-DD"
        elif col_type in ('datetime', 'timestamp'):
            from datetime import datetime as _dt
            if isinstance(value, str):
                try:
                    return _dt.fromisoformat(value)
                except (ValueError, TypeError):
                    pass
                try:
                    # "YYYY-MM-DD" — interpret as midnight
                    return _dt.fromisoformat(value + "T00:00:00")
                except (ValueError, TypeError):
                    return value
            if isinstance(value, list):
                return [
                    self._coerce_filter_value(field, v) if isinstance(v, str) else v
                    for v in value
                ]

        return value

    def _active_default_clause(
        self, filters: list[NormalizedFilter], include_inactive: bool
    ):
        """ADR platform/015 — the implicit `is_active IS NOT FALSE` clause, or
        None when it must not apply.

        THE single place the default is decided, deliberately at the lowest
        layer (`_apply_filters`, below) rather than in the gateway: every read
        path lands here — the gateway's planned steps (root, `expand`,
        `inline`, relation and provider hops), another service calling
        `/internal/query` directly, monolith's in-process `query()` and its
        sync twin `query_sync()`, and the aggregate path. One implementation,
        no layer that can forget it.

        Three ways the clause is skipped:
          1. `include_inactive=True` — the caller's explicit query-block switch.
          2. The caller named `is_active` in filters themselves (rule 2,
             "explicit beats implicit"). Re-checked HERE and not only in the
             validator, because a service calling `/internal/query` directly
             never passes through the validator at all.
          3. The model has no `is_active` column — nothing to filter on.

        `IS NOT FALSE`, not `= TRUE`: the column is nullable on nearly every
        table and historical NULL means "alive". `= TRUE` would silently hide
        every pre-backfill row.
        """
        if include_inactive:
            return None
        if any(f.field == "is_active" for f in filters):
            return None
        column = getattr(self.model, "is_active", None)
        if column is None:
            return None
        # Guard against a same-named hybrid/relationship: only a real mapped
        # column may be pushed into SQL.
        try:
            if inspect(self.model).columns.get("is_active") is None:
                return None
        except Exception:  # noqa: BLE001 — unmapped/odd model: skip the default
            return None
        return column.isnot(False)

    def _apply_filters(
        self,
        stmt,
        filters: list[NormalizedFilter],
        include_inactive: bool = False,
    ):
        """Apply filters to select statement.

        ADR platform/015: also applies the implicit live-rows-only clause
        unless the caller opted out — see `_active_default_clause`.
        """
        active_clause = self._active_default_clause(filters, include_inactive)
        if active_clause is not None:
            stmt = stmt.where(active_clause)

        for f in filters:
            column = getattr(self.model, f.field, None)
            if column is None:
                # Try cross-entity filter: field format "relation__target_field"
                if "__" in f.field:
                    stmt = self._apply_cross_entity_filter(stmt, f)
                continue

            # Coerce value to match column type
            value = self._coerce_filter_value(f.field, f.value)

            if f.op == "eq":
                stmt = stmt.where(column == value)
            elif f.op == "in":
                stmt = stmt.where(column.in_(value))
            elif f.op == "gte":
                stmt = stmt.where(column >= value)
            elif f.op == "lte":
                stmt = stmt.where(column <= value)
            elif f.op == "gt":
                stmt = stmt.where(column > value)
            elif f.op == "lt":
                stmt = stmt.where(column < value)
            elif f.op == "icontains":
                stmt = stmt.where(column.ilike(f"%{value}%"))
            elif f.op == "isnull":
                if value:
                    stmt = stmt.where(column.is_(None))
                else:
                    stmt = stmt.where(column.isnot(None))
            elif f.op == "or_null":
                # ADR platform/014: `field = value OR field IS NULL` — the
                # tenancy slice "system rows (company_id IS NULL) + my own
                # company's rows" in ONE ordered, paginated result. Value goes
                # through the same coercion as `eq` (already applied above).
                stmt = stmt.where(or_(column == value, column.is_(None)))
            elif f.op in ("contains", "has"):
                # PostgreSQL JSONB: column @> '[value]'::jsonb
                # Used for: ancestors_path @> '[5]' (checks if 5 is in the JSONB array)
                import json as _json
                from sqlalchemy import literal_column
                if f.op == "contains" and isinstance(value, (list, tuple)):
                    json_val = value
                else:
                    json_val = [value]
                json_str = _json.dumps(json_val)
                stmt = stmt.where(column.op('@>')(literal_column(f"'{json_str}'::jsonb")))

        return stmt

    def _apply_cross_entity_filter(self, stmt, f: NormalizedFilter):
        """
        Handle cross-entity filter like company_items__assortment=true.

        Generates SQL like:
            WHERE id IN (SELECT company_category_id FROM company_items WHERE assortment = true)

        Uses SQLAlchemy relationship introspection to find the related model
        and the FK column linking it back to the current model.
        """
        parts = f.field.split("__")
        if len(parts) < 2:
            return stmt

        relation_name = parts[0]
        target_field_name = "__".join(parts[1:])  # support nested like "ancestors_path"

        # Inspect the model for relationships
        from sqlalchemy import inspect as sa_inspect
        try:
            mapper = sa_inspect(self.model)
        except Exception:
            return stmt

        # Look for relationship by name
        relationship_prop = None
        for rel in mapper.relationships:
            if rel.key == relation_name:
                relationship_prop = rel
                break

        if not relationship_prop:
            return stmt

        target_model = relationship_prop.mapper.class_
        target_column = getattr(target_model, target_field_name, None)
        if target_column is None:
            return stmt

        # Determine local and remote columns from the relationship join condition
        # For a one-to-many (parent has many children), local_columns are on parent side,
        # remote_side are on child side (the FK column in the child table)
        local_cols = list(relationship_prop.local_columns)
        remote_cols = list(relationship_prop.remote_side)

        if not local_cols or not remote_cols:
            return stmt

        local_col = local_cols[0]
        remote_col = remote_cols[0]

        # Build subquery: SELECT <remote_col> FROM <target_table> WHERE <target_field> <op> <value>
        subq = select(remote_col)

        # Apply the filter condition on the target field
        value = f.value

        if f.op == "eq":
            subq = subq.where(target_column == value)
        elif f.op == "in":
            subq = subq.where(target_column.in_(value))
        elif f.op == "icontains":
            subq = subq.where(target_column.ilike(f"%{value}%"))
        elif f.op in ("contains", "has"):
            import json as _json
            from sqlalchemy import literal_column
            if f.op == "contains" and isinstance(value, (list, tuple)):
                json_val = value
            else:
                json_val = [value]
            json_str = _json.dumps(json_val)
            subq = subq.where(target_column.op('@>')(literal_column(f"'{json_str}'::jsonb")))
        elif f.op == "gte":
            subq = subq.where(target_column >= value)
        elif f.op == "lte":
            subq = subq.where(target_column <= value)
        elif f.op == "gt":
            subq = subq.where(target_column > value)
        elif f.op == "lt":
            subq = subq.where(target_column < value)
        elif f.op == "isnull":
            if value:
                subq = subq.where(target_column.is_(None))
            else:
                subq = subq.where(target_column.isnot(None))
        elif f.op == "or_null":
            # ADR platform/014, same semantics as on a local column.
            subq = subq.where(or_(target_column == value, target_column.is_(None)))
        else:
            return stmt

        stmt = stmt.where(local_col.in_(subq))
        return stmt

    def _apply_filters_to_update(self, stmt, filters: list[NormalizedFilter]):
        """Apply filters to update statement."""
        for f in filters:
            column = getattr(self.model, f.field, None)
            if column is None:
                continue

            # Coerce value to match column type
            value = self._coerce_filter_value(f.field, f.value)

            if f.op == "eq":
                stmt = stmt.where(column == value)
            elif f.op == "in":
                stmt = stmt.where(column.in_(value))

        return stmt

    def _apply_filters_to_delete(self, stmt, filters: list[NormalizedFilter]):
        """Apply filters to delete statement."""
        for f in filters:
            column = getattr(self.model, f.field, None)
            if column is None:
                continue

            # Coerce value to match column type
            value = self._coerce_filter_value(f.field, f.value)

            if f.op == "eq":
                stmt = stmt.where(column == value)
            elif f.op == "in":
                stmt = stmt.where(column.in_(value))

        return stmt

    def _model_to_dict(self, instance: ModelT, fields: Optional[List[str]]) -> dict[str, Any]:
        """Convert model instance to dict with selected fields."""
        result = {}
        if fields:
            for field in fields:
                if hasattr(instance, field):
                    result[field] = getattr(instance, field)
        else:
            # Return all columns
            for column in instance.__table__.columns:
                result[column.name] = getattr(instance, column.name)
        return result

    def _coerce_data(self, data: dict[str, Any]) -> dict[str, Any]:
        """
        Coerce data values to match model column types.

        Handles:
        - int -> str for String columns
        - str -> date for Date columns (YYYY-MM-DD format)
        - str -> datetime for DateTime columns
        """
        if not data:
            return data

        mapper = inspect(self.model)
        coerced = {}

        for key, value in data.items():
            if value is None:
                coerced[key] = value
                continue

            # Find the column
            column = mapper.columns.get(key)
            if column is None:
                coerced[key] = value
                continue

            col_type = column.type.__class__.__name__.lower()

            # String columns - convert int/float to str
            if col_type in ('string', 'text', 'varchar'):
                if isinstance(value, (int, float)):
                    coerced[key] = str(value)
                else:
                    coerced[key] = value

            # Date columns - parse string to date
            elif col_type == 'date':
                if isinstance(value, str):
                    try:
                        # Try YYYY-MM-DD format
                        coerced[key] = datetime.strptime(value[:10], '%Y-%m-%d').date()
                    except ValueError:
                        # Try other formats or use today as fallback
                        coerced[key] = date.today()
                elif isinstance(value, date):
                    coerced[key] = value
                else:
                    coerced[key] = value

            # DateTime columns - parse string to datetime
            elif col_type in ('datetime', 'timestamp'):
                if isinstance(value, str):
                    try:
                        coerced[key] = datetime.fromisoformat(value.replace('Z', '+00:00'))
                    except ValueError:
                        coerced[key] = datetime.now()
                elif isinstance(value, datetime):
                    coerced[key] = value
                else:
                    coerced[key] = value

            # Time columns — parse "HH:MM" / "HH:MM:SS" string into time.
            elif col_type == 'time':
                from datetime import time as _time
                if isinstance(value, str):
                    parts = value.split(':')
                    try:
                        hh = int(parts[0])
                        mm = int(parts[1]) if len(parts) > 1 else 0
                        ss = int(parts[2]) if len(parts) > 2 else 0
                        coerced[key] = _time(hh, mm, ss)
                    except (ValueError, IndexError):
                        coerced[key] = value
                else:
                    coerced[key] = value

            # Integer columns - convert str to int
            elif col_type in ('integer', 'biginteger', 'smallinteger'):
                if isinstance(value, str) and value.isdigit():
                    coerced[key] = int(value)
                else:
                    coerced[key] = value

            else:
                coerced[key] = value

        return coerced


def create_internal_router(
    model: type[ModelT],
    get_session: Callable[[], AsyncSession],
    prefix: str = "",
) -> APIRouter:
    """
    Create an internal API router for a model.

    Args:
        model: SQLAlchemy model class
        get_session: Dependency that returns AsyncSession
        prefix: URL prefix for routes

    Returns:
        FastAPI router with internal CRUD endpoints
    """
    factory = InternalRouter(model, get_session)
    return factory.create_router(prefix)


class UnifiedInternalRouter:
    """
    Creates unified /internal/* endpoints that handle multiple entities.

    Usage:
        from supergraph.service import create_unified_internal_router

        router = create_unified_internal_router(
            entity_map={"Person": Person, "Contact": Contact},
            get_session=get_session,
        )
        app.include_router(router)
    """

    def __init__(
        self,
        entity_map: dict[str, type[ModelT]],
        get_session: Callable[[], AsyncSession],
        events_map: Optional[dict[str, "EventConfig"]] = None,
    ):
        self.entity_map = entity_map
        self.get_session = get_session
        # entity_name -> EventConfig (ADR inventory/004 A2). Only entities
        # whose ViewSet declared `events=` appear here; absent = None passed
        # to InternalRouter = no publish, same as today.
        self.events_map = events_map or {}

    def _get_model(self, entity_name: str) -> type[ModelT]:
        """Get model by entity name."""
        if entity_name not in self.entity_map:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown entity: {entity_name}. Available: {list(self.entity_map.keys())}"
            )
        return self.entity_map[entity_name]

    def _make_handler(self, entity_name: str) -> "InternalRouter":
        model = self._get_model(entity_name)
        return InternalRouter(
            model, self.get_session,
            events=self.events_map.get(entity_name),
            entity_name=entity_name,
        )

    def create_router(self) -> APIRouter:
        """Create FastAPI router with unified internal endpoints."""
        router = APIRouter()

        @router.post("/internal/query", response_model=InternalQueryResponse)
        async def internal_query(
            request: InternalQueryRequest,
            session: AsyncSession = Depends(self.get_session),
        ) -> InternalQueryResponse:
            # Determine model from entity field or use first available
            entity = request.entity
            if not entity:
                entity = list(self.entity_map.keys())[0]
            handler = self._make_handler(entity)
            return await handler._handle_query(request, session)

        @router.post("/internal/create", response_model=InternalMutationResponse)
        async def internal_create(
            request: InternalMutationRequest,
            session: AsyncSession = Depends(self.get_session),
        ) -> InternalMutationResponse:
            handler = self._make_handler(request.entity)
            return await handler._handle_create(request, session)

        @router.post("/internal/update", response_model=InternalMutationResponse)
        async def internal_update(
            request: InternalMutationRequest,
            session: AsyncSession = Depends(self.get_session),
        ) -> InternalMutationResponse:
            handler = self._make_handler(request.entity)
            return await handler._handle_update(request, session)

        @router.post("/internal/rewrite", response_model=InternalMutationResponse)
        async def internal_rewrite(
            request: InternalMutationRequest,
            session: AsyncSession = Depends(self.get_session),
        ) -> InternalMutationResponse:
            handler = self._make_handler(request.entity)
            return await handler._handle_rewrite(request, session)

        @router.post("/internal/delete", response_model=InternalMutationResponse)
        async def internal_delete(
            request: InternalMutationRequest,
            session: AsyncSession = Depends(self.get_session),
        ) -> InternalMutationResponse:
            handler = self._make_handler(request.entity)
            return await handler._handle_delete(request, session)

        return router


def create_unified_internal_router(
    entity_map: dict[str, type[ModelT]],
    get_session: Callable[[], AsyncSession],
    events_map: Optional[dict[str, "EventConfig"]] = None,
) -> APIRouter:
    """
    Create a unified internal API router for multiple entities.

    This creates /internal/* endpoints at the root level that handle
    all entities specified in entity_map based on the 'entity' field
    in the request body.

    Args:
        entity_map: Dict mapping entity names to SQLAlchemy models
        get_session: Dependency that returns AsyncSession
        events_map: Optional dict mapping entity name -> EventConfig, for
            ViewSets that declare `events=` (ADR inventory/004 A2). Entities
            absent from this map behave exactly as before (no publish).

    Returns:
        FastAPI router with unified internal CRUD endpoints

    Example:
        router = create_unified_internal_router(
            entity_map={"Person": Person, "Contact": Contact},
            get_session=get_session,
        )
        app.include_router(router)
    """
    factory = UnifiedInternalRouter(entity_map, get_session, events_map=events_map)
    return factory.create_router()

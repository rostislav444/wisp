"""Перенаправлення self-HTTP викликів (`GATEWAY_URL/...`) на in-process ASGI.

Код сервісів місцями звертається до gateway СИНХРОННО через `urllib.request`
(cross-service запис/читання: country_pack_loader, accrual_engine, gateway_client
у ~16 місцях). У distributed це реальний HTTP до окремого gateway-процесу. У
monolith gateway — це САМ процес, тому синхронний self-HTTP у зайнятому event-loop
(усередині `session.run_sync`-greenlet) призводить до дедлоку.

Рішення: monkey-patch `urllib.request.urlopen` у monolith. Запити на gateway
розпадаються на ДВІ гілки з РІЗНИМИ механізмами — і причина відмінності важлива:

- **`/query`** (JsonQL CRUD): виконується СИНХРОННО напряму через
  `monolith_backend` — прямий виклик sync-ORM у ЦЬОМУ ЖЕ потоці, без event-loop
  і без HTTP. Це можливо, бо `_handle_self_query` не потребує async: asyncpg тут
  не задіяний, працює звичайний psycopg2/sync-сесія.

- **`/workflow/{service}/{name}` і `/actions/{service}/{name}`**
  (`gateway_client.gateway_action`, використовується в applications/projects/
  logistics): сам workflow всередині — async ASGI-застосунок на asyncpg, а
  asyncpg-з'єднання НЕ можна передавати між event loop'ами. Прямий синхронний
  виклик тут неможливий і звичайний urlopen (реальний HTTP на себе) 🪤
  ДЕДЛОКИТЬ — ми вже всередині `session.run_sync`-greenlet, який виконується
  на потоці ГОЛОВНОГО event loop'а; синхронний HTTP-запит блокує цей потік,
  а обслужити вкладений запит нема кому (луп зайнятий сам собою) →
  гарантований `TimeoutError` через 60с. Вихід — «greenlet-міст»:
  `sqlalchemy.util.await_only` дозволяє await'ити корутину на ЖИВОМУ
  головному лупі (greenlet ЛИШЕ уступає керування, а не блокує потік) —
  вкладений запит виконується як звичайна задача цього ж лупа, ASGI-виклик
  йде через `httpx.ASGITransport` на gateway-app з реєстру `monolith`, а
  asyncpg у workflow лишається на СВОЄМУ лупі (обмеження не порушено, бо
  межі loop'ів не перетинаються — перетинається лише потік виконання
  greenlet'а). Якщо ми НЕ в greenlet'і (manage-команди, exec-скрипти, звичайні
  тести) — `await_only` кине `MissingGreenlet`, і виклик падає назад на
  реальний `_orig_urlopen` (це безпечно, бо поза greenlet'ом немає event loop'а
  для блокування).
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import threading
import urllib.error
import urllib.request
from urllib.parse import urlparse, parse_qsl

from sqlalchemy.exc import MissingGreenlet

_installed = False
_orig_urlopen = None

# Фолбек на реальний HTTP безпечний рівно у двох випадках: (а) ми не в
# greenlet'і — `await_only` кидає `MissingGreenlet`; (б) gateway-app ще не
# зареєстрований у `monolith` — кидаємо `LookupError` самі (див. нижче).
_GREENLET_BRIDGE_FALLBACK_EXC = (MissingGreenlet, LookupError)


def _json_default(o):
    """Decimal/date → JSON (ORM-суми приходять як Decimal)."""
    from decimal import Decimal
    if isinstance(o, Decimal):
        return float(o)
    if hasattr(o, "isoformat"):
        return o.isoformat()
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


_MUT_KEYS = {"create", "update", "rewrite", "delete", "PATCH", "PUT"}

# `^/(workflow|actions)/{service}/{name}` — обидва аліаси одного роута
# (supergraph/api/router.py: `@router.post("/actions/...")` +
# `@router.post("/workflow/...")`), обидва треба перехопити.
_WORKFLOW_PATH_RE = re.compile(r"^/(?:workflow|actions)/[^/]+/[^/]+/?$")


async def _handle_self_workflow(
    gw_app, method: str, path: str, query: str, body: bytes, headers: dict,
    timeout: float | None,
):
    """Виконати self-виклик `/workflow|/actions/{service}/{name}` через ASGI.

    Викликається з greenlet'а через `await_only` (див. модульний докстринг).
    Прецедент ASGITransport-виклику на gateway-app — `_subpath_proxy` у
    `monolith_main.py`.
    """
    import httpx

    params = parse_qsl(query, keep_blank_values=True)
    fwd_headers = {"content-type": headers.get("Content-Type") or headers.get(
        "content-type") or "application/json"}

    # 🔑 Протаскиваем операцию во ВЛОЖЕННЫЙ вызов (ADR platform/009). Без этого
    #    каждый внутренний вызов открывает СВОЮ операцию, и цепочка одного
    #    действия пользователя рассыпается: продажа через POS давала шесть
    #    независимых «отменяемых» кусков вместо одного. Патчим здесь, а не в
    #    десяти gateway_client.py — это единственная точка, через которую в
    #    монолите проходят все внутренние вызовы.
    try:
        from shared.operations.context import OPERATION_HEADER, current_operation
        _op = current_operation()
        if _op is not None:
            fwd_headers[OPERATION_HEADER] = str(_op.uuid)
    except Exception:
        pass
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gw_app),
        base_url="http://gw",
        timeout=timeout or 60,
    ) as client:
        return await client.request(
            method, path, params=params, content=body, headers=fwd_headers,
        )


def _norm_order(raw: list) -> list:
    """["-created_at", "id"] → [NormalizedOrder(field=…, dir=…)] — як у валідаторі."""
    from ..core.query_types import NormalizedOrder
    out = []
    for item in raw:
        s = str(item)
        if s.startswith("-"):
            out.append(NormalizedOrder(field=s[1:], dir="desc"))
        else:
            out.append(NormalizedOrder(field=s.lstrip("+"), dir="asc"))
    return out


def _norm_filters(filters: dict):
    """dict filters → list[NormalizedFilter] (той самий формат, що internal)."""
    from ..core.query_types import NormalizedFilter

    out = []
    for key, value in (filters or {}).items():
        if "__" in key:
            field, op = key.rsplit("__", 1)
        else:
            field, op = key, "eq"
        out.append(NormalizedFilter(field=field, op=op, value=value))
    return out


def _handle_self_query(gw_request: dict) -> dict:
    """Виконати gateway /query СИНХРОННО через direct sync-backend (monolith).

    Формати:
      query:     {Entity: {fields, filters, limit, offset, order}}
      mutation:  {create|update|rewrite|delete|PATCH|PUT: {Entity: {filters, data}}}
    Повертає gateway-подібний dict: {"data": ...} або {"mutations": [...]}.
    """
    # 🪤 Імпорти лишаються ЛІНИВИМИ (канон monolith-listener): модуль
    # підтягується під час install() у monolith_main, до складання реєстрів.
    from ..core.query_types import (
        AggregateSpec, InternalMutationRequest, InternalQueryRequest,
        NormalizedOrder, PaginationInfo,
    )
    from . import monolith_backend

    # mutation?
    mut_key = next((k for k in gw_request if k in _MUT_KEYS), None)
    if mut_key is not None:
        op = {"PATCH": "update", "PUT": "rewrite"}.get(mut_key, mut_key)
        body = gw_request[mut_key]
        entity = next(iter(body))
        spec = body[entity]
        req = InternalMutationRequest(
            entity=entity,
            operation=op,
            data=spec.get("data") or {},
            filters=_norm_filters(spec.get("filters") or {}),
            response=spec.get("response"),
        )
        res = monolith_backend.mutate_sync(op, req)
        return {"mutations": [{
            "entity": entity, "operation": op, "success": True,
            "data": (res["items"][0] if res["items"] else None) if op == "create" else res["items"],
            "count": res["count"], "error": None,
        }]}

    # query: перший ключ = entity
    entity = next(iter(gw_request))
    spec = gw_request[entity]
    # 🔴 `order`, `aggregate` і `group_by` тут були ЗАХАРДКОЖЕНІ ПОРОЖНІМИ, і це
    # найгірший вид дефекту: можливість оголошена, працює по HTTP, і МОВЧКИ зникає на
    # цьому шляху. Ніякої помилки — просто інша відповідь.
    #
    #   aggregate/group_by  сервіс просить `sum(...) GROUP BY pa_id`, отримує сирі
    #                       рядки з одним полем `id` (бо `fields` теж дефолтився в
    #                       ["id"]). Шахматка через це тягнула ВСІ 53 450 інвойсів
    #                       замість 2 104 сум — 10-12 секунд на сторінку.
    #
    #   order               🪤 ще гірше. `OFFSET` без `ORDER BY` — НЕВИЗНАЧЕНИЙ у SQL:
    #                       сторінка 2 може повернути рядки сторінки 1 і НІКОЛИ не
    #                       повернути інші. Саме на цьому ADR-049 втратив 102 квартири
    #                       з 2 203, і кожен пагінований читач у репо старанно передає
    #                       `"order": ["id"]` — а моноліт його ВИКИДАВ. Те, що дані досі
    #                       сходились, — везіння Postgres, не коректність.
    #
    # 🪤 `_norm_order` дублює логіку валідатора БЕЗ перевірки sortable: тут схеми
    # сутності немає. Це не послаблення — гейтвей уже провалідував би такий запит; сюди
    # приходить внутрішній виклик сервісу, що знає свої поля.
    req = InternalQueryRequest(
        entity=entity,
        filters=_norm_filters(spec.get("filters") or {}),
        fields=spec.get("fields") or ["id"],
        # Той самий алиас-канон, що й у request_parser.EntityQuery.from_dict:
        # `order` вигравати, `ordering` — легасі-фолбек з codegen-типів.
        order=_norm_order(spec.get("order") or spec.get("ordering") or []),
        limit=spec.get("limit"),
        offset=spec.get("offset", 0),
        aggregate=[AggregateSpec(**a) for a in (spec.get("aggregate") or [])],
        group_by=list(spec.get("group_by") or []),
        # ADR platform/015 — same query-block option as over HTTP. Forwarding it
        # here matters for the same reason `order`/`aggregate` did above: a
        # capability that works on one path and silently vanishes on another is
        # the worst kind of defect. A service self-call that needs dead rows
        # (dedup, restore, audit) writes `"include_inactive": true` and gets it.
        include_inactive=bool(spec.get("include_inactive", False)),
    )
    res = monolith_backend.query_sync(req)
    items = res["items"]
    # 🔴 ОДНА форма конверта, ЗАВЖДИ — байт-в-байт як `assembler.build_response`
    # (`{"data": {"items": [...], "pagination": {...}}}`). Тут ДО W144 стояв
    # unwrap: одиночний фільтр по `id` віддавав ГОЛИЙ обʼєкт (`{"data": {...row}}`
    # або `{"data": null}`). Це була копія гейтвейного `is_single`, який
    # e9dca3ada (ADR platform/014) ВИДАЛИВ із гейтвею — а тут забув, і self-call
    # лишився єдиним місцем у системі з другою формою.
    #
    # 🪤 Чому це найгірший клас дефекту: споживач, писаний під гейтвей
    # (`res["data"]["items"]`), на self-call отримував `.get("items")` від рядка
    # → `None`, БЕЗ жодної помилки. Саме так `find_personal_account_by_number`
    # (billing/gateway_client.py) мовчки не знаходив лицьовий, і `import_readings`
    # не зіставляв рядок файлу з реально існуючим рахунком (W143).
    #
    # ⛔ Прапорця на дві форми тут НЕ буде: два транспортні контракти під одним
    # URL — це і є та сама діра. Хто читав голий обʼєкт — писаний під аномалію
    # і виправлений разом із цією правкою (перелік у §141 maturity-recount).
    #
    # 🪤 `pagination` тут теж був НЕПОВНИЙ — лише `total`, без
    # `limit`/`offset`/`has_next`. Це друга половина того самого розходження, і
    # знайшов її САМЕ побайтовий assert контрактного тесту (окремі `["items"]`
    # його б пропустили). Пагінований читач на self-call не мав чим спитати «а
    # далі ще є?» — і або обривав вибірку на першій сторінці, або крутив зайвий
    # запит. Будуємо через ТУ САМУ `PaginationInfo`, що й `assembler.assemble`,
    # і за тією ж формулою `has_next`, що `assembler._has_next`: копія моделі
    # руками розійшлася б знову при наступній зміні гейтвею.
    total = res["total"]
    limit = req.limit
    offset = req.offset or 0
    pagination = PaginationInfo(
        total=total,
        limit=limit,
        offset=offset,
        has_next=(False if limit is None else total > offset + len(items)),
    )
    return {"data": {"items": items, "pagination": pagination.model_dump()}}


class _FakeResponse(io.BytesIO):
    """Мінімальний urllib-подібний response (read/status/headers/getcode)."""

    def __init__(self, status: int, content: bytes, headers: dict):
        super().__init__(content)
        self.status = status
        self.code = status
        self._headers = headers

    def getcode(self):
        return self.status

    def info(self):
        import email.message

        m = email.message.Message()
        for k, v in self._headers.items():
            m[k] = v
        return m

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def install(gateway_url: str) -> None:
    """Поставити patch. gateway_url — базовий URL, який у коді сервісів веде на
    gateway (напр. http://localhost:8000). Запити на цей host ідуть in-process."""
    global _installed, _orig_urlopen
    if _installed:
        return

    from . import monolith

    gw_host = urlparse(gateway_url).netloc or gateway_url
    _orig_urlopen = urllib.request.urlopen

    def patched_urlopen(url, data=None, timeout=None, **kwargs):
        # 🔑 Операция (ADR platform/009) проставляется В САМ Request, до развилки
        #    путей. Greenlet-мост читает `headers`, а fallback уходит РЕАЛЬНЫМ
        #    HTTP с исходным Request — и если пометить только первый, вложенный
        #    вызов при `MissingGreenlet` открывал бы свою операцию, разрывая
        #    цепочку. Именно так продажа через POS давала шесть операций вместо
        #    одной.
        try:
            from shared.operations.context import OPERATION_HEADER, current_operation
            _op = current_operation()
            if _op is not None and isinstance(url, urllib.request.Request):
                if not url.has_header(OPERATION_HEADER.capitalize()):
                    url.add_header(OPERATION_HEADER, str(_op.uuid))
        except Exception:
            pass

        # url може бути str або urllib.request.Request
        if isinstance(url, urllib.request.Request):
            full = url.full_url
            method = url.get_method()
            headers = dict(url.header_items())
            body = url.data if data is None else data
        else:
            full = url
            method = "POST" if data is not None else "GET"
            headers = {}
            body = data

        parsed = urlparse(full)
        target_host = parsed.netloc

        # Чи це виклик на gateway (self)? Порівнюємо host[:port] або лише host.
        is_self = target_host == gw_host or target_host.split(":")[0] == gw_host.split(":")[0]

        if is_self and monolith.is_monolith() and parsed.path.rstrip("/").endswith("/query"):
            # self-виклик gateway /query із sync-greenlet → виконуємо СИНХРОННО
            # через direct sync-backend (asyncpg не можна між loop'ами).
            payload = body.decode() if isinstance(body, (bytes, bytearray)) else (body or "{}")
            out = _handle_self_query(json.loads(payload))
            # Decimal-safe: результати ORM несуть Decimal (суми) — стандартний
            # json.dumps падає. Конвертуємо Decimal→float (як робить gateway).
            content = json.dumps(out, default=_json_default).encode()
            return _FakeResponse(200, content, {"content-type": "application/json"})

        if is_self and monolith.is_monolith() and _WORKFLOW_PATH_RE.match(parsed.path):
            # self-виклик `/workflow|/actions/{service}/{name}` (gateway_client.
            # gateway_action, застосунки/projects/logistics) — сюди звичайний
            # urlopen дедлочив би (див. модульний докстринг). Пробуємо
            # greenlet-міст; якщо ми не в greenlet'і або gateway-app ще не
            # зареєстрований — падаємо на реальний HTTP (безпечно поза лупом).
            try:
                from sqlalchemy.util import await_only

                gw_app = monolith.get_app("__gateway__")
                if gw_app is None:
                    raise LookupError("__gateway__ app not registered yet")

                req_body = body if isinstance(body, (bytes, bytearray)) else (
                    (body or "").encode() if isinstance(body, str) else b"{}"
                )
                resp = await_only(
                    _handle_self_workflow(
                        gw_app, method, parsed.path, parsed.query,
                        req_body, headers, timeout,
                    )
                )
            except _GREENLET_BRIDGE_FALLBACK_EXC:
                # (а) MissingGreenlet — виклик не з greenlet'а (manage-команди,
                #     exec-скрипти, звичайні тести); (б) gateway-app ще не в
                #     реєстрі. В обох випадках реальний HTTP безпечний, бо ми
                #     НЕ на зайнятому лупі.
                return _orig_urlopen(url, data=data, timeout=timeout, **kwargs)
            else:
                # Семантика відповіді = як у справжнього urlopen: 4xx/5xx кидають
                # HTTPError (аби читачі, що ловлять HTTPError і читають тіло,
                # не ламались); 2xx/3xx повертають response-подібний обʼєкт.
                # HTTPError НЕ повинен провалюватись у фолбек вище — тому він
                # тут, ПОЗА try/except greenlet-мосту.
                if resp.status_code >= 400:
                    raise urllib.error.HTTPError(
                        full, resp.status_code, resp.reason_phrase,
                        dict(resp.headers), io.BytesIO(resp.content),
                    )
                return _FakeResponse(resp.status_code, resp.content, dict(resp.headers))

        return _orig_urlopen(url, data=data, timeout=timeout, **kwargs)

    urllib.request.urlopen = patched_urlopen
    _installed = True

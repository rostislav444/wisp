"""Контракт: конверт self-call `/query` == конверт гейтвею, БАЙТ-В-БАЙТ (W144).

Чому цей файл існує окремо від `test_aggregation.py`: там перевіряється, що
self-call ПАРСИТЬ запит так само, як гейтвей (`order`/`ordering`). Тут —
що він ВІДДАЄ відповідь так само. Це різні половини одного транспортного
контракту, і саме друга половина розійшлась і тихо ламала споживачів.

Історія дефекту (W143 → W144):
  - `da05a12d6` завів monolith self-call і скопіював тодішній гейтвейний
    `is_single`: одиночний фільтр по `id` → ГОЛИЙ обʼєкт у `data`.
  - `e9dca3ada` (ADR platform/014) ВИДАЛИВ `is_single` з гейтвею —
    `assembler.assemble` віддає `{"items", "pagination"}` завжди, — але
    self-call не зачепив. Self-call став ЄДИНИМ місцем із другою формою.
  - Наслідок: `find_personal_account_by_number` (billing/gateway_client.py)
    читає `res["data"]["items"]`. На self-call отримував `.get("items")`
    від рядка → `None` БЕЗ помилки. `import_readings` мовчки не зіставляв
    рядок файлу з реально існуючим лицьовим рахунком.

Оракул тут — НЕ константа, виписана руками (така перевірка не вміє червоніти,
якщо гейтвей зміниться). Оракул — САМ `ResponseAssembler`: обидві гілки
годуються ОДНИМИ даними, конверти порівнюються цілком (`==` по dict).

🪤 Саботаж (доведено, що тест червоніє): поверни в `_handle_self_query`
рядки
    if "id" in filters and len(items) <= 1:
        return {"data": (items[0] if items else None)}
— і `test_single_id_filter_envelopes_identical` падає з
`{'items': [{...}], 'pagination': {...}} != {...bare row...}`.
"""

from __future__ import annotations

import pytest

from supergraph.core.query_types import InternalQueryResponse, PaginationInfo
from supergraph.runtime.assembler import ResponseAssembler
from supergraph.runtime.planner import PlanStep


# ───────────────────────── Оракул: справжній гейтвейний конверт ─────────────────────────

def _gateway_envelope(items: list[dict], *, total: int, limit, offset: int) -> dict:
    """Конверт, який віддав би РЕАЛЬНИЙ гейтвейний шлях на тих самих рядках.

    Проходить через справжній `ResponseAssembler` — той самий код, що обслуговує
    HTTP `/query`. Якщо гейтвей колись змінить форму, цей оракул поїде разом із
    ним і тест впаде на self-call, який не поїхав. Саме цього ми й хочемо.
    """
    step = PlanStep(
        id="root",
        entity="PersonalAccount",
        service="accounting",
        filters=[],
        select_fields=["id"],
        depends_on=None,
    )
    result = InternalQueryResponse(
        items=items, total=total, limit=limit, offset=offset,
    )
    return ResponseAssembler().assemble([step], {"root": result})


def _selfcall_envelope(monkeypatch, gw_request: dict, items: list[dict], total: int) -> dict:
    """Конверт self-call на ТИХ САМИХ рядках (sync-backend замокано)."""
    from supergraph.service import monolith_backend
    from supergraph.service.monolith_selfcall import _handle_self_query

    monkeypatch.setattr(
        monolith_backend, "query_sync",
        lambda request: {"items": items, "total": total},
    )
    return _handle_self_query(gw_request)


# ───────────────────────── Три випадки з ТЗ ─────────────────────────

def test_single_id_filter_envelopes_identical(monkeypatch):
    """🔴 Головний випадок: одиночний фільтр по `id`, РІВНО один рядок.

    Саме на цій формі self-call розходився з гейтвеєм — і саме тут тихо
    вмирав `find_personal_account_by_number`.
    """
    rows = [{"id": 774}]
    gw = _gateway_envelope(rows, total=1, limit=1, offset=0)
    sc = _selfcall_envelope(
        monkeypatch,
        {"PersonalAccount": {"fields": ["id"], "filters": {"id": 774}, "limit": 1}},
        rows, total=1,
    )

    # Конверт цілком, не окремі ключі: саме «а ще ж pagination» і губиться.
    assert sc == gw, f"self-call конверт != гейтвейний\nself: {sc}\ngw:   {gw}"
    # І окремо — те, на що дивиться справжній споживач.
    assert sc["data"]["items"] == [{"id": 774}]


def test_list_envelopes_identical(monkeypatch):
    """Списочний запит (не по `id`) — форма мусить бути ТА САМА, що й вище."""
    rows = [{"id": 1}, {"id": 2}, {"id": 3}]
    gw = _gateway_envelope(rows, total=3, limit=None, offset=0)
    sc = _selfcall_envelope(
        monkeypatch,
        {"PersonalAccount": {"fields": ["id"], "filters": {"status": "ACTIVE"}}},
        rows, total=3,
    )
    assert sc == gw
    assert sc["data"]["items"] == rows


def test_empty_id_filter_envelopes_identical(monkeypatch):
    """Порожньо по `id`-фільтру: ДО фіксу self-call віддавав `{"data": None}`,
    і споживач падав на `None.get("items")` або отримував None-у-відповідь.
    Тепер — порожній `items`, як у гейтвею."""
    gw = _gateway_envelope([], total=0, limit=1, offset=0)
    sc = _selfcall_envelope(
        monkeypatch,
        {"PersonalAccount": {"fields": ["id"], "filters": {"id": 999999}, "limit": 1}},
        [], total=0,
    )
    assert sc == gw
    assert sc["data"] is not None, "порожньо — це `items: []`, а не `data: null`"
    assert sc["data"]["items"] == []


@pytest.mark.parametrize("filters", [
    {"id": 774},                       # той самий id-фільтр
    {"id": 774, "company_id": "774"},  # id разом з іншим полем
    {"status": "ACTIVE"},              # без id взагалі
])
def test_envelope_shape_never_depends_on_filters(monkeypatch, filters):
    """Форма конверта НЕ залежить від фільтрів — рівно те правило, яке
    ADR platform/014 ввів у гейтвеї («контракт, чия ФОРМА залежить від
    ЗНАЧЕННЯ фільтра, — генератор багів»)."""
    rows = [{"id": 774}]
    sc = _selfcall_envelope(
        monkeypatch,
        {"PersonalAccount": {"fields": ["id"], "filters": filters, "limit": 1}},
        rows, total=1,
    )
    assert set(sc.keys()) == {"data"}
    assert set(sc["data"].keys()) == {"items", "pagination"}
    assert sc["data"]["items"] == rows


# ───────────────────────── Реальний споживач на обох шляхах ─────────────────────────

def test_find_personal_account_by_number_parser_survives_selfcall_envelope(monkeypatch):
    """Той самий розбір, що в `billing.gateway_client.
    find_personal_account_by_number`, поверх self-call конверта.

    ДО фіксу цей assert давав `None` при реально знайденому рядку — і це був
    увесь баг W143: імпорт показань по номеру лицьового мовчки не зіставляв.
    """
    rows = [{"id": 774}]
    sc = _selfcall_envelope(
        monkeypatch,
        {"PersonalAccount": {
            "fields": ["id"],
            "filters": {"company_id": "774", "account_number": "TEST-OSBB-001",
                        "status": "ACTIVE"},
            "limit": 1,
        }},
        rows, total=1,
    )
    # ↓ дослівно рядки зі споживача
    items = sc.get("data", {}).get("items", [])
    pa_id = int(items[0]["id"]) if items else None
    assert pa_id == 774, "споживач, писаний під гейтвей, мусить працювати і на self-call"

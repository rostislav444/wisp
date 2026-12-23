"""Tests for mutation authorization — the cross-tenant write gate (ADR-034 Ф3).

Unit-level: drives IAMService.check_mutation_access directly. No network.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from supergraph.iam.service import (
    IAMService,
    evaluate_mutation_shield,
    evaluate_workflow_shield,
)
from supergraph.runtime.context import Principal


@dataclass
class FakeMutation:
    """Duck-types EntityMutation / TransactionStep."""
    operation: str
    entity: str
    data: dict = field(default_factory=dict)
    filters: dict = field(default_factory=dict)


# Graph: Invoice is tenant-scoped with String company_id; Order has Integer
# company_id (the schism); Person is shared (no company_id).
GRAPH = {
    "entities": {
        "Invoice": {
            "access": {"tenant_strategy": "direct", "tenant_field": "company_id"},
            "fields": {"company_id": {"type": "string"}, "total_amount": {"type": "number"}},
        },
        "Order": {
            "access": {},
            "fields": {"company_id": {"type": "int"}, "amount": {"type": "number"}},
        },
        "Person": {
            "access": {},
            "fields": {"first_name": {"type": "string"}},
        },
    }
}

svc = IAMService()


def _user(company_ids):
    return Principal(id=7, roles=["user"], rc_ids=[], extra={"company_ids": company_ids})


def _system():
    return Principal(id="system", roles=["system"], rc_ids=[], extra={"is_system": True, "company_ids": []})


def _anon():
    return Principal(id=None, roles=["anonymous"], rc_ids=[], extra={"company_ids": []})


# ───────────────────────── OFF mode ─────────────────────────
def test_off_mode_allows_everything(monkeypatch):
    monkeypatch.setenv("RBAC_ENFORCE", "off")
    d = svc.check_mutation_access(_anon(), FakeMutation("delete", "Invoice", filters={"id__eq": 1}), GRAPH)
    assert d.allow and not d.would_deny and d.reason == "rbac_off"


# ───────────────────────── SHADOW mode (default) ─────────────────────────
def test_shadow_with_shield_off_allows_but_flags_cross_tenant(monkeypatch):
    """Історичний контракт shadow: рахує, логує, НІКОЛИ не блокує.

    W173: цей контракт більше не діє за замовчуванням — щит мутацій
    (ADR platform/018) блокує аутентифікованого принципала і в shadow.
    Тут перевіряємо саме ВИМКНЕНИЙ щит, бо `RBAC_MUTATION_SHIELD=off` —
    те, що робить рішення відмінюваним: воно мусить справді повертати
    доволну поведінку.
    """
    monkeypatch.setenv("RBAC_ENFORCE", "shadow")
    monkeypatch.setenv("RBAC_MUTATION_SHIELD", "off")
    # user in company 4 tries to create an Invoice for company 9 → would-deny, but allowed
    d = svc.check_mutation_access(_user([4]), FakeMutation("create", "Invoice", data={"company_id": "9"}), GRAPH)
    assert d.allow is True            # shield off → shadow never blocks
    assert d.would_deny is True       # but it IS flagged
    assert d.reason == "cross_tenant_create"
    assert d.guard_filters == {} and d.inject_data == {}   # shadow never mutates request


def test_shield_blocks_cross_company_even_in_shadow(monkeypatch):
    """🔴 W173, серце щита: аутентифікований НЕ пише в чужу компанію.

    Саме ця відмова не наставала до волни — `RBAC_ENFORCE` стояв `shadow`
    на всіх compose-файлах, вердикт рахувався і відкидався.
    """
    monkeypatch.setenv("RBAC_ENFORCE", "shadow")
    monkeypatch.delenv("RBAC_MUTATION_SHIELD", raising=False)
    d = svc.check_mutation_access(
        _user([4]), FakeMutation("create", "Invoice", data={"company_id": "9"}), GRAPH)
    assert d.allow is False
    assert d.reason.startswith("rbac_cross_company")


def test_shield_leaves_anonymous_exactly_as_before(monkeypatch):
    """🪤 Аноніма щит НЕ чіпає — ним ходять 12 flows, вітрина dispatcher-site
    і два живі боти. Розширити відмову сюди = покласти заявки живого будинку."""
    monkeypatch.setenv("RBAC_ENFORCE", "shadow")
    monkeypatch.delenv("RBAC_MUTATION_SHIELD", raising=False)
    d = svc.check_mutation_access(
        _anon(), FakeMutation("create", "Invoice", data={"company_id": "9"}), GRAPH)
    assert d.allow is True


def test_shield_allows_own_company_and_scopes_updates(monkeypatch):
    """Дозвіл не «пропускає як раніше», а ставить гард: update/delete
    аутентифікованого звужені до його компаній."""
    monkeypatch.setenv("RBAC_ENFORCE", "shadow")
    monkeypatch.delenv("RBAC_MUTATION_SHIELD", raising=False)
    d = svc.check_mutation_access(
        _user([4]), FakeMutation("update", "Invoice", filters={"id__eq": 1}), GRAPH)
    assert d.allow is True
    assert d.guard_filters == {"company_id__in": ["4"]}


def test_shadow_default_when_env_unset(monkeypatch):
    monkeypatch.delenv("RBAC_ENFORCE", raising=False)
    d = svc.check_mutation_access(_anon(), FakeMutation("update", "Invoice", filters={"id__eq": 1}), GRAPH)
    assert d.mode == "shadow" and d.allow is True and d.would_deny is True


# ───────────────────────── ENFORCE mode ─────────────────────────
def test_enforce_denies_cross_tenant_create(monkeypatch):
    monkeypatch.setenv("RBAC_ENFORCE", "enforce")
    d = svc.check_mutation_access(_user([4]), FakeMutation("create", "Invoice", data={"company_id": "9"}), GRAPH)
    assert d.allow is False and d.reason == "cross_tenant_create"


def test_enforce_allows_same_tenant_create(monkeypatch):
    monkeypatch.setenv("RBAC_ENFORCE", "enforce")
    # schism: principal company id is int 4, Invoice.company_id is string "4"
    d = svc.check_mutation_access(_user([4]), FakeMutation("create", "Invoice", data={"company_id": "4"}), GRAPH)
    assert d.allow is True and d.reason == "create_in_tenant"


def test_enforce_injects_tenant_on_create_without_company(monkeypatch):
    monkeypatch.setenv("RBAC_ENFORCE", "enforce")
    d = svc.check_mutation_access(_user([4]), FakeMutation("create", "Invoice", data={"total_amount": 100}), GRAPH)
    assert d.allow is True
    # Invoice.company_id is String → injected as "4", not 4
    assert d.inject_data == {"company_id": "4"}


def test_enforce_injects_int_tenant_for_int_column(monkeypatch):
    monkeypatch.setenv("RBAC_ENFORCE", "enforce")
    d = svc.check_mutation_access(_user([4]), FakeMutation("create", "Order", data={"amount": 50}), GRAPH)
    # Order.company_id is Integer → injected as int 4
    assert d.inject_data == {"company_id": 4}


def test_enforce_update_injects_tenant_guard_string(monkeypatch):
    monkeypatch.setenv("RBAC_ENFORCE", "enforce")
    d = svc.check_mutation_access(_user([4, 5]), FakeMutation("update", "Invoice", filters={"id__eq": 1}, data={"x": 1}), GRAPH)
    assert d.allow is True
    # guard cast to String for Invoice.company_id
    assert d.guard_filters == {"company_id__in": ["4", "5"]}


def test_enforce_delete_injects_int_guard_for_int_column(monkeypatch):
    monkeypatch.setenv("RBAC_ENFORCE", "enforce")
    d = svc.check_mutation_access(_user([4]), FakeMutation("delete", "Order", filters={"id__eq": 1}), GRAPH)
    assert d.guard_filters == {"company_id__in": [4]}


def test_enforce_denies_write_without_tenant_context(monkeypatch):
    monkeypatch.setenv("RBAC_ENFORCE", "enforce")
    # anonymous (no company_ids) trying to delete a tenant-scoped row → deny
    d = svc.check_mutation_access(_anon(), FakeMutation("delete", "Invoice", filters={"id__eq": 1}), GRAPH)
    assert d.allow is False and d.reason == "write_no_tenant_context"


def test_enforce_ambiguous_create_denied(monkeypatch):
    monkeypatch.setenv("RBAC_ENFORCE", "enforce")
    # multiple companies, no company_id supplied → can't pick → deny
    d = svc.check_mutation_access(_user([4, 5]), FakeMutation("create", "Invoice", data={"total_amount": 1}), GRAPH)
    assert d.allow is False and d.reason == "create_ambiguous_tenant"


# ───────────────────────── system bypass + non-tenant passthrough ─────────────────────────
def test_system_principal_bypasses_enforce(monkeypatch):
    monkeypatch.setenv("RBAC_ENFORCE", "enforce")
    d = svc.check_mutation_access(_system(), FakeMutation("create", "Invoice", data={"company_id": "9"}), GRAPH)
    assert d.allow is True and d.reason == "system"


def test_non_tenant_entity_passthrough(monkeypatch):
    monkeypatch.setenv("RBAC_ENFORCE", "enforce")
    # Person has no company_id → not tenant-scoped → passes (ReBAC later)
    d = svc.check_mutation_access(_anon(), FakeMutation("create", "Person", data={"first_name": "Іван"}), GRAPH)
    assert d.allow is True and d.reason == "non_tenant_scoped"


def test_query_op_is_not_a_write(monkeypatch):
    monkeypatch.setenv("RBAC_ENFORCE", "enforce")
    d = svc.check_mutation_access(_anon(), FakeMutation("query", "Invoice"), GRAPH)
    assert d.allow is True and d.reason == "non_write"


# ───────────────────── P1.5 control-plane (A1: self-grant of roles) ─────────────────────
def test_enforce_denies_control_plane_rolebinding_for_user(monkeypatch):
    monkeypatch.setenv("RBAC_ENFORCE", "enforce")
    # the A1 exploit: a normal user grants themselves a role
    d = svc.check_mutation_access(
        _user([4]),
        FakeMutation("create", "RoleBinding", data={"user_id": 7, "role_id": 1, "scope_type": "company", "scope_id": 9}),
        GRAPH,
    )
    assert d.allow is False and d.reason == "control_plane_requires_grant"


def test_enforce_denies_control_plane_policy_and_role(monkeypatch):
    monkeypatch.setenv("RBAC_ENFORCE", "enforce")
    for ent in ("Policy", "Role"):
        d = svc.check_mutation_access(_user([4]), FakeMutation("create", ent, data={"name": "x"}), GRAPH)
        assert d.allow is False and d.reason == "control_plane_requires_grant", ent


def test_shadow_flags_control_plane_but_allows(monkeypatch):
    monkeypatch.setenv("RBAC_ENFORCE", "shadow")
    d = svc.check_mutation_access(_anon(), FakeMutation("create", "RoleBinding", data={"role_id": 1}), GRAPH)
    assert d.allow is True and d.would_deny is True and d.reason == "control_plane_requires_grant"


def test_system_can_write_control_plane(monkeypatch):
    monkeypatch.setenv("RBAC_ENFORCE", "enforce")
    # seeds / admin tooling via service token must still seed roles
    d = svc.check_mutation_access(_system(), FakeMutation("create", "RoleBinding", data={"role_id": 1}), GRAPH)
    assert d.allow is True and d.reason == "system"


# ───────────────────── P2 permission interpreter (domain×action) ─────────────────────
from supergraph.iam.service import evaluate_permission, module_of

# graph entities carry a "service" so module_of works
PGRAPH = {"entities": {
    "Invoice": {"service": "accounting", "fields": {"company_id": {"type": "string"}}},
    "EmployeeProfile": {"service": "hr", "fields": {}},
    "Order": {"service": "orders", "fields": {}},
}}


def _granted(role, statements):
    return Principal(id=9, roles=["user", role], rc_ids=[],
                     extra={"company_ids": [4], "grants": [
                         {"role": role, "scope_type": "company", "scope_id": 4,
                          "policies": [{"effect": "ALLOW", "statements": statements}]}]})


def test_module_of_by_service():
    assert module_of({"service": "accounting"}) == "finance"
    assert module_of({"service": "hr"}) == "hr"
    assert module_of({"service": "orders"}) == "sales"
    assert module_of({"service": "nope"}) == "other"


def test_admin_wildcard_allows_any_module():
    p = _granted("admin", [{"domains": ["*"], "actions": ["*"]}])
    assert evaluate_permission(p, "Invoice", "write", PGRAPH).allow
    assert evaluate_permission(p, "EmployeeProfile", "delete", PGRAPH).allow


def test_accountant_allows_finance_denies_hr():
    p = _granted("accountant", [{"domains": ["finance"], "actions": ["read", "write", "post"]}])
    assert evaluate_permission(p, "Invoice", "write", PGRAPH).allow
    d = evaluate_permission(p, "EmployeeProfile", "write", PGRAPH)
    assert d.allow is False and d.module == "hr"


def test_no_grants_denies():
    p = Principal(id=1, roles=["user"], rc_ids=[], extra={"company_ids": [4], "grants": []})
    d = evaluate_permission(p, "Invoice", "write", PGRAPH)
    assert d.allow is False and d.reason == "no_grants"


def test_system_bypasses_permission():
    assert evaluate_permission(_system(), "Invoice", "delete", PGRAPH).allow


def test_read_action_respects_domain():
    # accountant may READ finance but not HR (read-path P2)
    p = _granted("accountant", [{"domains": ["finance"], "actions": ["read", "write"]}])
    assert evaluate_permission(p, "Invoice", "read", PGRAPH).allow
    assert evaluate_permission(p, "EmployeeProfile", "read", PGRAPH).allow is False
    # viewer reads anything
    v = _granted("viewer", [{"domains": ["*"], "actions": ["read"]}])
    assert evaluate_permission(v, "EmployeeProfile", "read", PGRAPH).allow
    assert evaluate_permission(v, "Invoice", "write", PGRAPH).allow is False  # read-only


def test_explicit_deny_precedence():
    p = Principal(id=9, roles=["user", "x"], rc_ids=[], extra={"grants": [
        {"role": "x", "policies": [
            {"effect": "ALLOW", "statements": [{"domains": ["*"], "actions": ["*"]}]},
            {"effect": "DENY", "statements": [{"domains": ["finance"], "actions": ["delete"]}]},
        ]}]})
    assert evaluate_permission(p, "Invoice", "write", PGRAPH).allow          # allowed
    assert evaluate_permission(p, "Invoice", "delete", PGRAPH).allow is False  # deny wins


# ═══════════════════════ W173: ЩИТ МУТАЦІЙ (ADR platform/018) ═══════════════
#
# Ролі та політики — НЕ вигадані: це буквально рядки `iam_policies` з бази
# пілота (`seed_access_policies.py`). `manager` не має `finance` — саме тому
# голова правління не мусить правити журнал нарахувань.

_POL_MANAGER = [{"domains": ["ops", "sales", "warehouse"],
                 "actions": ["read", "write", "approve"]}]
_POL_ACCOUNTANT = [{"domains": ["finance"],
                    "actions": ["read", "write", "post", "approve"]}]
_POL_COMPANY_ADMIN = [{"domains": ["*"], "actions": ["*"]}]


def test_shield_head_of_board_cannot_touch_accounting(monkeypatch):
    """🔴 САМЕ ТА ДІРА. Голова правління (`manager`) з валідним JWT
    переписував Invoice co774 з 850.00 на 1.00 — замір W173 на живому
    монолиті. Тепер — відмова."""
    monkeypatch.delenv("RBAC_MUTATION_SHIELD", raising=False)
    head = _granted("manager", _POL_MANAGER)
    d = evaluate_mutation_shield(head, "Invoice", "write", PGRAPH)
    assert d.allow is False
    assert d.code == "rbac_forbidden_module"
    assert d.module == "finance"
    # текст — українською, для людини, а не стек
    assert "Відмовлено" in d.message


def test_shield_accountant_passes(monkeypatch):
    """Друга сторона саботажу: бухгалтер мусить ПРОЙТИ. Щит, який
    відмовляє всім, — не щит, а поломка."""
    monkeypatch.delenv("RBAC_MUTATION_SHIELD", raising=False)
    buh = _granted("accountant", _POL_ACCOUNTANT)
    assert evaluate_mutation_shield(buh, "Invoice", "write", PGRAPH).allow is True
    admin = _granted("COMPANY_ADMIN", _POL_COMPANY_ADMIN)
    assert evaluate_mutation_shield(admin, "Invoice", "write", PGRAPH).allow is True


def test_shield_head_keeps_his_own_domain(monkeypatch):
    """Голова НЕ обмежений взагалі — лише обліком. Його операційний контур
    (заявки/оголошення/нерухомість) лишається робочим."""
    monkeypatch.delenv("RBAC_MUTATION_SHIELD", raising=False)
    head = _granted("manager", _POL_MANAGER)
    assert evaluate_mutation_shield(head, "Order", "write", PGRAPH).allow is True


def test_shield_empty_policies_deny_finance(monkeypatch):
    """🪤 Монолітна пастка: `grants[].policies == []` (що й віддавав гейтвей
    до W173) мусить ВІДМОВЛЯТИ, а не мовчки пропускати. Інакше щит
    «працює» рівно доти, доки підложка не порожня."""
    monkeypatch.delenv("RBAC_MUTATION_SHIELD", raising=False)
    p = Principal(id=9, roles=["user", "accountant"], rc_ids=[],
                  extra={"company_ids": [4], "grants": [
                      {"role": "accountant", "scope_type": "company",
                       "scope_id": 4, "policies": []}]})
    assert evaluate_mutation_shield(p, "Invoice", "write", PGRAPH).allow is False


def test_shield_anonymous_untouched(monkeypatch):
    """Аноніму — рівно сьогоднішній обсяг (flows, боти, вітрина)."""
    monkeypatch.delenv("RBAC_MUTATION_SHIELD", raising=False)
    assert evaluate_mutation_shield(_anon(), "Invoice", "write", PGRAPH).allow is True


def test_shield_system_untouched(monkeypatch):
    """Сіди та бот-бухгалтер ходять X-Service-Token → system, bypass."""
    monkeypatch.delenv("RBAC_MUTATION_SHIELD", raising=False)
    assert evaluate_mutation_shield(_system(), "Invoice", "write", PGRAPH).allow is True


def test_shield_can_be_switched_off(monkeypatch):
    """🔑 САБОТАЖ ЩИТА: знімаємо щит — тест мусить ПОЧЕРВОНІТИ на відмові,
    тобто відмова справді приходить від щита, а не звідкись ще."""
    monkeypatch.setenv("RBAC_MUTATION_SHIELD", "off")
    head = _granted("manager", _POL_MANAGER)
    assert evaluate_mutation_shield(head, "Invoice", "write", PGRAPH).allow is True


# ── воркфлоу: та сама вісь на `/workflow/{service}/{name}` ──────────────────

def test_workflow_shield_blocks_money_workflow_for_manager(monkeypatch):
    """🔴 Найбільша діра замеру: `proxy_workflow` не мав принципала ВЗАГАЛІ."""
    monkeypatch.delenv("RBAC_MUTATION_SHIELD", raising=False)
    head = _granted("manager", _POL_MANAGER)
    d = evaluate_workflow_shield(head, "accounting", "fiscal_period.close", PGRAPH)
    assert d.allow is False and d.code == "rbac_forbidden_module"


def test_workflow_shield_allows_accountant_and_non_money(monkeypatch):
    monkeypatch.delenv("RBAC_MUTATION_SHIELD", raising=False)
    buh = _granted("accountant", _POL_ACCOUNTANT)
    assert evaluate_workflow_shield(buh, "accounting", "fiscal_period.close", PGRAPH).allow
    head = _granted("manager", _POL_MANAGER)
    # заявки мешканців — не фінанси, голова працює як раніше
    assert evaluate_workflow_shield(head, "applications", "request.create_external",
                                    PGRAPH).allow is True


def test_workflow_shield_anonymous_untouched(monkeypatch):
    """Боти `dispatcher-user`/`dispatcher-master` ходять анонімно саме сюди."""
    monkeypatch.delenv("RBAC_MUTATION_SHIELD", raising=False)
    assert evaluate_workflow_shield(_anon(), "applications",
                                    "request.create_external", PGRAPH).allow is True

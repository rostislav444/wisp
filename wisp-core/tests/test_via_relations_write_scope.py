"""W205 — Дірка-9: WRITE-шлях IAM для сутностей `AccessConfig.via_relations`.

До W205 `check_mutation_access` брав `tenant_field` (object_id / id /
property_id) і порівнював його з `company_ids`, ігноруючи `tenant_strategy`.
Наслідок: Contract.create відмовлено БУДЬ-кому, update/delete тихо ставили гард
`object_id__in=[company_ids]`, а Property.create підставляв `id=company_id`.

Канон після W205: WRITE резолвить належність ТИМ САМИМ резолвером, що й READ
(`IAMService._scopes_for_strategy` → `managed_property_ids` + пін типу).
Fail-closed: нема скоупу / нема цілі / чужий тип / чужий об'єкт → відмова.

Unit-рівень, без мережі (як test_mutation_authz.py).
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from supergraph.iam.service import IAMService
from supergraph.runtime.context import Principal


@dataclass
class FakeMutation:
    operation: str
    entity: str
    data: dict = field(default_factory=dict)
    filters: dict = field(default_factory=dict)


# Форми AccessConfig.as_dict() — рівно як їх віддає /__schema.
_CONTRACT_ACCESS = {"tenant_strategy": "via_relations", "tenant_field": "object_id",
                    "type_field": "object_type", "type_values": ["Property", "property"],
                    "strategies": None}
GRAPH = {
    "entities": {
        "Contract": {
            "access": _CONTRACT_ACCESS,
            "fields": {"object_id": {"type": "int"}, "object_type": {"type": "string"},
                       "provider_id": {"type": "int"}, "item_id": {"type": "int"}},
        },
        "Property": {
            "access": {"tenant_strategy": "via_relations", "tenant_field": "id",
                       "type_field": None, "type_values": None, "strategies": None},
            "fields": {"id": {"type": "int"}, "parent_id": {"type": "int"},
                       "name": {"type": "string"}},
        },
        "ResidentialComplex": {
            "access": {"tenant_strategy": "via_relations", "tenant_field": "property_id",
                       "type_field": None, "type_values": None, "strategies": None},
            "fields": {"property_id": {"type": "int"},
                       "managing_company_id": {"type": "int"}},
        },
        # direct — регресія байт-у-байт
        "PricingRule": {
            "access": {"tenant_strategy": "direct", "tenant_field": "company_id"},
            "fields": {"company_id": {"type": "string"}, "value": {"type": "number"}},
        },
        # composite(direct, via) — WRITE іде по company_id, як і було
        "PersonalAccount": {
            "access": {"tenant_strategy": "composite", "tenant_field": None,
                       "strategies": [
                           {"tenant_strategy": "direct", "tenant_field": "company_id"},
                           {"tenant_strategy": "via_relations", "tenant_field": "subject_id",
                            "type_field": "subject_type",
                            "type_values": ["property", "Property"]}]},
            "fields": {"company_id": {"type": "string"}, "subject_id": {"type": "string"},
                       "subject_type": {"type": "string"}},
        },
    }
}

svc = IAMService()

# co776: ЖК#49 і його піддерево; кв.77 — умовно property 1420.
MANAGED_776 = [49, 1400, 1420, 1421]
FOREIGN_APT = 90001          # квартира чужого ЖК (не в піддереві)


def _buh(company_ids=(776,), managed=MANAGED_776):
    return Principal(id=26, roles=["user", "COMPANY_ADMIN"], rc_ids=[],
                     extra={"company_ids": list(company_ids),
                            "managed_property_ids": list(managed)})


def _anon():
    return Principal(id=None, roles=["anonymous"], rc_ids=[], extra={"company_ids": []})


@pytest.fixture(autouse=True)
def _default_env(monkeypatch):
    # Живі налаштування compose: shadow + щит увімкнений (типово).
    monkeypatch.setenv("RBAC_ENFORCE", "shadow")
    monkeypatch.delenv("RBAC_MUTATION_SHIELD", raising=False)
    monkeypatch.delenv("RBAC_ANON_WRITE", raising=False)


def _contract(**over):
    d = {"object_id": 1420, "object_type": "Property", "provider_id": 776,
         "client_id": 1, "item_id": 5266}
    d.update(over)
    return d


# ─── (а) CREATE своїм адміном → дозволено (до W205 — червоний) ─────────────
def test_a_contract_create_own_apartment_allowed():
    d = svc.check_mutation_access(_buh(), FakeMutation("create", "Contract", data=_contract()), GRAPH)
    assert d.allow is True, d.reason
    assert d.would_deny is False
    assert d.inject_data == {}          # нічого не підставляємо в object_id


def test_a_contract_create_allowed_in_enforce(monkeypatch):
    monkeypatch.setenv("RBAC_ENFORCE", "enforce")
    d = svc.check_mutation_access(_buh(), FakeMutation("create", "Contract", data=_contract()), GRAPH)
    assert d.allow is True, d.reason


def test_a_multi_company_principal_allowed():
    """osbb_buh живий: COMPANY_ADMIN на 776 і 774 + accountant на 3 —
    кілька компаній не робить create «неоднозначним» для via_relations."""
    d = svc.check_mutation_access(_buh(company_ids=(776, 774, 3), managed=MANAGED_776 + [23, 24]),
                                  FakeMutation("create", "Contract", data=_contract()), GRAPH)
    assert d.allow is True, d.reason


# ─── (б) чужа компанія → відмова ───────────────────────────────────────────
def test_b_contract_create_foreign_apartment_denied():
    d = svc.check_mutation_access(
        _buh(), FakeMutation("create", "Contract", data=_contract(object_id=FOREIGN_APT)), GRAPH)
    assert d.allow is False
    assert d.reason.startswith("rbac_cross_company")


def test_b_contract_create_foreign_denied_in_enforce(monkeypatch):
    monkeypatch.setenv("RBAC_ENFORCE", "enforce")
    d = svc.check_mutation_access(
        _buh(), FakeMutation("create", "Contract", data=_contract(object_id=FOREIGN_APT)), GRAPH)
    assert d.allow is False


def test_b_type_pin_collision_denied():
    """E9: id 1420 у піддереві, але object_type=Person — це НЕ та квартира."""
    d = svc.check_mutation_access(
        _buh(), FakeMutation("create", "Contract", data=_contract(object_type="Person")), GRAPH)
    assert d.allow is False


# ─── (в) сирота / нема скоупу → відмова (fail-closed) ──────────────────────
def test_c_principal_without_managed_scope_denied():
    """Компанія є, ЖК під нею нема (або резолв скоупу впав → []) — НЕ fail-open."""
    d = svc.check_mutation_access(
        _buh(managed=[]), FakeMutation("create", "Contract", data=_contract()), GRAPH)
    assert d.allow is False
    assert d.reason.startswith("rbac_no_company")


def test_c_contract_without_object_denied():
    data = _contract()
    data.pop("object_id")
    d = svc.check_mutation_access(_buh(), FakeMutation("create", "Contract", data=data), GRAPH)
    assert d.allow is False


def test_c_update_without_managed_scope_denied():
    d = svc.check_mutation_access(
        _buh(managed=[]), FakeMutation("update", "Contract", filters={"id": 5}), GRAPH)
    assert d.allow is False


# ─── (д) UPDATE/DELETE via_relations — та сама дірка (гард по company_ids) ─
def test_d_contract_update_guard_is_managed_subtree_with_type_pin():
    d = svc.check_mutation_access(
        _buh(), FakeMutation("update", "Contract", filters={"id": 5}, data={"status": "ACTIVE"}), GRAPH)
    assert d.allow is True, d.reason
    assert d.guard_filters == {"object_id__in": MANAGED_776,
                               "object_type__in": ["Property", "property"]}


def test_d_contract_delete_guard_is_managed_subtree():
    d = svc.check_mutation_access(_buh(), FakeMutation("delete", "Contract", filters={"id": 5}), GRAPH)
    assert d.allow is True
    assert d.guard_filters["object_id__in"] == MANAGED_776


def test_d_update_cannot_move_contract_to_foreign_apartment():
    d = svc.check_mutation_access(
        _buh(), FakeMutation("update", "Contract", filters={"id": 5},
                             data={"object_id": FOREIGN_APT}), GRAPH)
    assert d.allow is False


def test_d_residential_complex_update_guard():
    d = svc.check_mutation_access(
        _buh(), FakeMutation("update", "ResidentialComplex", filters={"id": 4},
                             data={"monthly_billing_enabled": True}), GRAPH)
    assert d.allow is True
    assert d.guard_filters == {"property_id__in": MANAGED_776}


# Property: сам вузол (tenant_field="id") — create якориться на parent_id.
def test_d_property_create_under_managed_parent_allowed_no_id_inject():
    d = svc.check_mutation_access(
        _buh(), FakeMutation("create", "Property", data={"name": "кв.200", "parent_id": 1400}), GRAPH)
    assert d.allow is True, d.reason
    assert "id" not in d.inject_data     # до W205 тут підставлявся id=776 (!)


def test_d_property_create_under_foreign_parent_denied():
    d = svc.check_mutation_access(
        _buh(), FakeMutation("create", "Property", data={"name": "x", "parent_id": FOREIGN_APT}), GRAPH)
    assert d.allow is False


def test_d_property_create_root_denied():
    """Новий корінь (без parent) не належить жодному керованому піддереву."""
    d = svc.check_mutation_access(_buh(), FakeMutation("create", "Property", data={"name": "ЖК"}), GRAPH)
    assert d.allow is False


def test_d_property_update_guard():
    d = svc.check_mutation_access(
        _buh(), FakeMutation("update", "Property", filters={"id": 1420}, data={"name": "77"}), GRAPH)
    assert d.allow is True
    assert d.guard_filters == {"id__in": MANAGED_776}


# ─── (г) direct / composite — байт-у-байт як до W205 ───────────────────────
def test_g_direct_pricing_rule_unchanged():
    own = svc.check_mutation_access(_buh(), FakeMutation("create", "PricingRule",
                                                          data={"company_id": "776"}), GRAPH)
    assert own.allow and own.reason == "create_in_tenant" and own.inject_data == {}
    inj = svc.check_mutation_access(_buh(), FakeMutation("create", "PricingRule", data={}), GRAPH)
    assert inj.allow and inj.inject_data == {"company_id": "776"}
    foreign = svc.check_mutation_access(_buh(), FakeMutation("create", "PricingRule",
                                                              data={"company_id": "774"}), GRAPH)
    assert foreign.allow is False and foreign.reason == "rbac_cross_company:cross_tenant_create"
    upd = svc.check_mutation_access(_buh(), FakeMutation("update", "PricingRule",
                                                          filters={"id": 23}), GRAPH)
    assert upd.guard_filters == {"company_id__in": ["776"]}


def test_g_composite_personal_account_still_company_scoped():
    d = svc.check_mutation_access(_buh(), FakeMutation("update", "PersonalAccount",
                                                        filters={"id": 1}), GRAPH)
    assert d.guard_filters == {"company_id__in": ["776"]}
    x = svc.check_mutation_access(_buh(), FakeMutation("create", "PersonalAccount",
                                                        data={"company_id": "999"}), GRAPH)
    assert x.allow is False


# ─── легасі-осі ADR-018 не зачеплені ───────────────────────────────────────
def test_anonymous_write_axis_unchanged():
    """RBAC_ANON_WRITE=log: анонім НЕ блокується щитом компанії (як до W205)."""
    d = svc.check_mutation_access(_anon(), FakeMutation("create", "Contract", data=_contract()), GRAPH)
    assert d.allow is True and d.would_deny is True


def test_anonymous_write_deny_mode_still_denies(monkeypatch):
    monkeypatch.setenv("RBAC_ANON_WRITE", "deny")
    d = svc.check_mutation_access(_anon(), FakeMutation("create", "Contract", data=_contract()), GRAPH)
    assert d.allow is False and d.reason.startswith("anon_write_denied")


def test_shield_off_restores_shadow_contract(monkeypatch):
    """Щит вимкнено → shadow ніколи не блокує (відмінюваність ADR-018)."""
    monkeypatch.setenv("RBAC_MUTATION_SHIELD", "off")
    d = svc.check_mutation_access(
        _buh(), FakeMutation("create", "Contract", data=_contract(object_id=FOREIGN_APT)), GRAPH)
    assert d.allow is True and d.would_deny is True


def test_d_property_update_cannot_reparent_to_foreign():
    d = svc.check_mutation_access(
        _buh(), FakeMutation("update", "Property", filters={"id": 1420},
                             data={"parent_id": FOREIGN_APT}), GRAPH)
    assert d.allow is False


def test_resolver_exception_fails_closed(monkeypatch):
    """Баг у резолвері НЕ відкриває запис (зовнішній except — fail-open —
    сюди не доходить: via-вісь ловить сама і відмовляє)."""
    def boom(*a, **k):
        raise RuntimeError("resolver down")
    monkeypatch.setattr(svc, "_scopes_for_strategy", boom)
    d = svc.check_mutation_access(_buh(), FakeMutation("create", "Contract", data=_contract()), GRAPH)
    assert d.allow is False

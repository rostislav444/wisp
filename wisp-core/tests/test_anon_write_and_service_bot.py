"""W185 (залишок W173): сервіс-принципал ботів і режим анонімного запису.

Двофазність: `RBAC_ANON_WRITE` типово `log` (анонімний канал живий, кожен
запис — у журнал з адресою), `deny` — готовий код, покритий тут, флип після
розкатки токенів на прод-боти. Сервіс-принципал ботів (`service_bot`) — РІВНО
операції трьох ботів репо (`_SERVICE_BOT_SCOPE`), поза обсягом — укр. відмова
НЕЗАЛЕЖНО від режимів (новий принципал, легасі-обсягу немає).

Unit-level: `IAMService.check_mutation_access`, `evaluate_workflow_shield` і
`api.router._authorize_mutation` (там, де відмова стає 403). Без мережі.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

import pytest

from supergraph.iam.service import (
    IAMService,
    _SERVICE_BOT_SCOPE,
    configure_service_bot_scope,
    evaluate_mutation_shield,
    evaluate_workflow_shield,
)
from supergraph.runtime.context import Principal

GRAPH = {
    "entities": {
        "ResidentRequest": {"service": "applications", "access": {},
                            "fields": {"subject": {"type": "string"}}},
        "Company": {"service": "company",
                    "access": {"tenant_strategy": "direct", "tenant_field": "id"},
                    "fields": {"id": {"type": "int"}, "meta": {"type": "json"},
                               "name": {"type": "string"}}},
        "Invoice": {"service": "accounting",
                    "access": {"tenant_strategy": "direct", "tenant_field": "company_id"},
                    "fields": {"company_id": {"type": "string"}}},
        "Person": {"service": "person", "access": {},
                   "fields": {"first_name": {"type": "string"}}},
    },
    "services": {},
}

svc = IAMService()


@dataclass
class FakeMutation:
    operation: str
    entity: str
    data: dict = field(default_factory=dict)
    filters: dict = field(default_factory=dict)


def _anon():
    return Principal(id=None, roles=["anonymous"], rc_ids=[],
                     extra={"company_ids": [], "client_ip": "10.1.2.3",
                            "request_path": "/query", "user_agent": "python-httpx/0.27"})


def _bot():
    return Principal(id="service:bots", roles=["service_bot"], rc_ids=[],
                     extra={"is_service_bot": True, "company_ids": [], "grants": []})


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("RBAC_ENFORCE", "shadow")
    monkeypatch.delenv("RBAC_MUTATION_SHIELD", raising=False)
    monkeypatch.delenv("RBAC_ANON_WRITE", raising=False)
    configure_service_bot_scope(
        mutations={
            "ResidentRequest": {"create": None, "update": None},
            "OutboxMessage": {"update": None},
            "Company": {"update": frozenset({"meta"})},
            "UsageReading": {"create": None, "update": None},
            "GuestAccessApplication": {"create": None},
            "Relationship": {"create": None, "delete": None},
            "Person": {"create": None},
            "Contact": {"create": None},
            "Candidate": {"create": None},
        },
        workflows={
            "applications.request.create_external",
            "applications.master.set_presence",
            "integrations.invoice_checkout.create",
        },
    )


# ───────────────────────── анонім: режими ─────────────────────────
def test_default_mode_is_log_and_allows(caplog):
    with caplog.at_level(logging.WARNING, logger="supergraph.iam.service"):
        d = svc.check_mutation_access(
            _anon(), FakeMutation("create", "ResidentRequest", {"subject": "x"}), GRAPH)
    assert d.allow
    rec = [r.getMessage() for r in caplog.records if "[RBAC-anon-write]" in r.getMessage()]
    assert rec and "ResidentRequest" in rec[0] and "10.1.2.3" in rec[0] and "/query" in rec[0]


def test_allow_mode_is_silent(monkeypatch, caplog):
    monkeypatch.setenv("RBAC_ANON_WRITE", "allow")
    with caplog.at_level(logging.WARNING, logger="supergraph.iam.service"):
        d = svc.check_mutation_access(
            _anon(), FakeMutation("create", "ResidentRequest", {"subject": "x"}), GRAPH)
    assert d.allow
    assert not [r for r in caplog.records if "[RBAC-anon-write]" in r.getMessage()]


@pytest.mark.parametrize("op,entity", [
    ("create", "ResidentRequest"), ("update", "ResidentRequest"),
    ("delete", "Person"), ("create", "Invoice"),
])
def test_deny_mode_refuses_every_anonymous_write(monkeypatch, op, entity):
    monkeypatch.setenv("RBAC_ANON_WRITE", "deny")
    d = svc.check_mutation_access(_anon(), FakeMutation(op, entity, {"subject": "x"}), GRAPH)
    assert not d.allow and d.reason.startswith("anon_write_denied:")


def test_deny_mode_does_not_touch_reads_or_authenticated(monkeypatch):
    monkeypatch.setenv("RBAC_ANON_WRITE", "deny")
    assert svc.check_mutation_access(_anon(), FakeMutation("query", "Person"), GRAPH).allow
    user = Principal(id=7, roles=["user"], rc_ids=[], extra={"company_ids": [5]})
    assert svc.check_mutation_access(
        user, FakeMutation("create", "Person", {"first_name": "A"}), GRAPH).allow


def test_unknown_mode_falls_back_to_log(monkeypatch):
    monkeypatch.setenv("RBAC_ANON_WRITE", "whatever")
    assert svc.check_mutation_access(
        _anon(), FakeMutation("create", "ResidentRequest"), GRAPH).allow


def test_anonymous_workflows_logged_not_denied(monkeypatch, caplog):
    monkeypatch.setenv("RBAC_ANON_WRITE", "deny")
    assert evaluate_workflow_shield(_anon(), "applications", "request.create_external", GRAPH).allow
    monkeypatch.setenv("RBAC_ANON_WRITE", "log")
    with caplog.at_level(logging.WARNING, logger="supergraph.iam.service"):
        evaluate_workflow_shield(_anon(), "applications", "request.create_external", GRAPH)
    assert [r for r in caplog.records
            if "[RBAC-anon-write] workflow applications.request.create_external" in r.getMessage()]


# ───────────────────────── сервіс-принципал ботів ─────────────────────────
@pytest.mark.parametrize("mode", ["allow", "log", "deny"])
def test_bot_in_scope_passes_in_every_anon_mode(monkeypatch, mode):
    monkeypatch.setenv("RBAC_ANON_WRITE", mode)
    d = svc.check_mutation_access(
        _bot(), FakeMutation("create", "ResidentRequest", {"subject": "x"}), GRAPH)
    assert d.allow and d.reason == "service_bot:ResidentRequest.create"
    assert not d.guard_filters  # боти обслуговують багато компаній — без tenant-гарду


def test_bot_out_of_scope_entity_and_op_refused():
    d = svc.check_mutation_access(_bot(), FakeMutation("create", "Invoice", {}), GRAPH)
    assert not d.allow and d.reason == "service_bot_out_of_scope:Invoice.create"
    d = svc.check_mutation_access(_bot(), FakeMutation("delete", "ResidentRequest"), GRAPH)
    assert not d.allow


def test_bot_company_update_limited_to_meta():
    ok = svc.check_mutation_access(
        _bot(), FakeMutation("update", "Company", {"meta": {"bot": {}}}), GRAPH)
    assert ok.allow
    bad = svc.check_mutation_access(
        _bot(), FakeMutation("update", "Company", {"meta": {}, "name": "Інша назва"}), GRAPH)
    assert not bad.allow and "fields=name" in bad.reason


def test_bot_not_hit_by_finance_role_shield():
    # роль-щит не мусить відмовляти боту «no_grants» — обсяг вирішує check_mutation_access
    assert evaluate_mutation_shield(_bot(), "Invoice", "write", GRAPH).allow


def test_bot_workflows_scoped():
    assert evaluate_workflow_shield(_bot(), "applications", "request.create_external", GRAPH).allow
    assert evaluate_workflow_shield(_bot(), "integrations", "invoice_checkout.create", GRAPH).allow
    d = evaluate_workflow_shield(_bot(), "billing", "monthly_accrual", GRAPH)
    assert not d.allow and d.code == "service_bot_out_of_scope"
    assert d.message.startswith("Відмовлено")


def test_scope_is_data_covering_measured_bot_calls():
    """Сторож обсягу: виміряні grep'ом виклики трьох ботів (W185) — у даних."""
    m = _SERVICE_BOT_SCOPE["mutations"]
    for ent, op in [("ResidentRequest", "create"), ("ResidentRequest", "update"),
                    ("OutboxMessage", "update"), ("Company", "update"),
                    ("UsageReading", "create"), ("GuestAccessApplication", "create"),
                    ("Relationship", "delete"), ("Candidate", "create")]:
        assert op in m[ent], (ent, op)
    assert "applications.master.set_presence" in _SERVICE_BOT_SCOPE["workflows"]


# ───────────────────────── відмова доходить до відповіді ─────────────────────────
def _authorize(principal, mutation):
    from supergraph.api.router import _authorize_mutation
    return asyncio.new_event_loop().run_until_complete(
        _authorize_mutation(mutation, GRAPH, principal))


def test_router_raises_ukrainian_refusal_for_anon_deny(monkeypatch):
    monkeypatch.setenv("RBAC_ANON_WRITE", "deny")
    from supergraph.api.router import IAMError
    with pytest.raises(IAMError) as ei:
        _authorize(_anon(), FakeMutation("create", "ResidentRequest", {"subject": "x"}))
    assert "без входу" in str(ei.value)
    assert getattr(ei.value, "code", None) == "anon_write_denied"


def test_router_raises_ukrainian_refusal_for_bot_out_of_scope():
    from supergraph.api.router import IAMError
    with pytest.raises(IAMError) as ei:
        _authorize(_bot(), FakeMutation("create", "Invoice", {"company_id": "3"}))
    assert "ботів" in str(ei.value)
    assert getattr(ei.value, "code", None) == "service_bot_out_of_scope"


def test_router_passes_bot_in_scope_and_anon_in_log_mode():
    _authorize(_bot(), FakeMutation("update", "ResidentRequest", {"meta": {}}))
    _authorize(_anon(), FakeMutation("create", "ResidentRequest", {"subject": "x"}))

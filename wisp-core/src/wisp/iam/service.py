"""
IAM (Identity and Access Management) service.

Handles access control decisions and returns scopes/masks.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any

from ..runtime.context import Principal

logger = logging.getLogger(__name__)

# Write operations that mutate tenant-scoped data.
_WRITE_OPS = {"create", "get_or_create", "update", "rewrite", "delete"}

# Control-plane (authorization) entities — "keys to the kingdom" (ADR-035 P1.5 / A1).
# They carry NO company_id, so without this they fall into the `non_tenant_scoped`
# pass-through and ANY caller could grant themselves a role/policy. Until the
# `access.*` permission layer + no-self-elevation invariant exist (P2), only the
# SYSTEM principal may write them; everyone else is fail-CLOSED (deny in enforce,
# would-deny in shadow). NOTE: CompanyEmployeeRole / CompanyEmployee.role_id
# self-elevation is tenant-scoped and deferred to P2 (needs access.* + amplification check).
_CONTROL_PLANE_ENTITIES = {"RoleBinding", "Role", "Policy", "RolePolicy"}


def _is_superadmin(principal: Principal) -> bool:
    return bool(
        principal.extra.get("is_superadmin")
        or "superadmin" in (principal.roles or [])
    )


def _is_privileged(principal: Principal) -> bool:
    if principal.extra.get("is_system") or "system" in (principal.roles or []):
        return True
    # Superadmin has GLOBAL visibility/write access in the platform console,
    # but impersonation must still narrow them to the chosen company.
    return _is_superadmin(principal) and not principal.extra.get("is_impersonating")


def _rbac_mode() -> str:
    """RBAC enforcement mode (env-driven, read per request — cheap):

    - "off"     : no checks at all (legacy behavior).
    - "shadow"  : compute the decision and LOG would-deny, but always ALLOW and
                  never modify the request (safe to deploy; nothing breaks).
    - "enforce" : deny on violation + inject tenant guards into update/delete.

    Default is "shadow": closing the cross-tenant write hole is a two-step
    rollout (build+observe, then flip) because some callers (e.g. the residence
    frontend, seeds) do not yet authenticate. See ADR-034.
    """
    return os.environ.get("RBAC_ENFORCE", "shadow").strip().lower()


# Модулі, які щит мутацій вважає ОБЛІКОВИМИ (ADR platform/018). Дані, не шляхи:
# модуль виводиться з сервісу-власника сутності (`_MODULE_BY_SERVICE`), тож
# нова фінансова сутність потрапляє під щит автоматично — списку ендпоінтів,
# який можна забути дописати, не існує.
_SHIELDED_MODULES = {
    m.strip() for m in
    os.environ.get("RBAC_SHIELDED_MODULES", "finance").split(",")
    if m.strip()
}


def _shield_mode() -> str:
    """Щит мутацій на облікових поверхнях (ADR platform/018), окремий від
    `RBAC_ENFORCE` і читається per-request.

    - "on"  (типово): ролева вісь ВИРІШУЄ на модулях зі `_SHIELDED_MODULES`.
    - "off"                : повернення до поведінки до W173, без правок коду —
                             саме це робить рішення «відмінюваним».

    🔑 Прапорець СВІЙ, а не `RBAC_ENFORCE=enforce`. Глобальний флип увімкнув би
    ще й company-вісь для АНОНІМА, у якого `company_ids == []` → відмова на
    КОЖЕН запис. А анонімом ходять 12 flows, вітрина dispatcher-site і два
    живі боти (`dispatcher-user`/`dispatcher-master`). Щит мусив вміти стати
    окремо від того флипа — інакше «безпека» вимикає роботу.
    """
    return os.environ.get("RBAC_MUTATION_SHIELD", "on").strip().lower()


def _anon_write_mode() -> str:
    """Режим АНОНІМНОГО запису сутностей (W185, залишок W173), per-request.

    - "allow" : як до W185 — анонім пише нефінансові (і фінансові) сутності мовчки.
    - "log"   (типово): пише, але КОЖЕН анонімний запис лягає в лог
                `[RBAC-anon-write]` з адресою (IP, шлях, user-agent, сутність,
                операція) — матеріал для рішення «кого ще треба перевести на
                токен» перед флипом у deny.
    - "deny"  : анонімний запис сутностей → 403 (укр. відмова).

    🔑 Двофазність: код deny готовий і покритий тестом, але ТИПОВО стоїть log —
    прод-боти ще ходять анонімно (сервіс-токен ботів лише з'явився,
    `GATEWAY_BOT_SERVICE_TOKEN`). Флип — після розкатки токенів на прод-боти й
    розбору журналу log. Воркфлоу (`/workflow`, `/actions`) цей режим лише
    ЛОГУЄ і не закриває: ними ходить публічна вітрина, у якої секрету бути
    не може — для неї потрібен окремий механізм (капча/підпис заявки), не токен.
    """
    v = os.environ.get("RBAC_ANON_WRITE", "log").strip().lower()
    return v if v in ("allow", "log", "deny") else "log"


# Service-bot principal scope (configured per application via
# `configure_service_bot_scope()`):
#   mutations: entity -> {op: None | frozenset(allowed data fields)}
#   workflows: frozenset("service.workflow_name")
_SERVICE_BOT_SCOPE: dict = {
    "mutations": {},
    "workflows": frozenset(),
}


def configure_service_bot_scope(
    mutations: dict[str, dict[str, frozenset[str] | None]] | None = None,
    workflows: set[str] | frozenset[str] | None = None,
) -> None:
    """Configure allowed mutations and workflows for service_bot principals."""
    if mutations is not None:
        _SERVICE_BOT_SCOPE["mutations"] = dict(mutations)
    if workflows is not None:
        _SERVICE_BOT_SCOPE["workflows"] = frozenset(workflows)


def _is_service_bot(principal: Principal) -> bool:
    return bool(principal.extra.get("is_service_bot")
                or "service_bot" in (principal.roles or []))


def service_bot_allows_mutation(entity: str, op: str, data: dict | None) -> tuple[bool, str]:
    """(дозволено?, причина) для запису сервіс-принципалом ботів."""
    ops = _SERVICE_BOT_SCOPE["mutations"].get(entity)
    if not ops or op not in ops:
        return False, f"{entity}.{op}"
    allowed_fields = ops[op]
    if allowed_fields is not None:
        extra = sorted(set((data or {}).keys()) - set(allowed_fields))
        if extra:
            return False, f"{entity}.{op}:fields={','.join(extra)}"
    return True, f"{entity}.{op}"


def _log_anonymous(kind: str, target: str, principal: Principal) -> None:
    ex = principal.extra or {}
    logger.warning(
        "[RBAC-anon-write] %s %s ip=%s path=%s ua=%s",
        kind, target, ex.get("client_ip"), ex.get("request_path"),
        (ex.get("user_agent") or "")[:120],
    )


# Default entity -> module taxonomy (extendable per project via `configure_module_map`).
_MODULE_BY_SERVICE: dict[str, str] = {
    "accounting": "finance", "billing": "finance", "payroll": "finance",
    "fiscal": "finance", "agreements": "finance",
    "hr": "hr",
    "orders": "sales", "booking": "sales", "delivery": "sales",
    "warehouse": "warehouse",
    "property": "ops",
    "access_control": "access", "parking": "access", "events": "access", "vehicle": "access",
    "company": "config", "person": "config", "catalogue": "config",
    "relations": "config", "iam": "config", "integrations": "config",
}


def configure_module_map(mapping: dict[str, str], *, replace: bool = False) -> None:
    """Register or override service -> RBAC module mapping for the host application."""
    if replace:
        _MODULE_BY_SERVICE.clear()
    _MODULE_BY_SERVICE.update(mapping)

# Mutation op → coarse action (post/approve are domain verbs added later).
_OP_TO_ACTION = {"create": "write", "get_or_create": "write", "update": "write",
                 "rewrite": "write", "delete": "delete"}


def module_of(entity_def: dict) -> str:
    return _MODULE_BY_SERVICE.get((entity_def or {}).get("service"), "other")


@dataclass
class PermissionDecision:
    allow: bool
    reason: str
    module: str = ""


def _statement_matches(stmt: dict, module: str, action: str) -> bool:
    domains = stmt.get("domains") or stmt.get("resources") or []
    actions = stmt.get("actions") or []
    dom_ok = "*" in domains or module in domains
    act_ok = "*" in actions or action in actions
    return dom_ok and act_ok


def evaluate_permission(principal: Principal, entity: str, action: str,
                        graph: dict) -> PermissionDecision:
    """Resolve the DOMAIN×ACTION axis (ADR-035 P2) from the principal's grants
    (RoleBinding→Role→Policy statements, loaded in P1a). DENY-precedence;
    default-deny. Tenant/sub/row axes are evaluated elsewhere — this is ONLY the
    'may this role touch this module with this action' question.

    NOTE: used in SHADOW (observation/logging) until P3; does not yet alter
    MutationDecision.allow."""
    if _is_privileged(principal):
        reason = "system" if principal.extra.get("is_system") or "system" in (principal.roles or []) else "superadmin"
        return PermissionDecision(True, reason, "")
    module = module_of(graph.get("entities", {}).get(entity, {}) or {})
    grants = principal.extra.get("grants") or []
    if not grants:
        return PermissionDecision(False, "no_grants", module)
    matched_allow = None
    for g in grants:
        for pol in (g.get("policies") or []):
            effect = str(pol.get("effect") or "ALLOW").upper()
            for stmt in (pol.get("statements") or []):
                if _statement_matches(stmt, module, action):
                    if effect == "DENY":
                        return PermissionDecision(False, f"deny:{g.get('role')}:{module}", module)
                    matched_allow = g.get("role")
    if matched_allow:
        return PermissionDecision(True, f"allow:{matched_allow}:{module}.{action}", module)
    return PermissionDecision(False, f"no_permission:{module}.{action}", module)


@dataclass
class ShieldDecision:
    """Вердикт щита мутацій (ADR platform/018). `allow=False` → 403."""
    allow: bool
    code: str = ""          # машинний код відмови
    message: str = ""       # укр. текст для людини
    module: str = ""
    reason: str = ""        # технічна причина, у лог (не користувачу)


# Коди відмов → укр. тексти. Дані поруч із кодом, а не розкидані по місцях
# підняття помилки: відмова читається однаково, звідки б не прилетіла.
# Відмови «не визначено контекст» → код rbac_no_company (решта → rbac_cross_company).
_NO_CONTEXT_REASONS = frozenset({"create_no_tenant_context", "write_no_tenant_context"})

_SHIELD_MESSAGES = {
    "rbac_cross_company": (
        "Відмовлено: запис до чужої компанії. "
        "Ви можете змінювати дані лише тих компаній, до яких маєте доступ."
    ),
    "rbac_no_company": (
        "Відмовлено: не визначено компанію, від імені якої виконується запис."
    ),
    "rbac_forbidden_module": (
        "Відмовлено: ця дія належить до обліку та фінансів. "
        "Потрібні права бухгалтера або адміністратора компанії."
    ),
    "anon_write_denied": (
        "Відмовлено: запис без входу в систему заборонено. "
        "Увійдіть у систему або зверніться до адміністратора."
    ),
    "service_bot_out_of_scope": (
        "Відмовлено: сервісному обліковому запису ботів ця дія не дозволена."
    ),
}


def evaluate_mutation_shield(principal: Principal, entity: str, action: str,
                             graph: dict) -> ShieldDecision:
    """Ролева вісь ЯК РІШЕННЯ на облікових поверхнях (ADR platform/018).

    Відрізняється від `evaluate_permission` не логікою, а статусом: та сама
    оцінка, але її вердикт доходить до відповіді. Звужено навмисно — лише
    модулі зі `_SHIELDED_MODULES` (старт: `finance`). Решта в цій хвилі
    тримається company-віссю, як і трималась.

    🪤 АНОНІМ. Щит НЕ чіпає `principal.id is None`: у нього нема і не може
    бути грантів, тож будь-яка перевірка ролі = тотальна відмова. Аноніму
    лишається РІВНО сьогоднішній обсяг (нефінансові сутності: заявки ботів,
    flows) — не ширше й не вужче. Закривати анонімний запис цілком — окреме
    рішення власника: спершу ботам треба сервіс-роль, інакше живий будинок
    лишиться без заявок.
    """
    if _shield_mode() == "off":
        return ShieldDecision(True, reason="shield_off")
    if principal.id is None:
        return ShieldDecision(True, reason="anonymous_out_of_scope")
    if _is_service_bot(principal):
        # Обсяг бота вирішує `check_mutation_access` (сутність×операція×поля).
        return ShieldDecision(True, reason="service_bot_scoped")
    if _is_privileged(principal):
        return ShieldDecision(True, reason="privileged")

    entity_def = (graph.get("entities", {}) or {}).get(entity, {}) or {}
    module = module_of(entity_def)
    if module not in _SHIELDED_MODULES:
        return ShieldDecision(True, module=module, reason="module_not_shielded")

    perm = evaluate_permission(principal, entity, action, graph)
    if perm.allow:
        return ShieldDecision(True, module=module, reason=perm.reason)
    return ShieldDecision(
        False,
        code="rbac_forbidden_module",
        message=_SHIELD_MESSAGES["rbac_forbidden_module"],
        module=module,
        reason=perm.reason,
    )


def evaluate_workflow_shield(principal: Principal, service: str,
                             workflow_name: str, graph: dict) -> ShieldDecision:
    """Щит на ДЕНЕЖНИХ воркфлоу (ADR platform/018).

    🔴 Найбільша діра замеру W173: `proxy_workflow` не мав принципала ВЗАГАЛІ —
    ні залежності, ні перевірки. Тобто `/query` хоч рахував вердикт (і
    викидав), а `/workflow/*` не рахував нічого: проведення, нарахування й
    оплати були відкриті будь-кому, хто знає ім'я воркфлоу.

    Класифікація — ДАНІ, не список шляхів: модуль береться з того ж
    `_MODULE_BY_SERVICE`, що й для сутностей. Новий фінансовий воркфлоу
    потрапляє під щит автоматично, бо живе у фінансовому сервісі.

    🪤 Аноніма не чіпаємо — рівно з тієї ж причини, що і в мутаціях: ним
    ходять боти й flows. Власник вирішує окремо.
    """
    if _shield_mode() == "off":
        return ShieldDecision(True, reason="shield_off")
    if principal.id is None:
        if _anon_write_mode() == "log":
            _log_anonymous("workflow", f"{service}.{workflow_name}", principal)
        return ShieldDecision(True, reason="anonymous_out_of_scope")
    if _is_service_bot(principal):
        key = f"{service}.{workflow_name}"
        if key in _SERVICE_BOT_SCOPE["workflows"]:
            return ShieldDecision(True, reason=f"service_bot:{key}")
        return ShieldDecision(False, "service_bot_out_of_scope",
                              _SHIELD_MESSAGES["service_bot_out_of_scope"],
                              _MODULE_BY_SERVICE.get(service, "other"),
                              f"service_bot_out_of_scope:{key}")
    if _is_privileged(principal):
        return ShieldDecision(True, reason="privileged")

    module = _MODULE_BY_SERVICE.get(service, "other")
    if module not in _SHIELDED_MODULES:
        return ShieldDecision(True, module=module, reason="module_not_shielded")

    # Воркфлоу — це дія над обліком; читання через воркфлоу теж міняє стан
    # рідко, але право питаємо як на запис (консервативно).
    grants = principal.extra.get("grants") or []
    if not grants:
        return ShieldDecision(False, "rbac_forbidden_module",
                              _SHIELD_MESSAGES["rbac_forbidden_module"],
                              module, "no_grants")
    for action in ("write", "post"):
        for g in grants:
            for pol in (g.get("policies") or []):
                effect = str(pol.get("effect") or "ALLOW").upper()
                for stmt in (pol.get("statements") or []):
                    if _statement_matches(stmt, module, action):
                        if effect == "DENY":
                            return ShieldDecision(
                                False, "rbac_forbidden_module",
                                _SHIELD_MESSAGES["rbac_forbidden_module"],
                                module, f"deny:{g.get('role')}")
                        return ShieldDecision(
                            True, module=module,
                            reason=f"allow:{g.get('role')}:{module}.{action}")
    return ShieldDecision(False, "rbac_forbidden_module",
                          _SHIELD_MESSAGES["rbac_forbidden_module"],
                          module, f"no_permission:{module}:{workflow_name}")


@dataclass
class MutationDecision:
    """Decision for a single mutation/transaction-step (ADR-034 Ф3)."""
    allow: bool                    # final (mode-applied) — router raises 403 if False
    guard_filters: dict           # merge into mutation.filters (enforce only)
    inject_data: dict             # merge into mutation.data (enforce only; forces tenant key)
    reason: str
    would_deny: bool              # raw decision before mode (for shadow logging/metrics)
    mode: str


@dataclass
class IAMScope:
    """A single scope restriction from IAM."""
    field: str
    op: str
    values: list[Any]


@dataclass
class IAMResponse:
    """
    Response from IAM access check.

    Contains:
    - allow: Whether the action is allowed
    - scopes: Mandatory filter restrictions (e.g., rc_id IN [1,2,3])
    - field_masks: Fields to hide per entity
    - relation_masks: Relations to hide per entity
    """
    allow: bool = True
    scopes: list[IAMScope] = field(default_factory=list)
    field_masks: dict[str, list[str]] = field(default_factory=dict)  # entity -> hidden fields
    relation_masks: dict[str, list[str]] = field(default_factory=dict)  # entity -> hidden relations


class IAMService:
    """
    IAM service for access control.

    MVP Implementation:
    - Allows all requests
    - Returns rc_ids from principal as scopes for direct strategy

    Production would:
    - Check roles and permissions
    - Return appropriate scopes and masks
    """

    async def check_access(
        self,
        principal: Principal,
        action: str,
        entity: str,
        graph: dict,
    ) -> IAMResponse:
        """
        Check if principal can perform action on entity.

        Args:
            principal: The authenticated user/service
            action: The action being performed (query, create, update, delete)
            entity: The entity being accessed
            graph: The supergraph schema (to check access definitions)

        Returns:
            IAMResponse with allow/deny and any restrictions
        """
        # MVP: Allow all requests
        # In production, check roles/permissions here

        # Get entity access definition
        entity_def = graph.get("entities", {}).get(entity, {})

        scopes = self.resolve_scopes(principal, entity_def)

        # P2 read-path permission OBSERVATION (shadow): for AUTHENTICATED principals
        # (skip anonymous — no grants = pure noise), log what the role/policy layer
        # WOULD deny on read. allow stays True (behavior-neutral). Reads are the
        # bigger leak surface (adversarial B-class), so this completes the
        # domain×action axis symmetrically with the write path. (ADR-035 P2)
        try:
            if principal.id is not None and not _is_privileged(principal):
                perm = evaluate_permission(principal, entity, "read", graph)
                if not perm.allow:
                    logger.warning(
                        "[RBAC-perm] would-deny read %s (principal=%s, module=%s): %s",
                        entity, principal.id, perm.module, perm.reason,
                    )
        except Exception:  # noqa: BLE001 — observation must never break reads
            pass

        return IAMResponse(
            allow=True,
            scopes=scopes,
            field_masks={},
            relation_masks={},
        )

    def resolve_scopes(self, principal: Principal,
                       entity_def: dict) -> list[IAMScope]:
        """Tenant scope(s) for ONE entity against the principal. The scope SHAPE
        depends on the entity's OWN AccessConfig — Company scopes by id,
        Property by managed_property_ids — so callers handling multi-entity
        plans (relation expansion) MUST resolve per entity, never reuse the
        root's scopes (that turns Company.id∈[4] into Property.id∈[4] and
        silently hides every related row — the КАН-ЖК sidebar bug).

        "composite" = ordered strategies, first that resolves for THIS
        principal wins (admin→company_id; manager→property), so no regression:
        company_id scope covers all subjects (ADR-035 P4-fin)."""
        access_def = (entity_def or {}).get("access", {}) or {}
        tenant_strategy = access_def.get("tenant_strategy", "none")
        scopes: list[IAMScope] = []
        if _is_privileged(principal):
            return scopes
        if tenant_strategy == "composite":
            for sub in (access_def.get("strategies") or []):
                sub_scopes = self._scopes_for_strategy(sub, principal, entity_def)
                if sub_scopes:
                    scopes.extend(sub_scopes)
                    break
        elif tenant_strategy in ("direct", "via_relations"):
            scopes.extend(self._scopes_for_strategy(access_def, principal, entity_def))
        return scopes

    def _scopes_for_strategy(self, sdef: dict, principal: Principal,
                             entity_def: dict) -> list[IAMScope]:
        """Resolve the IAMScope(s) for ONE strategy dict against the principal.
        Returns [] when this strategy doesn't apply (caller tries the next one in
        a composite). Schism-cast via _cast_ids."""
        out: list[IAMScope] = []
        strat = sdef.get("tenant_strategy", "none")
        fields = entity_def.get("fields", {})

        if strat == "direct":
            tenant_field = sdef.get("tenant_field", "rc_id")
            values = []
            if tenant_field == "rc_id" and principal.rc_ids:
                values = principal.rc_ids
            elif tenant_field in ("company_id", "id") and principal.extra.get("company_ids"):
                values = principal.extra["company_ids"]
            # Only emit if the entity actually HAS this column — else a composite's
            # direct leg would inject a guard on a missing column (SQL error). This
            # lets composite([direct(company_id), via_relations(...)]) fall through
            # cleanly on entities without company_id (e.g. Contract).
            if values and tenant_field not in fields:
                values = []
            if values:
                ftype = (fields.get(tenant_field) or {}).get("type")
                out.append(IAMScope(field=tenant_field, op="in",
                                    values=self._cast_ids(values, ftype)))

        elif strat == "via_relations":
            if not principal.extra.get("is_system"):
                tenant_field = sdef.get("tenant_field", "id")
                ids = principal.extra.get("managed_property_ids") or []
                if ids:
                    ftype = (fields.get(tenant_field) or {}).get("type")
                    out.append(IAMScope(field=tenant_field, op="in",
                                        values=self._cast_ids(ids, ftype)))
                    # polymorphic: pin the discriminator (E9 id-collision guard)
                    tf, tv = sdef.get("type_field"), sdef.get("type_values")
                    if tf and tv:
                        out.append(IAMScope(field=tf, op="in", values=list(tv)))
        return out

    def _resolve_tenant_field(self, entity_def: dict) -> tuple[str | None, str | None]:
        """Return (tenant_field, field_type). Prefers the entity's declared
        AccessConfig.tenant_field; falls back to a 'company_id' column if present.
        Returns (None, None) for non-tenant-scoped (shared core) entities."""
        access_def = entity_def.get("access", {}) or {}
        fields = entity_def.get("fields", {}) or {}
        tf = access_def.get("tenant_field")
        if not tf:
            tf = "company_id" if "company_id" in fields else None
        if not tf:
            return None, None
        ftype = (fields.get(tf) or {}).get("type")
        return tf, ftype

    @staticmethod
    def _cast_ids(values: list, ftype: str | None) -> list:
        """Cast tenant ids to the column type (company_id String-vs-Integer
        schism — ADR-034). Guards hit SQL, so the type must match the column."""
        if ftype == "string":
            return [str(v) for v in values]
        if ftype in ("int", "integer", "number"):
            out = []
            for v in values:
                s = str(v).lstrip("-")
                if s.isdigit():
                    out.append(int(v))
            return out
        return list(values)

    @staticmethod
    def _same_tenant(target: Any, company_ids: list) -> bool:
        """Type-agnostic membership (compare as strings to bridge the schism)."""
        return str(target) in {str(c) for c in company_ids}

    def check_mutation_access(
        self,
        principal: Principal,
        mutation: Any,   # EntityMutation | TransactionStep (duck-typed)
        graph: dict,
    ) -> MutationDecision:
        """Authorize a write (create/update/rewrite/delete) against the
        principal's tenant scope. Deny-by-default for tenant-scoped entities;
        shared (non-tenant) entities pass through pending ReBAC (Ф4).

        Closes the cross-tenant WRITE hole (OWASP API1/BOLA): a caller may only
        mutate rows in companies they belong to; company_id is taken from the
        authenticated principal, NEVER trusted from the request body."""
        mode = _rbac_mode()
        if mode == "off":
            return MutationDecision(True, {}, {}, "rbac_off", False, mode)

        try:
            op = getattr(mutation, "operation", None)
            entity = getattr(mutation, "entity", None)
            if op not in _WRITE_OPS:
                return MutationDecision(True, {}, {}, "non_write", False, mode)

            # System/service principal (seeds, workers, internal) — bypass.
            if principal.extra.get("is_system") or "system" in (principal.roles or []):
                return MutationDecision(True, {}, {}, "system", False, mode)

            # W185: сервіс-принципал ботів — РІВНО свій обсяг, незалежно від
            # режиму (новий принципал, легасі-обсягу в нього нема). У межах
            # обсягу — як анонім до W185: без tenant-гарду (боти обслуговують
            # багато компаній), бо company-вісь для нього порожня.
            data_in = getattr(mutation, "data", None) or {}
            if _is_service_bot(principal):
                ok, why = service_bot_allows_mutation(entity, op, data_in)
                if ok:
                    return MutationDecision(True, {}, {}, f"service_bot:{why}", False, mode)
                return MutationDecision(
                    False, {}, {}, f"service_bot_out_of_scope:{why}", True, mode)

            # W185: анонімний запис — режим RBAC_ANON_WRITE (типово log).
            if principal.id is None:
                anon = _anon_write_mode()
                if anon == "deny":
                    return MutationDecision(
                        False, {}, {}, f"anon_write_denied:{entity}.{op}", True, mode)
                if anon == "log":
                    _log_anonymous(op, entity, principal)

            # Control-plane (authz) entities — fail-CLOSED for non-system (ADR-035 P1.5/A1).
            # Closes self-grant of RoleBinding/Role/Policy before the access.* layer exists.
            if entity in _CONTROL_PLANE_ENTITIES:
                if mode == "enforce":
                    return MutationDecision(False, {}, {}, "control_plane_requires_grant", True, mode)
                return MutationDecision(True, {}, {}, "control_plane_requires_grant", True, mode)

            if _is_privileged(principal):
                return MutationDecision(True, {}, {}, "superadmin", False, mode)

            entity_def = graph.get("entities", {}).get(entity, {}) or {}
            access_def = entity_def.get("access", {}) or {}
            data = getattr(mutation, "data", {}) or {}

            raw_allow = True
            guard: dict = {}
            inject: dict = {}

            if access_def.get("tenant_strategy") == "via_relations":
                # W205 (Дірка-9): належність резолвиться ТИМ САМИМ резолвером,
                # що й READ — не порівнянням id об'єкта з id компанії.
                raw_allow, reason, guard = self._via_relations_write(
                    op, access_def, entity_def, principal, data)
            else:
                tenant_field, ftype = self._resolve_tenant_field(entity_def)
                if not tenant_field:
                    # Shared core entity (Person/Vehicle/...) — not company
                    # scoped. Real protection is ReBAC (Ф4); pass through for now.
                    return MutationDecision(True, {}, {}, "non_tenant_scoped", False, mode)
                raw_allow, reason, guard, inject = self._direct_write(
                    op, tenant_field, ftype, principal, data)

            would_deny = not raw_allow

            # ── Щит мутацій, вісь КОМПАНІЇ (ADR platform/018) ──────────────
            # Той самий розрахунок, що вже стоїть вище, але вердикт доходить
            # до відповіді — для АУТЕНТИФІКОВАНОГО принципала й незалежно від
            # `RBAC_ENFORCE`. Аноніма не чіпаємо (див. `evaluate_mutation_shield`):
            # у нього `company_ids == []`, і будь-яка перевірка тут відмовила б
            # кожному flow, вітрині й обом ботам.
            if (mode != "enforce" and _shield_mode() != "off"
                    and principal.id is not None and would_deny):
                code = ("rbac_no_company"
                        if reason in _NO_CONTEXT_REASONS
                        else "rbac_cross_company")
                return MutationDecision(
                    False, {}, {}, f"{code}:{reason}", True, mode)

            # Аутентифікований і дозволений — гард усе одно ставимо, щоб
            # update/delete не виходили за межі своїх компаній.
            if (mode != "enforce" and _shield_mode() != "off"
                    and principal.id is not None):
                return MutationDecision(True, guard, inject, reason, False, mode)

            if mode == "enforce":
                if would_deny:
                    return MutationDecision(False, {}, {}, reason, True, mode)
                return MutationDecision(True, guard, inject, reason, False, mode)
            # shadow: never block, never modify the request — only flag for logging
            return MutationDecision(True, {}, {}, reason, would_deny, mode)

        except Exception as exc:  # noqa: BLE001
            # A bug here must not brick ALL writes — fail-open with a loud log.
            # (Harden to fail-closed-in-enforce once stable.)
            logger.warning("[RBAC] check_mutation_access fail-open: %s", exc)
            return MutationDecision(True, {}, {}, f"error:{exc}", False, mode)

    def _direct_write(self, op: str, tenant_field: str, ftype: str | None,
                      principal: Principal, data: dict) -> tuple[bool, str, dict, dict]:
        """Company-вісь для direct / composite / fallback-company_id сутностей.
        Логіка до W205 — перенесена без змін (регресія байт-у-байт)."""
        company_ids = list(principal.extra.get("company_ids") or [])
        raw_allow = True
        guard: dict = {}
        inject: dict = {}
        if op in ("create", "get_or_create"):
            target = data.get(tenant_field)
            if target is not None:
                if self._same_tenant(target, company_ids):
                    reason = "create_in_tenant"
                else:
                    raw_allow, reason = False, "cross_tenant_create"
            elif len(company_ids) == 1:
                inject = {tenant_field: self._cast_ids(company_ids, ftype)[0]}
                reason = "create_inject_tenant"
            elif not company_ids:
                raw_allow, reason = False, "create_no_tenant_context"
            else:
                raw_allow, reason = False, "create_ambiguous_tenant"
        else:  # update / rewrite / delete
            if not company_ids:
                raw_allow, reason = False, "write_no_tenant_context"
            else:
                guard = {f"{tenant_field}__in": self._cast_ids(company_ids, ftype)}
                reason = "write_scoped_to_tenant"
        return raw_allow, reason, guard, inject

    def _via_relations_write(self, op: str, access_def: dict, entity_def: dict,
                             principal: Principal, data: dict) -> tuple[bool, str, dict]:
        """W205 (Дірка-9): WRITE для `AccessConfig.via_relations` — та сама
        семантика, що й READ. Скоупи беруться з `_scopes_for_strategy` (один
        резолвер на обидва шляхи): `tenant_field ∈ managed_property_ids` +
        пін `type_field ∈ type_values`.

        create/get_or_create: кожне поле скоупу в `data` мусить потрапити у
          значення скоупу. Сутність-вузол (tenant_field == "id", Property) ще
          не має id — її належність визначає `parent_id` (нова дитина керованого
          вузла потрапляє в кероване піддерево — саме так його бачить READ).
          Нічого НЕ підставляємо (id об'єкта не виводиться з компанії).
        update/rewrite/delete: гард = скоупи як `field__in`; якщо `data`
          переносить рядок (змінює поле скоупу) — нове значення теж у скоупі.

        FAIL-CLOSED: нема скоупу (компанія без ЖК, резолв упав → []), нема
        цілі, чужий тип, чужий об'єкт, будь-який виняток → відмова."""
        try:
            scopes = self._scopes_for_strategy(access_def, principal, entity_def)
            if not scopes:
                return False, ("create_no_tenant_context"
                               if op in ("create", "get_or_create")
                               else "write_no_tenant_context"), {}
            is_create = op in ("create", "get_or_create")
            for sc in scopes:
                allowed = {str(v) for v in sc.values}
                key = sc.field
                if is_create and key == "id":
                    key = "parent_id"          # вузол якориться на батьківському
                if key in data:
                    val = data.get(key)
                    if val is None or str(val) not in allowed:
                        return False, ("create_via_relations_out_of_scope" if is_create
                                       else "write_via_relations_out_of_scope"), {}
                elif is_create:
                    return False, "create_via_relations_no_target", {}
                if not is_create and key == "id" and "parent_id" in data:
                    # перенесення вузла під чужого батька = вихід із піддерева
                    pv = data.get("parent_id")
                    if pv is None or str(pv) not in allowed:
                        return False, "write_via_relations_out_of_scope", {}
            if is_create:
                return True, "create_via_relations_in_scope", {}
            guard = {f"{sc.field}__{sc.op}": list(sc.values) for sc in scopes}
            return True, "write_via_relations_scoped", guard
        except Exception as exc:  # noqa: BLE001 — fail-CLOSED на цій осі
            logger.warning("[RBAC] via_relations write resolve failed (deny): %s", exc)
            return False, "write_via_relations_resolve_error", {}


# Global IAM service instance
iam_service = IAMService()

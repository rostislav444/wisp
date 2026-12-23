"""Pure graph and tree builders for IAM visualization responses."""

from __future__ import annotations

from typing import Any


def _scope_suffix(binding: dict) -> str:
    if not binding.get("scope_type"):
        return ""
    return f" @ {binding['scope_type']}:{binding['scope_id']}"


def build_binding_graph(
    bindings: list[dict], roles: list[dict]
) -> tuple[list[dict], list[dict]]:
    """Convert role bindings into React Flow nodes and edges."""
    nodes: list[dict] = []
    edges: list[dict] = []
    seen_users: set[str] = set()
    seen_nodes: set[str] = set()
    seen_edges: set[str] = set()

    for binding in bindings:
        user = binding.get("user") or {}
        role = binding.get("role") or {}
        user_node_id = f"user_{user['id']}"
        if user_node_id not in seen_users:
            nodes.append({
                "id": user_node_id,
                "type": "user",
                "data": {"label": user.get("username", f"User {user['id']}"), "email": user.get("email")},
                "position": {"x": 100, "y": len(seen_users) * 150},
            })
            seen_users.add(user_node_id)

        role_binding_id = f"role_{role['id']}_binding_{binding['id']}"
        nodes.append({
            "id": role_binding_id,
            "type": "role",
            "data": {
                "label": f"{role.get('name')}{_scope_suffix(binding)}",
                "scope_type": binding.get("scope_type"),
                "scope_id": binding.get("scope_id"),
            },
            "position": {"x": 400, "y": len(edges) * 100},
        })
        edges.append({
            "id": f"edge_{binding['id']}",
            "source": user_node_id,
            "target": role_binding_id,
            "type": "default",
            "animated": False,
        })

        role_full = next((r for r in roles if r["id"] == role["id"]), None)
        for policy in (role_full or {}).get("policies", []):
            policy_node_id = f"policy_{policy['id']}"
            if policy_node_id not in seen_nodes:
                nodes.append({
                    "id": policy_node_id,
                    "type": "policy",
                    "data": {
                        "label": policy.get("name"),
                        "effect": policy.get("effect"),
                        "statements": policy.get("statements", []),
                    },
                    "position": {"x": 700, "y": len(nodes) * 80},
                })
                seen_nodes.add(policy_node_id)
            edge_id = f"edge_role_{role['id']}_policy_{policy['id']}"
            if edge_id not in seen_edges:
                edges.append({
                    "id": edge_id,
                    "source": role_binding_id,
                    "target": policy_node_id,
                    "type": "default",
                    "animated": False,
                })
                seen_edges.add(edge_id)

    return nodes, edges


def build_iam_tree(bindings: list[dict], roles: list[dict]) -> list[dict]:
    """Convert role bindings into a nested User -> Role -> Policy -> Statement tree."""
    users_map: dict[int, dict[str, Any]] = {}
    for binding in bindings:
        user = binding.get("user") or {}
        uid = user["id"]
        users_map.setdefault(
            uid,
            {"id": uid, "username": user.get("username"), "email": user.get("email"), "bindings": []},
        )["bindings"].append(binding)

    return [
        {
            "type": "user",
            "label": f"User: {user_data['username']} ({user_data['email']})",
            "children": [_build_role_tree_node(b, roles) for b in user_data["bindings"]],
        }
        for user_data in users_map.values()
    ]


def build_roles_graph(roles_orm) -> tuple[list[dict], list[dict]]:
    """Convert ORM Role instances with policies into React Flow nodes and edges."""
    nodes: list[dict] = []
    edges: list[dict] = []
    seen_nodes: set[str] = set()
    seen_edges: set[str] = set()

    for idx, role in enumerate(roles_orm):
        role_node_id = f"role_{role.id}"
        nodes.append({
            "id": role_node_id,
            "type": "role",
            "data": {"label": role.name, "description": role.description, "type": "role"},
            "position": {"x": 100, "y": idx * 200},
        })
        for policy in role.policies:
            policy_node_id = f"policy_{policy.id}"
            if policy_node_id not in seen_nodes:
                nodes.append({
                    "id": policy_node_id,
                    "type": "policy",
                    "data": {
                        "label": policy.name,
                        "effect": policy.effect,
                        "statements_count": len(policy.statements),
                        "statements": policy.statements,
                        "type": "policy",
                    },
                    "position": {"x": 500, "y": len(nodes) * 100},
                })
                seen_nodes.add(policy_node_id)
            edge_id = f"edge_{role.id}_{policy.id}"
            if edge_id not in seen_edges:
                edges.append({
                    "id": edge_id,
                    "source": role_node_id,
                    "target": policy_node_id,
                    "type": "default",
                    "animated": False,
                })
                seen_edges.add(edge_id)
    return nodes, edges


def _build_role_tree_node(binding: dict, roles: list[dict]) -> dict[str, Any]:
    role = binding.get("role") or {}
    role_full = next((r for r in roles if r["id"] == role["id"]), None)
    return {
        "type": "role",
        "label": f"Role: {role.get('name')}{_scope_suffix(binding)}",
        "children": [
            _build_policy_tree_node(p) for p in (role_full or {}).get("policies", [])
        ],
    }


def _build_policy_tree_node(policy: dict) -> dict[str, Any]:
    statement_nodes = [
        {
            "type": "statement",
            "label": f"Statement {idx + 1}",
            "children": [
                {"type": "detail", "label": f"Actions: {', '.join(stmt.get('actions', []))}"},
                {"type": "detail", "label": f"Resources: {', '.join(stmt.get('resources', []))}"},
                {"type": "detail", "label": f"Conditions: {stmt.get('conditions') or 'None'}"},
            ],
        }
        for idx, stmt in enumerate(policy.get("statements", []))
    ]
    return {
        "type": "policy",
        "label": f"Policy: {policy.get('name')} ({policy.get('effect')})",
        "children": statement_nodes,
    }

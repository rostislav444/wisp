<p align="center">
  <img src="assets/wisp-logo.jpg" alt="Wisp Logo" width="140" />
</p>

<h1 align="center">Wisp</h1>

<p align="center">
  <strong>JSON Query DSL, built-in Alembic migrations, transactional workflows &amp; typed React client for FastAPI monoliths and microservices.</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.9%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.9+" />
  <img src="https://img.shields.io/badge/FastAPI-0.100%2B-009688?style=flat-square&logo=fastapi&logoColor=white" alt="FastAPI" />
  <img src="https://img.shields.io/badge/TypeScript-5.3%2B-3178C6?style=flat-square&logo=typescript&logoColor=white" alt="TypeScript" />
  <img src="https://img.shields.io/badge/license-MIT-E51B23?style=flat-square" alt="MIT License" />
</p>

---

**Wisp** (currently published under `supergraph` / `@supergraph/use-supergraph` v0.2.0) replaces GraphQL Federation boilerplate with a single JSON query protocol, zero-hop in-process monolith execution, first-class SQLAlchemy/Alembic migrations, and end-to-end TypeScript codegen.

## Monorepo Structure

| Package | Stack | Responsibility |
| --- | --- | --- |
| [`wisp-core/`](wisp-core) | Python · FastAPI · SQLAlchemy · Alembic | Monolith app builder, JSON Query DSL, IAM/RBAC guards, built-in migrations engine, workflows, Redis signals, WebSockets, visual Playground |
| [`wisp-frontend/`](wisp-frontend) | TypeScript · React | Framework-agnostic client (`query`, `mutate`, `transact`, `runAction`, `subscribe`), React hooks (`/react`), and CLI codegen |
| [`wisp-core/example/monolith/`](wisp-core/example/monolith) | Python · SQLite | Reference two-domain monolith (`catalog` + `orders`) with custom REST routes, IAM tenant isolation, workflows, and migrations |

## Quickstart (Monolith)

```bash
# Install core in editable mode with dev extras
cd wisp-core && uv sync

# Scaffold a new monolith project and add a domain
uv run supergraph init --name my-shop
uv run supergraph add-domain catalog --entities Brand,Product

# Autogenerate & apply migrations, then verify zero schema drift
uv run supergraph makemigrations -m "init_catalog"
uv run supergraph migrate
uv run supergraph check-migrations

# Start local dev server (uvicorn --reload, no Docker required)
uv run supergraph dev
```

Open the bundled visual Playground at `http://localhost:8000/playground` (schema endpoints: `/__graph`, `/__graph.hcl`, `/__graph.ts`, `/__graph/workflows`, `/health`).

## Defining a Monolith App

Assemble domain modules (`models`, `viewsets`, `workflows`, `signals`, custom FastAPI routers, lifecycle hooks) onto a single FastAPI app and shared database — zero cross-domain HTTP hops:

```python
from fastapi import APIRouter
from supergraph import DomainModule, create_monolith_app, domain_from_package

import_router = APIRouter(prefix="/api/import")

@import_router.post("/sync")
async def sync_feed():
    return {"status": "ok"}

app = create_monolith_app(
    domains=[
        domain_from_package("catalog", "domains.catalog"),
        domain_from_package("orders", "domains.orders"),
    ],
    title="Shop Monolith",
    database_url="sqlite+aiosqlite:///./app.db",
    graph_prefix="/graph",  # optional: mounts Graph API at /graph alongside custom REST routes
    routers=[import_router],
    playground=True,
)
```

## Querying & Typed Frontend Client

Generate strict TypeScript types, client helpers, React hooks, and typed workflow actions directly from the monolith or a live server:

```bash
uv run supergraph codegen --output ../frontend/src/generated/supergraph.ts
# or from a running server:
uv run supergraph codegen --url http://localhost:8000/__graph -o src/generated/supergraph.ts
```

Use the generated client & hooks with `@supergraph/use-supergraph`:

```ts
import { configureSupergraph } from '@supergraph/use-supergraph'
import { entities, hooks, actions } from './generated/supergraph'

configureSupergraph({ url: 'http://localhost:8000' })

// Filters, ordering, pagination & cross-domain FK expand
const page = await entities.Order.paginated({
  fields: ['id', 'qty', 'total_cents'],
  filters: { total_cents__gte: 10000 },
  expand: { product: ['id', 'sku', 'title'] },
  order: ['-id'],
  limit: 20,
})

// Transactional server workflow with typed Pydantic input/output
const created = await actions.orders.ordersCreateOrder.run({
  company_id: 10,
  product_id: 42,
  qty: 2,
})

// React hook (zero external cache dependency)
const { data, isLoading, refetch } = hooks.Product.useMany({ limit: 25 })
```

## Built-in Migrations

All models inheriting from `supergraph.Base` share one `MetaData` with deterministic constraint naming (`ix_`, `uq_`, `ck_`, `fk_`, `pk_`), `compare_type=True`, `compare_server_default=True`, `Enum` diffing, and SQLite batch-alter support:

```bash
supergraph makemigrations -m "add_sku_index"   # autogenerate (skips no-op diffs)
supergraph migrate                             # upgrade head
supergraph downgrade -1                        # revert last revision
supergraph showmigrations                      # revision history & applied state
supergraph check-migrations                    # CI/deploy gate: exit 1 on drift or pending
```

Distributed per-service mode remains supported via `--service <name>` and `supergraph init --mode distributed`.

## Development & Tests

```bash
# Backend unit, migration, monolith & live core<->frontend E2E tests
cd wisp-core && uv run pytest

# Frontend build (CJS/ESM/DTS) & TypeScript typecheck
cd wisp-frontend && npm run build && npm run lint
```

## License

[MIT](LICENSE)

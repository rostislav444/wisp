"""Live end-to-end contract test: wisp-core monolith <-> wisp-frontend TS/React client.

Spins up a real Uvicorn server backed by Alembic-migrated SQLite, verifies
Playground & schema endpoints, generates TypeScript definitions via both
`supergraph codegen` and `use-supergraph generate`, type-checks the generated
code with real `tsc --noEmit` against `wisp-frontend`, and executes real HTTP
requests from `wisp-frontend/dist/index.mjs` against the live server.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest


WISP_CORE_ROOT = Path(__file__).resolve().parents[1]
WISP_ROOT = WISP_CORE_ROOT.parent
WISP_FRONTEND_ROOT = WISP_ROOT / "wisp-frontend"
EXAMPLE_MONOLITH_DIR = WISP_CORE_ROOT / "example" / "monolith"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_health(base_url: str, timeout_s: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout_s
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            resp = httpx.get(f"{base_url}/health", timeout=1.0)
            if resp.status_code == 200:
                return resp.json()
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        time.sleep(0.15)
    raise RuntimeError(f"Monolith server failed to become healthy at {base_url}: {last_err}")


def _run_checked(cmd: list[str], *, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(
            f"Command failed (rc={proc.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


@pytest.mark.skipif(
    shutil.which("node") is None or not WISP_FRONTEND_ROOT.is_dir(),
    reason="Node.js and sibling wisp-frontend directory required for cross-repo E2E",
)
def test_e2e_live_monolith_and_wisp_frontend_contract(tmp_path: Path):
    project_dir = tmp_path / "monolith_app"
    shutil.copytree(EXAMPLE_MONOLITH_DIR, project_dir)

    db_file = project_dir / "e2e_monolith.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    env = {
        **os.environ,
        "DATABASE_URL": db_url,
        "SUPERGRAPH_MODE": "monolith",
        "RBAC_ENFORCE": "enforce",
        "RBAC_MUTATION_SHIELD": "on",
    }

    # 1. Real Alembic migrations via CLI: makemigrations -> migrate -> check-migrations
    _run_checked(
        [sys.executable, "-m", "supergraph.cli.main", "makemigrations", "-m", "initial_e2e"],
        cwd=project_dir,
        env=env,
    )
    _run_checked(
        [sys.executable, "-m", "supergraph.cli.main", "migrate"],
        cwd=project_dir,
        env=env,
    )
    _run_checked(
        [sys.executable, "-m", "supergraph.cli.main", "check-migrations"],
        cwd=project_dir,
        env=env,
    )

    # 2. Boot real Uvicorn monolith server on a free local port
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=project_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    try:
        health = _wait_for_health(base_url)
        assert health["status"] == "ok"
        assert health["mode"] == "monolith"
        assert health["database"] == "ok"
        assert set(health["domains"]) == {"catalog", "orders"}

        # 3. Verify live Playground & introspection endpoints
        pg = httpx.get(f"{base_url}/playground", timeout=5.0)
        assert pg.status_code == 200
        assert "window.SUPERGRAPH_CONFIG" in pg.text

        hcl = httpx.get(f"{base_url}/__graph.hcl", timeout=5.0)
        assert hcl.status_code == 200
        assert "Product" in hcl.text and "Order" in hcl.text

        # 4. Generate TypeScript via BOTH `supergraph codegen` AND `wisp-frontend` CLI
        gen_dir = tmp_path / "ts_check"
        gen_dir.mkdir()
        gen_core_ts = gen_dir / "from_core.ts"
        _run_checked(
            [
                sys.executable,
                "-m",
                "supergraph.cli.main",
                "codegen",
                "--url",
                f"{base_url}/__graph",
                "--output",
                str(gen_core_ts),
            ],
            cwd=project_dir,
            env=env,
        )

        _run_checked(
            [
                "node",
                str(WISP_FRONTEND_ROOT / "dist" / "cli" / "generator.js"),
                "generate",
                "--url",
                f"{base_url}/__graph.ts",
                "--output",
                str(gen_dir),
                "--filename",
                "from_frontend_cli.ts",
            ],
            cwd=WISP_FRONTEND_ROOT,
            env=env,
        )

        # 5. Type-check generated files + real consumer usage via wisp-frontend's `tsc --noEmit`
        consumer_ts = gen_dir / "consumer.ts"
        consumer_ts.write_text(
            "import { entities, hooks, actions, type Brand, type Product, type Order } from './from_core'\n"
            "import { entities as cliEntities, actions as cliActions } from './from_frontend_cli'\n\n"
            "export async function verifyTypes(): Promise<[Brand[], Product[], Order | null]> {\n"
            "  const brands = await entities.Brand.list({ fields: ['id', 'slug', 'name'], limit: 10 })\n"
            "  const products = await cliEntities.Product.list({ filters: { price_cents: { __gte: 100 } }, expand: { brand: ['id', 'name'] } })\n"
            "  const order = await entities.Order.one(1)\n"
            "  const created = await actions.orders.ordersCreateOrder.run({ company_id: 1, product_id: 1, qty: 2 })\n"
            "  const _check: number = created.total_cents\n"
            "  void _check\n"
            "  void hooks.Product.useMany\n"
            "  void cliActions.orders.ordersCreateOrder.enqueue\n"
            "  return [brands, products, order]\n"
            "}\n",
            encoding="utf-8",
        )
        tsconfig_path = gen_dir / "tsconfig.json"
        tsconfig_path.write_text(
            '{\n'
            '  "compilerOptions": {\n'
            '    "target": "ES2020",\n'
            '    "module": "ESNext",\n'
            '    "moduleResolution": "bundler",\n'
            '    "strict": true,\n'
            '    "noEmit": true,\n'
            '    "skipLibCheck": true,\n'
            '    "baseUrl": ".",\n'
            '    "paths": {\n'
            f'      "@supergraph/use-supergraph": ["{WISP_FRONTEND_ROOT / "dist" / "index.d.ts"}"],\n'
            f'      "@supergraph/use-supergraph/react": ["{WISP_FRONTEND_ROOT / "dist" / "react.d.ts"}"]\n'
            '    }\n'
            '  },\n'
            '  "include": ["./*.ts"]\n'
            '}\n',
            encoding="utf-8",
        )
        tsc_bin = WISP_FRONTEND_ROOT / "node_modules" / ".bin" / "tsc"
        _run_checked([str(tsc_bin), "-p", str(tsconfig_path)], cwd=WISP_FRONTEND_ROOT, env=env)

        # 6. Execute real HTTP contract test from wisp-frontend/dist/index.mjs against live server!
        contract_proc = _run_checked(
            ["node", str(WISP_FRONTEND_ROOT / "scripts" / "e2e_contract.mjs"), "--url", base_url],
            cwd=WISP_FRONTEND_ROOT,
            env=env,
        )
        assert "E2E_CONTRACT_OK" in contract_proc.stdout
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=5)

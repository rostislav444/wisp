"""Real-DB integration and adversarial tests for supergraph.migrations."""

from __future__ import annotations

import enum
import sys
from pathlib import Path

import pytest
import sqlalchemy as sa

import supergraph
from supergraph.cli.main import app as cli_app
from supergraph.migrations import (
    NAMING_CONVENTION,
    MigrationConfig,
    MigrationEngine,
    MigrationError,
    to_sync_database_url,
)
from supergraph.service import database as svc_database
from supergraph.service import db as svc_db


def _metadata() -> sa.MetaData:
    return sa.MetaData(naming_convention=NAMING_CONVENTION)


def _schema_v1() -> sa.MetaData:
    md = _metadata()
    sa.Table(
        "brands",
        md,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("slug", sa.String(64), nullable=False, unique=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column(
            "status",
            sa.Enum("draft", "active", name="brand_status", create_constraint=True),
            nullable=False,
        ),
    )
    return md


def _schema_v2() -> sa.MetaData:
    md = _metadata()
    sa.Table(
        "brands",
        md,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("slug", sa.String(64), nullable=False, unique=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column(
            "status",
            sa.Enum("draft", "active", name="brand_status", create_constraint=True),
            nullable=False,
        ),
        sa.Column("country_code", sa.String(2), nullable=True, index=True),
        sa.Column("priority", sa.Integer, nullable=False, server_default=sa.text("0")),
    )
    sa.Table(
        "products",
        md,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("brand_id", sa.Integer, sa.ForeignKey("brands.id"), nullable=False, index=True),
        sa.Column("sku", sa.String(50), nullable=False, unique=True),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column(
            "state",
            sa.Enum("draft", "published", "archived", name="product_state", create_constraint=True),
            nullable=False,
        ),
        sa.Column("price_cents", sa.Integer, nullable=False),
    )
    return md


def _schema_v3() -> sa.MetaData:
    md = _metadata()
    sa.Table(
        "brands",
        md,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("slug", sa.String(64), nullable=False, unique=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column(
            "status",
            # "paused" has the same length (6) as "active" — adversarial check for Enum diff!
            sa.Enum("draft", "active", "paused", name="brand_status", create_constraint=True),
            nullable=False,
        ),
        sa.Column("country_code", sa.String(2), nullable=True, index=True),
        sa.Column("priority", sa.Integer, nullable=False, server_default=sa.text("0")),
    )
    sa.Table(
        "products",
        md,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("brand_id", sa.Integer, sa.ForeignKey("brands.id"), nullable=False, index=True),
        sa.Column("sku", sa.String(50), nullable=False, unique=True),
        # Type change String(120) -> String(255) AND nullable False -> True
        sa.Column("title", sa.String(255), nullable=True),
        sa.Column(
            "state",
            sa.Enum("draft", "published", "archived", name="product_state", create_constraint=True),
            nullable=False,
        ),
        sa.Column("price_cents", sa.Integer, nullable=False),
    )
    return md


def test_unified_base_singleton_and_naming_convention():
    assert supergraph.Base is svc_db.Base
    assert supergraph.Base is svc_database.Base
    assert supergraph.Base.metadata.naming_convention == NAMING_CONVENTION
    assert to_sync_database_url("sqlite+aiosqlite:///./shop.db") == "sqlite:///./shop.db"
    assert to_sync_database_url("postgres://u:p@h:5432/d") == "postgresql://u:p@h:5432/d"


def test_full_real_db_migration_evolution_and_downgrade(tmp_path: Path):
    db_file = tmp_path / "data" / "monolith.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    mig_dir = tmp_path / "migrations"

    def make_engine(md: sa.MetaData) -> MigrationEngine:
        return MigrationEngine(
            MigrationConfig(
                database_url=db_url,
                migrations_dir=mig_dir,
                project_root=tmp_path,
                target_metadata=md,
            )
        )

    # --- Phase 1: initial migration ---
    eng1 = make_engine(_schema_v1())
    pre_report = eng1.check_migrations(discover=False)
    assert not pre_report.ok
    assert pre_report.has_drift

    rev1_path = eng1.makemigrations("initial_brands", discover=False)
    assert rev1_path is not None and rev1_path.exists()
    rev1_code = rev1_path.read_text(encoding="utf-8")
    assert "uq_brands_slug" in rev1_code
    assert "sa.Enum('draft', 'active', name='brand_status', create_constraint=True)" in rev1_code

    # Adversarial: makemigrations while DB has unapplied pending revision MUST fail
    with pytest.raises(MigrationError, match="not up to date"):
        eng1.makemigrations("should_reject_unapplied", discover=False)

    statuses = eng1.showmigrations()
    assert len(statuses) == 1
    assert statuses[0].applied is False and statuses[0].is_head is True

    eng1.migrate("head", discover=False)
    assert eng1.check_migrations(discover=False).ok

    # Adversarial: makemigrations when 0 diffs must NOT emit an empty revision
    assert eng1.makemigrations("noop_change", discover=False) is None
    assert len(eng1.showmigrations()) == 1

    # --- Phase 2: add columns, index, server_default, new table + FK + Enum ---
    eng2 = make_engine(_schema_v2())
    drift2 = eng2.check_migrations(discover=False)
    assert not drift2.ok and drift2.has_drift

    rev2_path = eng2.makemigrations("add_products_and_brand_fields", discover=False)
    assert rev2_path is not None and rev2_path.exists()
    rev2_code = rev2_path.read_text(encoding="utf-8")
    assert "fk_products_brand_id_brands" in rev2_code
    assert "uq_products_sku" in rev2_code
    assert "batch_alter_table('brands'" in rev2_code

    eng2.migrate("head", discover=False)
    assert eng2.check_migrations(discover=False).ok

    # Insert real data to confirm constraints & data survival across Phase 3 batch alter
    sync_eng = sa.create_engine(f"sqlite:///{db_file}")
    try:
        with sync_eng.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO brands (id, slug, name, status, country_code) "
                    "VALUES (1, 'nike', 'Nike', 'active', 'US')"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO products (id, brand_id, sku, title, state, price_cents) "
                    "VALUES (10, 1, 'NK-001', 'Air Max', 'published', 15000)"
                )
            )
    finally:
        sync_eng.dispose()

    # --- Phase 3: alter column type, nullable, and same-length Enum value ---
    eng3 = make_engine(_schema_v3())
    drift3 = eng3.check_migrations(discover=False)
    assert not drift3.ok and drift3.has_drift
    drift3_text = drift3.format_summary()
    assert "title" in drift3_text
    assert "status" in drift3_text

    rev3_path = eng3.makemigrations("alter_title_and_brand_enum", discover=False)
    assert rev3_path is not None and rev3_path.exists()
    eng3.migrate("head", discover=False)

    # Zero drift after upgrade!
    clean_report = eng3.check_migrations(discover=False)
    assert clean_report.ok, clean_report.format_summary()
    assert clean_report.diffs == []
    assert clean_report.pending_revisions == []

    # Verify live DB columns + data survived + new Enum value 'paused' accepted!
    sync_eng = sa.create_engine(f"sqlite:///{db_file}")
    try:
        insp = sa.inspect(sync_eng)
        cols = {c["name"]: c for c in insp.get_columns("products")}
        assert cols["title"]["nullable"] is True
        assert getattr(cols["title"]["type"], "length", None) == 255

        with sync_eng.begin() as conn:
            row = conn.execute(sa.text("SELECT title FROM products WHERE id = 10")).scalar_one()
            assert row == "Air Max"
            conn.execute(
                sa.text(
                    "INSERT INTO brands (id, slug, name, status) "
                    "VALUES (2, 'puma', 'Puma', 'paused')"
                )
            )
    finally:
        sync_eng.dispose()

    # --- Phase 4: downgrade -1, downgrade base, re-upgrade head ---
    # Clear the 'paused' row before downgrading brand_status enum back to ('draft', 'active')
    sync_eng = sa.create_engine(f"sqlite:///{db_file}")
    try:
        with sync_eng.begin() as conn:
            conn.execute(sa.text("DELETE FROM brands WHERE id = 2"))
    finally:
        sync_eng.dispose()

    eng3.downgrade("-1", discover=False)
    st_after_down = eng3.showmigrations()
    assert [s.applied for s in st_after_down] == [True, True, False]

    sync_eng = sa.create_engine(f"sqlite:///{db_file}")
    try:
        cols = {c["name"]: c for c in sa.inspect(sync_eng).get_columns("products")}
        assert cols["title"]["nullable"] is False
        assert getattr(cols["title"]["type"], "length", None) == 120
    finally:
        sync_eng.dispose()

    # Downgrade all the way to base
    eng3.downgrade("base", discover=False)
    sync_eng = sa.create_engine(f"sqlite:///{db_file}")
    try:
        remaining = [t for t in sa.inspect(sync_eng).get_table_names() if t != "alembic_version"]
        assert remaining == []
    finally:
        sync_eng.dispose()

    # Re-apply full chain from base -> head and verify 0 drift
    eng3.migrate("head", discover=False)
    final_report = eng3.check_migrations(discover=False)
    assert final_report.ok, final_report.format_summary()
    assert all(s.applied for s in eng3.showmigrations())


def test_monolith_autodiscovery_and_cli_commands(tmp_path: Path, monkeypatch):
    """Real monolith folder with 2 domains auto-discovered & driven via CLI commands."""
    # Create an isolated Base in a fake project package? No — use real supergraph.Base
    # with uniquely prefixed table names, and clean up Base.metadata after the test.
    (tmp_path / "domains" / "mig_catalog").mkdir(parents=True)
    (tmp_path / "domains" / "mig_orders").mkdir(parents=True)
    (tmp_path / "domains" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "domains" / "mig_catalog" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "domains" / "mig_orders" / "__init__.py").write_text("", encoding="utf-8")

    (tmp_path / "domains" / "mig_catalog" / "models.py").write_text(
        "import sqlalchemy as sa\n"
        "from supergraph import Base\n\n"
        "class MigTestCategory(Base):\n"
        "    __tablename__ = 'mig_test_categories'\n"
        "    id = sa.Column(sa.Integer, primary_key=True)\n"
        "    slug = sa.Column(sa.String(64), nullable=False, unique=True)\n",
        encoding="utf-8",
    )
    (tmp_path / "domains" / "mig_orders" / "models.py").write_text(
        "import sqlalchemy as sa\n"
        "from supergraph import Base\n\n"
        "class MigTestOrder(Base):\n"
        "    __tablename__ = 'mig_test_orders'\n"
        "    id = sa.Column(sa.Integer, primary_key=True)\n"
        "    category_id = sa.Column(sa.Integer, sa.ForeignKey('mig_test_categories.id'), nullable=False)\n"
        "    total_cents = sa.Column(sa.Integer, nullable=False)\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'cli_monolith.db'}"
    before_tables = set(supergraph.Base.metadata.tables.keys())

    try:
        # Before makemigrations: check-migrations MUST exit 1 (drift)
        assert cli_app(["check-migrations", "--database-url", db_url]) == 1

        # makemigrations discovers both domains automatically and exits 0
        assert cli_app(["makemigrations", "-m", "init_monolith", "--database-url", db_url]) == 0
        versions = list((tmp_path / "migrations" / "versions").glob("*.py"))
        assert len(versions) == 1
        code = versions[0].read_text(encoding="utf-8")
        assert "mig_test_categories" in code
        assert "mig_test_orders" in code
        assert "fk_mig_test_orders_category_id_mig_test_categories" in code

        # Before migrate: check-migrations MUST still exit 1 (pending revision)
        assert cli_app(["check-migrations", "--database-url", db_url]) == 1

        # migrate -> exit 0; check-migrations -> exit 0; showmigrations -> exit 0
        assert cli_app(["migrate", "--database-url", db_url]) == 0
        assert cli_app(["check-migrations", "--database-url", db_url]) == 0
        assert cli_app(["showmigrations", "--database-url", db_url]) == 0

        # downgrade base -> exit 0; check-migrations -> exit 1 again
        assert cli_app(["downgrade", "base", "--database-url", db_url]) == 0
        assert cli_app(["check-migrations", "--database-url", db_url]) == 1
    finally:
        # Clean up test tables from process-global Base.metadata & sys.modules
        for tname in list(supergraph.Base.metadata.tables.keys()):
            if tname not in before_tables:
                supergraph.Base.metadata.remove(supergraph.Base.metadata.tables[tname])
        for mod in list(sys.modules.keys()):
            if mod == "domains" or mod.startswith("domains.mig_"):
                sys.modules.pop(mod, None)
        if str(tmp_path) in sys.path:
            sys.path.remove(str(tmp_path))


def test_python_enum_and_server_default_evolution(tmp_path: Path):
    """Adversarial: Python enum.Enum class + server_default change upgrade & downgrade cleanly."""

    class ShippingMode(str, enum.Enum):
        STANDARD = "standard"
        EXPRESS = "express"

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'enum_default.db'}"
    mig_dir = tmp_path / "migrations"

    md1 = _metadata()
    sa.Table(
        "shipments",
        md1,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("mode", sa.Enum(ShippingMode, name="shipping_mode"), nullable=False),
        sa.Column("retries", sa.Integer, nullable=False, server_default=sa.text("0")),
    )

    eng1 = MigrationEngine(
        MigrationConfig(database_url=db_url, migrations_dir=mig_dir, target_metadata=md1)
    )
    rev1 = eng1.makemigrations("init_shipments", discover=False)
    assert rev1 is not None
    # Rendered migration must NOT import user Enum class directly
    assert "ShippingMode" not in rev1.read_text(encoding="utf-8")
    eng1.migrate("head", discover=False)
    assert eng1.check_migrations(discover=False).ok

    md2 = _metadata()
    sa.Table(
        "shipments",
        md2,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("mode", sa.Enum(ShippingMode, name="shipping_mode"), nullable=False),
        sa.Column("retries", sa.Integer, nullable=False, server_default=sa.text("5")),
    )
    eng2 = MigrationEngine(
        MigrationConfig(database_url=db_url, migrations_dir=mig_dir, target_metadata=md2)
    )
    drift = eng2.check_migrations(discover=False)
    assert not drift.ok and drift.has_drift
    rev2 = eng2.makemigrations("bump_retries_default", discover=False)
    assert rev2 is not None
    eng2.migrate("head", discover=False)
    assert eng2.check_migrations(discover=False).ok

    eng2.downgrade("-1", discover=False)
    down_report = eng1.check_migrations(discover=False)
    assert down_report.has_drift is False
    assert down_report.diffs == []
    assert len(down_report.pending_revisions) == 1

    eng2.migrate("head", discover=False)
    assert eng2.check_migrations(discover=False).ok


def test_distributed_single_service_migrations(tmp_path: Path, monkeypatch):
    """Distributed mode: --service discovers only that service and uses services/<name>/migrations."""
    (tmp_path / "services" / "dist_alpha").mkdir(parents=True)
    (tmp_path / "services" / "dist_beta").mkdir(parents=True)
    (tmp_path / "services" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "services" / "dist_alpha" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "services" / "dist_beta" / "__init__.py").write_text("", encoding="utf-8")

    (tmp_path / "services" / "dist_alpha" / "models.py").write_text(
        "import sqlalchemy as sa\n"
        "from supergraph import Base\n\n"
        "class DistAlphaItem(Base):\n"
        "    __tablename__ = 'dist_alpha_items'\n"
        "    id = sa.Column(sa.Integer, primary_key=True)\n"
        "    code = sa.Column(sa.String(32), nullable=False)\n",
        encoding="utf-8",
    )
    (tmp_path / "services" / "dist_beta" / "models.py").write_text(
        "import sqlalchemy as sa\n"
        "from supergraph import Base\n\n"
        "class DistBetaItem(Base):\n"
        "    __tablename__ = 'dist_beta_items'\n"
        "    id = sa.Column(sa.Integer, primary_key=True)\n"
        "    label = sa.Column(sa.String(32), nullable=False)\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'alpha.db'}"
    before_tables = set(supergraph.Base.metadata.tables.keys())

    try:
        assert cli_app(["makemigrations", "--service", "dist_alpha", "--database-url", db_url]) == 0
        alpha_versions = list((tmp_path / "services" / "dist_alpha" / "migrations" / "versions").glob("*.py"))
        assert len(alpha_versions) == 1
        code = alpha_versions[0].read_text(encoding="utf-8")
        assert "dist_alpha_items" in code
        assert "dist_beta_items" not in code
        assert not (tmp_path / "services" / "dist_beta" / "migrations").exists()

        assert cli_app(["migrate", "--service", "dist_alpha", "--database-url", db_url]) == 0
        assert cli_app(["check-migrations", "--service", "dist_alpha", "--database-url", db_url]) == 0
    finally:
        for tname in list(supergraph.Base.metadata.tables.keys()):
            if tname not in before_tables:
                supergraph.Base.metadata.remove(supergraph.Base.metadata.tables[tname])
        for mod in list(sys.modules.keys()):
            if mod == "services" or mod.startswith("services.dist_"):
                sys.modules.pop(mod, None)
        if str(tmp_path) in sys.path:
            sys.path.remove(str(tmp_path))

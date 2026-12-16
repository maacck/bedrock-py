"""Tests for Bedrock module dependency boundary checks and ``bedrock app check``."""

from __future__ import annotations

from pathlib import Path

import pytest
import sqlalchemy as sa
from bedrock.cli import apps as cli_apps
from bedrock.module import check_dependencies
from bedrock.testing import ModuleFactory
from typer.testing import CliRunner


@pytest.fixture(autouse=True)
def _isolated_model_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep dynamically created test models out of process-wide BedrockModel metadata."""
    from bedrock.database.base import BedrockModel

    monkeypatch.setattr(BedrockModel, "metadata", sa.MetaData())


class TestCheckDependenciesImports:
    """AST-based cross-module import checks."""

    def test_valid_unidirectional_models_dependency_passes(self, module_factory: ModuleFactory) -> None:
        mod_b = module_factory(
            "chk_valid_b",
            manifest={"title": "B", "version": "1.0.0"},
            models=(
                "from sqlalchemy.orm import Mapped, mapped_column\n"
                "from bedrock.database import BedrockModel\n\n"
                "class BItem(BedrockModel):\n"
                "    __tablename__ = 'chk_valid_b_items'\n"
                "    id: Mapped[int] = mapped_column(primary_key=True)\n"
            ),
        )
        mod_a = module_factory(
            "chk_valid_a",
            manifest={"title": "A", "version": "1.0.0", "depends_on": [mod_b]},
            models=(
                "from sqlalchemy import ForeignKey\n"
                "from sqlalchemy.orm import Mapped, mapped_column\n"
                "from bedrock.database import BedrockModel\n"
                f"from {mod_b}.models import BItem\n\n"
                "class AOrder(BedrockModel):\n"
                "    __tablename__ = 'chk_valid_a_orders'\n"
                "    id: Mapped[int] = mapped_column(primary_key=True)\n"
                "    b_id: Mapped[int] = mapped_column(ForeignKey(BItem.id))\n"
            ),
        )

        result = check_dependencies([mod_a])
        assert result.ok is True
        assert set(result.modules) == {mod_a, mod_b}
        assert result.checked_files == 2
        assert result.violations == ()

    def test_reverse_import_in_models_is_reported(self, module_factory: ModuleFactory) -> None:
        mod_b = module_factory(
            "chk_rev_b",
            manifest={"title": "B", "version": "1.0.0"},
            models="import chk_rev_a.models\n",
        )
        mod_a = module_factory(
            "chk_rev_a",
            manifest={"title": "A", "version": "1.0.0", "depends_on": [mod_b]},
            models="X = 1\n",
        )

        result = check_dependencies([mod_a], check_foreign_keys=False)
        assert result.ok is False
        assert len(result.violations) == 1
        violation = result.violations[0]
        assert violation.rule == "undeclared-import"
        assert violation.module == mod_b
        assert violation.target_module == mod_a
        assert violation.line == 1
        assert "Reverse dependency" in violation.detail
        assert f"Extend the model from '{mod_a}' instead." in violation.detail

    def test_type_checking_import_in_models_is_forbidden(self, module_factory: ModuleFactory) -> None:
        mod_b = module_factory(
            "chk_tc_b",
            manifest={"title": "B", "version": "1.0.0"},
            models=("from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from chk_tc_a.models import AOrder\n"),
        )
        mod_a = module_factory(
            "chk_tc_a",
            manifest={"title": "A", "version": "1.0.0", "depends_on": [mod_b]},
            models="class AOrder:\n    pass\n",
        )

        result = check_dependencies([mod_a], check_foreign_keys=False)
        assert result.ok is False
        assert len(result.violations) == 1
        assert result.violations[0].module == mod_b
        assert result.violations[0].target_module == mod_a
        assert result.violations[0].line == 4

    def test_default_checks_models_only_and_all_files_checks_everything(
        self,
        module_factory: ModuleFactory,
    ) -> None:
        mod_b = module_factory(
            "chk_scope_b",
            manifest={"title": "B", "version": "1.0.0"},
            models="B_OK = True\n",
            files={"service.py": "from chk_scope_a import service as a_service\n"},
        )
        mod_a = module_factory(
            "chk_scope_a",
            manifest={"title": "A", "version": "1.0.0", "depends_on": [mod_b]},
            models="A_OK = True\n",
            files={"service.py": "VAL = 1\n"},
        )

        default_result = check_dependencies([mod_a], check_foreign_keys=False)
        assert default_result.ok is True

        all_result = check_dependencies([mod_a], all_files=True, check_foreign_keys=False)
        assert all_result.ok is False
        assert len(all_result.violations) == 1
        assert all_result.violations[0].module == mod_b
        assert all_result.violations[0].target_module == mod_a
        assert all_result.violations[0].location.endswith("service.py")

    def test_transitive_dependency_requires_direct_declaration(self, module_factory: ModuleFactory) -> None:
        mod_c = module_factory(
            "chk_trans_c",
            manifest={"title": "C", "version": "1.0.0"},
            models="C = 1\n",
        )
        mod_b = module_factory(
            "chk_trans_b",
            manifest={"title": "B", "version": "1.0.0", "depends_on": [mod_c]},
            models="B = 1\n",
        )
        mod_a = module_factory(
            "chk_trans_a",
            manifest={"title": "A", "version": "1.0.0", "depends_on": [mod_b]},
            models=f"from {mod_c}.models import C\n",
        )

        result = check_dependencies([mod_a], check_foreign_keys=False)
        assert result.ok is False
        assert len(result.violations) == 1
        violation = result.violations[0]
        assert violation.module == mod_a
        assert violation.target_module == mod_c
        assert "Undeclared dependency" in violation.detail

    def test_models_package_and_domain_models_are_scanned(self, module_factory: ModuleFactory) -> None:
        mod_b = module_factory(
            "chk_pkg_b",
            manifest={"title": "B", "version": "1.0.0"},
            files={
                "models/__init__.py": "",
                "models/item.py": "from chk_pkg_a.models import AModel\n",
                "domains/sub/models.py": "import chk_pkg_a\n",
            },
        )
        mod_a = module_factory(
            "chk_pkg_a",
            manifest={"title": "A", "version": "1.0.0", "depends_on": [mod_b]},
            models="class AModel:\n    pass\n",
        )

        result = check_dependencies([mod_a], check_foreign_keys=False)
        assert result.ok is False
        locations = sorted(Path(v.location).name for v in result.violations)
        assert locations == ["item.py", "models.py"]

    def test_relative_imports_and_nested_module_ownership(
        self,
        fake_package: Path,
    ) -> None:
        root = fake_package / "chk_ns"
        (root / "a").mkdir(parents=True)
        (root / "b").mkdir(parents=True)
        (root / "__init__.py").write_text("", encoding="utf-8")
        (root / "manifest.yaml").write_text(
            'title: Root\nversion: "1.0.0"\ndepends_on:\n  - chk_ns.a\n  - chk_ns.b\n',
            encoding="utf-8",
        )
        (root / "a" / "__init__.py").write_text("", encoding="utf-8")
        (root / "a" / "manifest.yaml").write_text(
            'title: A\nversion: "1.0.0"\ndepends_on:\n  - chk_ns.b\n',
            encoding="utf-8",
        )
        (root / "a" / "models.py").write_text("from ..b import models as b_models\n", encoding="utf-8")
        (root / "b" / "__init__.py").write_text("", encoding="utf-8")
        (root / "b" / "manifest.yaml").write_text('title: B\nversion: "1.0.0"\n', encoding="utf-8")
        (root / "b" / "models.py").write_text(
            "from .. import a\nfrom ..a.models import b_models\n",
            encoding="utf-8",
        )

        result = check_dependencies(["chk_ns"], all_files=True, check_foreign_keys=False)
        assert result.ok is False
        assert [(v.module, v.target_module, v.line) for v in result.violations] == [
            ("chk_ns.b", "chk_ns.a", 1),
            ("chk_ns.b", "chk_ns.a", 2),
        ]

    def test_migrations_directory_is_ignored(self, module_factory: ModuleFactory) -> None:
        mod_b = module_factory(
            "chk_mig_b",
            manifest={"title": "B", "version": "1.0.0"},
            files={"migrations/0001_init.py": "import chk_mig_a\n"},
        )
        mod_a = module_factory(
            "chk_mig_a",
            manifest={"title": "A", "version": "1.0.0", "depends_on": [mod_b]},
        )

        result = check_dependencies([mod_a], all_files=True, check_foreign_keys=False)
        assert result.ok is True

    def test_manifest_cycle_and_missing_manifest_are_reported(self, module_factory: ModuleFactory) -> None:
        mod_x = module_factory(
            "chk_cyc_x",
            manifest={"title": "X", "version": "1.0.0", "depends_on": ["chk_cyc_y"]},
        )
        module_factory(
            "chk_cyc_y",
            manifest={"title": "Y", "version": "1.0.0", "depends_on": [mod_x]},
        )

        cycle_result = check_dependencies([mod_x], check_foreign_keys=False)
        assert cycle_result.ok is False
        assert any(v.rule == "manifest-cycle" for v in cycle_result.violations)

        missing_result = check_dependencies(["chk_does_not_exist"], check_foreign_keys=False)
        assert missing_result.ok is False
        assert missing_result.violations[0].rule == "manifest-error"

    def test_missing_dotted_package_reports_manifest_error_and_continues(
        self,
        module_factory: ModuleFactory,
    ) -> None:
        valid_mod = module_factory(
            "chk_dotted_ok",
            manifest={"title": "Valid", "version": "1.0.0", "depends_on": ["missing_pkg.inventory"]},
            models="OK = 1\n",
        )

        dep_result = check_dependencies([valid_mod], check_foreign_keys=False)
        assert dep_result.ok is False
        assert len(dep_result.violations) == 1
        assert dep_result.violations[0].rule == "manifest-error"
        assert dep_result.violations[0].module == "missing_pkg.inventory"

        root_result = check_dependencies(["missing_pkg.inventory", valid_mod], check_foreign_keys=False)
        assert root_result.ok is False
        assert any(v.rule == "manifest-error" and v.module == "missing_pkg.inventory" for v in root_result.violations)
        assert valid_mod in root_result.modules

    def test_undiscovered_nested_bedrock_module_is_excluded_from_parent_scan(
        self,
        fake_package: Path,
    ) -> None:
        root = fake_package / "chk_nested_parent"
        optional = root / "optional"
        optional.mkdir(parents=True)
        (root / "__init__.py").write_text("", encoding="utf-8")
        (root / "manifest.yaml").write_text('title: Parent\nversion: "1.0.0"\n', encoding="utf-8")
        (root / "models.py").write_text("PARENT = 1\n", encoding="utf-8")

        (optional / "__init__.py").write_text("", encoding="utf-8")
        (optional / "manifest.yaml").write_text('title: Optional\nversion: "1.0.0"\n', encoding="utf-8")
        (optional / "entities.py").write_text("class Item:\n    pass\n", encoding="utf-8")
        (optional / "models.py").write_text("from . import entities\n", encoding="utf-8")

        result = check_dependencies(["chk_nested_parent"], all_files=True, check_foreign_keys=False)
        assert result.ok is True
        assert result.modules == ("chk_nested_parent",)
        assert result.checked_files == 2

    def test_manifest_backed_target_outside_declared_graph_is_detected(
        self,
        module_factory: ModuleFactory,
    ) -> None:
        billing = module_factory(
            "chk_ext_billing",
            manifest={"title": "Billing", "version": "1.0.0"},
            models="class Invoice:\n    pass\n",
        )
        inventory = module_factory(
            "chk_ext_inventory",
            manifest={"title": "Inventory", "version": "1.0.0"},
            models=f"import {billing}.models\n",
        )

        # Only inventory is passed as root; billing is neither a root nor in depends_on.
        result = check_dependencies([inventory], check_foreign_keys=False)
        assert result.ok is False
        assert len(result.violations) == 1
        violation = result.violations[0]
        assert violation.rule == "undeclared-import"
        assert violation.module == inventory
        assert violation.target_module == billing
        assert "Undeclared dependency" in violation.detail

    def test_manifest_backed_target_outside_graph_that_depends_on_root_is_reverse(
        self,
        module_factory: ModuleFactory,
    ) -> None:
        base = module_factory(
            "chk_ext_rev_base",
            manifest={"title": "Base", "version": "1.0.0"},
            models="from chk_ext_rev_top.models import Top\n",
        )
        top = module_factory(
            "chk_ext_rev_top",
            manifest={"title": "Top", "version": "1.0.0", "depends_on": [base]},
            models="class Top:\n    pass\n",
        )

        # Only base is passed as root; top is outside the graph yet depends on base.
        result = check_dependencies([base], check_foreign_keys=False)
        assert result.ok is False
        assert len(result.violations) == 1
        assert result.violations[0].target_module == top
        assert "Reverse dependency" in result.violations[0].detail
        assert f"Extend the model from '{top}' instead." in result.violations[0].detail

    def test_undeclared_contrib_module_import_is_detected(self, module_factory: ModuleFactory) -> None:
        mod = module_factory(
            "chk_ext_contrib",
            manifest={"title": "ContribConsumer", "version": "1.0.0"},
            files={"service.py": "from bedrock.contrib.cache import cache\n"},
        )

        result = check_dependencies([mod], all_files=True, check_foreign_keys=False)
        assert result.ok is False
        assert len(result.violations) == 1
        assert result.violations[0].target_module == "bedrock.contrib.cache"


class TestCheckDependenciesForeignKeys:
    """SQLAlchemy metadata foreign-key direction checks."""

    def test_string_foreign_key_reverse_dependency_without_import_is_caught(
        self,
        module_factory: ModuleFactory,
    ) -> None:
        mod_b = module_factory(
            "chk_fk_b",
            manifest={"title": "B", "version": "1.0.0"},
            models=(
                "from sqlalchemy import ForeignKey\n"
                "from sqlalchemy.orm import Mapped, mapped_column\n"
                "from bedrock.database import BedrockModel\n\n"
                "class BEntry(BedrockModel):\n"
                "    __tablename__ = 'chk_fk_b_entries'\n"
                "    id: Mapped[int] = mapped_column(primary_key=True)\n"
                "    a_id: Mapped[int] = mapped_column(ForeignKey('chk_fk_a_orders.id'))\n"
            ),
        )
        mod_a = module_factory(
            "chk_fk_a",
            manifest={"title": "A", "version": "1.0.0", "depends_on": [mod_b]},
            models=(
                "from sqlalchemy.orm import Mapped, mapped_column\n"
                "from bedrock.database import BedrockModel\n\n"
                "class AOrder(BedrockModel):\n"
                "    __tablename__ = 'chk_fk_a_orders'\n"
                "    id: Mapped[int] = mapped_column(primary_key=True)\n"
            ),
        )

        # Static import check alone passes because B uses a string ForeignKey without importing A.
        static_only = check_dependencies([mod_a], check_foreign_keys=False)
        assert static_only.ok is True

        # Default check imports models and catches the reverse ForeignKey.
        full_result = check_dependencies([mod_a])
        assert full_result.ok is False
        assert len(full_result.violations) == 1
        violation = full_result.violations[0]
        assert violation.rule == "undeclared-foreign-key"
        assert violation.module == mod_b
        assert violation.target_module == mod_a
        assert "chk_fk_b_entries.a_id -> chk_fk_a_orders.id" == violation.location
        assert "Reverse dependency" in violation.detail
        assert f"Extend the model from '{mod_a}' instead." in violation.detail

    def test_unmapped_table_with_explicit_owner_foreign_key_is_checked(
        self,
        module_factory: ModuleFactory,
    ) -> None:
        mod_b = module_factory(
            "chk_unmapped_b",
            manifest={"title": "B", "version": "1.0.0"},
            models=(
                "from sqlalchemy import Column, ForeignKey, Integer, Table\n"
                "from bedrock.database import BedrockModel\n\n"
                "b_link = Table(\n"
                "    'chk_unmapped_b_link',\n"
                "    BedrockModel.metadata,\n"
                "    Column('a_id', Integer, ForeignKey('chk_unmapped_a_items.id')),\n"
                "    info={'bedrock_module': 'chk_unmapped_b'},\n"
                ")\n"
            ),
        )
        mod_a = module_factory(
            "chk_unmapped_a",
            manifest={"title": "A", "version": "1.0.0", "depends_on": [mod_b]},
            models=(
                "from sqlalchemy.orm import Mapped, mapped_column\n"
                "from bedrock.database import BedrockModel\n\n"
                "class AItem(BedrockModel):\n"
                "    __tablename__ = 'chk_unmapped_a_items'\n"
                "    id: Mapped[int] = mapped_column(primary_key=True)\n"
            ),
        )

        result = check_dependencies([mod_a])
        assert result.ok is False
        assert result.violations[0].rule == "undeclared-foreign-key"
        assert result.violations[0].module == mod_b
        assert result.violations[0].target_module == mod_a

    def test_unqualified_foreign_key_with_metadata_default_schema_is_caught(
        self,
        module_factory: ModuleFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from bedrock.database.base import BedrockModel

        monkeypatch.setattr(BedrockModel, "metadata", sa.MetaData(schema="app"))

        mod_b = module_factory(
            "chk_schema_b",
            manifest={"title": "B", "version": "1.0.0"},
            models=(
                "from sqlalchemy import ForeignKey\n"
                "from sqlalchemy.orm import Mapped, mapped_column\n"
                "from bedrock.database import BedrockModel\n\n"
                "class BSchemaEntry(BedrockModel):\n"
                "    __tablename__ = 'chk_schema_b_entries'\n"
                "    id: Mapped[int] = mapped_column(primary_key=True)\n"
                "    order_id: Mapped[int] = mapped_column(ForeignKey('chk_schema_a_orders.id'))\n"
            ),
        )
        mod_a = module_factory(
            "chk_schema_a",
            manifest={"title": "A", "version": "1.0.0", "depends_on": [mod_b]},
            models=(
                "from sqlalchemy.orm import Mapped, mapped_column\n"
                "from bedrock.database import BedrockModel\n\n"
                "class ASchemaOrder(BedrockModel):\n"
                "    __tablename__ = 'chk_schema_a_orders'\n"
                "    id: Mapped[int] = mapped_column(primary_key=True)\n"
            ),
        )

        result = check_dependencies([mod_a])
        assert result.ok is False
        assert len(result.violations) == 1
        violation = result.violations[0]
        assert violation.rule == "undeclared-foreign-key"
        assert violation.module == mod_b
        assert violation.target_module == mod_a
        assert "app.chk_schema_a_orders" in violation.detail
        assert "Reverse dependency" in violation.detail


class TestAppCheckCli:
    """CLI tests for ``bedrock app check``."""

    def test_cli_check_passes_and_fails_with_expected_exit_codes(
        self,
        module_factory: ModuleFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("COLUMNS", "160")
        runner = CliRunner()

        mod_b = module_factory(
            "chk_cli_b",
            manifest={"title": "B", "version": "1.0.0"},
            models="B = 1\n",
            files={"service.py": "import chk_cli_a\n"},
        )
        mod_a = module_factory(
            "chk_cli_a",
            manifest={"title": "A", "version": "1.0.0", "depends_on": [mod_b]},
            models=f"from {mod_b}.models import B\n",
        )

        # Default (models scope) passes.
        ok_res = runner.invoke(cli_apps.apps, ["check", mod_a])
        assert ok_res.exit_code == 0, ok_res.output
        assert "no dependency violations found" in ok_res.output

        # --all catches service.py reverse import.
        fail_res = runner.invoke(cli_apps.apps, ["check", mod_a, "--all"])
        assert fail_res.exit_code == 1
        assert "undeclared-import" in fail_res.output
        assert mod_b in fail_res.output

    def test_cli_check_accepts_multiple_roots_and_no_fk_flag(
        self,
        module_factory: ModuleFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("COLUMNS", "160")
        runner = CliRunner()

        mod_left = module_factory(
            "chk_multi_left",
            manifest={"title": "Left", "version": "1.0.0"},
            models=(
                "from sqlalchemy import ForeignKey\n"
                "from sqlalchemy.orm import Mapped, mapped_column\n"
                "from bedrock.database import BedrockModel\n\n"
                "class LeftModel(BedrockModel):\n"
                "    __tablename__ = 'chk_multi_left_tbl'\n"
                "    id: Mapped[int] = mapped_column(primary_key=True)\n"
                "    right_id: Mapped[int] = mapped_column(ForeignKey('chk_multi_right_tbl.id'))\n"
            ),
        )
        mod_right = module_factory(
            "chk_multi_right",
            manifest={"title": "Right", "version": "1.0.0"},
            models=(
                "from sqlalchemy.orm import Mapped, mapped_column\n"
                "from bedrock.database import BedrockModel\n\n"
                "class RightModel(BedrockModel):\n"
                "    __tablename__ = 'chk_multi_right_tbl'\n"
                "    id: Mapped[int] = mapped_column(primary_key=True)\n"
            ),
        )

        # Without --no-fk, catches undeclared FK between two independent roots.
        fail_res = runner.invoke(cli_apps.apps, ["check", mod_left, mod_right])
        assert fail_res.exit_code == 1
        assert "undeclared-foreign-key" in fail_res.output

        # With --no-fk, skips FK check and passes.
        ok_res = runner.invoke(cli_apps.apps, ["check", mod_left, mod_right, "--no-fk"])
        assert ok_res.exit_code == 0

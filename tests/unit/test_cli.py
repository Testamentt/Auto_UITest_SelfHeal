# 本项目统一使用 UTF-8（无 BOM）编码。
"""统一 CLI（`selfheal`）与打包元数据单元测试。"""

from __future__ import annotations

import ast
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import selfheal
from selfheal import cli
from selfheal.knowledge.schema import PopupFeature, RepairCase
from selfheal.knowledge.sqlite_store import SqliteKnowledgeStore
from selfheal.reporting.code_patcher import PatchBatchReport, PatchResult, is_libcst_available

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CLI_PATH = _REPO_ROOT / "src" / "selfheal" / "cli.py"
_PYPROJECT_PATH = _REPO_ROOT / "pyproject.toml"


def _load_pyproject() -> dict:
    if sys.version_info >= (3, 11):
        import tomllib

        return tomllib.loads(_PYPROJECT_PATH.read_text(encoding="utf-8"))
    import tomli

    return tomli.loads(_PYPROJECT_PATH.read_text(encoding="utf-8"))


def _seed_sample_db(db_path: Path) -> None:
    """构造包含多状态案例与弹窗特征的 SQLite 知识库。"""
    old_ts = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat(timespec="seconds")
    fresh_ts = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(timespec="seconds")

    with SqliteKnowledgeStore(str(db_path)) as store:
        # 1) 旧且未命中且未人审 -> 应被 prune 清理
        store.add_repair(
            RepairCase(
                original_selector="#old-unverified",
                new_selector="#old-fixed",
                strategy="heuristic",
                confidence=0.82,
                page_url="http://example.test/a",
                repair_key="rk-old-unverified",
                embedding_version="v1-ngram-512-sem2",
                hit_count=0,
                is_verified=False,
                created_at=old_ts,
                fail_count=0,
                locator_kind="css",
            )
        )
        # 2) 旧且高失效但已人审 -> is_verified=1 永不删
        store.add_repair(
            RepairCase(
                original_selector="#old-verified",
                new_selector="#old-verified-fixed",
                strategy="semantic",
                confidence=0.91,
                page_url="http://example.test/b",
                repair_key="rk-old-verified",
                embedding_version="v2-fastembed-bge-small-zh-v1.5-sem2",
                hit_count=0,
                is_verified=True,
                created_at=old_ts,
                fail_count=3,
                last_fail_at=fresh_ts,
                locator_kind="role",
            )
        )
        # 3) 新鲜但未人审且高失效 (fail_count=2) -> --min-fail-count 2 时可清理
        store.add_repair(
            RepairCase(
                original_selector="#high-fail",
                new_selector="#high-fail-fixed",
                strategy="visual",
                confidence=0.77,
                page_url="http://example.test/c",
                repair_key="rk-high-fail",
                embedding_version="v1-ngram-512-sem2",
                hit_count=2,
                is_verified=False,
                created_at=fresh_ts,
                fail_count=2,
                last_fail_at=fresh_ts,
                locator_kind="testid",
            )
        )
        # 4) 旧但已命中 (hit_count=3) 且低失效 -> 常规年龄 prune 保留
        store.add_repair(
            RepairCase(
                original_selector="#old-hit",
                new_selector="#old-hit-fixed",
                strategy="heuristic",
                confidence=0.88,
                page_url="http://example.test/d",
                repair_key="rk-old-hit",
                embedding_version="v1-ngram-512-sem2",
                hit_count=3,
                is_verified=False,
                created_at=old_ts,
                fail_count=0,
                locator_kind="css",
            )
        )
        store.add_popup(
            PopupFeature(
                signature="promo-modal",
                dismiss_selector="button.close-promo",
                category="promotion",
            )
        )


# ---------------------------------------------------------------------------
# 打包元数据、顶层轻量化与包内独立性守卫
# ---------------------------------------------------------------------------


def test_pyproject_metadata_and_cli_entry_point():
    """pyproject.toml 必须注册 selfheal 入口、版本与 __version__ 一致、补齐可选依赖并移除死依赖。"""
    data = _load_pyproject()
    project = data["project"]

    assert project["version"] == selfheal.__version__
    assert project["license"] == {"text": "MIT"}
    assert project["scripts"]["selfheal"] == "selfheal.cli:main"
    assert "keywords" in project and len(project["keywords"]) >= 3
    assert "classifiers" in project and any("MIT License" in c for c in project["classifiers"])
    assert project["urls"]["Repository"] == "https://github.com/Testamentt/Auto_UITest_SelfHeal"

    opt = project["optional-dependencies"]
    assert not any(dep.startswith("pytest-html") for dep in opt["dev"])
    assert "all" in opt
    all_joined = " ".join(opt["all"])
    for pkg in ("openai", "fastembed", "libcst"):
        assert pkg in all_joined


def test_cli_has_zero_scripts_imports_and_stdlib_only_top_level():
    """cli.py 严禁 import scripts.*，且顶层仅允许标准库导入（保证毫秒级启动）。"""
    tree = ast.parse(_CLI_PATH.read_text(encoding="utf-8"))

    # 全文件扫描：严禁任何对 scripts 的导入
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not (alias.name == "scripts" or alias.name.startswith("scripts."))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not (mod == "scripts" or mod.startswith("scripts."))

    # 顶层扫描：仅标准库（严禁 selfheal.* 与重型第三方库）
    stdlib = sys.stdlib_module_names
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                assert top in stdlib, f"cli.py 顶层存在非标准库导入: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "cli.py 顶层禁止相对导入"
            top = (node.module or "").split(".", 1)[0]
            assert top in stdlib, f"cli.py 顶层存在非标准库导入: {node.module}"


# ---------------------------------------------------------------------------
# --version 与顶层帮助
# ---------------------------------------------------------------------------


def test_cli_version(capsys):
    rc = cli.main(["--version"])
    out = capsys.readouterr().out.strip()
    assert rc == 0
    assert out == f"selfheal {selfheal.__version__}"


def test_cli_no_command_returns_nonzero_and_shows_help(capsys):
    rc = cli.main([])
    out = capsys.readouterr().out
    assert rc == 1
    assert "selfheal" in out
    assert "doctor" in out
    assert "dashboard" in out
    assert "brief" in out
    assert "kb" in out
    assert "patch" in out


# ---------------------------------------------------------------------------
# doctor：环境体检、--json、密钥零泄露、非法配置友好报错、只读探测
# ---------------------------------------------------------------------------


def test_doctor_json_and_zero_secret_leakage(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "readonly-check.db"
    cfg_path = tmp_path / "settings.yaml"
    cfg_path.write_text(
        "\n".join(
            [
                "llm:",
                "  api_key_env: TEST_SELFHEAL_LLM_KEY",
                "vision:",
                "  api_key_env: TEST_SELFHEAL_VLM_KEY",
                "knowledge:",
                f"  path: {db_path.as_posix()}",
            ]
        ),
        encoding="utf-8",
    )

    secret_llm = "sk-live-SUPERSECRET-99887766"
    monkeypatch.setenv("TEST_SELFHEAL_LLM_KEY", secret_llm)
    monkeypatch.delenv("TEST_SELFHEAL_VLM_KEY", raising=False)

    # 1) JSON 输出验证
    rc = cli.main(["doctor", "--config", str(cfg_path), "--json"])
    captured = capsys.readouterr()
    assert rc == 0
    assert secret_llm not in captured.out
    assert secret_llm[:8] not in captured.out
    assert secret_llm not in captured.err

    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["version"] == selfheal.__version__
    assert payload["config"]["valid"] is True
    assert payload["config"]["exists"] is True
    assert payload["knowledge"]["exists"] is False
    # 绝不主动创建知识库文件
    assert not db_path.exists()
    assert payload["api_keys"]["llm"]["env_var"] == "TEST_SELFHEAL_LLM_KEY"
    assert payload["api_keys"]["llm"]["configured"] is True
    assert payload["api_keys"]["llm"]["status"] == "已配置"
    assert payload["api_keys"]["vision"]["env_var"] == "TEST_SELFHEAL_VLM_KEY"
    assert payload["api_keys"]["vision"]["configured"] is False
    assert payload["api_keys"]["vision"]["status"] == "未配置"
    probed_modules = {d["module"] for d in payload["dependencies"]}
    assert {
        "playwright",
        "pydantic",
        "yaml",
        "numpy",
        "bs4",
        "PIL",
        "openai",
        "fastembed",
        "libcst",
        "pytest",
        "allure",
    }.issubset(probed_modules)

    # 2) 人类可读输出同样零密钥泄露
    rc_text = cli.main(["doctor", "--config", str(cfg_path)])
    text_out = capsys.readouterr().out
    assert rc_text == 0
    assert secret_llm not in text_out
    assert secret_llm[:8] not in text_out
    assert "TEST_SELFHEAL_LLM_KEY = 已配置" in text_out
    assert "TEST_SELFHEAL_VLM_KEY = 未配置" in text_out


def test_doctor_invalid_config_friendly_error(tmp_path, capsys):
    bad_cfg = tmp_path / "bad.yaml"
    bad_cfg.write_text("unknown_top_key: 123\n", encoding="utf-8")

    rc = cli.main(["doctor", "--config", str(bad_cfg)])
    out = capsys.readouterr().out
    assert rc == 1
    assert "校验失败" in out
    assert "Traceback" not in out


def test_doctor_missing_explicit_config_returns_nonzero(tmp_path, capsys):
    missing = tmp_path / "does-not-exist.yaml"
    rc = cli.main(["doctor", "--config", str(missing), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["ok"] is False
    assert payload["config"]["exists"] is False
    assert payload["config"]["valid"] is False


def test_doctor_reads_existing_kb_counts_readonly(tmp_path, capsys):
    db_path = tmp_path / "kb.db"
    _seed_sample_db(db_path)
    cfg_path = tmp_path / "settings.yaml"
    cfg_path.write_text(f"knowledge:\n  path: {db_path.as_posix()}\n", encoding="utf-8")

    rc = cli.main(["doctor", "--config", str(cfg_path), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["knowledge"]["exists"] is True
    assert payload["knowledge"]["repairs_count"] == 4
    assert payload["knowledge"]["verified_count"] == 1
    assert payload["knowledge"]["popups_count"] == 1


# ---------------------------------------------------------------------------
# dashboard：参数转发
# ---------------------------------------------------------------------------


def test_dashboard_forwards_args_and_generates_html(tmp_path, capsys):
    records_file = tmp_path / "healing-records.json"
    records_file.write_text(
        json.dumps(
            {
                "records": [
                    {
                        "original_selector": "#old-btn",
                        "new_selector": "#new-btn",
                        "strategy": "heuristic",
                        "confidence": 0.9,
                        "root_cause": "not_found",
                        "success": True,
                        "verified": True,
                        "round": 1,
                    }
                ],
                "cost": {"llm_calls": 0, "vlm_calls": 0, "total_cost": 0.0},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    out_html = tmp_path / "board.html"

    rc = cli.main(
        [
            "dashboard",
            "--records",
            str(records_file),
            "--out",
            str(out_html),
            "--embed-images",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert out_html.is_file()
    assert "单文件内联" in out
    html_text = out_html.read_text(encoding="utf-8")
    assert "#old-btn" in html_text
    assert "#new-btn" in html_text


def test_dashboard_missing_records_returns_nonzero(tmp_path, capsys):
    rc = cli.main(["dashboard", "--records", str(tmp_path / "missing.json")])
    assert rc == 1
    assert "找不到自愈记录文件" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# brief：人审 Markdown 简报
# ---------------------------------------------------------------------------


def test_brief_stdout_and_out_file_with_escaping(tmp_path, capsys):
    records_file = tmp_path / "healing-records.json"
    records_file.write_text(
        json.dumps(
            {
                "records": [
                    {
                        "original_selector": "a|b\n`raw`",
                        "new_selector": "button[data-x='a|b']",
                        "strategy": "semantic",
                        "calibration_key": "semantic_l25",
                        "confidence": 0.87,
                        "root_cause": "not_found",
                        "success": True,
                        "verified": True,
                        "round": 1,
                        "locator_kind": "role",
                        "frame_chain": "frame:#outer >> frame:#inner",
                        "test_nodeid": "tests/e2e/test_demo.py::test_pay",
                        "defined_at": {"file": "pages/pay.py", "line": 12, "class_name": "PayPage"},
                        "invoked_at": {"file": "tests/e2e/test_demo.py", "line": 44},
                    }
                ],
                "cost": {"llm_calls": 1, "vlm_calls": 0, "total_cost": 0.0025},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 1) 打印到 stdout
    rc = cli.main(["brief", "--records", str(records_file)])
    md = capsys.readouterr().out
    assert rc == 0
    assert "# 自愈修复简报" in md
    assert "semantic_l25" in md
    assert "帧链（iframe）" in md
    assert "frame:#outer >> frame:#inner" in md
    assert "PayPage" in md
    assert "tests/e2e/test_demo.py::test_pay" in md
    # 竖线、换行和反引号被安全转义，不破坏表格（CommonMark：尾随反引号两侧加空格）
    assert "| 旧定位 | `` a\\|b `raw` `` |" in md
    assert "| 新定位 | `button[data-x='a\\|b']` |" in md

    # 2) 写入 --out 文件
    out_md = tmp_path / "out" / "brief.md"
    rc2 = cli.main(["brief", "--records", str(records_file), "--out", str(out_md)])
    out2 = capsys.readouterr().out
    assert rc2 == 0
    assert "简报已写入" in out2
    assert out_md.read_text(encoding="utf-8") == md


def test_brief_empty_and_missing_files(tmp_path, capsys):
    empty_file = tmp_path / "empty.json"
    empty_file.write_text(json.dumps({"records": []}), encoding="utf-8")
    rc = cli.main(["brief", "--records", str(empty_file)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "本次会话没有自愈记录" in out

    rc_missing = cli.main(["brief", "--records", str(tmp_path / "no-such.json")])
    assert rc_missing == 1
    assert "找不到自愈记录文件" in capsys.readouterr().err

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    rc_bad = cli.main(["brief", "--records", str(bad_json)])
    assert rc_bad == 1
    assert "解析失败" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# kb：stats / verify / prune / check / vacuum
# ---------------------------------------------------------------------------


def test_kb_stats_text_and_json(tmp_path, capsys):
    db_path = tmp_path / "kb.db"
    _seed_sample_db(db_path)

    rc = cli.main(["kb", "stats", "--db", str(db_path), "--json"])
    stats = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert stats["total"] == 4
    assert stats["verified"] == 1
    assert stats["high_fail_cases"] == 2
    assert stats["popups"] == 1
    assert stats["by_embedding_version"]["v1-ngram-512-sem2"] == 3
    assert stats["by_embedding_version"]["v2-fastembed-bge-small-zh-v1.5-sem2"] == 1
    assert stats["by_locator_kind"]["css"] == 2
    assert stats["by_locator_kind"]["role"] == 1
    assert stats["by_locator_kind"]["testid"] == 1

    rc_txt = cli.main(["kb", "stats", "--db", str(db_path)])
    txt = capsys.readouterr().out
    assert rc_txt == 0
    assert "修复案例总数" in txt
    assert "弹窗特征总数" in txt
    assert "按向量版本分布" in txt
    assert "按定位写法分布" in txt


def test_kb_verify_list_mark_and_revoke(tmp_path, capsys):
    db_path = tmp_path / "kb.db"
    _seed_sample_db(db_path)

    # --list
    rc_list = cli.main(["kb", "verify", "--db", str(db_path), "--list", "--limit", "2"])
    list_out = capsys.readouterr().out
    assert rc_list == 0
    assert "repair_key" in list_out

    # --repair-key 标记为已人审
    rc_mark = cli.main(["kb", "verify", "--db", str(db_path), "--repair-key", "rk-old-unverified"])
    assert rc_mark == 0
    assert "is_verified=True" in capsys.readouterr().out

    with SqliteKnowledgeStore(str(db_path)) as store:
        case = store.find_by_repair_key("rk-old-unverified")
        assert case is not None and case.is_verified is True

    # --revoke 撤销人审标记
    rc_rev = cli.main(
        ["kb", "verify", "--db", str(db_path), "--repair-key", "rk-old-unverified", "--revoke"]
    )
    assert rc_rev == 0
    assert "is_verified=False" in capsys.readouterr().out

    with SqliteKnowledgeStore(str(db_path)) as store:
        case = store.find_by_repair_key("rk-old-unverified")
        assert case is not None and case.is_verified is False

    # --selector 按选择器标记
    rc_sel = cli.main(["kb", "verify", "--db", str(db_path), "--selector", "#high-fail"])
    assert rc_sel == 0
    assert "is_verified=True" in capsys.readouterr().out

    # 不存在的 repair_key 返回非 0
    rc_none = cli.main(["kb", "verify", "--db", str(db_path), "--repair-key", "rk-missing"])
    assert rc_none == 1
    assert "没有命中任何案例" in capsys.readouterr().err


def test_kb_prune_dry_run_and_apply_protects_verified(tmp_path, capsys):
    db_path = tmp_path / "kb.db"
    _seed_sample_db(db_path)

    # 1) 默认 dry-run 不删数据
    rc_dry = cli.main(
        ["kb", "prune", "--db", str(db_path), "--older-than", "30", "--min-fail-count", "2"]
    )
    dry_out = capsys.readouterr().out
    assert rc_dry == 0
    assert "DRY-RUN" in dry_out
    assert "将清理 2 条" in dry_out

    with SqliteKnowledgeStore(str(db_path)) as store:
        assert store.count_repairs() == 4

    # 2) --apply 真删：清理 rk-old-unverified 与 rk-high-fail，绝对保留 is_verified=1 与 hit_count>0 低失效
    rc_apply = cli.main(
        [
            "kb",
            "prune",
            "--db",
            str(db_path),
            "--older-than",
            "30",
            "--min-fail-count",
            "2",
            "--apply",
        ]
    )
    apply_out = capsys.readouterr().out
    assert rc_apply == 0
    assert "已清理 2 条" in apply_out

    with SqliteKnowledgeStore(str(db_path)) as store:
        assert store.count_repairs() == 2
        assert store.find_by_repair_key("rk-old-unverified") is None
        assert store.find_by_repair_key("rk-high-fail") is None
        verified_case = store.find_by_repair_key("rk-old-verified")
        assert verified_case is not None and verified_case.is_verified is True
        assert store.find_by_repair_key("rk-old-hit") is not None


def test_kb_check_and_vacuum(tmp_path, capsys):
    db_path = tmp_path / "kb.db"
    _seed_sample_db(db_path)

    rc_check = cli.main(["kb", "check", "--db", str(db_path)])
    assert rc_check == 0
    assert "完整性校验通过" in capsys.readouterr().out

    # vacuum dry-run
    rc_vac_dry = cli.main(["kb", "vacuum", "--db", str(db_path)])
    assert rc_vac_dry == 0
    assert "DRY-RUN" in capsys.readouterr().out

    # vacuum --apply
    rc_vac_apply = cli.main(["kb", "vacuum", "--db", str(db_path), "--apply"])
    assert rc_vac_apply == 0
    assert "VACUUM 完成" in capsys.readouterr().out

    # 损坏数据库 check 应优雅返回非 0
    corrupt_db = tmp_path / "corrupt.db"
    corrupt_db.write_bytes(b"not a valid sqlite database file content")
    rc_corrupt = cli.main(["kb", "check", "--db", str(corrupt_db)])
    assert rc_corrupt == 1
    assert capsys.readouterr().err.strip() != ""


def test_kb_without_subcommand_returns_nonzero(capsys):
    rc = cli.main(["kb"])
    assert rc == 1
    assert "stats" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# patch：dry-run 预览、--apply 写入、缺 libcst 降级提示
# ---------------------------------------------------------------------------


def _write_patch_fixture(tmp_path: Path) -> tuple[Path, Path]:
    target_py = tmp_path / "tests" / "test_sample.py"
    target_py.parent.mkdir(parents=True, exist_ok=True)
    target_py.write_text(
        'def run(page):\n    page.locator("#old-submit").click()\n',
        encoding="utf-8",
    )
    proposals_dir = tmp_path / "proposals"
    proposals_dir.mkdir()
    (proposals_dir / "p1.json").write_text(
        json.dumps(
            {
                "proposal_id": "p-1",
                "original_selector": "#old-submit",
                "new_selector": "#new-submit",
                "verified": True,
                "confidence": 0.92,
                "locator_kind": "css",
                "defined_at": {"file": "tests/test_sample.py", "line": 2},
                "trace_path": "reports/traces/secret.zip",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return proposals_dir, target_py


def test_patch_missing_libcst_returns_nonzero_with_hint(tmp_path, monkeypatch, capsys):
    proposals_dir, _ = _write_patch_fixture(tmp_path)
    monkeypatch.setattr("selfheal.reporting.code_patcher.is_libcst_available", lambda: False)

    rc = cli.main(["patch", "--proposals-dir", str(proposals_dir), "--repo-root", str(tmp_path)])
    err = capsys.readouterr().err
    assert rc == 1
    assert "libcst" in err
    assert "patch" in err


def test_patch_dry_run_and_apply(tmp_path, monkeypatch, capsys):
    proposals_dir, target_py = _write_patch_fixture(tmp_path)
    before = target_py.read_text(encoding="utf-8")

    if is_libcst_available():
        # 1) dry-run 预览 Unified Diff 且绝不修改磁盘文件
        rc_dry = cli.main(
            ["patch", "--proposals-dir", str(proposals_dir), "--repo-root", str(tmp_path)]
        )
        out_dry = capsys.readouterr().out
        assert rc_dry == 0
        assert "DRY-RUN" in out_dry
        assert "-    page.locator" in out_dry
        assert "+    page.locator" in out_dry
        assert target_py.read_text(encoding="utf-8") == before

        # 2) --apply 真实写盘
        rc_apply = cli.main(
            [
                "patch",
                "--proposals-dir",
                str(proposals_dir),
                "--repo-root",
                str(tmp_path),
                "--apply",
            ]
        )
        out_apply = capsys.readouterr().out
        assert rc_apply == 0
        assert "已写入磁盘" in out_apply
        assert "#new-submit" in target_py.read_text(encoding="utf-8")
    else:
        # 环境未安装 libcst 时通过 stub 验证 dry_run 参数传递、Diff 渲染与 --apply 语义
        calls: list[bool] = []

        def _fake_apply(proposals, repo_root, *, min_confidence, patch_multi_ref, dry_run):
            calls.append(dry_run)
            if not dry_run:
                target_py.write_text(before.replace("#old-submit", "#new-submit"), encoding="utf-8")
            return PatchBatchReport(
                libcst_available=True,
                applied_files=("tests/test_sample.py",),
                results=(
                    PatchResult(
                        proposal_id="p-1",
                        original_selector="#old-submit",
                        new_selector="#new-submit",
                        target_file="tests/test_sample.py",
                        target_line=2,
                        status="applied",
                        action="same_kind_update",
                        reason="applied",
                        diff_preview='--- a/tests/test_sample.py\n+++ b/tests/test_sample.py\n-    page.locator("#old-submit").click()\n+    page.locator("#new-submit").click()\n',
                    ),
                ),
            )

        monkeypatch.setattr("selfheal.reporting.code_patcher.apply_proposals", _fake_apply)

        rc_dry = cli.main(
            ["patch", "--proposals-dir", str(proposals_dir), "--repo-root", str(tmp_path)]
        )
        out_dry = capsys.readouterr().out
        assert rc_dry == 0
        assert calls == [True]
        assert "DRY-RUN" in out_dry
        assert "#new-submit" in out_dry
        assert target_py.read_text(encoding="utf-8") == before

        rc_apply = cli.main(
            [
                "patch",
                "--proposals-dir",
                str(proposals_dir),
                "--repo-root",
                str(tmp_path),
                "--apply",
            ]
        )
        out_apply = capsys.readouterr().out
        assert rc_apply == 0
        assert calls == [True, False]
        assert "已写入磁盘" in out_apply
        assert "#new-submit" in target_py.read_text(encoding="utf-8")


def test_patch_empty_dir_and_invalid_confidence(tmp_path, capsys):
    rc_empty = cli.main(["patch", "--proposals-dir", str(tmp_path / "empty")])
    assert rc_empty == 0
    assert "未找到可处理的修复建议" in capsys.readouterr().out

    rc_bad = cli.main(["patch", "--min-confidence", "1.5"])
    assert rc_bad == 1
    assert "--min-confidence" in capsys.readouterr().err


def test_sqlite_readonly_helper_does_not_create_db(tmp_path):
    """确保只读探测不会触发建库。"""
    missing = tmp_path / "never-created.db"
    info = cli._probe_knowledge_readonly(str(missing))  # noqa: SLF001 - 单测直测内部只读护栏
    assert info["exists"] is False
    assert not missing.exists()
    with pytest.raises(sqlite3.OperationalError):
        cli._connect_readonly(missing)  # noqa: SLF001
    assert not missing.exists()

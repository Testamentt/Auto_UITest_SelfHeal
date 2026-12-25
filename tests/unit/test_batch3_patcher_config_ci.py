# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""Batch 3 单元测试：LibCST 补丁器、propose_pr、Windows 路径、conftest/plugin、脚本与 CI 修复。"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import ab_compare  # noqa: E402
import knowledge_admin  # noqa: E402
import propose_pr  # noqa: E402

from selfheal.config import _resolve_relative, load_settings
from selfheal.knowledge.schema import RepairCase
from selfheal.knowledge.sqlite_store import SqliteKnowledgeStore
from selfheal.llm.embedding import NgramEmbedding
from selfheal.plugin import pytest_plugin
from selfheal.reporting import code_patcher
from selfheal.reporting.dashboard import render_dashboard
from selfheal.reporting.hooks import HealingRecord

pytestmark = pytest.mark.unit

_requires_libcst = pytest.mark.skipif(
    not code_patcher.is_libcst_available(), reason="未安装可选依赖 libcst"
)


def _proposal(file_rel: str, line: int, orig: str, new: str, **extra) -> dict:
    data = {
        "created_at": "2026-12-25T00:00:00+00:00",
        "original_selector": orig,
        "new_selector": new,
        "strategy": "heuristic",
        "confidence": 0.95,
        "page_url": "file:///demo",
        "root_cause": "not_found",
        "verified": True,
        "applied": False,
        "locator_kind": "css",
        "defined_at": {"file": file_rel, "line": line, "function": "act", "class_name": "Page"},
        "invoked_at": {"file": file_rel, "line": line, "function": "act", "class_name": "Page"},
    }
    data.update(extra)
    return data


# --- P1-10 & P2-16 & P3-19: LibCST 补丁器修复 ---


@_requires_libcst
def test_p1_10_single_ref_constant_not_listed_in_multi_ref_items(tmp_path):
    src = 'BTN = "#old"\nclass P:\n    def f(self):\n        self.locator(BTN).click()\n'
    target = tmp_path / "tests" / "p.py"
    target.parent.mkdir(parents=True)
    target.write_text(src, encoding="utf-8")

    report = code_patcher.apply_proposals(
        [_proposal("tests/p.py", 4, "#old", "#new")], repo_root=tmp_path
    )
    assert report.results[0].action == "constant_update"
    assert report.multi_ref_items == []


@_requires_libcst
def test_p1_10_patch_multi_ref_two_calls_never_mutates_shared_constant(tmp_path):
    """冻结初始常量引用计数表：--patch-multi-ref 同时修两处调用时绝不退化改写共享常量定义。"""
    src = (
        'SHARED = "#shared-old"\n'
        "class P:\n"
        "    def a(self):\n"
        "        self.locator(SHARED).click()\n"
        "    def b(self):\n"
        "        self.locator(SHARED).click()\n"
    )
    target = tmp_path / "tests" / "p.py"
    target.parent.mkdir(parents=True)
    target.write_text(src, encoding="utf-8")

    report = code_patcher.apply_proposals(
        [
            _proposal("tests/p.py", 4, "#shared-old", "#new-a"),
            _proposal("tests/p.py", 6, "#shared-old", "#new-b"),
        ],
        repo_root=tmp_path,
        patch_multi_ref=True,
    )
    assert all(
        r.status == "applied" and r.action == "multi_ref_callsite_update" for r in report.results
    )
    updated = target.read_text(encoding="utf-8")
    assert 'SHARED = "#shared-old"' in updated
    assert "self.locator('#new-a').click()" in updated
    assert "self.locator('#new-b').click()" in updated


@_requires_libcst
def test_p1_10_class_constant_bare_ref_instance_ref_and_reassignment(tmp_path):
    """类常量：检测类体裸名引用、同模块实例属性引用、以及方法内 self.CONST 重赋值。"""
    # 1) 类体裸名引用（OTHER = BTN）使 BTN 引用数 >= 2 → 默认跳过不改写常量
    src_bare = (
        "class P:\n"
        '    BTN = "#old"\n'
        "    OTHER = BTN\n"
        "    def a(self):\n"
        "        self.locator(self.BTN).click()\n"
    )
    f1 = tmp_path / "tests" / "bare.py"
    f1.parent.mkdir(parents=True)
    f1.write_text(src_bare, encoding="utf-8")
    r1 = code_patcher.apply_proposals(
        [_proposal("tests/bare.py", 5, "#old", "#new")], repo_root=tmp_path
    )
    assert r1.results[0].status == "skipped" and r1.results[0].reason == "multi_ref_constant"
    assert len(r1.results[0].constant_refs) >= 2

    # 2) 同模块实例引用 p.BTN 使引用数 >= 2 → 默认跳过
    src_inst = (
        "class P:\n"
        '    BTN = "#old"\n'
        "    def a(self):\n"
        "        self.locator(self.BTN).click()\n"
        "p = P()\n"
        "x = p.BTN\n"
    )
    f2 = tmp_path / "tests" / "inst.py"
    f2.write_text(src_inst, encoding="utf-8")
    r2 = code_patcher.apply_proposals(
        [_proposal("tests/inst.py", 4, "#old", "#new")], repo_root=tmp_path
    )
    assert r2.results[0].status == "skipped" and r2.results[0].reason == "multi_ref_constant"

    # 3) 方法内 self.BTN = "#mut" 重赋值 → 判定 reassigned_constant 跳过
    src_mut = (
        "class P:\n"
        '    BTN = "#old"\n'
        "    def mutate(self):\n"
        '        self.BTN = "#mut"\n'
        "    def a(self):\n"
        "        self.locator(self.BTN).click()\n"
    )
    f3 = tmp_path / "tests" / "mut.py"
    f3.write_text(src_mut, encoding="utf-8")
    r3 = code_patcher.apply_proposals(
        [_proposal("tests/mut.py", 6, "#old", "#new")], repo_root=tmp_path
    )
    assert r3.results[0].status == "skipped" and r3.results[0].reason == "reassigned_constant"


@_requires_libcst
def test_p2_16_and_p3_19_multiline_constant_shift_nan_conf_and_bool_int_strictness(tmp_path):
    """多行拼接常量更新不漂移下方补丁行号；NaN 置信度拒收；True != 1 严格判等。"""
    src = (
        "BTN = (\n"
        '    "#old"\n'
        '    "-btn"\n'
        ")\n"
        "class P:\n"
        "    def a(self):\n"
        '        self.get_by_role("heading", level=1).click()\n'
        "    def b(self):\n"
        "        self.locator(BTN).click()\n"
    )
    f = tmp_path / "tests" / "shift.py"
    f.parent.mkdir(parents=True)
    f.write_text(src, encoding="utf-8")

    # 1) NaN 置信度必须被 low_confidence 拒绝
    r_nan = code_patcher.apply_proposals(
        [_proposal("tests/shift.py", 9, "#old-btn", "#new-btn", confidence=float("nan"))],
        repo_root=tmp_path,
    )
    assert r_nan.results[0].status == "skipped" and r_nan.results[0].reason == "low_confidence"

    # 2) level=True 与源码 level=1 类型不同，严禁误改
    r_bool = code_patcher.apply_proposals(
        [
            _proposal(
                "tests/shift.py",
                7,
                "role:heading",
                "#h1",
                locator_kind="role",
                locator_spec={"kind": "role", "value": "heading", "options": {"level": True}},
            )
        ],
        repo_root=tmp_path,
    )
    assert (
        r_bool.results[0].status == "skipped" and r_bool.results[0].reason == "call_site_not_found"
    )

    # 3) 顶部多行常量在行 9 触发改写（缩减 2 行）后，行 7（上方）与行 10（下方）均能正确对齐
    src2 = (
        "TOP = (\n"
        '    "#top"\n'
        '    "-old"\n'
        ")\n"
        "class P:\n"
        "    def a(self):\n"
        '        self.locator("#other-old").click()\n'
        "    def b(self):\n"
        "        self.locator(TOP).click()\n"
    )
    f2 = tmp_path / "tests" / "shift2.py"
    f2.write_text(src2, encoding="utf-8")
    r_both = code_patcher.apply_proposals(
        [
            _proposal("tests/shift2.py", 9, "#top-old", "#top-new"),
            _proposal("tests/shift2.py", 7, "#other-old", "#other-new"),
        ],
        repo_root=tmp_path,
    )
    assert all(r.status == "applied" for r in r_both.results)
    out = f2.read_text(encoding="utf-8")
    assert "TOP = '#top-new'" in out
    assert "self.locator('#other-new').click()" in out


def test_p1_10_propose_pr_checks_open_pr_before_running_patcher(tmp_path, monkeypatch):
    """已有 open PR 时必须在改盘前短路，绝不调用 _run_code_patcher 留下脏工作区。"""
    pdir = tmp_path / "proposals"
    pdir.mkdir()
    (pdir / "p1.json").write_text(
        json.dumps(_proposal("tests/p.py", 2, "#old", "#new")), encoding="utf-8"
    )
    called = []
    monkeypatch.setattr(propose_pr, "has_open_pr", lambda label: True)
    monkeypatch.setattr(propose_pr, "_run_code_patcher", lambda *a, **k: called.append(1))
    rc = propose_pr.main(
        ["--proposals-dir", str(pdir), "--apply-patches", "--repo-root", str(tmp_path)]
    )
    assert rc == 0
    assert called == []


# --- P1-12: Windows 路径 / :memory: / pytest_plugin 容错 ---


def test_p1_12_resolve_relative_preserves_sqlite_memory_and_uri():
    assert _resolve_relative(":memory:") == ":memory:"
    assert _resolve_relative("file::memory:?cache=shared") == "file::memory:?cache=shared"
    if os.name == "nt":
        with pytest.raises(ValueError, match="禁止使用"):
            _resolve_relative("/reports/traces")
        with pytest.raises(ValueError, match="禁止使用"):
            _resolve_relative("C:relative/path")


def test_p1_12_load_settings_with_memory_knowledge_path(tmp_path):
    cfg = tmp_path / "s.yaml"
    cfg.write_text("knowledge:\n  backend: sqlite\n  path: ':memory:'\n", encoding="utf-8")
    loaded = load_settings(cfg)
    assert loaded.knowledge.path == ":memory:"


def test_p2_17_read_shards_survives_corrupted_record_and_worker_writes_stats_only(tmp_path):
    bad_shard = tmp_path / ".healing-shard-gw0.json"
    bad_shard.write_text(
        json.dumps(
            {
                "records": [
                    {
                        "original_selector": "#ok",
                        "new_selector": "#n",
                        "strategy": "heuristic",
                        "confidence": 0.9,
                        "root_cause": "not_found",
                        "success": True,
                        "unknown_future_col": 123,
                    },
                    {"original_selector": "#broken-missing-required"},
                    "not-a-dict",
                ],
                "stats": {"llm_calls": 2, "bad_stat": "NaN"},
            }
        ),
        encoding="utf-8",
    )
    records, stats = pytest_plugin.read_shards(tmp_path)
    assert len(records) == 1 and records[0].original_selector == "#ok"
    assert stats["llm_calls"] == 2

    # worker 无 records 但有 stats 时仍需写分片
    worker_cfg = SimpleNamespace(workerinput={"workerid": "gw1"})
    pytest_plugin.finalize_healing_reports(worker_cfg, [], {"llm_calls": 3}, reports_dir=tmp_path)
    assert (tmp_path / ".healing-shard-gw1.json").exists()

    # controller 在合并结果为空时仍须在 finally 清理分片
    ctrl_dir = tmp_path / "empty_ctrl"
    ctrl_dir.mkdir()
    (ctrl_dir / ".healing-shard-gw0.json").write_text('{"records":[],"stats":{}}', encoding="utf-8")
    pytest_plugin.finalize_healing_reports(SimpleNamespace(), [], {}, reports_dir=ctrl_dir)
    assert list(ctrl_dir.glob(".healing-shard-*.json")) == []


# --- P2-12: knowledge_admin --reindex 乐观锁防并发 Lost Update ---


def test_p2_12_reindex_optimistic_lock_does_not_overwrite_concurrent_edit(tmp_path, monkeypatch):
    db_path = tmp_path / "kb.db"
    store = SqliteKnowledgeStore(str(db_path))
    emb = NgramEmbedding(dim=64)
    store.add_repair(
        RepairCase(
            original_selector="#old",
            new_selector="#new",
            strategy="heuristic",
            confidence=0.9,
            page_url="https://x/p",
            page_fingerprint="pfp",
            repair_key="rk-1",
            semantic_text="原始文案",
            embedding=emb.embed("原始文案"),
            embedding_version="old-ver",
            is_verified=True,
        )
    )
    store.close()

    # 在 embed_many 期间模拟并发进程修改了该行的 semantic_text
    new_emb = NgramEmbedding(dim=128)
    orig_embed_many = new_emb.embed_many

    def _racing_embed_many(texts):
        vecs = orig_embed_many(texts)
        c2 = sqlite3.connect(str(db_path))
        c2.execute("UPDATE repairs SET semantic_text = '并发新文案' WHERE repair_key = 'rk-1'")
        c2.commit()
        c2.close()
        return vecs

    monkeypatch.setattr(new_emb, "embed_many", _racing_embed_many)
    res = knowledge_admin.reindex_embeddings(db_path, new_emb, apply=True)
    assert res["updated"] == 0  # 乐观锁拦截，绝不把旧文案向量覆盖写到新文案行上

    c3 = sqlite3.connect(str(db_path))
    row = c3.execute(
        "SELECT semantic_text, embedding_version FROM repairs WHERE repair_key = 'rk-1'"
    ).fetchone()
    c3.close()
    assert row == ("并发新文案", "old-ver")


# --- P2-18 & P2-19: dashboard trace shell-quote & ab_compare skipped 口径 ---


def test_p2_18_dashboard_quotes_trace_path_with_spaces_and_uses_new_flag():
    rec_with_space = HealingRecord(
        original_selector="#a",
        new_selector="#b",
        strategy="heuristic",
        confidence=0.9,
        root_cause="not_found",
        success=True,
        verified=True,
        trace_path="reports/traces/my trace; echo hi.zip",
    )
    rec_no_trace = HealingRecord(
        original_selector="#c",
        new_selector="#d",
        strategy="heuristic",
        confidence=0.9,
        root_cause="not_found",
        success=True,
        verified=True,
    )
    html_text = render_dashboard([rec_with_space, rec_no_trace])
    assert "playwright show-trace &#x27;reports/traces/my trace; echo hi.zip&#x27;" in html_text
    assert "--selfheal-trace" in html_text
    assert "--trace-healing" not in html_text


def test_p2_19_ab_compare_handles_skipped_and_missing_junit(tmp_path):
    assert ab_compare.parse_junit(tmp_path / "missing.xml") == {}

    rows, summary = ab_compare.build_rows(
        {"test_ab_s1[disabled]": {"result": "failed", "time": 0.0}},
        {"test_ab_s1[healing]": {"result": "skipped", "time": 0.0}},
    )
    assert rows[0]["value"] == "—"
    assert summary["not_run"] == "1"

    m_rows, m_sum = ab_compare.build_rows_multi(
        [{"test_ab_s1[disabled]": {"result": "skipped", "time": 0.0}}],
        [{"test_ab_s1[healing]": {"result": "skipped", "time": 0.0}}],
    )
    assert m_rows[0]["value"] == "—（已跳过）"
    assert m_sum["not_run"] == "1"

# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""阶段 5 P2-1 单元测试：帧链规范化、SQLite 2→3 并发迁移、双端隔离、帧内负反馈与 Shadow DOM 禁 XPath。"""

from __future__ import annotations

import hashlib
import multiprocessing
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from selfheal.agent.context import HealingContext
from selfheal.agent.diagnose_llm import LLMDiagnoser
from selfheal.agent.fix_generator import FixGenerator
from selfheal.agent.persistence import PersistenceHandler
from selfheal.agent.strategies.base import RepairCandidate, RepairStrategy
from selfheal.agent.strategies.semantic import SemanticStrategy
from selfheal.collect.collector import Scene, screenshot_with_safe_mask
from selfheal.config import Settings
from selfheal.contracts import format_frame_chain, normalize_frame_chain
from selfheal.dom import (
    Element,
    ElementContext,
    build_compact_dom,
    build_stable_selector,
    compute_repair_key,
    is_xpath_selector,
)
from selfheal.engine.healing_locator import HealingFrameLocator, HealingLocator
from selfheal.knowledge.schema import CaseRef, RepairCase, RepairQuery
from selfheal.knowledge.sqlite_store import SCHEMA_VERSION, SqliteKnowledgeStore
from selfheal.knowledge.store import KnowledgeStore
from selfheal.llm.embedding import NgramEmbedding
from selfheal.reporting.dashboard import render_dashboard
from selfheal.reporting.hooks import HealingRecord, HealingReporter

pytestmark = pytest.mark.unit


def _create_v2_db(db_path: Path) -> None:
    """构造阶段 3/4 版本的 user_version=2 数据库（含旧 3 列 idx_repairs_unique，缺 frame_chain）。"""
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE repairs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            original_selector TEXT NOT NULL,
            new_selector TEXT NOT NULL,
            strategy TEXT,
            confidence REAL,
            page_url TEXT,
            dom_fingerprint TEXT,
            page_fingerprint TEXT,
            repair_key TEXT,
            semantic_text TEXT,
            embedding BLOB,
            embedding_version TEXT,
            hit_count INTEGER DEFAULT 0,
            last_hit_at TEXT,
            is_verified INTEGER DEFAULT 0,
            created_at TEXT,
            fail_count INTEGER DEFAULT 0,
            last_fail_at TEXT,
            locator_kind TEXT DEFAULT 'css'
        );
        CREATE TABLE popups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            signature TEXT NOT NULL,
            dismiss_selector TEXT NOT NULL,
            category TEXT DEFAULT 'generic'
        );
        CREATE UNIQUE INDEX idx_repairs_unique
            ON repairs(original_selector, new_selector, dom_fingerprint);
        CREATE UNIQUE INDEX idx_popups_signature ON popups(signature);
        INSERT INTO repairs (
            original_selector, new_selector, strategy, confidence, page_url,
            dom_fingerprint, page_fingerprint, repair_key, created_at
        ) VALUES (
            '#old-main', '#new-main', 'heuristic', 0.9, 'https://example.com/a',
            'fp1', 'pfp1', 'v2:mainkey', '2026-12-01T00:00:00+00:00'
        );
        PRAGMA user_version = 2;
        """
    )
    conn.commit()
    conn.close()


def _mp_worker_open_v2(args: tuple[str, int]) -> tuple[int, str | None]:
    db_path, idx = args
    try:
        store = SqliteKnowledgeStore(db_path)
        try:
            store.add_repair(
                RepairCase(
                    original_selector="#old-btn",
                    new_selector="#new-btn",
                    strategy="heuristic",
                    confidence=0.9,
                    page_url="https://example.com/a",
                    dom_fingerprint="same-fp",
                    page_fingerprint="same-pfp",
                    repair_key=f"v2:k{idx}",
                    frame_chain=f"frame:#f{idx}",
                )
            )
            ver = int(store._conn.execute("PRAGMA user_version").fetchone()[0])
            return ver, None
        finally:
            store.close()
    except Exception as exc:  # noqa: BLE001
        return -1, f"{type(exc).__name__}: {exc}"


def test_frame_chain_normalization_preserves_playwright_chaining_operator():
    """normalize_frame_chain 仅在 'frame:' 前缀时按 ' >> frame:' 拆段，不撕裂 'div >> iframe'。"""
    assert normalize_frame_chain(None) == ()
    assert normalize_frame_chain("") == ()
    assert normalize_frame_chain(()) == ()
    assert format_frame_chain(()) == ""

    assert normalize_frame_chain("div >> iframe") == ("div >> iframe",)
    formatted = format_frame_chain(("div >> iframe",))
    assert formatted == "frame:div >> iframe"
    assert normalize_frame_chain(formatted) == ("div >> iframe",)

    nested = format_frame_chain(("div >> iframe.outer", "#inner"))
    assert nested == "frame:div >> iframe.outer >> frame:#inner"
    assert normalize_frame_chain(nested) == ("div >> iframe.outer", "#inner")


def test_compute_repair_key_main_frame_compatibility_and_frame_isolation():
    """主 frame repair_key 逐字兼容旧公式；非空帧链归一且与主 frame / 异帧互斥。"""
    legacy_expected = "v2:" + hashlib.md5(b"pfp1|body>button:nth-of-type(1)").hexdigest()
    assert compute_repair_key("pfp1", "body>button:nth-of-type(1)") == legacy_expected
    assert (
        compute_repair_key("pfp1", "body>button:nth-of-type(1)", frame_chain=()) == legacy_expected
    )
    assert (
        compute_repair_key("pfp1", "body>button:nth-of-type(1)", frame_chain="") == legacy_expected
    )

    k_tuple = compute_repair_key("pfp1", "body>button:nth-of-type(1)", frame_chain=("#f1",))
    k_str = compute_repair_key("pfp1", "body>button:nth-of-type(1)", frame_chain="frame:#f1")
    k_other = compute_repair_key("pfp1", "body>button:nth-of-type(1)", frame_chain=("#f2",))
    assert k_tuple == k_str
    assert k_tuple != legacy_expected
    assert k_tuple != k_other


def test_multiprocess_concurrent_migration_2_to_3_and_4col_unique_index(tmp_path):
    """多进程并发打开 v2 库：0 锁错升级至 v3、补 frame_chain、重建 4 列唯一索引防双帧覆写。"""
    db_path = tmp_path / "mp_v2.db"
    _create_v2_db(db_path)

    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(processes=6) as pool:
        results = pool.map(_mp_worker_open_v2, [(str(db_path), i) for i in range(6)])

    assert all(err is None for _, err in results), f"并发迁移出错: {results}"
    assert all(ver == SCHEMA_VERSION == 3 for ver, _ in results)

    conn = sqlite3.connect(str(db_path))
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(repairs)")}
        assert "frame_chain" in cols
        idx_cols = [row[2] for row in conn.execute("PRAGMA index_info(idx_repairs_unique)")]
        assert idx_cols == ["original_selector", "new_selector", "dom_fingerprint", "frame_chain"]
        # 1 条历史主 frame + 6 条同结构不同 frame_chain 的独立记录全部共存（无互相覆盖）
        total = conn.execute("SELECT COUNT(*) FROM repairs").fetchone()[0]
        assert total == 7
        null_fc = conn.execute("SELECT COUNT(*) FROM repairs WHERE frame_chain IS NULL").fetchone()[
            0
        ]
        assert null_fc == 0
    finally:
        conn.close()


@pytest.mark.parametrize("backend_kind", ["memory", "sqlite"])
def test_memory_and_sqlite_frame_chain_isolation_parity(backend_kind, tmp_path):
    """Memory 与 SQLite 在 L1 / legacy / L3 / 复用负反馈上的 frame_chain 强隔离 100% 等价。"""
    store = (
        KnowledgeStore()
        if backend_kind == "memory"
        else SqliteKnowledgeStore(str(tmp_path / "parity.db"))
    )
    emb = NgramEmbedding()
    vec = emb.embed("确认提交")
    try:
        case_a = RepairCase(
            original_selector="#old",
            new_selector="#new-a",
            strategy="heuristic",
            confidence=0.9,
            page_url="https://demo",
            dom_fingerprint="same-fp",
            page_fingerprint="same-pfp",
            repair_key="v2:shared",
            semantic_text="确认提交",
            embedding=vec,
            embedding_version=emb.embedding_version,
            frame_chain="frame:#f1",
        )
        case_b = RepairCase(
            original_selector="#old",
            new_selector="#new-b",
            strategy="heuristic",
            confidence=0.9,
            page_url="https://demo",
            dom_fingerprint="same-fp",
            page_fingerprint="same-pfp",
            repair_key="v2:shared",
            semantic_text="确认提交",
            embedding=vec,
            embedding_version=emb.embedding_version,
            frame_chain="frame:#f2",
        )
        store.add_repair(case_a)
        store.add_repair(case_b)
        assert store.count_repairs() == 2

        assert (
            store.find_by_repair_key("v2:shared", frame_chain="frame:#f1").new_selector == "#new-a"
        )
        assert (
            store.find_by_repair_key("v2:shared", frame_chain="frame:#f2").new_selector == "#new-b"
        )
        assert store.find_by_repair_key("v2:shared", frame_chain="") is None

        q_a = store.query(RepairQuery("#old", "same-fp", "v2:shared", frame_chain="frame:#f1"))
        assert len(q_a) == 1 and q_a[0][0].new_selector == "#new-a"

        sem_b = store.find_semantic(vec, "same-pfp", emb.embedding_version, frame_chain="frame:#f2")
        assert len(sem_b) == 1 and sem_b[0][0].new_selector == "#new-b"
        assert store.find_semantic(vec, "same-pfp", emb.embedding_version, frame_chain="") == []

        # 负反馈仅命中 frame:#f1，不波及 frame:#f2
        updated = store.record_reuse_failure(CaseRef.from_case(case_a))
        assert updated is not None and updated.fail_count == 1
        assert store.find_by_repair_key("v2:shared", frame_chain="frame:#f2").fail_count == 0
    finally:
        store.close()


def test_handle_reuse_failure_propagates_frame_chain_to_dom_and_selector_exists():
    """iframe 复用失败时 handle_reuse_failure 必须按 entry.ref.frame_chain 查目标帧而非顶层页面。"""
    store = KnowledgeStore()
    case = RepairCase(
        original_selector="#old-btn",
        new_selector="#btn-in-frame",
        strategy="heuristic",
        confidence=0.9,
        page_url="https://demo",
        dom_fingerprint="fp1",
        page_fingerprint="pfp1",
        repair_key="v2:rk1",
        frame_chain="frame:#f1",
    )
    store.add_repair(case)

    class _FakeLoc:
        def __init__(self, cnt: int):
            self._cnt = cnt

        def count(self) -> int:
            return self._cnt

    class _FakeFrameLocator:
        def __init__(self, present: set[str]):
            self._present = present

        def locator(self, sel: str) -> _FakeLoc:
            return _FakeLoc(1 if sel in self._present else 0)

    class _FakePage:
        def __init__(self, frame_present: set[str]):
            self._fl = _FakeFrameLocator(frame_present)

        def locator(self, _sel: str) -> _FakeLoc:
            # 顶层页面永远没有 #btn-in-frame
            return _FakeLoc(0)

        def frame_locator(self, sel: str) -> _FakeFrameLocator:
            assert sel == "#f1"
            return self._fl

    captured_dom_frames: list[str] = []

    def _dom_provider(frame_chain: str = "") -> str:
        captured_dom_frames.append(frame_chain)
        return '<button id="btn-in-frame">确认</button>'

    settings = Settings()
    settings.browser.evidence_screenshots = False
    # 情况 A：目标 iframe 内 #btn-in-frame 健康存在（顶层不存在）→ 不得误记负反馈！
    handler_ok = PersistenceHandler(
        settings,
        store,
        HealingReporter(),
        None,
        _FakePage({"#btn-in-frame"}),
        dom_provider=_dom_provider,
    )
    ctx = HealingContext(
        scene=Scene(
            url="https://demo",
            dom_snapshot='<button id="btn-in-frame">确认</button>',
            frame_chain="frame:#f1",
        ),
        original_selector="#old-btn",
        description="确认",
        dom_fingerprint="fp1",
        page_fingerprint="pfp1",
        element_context=ElementContext(text="确认", tag_path="body>button:nth-of-type(1)"),
        frame_chain=("#f1",),
    )
    rid = handler_ok._register_reuse(ctx, CaseRef.from_case(case), "l1")
    res_ok = handler_ok.handle_reuse_failure(rid)
    assert captured_dom_frames == ["frame:#f1"]
    assert res_ok.recorded is False
    assert res_ok.reason == "ambiguous_or_non_locator_failure"
    assert store.find_by_repair_key("v2:rk1", frame_chain="frame:#f1").fail_count == 0

    # 情况 B：目标 iframe 内 #btn-in-frame 真缺失 → 准确记负反馈 fail_count=1
    handler_missing = PersistenceHandler(
        settings,
        store,
        HealingReporter(),
        None,
        _FakePage(set()),
        dom_provider=_dom_provider,
    )
    rid2 = handler_missing._register_reuse(ctx, CaseRef.from_case(case), "l1")
    res_missing = handler_missing.handle_reuse_failure(rid2)
    assert res_missing.recorded is True
    assert res_missing.reason == "selector_not_unique"
    assert store.find_by_repair_key("v2:rk1", frame_chain="frame:#f1").fail_count == 1


def test_semantic_strategy_reads_scene_frame_chain_directly():
    """SemanticStrategy 不在 __init__ 存 frame_chain，直接读取 scene.frame_chain 实现跨帧 L3 隔离。"""
    store = KnowledgeStore()
    emb = NgramEmbedding()
    vec = emb.embed("提交订单")
    store.add_repair(
        RepairCase(
            original_selector="#old",
            new_selector="#frame-a-btn",
            strategy="heuristic",
            confidence=0.9,
            page_url="https://demo",
            page_fingerprint="pfp1",
            repair_key="v2:a",
            semantic_text="提交订单",
            embedding=vec,
            embedding_version=emb.embedding_version,
            is_verified=True,
            frame_chain="frame:#fa",
        )
    )
    strat = SemanticStrategy(
        knowledge=store,
        embedding=emb,
        page_fingerprint="pfp1",
        element_context=ElementContext(text="提交订单"),
        selector_validator=lambda _sel: True,
    )
    hit_a = strat.repair(Scene(url="https://demo", frame_chain="frame:#fa"), "#old", "提交订单")
    hit_b = strat.repair(Scene(url="https://demo", frame_chain="frame:#fb"), "#old", "提交订单")
    assert hit_a is not None and hit_a.selector == "#frame-a-btn"
    assert hit_b is None


def test_shadow_dom_xpath_ban_compact_tag_and_llm_diagnoser_visibility():
    """Shadow DOM 禁 XPath（selector_builder + FixGenerator）、compact 标 [shadow]、LLMDiagnoser 可见。"""
    assert is_xpath_selector("//button[@id='x']") is True
    assert is_xpath_selector("xpath=//button") is True
    assert is_xpath_selector(".. >> button") is True
    assert is_xpath_selector("#submit") is False

    shadow_input = Element("input", [("name", "otp_code")], in_shadow=True)
    sel = build_stable_selector(shadow_input)
    assert sel == 'input[name="otp_code"]'
    assert not is_xpath_selector(sel)

    shadow_btn = Element("button", [("id", "sh-btn")], in_shadow=True)
    shadow_btn.text = "确认"
    rows = build_compact_dom("<div id='host'></div>", elements=[shadow_btn])
    assert len(rows) == 1 and "[shadow]" in rows[0]

    # LLMDiagnoser 必须把 native_elements 传入 build_compact_dom，使 Shadow 控件对模型可见
    prompts: list[str] = []

    class _FakeLLM:
        def chat(self, messages):
            prompts.append(messages[0].content)
            return '{"root_cause": "not_found", "reason": "按钮已改名"}'

    diag = LLMDiagnoser(_FakeLLM())
    scene = Scene(
        url="https://demo", dom_snapshot="<div id='host'></div>", native_elements=[shadow_btn]
    )
    assert diag.diagnose(scene, "#old-btn") == "not_found"
    assert "#sh-btn" in prompts[0] and "[shadow]" in prompts[0]

    # FixGenerator 在 Shadow 场景强制拒绝 XPath 候选
    class _XPathStrategy(RepairStrategy):
        name = "heuristic"

        def repair(self, scene, original_selector, description=None):
            return RepairCandidate(
                selector="//button[text()='确认']", confidence=0.95, strategy="heuristic"
            )

    cfg = Settings()
    cfg.healing.strategy_order = ["heuristic"]
    fg = FixGenerator(
        cfg,
        KnowledgeStore(),
        HealingReporter(),
        SimpleNamespace(diagnose=lambda *a, **kw: "not_found"),
        None,
        None,
        None,
        None,
        None,
        {"heuristic": _XPathStrategy},
    )
    ctx = HealingContext(
        scene=scene,
        original_selector="#old",
        description="确认",
        dom_fingerprint="fp",
        page_fingerprint="pfp",
    )
    best, rejected = fg._select_candidates(ctx)
    assert best is None
    assert rejected is not None and rejected.selector == "//button[text()='确认']"


def test_screenshot_with_safe_mask_preserves_scope_pairs_on_fallback():
    """多遮罩降级探测必须在各自 (scope, sel) 上校验，绝不把 iframe 遮罩退回顶层 page。"""
    probed: list[tuple[str, str]] = []

    class _FakeLoc:
        def __init__(self, scope_name: str, sel: str, broken: bool = False):
            self.scope_name = scope_name
            self.sel = sel
            self._broken = broken

        def count(self) -> int:
            probed.append((self.scope_name, self.sel))
            if self._broken:
                raise RuntimeError("bad selector")
            return 1

    class _Scope:
        def __init__(self, name: str):
            self.name = name

        def locator(self, sel: str) -> _FakeLoc:
            return _FakeLoc(self.name, sel, broken=(sel == "bad["))

    class _Page(_Scope):
        def __init__(self):
            super().__init__("page")
            self.calls: list[list[tuple[str, str]]] = []

        def screenshot(self, **kwargs):
            mask = kwargs.get("mask") or []
            pairs = [(m.scope_name, m.sel) for m in mask]
            self.calls.append(pairs)
            if any(sel == "bad[" for _, sel in pairs):
                raise RuntimeError("invalid mask")
            return b"PNG-OK"

    page = _Page()
    frame_scope = _Scope("iframe:#f1")
    out = screenshot_with_safe_mask(
        page, ["input[type='password']", "bad["], extra_mask_scopes=(frame_scope,)
    )
    assert out == b"PNG-OK"
    assert ("iframe:#f1", "input[type='password']") in probed
    assert page.calls[-1] == [
        ("page", "input[type='password']"),
        ("iframe:#f1", "input[type='password']"),
    ]


def test_healing_frame_locator_nesting_chain_and_dashboard_rendering():
    """HealingFrameLocator 嵌套累加 frame_chain、HealingLocator._chain 保留帧链、看板按需渲染。"""

    class _FakeRawLoc:
        def locator(self, _s, **_kw):
            return _FakeRawLoc()

        def nth(self, _i):
            return _FakeRawLoc()

        def click(self):
            return None

    class _FakeRawFL:
        def frame_locator(self, _s):
            return _FakeRawFL()

        def locator(self, _s, **_kw):
            return _FakeRawLoc()

    cfg = Settings().healing
    root_fl = HealingFrameLocator(
        _FakeRawFL(), SimpleNamespace(url="https://demo"), ("#outer",), cfg, None
    )
    nested_fl = root_fl.frame_locator("#inner")
    assert nested_fl.frame_chain == ("#outer", "#inner")
    loc = nested_fl.locator(".row").locator("#btn").nth(0)
    assert isinstance(loc, HealingLocator)
    assert loc._frame_chain == ("#outer", "#inner")
    assert loc._frame_locator is nested_fl.native

    # 主 frame 记录不渲染多余 iframe 行，子帧记录在详情抽屉渲染
    html_main = render_dashboard(
        [HealingRecord("#a", "#b", "heuristic", 0.9, "not_found", True, frame_chain="")]
    )
    assert "iframe 帧链：" not in html_main
    html_frame = render_dashboard(
        [HealingRecord("#a", "#b", "heuristic", 0.9, "not_found", True, frame_chain="frame:#outer")]
    )
    assert "iframe 帧链：" in html_frame and "frame:#outer" in html_frame

# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""阶段 3 单元测试（模块 A + B）：WAL 并发迁移、双端对齐、独立错误游标、保守负反馈与跨轮去重。"""

from __future__ import annotations

import multiprocessing
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from selfheal.agent.confidence import KEY_KNOWLEDGE_L1, KEY_SEMANTIC_L3
from selfheal.agent.diagnose import Diagnoser
from selfheal.agent.orchestrator import SelfHealOrchestrator
from selfheal.collect.collector import Scene, SceneCollector
from selfheal.config import KnowledgeConfig, Settings, should_write_negative_feedback
from selfheal.contracts import FailureContext
from selfheal.dom import ElementContext, compute_page_fingerprint, compute_repair_key
from selfheal.engine.healing_locator import HealingLocator
from selfheal.knowledge.base import fail_decay_weight
from selfheal.knowledge.schema import CaseRef, RepairCase
from selfheal.knowledge.sqlite_store import SCHEMA_VERSION, SqliteKnowledgeStore
from selfheal.knowledge.store import KnowledgeStore
from selfheal.llm.embedding import NgramEmbedding

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 1. 多进程并发 1 → 2 迁移、:memory: WAL 与 _write_tx 事务回滚
# ---------------------------------------------------------------------------


def _mp_open_and_write(args: tuple[str, int]) -> tuple[int, str | None]:
    """子进程入口（spawn 兼容）：并发打开同一份旧版 v1 SQLite 库并执行读写。"""
    db_path, idx = args
    try:
        store = SqliteKnowledgeStore(db_path)
        try:
            ver = store._conn.execute("PRAGMA user_version").fetchone()[0]
            store.add_repair(
                RepairCase(
                    original_selector=f"#old-{idx}",
                    new_selector=f"#new-{idx}",
                    strategy="heuristic",
                    confidence=0.9,
                    page_url="file:///mp",
                    dom_fingerprint="fp-mp",
                    locator_kind="role",
                )
            )
            return int(ver), None
        finally:
            store.close()
    except Exception as exc:  # noqa: BLE001
        return -1, f"{type(exc).__name__}: {exc}"


def _create_legacy_v1_db(db_path: Path) -> None:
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
            created_at TEXT
        );
        CREATE TABLE popups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            signature TEXT NOT NULL,
            dismiss_selector TEXT NOT NULL,
            category TEXT DEFAULT 'generic'
        );
        INSERT INTO repairs (original_selector, new_selector, strategy, confidence, page_url, dom_fingerprint)
        VALUES ('#legacy-null', '#legacy-new', 'heuristic', 0.9, 'file:///demo', NULL);
        INSERT INTO repairs (original_selector, new_selector, strategy, confidence, page_url, dom_fingerprint)
        VALUES ('#legacy-null', '#legacy-new', 'heuristic', 0.8, 'file:///demo', NULL);
        PRAGMA user_version = 1;
        """
    )
    conn.commit()
    conn.close()


def test_multiprocess_concurrent_migration_1_to_2_zero_lock_errors(tmp_path):
    """多进程并发打开旧版 v1 SQLite 库：0 锁错、升级 user_version=2、不含 frame_chain、重开零写锁。"""
    db_path = tmp_path / "mp_v1.db"
    _create_legacy_v1_db(db_path)

    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(processes=6) as pool:
        results = pool.map(_mp_open_and_write, [(str(db_path), i) for i in range(6)])

    assert all(err is None for _, err in results), f"并发迁移出现错误: {results}"
    assert all(ver == SCHEMA_VERSION for ver, _ in results)

    conn = sqlite3.connect(str(db_path))
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(repairs)")}
        assert {"fail_count", "last_fail_at", "locator_kind", "frame_chain"} <= cols
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        # 历史 NULL dom_fingerprint 已去重并归一为 ''
        null_rows = conn.execute(
            "SELECT COUNT(*) FROM repairs WHERE dom_fingerprint IS NULL"
        ).fetchone()[0]
        assert null_rows == 0
        legacy_rows = conn.execute(
            "SELECT COUNT(*) FROM repairs WHERE original_selector = '#legacy-null'"
        ).fetchone()[0]
        assert legacy_rows == 1
    finally:
        conn.close()

    # 已升级到 v2 的库再次打开走零写锁快路径（不发 BEGIN IMMEDIATE）
    statements: list[str] = []
    store = SqliteKnowledgeStore(str(db_path))
    store.close()
    real_connect = sqlite3.connect

    def _trace_connect(*args, **kwargs):
        c = real_connect(*args, **kwargs)
        c.set_trace_callback(statements.append)
        return c

    import selfheal.knowledge.sqlite_store as ss_mod

    orig_connect = ss_mod.sqlite3.connect
    ss_mod.sqlite3.connect = _trace_connect
    try:
        fast = SqliteKnowledgeStore(str(db_path))
        fast.close()
    finally:
        ss_mod.sqlite3.connect = orig_connect

    assert not any("BEGIN IMMEDIATE" in s.upper() for s in statements)
    assert not any("ALTER TABLE" in s.upper() for s in statements)


def test_sqlite_memory_db_wal_init_and_write_tx_rollback():
    """`:memory:` 库不因 journal_mode='memory' 报错，且 `_write_tx()` 异常时严格回滚。"""
    store = SqliteKnowledgeStore(":memory:")
    try:
        assert store._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        store.add_repair(
            RepairCase("#a", "#b", "heuristic", 0.9, "file:///mem", dom_fingerprint=None)
        )
        assert store.count_repairs() == 1

        with pytest.raises(RuntimeError, match="boom"), store._write_tx():
            store._conn.execute(
                "INSERT INTO repairs (original_selector, new_selector, dom_fingerprint)"
                " VALUES ('#rollback', '#nope', '')"
            )
            raise RuntimeError("boom")
        assert store._conn.in_transaction is False
        assert store.find_repair("#rollback") is None
        assert store.count_repairs() == 1
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. 双端一致性：fail_count / 衰减权重 / 撤权 / 恢复 / add_repair 清零 / NULL 指纹
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dom_fp", [None, "fp-dom-1"])
def test_dual_store_feedback_decay_revoke_and_reverify_parity(tmp_path, dom_fp):
    """KnowledgeStore 与 SqliteKnowledgeStore 对负反馈、衰减、撤权、-1 恢复、add_repair 清零逐值一致。"""
    emb = NgramEmbedding(dim=64)
    vec = emb.embed("提交订单")
    mem = KnowledgeStore()
    sql = SqliteKnowledgeStore(str(tmp_path / f"parity_{dom_fp or 'none'}.db"))

    try:
        case = RepairCase(
            original_selector="#submit-old",
            new_selector="#submit-v2",
            strategy="heuristic",
            confidence=0.9,
            page_url="file:///order",
            dom_fingerprint=dom_fp,
            page_fingerprint="pf-1",
            repair_key="rk-submit",
            semantic_text="提交订单",
            embedding=vec,
            embedding_version=emb.embedding_version,
            is_verified=True,
            locator_kind="role",
        )
        for store in (mem, sql):
            store.add_repair(case)

        ref = CaseRef.from_case(case)

        # 初始状态：fail_count=0, locator_kind='role', 语义检索 sim≈1.0
        assert mem.find_by_repair_key("rk-submit").locator_kind == "role"
        assert sql.find_by_repair_key("rk-submit").locator_kind == "role"
        m0 = mem.find_semantic(vec, "pf-1", emb.embedding_version, k=1, threshold=0.1)[0][1]
        s0 = sql.find_semantic(vec, "pf-1", emb.embedding_version, k=1, threshold=0.1)[0][1]
        assert abs(m0 - s0) < 1e-6 and m0 > 0.99

        # 第 1 次复用失败：fail_count=1，保留 is_verified=True，L3 有效分乘 0.7
        m_f1 = mem.record_reuse_failure(ref)
        s_f1 = sql.record_reuse_failure(ref)
        assert m_f1 is not None and s_f1 is not None
        assert m_f1.fail_count == s_f1.fail_count == 1
        assert m_f1.is_verified is True and s_f1.is_verified is True
        assert m_f1.last_fail_at is not None and s_f1.last_fail_at is not None

        m1 = mem.find_semantic(vec, "pf-1", emb.embedding_version, k=1, threshold=0.1)[0][1]
        s1 = sql.find_semantic(vec, "pf-1", emb.embedding_version, k=1, threshold=0.1)[0][1]
        assert abs(m1 - 0.7) < 1e-3 and abs(m1 - s1) < 1e-6

        # 第 2 次复用失败：fail_count=2，自动撤销 is_verified=False，L3 有效分乘 0.49
        m_f2 = mem.record_reuse_failure(ref)
        s_f2 = sql.record_reuse_failure(ref)
        assert m_f2.fail_count == s_f2.fail_count == 2
        assert m_f2.is_verified is False and s_f2.is_verified is False
        assert abs(0.9 * fail_decay_weight(2) - 0.441) < 1e-6

        # 单次复用成功：fail_count 从 2 衰减到 1，再衰减到 0，下限 0
        assert mem.record_reuse_success(ref).fail_count == 1
        assert sql.record_reuse_success(ref).fail_count == 1
        assert mem.record_reuse_success(ref).fail_count == 0
        assert sql.record_reuse_success(ref).fail_count == 0
        assert mem.record_reuse_success(ref).fail_count == 0
        assert sql.record_reuse_success(ref).fail_count == 0

        # 再次打到 fail_count=2 后，经完整自愈验证重新 add_repair → 清零 fail_count 且保留 is_verified=False
        for store in (mem, sql):
            store.record_reuse_failure(ref)
            store.record_reuse_failure(ref)
            assert store.find_by_repair_key("rk-submit").fail_count == 2
            store.add_repair(
                RepairCase(
                    original_selector="#submit-old",
                    new_selector="#submit-v2",
                    strategy="heuristic",
                    confidence=0.92,
                    page_url="file:///order",
                    dom_fingerprint=dom_fp,
                    page_fingerprint="pf-1",
                    repair_key="rk-submit",
                    semantic_text="提交订单",
                    embedding=vec,
                    embedding_version=emb.embedding_version,
                    is_verified=False,
                    locator_kind="testid",
                )
            )
            refreshed = store.find_by_repair_key("rk-submit")
            assert refreshed.fail_count == 0
            assert refreshed.last_fail_at is None
            assert refreshed.is_verified is False
            assert refreshed.locator_kind == "testid"
    finally:
        sql.close()


def test_find_by_repair_key_prefers_lower_fail_count_on_both_backends(tmp_path):
    """同 repair_key 多行时，两端均按 is_verified DESC, fail_count ASC, hit_count DESC 择优。"""
    mem = KnowledgeStore()
    sql = SqliteKnowledgeStore(str(tmp_path / "rank.db"))
    try:
        c_bad = RepairCase("#a", "#bad", "heuristic", 0.9, "file:///x", repair_key="rk-1")
        c_good = RepairCase("#a", "#good", "heuristic", 0.9, "file:///x", repair_key="rk-1")
        for store in (mem, sql):
            store.add_repair(c_bad)
            store.bump_hit("rk-1")
            store.add_repair(c_good)
            # 给 #bad 记一次失败，让 #good 排前面
            store.record_reuse_failure(CaseRef.from_case(c_bad))
            assert store.find_by_repair_key("rk-1").new_selector == "#good"
    finally:
        sql.close()


# ---------------------------------------------------------------------------
# 3. 独立网络错误流游标（免疫 200 条普通请求滑窗挤出 5xx）
# ---------------------------------------------------------------------------


def test_collector_independent_network_error_cursor_immune_to_200_normal_requests():
    """重试窗口内先出 500 再涌入 250 条正常请求：独立错误游标仍精准捕获该 500。"""

    class _FakeNetPage:
        def __init__(self):
            self.handlers: dict[str, list] = {"request": [], "response": [], "requestfailed": []}

        def on(self, event, fn):
            self.handlers[event].append(fn)

        def remove_listener(self, event, fn):
            self.handlers[event].remove(fn)

        def emit(self, event, payload):
            for fn in list(self.handlers[event]):
                fn(payload)

        @property
        def url(self):
            return "https://shop.test/order"

        def content(self):
            return "<html><body><button id='ok'>提交</button></body></html>"

        def screenshot(self, **kw):
            return b""

    page = _FakeNetPage()
    collector = SceneCollector(page)

    # 游标前发生的历史 500 不应落入本次重试窗口
    page.emit("response", SimpleNamespace(url="/old-err", status=500))
    cursor = collector.network_error_cursor()
    assert collector.network_errors_since(cursor) == []

    # 重试窗口内先发生 1 条 502 + 1 条 requestfailed，随后刷入 250 条正常请求把 _network_logs 挤满
    page.emit("response", SimpleNamespace(url="/api/order", status=502))
    page.emit(
        "requestfailed", SimpleNamespace(url="/api/pay", method="POST", failure="net::ERR_FAILED")
    )
    for i in range(250):
        page.emit("request", SimpleNamespace(url=f"/static/{i}", method="GET"))
        page.emit("response", SimpleNamespace(url=f"/static/{i}", status=200))

    # 普通滑窗已被 200 占满，但独立错误流游标仍完整保留重试期内的 2 条故障！
    assert collector.capture().network_errors == []
    retry_errs = collector.network_errors_since(cursor)
    assert len(retry_errs) == 2
    assert retry_errs[0]["status"] == 502
    assert retry_errs[1]["type"] == "requestfailed"
    assert collector.capture_dom() == page.content()


# ---------------------------------------------------------------------------
# 4. L1 / L3 统一保守负反馈（新鲜现场、4 重门控、豁免、dry_run、跨轮去重）
# ---------------------------------------------------------------------------


class _TimeoutExc(Exception):
    pass


class _LiveFakeLocator:
    def __init__(self, page: _LiveFakePage, selector: str):
        self._page = page
        self._selector = selector

    def count(self) -> int:
        return self._page.counts.get(self._selector, 1)

    def wait_for(self, **kwargs):
        if self._selector in self._page.broken:
            raise _TimeoutExc(f"timeout waiting {self._selector}")

    def click(self, **kwargs):
        self._page.clicked.append(self._selector)
        if self._selector in self._page.errors:
            raise self._page.errors[self._selector]
        if self._selector in self._page.broken:
            raise _TimeoutExc(f"timeout clicking {self._selector}")
        return f"clicked:{self._selector}"


class _LiveFakePage:
    def __init__(
        self,
        *,
        dom: str,
        url: str = "https://demo.test/checkout",
        counts: dict[str, int] | None = None,
        broken: set[str] | None = None,
        errors: dict[str, BaseException] | None = None,
    ):
        self.dom = dom
        self._url = url
        self.counts = counts or {}
        self.broken = broken or set()
        self.errors = errors or {}
        self.clicked: list[str] = []
        self.handlers: dict[str, list] = {"request": [], "response": [], "requestfailed": []}

    @property
    def url(self) -> str:
        return self._url

    def on(self, event, fn):
        self.handlers[event].append(fn)

    def remove_listener(self, event, fn):
        self.handlers[event].remove(fn)

    def emit(self, event, payload):
        for fn in list(self.handlers[event]):
            fn(payload)

    def content(self) -> str:
        return self.dom

    def screenshot(self, **kwargs):
        return b""

    def evaluate(self, *args, **kwargs):
        raise RuntimeError("no js runtime")

    def locator(self, selector: str) -> _LiveFakeLocator:
        return _LiveFakeLocator(self, selector)


def _offline_settings(*, write_negative_feedback: bool = True, dry_run: bool = False) -> Settings:
    s = Settings()
    s.llm.enabled = False
    s.vision.enabled = False
    s.embedding.enabled = True
    s.embedding.method = "ngram"
    s.knowledge.backend = "memory"
    s.knowledge.write_negative_feedback = write_negative_feedback
    s.healing.dry_run = dry_run
    s.healing.probe.enabled = False
    return s


def test_should_write_negative_feedback_env_override_and_validation(monkeypatch):
    cfg = KnowledgeConfig(write_negative_feedback=True)
    monkeypatch.delenv("SELFHEAL_WRITE_NEGATIVE_FEEDBACK", raising=False)
    assert should_write_negative_feedback(cfg) is True

    monkeypatch.setenv("SELFHEAL_WRITE_NEGATIVE_FEEDBACK", "false")
    assert should_write_negative_feedback(cfg) is False

    cfg_off = KnowledgeConfig(write_negative_feedback=False)
    monkeypatch.setenv("SELFHEAL_WRITE_NEGATIVE_FEEDBACK", "true")
    assert should_write_negative_feedback(cfg_off) is True

    monkeypatch.setenv("SELFHEAL_WRITE_NEGATIVE_FEEDBACK", "maybe")
    with pytest.raises(ValueError, match="取值非法"):
        should_write_negative_feedback(cfg)


def test_l1_and_l3_reuse_failure_unified_feedback_and_fresh_evidence(monkeypatch):
    """L1（保持 attempt_id=None）与 L3 复用失败均走同一保守裁决；验证新鲜现场与 4 类诊断。"""
    dom = '<html><body><button id="good-btn">提交订单</button></body></html>'
    page = _LiveFakePage(
        dom=dom,
        counts={"#old-btn": 0, "#stale-cached": 1, "#good-btn": 1},
    )
    settings = _offline_settings()
    store = KnowledgeStore()
    emb = NgramEmbedding(dim=512)
    page_fp = compute_page_fingerprint(page.url, dom)
    rk = compute_repair_key(page_fp, "form>button")
    case = RepairCase(
        original_selector="#old-btn",
        new_selector="#stale-cached",
        strategy="heuristic",
        confidence=0.9,
        page_url=page.url,
        dom_fingerprint=None,
        page_fingerprint=page_fp,
        repair_key=rk,
        semantic_text="提交订单",
        embedding=emb.embed("提交订单"),
        embedding_version=emb.embedding_version,
        is_verified=True,
    )
    store.add_repair(case)

    orch = SelfHealOrchestrator(page, settings, knowledge=store)
    ctx_el = ElementContext(text="提交订单", tag_path="form>button", source="test")
    monkeypatch.setattr(orch._assembler, "_element_context", lambda *a, **k: ctx_el)

    # 1) L1 复用：attempt_id=None、_pending={}、reuse_id 非空、calibration_key='knowledge_l1'
    out_l1 = orch.run("#old-btn", description="提交订单")
    assert out_l1.success and out_l1.new_selector == "#stale-cached"
    assert out_l1.attempt_id is None
    assert orch._persister._pending == {}
    assert out_l1.reuse_id is not None
    assert out_l1.calibration_key == KEY_KNOWLEDGE_L1

    # 1a) 重试窗口新增 503 → 豁免不写负反馈（即使首轮无网络错！）
    page.emit("response", SimpleNamespace(url="/api/submit", status=503))
    res_net = orch.report_reuse_failure(out_l1.reuse_id, FailureContext("TimeoutError", "timeout"))
    assert res_net.recorded is False and res_net.reason == "network_error_present"
    assert store.find_by_repair_key(rk).fail_count == 0

    # 1b) 无网络错 + strict-mode 失败（情况 A）→ 递增 fail_count=1
    out_l1_b = orch.run("#old-btn", description="提交订单")
    res_strict = orch.report_reuse_failure(
        out_l1_b.reuse_id,
        FailureContext(
            "Error", "strict mode violation: locator('#stale-cached') resolved to 2 elements"
        ),
    )
    assert res_strict.recorded is True and res_strict.reason == "locator_strict_mode"
    assert res_strict.fail_count == 1

    # 1c) 首轮原定位器 #old-btn 不在 DOM，但复用定位器 #stale-cached 仍在实时 DOM 且唯一命中、
    #     仅普通超时 → 实时诊断对 #stale-cached 得 unknown，绝不泄漏首轮 #old-btn 的 not_found！
    page.dom = '<html><body><button id="stale-cached">提交订单</button></body></html>'
    out_l1_c = orch.run("#old-btn", description="提交订单")
    res_ambig = orch.report_reuse_failure(
        out_l1_c.reuse_id, FailureContext("TimeoutError", "Timeout 30000ms exceeded")
    )
    assert res_ambig.recorded is False and res_ambig.reason == "ambiguous_or_non_locator_failure"
    assert store.find_by_repair_key(rk).fail_count == 1

    # 1d) 实时页面复查 #stale-cached 不存在（情况 B）→ fail_count=2 且自动撤销 is_verified
    page.counts["#stale-cached"] = 0
    out_l1_d = orch.run("#old-btn", description="提交订单")
    # 注意此时 fail_count=1 → effective_conf=0.9*0.7=0.63>=0.6 仍能命中 L1，且 selector_exists 需临时为 1
    assert out_l1_d.success is False or out_l1_d.reuse_id is None  # count=0 时 L1 采纳前已被挡

    page.counts["#stale-cached"] = 1
    out_l1_e = orch.run("#old-btn", description="提交订单")
    assert out_l1_e.reuse_id is not None
    # 模拟重试瞬间页面改版导致 #stale-cached 消失
    page.counts["#stale-cached"] = 0
    res_gone = orch.report_reuse_failure(
        out_l1_e.reuse_id, FailureContext("TimeoutError", "Timeout exceeded")
    )
    assert res_gone.recorded is True and res_gone.reason == "selector_not_unique"
    assert res_gone.fail_count == 2 and res_gone.verified_revoked is True
    assert store.find_by_repair_key(rk).is_verified is False

    # 2) L3 复用路径：同样进入统一负反馈，并支持情况 C 的 4 类实时诊断（如 covered）
    l3_dom = '<html><body><button id="l3-target">提交订单</button></body></html>'
    page.dom = l3_dom
    page_fp_l3 = compute_page_fingerprint(page.url, l3_dom)
    store.add_repair(
        RepairCase(
            original_selector="#old-l3",
            new_selector="#l3-target",
            strategy="heuristic",
            confidence=0.9,
            page_url=page.url,
            dom_fingerprint=None,
            page_fingerprint=page_fp_l3,
            repair_key="rk-other",
            semantic_text="提交订单",
            embedding=emb.embed("提交订单"),
            embedding_version=emb.embedding_version,
            is_verified=True,
        )
    )
    page.counts["#l3-target"] = 1
    settings.healing.strategy_order = ["semantic"]
    out_l3 = orch.run("#old-l3-drifted", description="提交订单", use_knowledge=False)
    assert out_l3.success and out_l3.new_selector == "#l3-target"
    assert out_l3.attempt_id is not None and out_l3.reuse_id is not None
    assert out_l3.calibration_key == KEY_SEMANTIC_L3

    # Mock Diagnoser.diagnose 返回 "covered"（情况 C 接受 4 类定位故障且传入真实 page.url）
    seen_diag_args: list[tuple[str, str]] = []

    def _fake_diagnose(self, scene: Scene, selector: str, failure=None):
        seen_diag_args.append((scene.url, selector))
        return "covered"

    monkeypatch.setattr(Diagnoser, "diagnose", _fake_diagnose)
    res_l3 = orch.report_reuse_failure(
        out_l3.reuse_id, FailureContext("TimeoutError", "intercepted")
    )
    assert res_l3.recorded is True and res_l3.source == "l3"
    assert res_l3.reason == "fresh_locator_diagnosis" and res_l3.fail_count == 1
    assert seen_diag_args == [(page.url, "#l3-target")]
    orch.close()


def test_dry_run_never_registers_reuse_refs(monkeypatch):
    """dry_run=True 下 L3 仅输出建议，绝不登记 _reuse_refs。"""
    dom = '<html><body><button id="l3-target">提交订单</button></body></html>'
    page = _LiveFakePage(dom=dom, counts={"#l3-target": 1})
    settings = _offline_settings(dry_run=True)
    settings.healing.strategy_order = ["semantic"]
    store = KnowledgeStore()
    emb = NgramEmbedding(dim=512)
    page_fp = compute_page_fingerprint(page.url, dom)
    store.add_repair(
        RepairCase(
            original_selector="#old-l3",
            new_selector="#l3-target",
            strategy="heuristic",
            confidence=0.9,
            page_url=page.url,
            page_fingerprint=page_fp,
            repair_key="rk-l3",
            semantic_text="提交订单",
            embedding=emb.embed("提交订单"),
            embedding_version=emb.embedding_version,
            is_verified=True,
        )
    )
    orch = SelfHealOrchestrator(page, settings, knowledge=store)
    ctx_el = ElementContext(text="提交订单", tag_path="form>button", source="test")
    monkeypatch.setattr(orch._assembler, "_element_context", lambda *a, **k: ctx_el)

    out = orch.run("#old-l3-drifted", description="提交订单")
    assert out.success is False and out.root_cause == "dry_run"
    assert out.reuse_id is None
    assert orch._persister._reuse_refs == {}
    orch.close()


def test_cross_round_dedup_escapes_failing_l1_reuse_in_round2(monkeypatch):
    """首轮 L1 复用 #bad-cached 失败后（fail_count 0→1，有效分 0.63>=0.60），次轮自动排除它并由 L2 救回。"""
    dom = (
        "<html><body>"
        '<button id="bad-cached">坏按钮</button>'
        '<button data-testid="real-submit">提交订单</button>'
        "</body></html>"
    )
    page = _LiveFakePage(
        dom=dom,
        counts={"#old-btn": 0, "#bad-cached": 1, '[data-testid="real-submit"]': 1},
        broken={"#old-btn", "#bad-cached"},
    )
    settings = _offline_settings()
    store = KnowledgeStore()
    page_fp = compute_page_fingerprint(page.url, dom)
    rk = compute_repair_key(page_fp, "form>button")
    store.add_repair(
        RepairCase(
            original_selector="#old-btn",
            new_selector="#bad-cached",
            strategy="heuristic",
            confidence=0.9,
            page_url=page.url,
            page_fingerprint=page_fp,
            repair_key=rk,
            is_verified=True,
        )
    )
    orch = SelfHealOrchestrator(page, settings, knowledge=store)
    ctx_el = ElementContext(text="提交订单", tag_path="form>button", source="test")
    monkeypatch.setattr(orch._assembler, "_element_context", lambda *a, **k: ctx_el)

    # 即使显式带 use_knowledge=True + excluded_selectors={"#bad-cached"}，L1 也必须跳过它
    out_direct = orch.run(
        "#old-btn",
        description="提交订单",
        use_knowledge=True,
        excluded_selectors={"#bad-cached"},
    )
    assert out_direct.success and out_direct.new_selector == '[data-testid="real-submit"]'

    # 真实引擎两轮动作流：首轮命中 L1 #bad-cached → 重试超时 → 次轮排除 #bad-cached → L2 救回 real-submit
    hl = HealingLocator(
        page.locator("#old-btn"),
        page,
        "#old-btn",
        settings.healing,
        orch,
        description="提交订单",
    )
    result = hl.click()
    assert result == 'clicked:[data-testid="real-submit"]'
    assert page.clicked == ["#old-btn", "#bad-cached", '[data-testid="real-submit"]']
    orch.close()


def test_chained_locator_round2_leaf_not_blocked_by_round1_root_selector():
    """回归：链式定位首轮修根重放失败后，次轮修叶不得把首轮命中的叶子候选误排进 excluded_selectors。"""

    class _ChainLoc:
        def __init__(self, sel: str, broken: set[str], clicked: list[str]):
            self._sel = sel
            self._broken = broken
            self._clicked = clicked

        def locator(self, sub: str):
            return _ChainLoc(f"{self._sel} >> {sub}", self._broken, self._clicked)

        def nth(self, idx: int):
            return self

        def click(self, **kwargs):
            self._clicked.append(self._sel)
            if self._sel in self._broken:
                raise _TimeoutExc(f"timeout: {self._sel}")
            return f"ok:{self._sel}"

    class _ChainPage:
        url = "https://demo.test/panel"

        def __init__(self):
            self.clicked: list[str] = []
            self.broken = {"#panel >> #inner-old", "#inner-v2 >> #inner-old"}

        def locator(self, sel: str):
            return _ChainLoc(sel, self.broken, self.clicked)

    class _ChainOrch:
        supports_attribution_kwargs = True

        def __init__(self):
            self.seen_excluded: list[frozenset[str]] = []

        def run(self, selector, description=None, **kwargs):
            self.seen_excluded.append(frozenset(kwargs.get("excluded_selectors") or ()))
            return HealOutcome(success=True, new_selector="#inner-v2", confidence=0.95)

        def commit_pending(self, attempt_id):
            pass

        def discard_pending(self, attempt_id):
            pass

    from selfheal.contracts import HealOutcome

    page = _ChainPage()
    orch = _ChainOrch()
    settings = _offline_settings()
    root = HealingLocator(
        page.locator("#panel"), page, "#panel", settings.healing, orch, description="面板按钮"
    )
    leaf = root.locator("#inner-old")
    assert leaf.click() == "ok:#inner-v2"
    assert orch.seen_excluded == [frozenset(), frozenset()]

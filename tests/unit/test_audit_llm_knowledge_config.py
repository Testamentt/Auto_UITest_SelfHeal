# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""深度审计回归单测：覆盖 LLM、Knowledge 与 Config 全部加固项。"""

from __future__ import annotations

import logging
import os
import sqlite3
import struct
import sys
import threading
import time
import types
from dataclasses import replace
from pathlib import Path, PurePosixPath

import numpy as np
import pytest
from pydantic import ValidationError

from selfheal.config import (
    BrowserConfig,
    CalibrationBucketParams,
    CalibrationConfig,
    CircuitBreakerConfig,
    EmbeddingConfig,
    HealingConfig,
    LLMConfig,
    ProbeConfig,
    Settings,
    VisionConfig,
    load_settings,
    parse_env_bool,
    resolve_settings_paths,
)
from selfheal.knowledge.base import normalize_utc_iso, parse_utc_iso
from selfheal.knowledge.factory import build_knowledge_store
from selfheal.knowledge.schema import CaseRef, PopupFeature, RepairCase
from selfheal.knowledge.sqlite_store import SCHEMA_VERSION, SqliteKnowledgeStore
from selfheal.knowledge.store import KnowledgeStore
from selfheal.llm import factory as llm_factory
from selfheal.llm import registry as llm_registry
from selfheal.llm._exceptions import (
    FatalUnavailableError,
    TransientUnavailableError,
    UnavailableError,
    classify_sdk_error,
)
from selfheal.llm.base import ChatMessage, LLMClient, VisionClient
from selfheal.llm.embedding import (
    UNCOMPARABLE,
    VECTOR_DTYPE,
    FastEmbedClient,
    NgramEmbedding,
    comparable_embedding,
    reset_embedding_cache,
)
from selfheal.llm.io import extract_json
from selfheal.llm.openai_client import OpenAICompatibleLLM
from selfheal.llm.openai_vision import OpenAICompatibleVLM
from selfheal.llm.replay import (
    ReplayLLMClient,
    ReplayStore,
    ReplayVisionClient,
    _normalize_repo_paths,
    sanitize_text,
)
from selfheal.llm.resilience import (
    CircuitBreaker,
    CircuitState,
    RetryPolicy,
    _Resilience,
    _sanitize_base_url,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 1. SQLite URI 支持
# ---------------------------------------------------------------------------


def test_sqlite_uri_shared_memory_mode(tmp_path, monkeypatch):
    """file:... URI 正确以 uri=True 打开，内存共享库跨连接可见且不创建字面文件。"""
    monkeypatch.chdir(tmp_path)
    uri = "file:audit_shared_mem_kb?mode=memory&cache=shared"
    store_a = SqliteKnowledgeStore(uri)
    store_b = SqliteKnowledgeStore(uri)
    try:
        store_a.add_repair(
            RepairCase("#old", "#new", "heuristic", 0.9, "https://x", repair_key="rk-uri")
        )
        found = store_b.find_by_repair_key("rk-uri")
        assert found is not None and found.new_selector == "#new"
        # 不应在当前目录创建名为 `file:...` 的普通文件
        assert list(tmp_path.iterdir()) == []
    finally:
        store_b.close()
        store_a.close()


# ---------------------------------------------------------------------------
# 2. SQLite 迁移顺序、索引健壮性、BaseException 回滚、WAL synchronous 与高版本 warning
# ---------------------------------------------------------------------------


def test_sqlite_migration_drops_legacy_3col_unique_before_null_normalization(tmp_path):
    """旧库含 3 列唯一索引 + 不同 frame_chain 下的 NULL/空指纹行：先删旧索引再归一，零 IntegrityError。"""
    db = tmp_path / "legacy_3col_null.db"
    conn = sqlite3.connect(str(db))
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
            locator_kind TEXT DEFAULT 'css',
            frame_chain TEXT DEFAULT ''
        );
        CREATE TABLE popups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            signature TEXT NOT NULL,
            dismiss_selector TEXT NOT NULL,
            category TEXT DEFAULT 'generic'
        );
        CREATE UNIQUE INDEX idx_repairs_unique
            ON repairs(original_selector, new_selector, dom_fingerprint);
        CREATE INDEX idx_repairs_semantic
            ON repairs(page_fingerprint, embedding_version);
        CREATE INDEX idx_popups_signature ON popups(signature);
        INSERT INTO repairs (original_selector, new_selector, dom_fingerprint, frame_chain)
        VALUES ('#old', '#new', NULL, 'frame:#f1');
        INSERT INTO repairs (original_selector, new_selector, dom_fingerprint, frame_chain)
        VALUES ('#old', '#new', '', 'frame:#f2');
        PRAGMA user_version = 2;
        """
    )
    conn.commit()
    conn.close()

    store = SqliteKnowledgeStore(str(db))
    try:
        assert store.count_repairs() == 2
        # idx_repairs_unique 必须是 4 列唯一索引
        assert store._index_meta("repairs", "idx_repairs_unique") == (
            True,
            ["original_selector", "new_selector", "dom_fingerprint", "frame_chain"],
        )
        # idx_repairs_semantic 必须升级为 3 列索引（含 frame_chain）
        assert store._index_meta("repairs", "idx_repairs_semantic") == (
            False,
            ["page_fingerprint", "embedding_version", "frame_chain"],
        )
        # idx_popups_signature 必须从非唯一重建为唯一索引，且 upsert 生效
        assert store._index_meta("popups", "idx_popups_signature") == (True, ["signature"])
        store.add_popup(PopupFeature(signature="p1", dismiss_selector="#x1"))
        store.add_popup(PopupFeature(signature="p1", dismiss_selector="#x2"))
        assert store.count_popups() == 1
        assert store.find_popup("p1").dismiss_selector == "#x2"
    finally:
        store.close()


def test_sqlite_migration_rebuilds_non_unique_4col_repair_index(tmp_path):
    """即便旧索引已有 4 列但 unique=0，也必须校验 PRAGMA index_list 后重建为 UNIQUE。"""
    db = tmp_path / "non_unique_4col.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE repairs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            original_selector TEXT NOT NULL,
            new_selector TEXT NOT NULL,
            dom_fingerprint TEXT DEFAULT '',
            frame_chain TEXT DEFAULT ''
        );
        CREATE TABLE popups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            signature TEXT NOT NULL,
            dismiss_selector TEXT NOT NULL,
            category TEXT DEFAULT 'generic'
        );
        CREATE INDEX idx_repairs_unique
            ON repairs(original_selector, new_selector, dom_fingerprint, frame_chain);
        PRAGMA user_version = 2;
        """
    )
    conn.commit()
    conn.close()

    store = SqliteKnowledgeStore(str(db))
    try:
        assert store._index_meta("repairs", "idx_repairs_unique") == (
            True,
            ["original_selector", "new_selector", "dom_fingerprint", "frame_chain"],
        )
        # ON CONFLICT 必须能正常工作
        case = RepairCase("#a", "#b", "heuristic", 0.9, "https://x")
        store.add_repair(case)
        store.add_repair(case)
        assert store.count_repairs() == 1
    finally:
        store.close()


def test_sqlite_write_tx_and_init_rollback_on_base_exception(tmp_path, monkeypatch):
    """_write_tx() 与 __init__ 遇到 BaseException（如 KeyboardInterrupt）必须回滚/关连接。"""
    store = SqliteKnowledgeStore(":memory:")
    try:
        with pytest.raises(KeyboardInterrupt), store._write_tx():
            store._conn.execute(
                "INSERT INTO repairs (original_selector, new_selector, dom_fingerprint, frame_chain)"
                " VALUES ('#ki', '#new', '', '')"
            )
            raise KeyboardInterrupt
        assert store._conn.in_transaction is False
        assert store.count_repairs() == 0
    finally:
        store.close()

    # __init__ 阶段抛 KeyboardInterrupt：底层连接必须被关闭
    import selfheal.knowledge.sqlite_store as ss_mod

    closed = {"flag": False}
    real_connect = sqlite3.connect

    class _TrackedConn:
        def __init__(self, inner: sqlite3.Connection):
            self._inner = inner

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

        @property
        def row_factory(self):
            return self._inner.row_factory

        @row_factory.setter
        def row_factory(self, val):
            self._inner.row_factory = val

        def close(self):
            closed["flag"] = True
            self._inner.close()

    monkeypatch.setattr(
        ss_mod.sqlite3, "connect", lambda *a, **kw: _TrackedConn(real_connect(*a, **kw))
    )
    monkeypatch.setattr(
        ss_mod, "_migrate_legacy_tables", lambda _c: (_ for _ in ()).throw(KeyboardInterrupt())
    )
    with pytest.raises(KeyboardInterrupt):
        SqliteKnowledgeStore(str(tmp_path / "ki_init.db"))
    assert closed["flag"] is True


def test_sqlite_wal_synchronous_normal_and_higher_version_warning_and_query_plan(tmp_path, caplog):
    """非内存库 WAL 设置 synchronous=NORMAL；高版本库打 warning；语义与负反馈命中索引。"""
    db = tmp_path / "wal_check.db"
    store = SqliteKnowledgeStore(str(db))
    try:
        mode = str(store._conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        assert mode == "wal"
        # SQLite PRAGMA synchronous: 0=OFF, 1=NORMAL, 2=FULL
        sync = int(store._conn.execute("PRAGMA synchronous").fetchone()[0])
        assert sync == 1

        # EXPLAIN QUERY PLAN 验证 record_reuse_failure 命中 idx_repairs_unique
        plan_reuse = " ".join(
            str(row["detail"])
            for row in store._conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM repairs"
                " WHERE original_selector = ? AND new_selector = ?"
                " AND dom_fingerprint = ? AND frame_chain = ? LIMIT 1",
                ("#a", "#b", "", ""),
            ).fetchall()
        )
        assert "idx_repairs_unique" in plan_reuse

        # EXPLAIN QUERY PLAN 验证 find_semantic 命中 3 列 idx_repairs_semantic 且无临时排序
        plan_sem = " ".join(
            str(row["detail"])
            for row in store._conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM repairs"
                " WHERE page_fingerprint = ? AND embedding_version = ?"
                " AND frame_chain = ? AND embedding IS NOT NULL ORDER BY rowid ASC",
                ("pf", "v1", ""),
            ).fetchall()
        )
        assert "idx_repairs_semantic" in plan_sem
        assert "USE TEMP B-TREE" not in plan_sem.upper()

        store._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 5}")
    finally:
        store.close()

    with caplog.at_level(logging.WARNING, logger="selfheal.knowledge.sqlite_store"):
        future_store = SqliteKnowledgeStore(str(db))
    try:
        assert any("高于当前代码支持" in r.getMessage() for r in caplog.records)
        assert (
            int(future_store._conn.execute("PRAGMA user_version").fetchone()[0])
            == SCHEMA_VERSION + 5
        )
    finally:
        future_store.close()


# ---------------------------------------------------------------------------
# 3. find_semantic NaN/Inf 过滤与向量化（双端对齐）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_find_semantic_filters_nan_inf_zero_and_preserves_stable_tie_order(backend, tmp_path):
    """查询向量非法返回空；库内含 NaN/+Inf 脏向量被过滤不抢占 top-1；同分按插入序稳定排序。"""
    store = (
        KnowledgeStore()
        if backend == "memory"
        else SqliteKnowledgeStore(str(tmp_path / f"sem_{backend}.db"))
    )
    try:
        ver = "v-test-4"
        q_ok = np.array([1.0, 0.0, 0.0, 0.0], dtype=VECTOR_DTYPE).tobytes()
        q_nan = np.array([float("nan"), 0.0, 0.0, 0.0], dtype=VECTOR_DTYPE).tobytes()
        q_inf = np.array([float("inf"), 0.0, 0.0, 0.0], dtype=VECTOR_DTYPE).tobytes()
        q_zero = np.zeros(4, dtype=VECTOR_DTYPE).tobytes()

        v_inf = np.array([float("inf"), 0.0, 0.0, 0.0], dtype=VECTOR_DTYPE).tobytes()
        v_nan = np.array([float("nan"), 1.0, 0.0, 0.0], dtype=VECTOR_DTYPE).tobytes()
        v_good1 = np.array([0.9, 0.4358899, 0.0, 0.0], dtype=VECTOR_DTYPE).tobytes()
        v_good2 = np.array([0.9, 0.4358899, 0.0, 0.0], dtype=VECTOR_DTYPE).tobytes()

        for sel, vec in (
            ("#inf-row", v_inf),
            ("#nan-row", v_nan),
            ("#good-first", v_good1),
            ("#good-second", v_good2),
        ):
            store.add_repair(
                RepairCase(
                    original_selector="#old",
                    new_selector=sel,
                    strategy="heuristic",
                    confidence=0.9,
                    page_url="https://x",
                    page_fingerprint="pg1",
                    embedding=vec,
                    embedding_version=ver,
                )
            )

        # 非法查询向量全部短路返回空
        assert store.find_semantic(q_nan, "pg1", ver, k=3, threshold=0.1) == []
        assert store.find_semantic(q_inf, "pg1", ver, k=3, threshold=0.1) == []
        assert store.find_semantic(q_zero, "pg1", ver, k=3, threshold=0.1) == []
        assert store.find_semantic(q_ok, "pg1", ver, k=3, threshold=float("nan")) == []

        # +Inf 与 NaN 存储向量被彻底过滤，仅返回两条有效记录且保持插入序
        hits = store.find_semantic(q_ok, "pg1", ver, k=5, threshold=0.5)
        assert [c.new_selector for c, _ in hits] == ["#good-first", "#good-second"]
        assert all(np.isfinite(sim) and abs(sim - 0.9) < 1e-4 for _, sim in hits)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. Memory vs SQLite Parity & 非空保留索引字段 & factory OSError
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_knowledge_parity_empty_key_initial_hits_utc_iso_and_preserve_index_fields(
    backend, tmp_path
):
    """空 key 拒查、首次插入保 hit_count/last_hit_at、UTC ISO 归一、upsert 非空保留索引字段。"""
    store = (
        KnowledgeStore()
        if backend == "memory"
        else SqliteKnowledgeStore(str(tmp_path / f"parity_{backend}.db"))
    )
    emb = NgramEmbedding(dim=16)
    vec = emb.embed("提交订单")
    try:
        # 1) 空 repair_key / None 永远不命中
        store.add_repair(RepairCase("#old0", "#new0", "heuristic", 0.9, "https://x", repair_key=""))
        assert store.find_by_repair_key("") is None
        assert store.find_by_repair_key(None) is None  # type: ignore[arg-type]

        # 2) 首次 INSERT 保留 hit_count 与 last_hit_at，且各种时区/格式时间统一归一到 +00:00
        initial = RepairCase(
            original_selector="#old",
            new_selector="#new",
            strategy="heuristic",
            confidence=0.9,
            page_url="https://x",
            dom_fingerprint="fp1",
            page_fingerprint="pg1",
            repair_key="rk-keep",
            semantic_text="提交订单",
            embedding=vec,
            embedding_version=emb.embedding_version,
            hit_count=5,
            last_hit_at="2026-10-13T10:41:24+08:00",
            created_at="2026-10-13T02:41:24Z",
            last_fail_at="2026-10-13 02:41:24",
        )
        store.add_repair(initial)
        first_read = store.find_by_repair_key("rk-keep")
        assert first_read is not None
        assert first_read.hit_count == 5
        assert first_read.last_hit_at == "2026-10-13T02:41:24+00:00"
        assert first_read.created_at == "2026-10-13T02:41:24+00:00"
        assert first_read.last_fail_at == "2026-10-13T02:41:24+00:00"

        # 3) 二次 upsert 传入 None 索引字段 + 新 hit_count=99：保留原 hit_count 与非空索引字段
        store.add_repair(
            RepairCase(
                original_selector="#old",
                new_selector="#new",
                strategy="visual",
                confidence=0.95,
                page_url="https://x/v2",
                dom_fingerprint="fp1",
                page_fingerprint=None,
                repair_key=None,
                semantic_text=None,
                embedding=None,
                embedding_version=None,
                hit_count=99,
            )
        )
        after = store.find_by_repair_key("rk-keep")
        assert after is not None
        assert after.strategy == "visual"
        assert after.confidence == 0.95
        assert after.hit_count == 5
        assert after.page_fingerprint == "pg1"
        assert after.repair_key == "rk-keep"
        assert after.semantic_text == "提交订单"
        assert after.embedding == vec
        assert after.embedding_version == emb.embedding_version
    finally:
        store.close()


def test_memory_bump_hit_set_verified_immutable_and_none_hit_count():
    """Memory 端 bump_hit/set_verified 使用 replace 不原地修改外部引用，并容错 hit_count=None。"""
    store = KnowledgeStore()
    original = RepairCase("#a", "#b", "heuristic", 0.9, "https://x", repair_key="rk-immut")
    store.add_repair(original)
    # 模拟脏数据 hit_count=None
    store._repairs[0] = replace(store._repairs[0], hit_count=None)  # type: ignore[arg-type]
    store.bump_hit("rk-immut")
    store.set_verified("rk-immut", True)

    found = store.find_by_repair_key("rk-immut")
    assert found is not None and found.hit_count == 1 and found.is_verified is True
    assert original.hit_count == 0 and original.is_verified is False


def test_sqlite_verified_boolean_ordering_and_dirty_fail_count_safety(tmp_path):
    """SQLite is_verified 按布尔语义排序（2 与 1 同级），且非数值 fail_count 不崩溃。"""
    store = SqliteKnowledgeStore(str(tmp_path / "dirty_rank.db"))
    try:
        c1 = RepairCase("#a", "#n1", "heuristic", 0.9, "https://x", repair_key="rk-v")
        c2 = RepairCase("#a", "#n2", "heuristic", 0.9, "https://x", repair_key="rk-v")
        store.add_repair(c1)
        store.add_repair(c2)
        # n1 设 is_verified=2 但 fail_count=3；n2 设 is_verified=1 且 fail_count=0 → n2 应胜出
        store._conn.execute(
            "UPDATE repairs SET is_verified = 2, fail_count = 3 WHERE new_selector = '#n1'"
        )
        store._conn.execute(
            "UPDATE repairs SET is_verified = 1, fail_count = 0 WHERE new_selector = '#n2'"
        )
        assert store.find_by_repair_key("rk-v").new_selector == "#n2"

        # 脏字符串 fail_count 经 record_reuse_failure / record_reuse_success 安全归一
        store._conn.execute("UPDATE repairs SET fail_count = 'corrupt' WHERE new_selector = '#n2'")
        updated = store.record_reuse_failure(CaseRef.from_case(c2))
        assert updated is not None and updated.fail_count == 1
        recovered = store.record_reuse_success(CaseRef.from_case(c2))
        assert recovered is not None and recovered.fail_count == 0
    finally:
        store.close()


def test_parse_and_normalize_utc_iso_handles_offsets_and_z():
    dt = parse_utc_iso("2026-10-13T10:41:24+08:00")
    assert dt is not None and dt.isoformat(timespec="seconds") == "2026-10-13T02:41:24+00:00"
    assert normalize_utc_iso("2026-10-13T02:41:24Z") == "2026-10-13T02:41:24+00:00"
    assert normalize_utc_iso("   ") is None


def test_knowledge_factory_degrades_on_os_error_and_logs_exception(monkeypatch, caplog):
    """SqliteKnowledgeStore 抛 OSError（如目录只读/无权限）时降级 memory 并 logger.exception。"""
    import selfheal.knowledge.factory as kf

    def _boom(_path):
        raise PermissionError("read-only fs")

    monkeypatch.setattr(kf, "SqliteKnowledgeStore", _boom)
    settings = Settings()
    settings.knowledge.backend = "sqlite"
    with caplog.at_level(logging.ERROR, logger="selfheal.knowledge.factory"):
        store = build_knowledge_store(settings)
    assert isinstance(store, KnowledgeStore)
    recs = [r for r in caplog.records if r.name == "selfheal.knowledge.factory"]
    assert len(recs) == 1 and recs[0].levelno == logging.ERROR and recs[0].exc_info is not None


# ---------------------------------------------------------------------------
# 5. CircuitBreaker 并发状态机、resilience.py 与 _exceptions.py
# ---------------------------------------------------------------------------


def test_circuit_breaker_ignores_stale_non_probe_outcomes_in_open_and_half_open():
    """显式 is_probe=False 的迟到请求不得破坏 OPEN 或另一线程在飞 HALF_OPEN 探针。"""
    now = [0.0]
    cb = CircuitBreaker(failure_threshold=1, cooldown_s=10.0, clock=lambda: now[0])
    res = _Resilience(
        name="LLM",
        prefix="llm",
        policy=RetryPolicy(max_retries=0),
        breaker=cb,
        stats={},
        sleep=lambda _: None,
    )

    # 场景 A：旧非探针调用在 HALF_OPEN 探针在飞时抛瞬态异常 → 不得把探针打回 OPEN
    def _stale_fail():
        cb.record_failure()  # 外部触发 -> OPEN
        now[0] = 15.0
        assert cb.before_call() is True  # 另一线程领走探针 -> HALF_OPEN
        raise TransientUnavailableError("stale 429")

    with pytest.raises(TransientUnavailableError):
        res.run(_stale_fail)
    assert cb.state is CircuitState.HALF_OPEN
    assert cb._probe_in_flight is True

    # 场景 B：旧非探针调用在 HALF_OPEN 探针在飞时返回成功 → 不得误切 CLOSED
    cb.reset()
    now[0] = 0.0

    def _stale_success():
        cb.record_failure()  # -> OPEN
        now[0] = 15.0
        assert cb.before_call() is True  # 另一线程领走探针 -> HALF_OPEN
        return "stale-ok"

    assert res.run(_stale_success) == "stale-ok"
    assert cb.state is CircuitState.HALF_OPEN
    assert cb._probe_in_flight is True


def test_sanitize_base_url_fallback_strips_userinfo_query_and_fragment():
    """非法端口等触发 urlsplit 异常回退时，依然强制剥离 userinfo、query 与 fragment。"""
    dirty = "https://sk-live-secret@api.example.com:badport/v1/?api_key=leak#frag"
    cleaned = _sanitize_base_url(dirty)
    assert "sk-live-secret" not in cleaned
    assert "api_key" not in cleaned
    assert "frag" not in cleaned
    assert cleaned == "https://api.example.com:badport/v1"

    # 密码含 @ 的畸形 URL 同样剥干净
    dirty2 = "https://user:p@ssword@api.example.com:badport/v1?token=xyz"
    cleaned2 = _sanitize_base_url(dirty2)
    assert "p@ssword" not in cleaned2 and "token" not in cleaned2


def test_retry_policy_and_breaker_reject_non_finite_and_avoid_overflow():
    for bad in (float("nan"), float("inf"), float("-inf"), True):
        with pytest.raises(ValueError):
            RetryPolicy(base_delay_s=bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            RetryPolicy(max_delay_s=bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            CircuitBreaker(cooldown_s=bad)  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        CircuitBreaker(failure_threshold=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        RetryPolicy(max_retries=True)  # type: ignore[arg-type]

    policy = RetryPolicy(max_retries=5, base_delay_s=0.5, max_delay_s=8.0, jitter=False)
    assert policy.delay_for(10_000) == 8.0  # 指数封顶，不抛 OverflowError
    zero_policy = RetryPolicy(max_retries=2, base_delay_s=0.0, max_delay_s=8.0, jitter=False)
    assert zero_policy.delay_for(5) == 0.0


def test_resilience_stats_bump_is_thread_safe():
    stats: dict[str, int] = {}
    res = _Resilience(
        name="LLM",
        prefix="llm",
        policy=RetryPolicy(max_retries=0),
        breaker=None,
        stats=stats,
        sleep=lambda _: None,
    )

    def _worker():
        for _ in range(100):
            res.run(lambda: "ok")

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert stats["llm_attempts"] == 800


def test_exceptions_status_precedence_builtin_connection_subclasses_and_cause():
    """先按 status_code，再按内置 ConnectionError/TimeoutError + 类名，并探测一层 __cause__。"""

    # 1) status_code 严格优先于类名
    class BadRequestError(Exception):
        status_code = 503

    class APITimeoutError(Exception):
        status_code = 401

    assert isinstance(
        classify_sdk_error(BadRequestError("gw"), provider="openai", model="m"),
        TransientUnavailableError,
    )
    assert isinstance(
        classify_sdk_error(APITimeoutError("auth"), provider="openai", model="m"),
        FatalUnavailableError,
    )

    # 2) 内置 ConnectionError 子类全归瞬态
    for exc in (
        ConnectionResetError("reset"),
        ConnectionRefusedError("refused"),
        BrokenPipeError("broken"),
    ):
        assert isinstance(
            classify_sdk_error(exc, provider="openai", model="m"),
            TransientUnavailableError,
        )

    # 3) 一层 __cause__ 探测
    try:
        try:
            raise ConnectionResetError("peer reset")
        except ConnectionResetError as inner:
            raise RuntimeError("wrapped sdk error") from inner
    except RuntimeError as outer:
        assert isinstance(
            classify_sdk_error(outer, provider="openai", model="m"),
            TransientUnavailableError,
        )


# ---------------------------------------------------------------------------
# 6. ReplayStore 原子写、脱敏正则与路径边界
# ---------------------------------------------------------------------------


def test_replay_store_atomic_link_and_fallback(tmp_path, monkeypatch):
    """overwrite=False 通过临时文件 + os.link 原子发布，不支持硬链接时安全回退且不留 .tmp。"""
    store = ReplayStore(tmp_path)
    key = "ab" * 32
    assert store.save("llm", key, {"v": 1}, overwrite=False) is True
    assert store.save("llm", key, {"v": 2}, overwrite=False) is False
    assert store.load("llm", key) == {"v": 1}
    assert list(tmp_path.rglob("*.tmp")) == []

    # 模拟不支持硬链接的文件系统
    def _no_link(_src, _dst):
        raise OSError("hard links unsupported")

    monkeypatch.setattr(os, "link", _no_link)
    key2 = "cd" * 32
    assert store.save("llm", key2, {"v": 3}, overwrite=False) is True
    assert store.save("llm", key2, {"v": 4}, overwrite=False) is False
    assert store.load("llm", key2) == {"v": 3}
    assert list(tmp_path.rglob("*.tmp")) == []


def test_replay_redaction_covers_json_keys_base64_padding_and_bare_jwt():
    """默认脱敏规则覆盖 JSON 引号键、Base64 '=' 尾部与裸三段 JWT，且不误伤 DOM 标识符。"""
    jwt = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
        "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    )
    sample = (
        '{"api_key": "dXNlcjpwYXNz==", "access_token": "YWJjZGVmZ2hpamts="} '
        f"Bearer dXNlcjpwYXNz== {jwt}"
    )
    cleaned = sanitize_text(sample)
    for leak in ("dXNlcjpwYXNz", "YWJjZGVmZ2hpamts", "==", jwt):
        assert leak not in cleaned
    assert "[REDACTED_TOKEN]" in cleaned
    assert "[REDACTED_JWT]" in cleaned

    # 路径边界前瞻：/app 不得破坏 /application/json 或 /app-v2
    app_root = PurePosixPath("/app")
    assert (
        _normalize_repo_paths("Content-Type: /application/json path=/app/tests/a.py", app_root)
        == "Content-Type: /application/json path=<REPO_ROOT>/tests/a.py"
    )
    assert _normalize_repo_paths("/app-v2/index.html", app_root) == "/app-v2/index.html"


def test_replay_clients_validate_record_inner_and_reject_replay_kwargs(tmp_path):
    """mode='record' 缺 inner 构造期立即 ValueError；mode='replay' 拒绝未知 kwargs。"""
    store = ReplayStore(tmp_path)
    with pytest.raises(ValueError, match="底层真实客户端"):
        ReplayLLMClient(None, mode="record", store=store, provider="openai", model="m")
    with pytest.raises(ValueError, match="底层真实客户端"):
        ReplayVisionClient(None, mode="record", store=store, provider="openai", model="m")

    rep_llm = ReplayLLMClient(None, mode="replay", store=store, provider="openai", model="m")
    with pytest.raises(TypeError, match="temperature"):
        rep_llm.chat([ChatMessage("user", "hi")], temperature=0.5)

    rep_vlm = ReplayVisionClient(None, mode="replay", store=store, provider="openai", model="m")
    with pytest.raises(TypeError, match="detail"):
        rep_vlm.analyze_image(b"png", "look", detail="high")


# ---------------------------------------------------------------------------
# 7. FastEmbedClient 进程级缓存与 embedding.py 边界
# ---------------------------------------------------------------------------


def test_fastembed_process_cache_and_embed_many_count_validation(monkeypatch):
    """进程级缓存复用已加载模型并支持 reset_embedding_cache()；embed_many 校验输出条数。"""
    reset_embedding_cache()
    init_calls = []
    short_mode = {"short": False}

    class _FakeTextEmbedding:
        def __init__(self, **kwargs):
            init_calls.append(kwargs)

        def embed(self, texts):
            items = list(texts)
            if short_mode["short"] and items != ["probe"]:
                return [np.array([1.0, 0.0, 0.0], dtype=np.float32)]
            return [np.array([1.0, 0.0, 0.0], dtype=np.float32) for _ in items]

    fake_mod = types.ModuleType("fastembed")
    fake_mod.TextEmbedding = _FakeTextEmbedding
    monkeypatch.setitem(sys.modules, "fastembed", fake_mod)
    try:
        c1 = FastEmbedClient("BAAI/bge-small-zh-v1.5", cache_dir="/tmp/c")
        c2 = FastEmbedClient("BAAI/bge-small-zh-v1.5", cache_dir="/tmp/c")
        assert len(init_calls) == 1
        assert c1._model is c2._model

        short_mode["short"] = True
        with pytest.raises(RuntimeError, match="数量与输入不一致"):
            c1.embed_many(["文本A", "文本B"])

        reset_embedding_cache()
        c3 = FastEmbedClient("BAAI/bge-small-zh-v1.5", cache_dir="/tmp/c")
        assert len(init_calls) == 2 and c3._model is not c1._model
    finally:
        reset_embedding_cache()


def test_ngram_bounds_writeable_vector_dtype_and_comparable_guard():
    """NgramEmbedding 校验参数、dtype 为 <f4、embed_vector 可写、comparable_embedding 挡未对齐与 NaN。"""
    assert VECTOR_DTYPE.str == "<f4"
    for bad_kw in ({"dim": 0}, {"dim": -1}, {"dim": True}, {"ngram_max": 0}, {"ngram_max": False}):
        with pytest.raises(ValueError):
            NgramEmbedding(**bad_kw)

    emb = NgramEmbedding(dim=8)
    vec = emb.embed_vector("提交订单")
    assert vec.flags.writeable is True
    vec[0] = 0.5  # 兑现可写数组契约
    assert emb.embed("   ") == UNCOMPARABLE

    class _BareEmbedding:
        def __init__(self, payload: bytes):
            self._payload = payload

        def embed(self, _text: str) -> bytes:
            return self._payload

    assert comparable_embedding(_BareEmbedding(b"\x01\x02\x03"), "hi") is None
    assert comparable_embedding(_BareEmbedding(struct.pack("<f", float("nan"))), "hi") is None
    assert comparable_embedding(_BareEmbedding(struct.pack("<f", float("inf"))), "hi") is None
    assert comparable_embedding(_BareEmbedding(struct.pack("<f", 1.0)), "hi") is not None


# ---------------------------------------------------------------------------
# 8. LLM/VLM 客户端健壮性
# ---------------------------------------------------------------------------


def test_base_clients_close_and_registry_override_warning(caplog):
    class _MinLLM(LLMClient):
        def chat(self, messages, **kwargs) -> str:
            return "ok"

    class _MinVLM(VisionClient):
        def analyze_image(self, image: bytes, prompt: str, **kwargs) -> str:
            return "ok"

    assert _MinLLM().close() is None
    assert _MinVLM().close() is None

    name = "_audit_temp_provider"
    try:
        llm_registry.register_llm(name)(lambda **kw: _MinLLM())
        with caplog.at_level(logging.WARNING, logger="selfheal.llm.registry"):
            llm_registry.register_llm(name)(lambda **kw: _MinLLM())
        assert any("将被新工厂覆盖" in r.getMessage() for r in caplog.records)
    finally:
        with llm_registry._REGISTRY_LOCK:
            llm_registry._LLM_FACTORIES.pop(name, None)


def test_llm_io_uppercase_fence_and_bounded_degenerate_scan():
    assert extract_json('```JSON\n{"selector": "#ok"}\n```') == {"selector": "#ok"}
    t0 = time.perf_counter()
    assert extract_json("{" * 20_000) is None
    assert time.perf_counter() - t0 < 1.0


def test_openai_clients_thread_safe_init_null_message_and_empty_image(monkeypatch):
    """_ensure_client 并发双检锁只构造一次；空 message 归一化 UnavailableError；VLM 拒绝空图。"""
    ctor_count = {"n": 0}
    gate = threading.Barrier(4)

    class _SlowOpenAI:
        def __init__(self, **kw):
            time.sleep(0.02)
            ctor_count["n"] += 1
            self.chat = types.SimpleNamespace(
                completions=types.SimpleNamespace(
                    create=lambda **ckw: types.SimpleNamespace(
                        choices=[types.SimpleNamespace(message=None)]
                    )
                )
            )

    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(OpenAI=_SlowOpenAI))

    llm = OpenAICompatibleLLM(api_key="sk-test", model="m")
    clients = []

    def _get():
        gate.wait()
        clients.append(llm._ensure_client())

    threads = [threading.Thread(target=_get) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert ctor_count["n"] == 1
    assert len({id(c) for c in clients}) == 1

    with pytest.raises(UnavailableError, match="空 message"):
        llm.chat([ChatMessage("user", "hi")])

    vlm = OpenAICompatibleVLM(api_key="sk-test", model="m")
    with pytest.raises(ValueError, match="截图字节为空"):
        vlm.analyze_image(b"", "look")
    with pytest.raises(UnavailableError, match="空 message"):
        vlm.analyze_image(b"PNG", "look")


def test_llm_factory_redacts_url_credentials_in_constructor_error(monkeypatch, caplog):
    """provider 构造抛 ValueError 含带密钥 URL 时，factory warning 日志必须脱敏。"""
    name = "_audit_bad_url_provider"
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-test")

    def _bad_ctor(**_kw):
        raise ValueError("Invalid URL https://sk-top-secret@api.example.com:bad/v1?api_key=leak123")

    try:
        llm_registry.register_llm(name)(_bad_ctor)
        llm_registry.register_vision(name)(_bad_ctor)
        settings = Settings()
        settings.llm.provider = name
        settings.vision.provider = name
        with caplog.at_level(logging.WARNING, logger="selfheal.llm.factory"):
            assert llm_factory.get_llm_for_settings(settings) is None
            assert llm_factory.get_vision_for_settings(settings) is None
        text = "\n".join(r.getMessage() for r in caplog.records)
        assert "sk-top-secret" not in text
        assert "leak123" not in text
        assert "https://api.example.com:bad/v1" in text
    finally:
        with llm_registry._REGISTRY_LOCK:
            llm_registry._LLM_FACTORIES.pop(name, None)
            llm_registry._VISION_FACTORIES.pop(name, None)


# ---------------------------------------------------------------------------
# 9. config.py 加固与契约出口
# ---------------------------------------------------------------------------


def test_config_load_env_flag_resolve_settings_paths_and_parse_env_bool(tmp_path, monkeypatch):
    import selfheal.config as cfg_mod

    env_calls: list[Path] = []
    monkeypatch.setattr(cfg_mod, "_load_dotenv_file", env_calls.append)

    yaml_path = tmp_path / "s.yaml"
    yaml_path.write_text("knowledge:\n  path: .cache/kb.db\n", encoding="utf-8")
    load_settings(yaml_path, load_env=False)
    assert env_calls == []
    load_settings(yaml_path, load_env=True)
    assert len(env_calls) == 1

    # resolve_settings_paths 按自定义 base_root 解析且保留 :memory: / file:
    s = Settings()
    resolve_settings_paths(s, base_root=tmp_path)
    assert Path(s.knowledge.path) == (tmp_path / ".cache" / "kb.db").parent / "knowledge.db"
    assert Path(s.browser.trace_dir) == (tmp_path / "reports" / "traces").resolve()
    assert Path(s.replay.cache_dir) == (tmp_path / ".cache" / "llm-replay").resolve()

    # parse_env_bool 覆盖全真假值与非法值
    monkeypatch.delenv("SELFHEAL_AUDIT_BOOL", raising=False)
    assert parse_env_bool("SELFHEAL_AUDIT_BOOL", default=True) is True
    for truthy in ("1", "true", "YES", " on "):
        monkeypatch.setenv("SELFHEAL_AUDIT_BOOL", truthy)
        assert parse_env_bool("SELFHEAL_AUDIT_BOOL") is True
    for falsy in ("0", "false", "NO", " off "):
        monkeypatch.setenv("SELFHEAL_AUDIT_BOOL", falsy)
        assert parse_env_bool("SELFHEAL_AUDIT_BOOL", default=True) is False
    monkeypatch.setenv("SELFHEAL_AUDIT_BOOL", "invalid")
    with pytest.raises(ValueError, match="取值非法"):
        parse_env_bool("SELFHEAL_AUDIT_BOOL")


def test_config_strict_validators_nan_bool_temp_url_duplicates_and_calibration():
    """验证 allow_inf_nan=False、temperature 区间、URL 协议、禁 bool 强转、去重与校准键规则。"""
    # 1) NaN / Inf 拒绝
    with pytest.raises(ValidationError):
        LLMConfig(temperature=float("nan"))
    with pytest.raises(ValidationError):
        LLMConfig(timeout_s=float("inf"))
    with pytest.raises(ValidationError):
        HealingConfig(confidence_threshold=float("nan"))

    # 2) temperature [0.0, 2.0]、非空白标识、http/https URL
    assert LLMConfig(temperature=2.0, base_url=None).base_url is None
    assert VisionConfig(temperature=1.5, base_url=None).base_url is None
    with pytest.raises(ValidationError):
        LLMConfig(temperature=-0.1)
    with pytest.raises(ValidationError):
        LLMConfig(temperature=2.1)
    with pytest.raises(ValidationError):
        VisionConfig(temperature=2.5)
    for bad_kw in (
        {"provider": "   "},
        {"model": ""},
        {"api_key_env": "  "},
        {"base_url": "ftp://example.com/v1"},
        {"base_url": "file:///etc/passwd"},
        {"base_url": "   "},
    ):
        with pytest.raises(ValidationError):
            LLMConfig(**bad_kw)
        with pytest.raises(ValidationError):
            VisionConfig(**bad_kw)

    # 3) 拒绝 bool 强转关键整数字段
    with pytest.raises(ValidationError):
        BrowserConfig(slow_mo=True)
    with pytest.raises(ValidationError):
        LLMConfig(max_tokens=True)
    with pytest.raises(ValidationError):
        LLMConfig(max_retries=False)
    with pytest.raises(ValidationError):
        VisionConfig(max_image_bytes=True)
    with pytest.raises(ValidationError):
        CircuitBreakerConfig(failure_threshold=True)
    with pytest.raises(ValidationError):
        ProbeConfig(timeout_ms=True)
    with pytest.raises(ValidationError):
        EmbeddingConfig(dim=True)

    # 4) HealingConfig.strategy_order 拒绝重复项与空串
    with pytest.raises(ValidationError, match="重复"):
        HealingConfig(strategy_order=["heuristic", "semantic", "heuristic"])
    with pytest.raises(ValidationError, match="空策略名"):
        HealingConfig(strategy_order=["heuristic", "  "])

    # 5) CalibrationConfig 拒绝 '@' 两侧空白与非向量策略带 '@'
    for bad_key in ("semantic_l25 @v2", "semantic_l25@ v2", "heuristic@v1", "visual@v2"):
        with pytest.raises(ValidationError):
            CalibrationConfig(buckets={bad_key: CalibrationBucketParams()})

    # 确认没有模块顶层 load_dotenv 残留
    config_src = (Path(__file__).resolve().parents[2] / "src" / "selfheal" / "config.py").read_text(
        encoding="utf-8"
    )
    assert "load_dotenv(Path(__file__)" not in config_src

# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""阶段 3 单元测试（模块 C）：FastEmbedClient 降级、L2.5 零样本打分、WAL --reindex 与离线双门禁。"""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
import types
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import knowledge_admin as ka  # noqa: E402
import offline_eval  # noqa: E402

from selfheal.agent.confidence import (  # noqa: E402
    KEY_SEMANTIC_L3,
    KEY_SEMANTIC_L25,
    KEY_SEMANTIC_LLM,
)
from selfheal.agent.orchestrator import SelfHealOrchestrator  # noqa: E402
from selfheal.agent.strategies.semantic import SemanticStrategy  # noqa: E402
from selfheal.collect.collector import Scene  # noqa: E402
from selfheal.config import Settings, ZeroShotSemanticConfig  # noqa: E402
from selfheal.dom import Element  # noqa: E402
from selfheal.knowledge.schema import CaseRef, RepairCase  # noqa: E402
from selfheal.knowledge.sqlite_store import SqliteKnowledgeStore  # noqa: E402
from selfheal.knowledge.store import KnowledgeStore  # noqa: E402
from selfheal.llm.embedding import (  # noqa: E402
    UNCOMPARABLE,
    EmbeddingClient,
    FastEmbedClient,
    NgramEmbedding,
    get_embedding_for_settings,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 1. FastEmbedClient 原生两段加载与安全降级（纯 mock，无网 CI 100% 绿灯）
# ---------------------------------------------------------------------------


def _install_fake_fastembed(monkeypatch, *, fail_local: bool = False, fail_download: bool = False):
    calls: list[dict] = []
    embed_batches: list[list[str]] = []

    class _FakeTextEmbedding:
        def __init__(self, **kwargs):
            calls.append(dict(kwargs))
            if kwargs.get("local_files_only") and fail_local:
                raise FileNotFoundError("local cache miss")
            if not kwargs.get("local_files_only") and fail_download:
                raise OSError("offline network error")

        def embed(self, texts):
            items = list(texts)
            embed_batches.append(items)
            for t in items:
                if t == "probe":
                    yield np.array([3.0, 4.0, 0.0], dtype=np.float32)
                elif "导出" in t or "下载" in t:
                    yield np.array([1.0, 0.0, 0.0], dtype=np.float32)
                else:
                    yield np.array([0.0, 1.0, 0.0], dtype=np.float32)

    fake_mod = types.ModuleType("fastembed")
    fake_mod.TextEmbedding = _FakeTextEmbedding
    monkeypatch.setitem(sys.modules, "fastembed", fake_mod)
    return calls, embed_batches


def test_fastembed_local_cache_hit_skips_download_and_batches(monkeypatch, tmp_path):
    """本地缓存命中时仅调一次 local_files_only=True，不触网；embed_many 单次批推理且 L2 归一。"""
    calls, batches = _install_fake_fastembed(monkeypatch, fail_local=False)
    cache_dir = str(tmp_path / "fe-cache")

    client = FastEmbedClient("BAAI/bge-small-zh-v1.5", cache_dir=cache_dir)
    assert client.is_semantic is True
    assert client.dim == 3
    assert client.embedding_version == "v2-fastembed-bge-small-zh-v1.5-sem2"
    assert len(calls) == 1 and calls[0]["local_files_only"] is True
    assert calls[0]["cache_dir"] == cache_dir

    vecs = client.embed_many(["导出明细", "   ", "下载表格"])
    assert vecs[1] == UNCOMPARABLE
    assert client.is_comparable(vecs[0]) and client.is_comparable(vecs[2])
    # 批推理只调了 2 次（1 次 probe + 1 次非空批量），非空批量含 2 条文本
    assert len(batches) == 2 and batches[1] == ["导出明细", "下载表格"]
    v0 = client.to_vector(vecs[0])
    v2 = client.to_vector(vecs[2])
    assert abs(float(np.linalg.norm(v0)) - 1.0) < 1e-5
    assert abs(float(np.dot(v0, v2)) - 1.0) < 1e-5


def test_fastembed_retries_download_or_respects_local_files_only(monkeypatch):
    """local_files_only=False 时缓存 miss 自动尝试联网下载；True 时拒绝联网。"""
    calls, _ = _install_fake_fastembed(monkeypatch, fail_local=True, fail_download=False)
    client = FastEmbedClient("BAAI/bge-small-zh-v1.5", local_files_only=False)
    assert client.is_semantic is True
    assert [c["local_files_only"] for c in calls] == [True, False]

    calls2, _ = _install_fake_fastembed(monkeypatch, fail_local=True, fail_download=False)
    with pytest.raises(RuntimeError, match="local_files_only=True"):
        FastEmbedClient("BAAI/bge-small-zh-v1.5", local_files_only=True)
    assert [c["local_files_only"] for c in calls2] == [True]


def test_get_embedding_fallback_vs_strict_mode(monkeypatch, caplog):
    """断网/缺包时：allow_fallback=True 降级 ngram 并 warning；allow_fallback=False 直接抛错。"""
    _install_fake_fastembed(monkeypatch, fail_local=True, fail_download=True)
    settings = Settings()
    settings.embedding.method = "fastembed"

    with caplog.at_level("WARNING"):
        fallback_client = get_embedding_for_settings(settings, allow_fallback=True)
    assert isinstance(fallback_client, NgramEmbedding)
    assert fallback_client.is_semantic is False
    assert "自动降级回 NgramEmbedding" in caplog.text

    with pytest.raises(RuntimeError, match="allow_fallback=False"):
        get_embedding_for_settings(settings, allow_fallback=False)


# ---------------------------------------------------------------------------
# 2. L2.5 零样本候选打分（同义命中、min_margin 防聚集、离线校验与 calibration_key）
# ---------------------------------------------------------------------------


class _StubSemanticEmbedding(EmbeddingClient):
    """确定性可控假语义后端（用于 L2.5 / offline_eval 离线单测）。"""

    is_semantic = True
    embedding_version = "v2-fastembed-stub-sem2"

    def __init__(self, table: dict[str, list[float]]):
        self._table = table
        self._dim = len(next(iter(table.values())))

    @property
    def dim(self) -> int:
        return self._dim

    def embed(self, text: str) -> bytes:
        key = (text or "").strip()
        if not key:
            return UNCOMPARABLE
        raw = self._table.get(key)
        if raw is None:
            for k, v in self._table.items():
                if k in key:
                    raw = v
                    break
        if raw is None:
            raw = [0.0] * (self._dim - 1) + [1.0]
        arr = np.asarray(raw, dtype=np.float32)
        norm = float(np.linalg.norm(arr))
        if norm <= 0:
            return UNCOMPARABLE
        return (arr / norm).astype(np.float32).tobytes()


def _el(tag: str, attrs: list[tuple[str, str]], text: str = "") -> Element:
    el = Element(tag, attrs)
    el.text = text
    return el


def test_l25_hits_long_tail_synonym_skips_llm_and_sets_calibration_key():
    """真实语义后端下 L2.5 零 LLM 命中长尾同义改版并写入 calibration_key='semantic_l25'。"""
    emb = _StubSemanticEmbedding(
        {
            "导出明细": [0.95, 0.31, 0.0],
            "下载表格": [0.97, 0.24, 0.0],  # 余弦 ≈ 0.996
            "取消订单": [0.10, 0.99, 0.0],  # 余弦 ≈ 0.40
        }
    )

    class _BoomLLM:
        def chat(self, *a, **k):
            raise AssertionError("L2.5 命中时不应再调用 LLM")

    els = [
        _el("button", [("data-testid", "act-beta-7")], "下载表格"),
        _el("button", [("data-testid", "cancel-btn")], "取消订单"),
        _el("button", [("data-testid", "ico-01")], ""),  # 纯图标按钮自动跳过
    ]
    scene = Scene(url="file:///bench", native_elements=els)
    strat = SemanticStrategy(
        client=_BoomLLM(),
        embedding=emb,
        zero_shot_cfg=ZeroShotSemanticConfig(enabled=True, min_sim=0.75, min_margin=0.05),
        selector_validator=lambda sel: True,
    )
    cand = strat.repair(scene, "#old-export", description="导出明细")
    assert cand is not None
    assert cand.selector == '[data-testid="act-beta-7"]'
    assert cand.strategy == "semantic"
    assert cand.calibration_key == KEY_SEMANTIC_L25


def test_l25_margin_guard_uniqueness_and_ngram_isolation():
    """各向异性聚集（top1-top2 < min_margin）、唯一性失败与 ngram 后端均不触发 L2.5。"""
    # 1) 余弦聚集：提交订单 vs 取消订单 差值 < 0.05 → 拒绝误截胡
    clustered_emb = _StubSemanticEmbedding(
        {
            "提交订单": [0.80, 0.60, 0.0],
            "确认提交": [0.78, 0.62, 0.0],  # sim ≈ 0.999
            "取消订单": [0.76, 0.65, 0.0],  # sim ≈ 0.997 (margin < 0.05)
        }
    )
    els = [
        _el("button", [("data-testid", "b1")], "确认提交"),
        _el("button", [("data-testid", "b2")], "取消订单"),
    ]
    scene = Scene(url="file:///bench", native_elements=els)
    strat = SemanticStrategy(
        client=None,
        embedding=clustered_emb,
        zero_shot_cfg=ZeroShotSemanticConfig(enabled=True, min_sim=0.75, min_margin=0.05),
        selector_validator=lambda sel: True,
    )
    assert strat.repair(scene, "#old", description="提交订单") is None

    # 2) 离线 page=None 注入 selector_validator 返回 False → 拦截多命中候选
    clear_emb = _StubSemanticEmbedding({"删除": [1.0, 0.0, 0.0], "取消": [0.0, 1.0, 0.0]})
    els_dup = [
        _el("button", [], "删除"),
        _el("button", [("data-testid", "cancel")], "取消"),
    ]
    strat_dup = SemanticStrategy(
        client=None,
        embedding=clear_emb,
        zero_shot_cfg=ZeroShotSemanticConfig(enabled=True, min_sim=0.75, min_margin=0.05),
        selector_validator=lambda sel: sel != 'text="删除"',
    )
    assert strat_dup.repair(Scene(url="file:///x", native_elements=els_dup), "#old", "删除") is None

    # 3) 默认 NgramEmbedding（is_semantic=False）绝不激活 L2.5
    strat_ngram = SemanticStrategy(
        client=None,
        embedding=NgramEmbedding(dim=64),
        zero_shot_cfg=ZeroShotSemanticConfig(enabled=True, min_sim=0.1, min_margin=0.0),
    )
    assert strat_ngram._zero_shot_semantic(scene, "#old", "确认提交") is None


def test_l25_default_min_sim_blocks_antonym_false_heal_even_with_large_margin():
    """默认 min_sim=0.80 必须拦截同域反义按钮误点（如取消订单缺失时提交订单 0.754、退出登录 vs 立即登录 0.792）。"""
    # 构造精确余弦：dot([1,0], [0.754, 0.6569]) = 0.754，次优 0.50 → margin=0.254 >= 0.05
    # 即使 margin 充足，默认 min_sim=0.80 仍必须拦截，绝不误点反义按钮！
    antonym_emb = _StubSemanticEmbedding(
        {
            "取消订单": [1.0, 0.0, 0.0],
            "提交订单": [0.754, 0.65687, 0.0],
            "帮助": [0.50, 0.866025, 0.0],
            "退出登录": [0.0, 0.0, 1.0],
            "立即登录": [0.0, 0.61052, 0.792],
        }
    )
    default_cfg = ZeroShotSemanticConfig()
    assert default_cfg.min_sim == 0.80 and default_cfg.min_margin == 0.05

    els_order = [
        _el("button", [("data-testid", "order-confirm-v2")], "提交订单"),
        _el("button", [("data-testid", "help-btn")], "帮助"),
    ]
    strat = SemanticStrategy(
        client=None,
        embedding=antonym_emb,
        zero_shot_cfg=default_cfg,
        selector_validator=lambda sel: True,
    )
    assert (
        strat.repair(
            Scene(url="file:///order", native_elements=els_order), "#cancel-old", "取消订单"
        )
        is None
    )

    els_login = [
        _el("button", [("data-testid", "login-now")], "立即登录"),
        _el("button", [("data-testid", "help-btn")], "帮助"),
    ]
    assert (
        strat.repair(
            Scene(url="file:///auth", native_elements=els_login), "#logout-old", "退出登录"
        )
        is None
    )


def test_healing_record_preserves_calibration_key_for_l25_and_llm(monkeypatch):
    """端到端编排器透传 calibration_key 到 HealingRecord（不破坏 strategy='semantic' 口径）。"""
    emb = _StubSemanticEmbedding({"导出明细": [1.0, 0.0, 0.0], "下载表格": [0.99, 0.1, 0.0]})
    settings = Settings()
    settings.llm.enabled = False
    settings.vision.enabled = False
    settings.embedding.enabled = False
    settings.knowledge.backend = "memory"
    settings.healing.strategy_order = ["semantic"]

    orch = SelfHealOrchestrator(None, settings, knowledge=KnowledgeStore())
    orch._embedding = emb
    orch._fix_gen._embedding = emb
    els = [_el("button", [("data-testid", "act-beta-7")], "下载表格")]
    scene = Scene(
        url="file:///bench",
        dom_snapshot='<button data-testid="act-beta-7">下载表格</button>',
        native_elements=els,
    )
    monkeypatch.setattr(orch._assembler._collector, "capture", lambda: scene)

    out = orch.run("#old-export", description="导出明细")
    assert out.success and out.calibration_key == KEY_SEMANTIC_L25
    orch.commit_pending(out.attempt_id)
    assert orch._reporter.records[-1].strategy == "semantic"
    assert orch._reporter.records[-1].calibration_key == KEY_SEMANTIC_L25

    # LLM 路径透传 semantic_llm
    class _FakeLLM:
        def chat(self, *a, **k):
            return '{"selector": "[data-testid=\\"act-beta-7\\"]", "confidence": 0.9}'

    orch._embedding = None
    orch._fix_gen._embedding = None
    orch._fix_gen._llm_client = _FakeLLM()
    out_llm = orch.run("#old-export", description="下载表格", use_knowledge=False)
    assert out_llm.success and out_llm.calibration_key == KEY_SEMANTIC_LLM
    orch.commit_pending(out_llm.attempt_id)
    assert orch._reporter.records[-1].calibration_key == KEY_SEMANTIC_LLM
    orch.close()


# ---------------------------------------------------------------------------
# 3. WAL --reindex（200 条/批短事务 + 并发读压测）、stats 与 prune
# ---------------------------------------------------------------------------


def test_reindex_batched_short_tx_and_concurrent_find_semantic(tmp_path):
    """450 条历史案例按 200 条/批 WAL 重编码（dry-run 不写、--apply 3 批落库），并发读零报错。"""
    db_path = tmp_path / "reindex.db"
    old_emb = NgramEmbedding(dim=64)
    new_emb = _StubSemanticEmbedding({"提交": [1.0, 0.0, 0.0, 0.0]})

    store = SqliteKnowledgeStore(str(db_path))
    try:
        for i in range(450):
            sem = "   " if i == 0 else f"提交按钮 {i}"
            store.add_repair(
                RepairCase(
                    original_selector=f"#old-{i}",
                    new_selector=f"#new-{i}",
                    strategy="heuristic",
                    confidence=0.9,
                    page_url="file:///order",
                    dom_fingerprint=f"fp-{i}",
                    page_fingerprint="pf-order",
                    repair_key=f"rk-{i}",
                    semantic_text=sem,
                    embedding=old_emb.embed(sem) if sem.strip() else None,
                    embedding_version=old_emb.embedding_version if sem.strip() else None,
                )
            )
    finally:
        store.close()

    # 1) dry-run：不写库
    dry = ka.reindex_embeddings(str(db_path), new_emb, batch_size=200, apply=False)
    assert dry["applied"] is False and dry["candidates"] == 449 and dry["updated"] == 0

    # 2) 并发读线程在 --apply 期间持续调用 find_semantic，验证零锁错、零跨版本混算
    reader_errors: list[Exception] = []
    stop_event = threading.Event()
    q_old = old_emb.embed("提交按钮 10")
    q_new = new_emb.embed("提交")

    def _reader():
        r_store = SqliteKnowledgeStore(str(db_path))
        try:
            while not stop_event.is_set():
                r_store.find_semantic(
                    q_old, "pf-order", old_emb.embedding_version, k=5, threshold=0.1
                )
                r_store.find_semantic(
                    q_new, "pf-order", new_emb.embedding_version, k=5, threshold=0.1
                )
        except Exception as exc:  # noqa: BLE001
            reader_errors.append(exc)
        finally:
            r_store.close()

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    try:
        applied = ka.reindex_embeddings(str(db_path), new_emb, batch_size=200, apply=True)
    finally:
        stop_event.set()
        t.join(timeout=5)

    assert reader_errors == []
    assert applied["applied"] is True
    assert applied["candidates"] == 449
    assert applied["updated"] == 449
    assert applied["skipped"] == 0
    assert applied["batches"] == 3

    # 再次运行应幂等：待重编码为 0
    again = ka.reindex_embeddings(str(db_path), new_emb, batch_size=200, apply=True)
    assert again["candidates"] == 0 and again["updated"] == 0


def test_knowledge_admin_stats_export_prune_min_fail_and_mismatch_warning(
    tmp_path, monkeypatch, capsys
):
    """验证 --stats 高失效/最近失败时间/版本/写法、--prune --min-fail-count 与 --reindex 漂移告警。"""
    db_path = tmp_path / "admin_s3.db"
    store = SqliteKnowledgeStore(str(db_path))
    try:
        c_hi = RepairCase(
            "#old-hi",
            "#new-hi",
            "heuristic",
            0.9,
            "file:///x",
            repair_key="rk-hi",
            locator_kind="role",
        )
        c_ver = RepairCase(
            "#old-v",
            "#new-v",
            "heuristic",
            0.9,
            "file:///x",
            repair_key="rk-v",
            is_verified=True,
            locator_kind="label",
        )
        store.add_repair(c_hi)
        store.add_repair(c_ver)
        store.record_reuse_failure(CaseRef.from_case(c_hi))
        store.record_reuse_failure(CaseRef.from_case(c_hi))
        store.record_reuse_failure(CaseRef.from_case(c_ver))
    finally:
        store.close()

    conn = sqlite3.connect(str(db_path))
    try:
        stats = ka.collect_stats(conn)
        assert stats["failed_cases"] == 2
        assert stats["high_fail_cases"] == 1
        assert stats["latest_fail_at"] is not None
        assert stats["by_locator_kind"] == {"role": 1, "label": 1}
        rendered = ka.render_stats(stats)
        assert "最近复用失败" in rendered and "按定位写法分布" in rendered

        exported = ka.export_cases(conn)
        assert {"fail_count", "last_fail_at", "locator_kind"} <= set(exported[0])

        # --prune --min-fail-count 2：只删未人审且 fail_count>=2，保护 is_verified=1
        res = ka.prune_stale(conn, older_than_days=365, apply=True, min_fail_count=2)
        assert res["candidates"] == 1 and res["applied"] is True
        assert conn.execute("SELECT COUNT(*) FROM repairs").fetchone()[0] == 1
    finally:
        conn.close()

    # --reindex --embedding fastembed --apply 与 settings.embedding.method='ngram' 不一致时打 warning
    _install_fake_fastembed(monkeypatch, fail_local=False)
    default_settings = Settings()
    default_settings.embedding.method = "ngram"
    monkeypatch.setattr(ka, "load_settings", lambda: default_settings)
    rc = ka.main(["--db", str(db_path), "--reindex", "--embedding", "fastembed", "--apply"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "WARNING" in out and "不一致" in out


# ---------------------------------------------------------------------------
# 4. offline_eval.py 语义后端 L2.5 产出与 L3 隔离单测
# ---------------------------------------------------------------------------


def test_offline_eval_with_semantic_embedding_outputs_l25_and_isolates_l3(tmp_path):
    """注入语义后端时 offline_eval 产出 L2.5 实测列与 predictions，且 L3 评测严格隔离不被 L2.5 串扰。"""
    snapshots = offline_eval.load_snapshots(offline_eval.DEFAULT_SNAPSHOTS_DIR)
    cases = offline_eval.load_cases(offline_eval.DEFAULT_DATASET_PATH)

    emb = _StubSemanticEmbedding(
        {
            "导出明细": [1.0, 0.0, 0.0, 0.0],
            "下载表格": [0.99, 0.1, 0.0, 0.0],
            "立即结账": [0.0, 1.0, 0.0, 0.0],
            "确认支付": [0.0, 0.99, 0.1, 0.0],
            "提交订单": [0.0, 0.0, 1.0, 0.0],
            "确认下单": [0.0, 0.0, 0.99, 0.1],
            "取消订单": [0.0, 0.0, 0.0, 1.0],
        }
    )
    stats, predictions = offline_eval.evaluate_offline_dataset(
        cases,
        snapshots,
        embedding=emb,
        zero_shot_cfg=ZeroShotSemanticConfig(enabled=True, min_sim=0.75, min_margin=0.05),
    )
    assert isinstance(stats["l25"], dict)
    assert "eval_cold_a1a_synonym_checkout" in stats["l25"]["cold_hit_ids"]
    assert "eval_cold_a1b_synonym_export" in stats["l25"]["cold_hit_ids"]
    assert stats["l25"]["cold_false_positive"] == 0
    # L3 负样本（取消订单 vs 提交订单库）严禁被 L2.5 串扰误采纳
    assert stats["l3_local"]["false_positive"] == 0
    l25_preds = [p for p in predictions if p["strategy"] == KEY_SEMANTIC_L25]
    l3_preds = [p for p in predictions if p["strategy"] == KEY_SEMANTIC_L3]
    assert len(l25_preds) == 16 and len(l3_preds) == 8
    assert all(p["embedding_version"] == emb.embedding_version for p in l25_preds)

    report_path = offline_eval.write_outputs(stats, predictions, out_dir=tmp_path)
    report = report_path.read_text(encoding="utf-8")
    assert "N/A (ngram)" not in report
    assert "min_sim=0.75" in report
    parsed_preds = [
        json.loads(line)
        for line in (tmp_path / "predictions.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(parsed_preds) == 40

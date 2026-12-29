# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""审计专项单元测试：Agent 编排核心、持久化闭环、诊断、校准双通道与三层策略可靠性回归。

覆盖范围（纯内存 / 无浏览器 / 不触网）：
- P0-2：L3 同 4 元组复用成功不覆写 repair_key 与 fail_count，漂移 4 元组追加新行；
- P0-3：规则诊断识别 Playwright 运行时特征激活分支 C、过滤语法/标签停用词、Shadow DOM 查重与 LLMDiagnoser 降级透传 failure；
- P0-4：SemanticStrategy._llm_semantic / VisualStrategy.repair 拦截缺失/NaN/bool 置信度；
- P1-2：SelfHealOrchestrator.__init__ 支持 embedding 注入；
- P1-3：SemanticStrategy L3 遍历 hits、L2.5 决胜键与原生按钮防包装 div 自杀、repair() 异常降级；
- P1-4：校准双通道跳过不可运行下游策略、未校准候选按 raw_confidence 判 llm_diagnose_threshold；
- P1-5：HeuristicStrategy._strong_contain 极性冲突守卫（拦反义不误伤合法改述）；
- P1-6：selector_actionable 短超时探测回退 & ContextAssembler 复用 dom_fp / 透传 spec 与 frame_chain；
- P1-7：末轮重试超时 record_escalation 补齐 Before 截图与 Trace，成功后清零防串图；
- P1-8：策略层静态重复定位器预过滤 + HeuristicStrategy 惰性唯一性校验；
- P2-2 & P2-3：counting_proxy 失败请求计数与无 _bump_hit、LLMDiagnoser 熔断短路、_reuse_refs 淘汰告警、confidence 拦截 bool。
"""

from __future__ import annotations

import json
import logging
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

import selfheal.agent.confidence as conf_mod
import selfheal.agent.context as ctx_mod
import selfheal.agent.orchestrator as orch_mod
from selfheal.agent.confidence import (
    KEY_HEURISTIC,
    KEY_SEMANTIC_L3,
    KEY_SEMANTIC_L25,
    KEY_SEMANTIC_LLM,
    KEY_VISUAL,
    apply_bucket_calibration,
)
from selfheal.agent.context import (
    ContextAssembler,
    HealingContext,
    selector_actionable,
)
from selfheal.agent.diagnose import Diagnoser, _selector_keys
from selfheal.agent.diagnose_llm import LLMDiagnoser
from selfheal.agent.fix_generator import FixGenerator, counting_proxy
from selfheal.agent.orchestrator import SelfHealOrchestrator
from selfheal.agent.persistence import PersistenceHandler
from selfheal.agent.strategies.heuristic import HeuristicStrategy, _strong_contain
from selfheal.agent.strategies.semantic import SemanticStrategy
from selfheal.agent.strategies.visual import VisualStrategy
from selfheal.collect.collector import Scene
from selfheal.config import (
    BrowserConfig,
    CalibrationBucketParams,
    CalibrationConfig,
    Settings,
    ZeroShotSemanticConfig,
)
from selfheal.contracts import FailureContext, HealOutcome, LocatorSpec
from selfheal.dom import Element, ElementContext, compute_page_fingerprint
from selfheal.knowledge.schema import CaseRef, RepairCase
from selfheal.knowledge.sqlite_store import SqliteKnowledgeStore
from selfheal.knowledge.store import KnowledgeStore
from selfheal.llm._exceptions import CircuitOpenError
from selfheal.llm.base import ChatMessage
from selfheal.llm.embedding import UNCOMPARABLE, EmbeddingClient, NgramEmbedding
from selfheal.reporting.hooks import HealingReporter
from tests.unit.fake_llm import FakeLLMClient
from tests.unit.fake_vision import FakeVisionClient

pytestmark = pytest.mark.unit


def _make_png(w: int = 80, h: int = 40) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), (30, 80, 140)).save(buf, format="PNG")
    return buf.getvalue()


class _StubSemanticEmbedding(EmbeddingClient):
    """确定性语义向量替身（is_semantic=True）。"""

    is_semantic = True
    embedding_version = "v2-fastembed-audit-sem2"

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


def _el(tag: str, attrs: list[tuple[str, str]], text: str = "", *, in_shadow: bool = False):
    el = Element(tag, attrs, in_shadow=in_shadow)
    el.text = text
    return el


# ---------------------------------------------------------------------------
# P0-2：L3 复用成功防覆写知识库 repair_key 与 fail_count
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_p0_2_l3_same_tuple_reuse_skips_add_repair_and_preserves_key_and_decay(
    tmp_path: Path, backend: str
):
    """L3 命中同一 4 元组记录并验证成功：跳过 add_repair，保留 repair_key，交由 confirm_reuse_success 递减 fail_count 与 bump_hit。"""
    store = (
        KnowledgeStore()
        if backend == "memory"
        else SqliteKnowledgeStore(str(tmp_path / "l3_reuse.db"))
    )
    try:
        emb = NgramEmbedding(dim=64)
        case = RepairCase(
            original_selector="#old-submit",
            new_selector='[data-testid="submit-v2"]',
            strategy="heuristic",
            confidence=0.92,
            page_url="https://demo.local/order",
            dom_fingerprint="dom-fp-1",
            page_fingerprint="pg-fp-1",
            repair_key="v2:original-rk",
            semantic_text="提交订单",
            embedding=emb.embed("提交订单"),
            embedding_version=emb.embedding_version,
            is_verified=True,
        )
        store.add_repair(case)
        ref = CaseRef.from_case(case)
        # 模拟历史上曾有 2 次失败（fail_count=2）；验证本次复用成功后应按 -1 衰减至 1，而非被 add_repair 直接清零
        store.record_reuse_failure(ref)
        store.record_reuse_failure(ref)
        before = store.find_by_repair_key("v2:original-rk")
        assert before is not None and before.fail_count == 2

        settings = Settings()
        settings.browser.evidence_screenshots = False
        reporter = HealingReporter()
        handler = PersistenceHandler(settings, store, reporter, embedding=emb, page=None)
        # 故意构造静态空 tag_path 上下文：若误调 add_repair 会把 repair_key 覆写为 None 且清零 fail_count
        ctx = HealingContext(
            scene=Scene(url="https://demo.local/order", dom_snapshot="<button>提交订单</button>"),
            original_selector="#old-submit",
            description="提交订单",
            dom_fingerprint="dom-fp-1",
            page_fingerprint="pg-fp-1",
            element_context=ElementContext(text="提交订单", tag_path="", source="static"),
        )
        outcome = HealOutcome(
            success=True,
            new_selector='[data-testid="submit-v2"]',
            confidence=0.95,
            strategy="semantic",
            root_cause="not_found",
            calibration_key=KEY_SEMANTIC_L3,
        )
        handler.stage(ctx, outcome, reused_case=ref)
        reuse_id = handler._register_reuse(ctx, ref, "l3", bump_repair_key=ref.repair_key)

        handler.commit_pending(outcome.attempt_id)
        # commit_pending 跳过了 add_repair：原记录 repair_key 与 fail_count=2 完整保留，审计仍写入
        after_commit = store.find_by_repair_key("v2:original-rk")
        assert after_commit is not None
        assert after_commit.repair_key == "v2:original-rk"
        assert after_commit.fail_count == 2
        assert len(reporter.records) == 1

        # confirm_reuse_success 完成热度 +1 与 fail_count -1 渐进恢复（2 -> 1）
        handler.confirm_reuse_success(reuse_id)
        after_confirm = store.find_by_repair_key("v2:original-rk")
        assert after_confirm is not None
        assert after_confirm.repair_key == "v2:original-rk"
        assert after_confirm.hit_count == 1
        assert after_confirm.fail_count == 1
        assert store.count_repairs() == 1
    finally:
        if hasattr(store, "close"):
            store.close()


def test_p0_2_l3_drifted_tuple_appends_new_row_without_overwriting_old():
    """L3 命中但原选择器已漂移（新 4 元组）：追加新行，原复用记录不丢失且独立衰减。"""
    store = KnowledgeStore()
    emb = NgramEmbedding(dim=64)
    old_case = RepairCase(
        original_selector="#old-v1",
        new_selector='[data-testid="submit-v2"]',
        strategy="heuristic",
        confidence=0.9,
        page_url="https://demo.local/order",
        dom_fingerprint="dom-fp-1",
        page_fingerprint="pg-fp-1",
        repair_key="v2:rk-old",
        semantic_text="提交订单",
        embedding=emb.embed("提交订单"),
        embedding_version=emb.embedding_version,
        is_verified=True,
    )
    store.add_repair(old_case)
    ref = CaseRef.from_case(old_case)
    store.record_reuse_failure(ref)

    settings = Settings()
    settings.browser.evidence_screenshots = False
    handler = PersistenceHandler(settings, store, HealingReporter(), embedding=emb, page=None)
    drifted_ctx = HealingContext(
        scene=Scene(url="https://demo.local/order", dom_snapshot="<button>提交订单</button>"),
        original_selector="#old-v2-drifted",
        description="提交订单",
        dom_fingerprint="dom-fp-1",
        page_fingerprint="pg-fp-1",
        element_context=ElementContext(text="提交订单", tag_path="div>button", source="snapshot"),
    )
    outcome = HealOutcome(
        success=True,
        new_selector='[data-testid="submit-v2"]',
        confidence=0.95,
        strategy="semantic",
        calibration_key=KEY_SEMANTIC_L3,
    )
    handler.stage(drifted_ctx, outcome, reused_case=ref)
    handler.commit_pending(outcome.attempt_id)

    assert store.count_repairs() == 2
    assert store.find_repair("#old-v1").fail_count == 1
    assert store.find_repair("#old-v2-drifted") is not None


# ---------------------------------------------------------------------------
# P0-3：规则诊断升级 + 激活分支 C + Shadow DOM + LLMDiagnoser 降级透传 failure
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("locator.click: <div class='mask'> intercepts pointer events", "covered"),
        ("locator.click: element is not visible", "not_visible"),
        ("Timeout 5000ms exceeded: element is hidden", "not_visible"),
        ("locator.click: element is not enabled", "not_interactive"),
        ("locator.fill: element is disabled", "not_interactive"),
        ("locator.fill: element is not editable", "not_interactive"),
    ],
)
def test_p0_3_rule_diagnoser_detects_playwright_runtime_causes(message: str, expected: str):
    dom = '<html><body><button id="ok">提交</button></body></html>'
    scene = Scene(url="https://demo.local", dom_snapshot=dom)
    assert Diagnoser().diagnose(scene, "#ok", FailureContext("TimeoutError", message)) == expected


def test_p0_3_selector_keys_filters_syntax_and_tags_and_checks_shadow_dom():
    """现代选择器过滤属性名/标签名后不再误判 unknown；Shadow DOM 元素存在时不误判 not_found。"""
    dom = (
        "<html><body>"
        '<button data-testid="other-btn" aria-label="取消">取消</button>'
        '<input placeholder="邮箱" name="email" />'
        "</body></html>"
    )
    scene = Scene(url="https://demo.local", dom_snapshot=dom)
    diag = Diagnoser()

    assert _selector_keys('[data-testid="missing-btn"]') == ["missing-btn"]
    assert _selector_keys('role=button[name="支付" exact=true]') == ["支付"]
    assert _selector_keys('button[aria-label="提交订单"]') == ["提交订单"]
    assert _selector_keys("form > button") == []

    assert diag.diagnose(scene, '[data-testid="missing-btn"]') == "not_found"
    assert diag.diagnose(scene, 'button[aria-label="提交订单"]') == "not_found"
    assert diag.diagnose(scene, 'role=button[name="支付" exact=true]') == "not_found"
    assert diag.diagnose(scene, 'input[placeholder="手机号"]') == "not_found"
    assert diag.diagnose(scene, '[data-testid="other-btn"]') == "unknown"

    # Shadow DOM 存在性检查：dom_snapshot 不含 shadow 内部节点，但 native_elements 含之
    sh_btn = _el("button", [("id", "sh-pay"), ("data-testid", "sh-pay")], "支付", in_shadow=True)
    sh_scene = Scene(
        url="https://demo.local",
        dom_snapshot="<div id='host'></div>",
        native_elements=[sh_btn],
    )
    assert diag.diagnose(sh_scene, "#sh-pay") == "unknown"
    assert diag.diagnose(sh_scene, '[data-testid="sh-missing"]') == "not_found"


def test_p0_3_persistence_branch_c_reachable_without_mocking_diagnoser():
    """生产不 mock Diagnoser：元素仍唯一存在但被遮挡/禁用/不可见 → 分支 C 真实命中并记负反馈。"""

    class _UniquePage:
        url = "https://demo.local/checkout"

        def content(self):
            return '<html><body><button id="reused-btn">提交</button></body></html>'

        def locator(self, _sel, **_kw):
            return SimpleNamespace(count=lambda: 1)

    settings = Settings()
    settings.knowledge.write_negative_feedback = True
    store = KnowledgeStore()
    case = RepairCase(
        original_selector="#old",
        new_selector="#reused-btn",
        strategy="heuristic",
        confidence=0.9,
        page_url=_UniquePage.url,
        repair_key="v2:rk-c",
    )
    store.add_repair(case)
    handler = PersistenceHandler(settings, store, HealingReporter(), None, _UniquePage())
    ctx = HealingContext(
        scene=Scene(url=_UniquePage.url, dom_snapshot=_UniquePage().content()),
        original_selector="#old",
        description="提交",
        dom_fingerprint="fp",
        page_fingerprint="pfp",
        element_context=ElementContext(text="提交", tag_path="body>button"),
    )
    rid = handler._register_reuse(ctx, CaseRef.from_case(case), "l1")
    res = handler.handle_reuse_failure(
        rid,
        FailureContext(
            "TimeoutError", "locator.click: <div class='overlay'> intercepts pointer events"
        ),
    )
    assert res.recorded is True
    assert res.reason == "fresh_locator_diagnosis"
    assert res.fail_count == 1


def test_p0_3_and_p2_llm_diagnoser_not_interactive_fallback_failure_and_circuit_open(caplog):
    """LLMDiagnoser 接受 not_interactive、降级透传 failure、遇 CircuitOpenError 立即 break 且记 debug。"""
    scene = Scene(url="https://demo.local", dom_snapshot='<button id="ok">提交</button>')

    ok_diag = LLMDiagnoser(
        FakeLLMClient(['{"root_cause": "not_interactive", "reason": "按钮已禁用"}'])
    )
    assert ok_diag.diagnose(scene, "#ok") == "not_interactive"

    # 降级回规则式时必须透传 failure，使确定性 covered 被保留
    fail_diag = LLMDiagnoser(FakeLLMClient(raise_on_call=RuntimeError("net down")), max_attempts=2)
    with caplog.at_level(logging.WARNING, logger="selfheal.agent.diagnose_llm"):
        cause = fail_diag.diagnose(
            scene,
            "#ok",
            FailureContext("TimeoutError", "subtree intercepts pointer events"),
        )
    assert cause == "covered"
    assert any("LLM 诊断调用异常" in r.getMessage() for r in caplog.records)

    # CircuitOpenError 记 debug 并立即 break（即使 max_attempts=3 也只调 1 次）
    calls = {"n": 0}

    class _OpenLLM:
        def chat(self, _messages, **_kw):
            calls["n"] += 1
            raise CircuitOpenError("open")

    caplog.clear()
    cb_diag = LLMDiagnoser(_OpenLLM(), max_attempts=3)
    with caplog.at_level(logging.DEBUG, logger="selfheal.agent.diagnose_llm"):
        cause_cb = cb_diag.diagnose(
            scene, "#ok", FailureContext("TimeoutError", "element is disabled")
        )
    assert calls["n"] == 1
    assert cause_cb == "not_interactive"
    assert any("熔断器" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# P0-4：SemanticStrategy._llm_semantic 与 VisualStrategy.repair 的 safe_float 护栏
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {"selector": '[data-testid="submit-btn"]'},  # 缺失 confidence
        {"selector": '[data-testid="submit-btn"]', "confidence": "NaN"},
        {"selector": '[data-testid="submit-btn"]', "confidence": True},
        {"selector": '[data-testid="submit-btn"]', "confidence": None},
        {"selector": '[data-testid="submit-btn"]', "confidence": "invalid"},
    ],
)
def test_p0_4_semantic_and_visual_reject_missing_or_invalid_confidence(payload: dict):
    dom = '<html><body><button data-testid="submit-btn" aria-label="登录按钮">登录</button></body></html>'
    scene = Scene(url="https://demo.local", dom_snapshot=dom, screenshot=b"fake-png")
    reply = json.dumps(payload, ensure_ascii=False)

    assert SemanticStrategy(client=FakeLLMClient([reply])).repair(scene, "#old", "登录按钮") is None
    assert (
        VisualStrategy(client=FakeVisionClient([reply])).repair(scene, "#old", "登录按钮") is None
    )


# ---------------------------------------------------------------------------
# P1-2：SelfHealOrchestrator.__init__ 支持可选 embedding 注入
# ---------------------------------------------------------------------------


def test_p1_2_orchestrator_accepts_injected_embedding(monkeypatch):
    """传入自定义 embedding 时不再调用 get_embedding_for_settings，且透传给 FixGenerator 与 PersistenceHandler。"""
    monkeypatch.setattr(
        orch_mod,
        "get_embedding_for_settings",
        lambda _s: (_ for _ in ()).throw(AssertionError("不应调用默认构建工厂")),
    )
    custom_emb = _StubSemanticEmbedding({"提交": [1.0, 0.0]})
    settings = Settings()
    settings.llm.enabled = False
    settings.vision.enabled = False
    settings.embedding.enabled = False
    orch = SelfHealOrchestrator(None, settings, knowledge=KnowledgeStore(), embedding=custom_emb)
    try:
        assert orch._embedding is custom_emb
        assert orch._fix_gen._embedding is custom_emb
        assert orch._persister._embedding is custom_emb
    finally:
        orch.close()


# ---------------------------------------------------------------------------
# P1-3：SemanticStrategy 三项可靠性修复
# ---------------------------------------------------------------------------


def test_p1_3_l3_iterates_hits_past_stale_and_writes_single_review_when_all_rejected():
    """L3 遍历 hits 跳过失效 hits[0] 命中 hits[1]；全失败时仅对首条高相似被拒候选写一次 review。"""
    emb = NgramEmbedding(dim=64)
    vec = emb.embed("登录")
    store = KnowledgeStore()
    c_stale = RepairCase(
        original_selector="#old-1",
        new_selector="#gone",
        strategy="heuristic",
        confidence=0.95,
        page_url="https://demo.local",
        page_fingerprint="pg1",
        repair_key="rk-1",
        semantic_text="登录",
        embedding=vec,
        embedding_version=emb.embedding_version,
        is_verified=True,
    )
    c_valid = RepairCase(
        original_selector="#old-2",
        new_selector="#alive",
        strategy="heuristic",
        confidence=0.90,
        page_url="https://demo.local",
        page_fingerprint="pg1",
        repair_key="rk-2",
        semantic_text="登录",
        embedding=vec,
        embedding_version=emb.embedding_version,
        is_verified=True,
    )
    store.add_repair(c_stale)
    store.add_repair(c_valid)

    reviews: list[dict] = []
    strat = SemanticStrategy(
        knowledge=store,
        embedding=emb,
        page_fingerprint="pg1",
        element_context=ElementContext(text="登录", tag_path="body>button"),
        review_writer=lambda **kw: reviews.append(kw),
        selector_validator=lambda sel: sel == "#alive",
    )
    cand = strat._knowledge_semantic("#old")
    assert cand is not None and cand.selector == "#alive"
    assert reviews == []

    # 全部候选失效 → 只对首条高相似被拒候选写 1 次 review 建议
    strat_none = SemanticStrategy(
        knowledge=store,
        embedding=emb,
        page_fingerprint="pg1",
        element_context=ElementContext(text="登录", tag_path="body>button"),
        review_writer=lambda **kw: reviews.append(kw),
        selector_validator=lambda _sel: False,
    )
    assert strat_none._knowledge_semantic("#old") is None
    assert len(reviews) == 1
    assert reviews[0]["reason"] == "cached_selector_stale"


def test_p1_3_l25_tiebreak_uses_accessible_name_and_exempts_wrapper_div():
    """L2.5 决胜键使用 text/accessible_name 长度；非交互包装 div 不得与原生按钮互相触发 min_margin 自杀。"""
    emb = _StubSemanticEmbedding(
        {
            "立即结账": [1.0, 0.0, 0.0],
            "确认支付": [0.99, 0.14, 0.0],
            "取消订单": [0.10, 0.99, 0.0],
        }
    )
    btn = _el("button", [("data-testid", "pay-btn")], "确认支付")
    wrapper_div = _el("div", [("data-testid", "pay-wrap")], "确认支付")
    cancel_btn = _el("button", [("data-testid", "cancel-btn")], "取消订单")
    scene = Scene(url="https://demo.local", native_elements=[wrapper_div, btn, cancel_btn])

    strat = SemanticStrategy(
        embedding=emb,
        zero_shot_cfg=ZeroShotSemanticConfig(enabled=True, min_sim=0.80, min_margin=0.05),
        selector_validator=lambda _sel: True,
    )
    cand = strat._zero_shot_semantic(scene, "#old-pay", "立即结账")
    assert cand is not None and cand.selector == '[data-testid="pay-btn"]'

    # 若真实存在另一原生竞争按钮且分差不足，仍必须拦截（不能因为跳了 wrapper 就放行真实歧义）
    emb_ambig = _StubSemanticEmbedding(
        {
            "立即结账": [1.0, 0.0, 0.0],
            "确认支付": [0.99, 0.14, 0.0],
            "马上付款": [0.98, 0.19, 0.0],
        }
    )
    rival_btn = _el("button", [("data-testid", "pay-alt")], "马上付款")
    scene_ambig = Scene(url="https://demo.local", native_elements=[wrapper_div, btn, rival_btn])
    strat_ambig = SemanticStrategy(
        embedding=emb_ambig,
        zero_shot_cfg=ZeroShotSemanticConfig(enabled=True, min_sim=0.80, min_margin=0.05),
        selector_validator=lambda _sel: True,
    )
    assert strat_ambig._zero_shot_semantic(scene_ambig, "#old-pay", "立即结账") is None

    # 决胜键测试：同为原生且同相似度，短文本 button 胜过空文本长 accessible_name 的 input
    btn_short = _el("button", [("data-testid", "short-btn")], "提交")
    inp_long = _el("input", [("data-testid", "long-input"), ("aria-label", "提交表单详细说明")], "")
    inp_long.accessible_name = "提交表单详细说明"
    emb_tie = _StubSemanticEmbedding({"提交": [1.0, 0.0], "提交表单详细说明": [1.0, 0.0]})
    strat_tie = SemanticStrategy(
        embedding=emb_tie,
        zero_shot_cfg=ZeroShotSemanticConfig(enabled=True, min_sim=0.80, min_margin=0.0),
        selector_validator=lambda _sel: True,
    )
    cand_tie = strat_tie._zero_shot_semantic(
        Scene(url="https://demo.local", native_elements=[inp_long, btn_short]),
        "#old",
        "提交",
    )
    assert cand_tie is not None and cand_tie.selector == '[data-testid="short-btn"]'


def test_p1_3_semantic_repair_degrades_safely_on_l3_and_l25_exceptions(caplog):
    """L3 与 L2.5 抛异常时记录 warning 并安全降级到 LLM 语义定位。"""
    dom = '<html><body><button data-testid="submit-btn" aria-label="登录按钮">登录</button></body></html>'
    scene = Scene(url="https://demo.local", dom_snapshot=dom)

    class _BoomKnowledge(KnowledgeStore):
        def find_semantic(self, *args, **kwargs):
            raise RuntimeError("sqlite corrupted")

    class _BoomEmbedding(EmbeddingClient):
        is_semantic = True
        embedding_version = "v2-boom"

        @property
        def dim(self) -> int:
            return 4

        def embed(self, _text: str) -> bytes:
            raise RuntimeError("onnx crash")

    reply = json.dumps({"selector": '[data-testid="submit-btn"]', "confidence": 0.88})
    strat = SemanticStrategy(
        client=FakeLLMClient([reply]),
        knowledge=_BoomKnowledge(),
        embedding=_BoomEmbedding(),
        page_fingerprint="pg1",
        element_context=ElementContext(text="登录按钮"),
    )
    with caplog.at_level(logging.WARNING, logger="selfheal.agent.strategies.semantic"):
        cand = strat.repair(scene, "#old", "登录按钮")
    assert cand is not None
    assert cand.selector == '[data-testid="submit-btn"]'
    assert cand.calibration_key == KEY_SEMANTIC_LLM
    assert any("L3 语义向量检索异常" in r.getMessage() for r in caplog.records)
    assert any("L2.5 零样本语义打分异常" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# P1-4：校准双通道联动修复
# ---------------------------------------------------------------------------


def test_p1_4_unrunnable_downstream_does_not_block_early_accept_and_diag_uses_raw_score():
    """不可运行下游已校准策略不抑制上游早接受；未校准候选按 raw_confidence 判 llm_diagnose_threshold。"""
    dom = '<html><body><button data-testid="submit-btn" aria-label="登录按钮">登录</button></body></html>'
    ctx = HealingContext(
        scene=Scene(url="https://demo.local", dom_snapshot=dom, screenshot=None),
        original_selector="#old-submit",
        description="登录按钮",
        dom_fingerprint="fp",
        page_fingerprint="pfp",
        element_context=ElementContext(text="登录按钮"),
    )
    cfg = Settings()
    cfg.healing.strategy_order = ["heuristic", "semantic", "visual"]
    cfg.healing.llm_diagnose_threshold = 0.75
    cfg.healing.calibration = CalibrationConfig(
        enabled=True,
        prob_threshold=0.65,
        prob_early_accept=0.85,
        uncalibrated_prob_cap=0.70,  # 故意低于 llm_diagnose_threshold(0.75)
        buckets={
            KEY_VISUAL: CalibrationBucketParams(
                method="identity", status="calibrated", sample_count=80
            ),
            KEY_SEMANTIC_LLM: CalibrationBucketParams(
                method="identity", status="calibrated", sample_count=80
            ),
            f"{KEY_SEMANTIC_L3}@v1-ngram-512-sem2": CalibrationBucketParams(
                method="identity", status="calibrated", sample_count=80
            ),
            f"{KEY_SEMANTIC_L25}@v1-ngram-512-sem2": CalibrationBucketParams(
                method="identity", status="calibrated", sample_count=80
            ),
        },
    )

    diag_calls = {"n": 0}

    class _SpyDiag:
        def diagnose(self, *_a, **_kw):
            diag_calls["n"] += 1
            return "covered"

    # 场景 1：llm_client=None、vision_client=None、use_knowledge=False → 下游全部不可运行
    # 上游 heuristic 未校准（raw=0.95 -> cap=0.70），必须早接受且不触发 LLMDiagnoser！
    fg = FixGenerator(
        cfg,
        KnowledgeStore(),
        HealingReporter(),
        Diagnoser(),
        _SpyDiag(),
        llm_client=None,
        vision_client=None,
        embedding=NgramEmbedding(dim=512),
        page=None,
        strategy_registry=dict(orch_mod._STRATEGY_REGISTRY),
    )
    proposal = fg.generate(ctx, use_knowledge=False)
    assert proposal.best is not None
    assert proposal.best.strategy == "heuristic"
    assert proposal.best.confidence == 0.70
    assert proposal.best.raw_confidence == 0.95
    assert diag_calls["n"] == 0, "未校准高原始分(0.95>=0.75)不应因封顶(0.70)白触发 LLMDiagnoser"

    # 场景 2：注入 llm_client 使下游 semantic_llm 可运行且已校准 → 抑制 heuristic 早接受并运行 semantic
    llm = FakeLLMClient(
        [json.dumps({"selector": '[data-testid="submit-btn"]', "confidence": 0.88})]
    )
    fg_runnable = FixGenerator(
        cfg,
        KnowledgeStore(),
        HealingReporter(),
        Diagnoser(),
        None,
        llm_client=llm,
        vision_client=None,
        embedding=None,
        page=None,
        strategy_registry=dict(orch_mod._STRATEGY_REGISTRY),
    )
    best, _ = fg_runnable._select_candidates(ctx, use_knowledge=False)
    assert llm.calls, "下游 semantic_llm 可运行且已校准时应抑制上游早接受"
    assert best is not None and best.strategy == "semantic" and best.is_calibrated is True


# ---------------------------------------------------------------------------
# P1-5：HeuristicStrategy._strong_contain 极性冲突守卫
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("val", "desc", "expected"),
    [
        # 极性冲突：必须拒绝强包含
        ("退出登录", "登录", False),
        ("登录", "退出登录", False),
        ("取消支付", "支付", False),
        ("删除订单", "订单", False),
        ("关闭订单", "订单", False),
        ("logout", "login", False),
        ("log out", "log", False),
        ("cancel pay", "pay", False),
        ("delete user", "user", False),
        ("remove item", "item", False),
        ("close modal", "modal", False),
        # 合法改述：必须保持强包含不降分
        ("登录按钮", "登录", True),
        ("登录", "登录按钮", True),
        ("提交订单", "提交", True),
        ("立即登录", "登录", True),
        ("关闭弹窗", "关闭", True),
        ("退出登录", "退出", True),
        ("取消订单", "取消", True),
        ("删除", "删除", True),
    ],
)
def test_p1_5_strong_contain_polarity_guard(val: str, desc: str, expected: bool):
    assert _strong_contain(val, desc) is expected


def test_p1_5_heuristic_does_not_click_logout_when_looking_for_login():
    dom = '<html><body><button id="logout-btn">退出登录</button></body></html>'
    cand = HeuristicStrategy().repair(
        Scene(url="https://demo.local", dom_snapshot=dom), "#login-old", "登录"
    )
    assert cand is None


# ---------------------------------------------------------------------------
# P1-6：selector_actionable 短超时防挂起 & ContextAssembler 复检优化
# ---------------------------------------------------------------------------


def test_p1_6_selector_actionable_uses_short_timeout_and_falls_back_on_typeerror():
    seen_timeouts: list[int | None] = []

    class _TimedLoc:
        def count(self):
            return 1

        @property
        def first(self):
            return self

        def is_visible(self):
            return True

        def is_enabled(self, *, timeout=None):
            seen_timeouts.append(timeout)
            return True

    class _NoArgLoc:
        def count(self):
            return 1

        @property
        def first(self):
            return self

        def is_visible(self):
            return True

        def is_enabled(self):
            return True

    page_timed = SimpleNamespace(locator=lambda _s, **_kw: _TimedLoc())
    assert selector_actionable(page_timed, "#ok") is True
    assert seen_timeouts == [500]

    page_legacy = SimpleNamespace(locator=lambda _s, **_kw: _NoArgLoc())
    assert selector_actionable(page_legacy, "#ok") is True


def test_p1_6_context_assembler_reuses_dom_fp_and_forwards_spec_and_frame_chain(monkeypatch):
    """当 compute_page_fingerprint / extract_element_context 支持新关键字参数时自动透传。"""
    seen_fp_kwargs: list[dict] = []
    seen_ext_kwargs: list[dict] = []

    def _fake_page_fp(url, dom=None, *, elements=None, dom_fp=None):
        seen_fp_kwargs.append({"dom_fp": dom_fp, "elements": elements})
        return compute_page_fingerprint(url, dom, elements=elements)

    def _fake_extract(
        page, dom_snapshot, selector, description=None, *, scope=None, spec=None, frame_chain=()
    ):
        seen_ext_kwargs.append({"spec": spec, "frame_chain": frame_chain, "scope": scope})
        return ElementContext(text="提交", tag_path="body>button", source="snapshot")

    monkeypatch.setattr(ctx_mod, "compute_page_fingerprint", _fake_page_fp)
    monkeypatch.setattr(ctx_mod, "extract_element_context", _fake_extract)

    assembler = ContextAssembler(None, Settings())
    assembler._collector = SimpleNamespace(
        capture=lambda frame_chain=(): Scene(
            url="https://demo.local",
            dom_snapshot='<button id="ok">提交</button>',
            frame_chain="frame:#f1" if frame_chain else "",
        )
    )
    spec = LocatorSpec.create("role", "button", options={"name": "提交"})
    hctx = assembler.assemble(
        spec.canonical_selector(),
        "提交",
        locator_spec=spec,
        frame_chain=("#f1",),
    )
    assert seen_fp_kwargs and seen_fp_kwargs[0]["dom_fp"] == (hctx.dom_fingerprint or "")
    assert seen_ext_kwargs and seen_ext_kwargs[0]["spec"] == spec
    assert seen_ext_kwargs[0]["frame_chain"] == ("#f1",)


# ---------------------------------------------------------------------------
# P1-7：末轮重试超时升级人工补齐 Before 截图与 Trace + 成功后清零防串图
# ---------------------------------------------------------------------------


def test_p1_7_final_round_retry_timeout_escalation_keeps_before_and_trace_and_clears_on_success(
    tmp_path: Path,
):
    png = _make_png()
    ev_dir = tmp_path / "evidence"
    trace_file = tmp_path / "inline-trace-round2.zip"
    trace_file.write_bytes(b"zip")

    settings = Settings(browser=BrowserConfig(evidence_screenshots=True, evidence_dir=str(ev_dir)))
    settings.llm.enabled = False
    settings.vision.enabled = False
    settings.embedding.enabled = False
    settings.knowledge.backend = "memory"

    reporter = HealingReporter()
    orch = SelfHealOrchestrator(None, settings, KnowledgeStore(), reporter)
    orch._assembler._collector = SimpleNamespace(
        capture=lambda **_kw: Scene(
            url="https://demo.local/login",
            dom_snapshot='<button data-testid="submit-btn">登录</button>',
            screenshot=png,
            trace_path=str(trace_file),
        ),
        detach=lambda: None,
    )

    # 1) 末轮 run() 产出候选（outcome.success=True），但引擎重试超时升级人工 → 必须补齐 Before 与 Trace
    out = orch.run("#old-submit", description="登录")
    assert out.success is True
    assert orch._last_failure_evidence is not None
    orch.discard_pending(out.attempt_id)
    orch.record_escalation("#old-submit", description="登录", round_no=2)

    esc = reporter.records[-1]
    assert esc.escalate is True and esc.root_cause == "rounds_exhausted"
    assert esc.before_image and Path(esc.before_image).exists()
    assert esc.trace_path and esc.trace_path.endswith("inline-trace-round2.zip")
    assert orch._last_failure_evidence is None

    # 2) 重试成功后 commit_pending 必须清零 _last_failure_evidence，防止后续无关升级串图
    out_ok = orch.run("#old-submit", description="登录")
    assert out_ok.success is True and orch._last_failure_evidence is not None
    orch.commit_pending(out_ok.attempt_id)
    assert orch._last_failure_evidence is None

    # 3) L1 复用成功后 confirm_reuse_success 同样清零 _last_failure_evidence
    out_l1 = orch.run("#old-submit", description="登录")
    assert out_l1.success is True and out_l1.reuse_id is not None
    assert orch._last_failure_evidence is not None
    orch.confirm_reuse_success(out_l1.reuse_id)
    assert orch._last_failure_evidence is None
    orch.close()


# ---------------------------------------------------------------------------
# P1-8：策略层静态重复定位器预过滤 + HeuristicStrategy 惰性唯一性校验
# ---------------------------------------------------------------------------


def test_p1_8_heuristic_lazy_uniqueness_and_static_duplicate_prefilter():
    """HeuristicStrategy 惰性跳过非唯一 top1 返回次优唯一候选；无 validator 时静态过滤重复选择器。"""
    dom = (
        "<html><body>"
        "<button>提交</button>"
        "<button>提交</button>"
        '<button data-testid="submit-order">提交订单</button>'
        "</body></html>"
    )
    scene = Scene(url="https://demo.local", dom_snapshot=dom)

    # 1) 有外部 validator：精确文本 'text="提交"' 得分最高但 count=2，惰性跳过后命中次优唯一候选
    validated: list[str] = []

    def _validator(sel: str) -> bool:
        validated.append(sel)
        return sel == '[data-testid="submit-order"]'

    strat = HeuristicStrategy(selector_validator=_validator)
    cand = strat.repair(scene, "#old", "提交")
    assert cand is not None
    assert cand.selector == '[data-testid="submit-order"]'
    assert validated == ['text="提交"', '[data-testid="submit-order"]']

    # 2) 无外部 validator：静态 count > 1 的 'text="提交"' 直接被预过滤，返回唯一候选
    cand_offline = HeuristicStrategy().repair(scene, "#old", "提交")
    assert cand_offline is not None
    assert cand_offline.selector == '[data-testid="submit-order"]'


def test_p1_8_semantic_and_visual_prefilter_static_duplicate_selectors():
    """无外部 validator 时 SemanticStrategy(LLM/L2.5) 与 VisualStrategy 剔除静态重复选择器。"""
    dom = (
        "<html><body>"
        "<button>删除</button>"
        "<button>删除</button>"
        '<button data-testid="remove-order">删除订单</button>'
        "</body></html>"
    )
    scene = Scene(url="https://demo.local", dom_snapshot=dom, screenshot=b"fake-png")

    # LLM prompt 中不应出现重复的 text="删除"，只保留唯一候选
    llm = FakeLLMClient(
        [json.dumps({"selector": '[data-testid="remove-order"]', "confidence": 0.9})]
    )
    cand_llm = SemanticStrategy(client=llm).repair(scene, "#old-del", "删除")
    assert cand_llm is not None and cand_llm.selector == '[data-testid="remove-order"]'
    assert 'text="删除"' not in llm.calls[0][-1].content

    # VLM prompt 中同样剔除静态重复的 text="删除"
    vlm = FakeVisionClient(
        [json.dumps({"selector": '[data-testid="remove-order"]', "confidence": 0.9})]
    )
    cand_vlm = VisualStrategy(client=vlm).repair(scene, "#old-del", "删除")
    assert cand_vlm is not None and cand_vlm.selector == '[data-testid="remove-order"]'
    assert 'text="删除"' not in vlm.calls[0][1]

    # L2.5 无外部 validator 时同样跳过静态重复选择器
    emb = _StubSemanticEmbedding({"删除": [1.0, 0.0], "删除订单": [0.98, 0.19]})
    cand_l25 = SemanticStrategy(
        embedding=emb,
        zero_shot_cfg=ZeroShotSemanticConfig(enabled=True, min_sim=0.80, min_margin=0.05),
    )._zero_shot_semantic(scene, "#old-del", "删除")
    assert cand_l25 is not None and cand_l25.selector == '[data-testid="remove-order"]'


# ---------------------------------------------------------------------------
# P2-2 & P2-3：小范围健壮性与卫生收口
# ---------------------------------------------------------------------------


def test_p2_counting_proxy_counts_failed_issued_requests_and_fix_gen_has_no_dead_bump_hit():
    """counting_proxy 对已发出的失败请求计入 stats，对 CircuitOpenError 不计数；FixGenerator 已删除 _bump_hit。"""

    class _FailClient:
        def chat(self, _messages, **_kw):
            raise RuntimeError("http 500")

    class _OpenClient:
        def chat(self, _messages, **_kw):
            raise CircuitOpenError("open")

    stats: dict[str, int] = {}
    with pytest.raises(RuntimeError, match="http 500"):
        counting_proxy(_FailClient(), "llm_calls", stats).chat([ChatMessage("user", "hi")])
    assert stats == {"llm_calls": 1}

    with pytest.raises(CircuitOpenError):
        counting_proxy(_OpenClient(), "llm_calls", stats).chat([ChatMessage("user", "hi")])
    assert stats == {"llm_calls": 1}

    assert not hasattr(FixGenerator, "_bump_hit")


def test_p2_reuse_refs_overflow_logs_warning_and_confidence_blocks_bool(caplog):
    """_reuse_refs 超上限淘汰记录 warning；confidence.py 移除 _SELF_REPORTED 且拦截 bool。"""
    assert not hasattr(conf_mod, "_SELF_REPORTED")
    cal_cfg = CalibrationConfig(enabled=True)
    assert apply_bucket_calibration(KEY_HEURISTIC, True, cal_cfg) == (0.0, False)
    assert apply_bucket_calibration(KEY_HEURISTIC, False, cal_cfg) == (0.0, False)

    handler = PersistenceHandler(Settings(), KnowledgeStore(), HealingReporter(), None, None)
    ctx = HealingContext(
        scene=Scene(url="https://demo.local"),
        original_selector="#old",
        description="提交",
        dom_fingerprint=None,
        page_fingerprint="pfp",
    )
    with caplog.at_level(logging.WARNING, logger="selfheal.agent.persistence"):
        for i in range(handler._REUSE_LIMIT + 2):
            handler._register_reuse(ctx, CaseRef("#old", f"#new-{i}"), "l1")
    assert len(handler._reuse_refs) == handler._REUSE_LIMIT
    assert any("复用追踪队列超过上限" in r.getMessage() for r in caplog.records)

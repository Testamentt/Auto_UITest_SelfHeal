# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""端到端测试：阶段 2 双口径（口径 A 冷库零样本 + 口径 B L3 二次漂移）在线 A/B 挑战集。

与既有确定性 10 场景（`tests/e2e/test_ab_scenarios.py`）完全隔离，零破坏旧基线。
每条口径 A 用例内置强制自检断言 `assert_heuristic_must_fail`；
每条口径 B 用例内置强制前置断言 `lookup_knowledge is None` 且 `page_fingerprint` 同桶。

运行方式（无 API Key 即可确定性执行）：
    python scripts/ab_compare.py \
      --scenario-file tests/e2e/test_ab_challenge_scenarios.py \
      --caliber cold \
      --out reports/ab-challenge-compare.md
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from selfheal.agent.context import selector_exists
from selfheal.agent.strategies.heuristic import HeuristicStrategy, _score, _tokenize
from selfheal.collect.collector import SceneCollector
from selfheal.config import ReplayConfig, Settings
from selfheal.dom import (
    compute_page_fingerprint,
    compute_repair_key,
    dom_fingerprint,
    interactive_candidates,
)
from selfheal.knowledge.schema import RepairCase
from selfheal.knowledge.store import KnowledgeStore
from selfheal.llm.base import ChatMessage, LLMClient, VisionClient
from selfheal.llm.embedding import NgramEmbedding
from selfheal.llm.replay import (
    ReplayLLMClient,
    ReplayStore,
    ReplayVisionClient,
    replay_scenario_scope,
)
from selfheal.plugin.healing_page import HealingPage

pytestmark = [pytest.mark.e2e, pytest.mark.healing, pytest.mark.ab]

BENCHMARK_HTML = Path(__file__).resolve().parent / "pages" / "benchmark_challenge_page.html"

ab_variants = pytest.mark.parametrize(
    "challenge_variant",
    [
        pytest.param(
            "disabled",
            marks=pytest.mark.xfail(
                strict=True, reason="无自愈：双口径挑战失效场景，需人工修复（disabled 变体）"
            ),
        ),
        "healing",
    ],
)


class _ChallengeStubLLM(LLMClient):
    def __init__(self, reply: str):
        self._reply = reply

    def chat(self, messages: list[ChatMessage], **kwargs) -> str:
        return self._reply


class _ChallengeStubVision(VisionClient):
    def __init__(self, reply: str):
        self._reply = reply

    def analyze_image(self, image: bytes, prompt: str, **kwargs) -> str:
        return self._reply


def assert_heuristic_must_fail(
    page,
    original_selector: str,
    description: str,
    *,
    l2_threshold: float = 0.6,
    allow_multi_match_reject: bool = False,
) -> None:
    """口径 A 强制自检：确保场景不会意外被确定性 L2 启发式短路命中。"""
    collector = SceneCollector(page)
    try:
        scene = collector.capture()
    finally:
        collector.close()
    candidates = interactive_candidates(scene)
    if allow_multi_match_reject:
        cand = HeuristicStrategy().repair(scene, original_selector, description)
        assert (
            cand is None
            or cand.confidence < l2_threshold
            or not selector_exists(page, cand.selector)
        ), f"多同类列表场景意外通过 L2 唯一性校验：{cand}"
        return
    tokens = _tokenize(original_selector) | _tokenize(description)
    scores = [_score(el, tokens, description) for el in candidates]
    assert not scores or max(scores) < l2_threshold, (
        f"启发式必败自检失败（{description!r}）：max_l2_score={max(scores):.3f} >= {l2_threshold}"
    )


def _make_challenge_page(context, raw_page, settings: Settings, *, enabled: bool, knowledge=None):
    from tests.conftest import _session_reporters

    kb = knowledge if knowledge is not None else KnowledgeStore()
    hp = HealingPage(raw_page, settings, knowledge=kb, enabled_override=enabled)
    if not enabled:
        hp.set_default_timeout(800)
    _session_reporters.append(hp.reporter)
    return hp


@ab_variants
def test_ab_c1_synonym_checkout_llm(context, tmp_path, challenge_variant):
    """口径 A1-a：同义文案改版（立即结账 → 确认支付），L2 必败，经 L3 LLM 录放自愈。"""
    raw = context.new_page()
    try:
        raw.goto(BENCHMARK_HTML.resolve().as_uri(), wait_until="domcontentloaded")
        assert_heuristic_must_fail(raw, "#old-pay-trigger", "立即结账")

        settings = Settings()
        settings.llm.enabled = True
        settings.vision.enabled = False
        settings.replay = ReplayConfig(mode="record", cache_dir=str(tmp_path), key_mode="scenario")

        hp = _make_challenge_page(context, raw, settings, enabled=(challenge_variant == "healing"))
        try:
            if hp.healing_enabled:
                rec_llm = ReplayLLMClient(
                    _ChallengeStubLLM(
                        '{"selector": "[data-testid=\\"act-alpha-9\\"]", "confidence": 0.91}'
                    ),
                    mode="record",
                    store=ReplayStore(tmp_path),
                    provider=settings.llm.provider,
                    model=settings.llm.model,
                    key_mode="scenario",
                )
                hp._orchestrator._fix_gen._llm_client = rec_llm
            with replay_scenario_scope("ab_c1_synonym_checkout"):
                hp.locator("#old-pay-trigger", description="立即结账").click()
            assert raw.locator("#result").inner_text() == "a1a-paid"
        finally:
            hp.close()
    finally:
        raw.close()


@ab_variants
def test_ab_c2_icon_only_visual(context, tmp_path, challenge_variant):
    """口径 A2：无文案纯图标按钮（F1 覆写 visual 策略阈值 0.35 测 L4 录放自愈闭环）。"""
    raw = context.new_page()
    try:
        raw.goto(BENCHMARK_HTML.resolve().as_uri(), wait_until="domcontentloaded")
        assert_heuristic_must_fail(raw, "#old-settings-icon", "齿轮设置图标")

        settings = Settings()
        settings.llm.enabled = False
        settings.vision.enabled = True
        settings.healing.strategy_thresholds = {"visual": 0.35}
        settings.replay = ReplayConfig(mode="record", cache_dir=str(tmp_path), key_mode="scenario")

        hp = _make_challenge_page(context, raw, settings, enabled=(challenge_variant == "healing"))
        try:
            if hp.healing_enabled:
                rec_vlm = ReplayVisionClient(
                    _ChallengeStubVision(
                        '{"selector": "[data-testid=\\"ico-01\\"]", "confidence": 0.95}'
                    ),
                    mode="record",
                    store=ReplayStore(tmp_path),
                    provider=settings.vision.provider,
                    model=settings.vision.model,
                    key_mode="scenario",
                )
                hp._orchestrator._fix_gen._vision_client = rec_vlm
            with replay_scenario_scope("ab_c2_icon_only_visual"):
                hp.locator("#old-settings-icon", description="齿轮设置图标").click()
            assert raw.locator("#result").inner_text() == "a2-settings"
        finally:
            hp.close()
    finally:
        raw.close()


@ab_variants
def test_ab_c3_repeated_list_chained_role(context, challenge_variant):
    """口径 A3：多同类按钮列表项链式定位（扁平 L2 必因多命中淘汰，需卡片根 + 语义链）。"""
    raw = context.new_page()
    try:
        raw.goto(BENCHMARK_HTML.resolve().as_uri(), wait_until="domcontentloaded")
        assert_heuristic_must_fail(raw, "#old-order-b-del", "删除", allow_multi_match_reject=True)
        # 模拟卡片 B 容器选择器改名（旧 .order-card-old 失效），需修根后重放 .nth(1).get_by_role("button", name="删除")
        raw.evaluate(
            """() => {
                document.querySelector('[data-order="B"]').setAttribute('data-testid', 'order-card-b');
            }"""
        )

        settings = Settings()
        settings.llm.enabled = False
        settings.vision.enabled = False
        hp = _make_challenge_page(context, raw, settings, enabled=(challenge_variant == "healing"))
        try:
            hp.locator('[data-testid="order-card-b-old"]', description="订单 B").get_by_role(
                "button", name="删除"
            ).click()
            assert raw.locator("#result").inner_text() == "a3-deleted-B"
        finally:
            hp.close()
    finally:
        raw.close()


@ab_variants
def test_ab_c4_l3_drift_same_text(context, challenge_variant):
    """口径 B1：外包容器导致 L1 精确键失效（前置硬断言 L1 miss 且同桶），经 L3-local 向量召回。"""
    raw = context.new_page()
    try:
        raw.goto(BENCHMARK_HTML.resolve().as_uri(), wait_until="domcontentloaded")
        dom_before = raw.content()
        url = raw.url
        page_fp_before = compute_page_fingerprint(url, dom_before)

        # 运行时外包容器，破坏旧 tag_path 但保持 page_fingerprint 不变
        raw.evaluate(
            """() => {
                const el = document.querySelector('[data-testid="order-confirm-v2"]');
                const wrap = document.createElement('div');
                wrap.className = 'v2-card-wrap';
                el.parentNode.insertBefore(wrap, el);
                wrap.appendChild(el);
            }"""
        )
        assert compute_page_fingerprint(url, raw.content()) == page_fp_before

        emb = NgramEmbedding(dim=512)
        kb = KnowledgeStore()
        kb.add_repair(
            RepairCase(
                original_selector="#order-submit-v1",
                new_selector='[data-testid="order-confirm-v2"]',
                strategy="heuristic",
                confidence=0.92,
                page_url=url,
                dom_fingerprint=dom_fingerprint(dom_before),
                page_fingerprint=page_fp_before,
                repair_key=compute_repair_key(
                    page_fp_before, "html>body>section>button:nth-of-type(1)"
                ),
                semantic_text="提交订单",
                embedding=emb.embed("提交订单"),
                embedding_version=emb.embedding_version,
                is_verified=True,
                created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            )
        )

        settings = Settings()
        settings.llm.enabled = False
        settings.vision.enabled = False
        settings.healing.strategy_order = ["semantic"]  # 隔离验证 L3-local 路径

        hp = _make_challenge_page(
            context, raw, settings, enabled=(challenge_variant == "healing"), knowledge=kb
        )
        try:
            if hp.healing_enabled:
                ctx = hp._orchestrator._assembler.assemble("#order-submit-v2-broken", "提交订单")
                assert ctx.page_fingerprint == page_fp_before
                assert hp._orchestrator._fix_gen.lookup_knowledge(ctx) is None
            hp.locator("#order-submit-v2-broken", description="提交订单").click()
            assert raw.locator("#result").inner_text() == "b-order-submitted"
        finally:
            hp.close()
    finally:
        raw.close()

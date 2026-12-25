# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""端到端测试：票多星真实 SUT 上的阶段 2 双口径挑战（独立于既有 4 场景基线，-m booking）。

与 `tests/e2e/test_ab_booking_scenarios.py`（4 个确定性启发式基线场景）完全隔离，
不改变旧 4/4 基线收集数；票多星本地服务未启动时自动 skip。

覆盖两类真实页挑战：
- 口径 A（`bc1_shop_synonym_search`）：把商城搜索按钮 `data-testid` 改名后用同义描述「查询」
  （与页面按钮文本「搜索」零字面重叠 → L2 必败），经现场 `tmp_path` record→replay 走 L3 LLM；
- 口径 B（`bc2_shop_search_l3_drift`）：把搜索按钮外包新 div 使 L1 精确键失效（前置硬断言
  L1 miss 且 `page_fingerprint` 同桶），由 L3 本地向量召回。
"""

from __future__ import annotations

import urllib.request
from datetime import datetime, timezone

import pytest

from selfheal.agent.strategies.heuristic import _score, _tokenize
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
from selfheal.llm.base import ChatMessage, LLMClient
from selfheal.llm.embedding import NgramEmbedding
from selfheal.llm.replay import ReplayLLMClient, ReplayStore, replay_scenario_scope
from selfheal.plugin.healing_page import HealingPage
from tests.conftest import _session_reporters
from tests.e2e.pages.booking.shop_page import BookingShopPage

pytestmark = [pytest.mark.e2e, pytest.mark.healing, pytest.mark.booking, pytest.mark.ab]

_SHOP_INPUT = '[data-testid="shop-search-input"]'
_SHOP_SUBMIT = '[data-testid="shop-search-submit"]'

ab_variants = pytest.mark.parametrize(
    "booking_challenge_variant",
    [
        pytest.param(
            "disabled",
            marks=pytest.mark.xfail(
                strict=True, reason="无自愈：真实页挑战失效场景，需人工修复（disabled 变体）"
            ),
        ),
        "healing",
    ],
)


class _BookingStubLLM(LLMClient):
    def __init__(self, reply: str):
        self._reply = reply

    def chat(self, messages: list[ChatMessage], **kwargs) -> str:
        return self._reply


def _ensure_sut(base_url: str) -> None:
    try:
        urllib.request.urlopen(base_url, timeout=3)
    except Exception as exc:  # noqa: BLE001 - 环境未启动一律 skip
        pytest.skip(f"票多星未启动（{base_url}）：{exc}")


@ab_variants
def test_ab_bc1_shop_synonym_search(context, settings, tmp_path, booking_challenge_variant):
    """票多星口径 A：商城搜索按钮 testid 改版 + 同义描述「查询」（L2 必败，L3 LLM 录放自愈）。"""
    _ensure_sut(settings.sut.base_url)
    raw = context.new_page()
    try:
        s = Settings()
        s.sut = settings.sut
        s.llm.enabled = True
        s.vision.enabled = False
        s.replay = ReplayConfig(mode="record", cache_dir=str(tmp_path), key_mode="scenario")
        hp = HealingPage(
            raw,
            s,
            knowledge=KnowledgeStore(),
            enabled_override=(booking_challenge_variant == "healing"),
        )
        if hp.healing_enabled:
            _session_reporters.append(hp.reporter)
        if not hp.healing_enabled:
            hp.set_default_timeout(800)
        try:
            BookingShopPage(hp, s.sut.base_url).open_shop()
            raw.evaluate(
                """(sel) => {
                    const el = document.querySelector(sel);
                    if (el) el.setAttribute('data-testid', 'shop-act-q9');
                }""",
                _SHOP_SUBMIT,
            )
            collector = SceneCollector(raw)
            try:
                scene = collector.capture()
            finally:
                collector.close()
            tokens = _tokenize("#old-find-btn") | _tokenize("查询")
            scores = [_score(el, tokens, "查询") for el in interactive_candidates(scene)]
            assert not scores or max(scores) < 0.6

            if hp.healing_enabled:
                hp._orchestrator._fix_gen._llm_client = ReplayLLMClient(
                    _BookingStubLLM(
                        '{"selector": "[data-testid=\\"shop-act-q9\\"]", "confidence": 0.90}'
                    ),
                    mode="record",
                    store=ReplayStore(tmp_path),
                    provider=s.llm.provider,
                    model=s.llm.model,
                    key_mode="scenario",
                )
            with replay_scenario_scope("booking_bc1_synonym_search"):
                hp.locator("#old-find-btn", description="查询").click()
            assert hp.locator(_SHOP_INPUT).is_visible()
        finally:
            hp.close()
    finally:
        raw.close()


@ab_variants
def test_ab_bc2_shop_search_l3_drift(context, settings, booking_challenge_variant):
    """票多星口径 B：搜索按钮外包新容器（前置硬断言 L1 miss 且同桶），由 L3 本地向量召回。"""
    _ensure_sut(settings.sut.base_url)
    raw = context.new_page()
    try:
        s = Settings()
        s.sut = settings.sut
        s.llm.enabled = False
        s.vision.enabled = False
        s.healing.strategy_order = ["semantic"]

        BookingShopPage(raw, s.sut.base_url).open_shop()
        dom_before = raw.content()
        url = raw.url
        page_fp_before = compute_page_fingerprint(url, dom_before)
        raw.evaluate(
            """(sel) => {
                const el = document.querySelector(sel);
                if (!el) return;
                const wrap = document.createElement('div');
                wrap.setAttribute('data-drift-wrap', '1');
                el.parentNode.insertBefore(wrap, el);
                wrap.appendChild(el);
            }""",
            _SHOP_SUBMIT,
        )
        assert compute_page_fingerprint(url, raw.content()) == page_fp_before

        emb = NgramEmbedding(dim=512)
        kb = KnowledgeStore()
        kb.add_repair(
            RepairCase(
                original_selector="#shop-search-v1",
                new_selector=_SHOP_SUBMIT,
                strategy="heuristic",
                confidence=0.92,
                page_url=url,
                dom_fingerprint=dom_fingerprint(dom_before),
                page_fingerprint=page_fp_before,
                repair_key=compute_repair_key(
                    page_fp_before, "html>body>form>button:nth-of-type(1)"
                ),
                semantic_text="搜索",
                embedding=emb.embed("搜索"),
                embedding_version=emb.embedding_version,
                is_verified=True,
                created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            )
        )

        hp = HealingPage(
            raw, s, knowledge=kb, enabled_override=(booking_challenge_variant == "healing")
        )
        if hp.healing_enabled:
            _session_reporters.append(hp.reporter)
        if not hp.healing_enabled:
            hp.set_default_timeout(800)
        try:
            if hp.healing_enabled:
                ctx = hp._orchestrator._assembler.assemble("#shop-search-v2-broken", "搜索")
                assert ctx.page_fingerprint == page_fp_before
                assert hp._orchestrator._fix_gen.lookup_knowledge(ctx) is None
            hp.locator("#shop-search-v2-broken", description="搜索").click()
            assert hp.locator(_SHOP_INPUT).is_visible()
        finally:
            hp.close()
    finally:
        raw.close()

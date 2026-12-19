# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""端到端测试：阶段 2 在线/离线相关性锚点、L2 必败自检、录放缓存离线回放与口径 B 闭环。

常规 E2E（`-m "e2e and not booking and not live and not ab"`）直接覆盖，零外部网络与零 API Key 依赖：
1. **非同义反复锚点校验**：拿仓库静态归档 `tests/fixtures/eval/snapshots/*.json` 与实时 Chromium
   页面运行 `HeuristicStrategy` 逐条对比得分，断言 `max_abs_diff <= 1e-6` 且预测选择器一致；
2. **口径 A 实页 L2 必败自检**（A1-a / A1-b / A2 零分，A3 多命中被唯一性淘汰）；
3. **动画冻结与截图 `mask` 脱敏降级**（验证 `#__selfheal_freeze_style__` 注入及非法 mask 降级）；
4. **零 API Key 离线录放闭环**：用注入 mock client 现场 `record` 到 `tmp_path`，再在无密钥
   `mode="replay"` 下完成 A1-a（L3 LLM）与 A2（F1 双阈值观测：默认 0.6 拒收 vs `visual: 0.35` 通过）；
5. **口径 B（B1 召回 + B3 负样本零误愈）**：前置硬断言 `lookup_knowledge is None` 且同桶。
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import offline_eval  # noqa: E402

from selfheal.agent.context import ContextAssembler, selector_exists  # noqa: E402
from selfheal.agent.orchestrator import SelfHealOrchestrator  # noqa: E402
from selfheal.agent.strategies.heuristic import (  # noqa: E402
    HeuristicStrategy,
    _score,
    _tokenize,
)
from selfheal.collect.collector import Scene, SceneCollector  # noqa: E402
from selfheal.config import ReplayConfig, Settings  # noqa: E402
from selfheal.dom import (  # noqa: E402
    ElementContext,
    compute_page_fingerprint,
    compute_repair_key,
    deserialize_elements,
    dom_fingerprint,
    interactive_candidates,
)
from selfheal.engine.healing_locator import HealingFailedError  # noqa: E402
from selfheal.knowledge.schema import RepairCase  # noqa: E402
from selfheal.knowledge.store import KnowledgeStore  # noqa: E402
from selfheal.llm.base import ChatMessage, LLMClient, VisionClient  # noqa: E402
from selfheal.llm.embedding import NgramEmbedding  # noqa: E402
from selfheal.llm.replay import (  # noqa: E402
    ReplayLLMClient,
    ReplayStore,
    ReplayVisionClient,
    replay_scenario_scope,
)
from selfheal.plugin.healing_page import HealingPage  # noqa: E402

pytestmark = [pytest.mark.e2e, pytest.mark.healing]

PAGES_DIR = ROOT / "tests" / "e2e" / "pages"
BENCHMARK_HTML = PAGES_DIR / "benchmark_challenge_page.html"

_ANCHOR_CASES: tuple[tuple[str, str, str, str], ...] = (
    ("demo_page_v1", "demo_page.html", "#submit-btn-old", "登录按钮"),
    ("demo_page_v1", "demo_page.html", "#user-field-old", "用户名"),
    ("demo_page_v1", "demo_page.html", ".btn-a1b2c3", "哈希按钮"),
    ("demo_page_v1", "demo_page.html", "#inner-btn-old", "面板按钮"),
    ("stage1_semantic_v1", "stage1_semantic_page.html", "#phone-old", "联系手机"),
    ("stage1_semantic_v1", "stage1_semantic_page.html", "#city-old", "所在城市"),
    ("benchmark_challenge_v1", "benchmark_challenge_page.html", "#old-pay-trigger", "立即结账"),
    (
        "benchmark_challenge_v1",
        "benchmark_challenge_page.html",
        "#old-settings-icon",
        "齿轮设置图标",
    ),
)


class _MockLLM(LLMClient):
    def __init__(self, reply: str):
        self._reply = reply
        self.calls = 0

    def chat(self, messages: list[ChatMessage], **kwargs) -> str:
        self.calls += 1
        return self._reply


class _MockVision(VisionClient):
    def __init__(self, reply: str):
        self._reply = reply
        self.calls = 0

    def analyze_image(self, image: bytes, prompt: str, **kwargs) -> str:
        self.calls += 1
        return self._reply


def test_online_vs_archived_snapshot_correlation_anchor(context):
    """拿仓库静态归档 snapshots/*.json 与实时 Chromium 页面同场景对比，断言 max_abs_diff <= 1e-6。"""
    snapshots = offline_eval.load_snapshots(offline_eval.DEFAULT_SNAPSHOTS_DIR)
    heuristic = HeuristicStrategy()
    page = context.new_page()
    diffs: list[float] = []
    try:
        for snap_id, html_name, orig_sel, desc in _ANCHOR_CASES:
            page.goto((PAGES_DIR / html_name).resolve().as_uri(), wait_until="domcontentloaded")
            collector = SceneCollector(page)
            try:
                live_scene = collector.capture()
            finally:
                collector.close()
            live_cand = heuristic.repair(live_scene, orig_sel, desc)
            live_score = live_cand.confidence if live_cand is not None else 0.0
            live_sel = live_cand.selector if live_cand is not None else None

            archived_elements = deserialize_elements(snapshots[snap_id]["elements"])
            off_scene = Scene(url=snapshots[snap_id]["url"], native_elements=archived_elements)
            off_cand = heuristic.repair(off_scene, orig_sel, desc)
            off_score = off_cand.confidence if off_cand is not None else 0.0
            off_sel = off_cand.selector if off_cand is not None else None

            assert live_sel == off_sel, f"{snap_id}/{desc}: live={live_sel} vs offline={off_sel}"
            diffs.append(abs(live_score - off_score))
        assert max(diffs) <= 1e-6, f"在线与归档快照得分漂移：{diffs}"
    finally:
        page.close()


def test_benchmark_challenge_page_l2_must_fail_and_freeze_mask(context, caplog):
    """挑战页实页通过口径 A 全部 L2 必败自检，并验证动画冻结与 mask 降级。"""
    page = context.new_page()
    try:
        page.goto(BENCHMARK_HTML.resolve().as_uri(), wait_until="domcontentloaded")
        collector = SceneCollector(
            page,
            screenshot_mask_selectors=["input[type='password']"],
            freeze_animations=True,
        )
        try:
            scene = collector.capture()
        finally:
            collector.close()

        assert scene.screenshot and len(scene.screenshot) > 100
        # 动画冻结样式已幂等注入
        assert page.evaluate("() => Boolean(document.getElementById('__selfheal_freeze_style__'))")

        candidates = interactive_candidates(scene)
        l2_threshold = 0.6
        for orig_sel, desc in (
            ("#old-pay-trigger", "立即结账"),
            ("#old-export-trigger", "导出明细"),
            ("#old-settings-icon", "齿轮设置图标"),
        ):
            tokens = _tokenize(orig_sel) | _tokenize(desc)
            scores = [_score(el, tokens, desc) for el in candidates]
            assert not scores or max(scores) < l2_threshold, (
                f"口径 A 场景意外被 L2 命中：{desc} max_score={max(scores)}"
            )

        # 口径 A3：扁平启发式给出 text="删除"，但页内有 3 个同名按钮，被唯一性底线淘汰
        a3_cand = HeuristicStrategy().repair(scene, "#old-order-b-del", "删除")
        assert a3_cand is not None
        assert selector_exists(page, a3_cand.selector) is False

        # 非法 mask 选择器触发 try/except 降级（记 warning 且返回完整截图）
        bad_collector = SceneCollector(
            page, screenshot_mask_selectors=[":::invalid_css_selector:::"]
        )
        try:
            with caplog.at_level(logging.WARNING, logger="selfheal.collect.collector"):
                fallback_scene = bad_collector.capture()
        finally:
            bad_collector.close()
        assert fallback_scene.screenshot and len(fallback_scene.screenshot) > 100
        assert any("mask 遮罩失败" in r.message for r in caplog.records)
    finally:
        page.close()


def test_l3_llm_and_l4_visual_record_then_offline_replay_e2e(context, monkeypatch, tmp_path):
    """用注入 mock client 现场 record 到 tmp_path，再在零 API Key 下 offline replay 跑通 A1-a 与 A2（含 F1 双阈值）。"""
    for env_key in ("OPENAI_API_KEY", "DASHSCOPE_API_KEY", "COMMANDCODE_API_KEY"):
        monkeypatch.delenv(env_key, raising=False)

    store = ReplayStore(tmp_path)

    # ---------- 1) 口径 A1-a：同义文案（立即结账 → 确认支付），L3 LLM 现场 record → 零密钥 replay ----------
    page1 = context.new_page()
    try:
        page1.goto(BENCHMARK_HTML.resolve().as_uri(), wait_until="domcontentloaded")
        s_rec = Settings()
        s_rec.llm.enabled = True
        s_rec.vision.enabled = False
        s_rec.replay = ReplayConfig(mode="record", cache_dir=str(tmp_path), key_mode="scenario")
        kb1 = KnowledgeStore()
        hp1 = HealingPage(page1, s_rec, knowledge=kb1)
        try:
            stub_llm = _MockLLM(
                '{"selector": "[data-testid=\\"act-alpha-9\\"]", "confidence": 0.91}'
            )
            rec_llm = ReplayLLMClient(
                stub_llm,
                mode="record",
                store=store,
                provider=s_rec.llm.provider,
                model=s_rec.llm.model,
                key_mode="scenario",
            )
            hp1._orchestrator._fix_gen._llm_client = rec_llm
            with replay_scenario_scope("e2e_a1a_synonym_checkout"):
                hp1.locator("#old-pay-trigger", description="立即结账").click()
            assert page1.locator("#result").inner_text() == "a1a-paid"
            assert stub_llm.calls == 1
        finally:
            hp1.close()
    finally:
        page1.close()

    # 零 API Key 离线 replay 验证（真实通过 factory 装配 ReplayLLMClient(inner=None)）
    page2 = context.new_page()
    try:
        page2.goto(BENCHMARK_HTML.resolve().as_uri(), wait_until="domcontentloaded")
        s_rep = Settings()
        s_rep.llm.enabled = True
        s_rep.vision.enabled = False
        s_rep.replay = ReplayConfig(mode="replay", cache_dir=str(tmp_path), key_mode="scenario")
        hp2 = HealingPage(page2, s_rep, knowledge=KnowledgeStore())
        try:
            with replay_scenario_scope("e2e_a1a_synonym_checkout"):
                hp2.locator("#old-pay-trigger", description="立即结账").click()
            assert page2.locator("#result").inner_text() == "a1a-paid"
            assert any(r.strategy == "semantic" and r.success for r in hp2.reporter.records)
        finally:
            hp2.close()
    finally:
        page2.close()

    # ---------- 1b) 口径 A1-b：长尾组外同义文案（导出明细 → 下载表格），如实暴露 _description_has_basis 拦截 ----------
    page1b = context.new_page()
    try:
        page1b.goto(BENCHMARK_HTML.resolve().as_uri(), wait_until="domcontentloaded")
        s_a1b = Settings()
        s_a1b.llm.enabled = True
        s_a1b.vision.enabled = False
        hp1b = HealingPage(page1b, s_a1b, knowledge=KnowledgeStore())
        try:
            stub_a1b = _MockLLM(
                '{"selector": "[data-testid=\\"act-beta-7\\"]", "confidence": 0.92}'
            )
            hp1b._orchestrator._fix_gen._llm_client = stub_a1b
            with pytest.raises(HealingFailedError):
                hp1b.locator("#old-export-trigger", description="导出明细").click()
            # 闸门在调用 LLM 之前即拦截（0 次外呼），留待阶段 3 L2.5 fastembed 对比
            assert stub_a1b.calls == 0
        finally:
            hp1b.close()
    finally:
        page1b.close()

    # ---------- 2) 口径 A2：纯图标按钮 F1 双阈值观测（默认 0.6 拒收 vs visual: 0.35 录放闭环通过） ----------
    page3 = context.new_page()
    try:
        page3.goto(BENCHMARK_HTML.resolve().as_uri(), wait_until="domcontentloaded")
        # 2a) 先录制 mock VLM（在默认阈值 0.6 下，0.95 * 0.4 = 0.38 < 0.6 → 如实暴露拒收）
        s_v_def = Settings()
        s_v_def.llm.enabled = False
        s_v_def.vision.enabled = True
        s_v_def.replay = ReplayConfig(mode="record", cache_dir=str(tmp_path), key_mode="scenario")
        hp_def = HealingPage(page3, s_v_def, knowledge=KnowledgeStore())
        try:
            stub_vlm = _MockVision('{"selector": "[data-testid=\\"ico-01\\"]", "confidence": 0.95}')
            rec_vlm = ReplayVisionClient(
                stub_vlm,
                mode="record",
                store=store,
                provider=s_v_def.vision.provider,
                model=s_v_def.vision.model,
                key_mode="scenario",
            )
            hp_def._orchestrator._fix_gen._vision_client = rec_vlm
            with (
                replay_scenario_scope("e2e_a2_icon_settings"),
                pytest.raises(HealingFailedError),
            ):
                hp_def.locator("#old-settings-icon", description="齿轮设置图标").click()
            assert stub_vlm.calls == 1
        finally:
            hp_def.close()

        # 2b) 覆写 strategy_thresholds={"visual": 0.35}，零 API Key 从同一缓存离线 replay 成功点击
        s_v_rep = Settings()
        s_v_rep.llm.enabled = False
        s_v_rep.vision.enabled = True
        s_v_rep.healing.strategy_thresholds = {"visual": 0.35}
        s_v_rep.replay = ReplayConfig(mode="replay", cache_dir=str(tmp_path), key_mode="scenario")
        hp_rep = HealingPage(page3, s_v_rep, knowledge=KnowledgeStore())
        try:
            with replay_scenario_scope("e2e_a2_icon_settings"):
                hp_rep.locator("#old-settings-icon", description="齿轮设置图标").click()
            assert page3.locator("#result").inner_text() == "a2-settings"
            assert any(r.strategy == "visual" and r.success for r in hp_rep.reporter.records)
        finally:
            hp_rep.close()
    finally:
        page3.close()


def test_caliber_b_l3_drift_recall_and_distractor_zero_false_heal(context):
    """口径 B 实页闭环：外包容器强制 L1 miss 且同桶，验证 B1 L3 召回与 B3 负样本零误愈。"""
    page = context.new_page()
    try:
        page.goto(BENCHMARK_HTML.resolve().as_uri(), wait_until="domcontentloaded")
        dom_before = page.content()
        url = page.url
        page_fp_before = compute_page_fingerprint(url, dom_before)
        old_tag_path = page.evaluate(
            """() => {
                const el = document.querySelector('[data-testid="order-confirm-v2"]');
                const path = [];
                let node = el;
                while (node && node.tagName && path.length < 8) {
                    const tag = node.tagName.toLowerCase();
                    let idx = 1, sib = node.previousElementSibling;
                    while (sib) { if (sib.tagName && sib.tagName.toLowerCase() === tag) idx++; sib = sib.previousElementSibling; }
                    path.unshift(`${tag}:nth-of-type(${idx})`);
                    node = node.parentElement;
                }
                return path.join('>');
            }"""
        )

        # 运行时给提交订单按钮外包一层 .v2-card-wrap → tag_path 变（L1 必 miss），但交互元素集合不变（page_fingerprint 同桶）
        page.evaluate(
            """() => {
                const el = document.querySelector('[data-testid="order-confirm-v2"]');
                const wrap = document.createElement('div');
                wrap.className = 'v2-card-wrap';
                el.parentNode.insertBefore(wrap, el);
                wrap.appendChild(el);
            }"""
        )
        new_tag_path = page.evaluate(
            """() => {
                const el = document.querySelector('[data-testid="order-confirm-v2"]');
                const path = [];
                let node = el;
                while (node && node.tagName && path.length < 8) {
                    const tag = node.tagName.toLowerCase();
                    let idx = 1, sib = node.previousElementSibling;
                    while (sib) { if (sib.tagName && sib.tagName.toLowerCase() === tag) idx++; sib = sib.previousElementSibling; }
                    path.unshift(`${tag}:nth-of-type(${idx})`);
                    node = node.parentElement;
                }
                return path.join('>');
            }"""
        )
        assert new_tag_path != old_tag_path

        emb = NgramEmbedding(dim=512)
        kb = KnowledgeStore()
        seeded = RepairCase(
            original_selector="#order-submit-v1",
            new_selector='[data-testid="order-confirm-v2"]',
            strategy="heuristic",
            confidence=0.92,
            page_url=url,
            dom_fingerprint=dom_fingerprint(dom_before),
            page_fingerprint=page_fp_before,
            repair_key=compute_repair_key(page_fp_before, old_tag_path),
            semantic_text="提交订单",
            embedding=emb.embed("提交订单"),
            embedding_version=emb.embedding_version,
            is_verified=True,
            created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        kb.add_repair(seeded)

        settings = Settings()
        settings.llm.enabled = False
        settings.vision.enabled = False
        settings.healing.strategy_order = ["semantic"]  # 隔离验证 L3-local，不让 L2 截胡

        orch = SelfHealOrchestrator(page, settings, knowledge=kb)
        try:
            # 1) 口径 B1：显式硬断言 L1 lookup is None 且 page_fingerprint 同桶
            assembler = ContextAssembler(page, settings)
            try:
                ctx = assembler.assemble("#order-submit-v2-broken", "提交订单")
            finally:
                assembler.close()
            assert ctx.page_fingerprint == seeded.page_fingerprint
            b1_ctx = ctx.__class__(
                **{
                    **ctx.__dict__,
                    "element_context": ElementContext(
                        text="提交订单", tag_path=new_tag_path, source="live"
                    ),
                }
            )
            assert orch._fix_gen.lookup_knowledge(b1_ctx) is None
            proposal = orch._fix_gen.generate(b1_ctx, use_knowledge=True)
            assert proposal.cached_outcome is None
            assert proposal.best is not None
            assert proposal.best.selector == '[data-testid="order-confirm-v2"]'
            assert proposal.best.strategy == "semantic"

            # 2) 口径 B2：结构漂移 + 同义改版（「确认下单」vs 库内「提交订单」）→ L1 miss 且 ngram 不自动采纳
            b2_ctx = ctx.__class__(
                **{
                    **ctx.__dict__,
                    "original_selector": "#order-submit-v2-syn",
                    "description": "确认下单",
                    "element_context": ElementContext(
                        text="确认下单", tag_path=new_tag_path, source="live"
                    ),
                }
            )
            assert orch._fix_gen.lookup_knowledge(b2_ctx) is None
            proposal_b2 = orch._fix_gen.generate(b2_ctx, use_knowledge=True)
            assert proposal_b2.cached_outcome is None
            assert proposal_b2.best is None

            # 3) 口径 B3：同页干扰负样本「取消订单」→ L1 miss 且 L3 绝不误采纳提交订单按钮
            b3_ctx = ctx.__class__(
                **{
                    **ctx.__dict__,
                    "original_selector": "#cancel-order-old",
                    "description": "取消订单",
                    "element_context": ElementContext(
                        text="取消订单",
                        tag_path="html>body>section>button:nth-of-type(2)",
                        source="live",
                    ),
                }
            )
            assert orch._fix_gen.lookup_knowledge(b3_ctx) is None
            proposal_b3 = orch._fix_gen.generate(b3_ctx, use_knowledge=True)
            assert proposal_b3.cached_outcome is None
            assert proposal_b3.best is None
        finally:
            orch.close()
    finally:
        page.close()

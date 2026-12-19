# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""阶段 5 P2-1 真实 Chromium E2E：跨 iframe（同结构互斥 / 嵌套 / 跨域降级 / 跨帧遮罩）与 open Shadow DOM。"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from playwright.sync_api import expect

from selfheal.collect.collector import (
    SceneCollector,
    capture_element_clip,
    screenshot_with_safe_mask,
)
from selfheal.config import Settings
from selfheal.dom import is_xpath_selector, parse_interactive_elements_native
from selfheal.knowledge.sqlite_store import SqliteKnowledgeStore
from selfheal.plugin.healing_page import HealingPage
from selfheal.reporting.dashboard import render_dashboard
from selfheal.reporting.hooks import HealingReporter

pytestmark = [pytest.mark.e2e, pytest.mark.healing]

_FIXTURE_URL = (Path(__file__).resolve().parent / "pages" / "iframe_shadow_page.html").as_uri()


def _offline_settings(tmp_path: Path) -> Settings:
    cfg = Settings()
    cfg.llm.enabled = False
    cfg.vision.enabled = False
    cfg.embedding.enabled = True
    cfg.embedding.method = "ngram"
    cfg.healing.enabled = True
    cfg.healing.probe.timeout_ms = 600
    cfg.browser.evidence_screenshots = True
    cfg.browser.evidence_dir = str(tmp_path / "evidence")
    cfg.knowledge.backend = "sqlite"
    cfg.knowledge.path = str(tmp_path / "knowledge.db")
    return cfg


def test_dual_identical_iframes_l1_isolation_and_dashboard_frame_chain(context, tmp_path):
    """同页两个同结构 iframe：L1 repair_key 严格隔离互不串用，且审计记录与看板展示 frame_chain。"""
    cfg = _offline_settings(tmp_path)
    store = SqliteKnowledgeStore(cfg.knowledge.path)
    reporter = HealingReporter()
    raw_page = context.new_page()
    raw_page.goto(_FIXTURE_URL)
    hp = HealingPage(
        raw_page, cfg, knowledge=store, reporter=reporter, test_nodeid="e2e::dual_iframe"
    )
    try:
        raw_page.frame_locator("#frame-a").locator("#confirm-a-v2").wait_for()
        raw_page.frame_locator("#frame-b").locator("#confirm-b-v2").wait_for()

        # 1) 在 #frame-a 中自愈旧选择器 → 命中 #confirm-a-v2 并沉淀 frame_chain="frame:#frame-a"
        hp.frame_locator("#frame-a").locator("#old-confirm", description="确认提交").click()
        expect(raw_page.locator("#status")).to_have_text("frame-a-clicked")

        # 2) 在结构完全一致的 #frame-b 中自愈相同旧选择器 → 不得串用 #frame-a 缓存，须命中 #confirm-b-v2
        hp.frame_locator("#frame-b").locator("#old-confirm", description="确认提交").click()
        expect(raw_page.locator("#status")).to_have_text("frame-a-clicked,frame-b-clicked")

        # 3) 再次在 #frame-a 触发 → 命中 #frame-a 专属知识复用，依然只点击 #frame-a
        hp.frame_locator("#frame-a").locator("#old-confirm", description="确认提交").click()
        expect(raw_page.locator("#status")).to_have_text(
            "frame-a-clicked,frame-b-clicked,frame-a-clicked"
        )

        # 验证 SQLite 4 列唯一索引保留两条不同 frame_chain 的独立案例
        assert store.count_repairs() == 2
        case_a = store.find_repair("#old-confirm", frame_chain="frame:#frame-a")
        case_b = store.find_repair("#old-confirm", frame_chain="frame:#frame-b")
        assert case_a is not None and case_a.new_selector == "#confirm-a-v2"
        assert case_b is not None and case_b.new_selector == "#confirm-b-v2"

        # 审计记录与 HTML 看板抽屉携带规范 frame_chain
        assert [r.frame_chain for r in reporter.records] == [
            "frame:#frame-a",
            "frame:#frame-b",
            "frame:#frame-a",
        ]
        html = render_dashboard(reporter.records, base_dir=tmp_path)
        assert "iframe 帧链：" in html
        assert "frame:#frame-a" in html
        assert "frame:#frame-b" in html
    finally:
        hp.close()
        store.close()


def test_nested_iframe_and_chained_locator_healing(context, tmp_path):
    """两层嵌套 iframe（#outer-frame >> #inner-frame）与帧内链式定位均成功自愈。"""
    cfg = _offline_settings(tmp_path)
    store = SqliteKnowledgeStore(cfg.knowledge.path)
    reporter = HealingReporter()
    raw_page = context.new_page()
    raw_page.goto(_FIXTURE_URL)
    hp = HealingPage(
        raw_page, cfg, knowledge=store, reporter=reporter, test_nodeid="e2e::nested_iframe"
    )
    try:
        inner = hp.frame_locator("#outer-frame").frame_locator("#inner-frame")
        inner.locator("#nested-pay-v2").native.wait_for()
        inner.locator("#nested-old", description="提交审批").click()
        expect(raw_page.locator("#status")).to_contain_text("nested-clicked")

        # 帧内链式派生定位器（_chain 必须保留 _frame_chain 与 _frame_locator）
        chained = inner.locator(".card-box").locator("#chain-old", description="立即确认")
        assert chained._frame_chain == ("#outer-frame", "#inner-frame")
        chained.click()
        expect(raw_page.locator("#status")).to_contain_text("chain-clicked")
        assert any(
            r.frame_chain == "frame:#outer-frame >> frame:#inner-frame" for r in reporter.records
        )
    finally:
        hp.close()
        store.close()


def test_unreachable_and_sandboxed_iframe_fast_graceful_degradation(context):
    """不可达 / 沙盒跨域 iframe 快速降级，绝不卡死 30s 且不抛异常炸毁采集。"""
    raw_page = context.new_page()
    raw_page.goto(_FIXTURE_URL)
    collector = SceneCollector(raw_page)
    try:
        # 1) 不存在的 iframe：resolve_real_frame 返回 (target_fl, None) 后立即跳过 target_fl 采集
        t0 = time.monotonic()
        scene_missing = collector.capture(frame_chain=("#nonexistent-frame",))
        elapsed = time.monotonic() - t0
        assert elapsed < 5.0, (
            f"不可达 iframe 耗时 {elapsed:.2f}s，疑似误回退 target_fl 触发 30s 超时"
        )
        assert scene_missing.frame_chain == "frame:#nonexistent-frame"
        assert scene_missing.dom_snapshot is None
        assert scene_missing.native_elements is None
        assert scene_missing.screenshot is not None

        # 2) sandbox="allow-scripts" 沙盒化跨域 iframe：优雅处理不崩溃
        t1 = time.monotonic()
        scene_xo = collector.capture(frame_chain=("#cross-origin-frame",))
        assert (time.monotonic() - t1) < 5.0
        assert scene_xo.frame_chain == "frame:#cross-origin-frame"
        assert scene_xo.url.endswith("iframe_shadow_page.html")
    finally:
        collector.close()


def test_cross_frame_password_masking_and_after_clip(context):
    """跨帧密码框遮罩生效（含坏遮罩降级不破坏帧内密码框遮罩），且跨帧 After 裁剪可用。"""
    raw_page = context.new_page()
    raw_page.goto(_FIXTURE_URL)
    fl = raw_page.frame_locator("#frame-a")

    unmasked = screenshot_with_safe_mask(raw_page, (), full_page=True)
    # 故意混入非法 CSS 选择器，验证多遮罩降级时按 (scope, sel) 保留 iframe 内有效密码框遮罩
    masked = screenshot_with_safe_mask(
        raw_page,
        ["input[type='password']", "input[type='password'"],
        full_page=True,
        extra_mask_scopes=(fl,),
    )
    assert unmasked is not None and masked is not None
    assert masked != unmasked, "跨帧密码框遮罩应真实改变 iframe 密码框区域像素"

    clip = capture_element_clip(
        raw_page,
        "#confirm-a-v2",
        frame_chain=("#frame-a",),
        mask_selectors=("input[type='password']",),
    )
    assert clip is not None
    assert clip.box_width > 0 and clip.box_height > 0 and len(clip.image_bytes) > 100


def test_nested_open_shadow_dom_healing_and_zero_xpath(context, tmp_path):
    """两层嵌套 open Shadow DOM：原生穿透识别 in_shadow + W3C AccName + 成功自愈且零 XPath。"""
    cfg = _offline_settings(tmp_path)
    store = SqliteKnowledgeStore(cfg.knowledge.path)
    reporter = HealingReporter()
    raw_page = context.new_page()
    raw_page.goto(_FIXTURE_URL)

    native_els = parse_interactive_elements_native(raw_page)
    shadow_els = [el for el in native_els if el.in_shadow]
    assert len(shadow_els) >= 2, f"应穿透两层 open Shadow DOM 抓到内部控件，实际: {native_els}"
    sms_input = next((el for el in shadow_els if el.attr("id") == "shadow-code-input"), None)
    assert sms_input is not None
    assert sms_input.accessible_name == "短信验证码"

    hp = HealingPage(
        raw_page, cfg, knowledge=store, reporter=reporter, test_nodeid="e2e::shadow_dom"
    )
    try:
        hp.locator("#shadow-old-btn", description="阴影确认提交").click()
        assert raw_page.locator("#status").text_content() == "shadow-clicked"
        assert len(reporter.records) == 1
        rec = reporter.records[0]
        assert rec.success and rec.verified
        assert rec.new_selector and not is_xpath_selector(rec.new_selector)
    finally:
        hp.close()
        store.close()

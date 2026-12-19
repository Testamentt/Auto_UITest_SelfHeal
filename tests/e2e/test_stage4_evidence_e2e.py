# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""阶段 4 E2E 门禁测试（真实 Chromium）：

验证四大硬不变量：
1. 纯净页面完整自愈 + Before/After 取证落盘期间整棵文档树 MutationObserver 计数严格为 0；
2. 点击按钮后页面立即跳转/卸载目标元素时，因动作前已完成 After 内存采集，仍能落盘清晰红框预览图；
3. 多 mask 遮罩中混入坏选择器时，自动剔除坏选择器并保留密码框脱敏，绝不阻断测试与取证，且目标按钮/业务 DOM 零变更；
4. 重试失败丢弃暂存时，evidence_dir 零孤儿文件残留。
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from PIL import Image

from selfheal.collect.collector import capture_element_clip
from selfheal.config import BrowserConfig, Settings
from selfheal.knowledge.store import KnowledgeStore
from selfheal.plugin.healing_page import HealingPage

pytestmark = [pytest.mark.e2e, pytest.mark.healing]

# 纯按钮页（不含 <input>，排除 Playwright 原生 screenshot 对输入框 caret-color 的临时切换，验证严格 0 mutation）
_PURE_BUTTON_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Stage4 Zero Mutation</title></head>
<body style="padding:40px;font-family:sans-serif;background:#ffffff;">
  <div style="margin-top:24px;">
    <button id="submit-v2" data-testid="submit-v2" style="padding:10px 24px;"
      onclick="window.__clicked = true;">提交订单</button>
  </div>
</body></html>
"""

_MASK_PAGE_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Stage4 Mask Degrade</title></head>
<body style="padding:40px;font-family:sans-serif;background:#ffffff;">
  <label>密码 <input id="pwd" type="password" value="SuperSecret123" /></label>
  <div style="margin-top:24px;">
    <button id="submit-v2" data-testid="submit-v2" style="padding:10px 24px;"
      onclick="window.__clicked = true;">提交订单</button>
  </div>
</body></html>
"""

_NAV_DESTROY_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Stage4 Post-Click Unmount</title></head>
<body style="padding:40px;font-family:sans-serif;background:#ffffff;">
  <button id="go-next-v2" style="padding:10px 24px;"
    onclick="document.body.innerHTML = '<h1 id=done>已跳转新页面</h1>';">进入下一步</button>
</body></html>
"""

_RETRY_FAIL_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Stage4 Retry Fail</title></head>
<body style="padding:40px;font-family:sans-serif;background:#ffffff;">
  <button id="disabled-v2" disabled style="padding:10px 24px;">提交订单</button>
</body></html>
"""


def _offline_settings(ev_dir: Path, *, masks: list[str] | None = None) -> Settings:
    settings = Settings(
        browser=BrowserConfig(
            evidence_screenshots=True,
            evidence_dir=str(ev_dir),
            screenshot_mask_selectors=masks if masks is not None else ["input[type='password']"],
        )
    )
    settings.llm.enabled = False
    settings.vision.enabled = False
    settings.embedding.enabled = False
    settings.knowledge.backend = "memory"
    settings.healing.probe.timeout_ms = 400
    return settings


def _has_highlight_red(img_path: Path) -> bool:
    with Image.open(img_path) as img:
        rgb = img.convert("RGB")
        w, h = rgb.size
        for y in range(h):
            for x in range(w):
                r, g, b = rgb.getpixel((x, y))
                if r > 180 and g < 95 and b < 95:
                    return True
    return False


def test_e2e_zero_dom_mutation_and_offscreen_highlight(page, tmp_path):
    """完整自愈 + Before/After 取证落盘期间整棵文档树 MutationObserver 计数严格为 0，且 After 含离屏红框。"""
    ev_dir = tmp_path / "evidence"
    page.set_content(_PURE_BUTTON_HTML)
    hpage = HealingPage(page, _offline_settings(ev_dir, masks=[]), knowledge=KnowledgeStore())
    try:
        page.evaluate(
            """() => {
                window.__mutations = 0;
                window.__clicked = false;
                window.__obs = new MutationObserver((list) => { window.__mutations += list.length; });
                window.__obs.observe(document.documentElement, {
                    childList: true, attributes: true, subtree: true, characterData: true
                });
            }"""
        )

        # 触发自愈：#submit-old 不存在，启发式命中 #submit-v2（文本「提交订单」）
        hpage.locator("#submit-old", description="提交订单").click()

        mutations = page.evaluate("() => window.__mutations")
        clicked = page.evaluate("() => window.__clicked")
        assert clicked is True
        assert mutations == 0, (
            f"自愈与 After 取证过程发生了 {mutations} 次 DOM 变更（违反零副作用红线）"
        )

        assert len(hpage.reporter.records) == 1
        rec = hpage.reporter.records[0]
        assert rec.success and rec.verified
        assert rec.before_image and Path(rec.before_image).exists()
        assert rec.after_image and Path(rec.after_image).exists()
        assert Path(rec.before_image).suffix == ".webp"
        assert Path(rec.after_image).suffix == ".webp"
        assert _has_highlight_red(Path(rec.after_image)), "After 取证图未检测到离屏高亮红框"
    finally:
        hpage.close()


def test_e2e_after_image_survives_click_unmounting_dom(page, tmp_path):
    """点击后按钮立即被卸载（模拟路由跳转/弹窗关闭），因动作前已采集仍能产出有效 After 高亮图。"""
    ev_dir = tmp_path / "evidence"
    page.set_content(_NAV_DESTROY_HTML)
    hpage = HealingPage(page, _offline_settings(ev_dir), knowledge=KnowledgeStore())
    try:
        hpage.locator("#go-next-old", description="进入下一步").click()
        assert page.locator("#done").text_content() == "已跳转新页面"
        assert page.locator("#go-next-v2").count() == 0  # 目标按钮已彻底脱离 DOM

        rec = hpage.reporter.records[0]
        assert rec.success and rec.verified
        assert rec.after_image and Path(rec.after_image).exists()
        assert _has_highlight_red(Path(rec.after_image))
    finally:
        hpage.close()


def test_e2e_broken_mask_degrades_without_blocking_capture(page, tmp_path, caplog):
    """多 mask 含非法选择器时记 warning 自动剔除并保留有效密码框遮罩，且业务按钮 DOM 零变更。"""
    ev_dir = tmp_path / "evidence"
    page.set_content(_MASK_PAGE_HTML)
    settings = _offline_settings(
        ev_dir,
        masks=["input[type='password']", "css=>>>invalid_mask_syntax"],
    )
    hpage = HealingPage(page, settings, knowledge=KnowledgeStore())
    try:
        with caplog.at_level(logging.WARNING, logger="selfheal.collect.collector"):
            hpage.locator("#submit-old", description="提交订单").click()
        assert page.evaluate("() => window.__clicked") is True
        rec = hpage.reporter.records[0]
        assert rec.before_image and Path(rec.before_image).exists()
        assert rec.after_image and Path(rec.after_image).exists()
        assert "mask" in caplog.text

        # 直接验证 capture_element_clip 在带 mask 降级场景下：目标按钮自身零属性/子树变更，
        # 且绝不注入任何自定义高亮节点（仅容许 Playwright 原生 X-PW-GLASS 遮罩临时层）。
        page.evaluate(
            """() => {
                window.__badMutations = [];
                new MutationObserver((list) => {
                    for (const m of list) {
                        const added = [...m.addedNodes].map(n => n.tagName || '');
                        const removed = [...m.removedNodes].map(n => n.tagName || '');
                        const isPwMask = (
                            m.target.tagName === 'HTML'
                            && (added.every(t => t === 'X-PW-GLASS') && removed.every(t => t === 'X-PW-GLASS'))
                        );
                        const isInputCaret = m.target.tagName === 'INPUT' && m.attributeName === 'style';
                        if (!isPwMask && !isInputCaret) {
                            window.__badMutations.push({type: m.type, target: m.target.tagName, added, attr: m.attributeName});
                        }
                    }
                }).observe(
                    document.documentElement,
                    {childList: true, attributes: true, subtree: true, characterData: true}
                );
            }"""
        )
        clip = capture_element_clip(
            page,
            "#submit-v2",
            mask_selectors=["input[type='password']", "css=>>>invalid_mask_syntax"],
        )
        assert clip is not None and len(clip.image_bytes) > 0
        assert page.evaluate("() => window.__badMutations") == []
    finally:
        hpage.close()


def test_e2e_retry_failure_leaves_zero_orphan_after_files(page, tmp_path):
    """自愈定位到 disabled 按钮导致重试失败走 discard_pending → evidence_dir 绝不残留 After 孤儿图。"""
    ev_dir = tmp_path / "evidence"
    page.set_content(_RETRY_FAIL_HTML)
    page.set_default_timeout(500)
    settings = _offline_settings(ev_dir, masks=[])
    hpage = HealingPage(page, settings, knowledge=KnowledgeStore())
    try:
        with pytest.raises(TimeoutError):
            hpage.locator("#submit-old", description="提交订单").click(timeout=500)
        # 无论是否产出升级人工 Before 图，绝不能残留任何未验证通过的 *-after.* 孤儿文件
        after_files = list(ev_dir.glob("*-after.*")) if ev_dir.exists() else []
        assert after_files == []
    finally:
        hpage.close()

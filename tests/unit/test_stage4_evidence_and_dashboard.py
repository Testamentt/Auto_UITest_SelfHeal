# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""阶段 4 单元测试（P1-4）：脱敏遮罩降级、动作前取证暂存、Pillow 离屏高亮与轻量看板。"""

from __future__ import annotations

import builtins
import io
import json
import logging
import os
import re
from pathlib import Path

import pytest

from selfheal.agent.context import FixProposal, HealingContext
from selfheal.agent.orchestrator import SelfHealOrchestrator
from selfheal.agent.persistence import PersistenceHandler
from selfheal.collect.collector import (
    ElementClip,
    Scene,
    capture_element_clip,
    screenshot_with_safe_mask,
)
from selfheal.config import BrowserConfig, Settings
from selfheal.contracts import CallSite, HealOutcome, LocatorSpec
from selfheal.knowledge.store import KnowledgeStore
from selfheal.reporting import dashboard, evidence, fix_proposals
from selfheal.reporting.hooks import HealingRecord, HealingReporter

pytestmark = pytest.mark.unit


def _make_png(
    width: int = 320, height: int = 200, color: tuple[int, int, int] = (240, 245, 250)
) -> bytes:
    """用 Pillow 生成指定尺寸的合法 PNG 字节（供离线测试，零浏览器依赖）。"""
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (width, height), color)
    draw = ImageDraw.Draw(img)
    # 画一点界面纹理模拟真实页面
    for y in range(20, height, 40):
        draw.rectangle(
            [20, y, min(width - 20, 220), min(height - 10, y + 20)], fill=(190, 205, 225)
        )
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# --- 1. 多遮罩逐条降级与 count()==0 跳过 ---


def test_screenshot_with_safe_mask_drops_broken_keeps_valid_present(caplog):
    """多 mask 整批失败时剔除坏选择器并保留 count()>0 的有效密码框遮罩。"""

    class _Loc:
        def __init__(self, sel: str):
            self.sel = sel

        def count(self) -> int:
            if "broken" in self.sel:
                raise RuntimeError("invalid css syntax")
            if "absent" in self.sel:
                return 0
            return 1

    class _Page:
        def __init__(self):
            self.mask_calls: list[list[str] | None] = []

        def locator(self, sel: str):
            return _Loc(sel)

        def screenshot(self, full_page=True, mask=None, clip=None):
            names = [m.sel for m in mask] if mask is not None else None
            self.mask_calls.append(names)
            if names and any("broken" in s for s in names):
                raise RuntimeError("batch mask failed")
            return b"masked-ok"

    page = _Page()
    with caplog.at_level(logging.WARNING, logger="selfheal.collect.collector"):
        raw = screenshot_with_safe_mask(
            page,
            ["input[type='password']", "#absent-field", ">>>broken"],
            full_page=True,
        )
    assert raw == b"masked-ok"
    # 首次整批失败 → 剔除 broken 并跳过 count()==0 的 #absent-field → 仅保留密码框重试成功
    assert page.mask_calls == [
        ["input[type='password']", "#absent-field", ">>>broken"],
        ["input[type='password']"],
    ]
    assert "单个 mask 遮罩选择器失效" in caplog.text


def test_screenshot_with_safe_mask_skips_retry_when_remaining_masks_absent(caplog):
    """有效 mask 在当前页 count()==0 时直接走干净截图，不做无谓重试。"""

    class _Loc:
        def __init__(self, sel: str):
            self.sel = sel

        def count(self) -> int:
            if "broken" in self.sel:
                raise RuntimeError("bad selector")
            return 0

    class _Page:
        def __init__(self):
            self.mask_calls: list[list[str] | None] = []

        def locator(self, sel: str):
            return _Loc(sel)

        def screenshot(self, full_page=True, mask=None):
            names = [m.sel for m in mask] if mask is not None else None
            self.mask_calls.append(names)
            if names is not None:
                raise RuntimeError("batch failed")
            return b"clean-shot"

    page = _Page()
    with caplog.at_level(logging.WARNING, logger="selfheal.collect.collector"):
        raw = screenshot_with_safe_mask(page, ["input[type='password']", ">>>broken"])
    assert raw == b"clean-shot"
    assert page.mask_calls == [["input[type='password']", ">>>broken"], None]


def test_screenshot_with_safe_mask_typeerror_fallback_no_warning(caplog):
    """老/替身 Page 不支持 mask 形参（TypeError）时静默回退无遮罩，不刷 warning。"""

    class _LegacyPage:
        def locator(self, sel: str):
            return sel

        def screenshot(self, full_page=True):
            return b"legacy-shot"

    with caplog.at_level(logging.WARNING, logger="selfheal.collect.collector"):
        assert (
            screenshot_with_safe_mask(_LegacyPage(), ["input[type='password']"]) == b"legacy-shot"
        )
    assert caplog.records == []


# --- 2. capture_element_clip 钳位与唯一性 ---


def test_capture_element_clip_clamps_partially_offscreen_box():
    """元素部分越出视口边界时，clip 与相对高亮框均严格钳位在视口内。"""

    class _Loc:
        def count(self) -> int:
            return 1

        @property
        def first(self):
            return self

        def bounding_box(self, timeout=1000):
            # 元素部分越过右边界（视口宽 1000）与顶边界（y=-10）
            return {"x": 920.0, "y": -10.0, "width": 120.0, "height": 50.0}

    class _Page:
        def __init__(self):
            self.viewport_size = {"width": 1000, "height": 800}
            self.last_clip = None

        def locator(self, sel: str):
            return _Loc()

        def screenshot(self, full_page=False, clip=None, mask=None):
            self.last_clip = clip
            return _make_png(int(clip["width"]), int(clip["height"]))

    page = _Page()
    clip = capture_element_clip(page, "#edge-btn", padding=80)
    assert clip is not None
    assert page.last_clip == {"x": 840.0, "y": 0.0, "width": 160.0, "height": 120.0}
    assert 0.0 <= clip.box_x <= clip.clip_width
    assert 0.0 <= clip.box_y <= clip.clip_height
    assert clip.box_x + clip.box_width <= clip.clip_width
    assert clip.box_y + clip.box_height <= clip.clip_height
    assert clip.box_width == pytest.approx(80.0)
    assert clip.box_height == pytest.approx(40.0)


def test_capture_element_clip_rejects_multi_match_or_hidden():
    """多命中（count!=1）或无尺寸隐藏元素（如 input[type=file]）安全返回 None。"""

    class _MultiLoc:
        def count(self) -> int:
            return 2

    class _HiddenLoc:
        def count(self) -> int:
            return 1

        def bounding_box(self, timeout=1000):
            return None

    class _Page:
        def __init__(self, loc):
            self._loc = loc

        def locator(self, sel: str):
            return self._loc

    assert capture_element_clip(_Page(_MultiLoc()), ".dup") is None
    assert capture_element_clip(_Page(_HiddenLoc()), "input[type=file]") is None


# --- 3. evidence.py 长页防糊、DPR 离屏红框、假字节拦截与缺 Pillow 降级 ---


def test_evidence_ignores_fake_non_image_bytes(tmp_path):
    """旧单测 fake page 返回的 b'' 或 b'shot' 不得触发建目录或落盘污染。"""
    out_dir = tmp_path / "ev"
    saved = evidence.persist_evidence(
        before_bytes=b"shot",
        after_clip=ElementClip(b"", 0, 0, 10, 10, 100, 100),
        trace_path=None,
        evidence_dir=out_dir,
    )
    assert saved.before_image is None
    assert saved.after_image is None
    assert not out_dir.exists()


def test_before_long_page_preserves_width_and_crops_height(tmp_path):
    """长页面 Before 图（1600x4800）先按 max_width=1280 缩放再裁顶部 1600px，不压窄成细长条。"""
    from PIL import Image

    tall_png = _make_png(1600, 4800)
    out_path = evidence.save_before_evidence(tall_png, tmp_path, "ev-tall")
    assert out_path is not None
    saved_file = Path(out_path)
    assert saved_file.exists()
    assert saved_file.stat().st_size <= evidence.BEFORE_MAX_BYTES
    with Image.open(saved_file) as img:
        # 宽度不被压成 300-400px 细长条，高度不超过 1600
        assert img.width >= 800
        assert img.height <= evidence.BEFORE_MAX_HEIGHT


def test_after_offscreen_highlight_scales_for_hidpi_dpr(tmp_path):
    """2x HiDPI 截图下 Pillow 离屏画框按 img.width/clip_width 精确缩放并画出 #E53935 红框。"""
    from PIL import Image

    # CSS clip=200x100，但 2x 屏实际图像为 400x200；目标元素 CSS 坐标 (50, 25, 100, 50) → 像素 (100, 50, 300, 150)
    clip = ElementClip(
        image_bytes=_make_png(400, 200, color=(255, 255, 255)),
        box_x=50.0,
        box_y=25.0,
        box_width=100.0,
        box_height=50.0,
        clip_width=200.0,
        clip_height=100.0,
    )
    out_path = evidence.save_after_evidence(clip, tmp_path, "ev-dpr")
    assert out_path is not None
    saved_file = Path(out_path)
    assert saved_file.suffix == ".webp"
    assert saved_file.stat().st_size <= evidence.AFTER_MAX_BYTES

    with Image.open(saved_file) as img:
        rgb = img.convert("RGB")
        # 校验 2x 位置上边线 (x=200, y=50..52) 存在高红低绿蓝像素（WebP 有损允许轻微色偏）
        red_hits = 0
        for y in range(48, 55):
            r, g, b = rgb.getpixel((200, y))
            if r > 170 and g < 110 and b < 110:
                red_hits += 1
        assert red_hits >= 1, "2x HiDPI 顶部红框未在预期像素坐标出现"


# 1x1 合法静态 PNG 字节（零 Pillow 依赖，供全局屏蔽 PIL 的降级单测直接消费）
_MINIMAL_STATIC_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


def test_evidence_degrades_gracefully_without_pillow_and_caps_5mb(tmp_path, monkeypatch, caplog):
    """缺 Pillow 时降级落盘原图 PNG 并记 warning，且超过 5MB 的原始 PNG 拒绝落盘防爆盘。"""
    small_png = _MINIMAL_STATIC_PNG
    monkeypatch.setattr(evidence, "_PILLOW_MISSING_WARNED", False)
    real_import = builtins.__import__

    def _block_pil(name, *args, **kwargs):
        if name == "PIL" or name.startswith("PIL."):
            raise ImportError("No module named 'PIL'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _block_pil)

    clip = ElementClip(small_png, 10, 10, 40, 20, 120, 80)
    with caplog.at_level(logging.WARNING, logger="selfheal.reporting.evidence"):
        saved = evidence.persist_evidence(
            before_bytes=small_png,
            after_clip=clip,
            trace_path="reports/traces/t1.zip",
            evidence_dir=tmp_path,
        )
    assert saved.before_image is not None and saved.before_image.endswith(".png")
    assert saved.after_image is not None and saved.after_image.endswith(".png")
    assert Path(saved.before_image).read_bytes() == small_png
    assert Path(saved.after_image).read_bytes() == small_png
    assert "未安装 Pillow" in caplog.text

    # 超过 5MB 保护上限：跳过落盘并返回 None
    monkeypatch.setattr(evidence, "RAW_FALLBACK_MAX_BYTES", 64)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="selfheal.reporting.evidence"):
        oversize = evidence.save_before_evidence(small_png, tmp_path, "ev-big")
    assert oversize is None
    assert "超过降级上限" in caplog.text


def test_evidence_switch_off_writes_zero_images_but_keeps_trace(tmp_path):
    """browser.evidence_screenshots=False 时零图像落盘，仍保留归一化 trace_path。"""
    ev_dir = tmp_path / "evidence"
    saved = evidence.persist_evidence(
        before_bytes=_MINIMAL_STATIC_PNG,
        after_clip=ElementClip(_MINIMAL_STATIC_PNG, 0, 0, 1, 1, 1, 1),
        trace_path=str(tmp_path / "trace.zip"),
        evidence_dir=ev_dir,
        enabled=False,
    )
    assert saved.before_image is None
    assert saved.after_image is None
    assert saved.trace_path and saved.trace_path.endswith("trace.zip")
    assert not ev_dir.exists()


def test_l1_cached_reuse_captures_before_and_after_before_action(tmp_path):
    """L1 知识库缓存复用在 resolve() 返回前采集并落盘 Before/After 与 trace_path。"""
    ev_dir = tmp_path / "evidence"
    settings = Settings(browser=BrowserConfig(evidence_screenshots=True, evidence_dir=str(ev_dir)))
    reporter = HealingReporter()
    clip = ElementClip(_make_png(160, 80), 20, 20, 60, 30, 160, 80)
    handler = PersistenceHandler(
        settings,
        KnowledgeStore(),
        reporter,
        embedding=None,
        page=None,
        after_clip_provider=lambda _sel: clip,
    )
    ctx = HealingContext(
        scene=Scene(
            url="https://demo.local/l1",
            screenshot=_make_png(320, 200),
            dom_snapshot="<button id='v2'>提交</button>",
            trace_path=str(tmp_path / "l1-trace.zip"),
        ),
        original_selector="#old",
        description="提交",
        dom_fingerprint="fp",
        page_fingerprint="pfp",
    )
    cached = HealOutcome(success=True, new_selector="#v2", confidence=0.98, strategy="knowledge")
    handler.resolve(ctx, FixProposal(cached_outcome=cached))
    assert len(reporter.records) == 1
    rec = reporter.records[0]
    assert rec.before_image and Path(rec.before_image).exists()
    assert rec.after_image and Path(rec.after_image).exists()
    assert rec.trace_path and rec.trace_path.endswith("l1-trace.zip")


# --- 4. 动作前暂存 / 失败零孤儿 / 高风险页不串图 / 提案零 trace ---


def test_persistence_stage_vs_discard_vs_commit_and_proposal_trace_isolation(tmp_path, monkeypatch):
    """stage() 动作前内存采集零落盘；discard_pending() 零孤儿文件；commit_pending() 落盘且提案不含 trace/图片。"""
    ev_dir = tmp_path / "evidence"
    fp_dir = tmp_path / "fix-proposals"
    fp_md = tmp_path / "fix-proposals.md"
    monkeypatch.setattr(fix_proposals, "FIX_PROPOSALS_DIR", fp_dir)
    monkeypatch.setattr(fix_proposals, "FIX_PROPOSALS_MD", fp_md)

    settings = Settings(
        browser=BrowserConfig(evidence_screenshots=True, evidence_dir=str(ev_dir)),
    )
    settings.healing.fix_proposals = True
    reporter = HealingReporter()
    clip = ElementClip(_make_png(160, 80), 20, 20, 60, 30, 160, 80)
    clip_calls: list[str] = []

    def _clip_provider(sel: str):
        clip_calls.append(sel)
        return clip

    handler = PersistenceHandler(
        settings,
        KnowledgeStore(),
        reporter,
        embedding=None,
        page=None,
        after_clip_provider=_clip_provider,
    )
    spec = LocatorSpec.create("role", "button", options={"name": "提交", "exact": True})
    ctx = HealingContext(
        scene=Scene(
            url="https://demo.local/checkout",
            screenshot=_make_png(320, 200),
            dom_snapshot="<button id='ok'>提交</button>",
            trace_path=str(tmp_path / "inline-trace-secret.zip"),
        ),
        original_selector=spec.canonical_selector(),
        description="提交",
        dom_fingerprint="fp1",
        page_fingerprint="pfp1",
        defined_at=CallSite("tests/e2e/pages/demo_page.py", 30, "login", "DemoPage"),
        invoked_at=CallSite("tests/e2e/pages/demo_page.py", 30, "login", "DemoPage"),
        test_nodeid="tests/e2e/test_demo.py::test_login",
        locator_spec=spec,
    )

    # 1) stage() 采内存图，磁盘零文件；discard_pending() 后仍零孤儿文件
    out1 = HealOutcome(success=True, new_selector="#ok", confidence=0.95, strategy="heuristic")
    handler.stage(ctx, out1)
    assert clip_calls == ["#ok"]
    assert not ev_dir.exists() or list(ev_dir.iterdir()) == []
    handler.discard_pending(out1.attempt_id)
    assert not ev_dir.exists() or list(ev_dir.iterdir()) == []

    # 2) stage() + commit_pending() 正式落盘 WebP 并绑定 HealingRecord，且提案带 locator_spec、绝不含 trace/图片
    out2 = HealOutcome(
        success=True,
        new_selector="#ok",
        confidence=0.95,
        strategy="heuristic",
        calibration_key="heuristic",
    )
    handler.stage(ctx, out2)
    handler.commit_pending(out2.attempt_id)

    assert len(reporter.records) == 1
    rec = reporter.records[0]
    assert rec.before_image and Path(rec.before_image).exists()
    assert rec.after_image and Path(rec.after_image).exists()
    assert rec.trace_path and rec.trace_path.endswith("inline-trace-secret.zip")

    proposal_files = list(fp_dir.glob("*.json"))
    assert len(proposal_files) == 1
    proposal_data = json.loads(proposal_files[0].read_text(encoding="utf-8"))
    assert proposal_data["locator_spec"]["kind"] == "role"
    assert proposal_data["locator_spec"]["options"] == {"name": "提交", "exact": True}
    assert proposal_data["defined_at"]["line"] == 30
    assert "trace_path" not in proposal_data
    assert "before_image" not in proposal_data
    assert "after_image" not in proposal_data


def test_orchestrator_clears_failure_evidence_on_high_risk_page(tmp_path):
    """第 1 次非豁免失败缓存现场后，第 2 次命中高风险豁免页不得把前一次截图串入 record_escalation。"""

    class _SwitchPage:
        def __init__(self):
            self.url = "https://app.local/normal"
            self.png = _make_png(200, 120)

        def screenshot(self, **kwargs):
            return self.png

        def content(self):
            return "<html><body><span>empty</span></body></html>"

    page = _SwitchPage()
    ev_dir = tmp_path / "evidence"
    settings = Settings(
        browser=BrowserConfig(evidence_screenshots=True, evidence_dir=str(ev_dir)),
    )
    settings.llm.enabled = False
    settings.vision.enabled = False
    settings.embedding.enabled = False
    settings.knowledge.backend = "memory"
    settings.healing.exclude_url_patterns = ["*://*/pay*"]

    reporter = HealingReporter()
    orch = SelfHealOrchestrator(page, settings, KnowledgeStore(), reporter)

    # 第 1 次普通页失败：写入 _last_failure_evidence
    out1 = orch.run("#missing-1", description="不存在的按钮")
    assert not out1.success
    assert orch._last_failure_evidence is not None

    # 第 2 次进入高风险支付页豁免：入口必须清空旧缓存，且豁免记录不落盘截图
    page.url = "https://app.local/pay/confirm"
    out2 = orch.run("#pay-btn", description="支付")
    assert out2.root_cause == "high_risk_page_excluded"
    assert orch._last_failure_evidence is None
    assert reporter.records[-1].before_image is None
    assert reporter.records[-1].trace_path is None

    # 即使后续误调 record_escalation，也绝不会串入第 1 次页面的截图
    orch.record_escalation("#pay-btn", description="支付", round_no=1)
    assert reporter.records[-1].before_image is None
    assert not ev_dir.exists() or list(ev_dir.iterdir()) == []
    orch.close()


# --- 5. 看板 9 列对齐、20 条体积门禁、跨盘符容错与 Trace 只读命令 ---


def test_dashboard_colspan_alignment_drawer_and_cross_drive_fallback(tmp_path, monkeypatch):
    """校验 9 列对齐、动作前目标预览文案、Trace 复制命令转义以及 Windows 跨盘符 relpath 降级。"""
    before_path = evidence.save_before_evidence(_make_png(320, 200), tmp_path / "evidence", "ev-1")
    after_path = evidence.save_after_evidence(
        ElementClip(_make_png(160, 80), 20, 20, 80, 30, 160, 80),
        tmp_path / "evidence",
        "ev-1",
    )
    rec = HealingRecord(
        original_selector="#old-btn",
        new_selector='[data-testid="new-btn"]',
        strategy="heuristic",
        confidence=0.95,
        root_cause="not_found",
        success=True,
        verified=True,
        defined_at=CallSite("tests/e2e/pages/demo_page.py", 30, "login", "DemoPage"),
        invoked_at=CallSite("tests/e2e/pages/demo_page.py", 30, "login", "DemoPage"),
        test_nodeid="tests/e2e/test_demo.py::test_login",
        locator_kind="css",
        calibration_key="heuristic",
        before_image=before_path,
        after_image=after_path,
        trace_path="reports/traces/inline-trace-1234.zip",
    )
    html_text = dashboard.render_dashboard([rec], html_dir=tmp_path)

    # 1) <thead> <th> 列数与 detail-row colspan 严格一致（9 列）
    thead = re.search(r"<thead><tr>(.*?)</tr></thead>", html_text, re.S)
    assert thead is not None
    th_count = len(re.findall(r"<th\b", thead.group(1)))
    assert th_count == dashboard.TABLE_COLSPAN == 9
    assert f'<td colspan="{th_count}">' in html_text

    # 2) 空表 colspan 同样一致
    empty_html = dashboard.render_dashboard([])
    assert f'<td colspan="{th_count}">(暂无自愈记录)</td>' in empty_html

    # 3) 文案与 Trace 只读复制命令
    assert "失败现场（Before 脱敏图）" in html_text
    assert "命中目标预览（动作前采集）" in html_text
    assert "playwright show-trace reports/traces/inline-trace-1234.zip" in html_text
    assert "tests/e2e/pages/demo_page.py:30" in html_text

    # 4) 模拟 Windows 跨盘符 os.path.relpath 抛 ValueError → 自动回退 file:// URI
    def _cross_drive_boom(_path, _start):
        raise ValueError("path is on mount 'C:', start on mount 'E:'")

    monkeypatch.setattr(os.path, "relpath", _cross_drive_boom)
    cross_html = dashboard.render_dashboard([rec], html_dir=tmp_path)
    assert "file:///" in cross_html


def test_dashboard_20_records_size_budget_external_and_embedded(tmp_path):
    """硬门禁：20 条带真实 WebP 图记录，默认外链 < 100KB，--embed-images <= 2MB。"""
    ev_dir = tmp_path / "reports" / "evidence"
    records: list[HealingRecord] = []
    before_png = _make_png(1280, 800)
    after_png = _make_png(320, 180)
    for i in range(20):
        ev_id = f"ev-bench-{i:02d}"
        b_path = evidence.save_before_evidence(before_png, ev_dir, ev_id)
        a_path = evidence.save_after_evidence(
            ElementClip(after_png, 80, 60, 120, 44, 320, 180), ev_dir, ev_id
        )
        records.append(
            HealingRecord(
                original_selector=f"#old-btn-{i}",
                new_selector=f'[data-testid="new-btn-{i}"]',
                strategy="heuristic",
                confidence=0.95,
                root_cause="not_found",
                success=True,
                verified=True,
                defined_at=CallSite(
                    "tests/e2e/pages/demo_page.py", 10 + i, "click_btn", "DemoPage"
                ),
                invoked_at=CallSite(
                    "tests/e2e/pages/demo_page.py", 10 + i, "click_btn", "DemoPage"
                ),
                test_nodeid=f"tests/e2e/test_demo.py::test_case_{i}",
                before_image=b_path,
                after_image=a_path,
                trace_path=f"reports/traces/inline-trace-{i:02d}.zip",
            )
        )

    out_ext = dashboard.write_dashboard(records, tmp_path / "reports" / "dashboard.html")
    ext_bytes = out_ext.stat().st_size
    assert ext_bytes < 100_000, f"默认外链看板超 100KB 上限：{ext_bytes} bytes"
    ext_text = out_ext.read_text(encoding="utf-8")
    assert 'src="evidence/ev-bench-00-before.webp"' in ext_text
    assert "data:image/" not in ext_text

    # CLI --embed-images 单文件导出门禁 <= 2MB
    records_json = tmp_path / "reports" / "healing-records.json"
    from dataclasses import asdict

    records_json.write_text(
        json.dumps(
            {"records": [asdict(r) for r in records], "cost": {"llm_calls": 0}}, ensure_ascii=False
        ),
        encoding="utf-8",
    )
    out_embed = tmp_path / "reports" / "dashboard-standalone.html"
    rc = dashboard.main(["--records", str(records_json), "--out", str(out_embed), "--embed-images"])
    assert rc == 0
    embed_bytes = out_embed.stat().st_size
    assert embed_bytes <= 2_000_000, f"--embed-images 单文件超 2MB 上限：{embed_bytes} bytes"
    assert "data:image/webp;base64," in out_embed.read_text(encoding="utf-8")

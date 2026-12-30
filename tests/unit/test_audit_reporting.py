# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""审计专项单元测试：reporting/ 层安全、性能、并发与交互回归守护。"""

from __future__ import annotations

import concurrent.futures
import io
import json
import logging
import os
import re
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

from selfheal.collect.collector import ElementClip
from selfheal.contracts import CallSite
from selfheal.reporting import allure_bridge, dashboard, evidence, fix_proposals
from selfheal.reporting.hooks import HealingRecord, HealingReporter
from selfheal.reporting.metrics import MetricsSnapshot

pytestmark = pytest.mark.unit


def _make_png(
    width: int = 120,
    height: int = 80,
    color: tuple[int, ...] = (240, 245, 250),
    mode: str = "RGB",
) -> bytes:
    """用 Pillow 生成离线测试用合法 PNG 字节。"""
    from PIL import Image

    buf = io.BytesIO()
    if mode == "P":
        # 调色板带透明索引 0
        img = Image.new("P", (width, height), 0)
        img.putpalette([0, 0, 0, 20, 120, 220] + [0] * (256 * 3 - 6))
        img.info["transparency"] = 0
        img.save(buf, format="PNG", transparency=0)
    else:
        Image.new(mode, (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


# ===========================================================================
# 1. dashboard.py — P0-1 安全（路径穿越与危险方案拦截）
# ===========================================================================


@pytest.mark.parametrize(
    "bad_src",
    [
        "javascript:alert(1)",
        "JAVASCRIPT:alert(1)",
        "data:image/svg+xml,<svg onload=alert(1)>",
        "http://evil.example/x.png",
        "https://evil.example/x.png",
        "file:///etc/passwd",
        "//evil.example/share/x.png",
        "\\\\evil.example\\share\\x.png",
        "java\nscript:alert(1)",
        "vbscript:msgbox(1)",
    ],
)
@pytest.mark.parametrize("embed_images", [False, True])
def test_dashboard_blocks_dangerous_schemes_and_unc_paths(tmp_path, bad_src, embed_images):
    """无论外链还是内联模式，入口均拦截协议前缀、UNC 与控制字符路径。"""
    rec = HealingRecord("#old", "#new", "heuristic", 0.9, "not_found", True, before_image=bad_src)
    html_text = dashboard.render_dashboard(
        [rec], embed_images=embed_images, base_dir=tmp_path, html_dir=tmp_path
    )
    assert '<img class="ev-img"' not in html_text
    assert "已拒绝" in html_text


def test_dashboard_blocks_absolute_path_with_dotdot_traversal(tmp_path):
    """绝对路径中包含 `..` 逃逸允许根目录时，必须被 resolve 后拦截。"""
    outside = tmp_path / "secret.png"
    outside.write_bytes(_make_png(16, 16))
    allowed = tmp_path / "proj"
    allowed.mkdir()

    # 构造看似以 allowed 开头的绝对路径，但带 .. 逃逸至 tmp_path/secret.png
    escaped_abs = str(allowed) + os.sep + ".." + os.sep + "secret.png"
    assert dashboard._is_within_allowed_roots(Path(escaped_abs), allowed, allowed) is False
    rec = HealingRecord("#a", "#b", "heuristic", 0.9, "not_found", True, before_image=escaped_abs)
    html_text = dashboard.render_dashboard(
        [rec], embed_images=True, base_dir=allowed, html_dir=allowed
    )
    assert "路径越界" in html_text
    assert "data:image/" not in html_text


def test_dashboard_allows_absolute_path_inside_allowed_root(tmp_path):
    """位于允许根目录内的绝对路径（含 Windows 盘符路径）应正常内联与外链。"""
    img = tmp_path / "reports" / "evidence" / "ok.png"
    img.parent.mkdir(parents=True)
    img.write_bytes(_make_png(24, 24))
    rec = HealingRecord(
        "#a", "#b", "heuristic", 0.9, "not_found", True, before_image=str(img.resolve())
    )
    html_embed = dashboard.render_dashboard(
        [rec], embed_images=True, base_dir=tmp_path, html_dir=tmp_path / "reports"
    )
    assert "data:image/png;base64," in html_embed
    html_ext = dashboard.render_dashboard(
        [rec], embed_images=False, base_dir=tmp_path, html_dir=tmp_path / "reports"
    )
    assert 'src="evidence/ok.png"' in html_ext


# ===========================================================================
# 2. dashboard.py — P1-1 性能、原子落盘与健壮性
# ===========================================================================


def test_dashboard_embed_prechecks_st_size_without_calling_read_bytes(tmp_path, monkeypatch):
    """内联读图前按 stat().st_size 预判总预算，超限直接跳过且绝不调用 read_bytes()。"""
    big = tmp_path / "huge.png"
    big.write_bytes(_make_png(64, 64))
    monkeypatch.setattr(dashboard, "EMBED_MAX_TOTAL_BYTES", 10)

    def _forbid_read_bytes(self):
        raise AssertionError("超预算图片不应触发 read_bytes() 读盘")

    monkeypatch.setattr(Path, "read_bytes", _forbid_read_bytes)
    src, note = dashboard._format_image_src(
        "huge.png",
        embed_images=True,
        base_dir=tmp_path,
        html_dir=tmp_path,
        embed_budget=[0],
    )
    assert src is None
    assert note and "超过单文件内联体积上限" in note


def test_dashboard_write_atomic_cleans_temp_on_replace_failure(tmp_path, monkeypatch):
    """write_dashboard 走临时文件 + os.replace()，替换失败时清理临时文件且保留旧文件。"""
    out = tmp_path / "dashboard.html"
    out.write_text("OLD_CONTENT", encoding="utf-8")

    def _boom_replace(_src, _dst):
        raise OSError("disk busy")

    monkeypatch.setattr(os, "replace", _boom_replace)
    with pytest.raises(OSError, match="disk busy"):
        dashboard.write_dashboard([], out)

    assert out.read_text(encoding="utf-8") == "OLD_CONTENT"
    assert list(tmp_path.glob(".tmp-*")) == []


def test_dashboard_load_records_tolerates_bad_shapes_and_cli_corrupt_json(tmp_path, capsys):
    """records 非 list / 坏记录安全跳过；JSON 损坏时 CLI 输出 stderr 并返回非 0。"""
    # 1) records 非 list（null / str）
    null_json = tmp_path / "null-records.json"
    null_json.write_text('{"records": null, "cost": "bad"}', encoding="utf-8")
    recs, cost = dashboard._load_records_payload(null_json)
    assert recs == [] and cost is None

    # 2) records 含坏条目与正常条目混合
    mixed_json = tmp_path / "mixed.json"
    mixed_json.write_text(
        json.dumps(
            {
                "records": [
                    "not-a-dict",
                    {"original_selector": "#missing-required-fields"},
                    {
                        "original_selector": "#ok",
                        "new_selector": "#ok2",
                        "strategy": "heuristic",
                        "confidence": 0.9,
                        "root_cause": "not_found",
                        "success": True,
                        "unknown_extra": "ignored",
                    },
                ],
                "cost": {"llm_calls": 1},
            }
        ),
        encoding="utf-8",
    )
    recs2, cost2 = dashboard._load_records_payload(mixed_json)
    assert len(recs2) == 1 and recs2[0].original_selector == "#ok"
    assert cost2 == {"llm_calls": 1}

    # 3) JSON 损坏 → CLI 友好输出 stderr 且返回非 0
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{broken json", encoding="utf-8")
    rc = dashboard.main(["--records", str(corrupt), "--out", str(tmp_path / "out.html")])
    assert rc != 0
    err = capsys.readouterr().err
    assert "解析失败" in err


def test_dashboard_escalation_alignment_blank_trace_and_metrics_escape():
    """success=True 且 escalate=True 不误标为 escalated；空白 trace 不生成命令；分布 key 转义。"""
    rec_weird = HealingRecord(
        "#weird",
        "#ok",
        "heuristic",
        0.9,
        "not_found",
        success=True,
        verified=True,
        escalate=True,
        trace_path="   ",
    )
    html_text = dashboard.render_dashboard([rec_weird])
    row = next(line for line in html_text.splitlines() if "#weird" in line)
    assert 'data-kind="verified"' in row
    assert "需人工（达轮次上限）" not in row
    assert "playwright show-trace" not in html_text
    assert '<div class="num">0</div><div class="label">需人工 (escalated)</div>' in html_text

    # _render_metrics 对非字符串及含特殊字符 key 做 str + html.escape(..., quote=True)
    snap = MetricsSnapshot(
        total=2,
        success=2,
        success_rate=1.0,
        strategy_distribution={123: 1, 'bad"<b>': 1},  # type: ignore[dict-item]
        root_cause_distribution={"x&y": 2},
    )
    m_html = dashboard._render_metrics(snap)
    assert "<li>123：1 次</li>" in m_html
    assert "bad&quot;&lt;b&gt;" in m_html
    assert "x&amp;y" in m_html


# ===========================================================================
# 3. dashboard.py — P2-1 交互体验升级与 JS 结构校验
# ===========================================================================


def test_dashboard_p2_interactions_counts_theme_sort_and_lightbox():
    """校验计数徽章、全部展开/收起、暗色模式、/ 快捷键、排序列头、内存索引防抖与 Lightbox。"""
    records = [
        HealingRecord(
            "#s1",
            "#n1",
            "heuristic",
            0.95,
            "not_found",
            True,
            verified=True,
            round=1,
            defined_at=CallSite("pages/a.py", 12, "click_a", "PageA"),
            test_nodeid="tests/test_a.py::test_one",
            calibration_key="heuristic_v1",
            frame_chain="frame:#outer",
        ),
        HealingRecord("#s2", "#n2", "semantic", 0.72, "covered", True, verified=False, round=2),
        HealingRecord("#s3", None, None, 0.0, "dry_run", False, verified=False, round=1),
        HealingRecord(
            "#s4",
            None,
            None,
            0.0,
            "rounds_exhausted",
            False,
            verified=False,
            round=2,
            escalate=True,
        ),
    ]
    html_text = dashboard.render_dashboard(records)

    # 计数徽章
    assert "全部 (4)" in html_text
    assert "真自愈 (1)" in html_text
    assert "flaky (1)" in html_text
    assert "未成功 (1)" in html_text
    assert "需人工 (1)" in html_text

    # 工具栏与交互控件
    assert 'id="toggle-all-btn"' in html_text and "全部展开" in html_text
    assert 'id="theme-toggle-btn"' in html_text
    assert "prefers-color-scheme: dark" in html_text
    assert 'data-theme="dark"' in html_text

    # 排序列头与 9 列守恒
    thead = re.search(r"<thead><tr>(.*?)</tr></thead>", html_text, re.S)
    assert thead is not None
    assert len(re.findall(r"<th\b", thead.group(1))) == dashboard.TABLE_COLSPAN == 9
    assert 'data-sort="strategy"' in html_text
    assert 'data-sort="conf"' in html_text
    assert 'data-sort="round"' in html_text

    # Lightbox 显式关闭按钮 + 点击背景关闭（点击图片不关闭）
    assert 'id="lightbox-close"' in html_text
    assert "ev.target === dialog" in html_text

    # 内存索引、120ms 防抖、toastTimer 清理、/ 快捷键、箭头切换
    assert "var rowItems = []" in html_text
    assert "}, 120);" in html_text
    assert "clearTimeout(toastTimer)" in html_text
    assert 'ev.key !== "/"' in html_text
    assert 'expanded ? "▾" : "▸"' in html_text
    assert "<script>" not in html_text


# ===========================================================================
# 4. evidence.py — P1-3 解压炸弹拦截、ID 校验、高度锚点裁剪与退化图
# ===========================================================================


def test_evidence_decompression_bomb_rejected_without_raw_fallback(tmp_path, monkeypatch, caplog):
    """Pillow 抛 DecompressionBombError 时告警返回 None，严禁走 _write_raw_fallback 落盘。"""
    from PIL import Image

    raw_png = _make_png(32, 32)
    out_dir = tmp_path / "ev"

    def _raise_bomb(*_args, **_kwargs):
        raise Image.DecompressionBombError("Image size exceeds limit")

    monkeypatch.setattr(Image, "open", _raise_bomb)
    with caplog.at_level(logging.WARNING, logger="selfheal.reporting.evidence"):
        b_res = evidence.save_before_evidence(raw_png, out_dir, "ev-bomb")
        a_res = evidence.save_after_evidence(
            ElementClip(raw_png, 2, 2, 10, 10, 32, 32), out_dir, "ev-bomb"
        )
    assert b_res is None
    assert a_res is None
    assert "解压炸弹" in caplog.text
    assert not out_dir.exists() or list(out_dir.iterdir()) == []


def test_evidence_pixel_limit_rejects_oversized_image_without_fallback(
    tmp_path, monkeypatch, caplog
):
    """超过 MAX_IMAGE_PIXELS 总像素上限直接拒绝，绝不降级写原图。"""
    raw_png = _make_png(100, 100)  # 10,000 pixels
    out_dir = tmp_path / "ev"
    monkeypatch.setattr(evidence, "MAX_IMAGE_PIXELS", 5_000)

    with caplog.at_level(logging.WARNING, logger="selfheal.reporting.evidence"):
        assert evidence.save_before_evidence(raw_png, out_dir, "ev-px") is None
        assert (
            evidence.save_after_evidence(
                ElementClip(raw_png, 10, 10, 20, 20, 100, 100), out_dir, "ev-px"
            )
            is None
        )
    assert "超过安全上限" in caplog.text
    assert not out_dir.exists() or list(out_dir.iterdir()) == []


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "..",
        ".",
        "../evil",
        "sub/ev",
        "sub\\ev",
        "ev id with space",
        "ev:bad",
        "ev*bad",
    ],
)
def test_evidence_rejects_invalid_evidence_id(tmp_path, bad_id, caplog):
    """evidence_id 仅允许 ^[A-Za-z0-9._-]+$（且排除 . / ..），非法值拒绝落盘。"""
    raw_png = _make_png(32, 32)
    out_dir = tmp_path / "ev"
    with caplog.at_level(logging.WARNING, logger="selfheal.reporting.evidence"):
        assert evidence.save_before_evidence(raw_png, out_dir, bad_id) is None
        assert (
            evidence.save_after_evidence(
                ElementClip(raw_png, 2, 2, 10, 10, 32, 32), out_dir, bad_id
            )
            is None
        )
    assert not out_dir.exists() or list(out_dir.iterdir()) == []


@pytest.mark.parametrize(
    ("mode", "color"),
    [
        ("RGBA", (20, 80, 160, 0)),
        ("LA", (40, 0)),
        ("P", (0,)),
    ],
)
def test_evidence_to_rgb_composites_transparency_on_white(mode, color):
    """RGBA / LA / 调色板透明图用 getchannel('A') 贴白底转为 RGB，不发黑。"""
    from PIL import Image

    raw = _make_png(16, 16, color=color, mode=mode)
    with io.BytesIO(raw) as bio, Image.open(bio) as img, evidence._to_rgb(img, Image) as rgb:
        assert rgb.mode == "RGB"
        assert rgb.getpixel((0, 0)) == (255, 255, 255)


def test_evidence_after_crops_tall_clip_anchored_around_highlight_box(tmp_path):
    """细长 After 图按高亮框中心锚点裁剪至 max_height，红框仍保留在最终图中。"""
    from PIL import Image

    # 200x2400 细长白底图，目标高亮框位于底部 y=2100..2160
    tall = _make_png(200, 2400, color=(255, 255, 255))
    clip = ElementClip(
        image_bytes=tall,
        box_x=40.0,
        box_y=2100.0,
        box_width=120.0,
        box_height=60.0,
        clip_width=200.0,
        clip_height=2400.0,
    )
    out = evidence.save_after_evidence(clip, tmp_path, "ev-tall-after", max_height=600)
    assert out is not None
    saved = Path(out)
    assert saved.exists()
    with Image.open(saved) as img:
        assert img.height <= 600
        rgb = img.convert("RGB")
        # 锚点裁剪后高亮框应落在图像中下部，整图必能检出红框像素
        has_red = any(
            r > 170 and g < 110 and b < 110
            for y in range(0, rgb.height, 2)
            for x in range(35, 165, 5)
            for r, g, b in (rgb.getpixel((x, y)),)
        )
        assert has_red, "锚点裁剪后高亮红框缺失"


def test_evidence_1x1_degenerate_image_and_no_assert_encode(tmp_path):
    """1×1 退化图不越界崩溃；_encode_compressed 显式抛 RuntimeError 而非依赖 assert。"""
    from PIL import Image

    tiny = _make_png(1, 1, color=(120, 120, 120))
    clip = ElementClip(tiny, 0.0, 0.0, 1.0, 1.0, 1.0, 1.0)
    out = evidence.save_after_evidence(clip, tmp_path, "ev-1x1")
    assert out is not None and Path(out).exists()

    # 空质量阶梯模拟编码无产出时显式报错（不依赖 python -O 可裁剪的 assert）
    with (
        Image.new("RGB", (8, 8), (0, 0, 0)) as img,
        pytest.raises(RuntimeError, match="未产出有效字节"),
    ):
        evidence._encode_compressed(
            img,
            max_bytes=1,
            quality_ladder=(),
            scale_ladder=(1.0,),
        )


def test_normalize_report_path_supports_optional_base_dir(tmp_path):
    """normalize_report_path 支持自定义 base_dir，省略时仍默认 PROJECT_ROOT。"""
    sub = tmp_path / "reports" / "evidence" / "a.webp"
    sub.parent.mkdir(parents=True)
    sub.write_bytes(b"x")
    assert evidence.normalize_report_path(sub, base_dir=tmp_path) == "reports/evidence/a.webp"
    assert evidence.normalize_report_path(sub) == sub.resolve().as_posix()


# ===========================================================================
# 5. fix_proposals.py — P1-2 原子写、跨进程锁、可选字段与安全转义
# ===========================================================================


def test_fix_proposal_atomic_json_and_optional_calibration_and_frame_chain(tmp_path):
    """可选字段 frame_chain/raw_confidence/is_calibrated 仅非空时写入，且 Markdown 仍严格 6 列。"""
    fix_proposals.write_fix_proposal(
        original_selector="#old",
        new_selector="#new",
        strategy="semantic",
        confidence=0.81,
        page_url="https://demo/page",
        root_cause="not_found",
        verified=True,
        frame_chain="frame:#outer >> frame:#inner",
        raw_confidence=0.92,
        is_calibrated=True,
        output_dir=tmp_path,
    )
    json_files = list((tmp_path / "fix-proposals").glob("*.json"))
    assert len(json_files) == 1
    assert list((tmp_path / "fix-proposals").glob(".tmp-*")) == []

    data = json.loads(json_files[0].read_text(encoding="utf-8"))
    assert data["frame_chain"] == "frame:#outer >> frame:#inner"
    assert data["raw_confidence"] == pytest.approx(0.92)
    assert data["is_calibrated"] is True

    md_lines = (tmp_path / "fix-proposals.md").read_text(encoding="utf-8").splitlines()
    assert len(md_lines) == 3
    row = md_lines[2]
    assert "raw=0.92" in row and "calibrated" in row
    assert "frame:#outer" in row
    assert row.count("|") - row.count("\\|") == 7  # 严格 6 列

    # 未传可选参数时，JSON 不应写入这些键
    sub2 = tmp_path / "plain"
    fix_proposals.write_fix_proposal(
        original_selector="#p1",
        new_selector="#p2",
        strategy="heuristic",
        confidence=0.9,
        page_url="https://demo/p",
        root_cause="not_found",
        verified=True,
        output_dir=sub2,
    )
    plain_data = json.loads(
        next((sub2 / "fix-proposals").glob("*.json")).read_text(encoding="utf-8")
    )
    assert "frame_chain" not in plain_data
    assert "raw_confidence" not in plain_data
    assert "is_calibrated" not in plain_data


@pytest.mark.parametrize("bad_conf", [None, "not-a-number", float("nan"), float("inf"), True])
def test_fix_proposals_safe_confidence_normalization(tmp_path, bad_conf):
    """confidence 为 None / 非数值 / nan / inf / bool 时安全归一为 0.0 不崩溃。"""
    fix_proposals.write_fix_proposal(
        original_selector="#c",
        new_selector="#d",
        strategy="heuristic",
        confidence=bad_conf,
        page_url="https://demo",
        root_cause="not_found",
        verified=True,
        output_dir=tmp_path,
    )
    fix_proposals.append_review_proposal(
        original_selector="#c",
        new_selector="#d",
        confidence=bad_conf,
        page_url="https://demo",
        strategy="semantic",
        reason="low_sim",
        output_dir=tmp_path,
    )
    md = (tmp_path / "fix-proposals.md").read_text(encoding="utf-8")
    rq = (tmp_path / "review-queue.md").read_text(encoding="utf-8")
    assert "| 0.00 |" in md
    assert "sim=0.00" in rq


def test_fix_proposals_html_escape_non_str_amp_and_trailing_backslash():
    """html_escape 兼容非字符串、& 与末尾反斜杠，不破坏 Markdown 表格结构。"""
    assert fix_proposals.html_escape(None) == ""
    assert fix_proposals.html_escape(42) == "42"
    assert fix_proposals.html_escape("a & b <tag>") == "a &amp; b &lt;tag&gt;"
    assert fix_proposals.html_escape("line1\r\nline2\nline3") == "line1 line2 line3"
    escaped_tail = fix_proposals.html_escape("C:\\dir\\")
    assert escaped_tail == "C:\\\\dir\\\\"
    # 末尾偶数反斜杠后紧接 | 不会把表格分隔符转义掉
    escaped_pipe = fix_proposals.html_escape("a\\|b")
    assert escaped_pipe == "a\\\\\\|b"


def test_fix_proposals_concurrent_writes_and_lock_fallback(tmp_path, monkeypatch):
    """多线程并发写 fix-proposals.md 与 review-queue.md 表头唯一且零丢行；锁异常优雅降级。"""

    def _worker(idx: int) -> None:
        fix_proposals.write_fix_proposal(
            original_selector=f"#orig-{idx}",
            new_selector=f"#new-{idx}",
            strategy="heuristic",
            confidence=0.88,
            page_url="https://demo",
            root_cause="not_found",
            verified=True,
            output_dir=tmp_path,
        )
        fix_proposals.append_review_proposal(
            original_selector=f"#r-{idx}",
            new_selector=f"#rn-{idx}",
            confidence=0.65,
            page_url="https://demo",
            strategy="semantic",
            reason="below_threshold",
            output_dir=tmp_path,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(_worker, range(12)))

    md_lines = (tmp_path / "fix-proposals.md").read_text(encoding="utf-8").splitlines()
    assert md_lines[0] == "| 时间 | 原定位器 | 新定位器 | 策略 | 置信度 | 校验 |"
    assert sum(1 for line in md_lines if line.startswith("| 时间 |")) == 1
    assert len(md_lines) == 2 + 12

    rq_lines = (tmp_path / "review-queue.md").read_text(encoding="utf-8").splitlines()
    assert len(rq_lines) == 12

    # 模拟跨进程文件锁失败时降级到线程锁，仍能正常追加
    sub = tmp_path / "fallback"
    if os.name == "nt":
        import msvcrt

        monkeypatch.setattr(
            msvcrt, "locking", lambda *_a, **_k: (_ for _ in ()).throw(OSError("no lock"))
        )
    fix_proposals.append_review_proposal(
        original_selector="#fb",
        new_selector="#fb2",
        confidence=0.5,
        page_url="https://demo",
        strategy="semantic",
        reason="test",
        output_dir=sub,
    )
    assert "#fb → #fb2" in (sub / "review-queue.md").read_text(encoding="utf-8")


# ===========================================================================
# 6. hooks.py & allure_bridge.py — P1-8 & P2-3
# ===========================================================================


def test_hooks_cost_summary_takes_max_of_attempts_and_calls():
    """混用原生/韧性客户端或 xdist 合并时，请求数取 max(attempts, calls) 不少计费。"""
    reporter = HealingReporter()
    reporter.stats = {
        "llm_calls": 5,
        "llm_attempts": 2,  # 少于 calls，旧实现只取 attempts=2 会少计费
        "vlm_calls": 3,
        "vlm_attempts": None,  # type: ignore[dict-item]
    }
    cost = reporter.cost_summary()
    assert cost["llm_calls"] == 5
    assert cost["vlm_calls"] == 3
    assert cost["total_cost"] == round(5 * 0.02 + 3 * 0.05, 4)


def test_hooks_attach_allure_attaches_existing_images_and_isolates_failures(tmp_path, monkeypatch):
    """Before/After 图片存在时顺带 attach_file，无图片无副作用，异常不影响记录。"""
    before = tmp_path / "ev-before.webp"
    after = tmp_path / "ev-after.jpg"
    before.write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
    after.write_bytes(b"\xff\xd8\xff\xe0")

    json_calls: list[dict] = []
    file_calls: list[tuple[str, str, object]] = []

    monkeypatch.setattr(
        "selfheal.reporting.hooks.attach_json",
        lambda payload, name="附件": json_calls.append(payload) or True,
    )
    monkeypatch.setattr(
        "selfheal.reporting.hooks.attach_file",
        lambda path, name, type_name="ZIP": file_calls.append((str(path), name, type_name)) or True,
    )

    reporter = HealingReporter()
    reporter.record(
        HealingRecord(
            "#a",
            "#b",
            "heuristic",
            0.9,
            "not_found",
            True,
            before_image=str(before),
            after_image=str(after),
        )
    )
    assert len(json_calls) == 1
    assert len(file_calls) == 2
    assert file_calls[0][1] == "自愈失败现场（Before）" and file_calls[0][2] == "PNG"
    assert file_calls[1][1] == "自愈目标预览（After）" and file_calls[1][2] == "JPG"

    # 无图片 / 缺失文件 → 不产生副作用调用
    file_calls.clear()
    reporter.record(
        HealingRecord(
            "#c",
            "#d",
            "heuristic",
            0.9,
            "not_found",
            True,
            before_image=None,
            after_image=str(tmp_path / "missing.png"),
        )
    )
    assert file_calls == []

    # 图片附着抛异常 → 容错隔离，记录仍正常入库
    def _boom_attach(*_args, **_kwargs):
        raise RuntimeError("allure broken")

    monkeypatch.setattr("selfheal.reporting.hooks.attach_file", _boom_attach)
    reporter.record(
        HealingRecord("#e", "#f", "heuristic", 0.9, "not_found", True, before_image=str(before))
    )
    assert reporter.records[-1].original_selector == "#e"


def test_allure_bridge_escapes_properties_and_handles_non_json_and_dir_path(tmp_path, monkeypatch):
    """environment.properties 转义反斜杠与换行；attach_json 支持 default=str；attach_file 拒绝目录。"""
    settings = types.SimpleNamespace(
        browser=types.SimpleNamespace(channel="C:\\chrome\\bin\nline2", trace=True),
        healing=types.SimpleNamespace(
            enabled=True, confidence_threshold=0.6, early_accept_threshold=0.85
        ),
    )
    results_dir = tmp_path / "allure-results"
    assert allure_bridge.write_environment(results_dir, settings) is True
    content = (results_dir / "environment.properties").read_text(encoding="utf-8")
    assert "Browser.Channel=C:\\\\chrome\\\\bin\\nline2" in content
    # docstring 已更新为 --selfheal-trace/--selfheal-no-trace
    doc = allure_bridge.write_environment.__doc__ or ""
    assert "--selfheal-trace" in doc and "--trace-healing" not in doc

    # attach_json 使用 default=str 序列化 Path / datetime 等非常规 JSON 对象
    captured: dict = {}
    monkeypatch.setattr(
        allure_bridge.allure,
        "attach",
        lambda body, name, attachment_type: captured.update(body=body, name=name),
    )
    now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    assert allure_bridge.attach_json({"path": tmp_path / "a.txt", "at": now}, name="测试") is True
    parsed = json.loads(captured["body"])
    assert parsed["path"].endswith("a.txt")
    assert "2026-01-02" in parsed["at"]


def test_allure_bridge_attach_file_rejects_directory_path(tmp_path, monkeypatch):
    """attach_file 传入目录路径应返回 False，不调用 allure.attach.file 且不抛 IsADirectoryError。"""
    file_called = []
    monkeypatch.setattr(
        allure_bridge.allure.attach, "file", lambda *a, **k: file_called.append((a, k))
    )
    assert allure_bridge.attach_file(tmp_path, name="dir-should-skip") is False
    assert file_called == []

# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""视觉取证后处理与落盘（P1-4：离屏 Pillow 高亮 + WebP 轻量化压缩 + 优雅降级）。

职责边界：
- 唯一接触 Pillow（PIL）的报告层模块；无浏览器依赖、可 100% 离线单测；
- 严禁触碰页面 DOM：高亮框完全由 Pillow 在图像层离屏绘制（无字体依赖的双描边矩形）；
- 魔术字节防线：空字节或单测 fake 字节（如 b"shot"）直接返回 None，绝不污染真实 reports/evidence/；
- 长页面防糊：Before 图先按 max_width=1280 等比缩放，若高度仍 > 1600 则裁剪顶部视口区，不压窄宽度；
- 缺 Pillow 优雅降级：记一次 warning，直接原子落盘原始脱敏/裁剪 PNG（保留遮罩与裁剪语义）；
- xdist 并发安全：uuid12 唯一文件名 + 同目录临时文件 + os.replace() 原子落盘。
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from selfheal.collect.collector import ElementClip
from selfheal.config import PROJECT_ROOT

logger = logging.getLogger(__name__)

# 体积预算反推：20 条 × (45KB Before + 25KB After = 70KB) × 1.333 Base64 ≈ 1.86MB <= 2MB（--embed-images 硬门禁）
BEFORE_MAX_BYTES = 45_000
BEFORE_MAX_WIDTH = 1280
BEFORE_MAX_HEIGHT = 1600

AFTER_MAX_BYTES = 25_000
AFTER_MAX_WIDTH = 960
AFTER_MAX_HEIGHT = 960

# 合理总像素上限防解压炸弹（兼顾 4K 高分长页与内存安全）
MAX_IMAGE_PIXELS = 25_000_000

# evidence_id 安全白名单（防路径穿越与非法文件名字符）
_EVIDENCE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# 缺 Pillow（或编码失败）降级写原始 PNG 时的单图体积上限保护（防超大长图爆盘）
RAW_FALLBACK_MAX_BYTES = 5 * 1024 * 1024

_BEFORE_QUALITY_LADDER = (78, 62, 46, 34)
_BEFORE_SCALE_LADDER = (1.0, 0.85, 0.7)
_AFTER_QUALITY_LADDER = (80, 65, 50, 35)
_AFTER_SCALE_LADDER = (1.0, 0.85, 0.7)

# 双描边高亮色：1px 白外框（深色背景清晰）+ 3px 醒目红内框（浅色背景清晰），零字体依赖
_HIGHLIGHT_OUTER_COLOR = (255, 255, 255)
_HIGHLIGHT_INNER_COLOR = (229, 57, 53)  # #E53935

_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_JPEG_SIG = b"\xff\xd8\xff"

_PILLOW_MISSING_WARNED = False
_WEBP_FALLBACK_WARNED = False


@dataclass(frozen=True)
class SavedEvidence:
    """一次自愈成功/升级后落盘的取证引用集合（直接映射到 HealingRecord 预留字段）。"""

    before_image: str | None = None
    after_image: str | None = None
    trace_path: str | None = None


def detect_image_format(data: bytes | None) -> tuple[str, str] | None:
    """按头字节判定合法图片格式 → ``(ext, mime)``；非合法图片返回 None。"""
    if not data or not isinstance(data, (bytes, bytearray)):
        return None
    head = bytes(data[:12])
    if head[:8] == _PNG_SIG:
        return "png", "image/png"
    if head[:3] == _JPEG_SIG:
        return "jpg", "image/jpeg"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp", "image/webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif", "image/gif"
    return None


def normalize_report_path(
    path: str | Path | None,
    base_dir: str | Path | None = None,
) -> str | None:
    """把位于基准目录内的路径归一化为相对 POSIX 路径，目录外保持绝对 POSIX 路径。

    ``base_dir`` 省略时默认使用 ``PROJECT_ROOT``（向后兼容既有调用点）。
    """
    if not path:
        return None
    raw = str(path).strip()
    if not raw:
        return None
    try:
        resolved = Path(raw).resolve()
        root = Path(base_dir).resolve() if base_dir is not None else PROJECT_ROOT.resolve()
        if resolved.is_relative_to(root):
            return resolved.relative_to(root).as_posix()
        return resolved.as_posix()
    except Exception:  # noqa: BLE001 - 非法路径保持原 POSIX 归一串
        return raw.replace("\\", "/")


def _build_evidence_target(out_dir: Path, evidence_id: str, suffix: str) -> Path | None:
    """校验 evidence_id 与目标路径归属，杜绝目录穿越与非法文件名。"""
    if (
        not isinstance(evidence_id, str)
        or not _EVIDENCE_ID_RE.fullmatch(evidence_id)
        or evidence_id in (".", "..")
    ):
        logger.warning("非法 evidence_id %r，已拒绝取证落盘", evidence_id)
        return None
    resolved_dir = out_dir.resolve()
    target = (resolved_dir / f"{evidence_id}-{suffix}").resolve()
    if not target.is_relative_to(resolved_dir):
        logger.warning("取证目标路径越界（%s 不在 %s 内），已拒绝落盘", target, resolved_dir)
        return None
    return target


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    """同目录临时文件 + os.replace() 原子落盘（防 xdist 多进程读写半成品）。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".tmp-{os.getpid()}-{uuid4().hex[:8]}-{target.name}"
    try:
        tmp.write_bytes(data)
        os.replace(tmp, target)
    except Exception:
        if tmp.exists():
            with contextlib.suppress(OSError):
                tmp.unlink()
        raise


def _load_pillow():
    """惰性导入 Pillow；缺失时全进程仅记一次 warning 并返回 None。"""
    global _PILLOW_MISSING_WARNED
    try:
        from PIL import Image, ImageDraw

        return Image, ImageDraw
    except ImportError:
        if not _PILLOW_MISSING_WARNED:
            _PILLOW_MISSING_WARNED = True
            logger.warning(
                "未安装 Pillow（pip install pillow），取证截图已降级为无画框原始格式落盘"
            )
        return None


def _to_rgb(img, image_cls):
    """把 RGBA / 调色板透明图贴白底转为 RGB，及时释放中间图像句柄。"""
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        with img.convert("RGBA") as rgba, rgba.getchannel("A") as alpha:
            bg = image_cls.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=alpha)
            return bg
    return img.convert("RGB") if img.mode != "RGB" else img.copy()


def _encode_compressed(
    source,
    *,
    max_bytes: int,
    quality_ladder: tuple[int, ...],
    scale_ladder: tuple[float, ...],
) -> tuple[bytes, str]:
    """按 WebP 质量/缩放阶梯压缩至目标预算内；Pillow 无 WebP 编解码器时降级 JPEG。"""
    global _WEBP_FALLBACK_WARNED

    fmt = "WEBP"
    ext = "webp"
    best_data: bytes | None = None
    # 试探当前 Pillow 构建是否支持 WebP；不支持则切 JPEG
    try:
        with BytesIO() as probe:
            source.save(probe, format="WEBP", quality=quality_ladder[0], method=4)
            first_data = probe.getvalue()
        if len(first_data) <= max_bytes:
            return first_data, ext
        best_data = first_data
    except Exception:  # noqa: BLE001 - 某些精简 Pillow 构建未编入 libwebp
        fmt = "JPEG"
        ext = "jpg"
        if not _WEBP_FALLBACK_WARNED:
            _WEBP_FALLBACK_WARNED = True
            logger.warning("当前 Pillow 构建不支持 WebP 编码，取证截图已降级为 JPEG")

    for scale in scale_ladder:
        with contextlib.ExitStack() as stack:
            target = source
            if scale != 1.0:
                size = (max(1, int(source.width * scale)), max(1, int(source.height * scale)))
                target = stack.enter_context(source.resize(size))
            for quality in quality_ladder:
                if fmt == "WEBP" and scale == 1.0 and quality == quality_ladder[0]:
                    continue  # 探测阶段已以相同参数编码并计入 best_data，避免重复编码
                save_kwargs = {"quality": quality}
                if fmt == "WEBP":
                    save_kwargs["method"] = 4
                else:
                    save_kwargs["optimize"] = True
                with BytesIO() as buf:
                    target.save(buf, format=fmt, **save_kwargs)
                    data = buf.getvalue()
                if best_data is None or len(data) < len(best_data):
                    best_data = data
                if len(data) <= max_bytes:
                    return data, ext
    if best_data is None:
        raise RuntimeError("取证图压缩未产出有效字节数据")
    return best_data, ext


def _draw_highlight_box(img, draw_mod, clip: ElementClip) -> None:
    """在 After 局部图上离屏绘制双描边高亮框（自动适配任意 HiDPI/DPR，零字体依赖）。"""
    if clip.clip_width <= 0 or clip.clip_height <= 0 or img.width < 2 or img.height < 2:
        return
    sx = img.width / clip.clip_width
    sy = img.height / clip.clip_height

    max_x = img.width - 1
    max_y = img.height - 1
    x1 = max(0, min(max_x - 1, int(round(clip.box_x * sx))))
    y1 = max(0, min(max_y - 1, int(round(clip.box_y * sy))))
    x2 = max(x1 + 1, min(max_x, int(round((clip.box_x + clip.box_width) * sx))))
    y2 = max(y1 + 1, min(max_y, int(round((clip.box_y + clip.box_height) * sy))))

    draw = draw_mod.Draw(img)
    # 1px 白色外描边（防深色背景红框不显眼）
    ox1 = max(0, x1 - 1)
    oy1 = max(0, y1 - 1)
    ox2 = min(max_x, x2 + 1)
    oy2 = min(max_y, y2 + 1)
    draw.rectangle([ox1, oy1, ox2, oy2], outline=_HIGHLIGHT_OUTER_COLOR, width=1)
    # 3px 醒目红框
    draw.rectangle([x1, y1, x2, y2], outline=_HIGHLIGHT_INNER_COLOR, width=3)


def _write_raw_fallback(target: Path, raw_bytes: bytes, label: str) -> str | None:
    """缺 Pillow 或编码失败时的原图降级落盘（带 5MB 单图上限保护防爆盘）。"""
    if len(raw_bytes) > RAW_FALLBACK_MAX_BYTES:
        logger.warning(
            "%s 原图体积 %d 字节超过降级上限 %d 字节，已跳过落盘",
            label,
            len(raw_bytes),
            RAW_FALLBACK_MAX_BYTES,
        )
        return None
    try:
        _atomic_write_bytes(target, raw_bytes)
        return normalize_report_path(target)
    except Exception:  # noqa: BLE001 - 落盘失败不阻断自愈
        logger.warning("%s 取证原图落盘失败", label, exc_info=True)
        return None


def _check_pixel_limit(img, label: str) -> bool:
    """检查总像素数是否超过上限，超限时记告警并返回 False（防解压炸弹）。"""
    pixels = int(img.width) * int(img.height)
    if pixels > MAX_IMAGE_PIXELS:
        logger.warning(
            "%s 取证图总像素 %d（%dx%d）超过安全上限 %d，已拒绝落盘",
            label,
            pixels,
            img.width,
            img.height,
            MAX_IMAGE_PIXELS,
        )
        return False
    return True


def save_before_evidence(
    raw_bytes: bytes | None,
    evidence_dir: str | Path,
    evidence_id: str,
    *,
    max_bytes: int = BEFORE_MAX_BYTES,
    max_width: int = BEFORE_MAX_WIDTH,
    max_height: int = BEFORE_MAX_HEIGHT,
) -> str | None:
    """将失败瞬间脱敏截图压缩落盘为 Before 取证图（长页先按宽缩放再裁顶部，不压窄宽度）。"""
    fmt_info = detect_image_format(raw_bytes)
    if fmt_info is None or raw_bytes is None:
        return None
    orig_ext, _ = fmt_info
    out_dir = Path(evidence_dir)
    fallback_target = _build_evidence_target(out_dir, evidence_id, f"before.{orig_ext}")
    if fallback_target is None:
        return None

    pil = _load_pillow()
    if pil is None:
        return _write_raw_fallback(fallback_target, raw_bytes, "Before")

    image_cls, _ = pil
    bomb_err = getattr(image_cls, "DecompressionBombError", ())
    try:
        with BytesIO(raw_bytes) as bio, image_cls.open(bio) as img:
            if not _check_pixel_limit(img, "Before"):
                return None
            with contextlib.ExitStack() as stack:
                rgb = stack.enter_context(_to_rgb(img, image_cls))
                # 长页面防糊：仅按 max_width 等比缩放，绝不因高度大把宽度压成细长条；
                # 若缩放后高度仍超过 max_height，则裁剪顶部视口区域保持可读清晰度。
                if rgb.width > max_width:
                    ratio = max_width / float(rgb.width)
                    rgb = stack.enter_context(
                        rgb.resize((max_width, max(1, int(round(rgb.height * ratio)))))
                    )
                if rgb.height > max_height:
                    rgb = stack.enter_context(rgb.crop((0, 0, rgb.width, max_height)))
                encoded, ext = _encode_compressed(
                    rgb,
                    max_bytes=max_bytes,
                    quality_ladder=_BEFORE_QUALITY_LADDER,
                    scale_ladder=_BEFORE_SCALE_LADDER,
                )
        target = _build_evidence_target(out_dir, evidence_id, f"before.{ext}")
        if target is None:
            return None
        _atomic_write_bytes(target, encoded)
        return normalize_report_path(target)
    except bomb_err:
        logger.warning("Before 取证图触发 Pillow 解压炸弹保护，已拒绝落盘", exc_info=True)
        return None
    except Exception:  # noqa: BLE001 - Pillow 异常退回原始合法字节或返回 None
        logger.warning("Before 取证图压缩失败，尝试原图降级落盘", exc_info=True)
        return _write_raw_fallback(fallback_target, raw_bytes, "Before")


def save_after_evidence(
    clip: ElementClip | None,
    evidence_dir: str | Path,
    evidence_id: str,
    *,
    max_bytes: int = AFTER_MAX_BYTES,
    max_width: int = AFTER_MAX_WIDTH,
    max_height: int = AFTER_MAX_HEIGHT,
) -> str | None:
    """将动作前干净局部图经 Pillow 离屏画框 + 高度保护裁剪 + WebP 压缩落盘为 After 取证图。"""
    if clip is None:
        return None
    fmt_info = detect_image_format(clip.image_bytes)
    if fmt_info is None:
        return None
    orig_ext, _ = fmt_info
    out_dir = Path(evidence_dir)
    fallback_target = _build_evidence_target(out_dir, evidence_id, f"after.{orig_ext}")
    if fallback_target is None:
        return None

    pil = _load_pillow()
    if pil is None:
        return _write_raw_fallback(fallback_target, clip.image_bytes, "After")

    image_cls, draw_mod = pil
    bomb_err = getattr(image_cls, "DecompressionBombError", ())
    try:
        with BytesIO(clip.image_bytes) as bio, image_cls.open(bio) as img:
            if not _check_pixel_limit(img, "After"):
                return None
            # 预先计算高亮框垂直中心比例（缩放前后保持不变），用于超长局部图锚点裁剪
            if clip.clip_height > 0:
                center_ratio = max(
                    0.0,
                    min(1.0, (clip.box_y + clip.box_height / 2.0) / float(clip.clip_height)),
                )
            else:
                center_ratio = 0.5
            with contextlib.ExitStack() as stack:
                rgb = stack.enter_context(_to_rgb(img, image_cls))
                # 先在原始（或 DPR 原生）像素坐标系上精确画框，再按需缩放与锚点裁剪，避免坐标误差
                _draw_highlight_box(rgb, draw_mod, clip)
                if rgb.width > max_width:
                    ratio = max_width / float(rgb.width)
                    rgb = stack.enter_context(
                        rgb.resize((max_width, max(1, int(round(rgb.height * ratio)))))
                    )
                if max_height > 0 and rgb.height > max_height:
                    center_y = int(round(rgb.height * center_ratio))
                    top = max(0, min(rgb.height - max_height, center_y - max_height // 2))
                    rgb = stack.enter_context(rgb.crop((0, top, rgb.width, top + max_height)))
                encoded, ext = _encode_compressed(
                    rgb,
                    max_bytes=max_bytes,
                    quality_ladder=_AFTER_QUALITY_LADDER,
                    scale_ladder=_AFTER_SCALE_LADDER,
                )
        target = _build_evidence_target(out_dir, evidence_id, f"after.{ext}")
        if target is None:
            return None
        _atomic_write_bytes(target, encoded)
        return normalize_report_path(target)
    except bomb_err:
        logger.warning("After 取证图触发 Pillow 解压炸弹保护，已拒绝落盘", exc_info=True)
        return None
    except Exception:  # noqa: BLE001 - 画框/压缩失败降级原图落盘
        logger.warning("After 取证图离屏画框或压缩失败，尝试原图降级落盘", exc_info=True)
        return _write_raw_fallback(fallback_target, clip.image_bytes, "After")


def persist_evidence(
    *,
    before_bytes: bytes | None,
    after_clip: ElementClip | None,
    trace_path: str | None,
    evidence_dir: str | Path,
    enabled: bool = True,
) -> SavedEvidence:
    """一次性落盘 Before/After 视觉证据并归一化 trace_path（best-effort，零异常上抛）。"""
    norm_trace = normalize_report_path(trace_path)
    if not enabled:
        return SavedEvidence(before_image=None, after_image=None, trace_path=norm_trace)
    evidence_id = f"ev-{uuid4().hex[:12]}"
    before_path = save_before_evidence(before_bytes, evidence_dir, evidence_id)
    after_path = save_after_evidence(after_clip, evidence_dir, evidence_id)
    return SavedEvidence(before_image=before_path, after_image=after_path, trace_path=norm_trace)

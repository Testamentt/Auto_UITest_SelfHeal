# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""修复建议输出（语义建议 + 修复写回人审清单 + 成本估算）。

- append_review_proposal：L3 语义命中但未达自动采纳阈值 → 追加人审清单（reports/review-queue.md）。
- write_fix_proposal：修复成功后输出「原→新」PR 化建议（Markdown 行 + JSON 文件，**不自动改库**，供人确认后合入）。
- estimate_cost：按 LLM/VLM 调用次数估算费用（默认单价可覆盖）。

全部 best-effort：写失败仅记 warning，绝不阻塞自愈主流程（不静默吞错）。
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import threading
from collections.abc import Iterator, Mapping
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from selfheal.config import PROJECT_ROOT

logger = logging.getLogger(__name__)
_WRITE_LOCK = threading.Lock()

REPORT_DIR = PROJECT_ROOT / "reports"
REVIEW_QUEUE_PATH = REPORT_DIR / "review-queue.md"
FIX_PROPOSALS_DIR = REPORT_DIR / "fix-proposals"
FIX_PROPOSALS_MD = REPORT_DIR / "fix-proposals.md"

# Markdown 表头 + 分隔行（文件不存在/为空时先写，见 write_fix_proposal）
FIX_PROPOSALS_HEADER = (
    "| 时间 | 原定位器 | 新定位器 | 策略 | 置信度 | 校验 |\n|---|---|---|---|---|---|\n"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_confidence(value: Any, default: float = 0.0) -> float:
    """置信度安全数值归一：None / bool / 非数值 / nan / inf 一律回退 default。"""
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _atomic_write_text(target: Path, text: str) -> None:
    """同目录临时文件 + os.replace() 原子落盘（防并发读写半成品 JSON）。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".tmp-{os.getpid()}-{uuid4().hex[:8]}-{target.name}"
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, target)
    except Exception:
        if tmp.exists():
            with contextlib.suppress(OSError):
                tmp.unlink()
        raise


@contextlib.contextmanager
def _interprocess_file_lock(file_obj: Any) -> Iterator[None]:
    """跨进程排他文件锁（Windows msvcrt.locking / POSIX fcntl.flock），异常降级。"""
    locked_kind: str | None = None
    try:
        fd = file_obj.fileno()
        if os.name == "nt":
            import msvcrt

            file_obj.seek(0)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            locked_kind = "nt"
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
            locked_kind = "posix"
    except Exception:  # noqa: BLE001 - 不支持锁的 FS / 替身句柄降级为进程内线程锁
        logger.debug("跨进程文件锁获取失败，已降级为进程内线程锁", exc_info=True)
    try:
        yield
    finally:
        if locked_kind is not None:
            with contextlib.suppress(OSError, ValueError):
                file_obj.flush()
            if locked_kind == "nt":
                with contextlib.suppress(OSError, ValueError):
                    import msvcrt

                    file_obj.seek(0)
                    msvcrt.locking(file_obj.fileno(), msvcrt.LK_UNLCK, 1)
            elif locked_kind == "posix":
                with contextlib.suppress(OSError, ValueError):
                    import fcntl

                    fcntl.flock(file_obj.fileno(), fcntl.LOCK_UN)


def append_review_proposal(
    *,
    original_selector: str,
    new_selector: str,
    confidence: Any,
    page_url: str,
    strategy: str,
    reason: str,
    output_dir: str | Path | None = None,
) -> None:
    """L3：追加一条人审建议（sim 未达自动采纳阈值时调用）。best-effort。"""
    try:
        queue_path = (
            Path(output_dir) / "review-queue.md" if output_dir is not None else REVIEW_QUEUE_PATH
        )
        queue_path.parent.mkdir(parents=True, exist_ok=True)
        conf = _safe_confidence(confidence)
        line = (
            f"- [{_now()}] {original_selector} → {new_selector} "
            f"(sim={conf:.2f}, page={page_url}, strategy={strategy}, reason={reason})\n"
        )
        with (
            _WRITE_LOCK,
            queue_path.open("a+", encoding="utf-8") as f,
            _interprocess_file_lock(f),
        ):
            f.seek(0, 2)
            f.write(line)
            f.flush()
    except Exception:  # noqa: BLE001 - 写建议失败不阻塞流水线
        logger.warning("人审建议写入失败", exc_info=True)


def _serialize_optional(value: Any) -> Any:
    """将 CallSite / LocatorSpec / Mapping 规范化为纯 JSON 安全结构。"""
    if value is None:
        return None
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    if isinstance(value, Mapping):
        return dict(value)
    return value


def write_fix_proposal(
    *,
    original_selector: str,
    new_selector: str,
    strategy: str,
    confidence: Any,
    page_url: str,
    root_cause: str | None,
    verified: bool,
    defined_at: Any = None,
    invoked_at: Any = None,
    test_nodeid: str | None = None,
    locator_kind: str = "css",
    locator_spec: Any = None,
    calibration_key: str | None = None,
    frame_chain: str = "",
    raw_confidence: float | None = None,
    is_calibrated: bool | None = None,
    output_dir: str | Path | None = None,
) -> None:
    """修复成功后输出 PR 化建议（Markdown 行 + JSON 独立文件）。

    只生成建议、**不自动改库/合入**（record["applied"]=False），供人确认后再落地。
    隐私与精简硬边界：
    - 严禁接收或落盘 ``trace_path``（Trace .zip 绝不附进 PR）；
    - 不写入 ``before_image`` / ``after_image``（图片留在 HealingRecord 与看板，不给 PR diff 加噪音）；
    - Markdown 侧保持既有 6 列表头与行格式不变。
    """
    try:
        proposals_dir = (
            Path(output_dir) / "fix-proposals" if output_dir is not None else FIX_PROPOSALS_DIR
        )
        proposals_md = (
            Path(output_dir) / "fix-proposals.md" if output_dir is not None else FIX_PROPOSALS_MD
        )
        proposals_dir.mkdir(parents=True, exist_ok=True)
        # 同一时刻取一次时间（文件名与记录内容一致）；
        # 毫秒精度防"同秒同 selector"文件名覆盖（修复前秒级精度会互相覆盖）。
        now = datetime.now(timezone.utc)
        created_at = now.isoformat(timespec="seconds")
        stamp = now.isoformat(timespec="milliseconds").replace(":", "-").replace("+00:00", "Z")
        orig_text = "" if original_selector is None else str(original_selector)
        safe_name = (
            "".join(c if c.isalnum() or c in "._-" else "_" for c in orig_text)[:60] or "proposal"
        )
        conf = _safe_confidence(confidence)
        frame_chain_clean = str(frame_chain).strip() if frame_chain else ""

        record: dict[str, Any] = {
            "created_at": created_at,
            "original_selector": original_selector,
            "new_selector": new_selector,
            "strategy": strategy,
            "confidence": conf,
            "page_url": page_url,
            "root_cause": root_cause,
            "verified": verified,
            "applied": False,  # 人确认后才改库/合入，默认未应用
            "locator_kind": locator_kind or "css",
        }
        if defined_at is not None:
            record["defined_at"] = _serialize_optional(defined_at)
        if invoked_at is not None:
            record["invoked_at"] = _serialize_optional(invoked_at)
        if test_nodeid is not None:
            record["test_nodeid"] = test_nodeid
        if locator_spec is not None:
            record["locator_spec"] = _serialize_optional(locator_spec)
        if calibration_key is not None:
            record["calibration_key"] = calibration_key
        if frame_chain_clean:
            record["frame_chain"] = frame_chain_clean
        if raw_confidence is not None:
            record["raw_confidence"] = _safe_confidence(raw_confidence)
        if is_calibrated is not None:
            record["is_calibrated"] = bool(is_calibrated)

        _atomic_write_text(
            proposals_dir / f"{stamp}-{uuid4().hex[:6]}-{safe_name}.json",
            json.dumps(record, ensure_ascii=False, indent=2),
        )

        # Markdown 保持严格 6 列：仅当传了可选校准/帧链字段时追加紧凑说明，不破坏既有单测格式
        conf_cell = f"{conf:.2f}"
        conf_notes: list[str] = []
        if raw_confidence is not None:
            conf_notes.append(f"raw={_safe_confidence(raw_confidence):.2f}")
        if is_calibrated is not None:
            conf_notes.append("calibrated" if is_calibrated else "uncalibrated")
        if conf_notes:
            conf_cell = f"{conf_cell} ({', '.join(conf_notes)})"

        verify_cell = "✅ 真自愈" if verified else "⚠️ flaky"
        if frame_chain_clean:
            verify_cell = f"{verify_cell} [iframe: {html_escape(frame_chain_clean)}]"

        row_line = (
            f"| {created_at} | {html_escape(original_selector)} | {html_escape(new_selector)} | "
            f"{html_escape(strategy)} | {conf_cell} | {verify_cell} |\n"
        )
        proposals_md.parent.mkdir(parents=True, exist_ok=True)
        with (
            _WRITE_LOCK,
            proposals_md.open("a+", encoding="utf-8") as f,
            _interprocess_file_lock(f),
        ):
            f.seek(0, 2)
            if f.tell() == 0:
                f.write(FIX_PROPOSALS_HEADER)
            f.write(row_line)
            f.flush()
    except Exception:  # noqa: BLE001 - 写建议失败不阻塞流水线
        logger.warning("修复建议写入失败", exc_info=True)


def html_escape(text: Any) -> str:
    """转义 Markdown 表格中的反斜杠、竖线、&、尖括号与换行，避免破坏表格或注入标记。"""
    raw = "" if text is None else str(text)
    return (
        raw.replace("\r\n", " ")
        .replace("\r", " ")
        .replace("\n", " ")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("\\", "\\\\")
        .replace("|", "\\|")
    )


# 成本估算：调用单价（元/次，粗略默认值，可按 provider 覆盖）
_DEFAULT_UNIT_COST = {"llm": 0.02, "vlm": 0.05}


def estimate_cost(llm_calls: int = 0, vlm_calls: int = 0, *, unit_cost: dict | None = None) -> dict:
    """按调用次数估算费用（默认单价可覆盖）。纯函数、零副作用、可单测。"""
    costs = {**_DEFAULT_UNIT_COST, **(unit_cost or {})}
    llm_cost = llm_calls * float(costs.get("llm", 0.0))
    vlm_cost = vlm_calls * float(costs.get("vlm", 0.0))
    return {
        "llm_calls": llm_calls,
        "vlm_calls": vlm_calls,
        "llm_cost": round(llm_cost, 4),
        "vlm_cost": round(vlm_cost, 4),
        "total_cost": round(llm_cost + vlm_cost, 4),
    }

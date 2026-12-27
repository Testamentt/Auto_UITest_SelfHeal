# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""自愈修复简报：把 `reports/healing-records.json` 渲染成一份可交给人审的简报。

背景：单条自愈的审计字段散落在 JSON/Allure/看板里，人审时要来回翻。本脚本按
「一课一岗」的可读字段（模块/层/阶段/分类/轮次/旧→新/依据/缓存/复跑命令/残余风险）
把一次会话的自愈记录汇总成一页 Markdown。

**只读渲染，不进自愈链路**：不改 `HealingRecord`、不改 `fix_proposals`，也不回写任何
业务数据；数据缺什么就如实写「未采集」，不替调用方编造。

用法：
    python scripts/heal_brief.py
    python scripts/heal_brief.py --records reports/healing-records.json --out reports/heal-brief.md
    python scripts/heal_brief.py --rerun-cmd 'pytest tests/e2e/test_healing_flow.py -v'
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RECORDS = ROOT / "reports" / "healing-records.json"
DEFAULT_OUT = ROOT / "reports" / "heal-brief.md"

# 引擎的轮次上限（修根 → 修叶，两档硬编码；改动时同步本常量）
MAX_ROUNDS = 2

_UNCOLLECTED = "未采集（数据模型未包含）"
_BACKTICK_RUN_RE = re.compile(r"`+")


def _safe_int(value: Any, default: int = 0) -> int:
    """安全解析整数（bool / NaN / Inf / 非法类型均回落 default）。"""
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    return int(parsed)


def _safe_float(value: Any, default: float = 0.0) -> float:
    """安全解析浮点数（bool / NaN / Inf / 非法类型均回落 default）。"""
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def _escape_cell(text: Any) -> str:
    """转义 Markdown 表格单元格中的换行与竖线，防破坏表格结构。"""
    raw = "" if text is None else str(text)
    return raw.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("|", "\\|")


def _md_code(text: Any) -> str:
    """将单元格代码片段安全包装为 Markdown 行内代码（兼容含反引号与竖线/换行）。"""
    escaped = _escape_cell(text)
    runs = _BACKTICK_RUN_RE.findall(escaped)
    if not runs:
        return f"`{escaped}`"
    delim = "`" * (max(len(r) for r in runs) + 1)
    if escaped.startswith("`") or escaped.endswith("`"):
        return f"{delim} {escaped} {delim}"
    return f"{delim}{escaped}{delim}"


def load_records(path: str | Path) -> tuple[list[dict], dict | None]:
    """读 healing-records.json → (records, cost)；文件缺失/损坏抛 FileNotFoundError/ValueError。"""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"找不到自愈记录文件：{p}")
    try:
        payload = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"自愈记录不是合法 JSON：{p}（{exc}）") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"自愈记录顶层应为 JSON 对象：{p}（实得 {type(payload).__name__}）")
    raw_records = payload.get("records")
    if not isinstance(raw_records, list):
        raise ValueError(f"自愈记录缺少 records 数组：{p}")
    records = [r for r in raw_records if isinstance(r, dict)]
    cost = payload.get("cost")
    return records, cost if isinstance(cost, dict) else None


def _is_escalated(rec: dict) -> bool:
    """与 metrics.compute_metrics 口径对齐：仅失败且 escalate=True 算升级人工。"""
    return bool(not rec.get("success") and rec.get("escalate"))


def _classify(rec: dict) -> str:
    """失败分类：本项目只对定位超时进自愈，非定位类不会产生记录（见 architecture 失败分类）。"""
    if _is_escalated(rec):
        return "定位类（两轮闭环均未修回，已升级人工）"
    root = str(rec.get("root_cause") or "unknown")
    if root.startswith("heal_internal"):
        return f"自愈内部异常（{_escape_cell(root)}）"
    return f"定位类（根因：{_escape_cell(root)}）"


def _residual_risk(rec: dict) -> str:
    if _is_escalated(rec):
        return "未修回：需人工改定位后再跑（不要改断言）"
    if rec.get("success") and not rec.get("verified", True):
        return "flaky：修复后原定位器已恢复可用，可能是偶发；勿按真自愈计入指标"
    if rec.get("success"):
        return "低：修复后原定位器仍不可用（真自愈），已沉淀知识库"
    return "中：本次未成功，未沉淀"


def _site_info(raw: Any) -> tuple[str, int, str | None] | None:
    if not isinstance(raw, dict):
        return None
    file_path = str(raw.get("file") or "").strip()
    line = _safe_int(raw.get("line"), 0)
    cls_name = raw.get("class_name")
    if not file_path and not line:
        return None
    return file_path, line, str(cls_name) if cls_name else None


def _module_cell(rec: dict) -> str:
    def_site = _site_info(rec.get("defined_at"))
    inv_site = _site_info(rec.get("invoked_at"))
    site = def_site or inv_site
    if site is None:
        return f"{_UNCOLLECTED}（POM / keyword 由测试层决定，记录未带）"
    locator_kind = str(rec.get("locator_kind") or "css")
    return _escape_cell(f"{site[0]} · {locator_kind}")


def _page_layer_cell(rec: dict) -> str:
    def_site = _site_info(rec.get("defined_at"))
    inv_site = _site_info(rec.get("invoked_at"))
    if def_site is None and inv_site is None:
        return f"{_UNCOLLECTED}（记录未带 page 对象名）"
    cls_name = (def_site[2] if def_site else None) or (inv_site[2] if inv_site else None)
    loc_parts: list[str] = []
    if def_site is not None:
        loc_parts.append(f"定义 {def_site[0]}:{def_site[1]}")
    if inv_site is not None:
        loc_parts.append(f"触发 {inv_site[0]}:{inv_site[1]}")
    trace_str = " → ".join(loc_parts)
    return _escape_cell(f"{cls_name} · {trace_str}" if cls_name else trace_str)


def _stage_cell(rec: dict) -> str:
    nodeid = rec.get("test_nodeid")
    if nodeid:
        return _escape_cell(nodeid)
    return "smoke / formal 由用例数据决定，记录未带"


def _frame_chain_text(raw: Any) -> str:
    """规范化 iframe 帧链展示文本（空则返回空串）。"""
    if isinstance(raw, (list, tuple)):
        parts = [str(p).strip() for p in raw if str(p).strip()]
        return " > ".join(parts)
    if isinstance(raw, str):
        return raw.strip()
    return ""


def render_brief(
    records: list[dict],
    cost: dict | None = None,
    *,
    rerun_cmd: str = 'pytest -m "e2e and not booking and not live and not ab"',
) -> str:
    """把记录渲染为 Markdown 简报（纯函数，便于单测；对畸形记录与脏字段容错）。"""
    valid_records = [r for r in records if isinstance(r, dict)]
    total = len(valid_records)
    success = sum(1 for r in valid_records if r.get("success"))
    escalated = sum(1 for r in valid_records if _is_escalated(r))
    flaky = sum(1 for r in valid_records if r.get("success") and not r.get("verified", True))
    lines = [
        "# 自愈修复简报",
        "",
        "> 数据源：`reports/healing-records.json`（一次会话的自愈记录）· 只读渲染，不改任何业务数据",
        "> 字段缺失处如实写「未采集」，不替记录补编造值。",
        "",
        "## 汇总",
        "",
        "| 指标 | 值 |",
        "| --- | --- |",
        f"| 自愈记录数 | {total} |",
        f"| 成功 | {success} |",
        f"| 真自愈 / flaky | {success - flaky} / {flaky} |",
        f"| 达轮次上限转人工 | {escalated} |",
    ]
    if isinstance(cost, dict) and cost:
        lines.append(
            f"| 模型调用 / 估算费用 | LLM {_safe_int(cost.get('llm_calls'))} 次 / "
            f"VLM {_safe_int(cost.get('vlm_calls'))} 次 / "
            f"¥{_safe_float(cost.get('total_cost')):.4f} |"
        )
    lines += ["", "## 明细", ""]
    if not valid_records:
        lines.append("（本次会话没有自愈记录）")
        return "\n".join(lines) + "\n"

    for i, rec in enumerate(valid_records, 1):
        round_no = _safe_int(rec.get("round"), 1)
        if round_no < 1:
            round_no = 1
        conf_val = _safe_float(rec.get("confidence"), 0.0)
        orig_sel = rec.get("original_selector")
        new_sel = rec.get("new_selector")
        heading_orig = _escape_cell(orig_sel if orig_sel is not None else "?")
        heading_new = _escape_cell(new_sel or "（无）")
        strat_text = _md_code(rec.get("strategy") or "—")
        cal_key = str(rec.get("calibration_key") or "").strip()
        basis_cell = (
            f"策略 {strat_text}（校准桶 {_md_code(cal_key)}），置信度 {conf_val:.2f}"
            if cal_key
            else f"策略 {strat_text}，置信度 {conf_val:.2f}"
        )
        frame_chain = _frame_chain_text(rec.get("frame_chain"))
        item_lines = [
            f"### {i}. {heading_orig} → {heading_new}",
            "",
            "| 字段 | 值 |",
            "| --- | --- |",
            f"| 模块 / 写法 | {_module_cell(rec)} |",
            f"| Page 或层 | {_page_layer_cell(rec)} |",
            f"| 失败阶段 | {_stage_cell(rec)} |",
            f"| 失败分类 | {_classify(rec)} |",
            f"| 轮次 | 第 {round_no} / {MAX_ROUNDS} 轮 |",
            f"| 旧定位 | {_md_code(orig_sel if orig_sel is not None else '')} |",
            f"| 新定位 | {_md_code(new_sel or '（无）')} |",
            f"| 依据 | {basis_cell} |",
        ]
        if frame_chain:
            item_lines.append(f"| 帧链（iframe） | {_md_code(frame_chain)} |")
        item_lines += [
            f"| 缓存是否已写入 | {'已沉淀知识库' if rec.get('success') and not _is_escalated(rec) else '未写入（失败/升级不沉淀）'} |",
            f"| 复跑命令 | {_md_code(rerun_cmd)} |",
            f"| 残余风险 | {_residual_risk(rec)} |",
            "",
        ]
        lines += item_lines
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="把自愈记录渲染成一页修复简报")
    parser.add_argument("--records", default=str(DEFAULT_RECORDS), help="healing-records.json 路径")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="简报输出路径")
    parser.add_argument(
        "--rerun-cmd",
        default='pytest -m "e2e and not booking and not live and not ab"',
        help="简报里展示的复跑命令",
    )
    args = parser.parse_args(argv)

    try:
        records, cost = load_records(args.records)
    except (FileNotFoundError, ValueError) as exc:
        print(f"{exc}")
        return 1

    report = render_brief(records, cost, rerun_cmd=args.rerun_cmd)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    print(report)
    print(f"简报已写入 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

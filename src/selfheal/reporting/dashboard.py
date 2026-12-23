# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""自愈看板 —— 指标摘要 + 轻量视觉取证审计台（零外部前端依赖）。

消费 reporter.records：顶部渲染量化指标（自愈总数/成功率/策略分布/根因分布），
下方渲染自愈过程审计表与可展开取证抽屉（Before 失败现场图 + After 动作前目标预览 +
源码归因坐标 + 只读 `playwright show-trace` 一键复制命令）。

- 默认采用相对路径外链图片（20 条带图记录 < 100KB），Windows 跨盘符 `relpath`
  抛 `ValueError` 时自动回退 `as_uri()`（跨盘/跨机器单文件分发推荐使用 `--embed-images`）；
- `--embed-images` / `embed_images=True` 将 WebP/PNG 以 data URI 内联为单文件版（<= 2MB）；
- 字段经 `html.escape(..., quote=True)` 转义，成本字段经 `_safe_number`/`_safe_count` 归一。

CLI 用法：
    python -m selfheal.reporting.dashboard \\
        --records reports/healing-records.json \\
        --out reports/dashboard-standalone.html \\
        --embed-images
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import html
import json
import math
import os
import re
import shlex
import sys
from dataclasses import fields
from pathlib import Path
from typing import Any
from uuid import uuid4

from selfheal.config import PROJECT_ROOT
from selfheal.contracts import CallSite
from selfheal.reporting.evidence import detect_image_format
from selfheal.reporting.hooks import HealingRecord
from selfheal.reporting.metrics import MetricsSnapshot, compute_metrics

# 审计主表固定列数（展开按钮 + 原定位器 + 新定位器 + 策略 + 置信度 + 根因 + 轮次 + 类型 + 结果）；
# 空表占位行与展开详情行统一引用本常量，保证 colspan 与 <thead> 列数严格对齐不撑歪布局。
TABLE_COLSPAN = 9

# --embed-images 单文件内联图片累计字节上限（防大批量或原图降级导致超大 HTML 爆内存）
EMBED_MAX_TOTAL_BYTES = 2_000_000

_RECORD_FIELD_NAMES = frozenset(f.name for f in fields(HealingRecord))
_SCHEME_PREFIX_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_WINDOWS_DRIVE_RE = re.compile(r"^[a-zA-Z]:[\\/]")


def _safe_number(value: Any, default: float = 0.0) -> float:
    """成本字段安全取数：None / 缺键 / 非数值 / nan / inf 一律回 default。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _safe_count(value: Any) -> int:
    """调用次数安全取整：走 _safe_number，非数值/None → 0。"""
    return int(_safe_number(value))


def _resolve_image_file(raw_path: str, base_dir: Path) -> Path:
    """把记录中的图片路径解析为磁盘路径（统一 resolve 归一化防 `..` 穿越）。"""
    candidate = Path(raw_path)
    if candidate.is_absolute():
        return candidate.resolve()
    return (base_dir / candidate).resolve()


def _is_within_allowed_roots(resolved: Path, base_dir: Path, html_dir: Path | None) -> bool:
    """路径穿越防线：仅允许读取位于 base_dir 或 html_dir 内的文件。"""
    resolved = resolved.resolve()
    roots = [base_dir.resolve()]
    if html_dir is not None:
        roots.append(html_dir.resolve())
    return any(resolved.is_relative_to(root) for root in roots)


def _format_image_src(
    raw_path: str | None,
    *,
    embed_images: bool,
    base_dir: Path,
    html_dir: Path | None,
    embed_budget: list[int] | None = None,
) -> tuple[str | None, str | None]:
    """生成 `<img src>` 或返回降级占位原因 → ``(src, fallback_note)``。

    - 入口拦截 `//`、`\\\\`、控制字符与非法协议前缀（如 `javascript:`、`data:`、`http:` 等），
      仅放行本地相对路径或合法 Windows 盘符绝对路径（`C:\\...` / `C:/...`）；
    - ``embed_images=False``：优先输出相对 ``html_dir`` 的 POSIX 外链路径；
      Windows 跨盘符（如 C: 与 E:）下 ``os.path.relpath`` 会抛 ``ValueError``，
      自动回退 ``resolved.as_uri()``（跨机器/跨盘符分享推荐开启 ``--embed-images``）。
    - ``embed_images=True``：严格校验路径位于允许根目录内，先按 ``stat().st_size`` 预判
      ``EMBED_MAX_TOTAL_BYTES`` 预算（超限直接跳过不读盘），再校魔术字节后内联。
    """
    if not raw_path or not str(raw_path).strip():
        return None, None
    cleaned = str(raw_path).strip()
    if any(ord(ch) < 32 for ch in cleaned):
        return None, "图片路径含非法控制字符，已拒绝加载"
    if cleaned.startswith(("//", "\\\\")):
        return None, f"非法网络/UNC 图片路径，已拒绝加载（{cleaned}）"
    if _SCHEME_PREFIX_RE.match(cleaned) and not _WINDOWS_DRIVE_RE.match(cleaned):
        return None, f"非法图片协议前缀，已拒绝加载（{cleaned}）"

    resolved = _resolve_image_file(cleaned, base_dir)
    if embed_images:
        if not _is_within_allowed_roots(resolved, base_dir, html_dir):
            return None, f"图片路径越界，已拒绝内联（{cleaned}）"
        if not resolved.is_file():
            return None, f"图片文件不可用（{cleaned}）"
        try:
            st_size = resolved.stat().st_size
        except OSError:
            return None, f"图片读取失败（{cleaned}）"
        est_b64_len = 4 * ((st_size + 2) // 3)
        if embed_budget is not None and embed_budget[0] + est_b64_len > EMBED_MAX_TOTAL_BYTES:
            return None, f"超过单文件内联体积上限（2MB），已跳过内联（{cleaned}）"
        try:
            data = resolved.read_bytes()
        except OSError:
            return None, f"图片读取失败（{cleaned}）"
        fmt = detect_image_format(data)
        if fmt is None:
            return None, f"非合法图片文件，已拒绝内联（{cleaned}）"
        b64_len = 4 * ((len(data) + 2) // 3)
        if embed_budget is not None:
            if embed_budget[0] + b64_len > EMBED_MAX_TOTAL_BYTES:
                return None, f"超过单文件内联体积上限（2MB），已跳过内联（{cleaned}）"
            embed_budget[0] += b64_len
        mime = fmt[1]
        b64 = base64.b64encode(data).decode("ascii")
        return f"data:{mime};base64,{b64}", None

    ref_dir = html_dir
    if ref_dir is None:
        # 直接调 render_dashboard(...) 未传 html_dir 时，若图片在 reports/ 下则默认按 reports/
        # 作为看板输出目录计算相对路径（与默认 reports/dashboard.html 同构），否则按 base_dir。
        norm = cleaned.replace("\\", "/")
        ref_dir = (base_dir / "reports").resolve() if norm.startswith("reports/") else base_dir
    try:
        rel = os.path.relpath(resolved, ref_dir).replace("\\", "/")
        return rel, None
    except ValueError:
        # Windows 跨盘符无法计算相对路径 → 回退 file:// URI（便携单文件建议用 --embed-images）
        return resolved.as_uri(), None


def _format_call_site(site: CallSite | None) -> str:
    if site is None or (not site.file and not site.line):
        return "未采集"
    loc = f"{site.file}:{site.line}" if site.line else site.file
    owner = ".".join(part for part in (site.class_name, site.function) if part)
    return f"{loc}（{owner}）" if owner else loc


def _render_evidence_card(
    title: str,
    raw_path: str | None,
    *,
    embed_images: bool,
    base_dir: Path,
    html_dir: Path | None,
    empty_hint: str,
    embed_budget: list[int] | None = None,
) -> str:
    src, note = _format_image_src(
        raw_path,
        embed_images=embed_images,
        base_dir=base_dir,
        html_dir=html_dir,
        embed_budget=embed_budget,
    )
    esc_title = html.escape(title, quote=True)
    if src:
        esc_src = html.escape(src, quote=True)
        body = (
            f'<img class="ev-img" src="{esc_src}" loading="lazy" '
            f'alt="{esc_title}" title="点击放大查看">'
        )
    else:
        esc_hint = html.escape(note or empty_hint, quote=True)
        body = f'<div class="ev-empty">{esc_hint}</div>'
    return f'<div class="ev-card"><div class="ev-head">{esc_title}</div>{body}</div>'


def _render_detail_row(
    idx: int,
    rec: HealingRecord,
    *,
    embed_images: bool,
    base_dir: Path,
    html_dir: Path | None,
    embed_budget: list[int] | None = None,
) -> str:
    """渲染审计行的可展开取证对比抽屉（严格占满 TABLE_COLSPAN 列）。"""
    defined = html.escape(_format_call_site(rec.defined_at), quote=True)
    invoked = html.escape(_format_call_site(rec.invoked_at), quote=True)
    nodeid = html.escape(str(rec.test_nodeid or "未采集"), quote=True)
    locator_kind = html.escape(str(rec.locator_kind or "css"), quote=True)
    cal_key = html.escape(str(rec.calibration_key or rec.strategy or "—"), quote=True)
    frame_chain_raw = str(getattr(rec, "frame_chain", "") or "").strip()
    frame_meta_html = (
        f'<div class="meta-wide"><span>iframe 帧链：</span><code>{html.escape(frame_chain_raw, quote=True)}</code></div>'
        if frame_chain_raw
        else ""
    )

    before_card = _render_evidence_card(
        "失败现场（Before 脱敏图）",
        rec.before_image,
        embed_images=embed_images,
        base_dir=base_dir,
        html_dir=html_dir,
        empty_hint="未采集（高风险页豁免、关闭取证或无截图）",
        embed_budget=embed_budget,
    )
    after_card = _render_evidence_card(
        "命中目标预览（动作前采集）",
        rec.after_image,
        embed_images=embed_images,
        base_dir=base_dir,
        html_dir=html_dir,
        empty_hint="无目标预览（未生成新定位器或元素不可见）",
        embed_budget=embed_budget,
    )

    raw_trace = str(rec.trace_path).strip() if rec.trace_path is not None else ""
    if raw_trace:
        cmd = f"playwright show-trace {shlex.quote(raw_trace)}"
        esc_cmd = html.escape(cmd, quote=True)
        trace_html = (
            '<div class="trace-bar">'
            '<span class="trace-label">Playwright Trace（仅本地只读回放，绝不附进 PR）：</span>'
            f'<code class="trace-cmd">{esc_cmd}</code>'
            f'<button type="button" class="copy-cmd-btn" data-copy="{esc_cmd}">复制回放命令</button>'
            "</div>"
        )
    else:
        trace_html = (
            '<div class="trace-bar muted">'
            "Playwright Trace：未录制（运行 pytest --selfheal-trace 可启用）"
            "</div>"
        )

    return (
        f'<tr class="detail-row" data-detail-for="{idx}" hidden>'
        f'<td colspan="{TABLE_COLSPAN}">'
        '<div class="detail-box">'
        '<div class="meta-grid">'
        f"<div><span>定位器写法：</span><code>{locator_kind}</code></div>"
        f"<div><span>校准分桶：</span><code>{cal_key}</code></div>"
        f"<div><span>定义点 (defined_at)：</span><code>{defined}</code></div>"
        f"<div><span>触发点 (invoked_at)：</span><code>{invoked}</code></div>"
        f'<div class="meta-wide"><span>测试用例：</span><code>{nodeid}</code></div>'
        f"{frame_meta_html}"
        "</div>"
        f'<div class="ev-grid">{before_card}{after_card}</div>'
        f"{trace_html}"
        "</div></td></tr>"
    )


def _render_metrics(metrics: MetricsSnapshot) -> str:
    """渲染指标摘要区（成功率卡片 + 真自愈/flaky + 策略分布 + 根因分布）。"""
    rate = metrics.success_rate
    strategy_items = (
        "".join(
            f"<li>{html.escape(str(k), quote=True)}：{v} 次</li>"
            for k, v in sorted(metrics.strategy_distribution.items(), key=lambda kv: str(kv[0]))
        )
        or "<li>（无）</li>"
    )
    rootcause_items = (
        "".join(
            f"<li>{html.escape(str(k), quote=True)}：{v} 次</li>"
            for k, v in sorted(metrics.root_cause_distribution.items(), key=lambda kv: str(kv[0]))
        )
        or "<li>（无）</li>"
    )
    return f"""<div class="metrics">
  <div class="card"><div class="num">{metrics.total}</div><div class="label">自愈总数</div></div>
  <div class="card"><div class="num">{metrics.success}</div><div class="label">成功次数</div></div>
  <div class="card"><div class="num">{rate:.0%}</div><div class="label">自愈成功率</div></div>
  <div class="card"><div class="num">{metrics.verified}</div><div class="label">真自愈 (verified)</div></div>
  <div class="card"><div class="num">{metrics.flaky}</div><div class="label">flaky 侥幸通过</div></div>
  <div class="card"><div class="num">{metrics.escalated}</div><div class="label">需人工 (escalated)</div></div>
</div>
<div class="dist">
  <div class="panel"><h3>策略命中分布</h3><ul>{strategy_items}</ul></div>
  <div class="panel"><h3>根因分布</h3><ul>{rootcause_items}</ul></div>
</div>"""


def _render_cost(cost: dict) -> str:
    """多模态成本卡片（LLM/VLM 调用次数 + 重试/熔断 + 估算费用）。"""
    retries = _safe_count(cost.get("llm_retries")) + _safe_count(cost.get("vlm_retries"))
    circuit_open = _safe_count(cost.get("circuit_open"))
    return f"""<div class="metrics">
  <div class="card"><div class="num">{_safe_count(cost.get("llm_calls"))}</div><div class="label">LLM 调用次数</div></div>
  <div class="card"><div class="num">{_safe_count(cost.get("vlm_calls"))}</div><div class="label">VLM 调用次数</div></div>
  <div class="card"><div class="num">{retries}</div><div class="label">重试次数</div></div>
  <div class="card"><div class="num">{circuit_open}</div><div class="label">熔断短路</div></div>
  <div class="card"><div class="num">¥{_safe_number(cost.get("llm_cost")):.4f}</div><div class="label">LLM 估算费用</div></div>
  <div class="card"><div class="num">¥{_safe_number(cost.get("vlm_cost")):.4f}</div><div class="label">VLM 估算费用</div></div>
  <div class="card"><div class="num">¥{_safe_number(cost.get("total_cost")):.4f}</div><div class="label">估算费用</div></div>
</div>"""


def render_dashboard(
    records: list[HealingRecord],
    cost: dict | None = None,
    *,
    embed_images: bool = False,
    base_dir: str | Path | None = None,
    html_dir: str | Path | None = None,
) -> str:
    """把自愈记录渲染为一张完整 HTML 页面（内嵌样式与零依赖交互脚本）。

    - ``embed_images=False``（默认）：采用相对路径外链，20 条带图记录 HTML < 100KB；
    - ``embed_images=True``：内联 base64 data URI（推荐跨盘符/跨机器单文件分发，<= 2MB）。
    """
    resolved_base = Path(base_dir).resolve() if base_dir is not None else PROJECT_ROOT.resolve()
    resolved_html_dir = Path(html_dir).resolve() if html_dir is not None else None
    metrics = compute_metrics(records)
    embed_budget = [0] if embed_images else None
    kind_counts = {"all": len(records), "verified": 0, "transient": 0, "failed": 0, "escalated": 0}
    rows: list[str] = []
    for idx, rec in enumerate(records):
        # 口径与 metrics.py 严格对齐：只有未成功且 escalate=True 才计入需人工；
        # 仅成功记录按 verified 区分"真自愈 vs flaky 侥幸通过"。
        if not rec.success and rec.escalate:
            kind = "🚫 需人工（达轮次上限）"
            kind_key = "escalated"
        elif not rec.success:
            kind = "➖ 未成功"
            kind_key = "failed"
        elif rec.verified:
            kind = "✅ 真自愈"
            kind_key = "verified"
        else:
            kind = "⚠️ flaky"
            kind_key = "transient"
        kind_counts[kind_key] += 1
        orig = html.escape(str(rec.original_selector or ""), quote=True)
        new_sel = html.escape(str(rec.new_selector or ""), quote=True)
        strategy = html.escape(str(rec.strategy or ""), quote=True)
        root_cause = html.escape(str(rec.root_cause or ""), quote=True)
        conf = _safe_number(rec.confidence)
        round_no = max(1, _safe_count(rec.round))
        status_label = "成功" if rec.success else "失败"
        status_icon = "✅" if rec.success else "❌"
        has_img = bool(
            (rec.before_image and str(rec.before_image).strip())
            or (rec.after_image and str(rec.after_image).strip())
        )
        has_trace = bool(rec.trace_path and str(rec.trace_path).strip())
        has_media = has_img or has_trace
        badge = "🖼️" if has_img else ("🎞️" if has_trace else "⋯")
        toggle_title = "展开取证与源码归因" if has_media else "展开源码归因"
        # 汇总行保持严格单行，守住外部/单测按行匹配契约；详情抽屉另起一行。
        rows.append(
            f'<tr data-kind="{kind_key}" data-row-id="{idx}" '
            f'data-conf="{conf:.6f}" data-round="{round_no}" data-strategy="{strategy}">'
            f'<td class="col-toggle"><button type="button" class="toggle-btn" '
            f'data-toggle="{idx}" aria-expanded="false" title="{toggle_title}">'
            f'<span class="arrow">▸</span> {badge}</button></td>'
            f'<td><code class="sel" title="点击复制">{orig}</code></td>'
            f'<td><code class="sel" title="点击复制">{new_sel}</code></td>'
            f"<td>{strategy}</td>"
            f"<td>{conf:.2f}</td>"
            f"<td>{root_cause}</td>"
            f"<td>第 {round_no} 轮</td>"
            f"<td>{kind}</td>"
            f'<td><span aria-label="{status_label}">{status_icon}</span></td>'
            "</tr>"
        )
        rows.append(
            _render_detail_row(
                idx,
                rec,
                embed_images=embed_images,
                base_dir=resolved_base,
                html_dir=resolved_html_dir,
                embed_budget=embed_budget,
            )
        )
    body = "\n".join(rows) or f'<tr><td colspan="{TABLE_COLSPAN}">(暂无自愈记录)</td></tr>'
    cost_html = _render_cost(cost) if cost else ""
    total_rows = len(records)
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>自愈看板</title>
<style>
  :root {{ --border: #d9dde3; --bg: #ffffff; --surface: #f6f8fa; --hover: #f9fbfd; --text: #1f2328; --muted: #59636e; --accent: #0969da; --toast-bg: #1f2328; --toast-fg: #ffffff; }}
  @media (prefers-color-scheme: dark) {{
    :root:not([data-theme="light"]) {{ --border: #30363d; --bg: #0d1117; --surface: #161b22; --hover: #1c2128; --text: #e6edf3; --muted: #8b949e; --accent: #58a6ff; --toast-bg: #30363d; --toast-fg: #f0f6fc; }}
  }}
  :root[data-theme="dark"] {{ --border: #30363d; --bg: #0d1117; --surface: #161b22; --hover: #1c2128; --text: #e6edf3; --muted: #8b949e; --accent: #58a6ff; --toast-bg: #30363d; --toast-fg: #f0f6fc; }}
  * {{ box-sizing: border-box; }}
  body {{ font-family: system-ui, -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; margin: 24px; color: var(--text); background: var(--bg); line-height: 1.5; }}
  main {{ max-width: 1360px; margin: 0 auto; }}
  .header-bar {{ display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 16px; }}
  h1 {{ font-size: 22px; margin: 0; }}
  h2 {{ font-size: 17px; margin: 20px 0 10px; }}
  .metrics {{ display: flex; flex-wrap: wrap; gap: 12px; margin-bottom: 16px; }}
  .card {{ border: 1px solid var(--border); border-radius: 8px; padding: 12px 20px; text-align: center; min-width: 132px; background: var(--bg); }}
  .card .num {{ font-size: 26px; font-weight: 700; font-variant-numeric: tabular-nums; }}
  .card .label {{ font-size: 13px; color: var(--muted); }}
  .dist {{ display: flex; flex-wrap: wrap; gap: 16px; margin-bottom: 16px; }}
  .panel {{ border: 1px solid var(--border); border-radius: 8px; padding: 12px 18px; min-width: 240px; flex: 1 1 280px; background: var(--surface); }}
  .dist h3 {{ font-size: 14px; margin: 0 0 6px; }}
  .dist ul {{ margin: 0; padding-left: 18px; font-size: 13px; }}
  .toolbar {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px 10px; margin-bottom: 10px; }}
  .toolbar input {{ flex: 1 1 240px; max-width: 400px; padding: 6px 10px; border: 1px solid var(--border); border-radius: 6px; font-size: 13px; background: var(--bg); color: var(--text); }}
  .filters {{ display: flex; flex-wrap: wrap; gap: 6px; }}
  .filter-btn, .tool-btn {{ border: 1px solid var(--border); background: var(--bg); color: var(--text); border-radius: 6px; padding: 5px 10px; font-size: 12px; cursor: pointer; }}
  .filter-btn:hover, .tool-btn:hover {{ border-color: var(--accent); color: var(--accent); }}
  .filter-btn.active {{ background: var(--accent); color: #fff; border-color: var(--accent); }}
  .count-note {{ font-size: 12px; color: var(--muted); margin-left: auto; }}
  .table-wrap {{ overflow-x: auto; border: 1px solid var(--border); border-radius: 8px; }}
  table {{ border-collapse: collapse; width: 100%; min-width: 820px; }}
  th, td {{ border-bottom: 1px solid var(--border); padding: 8px 10px; text-align: left; font-size: 13px; vertical-align: top; }}
  th {{ background: var(--surface); font-weight: 600; white-space: nowrap; }}
  th.sortable {{ cursor: pointer; user-select: none; }}
  th.sortable:hover {{ color: var(--accent); }}
  .sort-ind {{ font-size: 11px; color: var(--muted); margin-left: 2px; }}
  th[aria-sort="ascending"] .sort-ind, th[aria-sort="descending"] .sort-ind {{ color: var(--accent); }}
  tbody tr[data-kind]:hover {{ background: var(--hover); }}
  .col-toggle {{ width: 64px; white-space: nowrap; }}
  .toggle-btn {{ border: 1px solid var(--border); background: var(--bg); color: var(--text); border-radius: 4px; padding: 2px 6px; font-size: 12px; cursor: pointer; }}
  .toggle-btn[aria-expanded="true"] {{ background: var(--surface); border-color: var(--accent); color: var(--accent); }}
  .detail-row td {{ background: var(--surface); padding: 12px 16px; }}
  .detail-box {{ display: flex; flex-direction: column; gap: 10px; }}
  .meta-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 6px 14px; font-size: 12px; }}
  .meta-grid span {{ color: var(--muted); }}
  .meta-wide {{ grid-column: 1 / -1; }}
  .ev-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 12px; }}
  .ev-card {{ border: 1px solid var(--border); border-radius: 6px; background: var(--bg); padding: 8px; display: flex; flex-direction: column; gap: 6px; }}
  .ev-head {{ font-size: 12px; font-weight: 600; color: var(--text); }}
  .ev-img {{ max-width: 100%; max-height: 280px; object-fit: contain; border: 1px solid var(--border); border-radius: 4px; cursor: zoom-in; background: var(--surface); }}
  .ev-empty {{ font-size: 12px; color: var(--muted); padding: 18px 10px; text-align: center; background: var(--surface); border-radius: 4px; }}
  .trace-bar {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 12px; padding-top: 4px; border-top: 1px dashed var(--border); }}
  .trace-bar.muted {{ color: var(--muted); }}
  .trace-cmd {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; background: var(--bg); color: var(--text); border: 1px solid var(--border); padding: 2px 6px; border-radius: 4px; overflow-wrap: anywhere; }}
  .copy-cmd-btn {{ border: 1px solid var(--border); background: var(--bg); color: var(--text); border-radius: 4px; padding: 3px 8px; font-size: 12px; cursor: pointer; }}
  .copy-cmd-btn:hover {{ border-color: var(--accent); color: var(--accent); }}
  code.sel {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; background: var(--surface); padding: 2px 5px; border-radius: 4px; overflow-wrap: anywhere; word-break: break-word; cursor: pointer; display: inline-block; max-width: 320px; }}
  dialog.lightbox {{ border: none; border-radius: 8px; padding: 0; max-width: 92vw; max-height: 92vh; background: var(--bg); color: var(--text); box-shadow: 0 12px 36px rgba(0, 0, 0, 0.35); }}
  dialog.lightbox::backdrop {{ background: rgba(0, 0, 0, 0.6); }}
  .lightbox-inner {{ padding: 10px 12px 12px; display: flex; flex-direction: column; gap: 8px; }}
  .lightbox-bar {{ display: flex; align-items: center; justify-content: space-between; gap: 12px; font-size: 13px; }}
  .lightbox-close {{ border: 1px solid var(--border); background: var(--surface); color: var(--text); border-radius: 4px; padding: 3px 10px; font-size: 12px; cursor: pointer; }}
  .lightbox-close:hover {{ border-color: var(--accent); color: var(--accent); }}
  dialog.lightbox img {{ max-width: 88vw; max-height: 80vh; display: block; object-fit: contain; }}
  .toast {{ position: fixed; right: 20px; bottom: 20px; background: var(--toast-bg); color: var(--toast-fg); padding: 6px 12px; border-radius: 6px; font-size: 12px; opacity: 0; transition: opacity 0.2s; pointer-events: none; }}
  .toast.show {{ opacity: 0.92; }}
</style></head>
<body>
<main>
<div class="header-bar">
  <h1>AI 自愈看板（指标 + 视觉取证审计）</h1>
  <button type="button" id="theme-toggle-btn" class="tool-btn" aria-label="切换暗色模式">切换暗色</button>
</div>
{_render_metrics(metrics)}
{cost_html}
<h2>自愈审计明细</h2>
<div class="toolbar">
  <input id="search-input" type="search" placeholder="按 / 聚焦，搜索定位器 / 策略 / 根因 / 用例 / 定义点…" aria-label="搜索自愈审计明细">
  <div class="filters" role="group" aria-label="按类型筛选">
    <button type="button" class="filter-btn active" data-filter="all">全部 ({kind_counts["all"]})</button>
    <button type="button" class="filter-btn" data-filter="verified">真自愈 ({kind_counts["verified"]})</button>
    <button type="button" class="filter-btn" data-filter="transient">flaky ({kind_counts["transient"]})</button>
    <button type="button" class="filter-btn" data-filter="failed">未成功 ({kind_counts["failed"]})</button>
    <button type="button" class="filter-btn" data-filter="escalated">需人工 ({kind_counts["escalated"]})</button>
  </div>
  <button type="button" id="toggle-all-btn" class="tool-btn" data-expanded-all="false">全部展开</button>
  <span id="row-count" class="count-note">显示 {total_rows} / {total_rows} 条</span>
</div>
<div class="table-wrap">
<table>
<thead><tr><th scope="col" class="col-toggle">取证</th><th scope="col">原定位器</th><th scope="col">新定位器</th><th scope="col" class="sortable" data-sort="strategy" aria-sort="none" tabindex="0">策略 <span class="sort-ind">⇅</span></th><th scope="col" class="sortable" data-sort="conf" aria-sort="none" tabindex="0">置信度 <span class="sort-ind">⇅</span></th><th scope="col">根因</th><th scope="col" class="sortable" data-sort="round" aria-sort="none" tabindex="0">轮次 <span class="sort-ind">⇅</span></th><th scope="col">类型</th><th scope="col">结果</th></tr></thead>
<tbody id="audit-body">
{body}
</tbody></table>
</div>
</main>
<dialog id="img-lightbox" class="lightbox" aria-label="取证大图预览"><div class="lightbox-inner"><div class="lightbox-bar"><span id="lightbox-caption">取证大图</span><button type="button" id="lightbox-close" class="lightbox-close" aria-label="关闭大图">✕ 关闭</button></div><img id="lightbox-img" alt="取证大图"></div></dialog>
<div id="copy-toast" class="toast" role="status" aria-live="polite"></div>
<script type="text/javascript">
(function () {{
  var tbody = document.getElementById("audit-body");
  var search = document.getElementById("search-input");
  var buttons = document.querySelectorAll(".filter-btn");
  var toggleAllBtn = document.getElementById("toggle-all-btn");
  var themeBtn = document.getElementById("theme-toggle-btn");
  var sortHeaders = document.querySelectorAll("th.sortable");
  var counter = document.getElementById("row-count");
  var toast = document.getElementById("copy-toast");
  var dialog = document.getElementById("img-lightbox");
  var dialogImg = document.getElementById("lightbox-img");
  var dialogCaption = document.getElementById("lightbox-caption");
  var dialogClose = document.getElementById("lightbox-close");
  var currentFilter = "all";
  var toastTimer = null;
  var filterTimer = null;
  var sortState = {{ key: null, dir: 0 }};

  // 初始化一次性构建内存索引（主行 + 对应详情抽屉文本，后续过滤与排序零 querySelector）
  var detailById = Object.create(null);
  document.querySelectorAll("#audit-body tr.detail-row").forEach(function (dtr) {{
    var did = dtr.getAttribute("data-detail-for");
    if (did !== null) detailById[did] = dtr;
  }});
  var rowItems = [];
  var itemById = Object.create(null);
  document.querySelectorAll("#audit-body tr[data-kind]").forEach(function (tr, i) {{
    var rid = tr.getAttribute("data-row-id");
    var detail = rid !== null ? (detailById[rid] || null) : null;
    var btn = tr.querySelector(".toggle-btn");
    var arrow = btn ? btn.querySelector(".arrow") : null;
    var item = {{
      id: rid,
      tr: tr,
      detail: detail,
      btn: btn,
      arrow: arrow,
      kind: tr.getAttribute("data-kind") || "",
      text: ((tr.textContent || "") + " " + (detail ? (detail.textContent || "") : "")).toLowerCase(),
      conf: parseFloat(tr.getAttribute("data-conf") || "0") || 0,
      round: parseInt(tr.getAttribute("data-round") || "1", 10) || 1,
      strategy: (tr.getAttribute("data-strategy") || "").toLowerCase(),
      origIdx: i
    }};
    rowItems.push(item);
    if (rid !== null) itemById[rid] = item;
  }});

  function setRowExpanded(item, expanded) {{
    if (!item || !item.detail) return;
    item.detail.hidden = !expanded;
    if (item.btn) item.btn.setAttribute("aria-expanded", expanded ? "true" : "false");
    if (item.arrow) item.arrow.textContent = expanded ? "▾" : "▸";
  }}

  function syncToggleAllLabel() {{
    if (!toggleAllBtn) return;
    var visible = rowItems.filter(function (it) {{ return it.tr.style.display !== "none" && it.detail; }});
    var allOpen = visible.length > 0 && visible.every(function (it) {{ return !it.detail.hidden; }});
    toggleAllBtn.setAttribute("data-expanded-all", allOpen ? "true" : "false");
    toggleAllBtn.textContent = allOpen ? "全部收起" : "全部展开";
  }}

  function showToast(msg) {{
    if (!toast) return;
    toast.textContent = msg;
    toast.classList.add("show");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {{
      toast.classList.remove("show");
      toastTimer = null;
    }}, 1500);
  }}

  function copyText(text, label) {{
    function fallbackCopy() {{
      try {{
        var ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.focus();
        ta.select();
        var ok = document.execCommand && document.execCommand("copy");
        document.body.removeChild(ta);
        showToast(ok ? (label + text) : "复制失败，请手动选中复制");
      }} catch (e) {{
        showToast("复制失败，请手动选中复制");
      }}
    }}
    if (navigator.clipboard && navigator.clipboard.writeText) {{
      navigator.clipboard.writeText(text).then(function () {{
        showToast(label + text);
      }}).catch(fallbackCopy);
    }} else {{
      fallbackCopy();
    }}
  }}

  function applyFilters() {{
    var kw = (search && search.value || "").trim().toLowerCase();
    var shown = 0;
    for (var i = 0; i < rowItems.length; i++) {{
      var item = rowItems[i];
      var kindOk = currentFilter === "all" || item.kind === currentFilter;
      var textOk = !kw || item.text.indexOf(kw) !== -1;
      var vis = kindOk && textOk;
      item.tr.style.display = vis ? "" : "none";
      if (!vis) setRowExpanded(item, false);
      if (vis) shown += 1;
    }}
    if (counter) counter.textContent = "显示 " + shown + " / " + rowItems.length + " 条";
    syncToggleAllLabel();
  }}

  function applySort(key) {{
    if (!tbody || rowItems.length < 2) return;
    if (sortState.key === key) {{
      sortState.dir = sortState.dir === 1 ? -1 : (sortState.dir === -1 ? 0 : 1);
    }} else {{
      sortState.key = key;
      sortState.dir = key === "strategy" ? 1 : -1;
    }}
    if (sortState.dir === 0) sortState.key = null;
    rowItems.sort(function (a, b) {{
      if (!sortState.key) return a.origIdx - b.origIdx;
      var cmp = 0;
      if (sortState.key === "strategy") {{
        cmp = a.strategy < b.strategy ? -1 : (a.strategy > b.strategy ? 1 : 0);
      }} else {{
        cmp = a[sortState.key] - b[sortState.key];
      }}
      return cmp !== 0 ? cmp * sortState.dir : a.origIdx - b.origIdx;
    }});
    var frag = document.createDocumentFragment();
    for (var i = 0; i < rowItems.length; i++) {{
      frag.appendChild(rowItems[i].tr);
      if (rowItems[i].detail) frag.appendChild(rowItems[i].detail);
    }}
    tbody.appendChild(frag);
    sortHeaders.forEach(function (th) {{
      var k = th.getAttribute("data-sort");
      var ind = th.querySelector(".sort-ind");
      if (k === sortState.key) {{
        th.setAttribute("aria-sort", sortState.dir === 1 ? "ascending" : "descending");
        if (ind) ind.textContent = sortState.dir === 1 ? "▲" : "▼";
      }} else {{
        th.setAttribute("aria-sort", "none");
        if (ind) ind.textContent = "⇅";
      }}
    }});
  }}

  function isDarkNow() {{
    var attr = document.documentElement.getAttribute("data-theme");
    if (attr === "dark") return true;
    if (attr === "light") return false;
    return !!(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
  }}

  function syncThemeButton() {{
    if (!themeBtn) return;
    themeBtn.textContent = isDarkNow() ? "切换亮色" : "切换暗色";
  }}
  syncThemeButton();

  if (themeBtn) {{
    themeBtn.addEventListener("click", function () {{
      var next = isDarkNow() ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      syncThemeButton();
    }});
  }}

  if (search) {{
    search.addEventListener("input", function () {{
      if (filterTimer) clearTimeout(filterTimer);
      filterTimer = setTimeout(function () {{
        filterTimer = null;
        applyFilters();
      }}, 120);
    }});
  }}

  buttons.forEach(function (btn) {{
    btn.addEventListener("click", function () {{
      currentFilter = btn.getAttribute("data-filter") || "all";
      buttons.forEach(function (b) {{ b.classList.toggle("active", b === btn); }});
      applyFilters();
    }});
  }});

  if (toggleAllBtn) {{
    toggleAllBtn.addEventListener("click", function () {{
      var expand = toggleAllBtn.getAttribute("data-expanded-all") !== "true";
      for (var i = 0; i < rowItems.length; i++) {{
        var item = rowItems[i];
        if (item.tr.style.display !== "none") setRowExpanded(item, expand);
      }}
      syncToggleAllLabel();
    }});
  }}

  sortHeaders.forEach(function (th) {{
    function trigger() {{ applySort(th.getAttribute("data-sort")); }}
    th.addEventListener("click", trigger);
    th.addEventListener("keydown", function (ev) {{
      if (ev.key === "Enter" || ev.key === " ") {{
        ev.preventDefault();
        trigger();
      }}
    }});
  }});

  document.addEventListener("keydown", function (ev) {{
    if (ev.key !== "/" || ev.ctrlKey || ev.metaKey || ev.altKey) return;
    var active = document.activeElement;
    var tag = active ? active.tagName : "";
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (active && active.isContentEditable)) return;
    if (search) {{
      ev.preventDefault();
      search.focus();
      search.select();
    }}
  }});

  document.addEventListener("click", function (ev) {{
    var target = ev.target;
    var toggle = target && target.closest ? target.closest(".toggle-btn") : null;
    if (toggle) {{
      var idx = toggle.getAttribute("data-toggle");
      var item = idx !== null ? itemById[idx] : null;
      if (item && item.detail) {{
        setRowExpanded(item, item.detail.hidden);
        syncToggleAllLabel();
      }}
      return;
    }}
    var copyBtn = target && target.closest ? target.closest(".copy-cmd-btn") : null;
    if (copyBtn) {{
      var cmd = copyBtn.getAttribute("data-copy") || "";
      if (cmd) copyText(cmd, "已复制命令：");
      return;
    }}
    var img = target && target.closest ? target.closest("img.ev-img") : null;
    if (img && dialog && dialogImg && dialog.showModal) {{
      dialogImg.src = img.src;
      dialogImg.alt = img.alt || "取证大图";
      if (dialogCaption) dialogCaption.textContent = img.alt || "取证大图";
      dialog.showModal();
      return;
    }}
    var code = target && target.closest ? target.closest("code.sel") : null;
    if (code && code.textContent) {{
      copyText(code.textContent, "已复制定位器：");
    }}
  }});

  if (dialogClose && dialog) {{
    dialogClose.addEventListener("click", function () {{ dialog.close(); }});
  }}
  if (dialog) {{
    dialog.addEventListener("click", function (ev) {{
      if (ev.target === dialog) dialog.close();
    }});
  }}
}})();
</script>
</body></html>
"""


def write_dashboard(
    records: list[HealingRecord],
    out_path: str | Path,
    cost: dict | None = None,
    *,
    embed_images: bool = False,
    base_dir: str | Path | None = None,
) -> Path:
    """把看板原子写入文件并返回路径（默认相对路径外链，`embed_images=True` 输出单文件版）。"""
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    html_text = render_dashboard(
        records,
        cost,
        embed_images=embed_images,
        base_dir=base_dir,
        html_dir=path.resolve().parent,
    )
    tmp = path.parent / f".tmp-{os.getpid()}-{uuid4().hex[:8]}-{path.name}"
    try:
        tmp.write_text(html_text, encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            with contextlib.suppress(OSError):
                tmp.unlink()
        raise
    return path


def _load_records_payload(path: str | Path) -> tuple[list[HealingRecord], dict | None]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    raw_records = raw.get("records") if isinstance(raw, dict) else None
    items = raw_records if isinstance(raw_records, list) else []
    records: list[HealingRecord] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        filtered = {k: v for k, v in item.items() if k in _RECORD_FIELD_NAMES}
        try:
            records.append(HealingRecord(**filtered))
        except (TypeError, ValueError):
            continue
    cost = raw.get("cost") if isinstance(raw, dict) and isinstance(raw.get("cost"), dict) else None
    return records, cost


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="从 healing-records.json 导出自愈取证看板 HTML")
    parser.add_argument(
        "--records",
        default=str(PROJECT_ROOT / "reports" / "healing-records.json"),
        help="healing-records.json 路径",
    )
    parser.add_argument(
        "--out",
        default=str(PROJECT_ROOT / "reports" / "dashboard.html"),
        help="输出 HTML 路径",
    )
    parser.add_argument(
        "--embed-images",
        action="store_true",
        default=False,
        help="将取证图片以 base64 data URI 内联为单文件 HTML（跨盘符/跨机器分发推荐）",
    )
    parser.add_argument(
        "--base-dir",
        default=None,
        help="相对图片路径的解析根目录（默认根据 --records 自动推导或回退 PROJECT_ROOT）",
    )
    args = parser.parse_args(argv)
    records_path = Path(args.records)
    if not records_path.exists():
        print(f"找不到自愈记录文件：{records_path}", file=sys.stderr)
        return 1
    try:
        records, cost = _load_records_payload(records_path)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"自愈记录文件解析失败（{records_path}）：{exc}", file=sys.stderr)
        return 1
    base_dir = args.base_dir
    if base_dir is None:
        resolved_rec = records_path.resolve()
        if resolved_rec.parent.name == "reports":
            base_dir = resolved_rec.parent.parent
    out = write_dashboard(
        records, args.out, cost=cost, embed_images=args.embed_images, base_dir=base_dir
    )
    mode = "单文件内联 (--embed-images)" if args.embed_images else "相对外链"
    print(f"自愈看板已写入 {out}（{len(records)} 条记录，{mode}，{out.stat().st_size} 字节）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

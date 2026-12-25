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
import html
import json
import math
import os
import shlex
import sys
from dataclasses import fields
from pathlib import Path
from typing import Any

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
    """把记录中的图片路径解析为磁盘路径（相对路径优先基于 base_dir 解析）。"""
    candidate = Path(raw_path)
    if candidate.is_absolute():
        return candidate
    return (base_dir / candidate).resolve()


def _is_within_allowed_roots(resolved: Path, base_dir: Path, html_dir: Path | None) -> bool:
    """路径穿越防线：仅允许读取位于 base_dir 或 html_dir 内的文件。"""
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

    - ``embed_images=False``：优先输出相对 ``html_dir`` 的 POSIX 外链路径；
      Windows 跨盘符（如 C: 与 E:）下 ``os.path.relpath`` 会抛 ``ValueError``，
      自动回退 ``resolved.as_uri()``（跨机器/跨盘符分享推荐开启 ``--embed-images``）。
    - ``embed_images=True``：严格校验路径位于允许根目录内且魔术字节为合法图片，并受
      ``EMBED_MAX_TOTAL_BYTES`` 累计体积预算约束；越界、非图片、缺失或超预算时降级展示占位文案。
    """
    if not raw_path or not str(raw_path).strip():
        return None, None
    cleaned = str(raw_path).strip()
    resolved = _resolve_image_file(cleaned, base_dir)
    if embed_images:
        if not _is_within_allowed_roots(resolved, base_dir, html_dir):
            return None, f"图片路径越界，已拒绝内联（{cleaned}）"
        if not resolved.is_file():
            return None, f"图片文件不可用（{cleaned}）"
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

    if rec.trace_path:
        raw_trace = str(rec.trace_path).strip()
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
            f"<li>{html.escape(k)}：{v} 次</li>"
            for k, v in sorted(metrics.strategy_distribution.items())
        )
        or "<li>（无）</li>"
    )
    rootcause_items = (
        "".join(
            f"<li>{html.escape(k)}：{v} 次</li>"
            for k, v in sorted(metrics.root_cause_distribution.items())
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
    rows: list[str] = []
    for idx, rec in enumerate(records):
        # 口径对齐：未成功（豁免 / dry_run / on_uncertain=fail）既非真自愈也非 flaky，
        # 只有成功的记录才按 verified 区分"真自愈 vs flaky 侥幸通过"。
        if rec.escalate:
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
        orig = html.escape(str(rec.original_selector or ""), quote=True)
        new_sel = html.escape(str(rec.new_selector or ""), quote=True)
        strategy = html.escape(str(rec.strategy or ""), quote=True)
        root_cause = html.escape(str(rec.root_cause or ""), quote=True)
        conf = _safe_number(rec.confidence)
        round_no = max(1, _safe_count(rec.round))
        status_label = "成功" if rec.success else "失败"
        status_icon = "✅" if rec.success else "❌"
        has_media = bool(rec.before_image or rec.after_image or rec.trace_path)
        badge = "🖼️" if (rec.before_image or rec.after_image) else ("🎞️" if rec.trace_path else "⋯")
        toggle_title = "展开取证与源码归因" if has_media else "展开源码归因"
        # 汇总行保持严格单行，守住外部/单测按行匹配契约；详情抽屉另起一行。
        rows.append(
            f'<tr data-kind="{kind_key}" data-row-id="{idx}">'
            f'<td class="col-toggle"><button type="button" class="toggle-btn" '
            f'data-toggle="{idx}" aria-expanded="false" title="{toggle_title}">▸ {badge}</button></td>'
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
  :root {{ --border: #d9dde3; --bg: #ffffff; --surface: #f6f8fa; --text: #1f2328; --muted: #59636e; --accent: #0969da; }}
  * {{ box-sizing: border-box; }}
  body {{ font-family: system-ui, -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; margin: 24px; color: var(--text); background: var(--bg); line-height: 1.5; }}
  main {{ max-width: 1360px; margin: 0 auto; }}
  h1 {{ font-size: 22px; margin: 0 0 16px; }}
  h2 {{ font-size: 17px; margin: 20px 0 10px; }}
  .metrics {{ display: flex; flex-wrap: wrap; gap: 12px; margin-bottom: 16px; }}
  .card {{ border: 1px solid var(--border); border-radius: 8px; padding: 12px 20px; text-align: center; min-width: 132px; background: var(--bg); }}
  .card .num {{ font-size: 26px; font-weight: 700; font-variant-numeric: tabular-nums; }}
  .card .label {{ font-size: 13px; color: var(--muted); }}
  .dist {{ display: flex; flex-wrap: wrap; gap: 16px; margin-bottom: 16px; }}
  .panel {{ border: 1px solid var(--border); border-radius: 8px; padding: 12px 18px; min-width: 240px; flex: 1 1 280px; background: var(--surface); }}
  .dist h3 {{ font-size: 14px; margin: 0 0 6px; }}
  .dist ul {{ margin: 0; padding-left: 18px; font-size: 13px; }}
  .toolbar {{ display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-bottom: 10px; }}
  .toolbar input {{ flex: 1 1 260px; max-width: 420px; padding: 6px 10px; border: 1px solid var(--border); border-radius: 6px; font-size: 13px; }}
  .filters {{ display: flex; flex-wrap: wrap; gap: 6px; }}
  .filter-btn {{ border: 1px solid var(--border); background: var(--bg); border-radius: 6px; padding: 5px 10px; font-size: 12px; cursor: pointer; }}
  .filter-btn.active {{ background: var(--accent); color: #fff; border-color: var(--accent); }}
  .count-note {{ font-size: 12px; color: var(--muted); margin-left: auto; }}
  .table-wrap {{ overflow-x: auto; border: 1px solid var(--border); border-radius: 8px; }}
  table {{ border-collapse: collapse; width: 100%; min-width: 820px; }}
  th, td {{ border-bottom: 1px solid var(--border); padding: 8px 10px; text-align: left; font-size: 13px; vertical-align: top; }}
  th {{ background: var(--surface); font-weight: 600; white-space: nowrap; }}
  tbody tr[data-kind]:hover {{ background: #f9fbfd; }}
  .col-toggle {{ width: 64px; white-space: nowrap; }}
  .toggle-btn {{ border: 1px solid var(--border); background: var(--bg); border-radius: 4px; padding: 2px 6px; font-size: 12px; cursor: pointer; }}
  .toggle-btn[aria-expanded="true"] {{ background: var(--surface); border-color: var(--accent); color: var(--accent); }}
  .detail-row td {{ background: var(--surface); padding: 12px 16px; }}
  .detail-box {{ display: flex; flex-direction: column; gap: 10px; }}
  .meta-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 6px 14px; font-size: 12px; }}
  .meta-grid span {{ color: var(--muted); }}
  .meta-wide {{ grid-column: 1 / -1; }}
  .ev-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 12px; }}
  .ev-card {{ border: 1px solid var(--border); border-radius: 6px; background: var(--bg); padding: 8px; display: flex; flex-direction: column; gap: 6px; }}
  .ev-head {{ font-size: 12px; font-weight: 600; color: var(--text); }}
  .ev-img {{ max-width: 100%; max-height: 280px; object-fit: contain; border: 1px solid var(--border); border-radius: 4px; cursor: zoom-in; background: #fafbfc; }}
  .ev-empty {{ font-size: 12px; color: var(--muted); padding: 18px 10px; text-align: center; background: var(--surface); border-radius: 4px; }}
  .trace-bar {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 12px; padding-top: 4px; border-top: 1px dashed var(--border); }}
  .trace-bar.muted {{ color: var(--muted); }}
  .trace-cmd {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; background: var(--bg); border: 1px solid var(--border); padding: 2px 6px; border-radius: 4px; overflow-wrap: anywhere; }}
  .copy-cmd-btn {{ border: 1px solid var(--border); background: var(--bg); border-radius: 4px; padding: 3px 8px; font-size: 12px; cursor: pointer; }}
  .copy-cmd-btn:hover {{ border-color: var(--accent); color: var(--accent); }}
  code.sel {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; background: var(--surface); padding: 2px 5px; border-radius: 4px; overflow-wrap: anywhere; word-break: break-word; cursor: pointer; display: inline-block; max-width: 320px; }}
  dialog.lightbox {{ border: none; border-radius: 8px; padding: 10px; max-width: 92vw; max-height: 92vh; background: var(--bg); box-shadow: 0 12px 36px rgba(0, 0, 0, 0.3); }}
  dialog.lightbox::backdrop {{ background: rgba(0, 0, 0, 0.55); }}
  dialog.lightbox img {{ max-width: 88vw; max-height: 82vh; display: block; }}
  .toast {{ position: fixed; right: 20px; bottom: 20px; background: #1f2328; color: #fff; padding: 6px 12px; border-radius: 6px; font-size: 12px; opacity: 0; transition: opacity 0.2s; pointer-events: none; }}
  .toast.show {{ opacity: 0.92; }}
</style></head>
<body>
<main>
<h1>AI 自愈看板（指标 + 视觉取证审计）</h1>
{_render_metrics(metrics)}
{cost_html}
<h2>自愈审计明细</h2>
<div class="toolbar">
  <input id="search-input" type="search" placeholder="搜索原定位器 / 新定位器 / 策略 / 根因…" aria-label="搜索自愈审计明细">
  <div class="filters" role="group" aria-label="按类型筛选">
    <button type="button" class="filter-btn active" data-filter="all">全部</button>
    <button type="button" class="filter-btn" data-filter="verified">真自愈</button>
    <button type="button" class="filter-btn" data-filter="transient">flaky</button>
    <button type="button" class="filter-btn" data-filter="failed">未成功</button>
    <button type="button" class="filter-btn" data-filter="escalated">需人工</button>
  </div>
  <span id="row-count" class="count-note">显示 {total_rows} / {total_rows} 条</span>
</div>
<div class="table-wrap">
<table>
<thead><tr><th scope="col" class="col-toggle">取证</th><th scope="col">原定位器</th><th scope="col">新定位器</th><th scope="col">策略</th><th scope="col">置信度</th><th scope="col">根因</th><th scope="col">轮次</th><th scope="col">类型</th><th scope="col">结果</th></tr></thead>
<tbody id="audit-body">
{body}
</tbody></table>
</div>
</main>
<dialog id="img-lightbox" class="lightbox"><img id="lightbox-img" alt="取证大图"></dialog>
<div id="copy-toast" class="toast" role="status" aria-live="polite"></div>
<script type="text/javascript">
(function () {{
  var search = document.getElementById("search-input");
  var buttons = document.querySelectorAll(".filter-btn");
  var rows = Array.prototype.slice.call(document.querySelectorAll("#audit-body tr[data-kind]"));
  var counter = document.getElementById("row-count");
  var toast = document.getElementById("copy-toast");
  var dialog = document.getElementById("img-lightbox");
  var dialogImg = document.getElementById("lightbox-img");
  var currentFilter = "all";
  function showToast(msg) {{
    if (!toast) return;
    toast.textContent = msg;
    toast.classList.add("show");
    setTimeout(function () {{ toast.classList.remove("show"); }}, 1500);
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
    rows.forEach(function (tr) {{
      var kindOk = currentFilter === "all" || tr.getAttribute("data-kind") === currentFilter;
      var textOk = !kw || tr.textContent.toLowerCase().indexOf(kw) !== -1;
      var vis = kindOk && textOk;
      tr.style.display = vis ? "" : "none";
      var rowId = tr.getAttribute("data-row-id");
      var detail = rowId ? document.querySelector('tr[data-detail-for="' + rowId + '"]') : null;
      if (detail && !vis) {{
        detail.hidden = true;
        var btn = tr.querySelector(".toggle-btn");
        if (btn) btn.setAttribute("aria-expanded", "false");
      }}
      if (vis) shown += 1;
    }});
    if (counter) counter.textContent = "显示 " + shown + " / " + rows.length + " 条";
  }}
  if (search) search.addEventListener("input", applyFilters);
  buttons.forEach(function (btn) {{
    btn.addEventListener("click", function () {{
      currentFilter = btn.getAttribute("data-filter") || "all";
      buttons.forEach(function (b) {{ b.classList.toggle("active", b === btn); }});
      applyFilters();
    }});
  }});
  document.addEventListener("click", function (ev) {{
    var target = ev.target;
    var toggle = target && target.closest ? target.closest(".toggle-btn") : null;
    if (toggle) {{
      var idx = toggle.getAttribute("data-toggle");
      var detail = document.querySelector('tr[data-detail-for="' + idx + '"]');
      if (detail) {{
        var open = detail.hidden;
        detail.hidden = !open;
        toggle.setAttribute("aria-expanded", open ? "true" : "false");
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
      dialog.showModal();
      return;
    }}
    var code = target && target.closest ? target.closest("code.sel") : null;
    if (code && code.textContent) {{
      copyText(code.textContent, "已复制定位器：");
    }}
  }});
  if (dialog) {{
    dialog.addEventListener("click", function () {{ dialog.close(); }});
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
    """把看板写入文件并返回路径（默认相对路径外链，`embed_images=True` 输出单文件版）。"""
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    html_text = render_dashboard(
        records,
        cost,
        embed_images=embed_images,
        base_dir=base_dir,
        html_dir=path.resolve().parent,
    )
    path.write_text(html_text, encoding="utf-8")
    return path


def _load_records_payload(path: str | Path) -> tuple[list[HealingRecord], dict | None]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    items = raw.get("records", []) if isinstance(raw, dict) else []
    records: list[HealingRecord] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        filtered = {k: v for k, v in item.items() if k in _RECORD_FIELD_NAMES}
        records.append(HealingRecord(**filtered))
    cost = raw.get("cost") if isinstance(raw, dict) and isinstance(raw.get("cost"), dict) else None
    return records, cost


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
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
    records, cost = _load_records_payload(records_path)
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

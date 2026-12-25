# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""自愈回归通知：把回归结论 + 自愈摘要推送到团队 webhook。

设计：
- 标准库零第三方依赖（urllib/json/argparse），CI 直接可跑；
- payload 组装为**纯函数**（build_summary / build_payload），便于单测快照；
- send 为 best-effort：网络失败只记 warning 返回 False，不抛、不阻塞 CI；
- 失败路径统一输出 `::warning::` GitHub 注解：退出码仍是 0（不炸流水线），
  但故障在 Actions 注解面板可见，不再"只能翻日志"；
- WEBHOOK_URL 未配置 → CLI 打印 skip 并以退出码 0 结束（不炸流水线）；
- 触发范围由 CI 侧 job 条件控制（当前：仅 main 失败告警；定时回归启用后
  成功发摘要 + 失败发告警，见 .github/workflows/ci.yml 注释）。

用法（CI 步骤）：
    python scripts/notify.py --provider dingtalk --summary-file reports/healing-records.json \
        --run-url <actions-url> --conclusion failure --failed-jobs "unit, e2e"
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("selfheal.notify")

# 通知 provider 白名单（payload 格式各异，见 build_payload）
PROVIDERS = ("dingtalk", "wecom", "slack", "generic")


def warn_annotation(message: str) -> None:
    """输出 GitHub Actions 注解：best-effort 失败必须在流水线页面可见。

    - CI：`::warning::` 进 Actions 注解面板（run 页面直接看到，无需翻日志）；
    - 本地：只是一行普通输出，无副作用。
    - **退出码语义不变**（通知失败永远不炸 CI），但"不允许静默失败"由此满足：
      长期故障（webhook 一直不可达 / 摘要文件一直解析失败）会在每次运行的注解里冒泡。
    """
    print(f"::warning::{message}")


def build_summary(
    records: list[dict[str, Any]],
    cost: dict[str, Any] | None = None,
    *,
    conclusion: str = "success",
    run_url: str = "",
    failed_jobs: str = "",
) -> dict[str, Any]:
    """从自愈记录组装通知摘要（纯函数，供 payload 渲染）。

    records 为 HealingRecord 的 asdict 列表（healing-records.json）；
    统计口径与 metrics 一致：成功率、verified（真自愈）率、策略分布。
    空记录（本次运行无自愈）合法，total=0。
    """
    total = len(records)
    success = sum(1 for r in records if r.get("success"))
    # 与 metrics.compute_metrics 口径严格一致：只有 success=True 才参与"真自愈"计数
    verified = sum(1 for r in records if r.get("success") and r.get("verified"))
    # strategy=None（如豁免记录）不计入分布——与 metrics.compute_metrics
    # 的 `if r.strategy:` 口径对齐，避免通知里出现 "None" 键。
    strategies = dict(Counter(r["strategy"] for r in records if r.get("strategy")))
    return {
        "conclusion": conclusion,
        "run_url": run_url,
        "failed_jobs": [j.strip() for j in failed_jobs.split(",") if j.strip()],
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "healing_total": total,
        "healing_success": success,
        "healing_success_rate": round(success / total, 3) if total else 0.0,
        "healing_verified": verified,
        "healing_strategy_dist": strategies,
        "cost": cost or {},
    }


def _summary_lines(s: dict[str, Any]) -> list[str]:
    """摘要 → 人类可读行列表（各 provider 共用文案，markdown 明文）。"""
    lines = [
        f"自愈摘要：共 {s['healing_total']} 次，成功率 {s['healing_success_rate']:.0%}，"
        f"真自愈 {s['healing_verified']} 次",
        f"策略分布：{s['healing_strategy_dist'] or '—'}",
    ]
    cost = s.get("cost") or {}
    if cost:
        lines.append(
            f"模型成本：LLM {int(cost.get('llm_calls') or 0)} 次 / "
            f"VLM {int(cost.get('vlm_calls') or 0)} 次，"
            f"约 ¥{float(cost.get('total_cost') or 0.0):.4f}"
        )
    if s.get("failed_jobs"):
        lines.append(f"失败 job：{', '.join(s['failed_jobs'])}")
    if s.get("run_url"):
        lines.append(f"运行详情：{s['run_url']}")
    return lines


def build_payload(provider: str, summary: dict[str, Any]) -> dict[str, Any]:
    """按 provider 组装 webhook 消息体（纯函数）。

    - dingtalk：{msgtype: markdown, markdown: {text}}（钉钉机器人）
    - wecom：{msgtype: markdown, markdown: {content}}（企业微信机器人）
    - slack：{text}（Incoming Webhook）
    - generic：原样摘要（自建服务 / 兼容其他平台自行适配）
    失败告警标题带 ⛔，成功摘要带 ✅。
    """
    icon = "⛔" if summary.get("conclusion") == "failure" else "✅"
    title = (
        f"{icon} AutoAiSelfHeal 回归{'告警' if summary.get('conclusion') == 'failure' else '摘要'}"
    )
    body = "\n".join([f"**{title}**", *_summary_lines(summary)])
    if provider == "dingtalk":
        return {"msgtype": "markdown", "markdown": {"title": title, "text": body}}
    if provider == "wecom":
        return {"msgtype": "markdown", "markdown": {"content": body}}
    if provider == "slack":
        return {"text": body}
    if provider == "generic":
        return {"title": title, **summary}
    raise ValueError(f"未知 provider: {provider}（可选: {', '.join(PROVIDERS)}）")


def _business_error(provider: str, body: bytes) -> str | None:
    """解析 webhook 响应体里的业务错误码；无错误返回 None。

    **为什么必须解析**：钉钉 / 企微机器人在 token 失效、关键词不匹配、被限流时返回的是
    **HTTP 200 + `{"errcode":310000, "errmsg":"..."}`**。只看 HTTP 状态码会判定"发送成功"，
    打印"通知已发送"、`::warning::` 不触发 —— 回归告警静默丢失，正是本模块要消灭的
    "绿色 job 掩盖告警没发出去"。Slack / generic 无此约定，直接跳过。
    """
    if provider not in ("dingtalk", "wecom"):
        return None
    try:
        payload = json.loads(body.decode("utf-8")) if body else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None  # 非 JSON 响应交给调用方的 HTTP 层判断，不额外报错
    if not isinstance(payload, dict):
        return None
    errcode = payload.get("errcode")
    if errcode in (None, 0, "0"):
        return None
    errmsg = payload.get("errmsg") or payload.get("message") or ""
    return f"errcode={errcode} errmsg={errmsg}"


_URL_CREDENTIAL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)


def _sanitize_url(url: str) -> str:
    """脱敏 Webhook URL：剥离 userinfo、query（access_token/key 等）与 fragment。"""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return "<invalid-url>"
    host = parsed.hostname or ""
    if parsed.port is not None:
        host = f"{host}:{parsed.port}"
    return urllib.parse.urlunsplit((parsed.scheme, host, parsed.path, "", ""))


def _sanitize_error_text(exc: BaseException) -> str:
    """清洗异常文本中的完整 URL（防止 HTTPError/URLError 泄露 webhook query token）。"""
    raw = f"{type(exc).__name__}: {exc}"
    return _URL_CREDENTIAL_RE.sub(lambda m: _sanitize_url(m.group(0)), raw)


def send(url: str, payload: dict[str, Any], timeout_s: float = 10.0, *, provider: str = "") -> bool:
    """POST JSON 到 webhook；仅允许 http/https，2xx **且业务 errcode 为 0** 才算成功。

    best-effort：失败记脱敏 warning 返回 False，不抛异常、不炸 CI、不泄露 query token。
    """
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    if scheme not in ("http", "https"):
        logger.warning("webhook URL 协议非法（仅允许 http/https）：scheme=%r", scheme)
        return False
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout_s) as response:
            body = response.read()
        error = _business_error(provider, body)
        if error is not None:
            logger.warning("webhook 返回业务错误（HTTP 成功但未送达）：%s", error)
            return False
        return True
    except Exception as exc:  # noqa: BLE001 - 通知失败不影响 CI 结果
        logger.warning(
            "webhook 推送失败（url=%s，best-effort 忽略）：%s",
            _sanitize_url(url),
            _sanitize_error_text(exc),
        )
        return False


def main(argv: list[str] | None = None) -> int:
    # Windows GBK 控制台无法编码 payload 里的 emoji（⛔/✅）：stdout 按 UTF-8 容错输出
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="自愈回归通知推送")
    parser.add_argument("--provider", default="dingtalk", choices=PROVIDERS)
    parser.add_argument("--summary-file", default="reports/healing-records.json")
    parser.add_argument("--run-url", default="")
    parser.add_argument("--conclusion", default="success", choices=("success", "failure"))
    parser.add_argument("--failed-jobs", default="", help="逗号分隔的失败 job 名")
    args = parser.parse_args(argv)

    webhook_url = os.getenv("WEBHOOK_URL", "").strip()
    if not webhook_url:
        print("WEBHOOK_URL 未配置，跳过通知（exit 0）")
        return 0

    records: list[dict[str, Any]] = []
    cost: dict[str, Any] | None = None
    summary_path = Path(args.summary_file)
    if summary_path.exists():  # 摘要缺失（如 unit 阶段失败）不阻塞告警
        try:
            data = json.loads(summary_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError(f"摘要顶层应为对象，实得 {type(data).__name__}")
            raw_records = data.get("records", [])
            if not isinstance(raw_records, list):
                raise ValueError(f"records 应为列表，实得 {type(raw_records).__name__}")
            records = [r for r in raw_records if isinstance(r, dict)]
            raw_cost = data.get("cost")
            cost = raw_cost if isinstance(raw_cost, dict) else None
        except Exception:  # noqa: BLE001 - 摘要解析失败降级为空摘要
            logger.warning("摘要文件解析失败（按空摘要告警）", exc_info=True)
            # 降级不静默——摘要内容失真会影响告警判断，必须冒泡到注解面板
            warn_annotation(f"自愈记录摘要解析失败（{summary_path}），本次按空摘要发送")
    else:
        print(f"摘要文件不存在（{summary_path}），按空摘要通知")

    summary = build_summary(
        records,
        cost,
        conclusion=args.conclusion,
        run_url=args.run_url,
        failed_jobs=args.failed_jobs,
    )
    ok = send(webhook_url, build_payload(args.provider, summary), provider=args.provider)
    if not ok:
        # 通知失败仍 exit 0（best-effort 设计），但必须显式冒泡（webhook 长期不可达时
        # 此前只有日志 + 一行 print，绿色 job 掩盖了"告警根本没发出去"）
        warn_annotation(
            f"自愈回归通知发送失败（provider={args.provider}，webhook 不可达或非 2xx），"
            "通知未送达，详见日志"
        )
        print("通知发送失败（已忽略，退出码保持 0）")
        return 0
    print("通知已发送")
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(main())

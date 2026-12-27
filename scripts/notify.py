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
import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("selfheal.notify")

# 通知 provider 白名单（payload 格式各异，见 build_payload）
PROVIDERS = ("dingtalk", "wecom", "slack", "generic")

# 单次 webhook 响应最大读取字节数（防恶意或异常网关返回超大响应体耗尽内存）
_MAX_RESPONSE_BYTES = 65536

# 路径型凭据前缀（命中后将后续所有路径段折叠为 ***）
_CREDENTIAL_PATH_PREFIXES = frozenset(
    {"services", "webhooks", "hooks", "hook", "trigger", "token", "secret"}
)
# 仅在后续段非普通动作动词时折叠（兼容企微 /cgi-bin/webhook/send?key=...）
_CONDITIONAL_CREDENTIAL_PREFIXES = frozenset({"webhook"})
_SAFE_WEBHOOK_ACTIONS = frozenset({"send", "notify", "message", "messages", "event", "events"})
_UUID_SEG_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)
_LONG_TOKEN_SEG_RE = re.compile(r"^[A-Za-z0-9._-]{20,}$")


def warn_annotation(message: str) -> None:
    """输出 GitHub Actions 注解：best-effort 失败必须在流水线页面可见。

    - CI：`::warning::` 进 Actions 注解面板（run 页面直接看到，无需翻日志）；
    - 本地：只是一行普通输出，无副作用。
    - **退出码语义不变**（通知失败永远不炸 CI），但"不允许静默失败"由此满足：
      长期故障（webhook 一直不可达 / 摘要文件一直解析失败）会在每次运行的注解里冒泡。
    """
    print(f"::warning::{message}")


def _safe_int(value: Any, default: int = 0) -> int:
    """安全解析整数（bool / NaN / Inf / 非法类型均回落 default）。"""
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return int(num)


def _safe_float(value: Any, default: float = 0.0) -> float:
    """安全解析浮点数（bool / NaN / Inf / 非法类型均回落 default）。"""
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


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
    统计口径与 metrics 一致：成功率、verified（真自愈）率（缺键默认 True）、策略分布。
    空记录（本次运行无自愈）合法，total=0；畸形元素/不可哈希 strategy 容错处理。
    """
    valid_records = [r for r in records if isinstance(r, dict)]
    total = len(valid_records)
    success = sum(1 for r in valid_records if r.get("success"))
    # 与 metrics.compute_metrics 口径严格一致：只有 success=True 才参与"真自愈"计数，
    # 且 HealingRecord.verified 缺键按默认 True 处理（仅显式 False 算 flaky）。
    verified = sum(1 for r in valid_records if r.get("success") and r.get("verified", True))
    # strategy=None（如豁免记录）不计入分布——与 metrics.compute_metrics
    # 的 `if r.strategy:` 口径对齐；不可哈希类型安全字符串化，避免 TypeError 崩 CI。
    strat_counter: Counter[str] = Counter()
    for r in valid_records:
        raw_strat = r.get("strategy")
        if not raw_strat:
            continue
        key = raw_strat if isinstance(raw_strat, str) else str(raw_strat)
        strat_counter[key] += 1
    strategies = dict(strat_counter)
    safe_cost = cost if isinstance(cost, dict) else {}
    return {
        "conclusion": conclusion,
        "run_url": run_url,
        "failed_jobs": [j.strip() for j in str(failed_jobs or "").split(",") if j.strip()],
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "healing_total": total,
        "healing_success": success,
        "healing_success_rate": round(success / total, 3) if total else 0.0,
        "healing_verified": verified,
        "healing_strategy_dist": strategies,
        "cost": safe_cost,
    }


def _summary_lines(s: dict[str, Any]) -> list[str]:
    """摘要 → 人类可读行列表（各 provider 共用文案，markdown 明文）。"""
    lines = [
        f"自愈摘要：共 {_safe_int(s.get('healing_total'))} 次，成功率 {_safe_float(s.get('healing_success_rate')):.0%}，"
        f"真自愈 {_safe_int(s.get('healing_verified'))} 次",
        f"策略分布：{s.get('healing_strategy_dist') or '—'}",
    ]
    cost = s.get("cost")
    if isinstance(cost, dict) and cost:
        lines.append(
            f"模型成本：LLM {_safe_int(cost.get('llm_calls'))} 次 / "
            f"VLM {_safe_int(cost.get('vlm_calls'))} 次，"
            f"约 ¥{_safe_float(cost.get('total_cost')):.4f}"
        )
    if s.get("failed_jobs"):
        lines.append(f"失败 job：{', '.join(str(j) for j in s['failed_jobs'])}")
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


def _looks_like_secret_segment(segment: str) -> bool:
    """判定单个路径段是否形似内嵌凭据（UUID / 冒号分隔 Bot Token / 高熵长串）。"""
    if not segment:
        return False
    if ":" in segment or _UUID_SEG_RE.fullmatch(segment):
        return True
    return bool(
        _LONG_TOKEN_SEG_RE.fullmatch(segment)
        and any(c.isdigit() for c in segment)
        and any(c.isalpha() for c in segment)
    )


def _sanitize_path(path: str) -> str:
    """分段脱敏路径型 Webhook 凭据（如 Slack `/services/Txxx/Bxxx/SECRET` → `/services/***`）。"""
    if not path:
        return ""
    parts = path.split("/")
    out: list[str] = []
    for idx, seg in enumerate(parts):
        lower = seg.lower()
        has_next = any(p for p in parts[idx + 1 :])
        if lower in _CREDENTIAL_PATH_PREFIXES and has_next:
            out.append(seg)
            out.append("***")
            break
        if lower in _CONDITIONAL_CREDENTIAL_PREFIXES and has_next:
            next_seg = next((p for p in parts[idx + 1 :] if p), "").lower()
            if next_seg not in _SAFE_WEBHOOK_ACTIONS:
                out.append(seg)
                out.append("***")
                break
        if _looks_like_secret_segment(seg):
            out.append("***")
        else:
            out.append(seg)
    return "/".join(out)


def _sanitize_url(url: str) -> str:
    """脱敏 Webhook URL：剥离 userinfo、query（access_token/key 等）、fragment 与路径型 token。"""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return "<invalid-url>"
    host = parsed.hostname or ""
    if parsed.port is not None:
        host = f"{host}:{parsed.port}"
    return urllib.parse.urlunsplit((parsed.scheme, host, _sanitize_path(parsed.path), "", ""))


def _sanitize_error_text(exc: BaseException) -> str:
    """清洗异常文本中的完整 URL（防止 HTTPError/URLError 泄露 webhook query/path token）。"""
    raw = f"{type(exc).__name__}: {exc}"
    return _URL_CREDENTIAL_RE.sub(lambda m: _sanitize_url(m.group(0)), raw)


def _sign_dingtalk_url(url: str, secret: str, *, timestamp_ms: int | None = None) -> str:
    """按钉钉自定义机器人安全规范为 URL 附加 HMAC-SHA256 `timestamp` 与 `sign` 参数。"""
    ts = str(int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms))
    string_to_sign = f"{ts}\n{secret}".encode()
    digest = hmac.new(secret.encode("utf-8"), string_to_sign, digestmod=hashlib.sha256).digest()
    sign = base64.b64encode(digest).decode("utf-8")

    parsed = urllib.parse.urlsplit(url)
    params = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if k not in ("timestamp", "sign")
    ]
    params.extend([("timestamp", ts), ("sign", sign)])
    new_query = urllib.parse.urlencode(params)
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment)
    )


def _read_response_body(response: Any) -> bytes:
    """带上限（64 KiB）读取响应体，同时兼容无参 read() 的轻量单测替身。"""
    try:
        raw = response.read(_MAX_RESPONSE_BYTES)
    except TypeError:
        raw = response.read()
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw[:_MAX_RESPONSE_BYTES])
    return b""


def send(
    url: str,
    payload: dict[str, Any],
    timeout_s: float = 10.0,
    *,
    provider: str = "",
    secret: str = "",
) -> bool:
    """POST JSON 到 webhook；仅允许 http/https，2xx **且业务 errcode 为 0** 才算成功。

    best-effort：失败记脱敏 warning 返回 False，不抛异常、不炸 CI、不泄露 query/path token。
    当 provider == 'dingtalk' 且提供 secret 时，自动附加钉钉 HMAC-SHA256 加签参数。
    """
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    if scheme not in ("http", "https"):
        logger.warning("webhook URL 协议非法（仅允许 http/https）：scheme=%r", scheme)
        return False
    target_url = _sign_dingtalk_url(url, secret) if (provider == "dingtalk" and secret) else url
    try:
        req = urllib.request.Request(
            target_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout_s) as response:
            body = _read_response_body(response)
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
    # Windows GBK 控制台无法编码 payload 里的 emoji（⛔/✅）：stdout/stderr 均按 UTF-8 容错输出
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="自愈回归通知推送")
    parser.add_argument("--provider", default="dingtalk", choices=PROVIDERS)
    parser.add_argument("--summary-file", default="reports/healing-records.json")
    parser.add_argument("--run-url", default="")
    parser.add_argument("--conclusion", default="success", choices=("success", "failure"))
    parser.add_argument("--failed-jobs", default="", help="逗号分隔的失败 job 名")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="仅组装并打印 webhook 消息体预览，不实际发起网络请求",
    )
    args = parser.parse_args(argv)

    webhook_url = os.getenv("WEBHOOK_URL", "").strip()
    webhook_secret = os.getenv("WEBHOOK_SECRET", "").strip()
    if not args.dry_run and not webhook_url:
        print("WEBHOOK_URL 未配置，跳过通知（exit 0）")
        return 0

    try:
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
        payload = build_payload(args.provider, summary)
        if args.dry_run:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        send_kwargs: dict[str, Any] = {"provider": args.provider}
        if webhook_secret:
            send_kwargs["secret"] = webhook_secret
        ok = send(webhook_url, payload, **send_kwargs)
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
    except Exception as exc:  # noqa: BLE001 - 顶层兜底：任何畸形数据或组装异常绝不以非 0 破坏 CI
        logger.warning(
            "通知组装或发送发生未预期异常（已降级为 exit 0）：%s", _sanitize_error_text(exc)
        )
        warn_annotation(f"自愈回归通知处理异常（已忽略，退出码保持 0）：{type(exc).__name__}")
        print("通知处理异常（已忽略，退出码保持 0）")
        return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(main())

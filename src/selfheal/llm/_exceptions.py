# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""LLM 层异常定义（分级）。

不可用故障按**可恢复性**分级：此前全层只有一个 UnavailableError，
401（key 失效/无权限）与 429/超时（瞬态）同级，调用方无法判断"该重试还是该报警"。
现在：

- UnavailableError：基类（SDK 缺失 / 返回为空 / 未归类），既有 `except UnavailableError`
  的降级契约**完全不变**（零回归）。
- TransientUnavailableError：瞬态（限流 429 / 超时 / 连接失败 / 5xx）——可重试。
- FatalUnavailableError：不可恢复（鉴权 401/403、参数错、模型不存在）——重试无用，
  且几乎总是"配置写错"（如 key 与 base_url 不属于同一平台），需要立刻可见而非静默降级。
- CircuitOpenError（D25）：熔断器打开时的短路异常，同属 UnavailableError 家族，
  既有降级链无需改动即可接管。

分类不 import openai（SDK 是可选依赖，决策 D7），按 `status_code` 属性优先、异常类名兜底。
独立成文件以避免 openai_client / factory / 调用方之间循环 import。
"""

from __future__ import annotations

import contextlib
from typing import Literal
from urllib.parse import urlsplit


class UnavailableError(Exception):
    """模型能力不可用（基类）。上层（orchestrator / 诊断 / 策略）捕获后优雅降级。"""


class TransientUnavailableError(UnavailableError):
    """瞬态不可用（限流 / 超时 / 连接失败 / 服务端 5xx）：可重试。"""


class FatalUnavailableError(UnavailableError):
    """不可恢复（鉴权 / 权限 / 参数 / 模型不存在）：重试无用，需人工核对配置与密钥。"""


class CircuitOpenError(UnavailableError):
    """熔断打开（或半开探针在飞）：本次调用直接短路，由既有降级链接管。

    D25：继承 `UnavailableError` 是**刻意**的——上层（诊断 / 语义 / 视觉策略）
    早已按 `except UnavailableError` 做优雅降级，新增异常不需要任何调用方改动。
    """


# 无 status_code 时的类名兜底集合（openai SDK 异常类名）
_FATAL_NAMES = frozenset(
    {
        "AuthenticationError",
        "PermissionDeniedError",
        "NotFoundError",
        "BadRequestError",
        "UnprocessableEntityError",
    }
)
# 瞬态类名兜底。除 openai SDK 自带异常外，还收录 **httpx / 内置** 的超时与连接类：
# 兼容端点常把底层 httpx 异常直接抛出（ReadTimeout / ConnectError / RemoteProtocolError），
# 早期只认 `*TimeoutError` 命名，导致"典型瞬态既不复试也不计熔断"（静默降级为基类）。
_TRANSIENT_NAMES = frozenset(
    {
        "RateLimitError",
        "APITimeoutError",
        "APIConnectionError",
        "InternalServerError",
        "ConflictError",
        # httpx / 内置超时与连接故障（OpenAI 兼容网关的常见裸抛出形态）
        "TimeoutError",
        "TimeoutException",
        "ReadTimeout",
        "WriteTimeout",
        "PoolTimeout",
        "ConnectTimeout",
        "APIConnectionTimeoutError",
        "ConnectError",
        "ConnectionError",
        "RemoteProtocolError",
        "LocalProtocolError",
    }
)

# 可容忍的状态码形态：int，或能转成 int 的数字串（部分 SDK 把状态码放在响应对象里且为 str）
_STATUS_TRANSIENT = frozenset({408, 409, 429})
_STATUS_FATAL = frozenset({400, 401, 403, 404, 405, 422})


def _status_code(exc: BaseException) -> int | None:
    """尽力取 HTTP 状态码：`exc.status_code` → `exc.response.status_code`，兼容 int/数字串。

    为什么读 `response`：httpx 的 `HTTPStatusError` 把码放在 `exc.response.status_code`，
    早期只读 `exc.status_code` 会让 429/5xx 落回基类（不重试、不计熔断），属静默失效。
    """
    for holder in (exc, getattr(exc, "response", None)):
        if holder is None:
            continue
        raw = getattr(holder, "status_code", None)
        if isinstance(raw, bool):  # bool 是 int 子类，`True` 不是状态码
            continue
        if isinstance(raw, int):
            return raw
        if isinstance(raw, str):
            try:
                return int(raw.strip())
            except ValueError:
                continue
    return None


def _endpoint_label(base_url: str) -> str:
    """端点标识：只保留主机与端口，**剥掉 userinfo**（URL 内嵌的 key 不得进日志）。

    `urlsplit(...).netloc` 会原样保留 `user@host`；网关类端点常见
    `https://<key>@host/v1` 写法，若直接用 netloc，密钥会随异常消息进入日志与报告附件。
    """
    parsed = urlsplit(base_url)
    host = parsed.hostname or ""
    if not host:
        return ""
    port = parsed.port
    return f"{host}:{port}" if port else host


def _classify_level(exc: BaseException) -> Literal["fatal", "transient", "unknown"]:
    """单个异常的可恢复性分级：严格先按 status_code，再按内置连接/超时类型与类名。"""
    status = _status_code(exc)
    if status is not None:
        if status in _STATUS_FATAL:
            return "fatal"
        if status in _STATUS_TRANSIENT or status >= 500:
            return "transient"

    name = type(exc).__name__
    if name in _FATAL_NAMES:
        return "fatal"
    if isinstance(exc, (TimeoutError, ConnectionError)) or name in _TRANSIENT_NAMES:
        return "transient"
    return "unknown"


def classify_sdk_error(
    exc: BaseException,
    *,
    provider: str,
    model: str,
    base_url: str | None = None,
) -> UnavailableError:
    """把 SDK 原始异常归一化为分级 UnavailableError。

    错误信息带上 provider / model / 端点主机（**不含路径与密钥**）：实测表明
    "key 与端点不属于同一平台"这种高频配置故障此前只表现为一句
    `模型调用失败: AuthenticationError`，无法定位——补上归属信息即可自查。

    分级优先级：先严格按 `status_code` 分级，再按 `isinstance(..., (TimeoutError, ConnectionError))`
    与异常类名分级；若外层未归类，再向下一层探测 `exc.__cause__`（如 SDK 包装底层的
    `ConnectionResetError` / `ConnectionRefusedError` / `BrokenPipeError`）。

    Args:
        exc: SDK 抛出的原始异常。
        provider: 配置中的 provider 名（如 openai）。
        model: 配置中的模型名。
        base_url: 端点 URL（仅取其主机名用于诊断）。

    Returns:
        按可恢复性分级后的 UnavailableError 实例（由调用方 raise ... from exc）。
    """
    name = type(exc).__name__
    where = f"provider={provider!r} model={model!r}"
    if base_url:
        with contextlib.suppress(ValueError):
            endpoint = _endpoint_label(base_url)
            if endpoint:
                where = f"{where} endpoint={endpoint!r}"

    level = _classify_level(exc)
    if level == "unknown" and exc.__cause__ is not None:
        level = _classify_level(exc.__cause__)

    if level == "fatal":
        hint = "（配置或密钥类故障，重试无用：请核对 api_key_env 的密钥与 base_url/model 是否属同一平台）"
        return FatalUnavailableError(f"模型调用失败: {name} {where}{hint}")
    if level == "transient":
        return TransientUnavailableError(f"模型调用失败: {name} {where}（瞬态故障，可重试）")
    return UnavailableError(f"模型调用失败: {name} {where}")

# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""OpenAI 兼容 LLM 客户端（决策 D2 落地）。

一个实现通过 base_url + model 覆盖 OpenAI / DeepSeek / Qwen / 智谱 等全部
OpenAI 兼容接口，provider 切换只改配置、不改代码。

关键设计：openai SDK 在 chat() 内**惰性导入**——本模块顶层不依赖 openai，
未安装该包的纯逻辑环境（如 CI 单测）也能 import；SDK 缺失时抛 UnavailableError，
由上层（诊断 / 语义策略）捕获后优雅降级。

实现要点：
- 异常按可恢复性分级（见 llm/_exceptions.py），错误信息带 provider/model/端点主机；
  `max_retries` 显式设置并可配置（不继承 SDK 默认值，避免一次失败触发多次付费调用）。
- `timeout_s` / `max_tokens` / `max_retries` 由 config.LLMConfig 透传（不再写死在签名里，
  否则 `extra='forbid'` 会让用户无法在 llm: 段配置它们）。
- `chat()` 的 `**kwargs` 改为**显式拒绝**——抽象接口（base.py）与调用方都在转发 kwargs，
  实现若完全忽略，等于"传了就丢"（如 `chat(..., max_tokens=100)` 静默按构造值发送）。
- 输出上限字段名可配置（`max_tokens_field`）。新模型族要求 `max_completion_tokens`，
  且不兼容自定义 temperature；切换字段名时**省略 temperature**（不发 1 之外的非法值），
  被忽略的 temperature 记 warning（不静默）。
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
from typing import Any, Literal

from selfheal.llm._exceptions import TransientUnavailableError, UnavailableError, classify_sdk_error
from selfheal.llm.base import ChatMessage, LLMClient
from selfheal.llm.registry import register_llm

logger = logging.getLogger(__name__)

# 输出上限字段名：新模型族改用 max_completion_tokens，两者互斥，只能出现一个。
MaxTokensField = Literal["max_tokens", "max_completion_tokens"]


def get_api_key(env_var: str) -> str | None:
    """从环境变量读取密钥；缺失或空白返回 None。"""
    value = os.getenv(env_var, "")
    return value.strip() or None


def _normalize_content(content: Any) -> str:
    """把 SDK 返回的 content 归一为字符串。

    部分 OpenAI 兼容网关即便纯文本请求也返回 content 数组
    （`[{"type": "text", "text": "..."}]`）。不归一化时，下游 `extract_json` 会在
    `text.strip()` 处抛 `AttributeError`，被策略层的 `except Exception` 吞成"模型没给答案"，
    排障时完全看不到真实原因。
    """
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            else:
                text = getattr(item, "text", None)
                if text:
                    parts.append(str(text))
        return "".join(parts)
    return str(content)


def _check_truncation(choice: Any, *, provider: str, model: str) -> None:
    """输出被截断（`finish_reason == "length"`）时抛瞬态异常，而不是把半截 JSON 当答案。

    此前全层不读 `finish_reason`：截断时返回半截 JSON，`extract_json` 解析失败返回 None，
    策略层 `return None` —— 现象是"策略没有产出候选"，与"模型确实找不到"无从区分，
    而且钱已经花了。归类为瞬态（可重试）会让上层按既有退避策略再试一次，
    并在熔断计数里留痕。
    """
    finish_reason = getattr(choice, "finish_reason", None)
    if finish_reason != "length":
        return
    raise TransientUnavailableError(
        f"模型输出被截断（finish_reason='length'）：provider={provider!r} model={model!r}，"
        "请调大 llm.max_tokens / vision.max_tokens"
    )


def reject_unsupported_kwargs(api: str, unsupported: dict[str, Any]) -> None:
    """拒绝未支持的调用期参数：显式抛 ``TypeError``，列出参数名与去路。

    为什么抛 TypeError 而非 UnavailableError：传错的 kwargs 是**编程错误**（拼错 / 误以为
    支持调用级覆盖），不是模型服务不可用。抛 UnavailableError 会被上层
    `except UnavailableError` 静默降级（策略跳过、llm_calls=0），故障反而更难发现；
    TypeError 是调用方 bug 的自然语义，且在策略层的兜底 `except Exception` 中仍被记为
    warning（不中断流水线）。要调温度 / 上限请改 `config/settings.yaml` 的 llm:/vision: 段。
    """
    if not unsupported:
        return
    names = "、".join(sorted(unsupported))
    raise TypeError(
        f"{api}() 不支持参数 [{names}]：本实现只接受签名内声明的参数，"
        f"不再静默丢弃。温度 / 上限 / 超时请改 config/settings.yaml 的 llm:/vision: 段。"
    )


class OpenAICompatibleLLM(LLMClient):
    """基于 openai SDK 的 OpenAI 兼容客户端（惰性初始化底层 client）。"""

    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        base_url: str | None = None,
        temperature: float = 0.0,
        timeout_s: float = 15.0,
        max_tokens: int = 2000,
        max_tokens_field: MaxTokensField = "max_tokens",
        max_retries: int = 2,
        provider: str = "openai",
    ):
        self._api_key = api_key
        self._model = model
        self._base_url = base_url
        self._temperature = temperature
        self._timeout_s = timeout_s
        self._max_tokens = max_tokens
        self._max_tokens_field = max_tokens_field
        self._max_retries = max_retries
        self._provider = provider
        self._client: Any | None = None
        self._client_lock = threading.Lock()
        self._temperature_ignored_warned = False

    def _ensure_client(self) -> Any:
        """惰性创建底层 OpenAI client（双检锁线程安全）；SDK 缺失时抛 UnavailableError。"""
        if self._client is None:
            with self._client_lock:
                if self._client is None:
                    try:
                        from openai import OpenAI  # 惰性导入：避免顶层强依赖
                    except ImportError as exc:
                        raise UnavailableError("未安装 openai 包，无法使用 LLM 能力") from exc
                    kwargs: dict[str, Any] = {
                        "api_key": self._api_key,
                        "timeout": self._timeout_s,
                        # 显式重试策略：不依赖 SDK 默认值（默认重试不可见也不可控）
                        "max_retries": self._max_retries,
                    }
                    if self._base_url:
                        kwargs["base_url"] = self._base_url
                    self._client = OpenAI(**kwargs)
        return self._client

    def _request_payload(self, messages: list[ChatMessage]) -> dict[str, Any]:
        """构造 chat.completions.create 的关键字参数（字段名与 temperature 兼容性）。

        - 输出上限**只用一种字段名**：`max_tokens` 或 `max_completion_tokens`（互斥，
          同时发送会被服务端按未知/非法参数 400 拒绝）。
        - `max_completion_tokens` 族（推理模型）不接受自定义 temperature，故**省略该键**，
          由服务端用自身默认值；配置里的 temperature 若与默认不同则记一次 warning，
          不静默丢弃用户意图。
        """
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            self._max_tokens_field: self._max_tokens,
        }
        if self._max_tokens_field == "max_completion_tokens":
            if self._temperature != 1.0 and not self._temperature_ignored_warned:
                self._temperature_ignored_warned = True
                logger.warning(
                    "max_tokens_field=max_completion_tokens：该模型族不支持自定义 temperature，"
                    "已省略（配置值 %.2f 不生效；需要固定温度请改用 max_tokens 字段族）",
                    self._temperature,
                )
        else:
            payload["temperature"] = self._temperature
        return payload

    def chat(self, messages: list[ChatMessage], **kwargs: Any) -> str:
        """发送对话请求并返回文本回复。

        降级契约收敛：SDK 调用统一捕获并转抛 UnavailableError（from exc 保留原因），
        调用方只需捕获 UnavailableError 即可完成降级，不依赖裸 except Exception。
        转抛的是**分级**子类（Fatal / Transient），信息含 provider/model/端点主机。
        未支持的调用期参数显式抛 ``TypeError``（见 reject_unsupported_kwargs）。
        """
        reject_unsupported_kwargs("OpenAICompatibleLLM.chat", kwargs)
        client = self._ensure_client()
        try:
            resp = client.chat.completions.create(**self._request_payload(messages))
        except UnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001 - SDK 网络/鉴权/限流异常归一化
            raise classify_sdk_error(
                exc, provider=self._provider, model=self._model, base_url=self._base_url
            ) from exc
        choices = getattr(resp, "choices", None) if resp is not None else None
        if not choices:
            raise UnavailableError("模型返回了空 choices")
        choice = choices[0]
        if choice is None:
            raise UnavailableError("模型返回了空 choice")
        _check_truncation(choice, provider=self._provider, model=self._model)
        message = getattr(choice, "message", None)
        if message is None:
            raise UnavailableError("模型返回了空 message")
        content = getattr(message, "content", None)
        if content is None:
            raise UnavailableError("模型返回了空内容")
        return _normalize_content(content)

    def close(self) -> None:
        """幂等释放底层 client（生命周期管理用，线程安全）。"""
        with self._client_lock:
            client = self._client
            self._client = None
        if client is not None:
            # 释放失败不掩盖业务异常（suppress 等价于 try-except-pass）
            with contextlib.suppress(Exception):
                client.close()


@register_llm("openai")
def _openai_factory(api_key: str, model: str, **kwargs: Any) -> OpenAICompatibleLLM:
    """openai provider 注册工厂；kwargs 透传给构造函数。"""
    return OpenAICompatibleLLM(api_key, model, **kwargs)

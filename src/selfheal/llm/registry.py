# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""模型 provider 注册表。

通过名字注册/获取 LLMClient 与 VisionClient 实现，实现业务与具体 SDK 解耦。
当前已注册：openai（OpenAICompatibleLLM / OpenAICompatibleVLM，见 openai_client / openai_vision）。
新 provider 在此或独立模块实现具体 client 并注册。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from selfheal.llm.base import LLMClient, VisionClient

logger = logging.getLogger(__name__)

_REGISTRY_LOCK = threading.Lock()
_LLM_FACTORIES: dict[str, Callable[..., LLMClient]] = {}
_VISION_FACTORIES: dict[str, Callable[..., VisionClient]] = {}


def register_llm(name: str):
    """装饰器：注册一个 LLM client 工厂。用法：@register_llm("openai")"""

    def deco(factory: Callable[..., LLMClient]):
        with _REGISTRY_LOCK:
            if name in _LLM_FACTORIES and _LLM_FACTORIES[name] is not factory:
                logger.warning("LLM provider %r 已注册，将被新工厂覆盖", name)
            _LLM_FACTORIES[name] = factory
        return factory

    return deco


def register_vision(name: str):
    def deco(factory: Callable[..., VisionClient]):
        with _REGISTRY_LOCK:
            if name in _VISION_FACTORIES and _VISION_FACTORIES[name] is not factory:
                logger.warning("Vision provider %r 已注册，将被新工厂覆盖", name)
            _VISION_FACTORIES[name] = factory
        return factory

    return deco


def get_llm(name: str, **kwargs) -> LLMClient:
    with _REGISTRY_LOCK:
        factory = _LLM_FACTORIES.get(name)
        available = list(_LLM_FACTORIES)
    if factory is None:
        raise KeyError(f"未注册的 LLM provider: {name}（可用: {available}）")
    return factory(**kwargs)


def get_vision(name: str, **kwargs) -> VisionClient:
    with _REGISTRY_LOCK:
        factory = _VISION_FACTORIES.get(name)
        available = list(_VISION_FACTORIES)
    if factory is None:
        raise KeyError(f"未注册的 Vision provider: {name}（可用: {available}）")
    return factory(**kwargs)


def llm_provider_names() -> list[str]:
    """已注册的 LLM provider 名（供工厂做"配置笔误"预检，避免用 KeyError 做控制流）。"""
    with _REGISTRY_LOCK:
        return list(_LLM_FACTORIES)


def vision_provider_names() -> list[str]:
    """已注册的 VLM provider 名。"""
    with _REGISTRY_LOCK:
        return list(_VISION_FACTORIES)

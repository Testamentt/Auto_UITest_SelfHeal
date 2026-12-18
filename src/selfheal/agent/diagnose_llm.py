# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""LLM 智能诊断（继承规则式）。

借助 LLM 结合精简 DOM + 失败上下文判定根因，白名单约束输出：
- 熔断开启（CircuitOpenError）→ 记 debug 立即中止重试，降级回规则式；
- 其他调用异常（网络 / SDK）→ 记 warning 并重试，耗尽后**降级回规则式**（保留 failure 上下文）。
- 模型有回复但越界 / 解析失败 → 返回 "unknown"。
绝不向上抛异常，保证闭环在模型不可用时仍可运行。
"""

from __future__ import annotations

import logging

from selfheal.agent.diagnose import Diagnoser, FailureContext
from selfheal.collect.collector import Scene
from selfheal.dom import (  # 自 llm.io 归位（llm 层不得依赖 agent）
    build_compact_dom,
    interactive_candidates,
)
from selfheal.llm._exceptions import CircuitOpenError
from selfheal.llm.base import ChatMessage, LLMClient
from selfheal.llm.io import extract_json, safe_str

logger = logging.getLogger(__name__)

# 允许的根因白名单（与规则式/负反馈 4 类定位故障口径对齐）
_ALLOWED_CAUSES = frozenset(
    {"not_found", "not_visible", "covered", "not_interactive", "timeout", "unknown"}
)

_PROMPT_TEMPLATE = """你是 Web UI 自动化测试专家。定位器匹配失败，请判断根因。
原始选择器: {selector}
页面 URL: {url}
失败信息: {failure_type} {failure_msg}
当前页面可交互元素索引:
{compact_dom}
要求: 只输出一个 JSON 对象，不要输出解释:
{{"root_cause": "not_found|not_visible|covered|not_interactive|timeout|unknown", "reason": "30字以内的中文原因"}}"""


class LLMDiagnoser(Diagnoser):
    """LLM 根因诊断器；不可用时回退规则式。"""

    def __init__(self, client: LLMClient, *, max_attempts: int = 1):
        super().__init__()
        self._client = client
        self._max_attempts = max_attempts

    def diagnose(
        self,
        scene: Scene,
        selector: str,
        failure: FailureContext | None = None,
    ) -> str:
        prompt = _PROMPT_TEMPLATE.format(
            selector=selector,
            url=scene.url,
            failure_type=(failure.failure_type if failure else None) or "",
            failure_msg=(failure.message if failure else None) or "",
            compact_dom="\n".join(
                build_compact_dom(scene.dom_snapshot, elements=interactive_candidates(scene))
            )
            or "(空)",
        )
        for _ in range(max(1, self._max_attempts)):
            try:
                reply = self._client.chat([ChatMessage("user", prompt)])
            except CircuitOpenError:
                logger.debug("LLM 诊断跳过：熔断器处于打开状态，直接降级规则式")
                break
            except Exception:  # noqa: BLE001 - 调用失败尝试下轮，耗尽后规则式兜底
                logger.warning("LLM 诊断调用异常，准备重试或降级规则式", exc_info=True)
                continue
            data = extract_json(reply)
            cause = safe_str(data, "root_cause") if data else ""
            if cause in _ALLOWED_CAUSES:
                return cause
            return "unknown"  # 模型回复了但越界/解析失败 → 未知
        return super().diagnose(scene, selector, failure)  # 调用异常耗尽 → 规则式兜底

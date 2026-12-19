# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""DOM 精简：把完整 DOM 快照压缩为"逐行的可交互元素索引"，控制给 LLM 的 token 量。

归属理由：本模块依赖 agent/dom 的解析（parse_interactive_elements）与稳定定位器
生成（build_stable_selector），属于 agent 侧的"模型输入准备"——放在 llm/ 会让
provider 无关的 LLM 抽象层反向依赖 agent 层（llm→agent 分层违规，违背分层约定：
四层架构中 llm 位于 agent 之下，见 tests/unit/test_layering.py）。llm/io.py 只保留纯 I/O 编解码工具
（extract_json / safe_str / safe_float）。
"""

from __future__ import annotations

from selfheal.dom.parser import Element, parse_interactive_elements
from selfheal.dom.selector_builder import build_stable_selector


def build_compact_dom(
    dom: str | None,
    max_elems: int = 60,
    max_text: int = 24,
    *,
    elements: list[Element] | None = None,
) -> list[str]:
    """把 DOM 快照或已抽取的元素列表压缩为可交互元素索引（每行一条）。

    复用 dom 的解析与稳定定位器生成；优先排稳定属性齐全的元素，
    封顶 max_elems 条、文本截断 max_text 字符，控制给 LLM 的 token 量。
    """
    if elements is None:
        if not dom:
            return []
        elements = parse_interactive_elements(dom)
    scored_rows: list[tuple[int, int, str]] = []
    seen: set[str] = set()
    for idx, el in enumerate(elements):
        selector = build_stable_selector(el)
        if not selector:
            continue
        text = _truncate(el.text.strip(), max_text)
        parts = [el.tag, f"selector={selector!r}"]
        if text:
            parts.append(f"text={text!r}")
        acc = _truncate(el.field("accessible_name"), max_text)
        if acc and acc != el.text.strip() and acc != el.attr("aria-label"):
            parts.append(f"acc={acc!r}")
        for attr_name in ("id", "data-testid", "aria-label", "name", "placeholder"):
            value = el.attr(attr_name)
            if value:
                parts.append(f"{attr_name}={value!r}")
        if getattr(el, "in_shadow", False):
            parts.append("[shadow]")
        line = " ".join(parts)
        if line not in seen:  # 去重（属性可能相同）
            seen.add(line)
            priority = int(bool(el.attr("data-testid"))) + int(bool(el.attr("id")))
            scored_rows.append((priority, idx, line))
    # 稳定属性齐全（data-testid/id）优先排在前面，同优先级保原序
    scored_rows.sort(key=lambda item: (-item[0], item[1]))
    return [line for _, _, line in scored_rows[:max_elems]]


def _truncate(text: str, max_chars: int) -> str:
    return text if len(text) <= max_chars else text[: max_chars - 1] + "…"

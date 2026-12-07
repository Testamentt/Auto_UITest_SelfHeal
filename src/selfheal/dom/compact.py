# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""DOM 精简：把完整 DOM 快照压缩为"逐行的可交互元素索引"，控制给 LLM 的 token 量。

分层位置（D19，见 tests/unit/test_layering.py）：本模块归属中立 `selfheal.dom` 包，
仅依赖同包 `parser` 与 `selector_builder`，供上层诊断与语义策略统一准备紧凑上下文，
避免 `llm/` 层承载 DOM 解析职责或反向依赖业务层。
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
    折叠换行并按 max_text 截断、封顶 max_elems 条，控制给 LLM 的 token 量。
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
        clean_text = " ".join(el.text.split())
        text = _truncate(clean_text, max_text)
        parts = [el.tag, f"selector={selector!r}"]
        if text:
            parts.append(f"text={text!r}")
        clean_acc = " ".join(el.field("accessible_name").split())
        acc = _truncate(clean_acc, max_text)
        clean_aria = " ".join(el.attr("aria-label").split())
        if acc and clean_acc != clean_text and clean_acc != clean_aria:
            parts.append(f"acc={acc!r}")
        for attr_name in (
            "id",
            "data-testid",
            "aria-label",
            "name",
            "placeholder",
            "role",
            "type",
        ):
            value = " ".join(el.attr(attr_name).split())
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
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars == 1:
        return "…"
    return text[: max_chars - 1] + "…"

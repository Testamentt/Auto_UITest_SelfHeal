# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""稳定定位器生成子模块——data-testid > id > 文本 > aria-label 优先级链。

原 agent/dom.py 按职责拆分而来（见 dom/__init__.py 导出）。

属性/文本值统一转义（含引号）：值里带 `"` 会生成非法选择器
（CSS 属性选择器直接解析报错）；换行折成空格，避免 text 选择器跨行失配。
实测语义（Playwright）：`text="关闭"` 是**精确匹配**（整串相等、大小写敏感），`text=关闭` 才是
子串匹配——本模块产出带引号形式，故不会把"关闭"扩大到"关闭订单"。
"""

from __future__ import annotations

import re

from selfheal.dom.parser import Element

# 可安全用作 CSS `#id` 选择器的标识符：须以字母或下划线开头，后接字母/数字/下划线/连字符。
# 数字或连字符加数字开头的 id（如 `123`、`-1`）在 CSS `#id` 语法中非法，必须走 `[id="..."]` 属性选择器。
_SAFE_ID_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")


def _escape(value: str) -> str:
    """转义 CSS 属性选择器双引号字面量中的反斜杠、引号与换行（换行按 CSS 规范转义为 `\\a `）。"""
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r\n", "\\a ")
        .replace("\n", "\\a ")
        .replace("\r", "\\d ")
    )


def _escape_text(value: str) -> str:
    """规整并转义 Playwright `text="..."` 字面量：折叠连续空白并转义反斜杠与引号。"""
    collapsed = " ".join(value.split())
    return collapsed.replace("\\", "\\\\").replace('"', '\\"')


def _split_chain_outside_quotes(selector: str) -> list[str]:
    """按引号外的 `>>` 拆出 Playwright 链式定位器各段（不误拆属性值内的 `>>`）。"""
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(selector)
    while i < n:
        ch = selector[i]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(selector[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ">" and i + 1 < n and selector[i + 1] == ">":
            parts.append("".join(buf))
            buf = []
            i += 2
            continue
        buf.append(ch)
        i += 1
    parts.append("".join(buf))
    return parts


def is_xpath_selector(selector: str | None) -> bool:
    """判断定位器是否包含 XPath 语法（Shadow DOM 内禁止使用，因 Playwright XPath 不穿透 shadowRoot）。"""
    s = (selector or "").strip()
    if not s:
        return False
    for raw_seg in _split_chain_outside_quotes(s):
        seg = raw_seg.strip()
        if not seg:
            continue
        low = seg.lower()
        if seg.startswith(("//", "..", "(//", ".//", "(.//")) or low.startswith("xpath="):
            return True
    return False


def build_stable_selector(el: Element) -> str | None:
    """由候选元素生成稳定的 Playwright 定位器（Shadow DOM 强制零 XPath，仅产可穿透 CSS/属性/文本）。"""
    if testid := el.attr("data-testid"):
        return f'[data-testid="{_escape(testid)}"]'
    if el_id := el.attr("id"):
        # id 含 CSS 特殊字符（: . [ ] 空格等）时用属性选择器，避免生成非法 CSS
        return f'[id="{_escape(el_id)}"]' if not _SAFE_ID_RE.fullmatch(el_id) else f"#{el_id}"
    if text := el.field("text"):
        return f'text="{_escape_text(text)}"'
    if aria := el.attr("aria-label"):
        return f'[aria-label="{_escape(aria)}"]'
    if getattr(el, "in_shadow", False):
        tag = el.tag or "*"
        for attr_name in ("name", "placeholder", "title"):
            if val := el.attr(attr_name):
                return f'{tag}[{attr_name}="{_escape(val)}"]'
    return None

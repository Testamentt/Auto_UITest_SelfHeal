# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""智能诊断（规则式，无 LLM）。

规则式定位器诊断不接入大模型，按以下优先级对失败根因做确定性分类：
1. 失败消息中的确定性 Playwright 运行时特征：
   - `"intercepts pointer events"` → `"covered"`
   - `"not visible"` / `"is hidden"` → `"not_visible"`
   - `"not enabled"` / `"is disabled"` / `"not editable"` → `"not_interactive"`
   （使 `persistence.py` 保守负反馈门控 4 分支 C 在生产环境真实可达）
2. 静态 DOM + `scene.native_elements`（含 open Shadow DOM）主键存在性检查：
   - `not_found`：过滤 CSS/Playwright 语法关键字与常见标签名后的真实选择器主键在 DOM 与原生元素中均不存在；
   - `unknown`：主键仍存在或无法提取有效主键。

LLM 诊断（diagnose_llm.LLMDiagnoser）继承本类；
本规则式保留为降级基底（LLM 不可用时回退到它）。

`FailureContext` 的定义已上移到中立 DTO 层 `selfheal.contracts`
（engine 层也要构造它，DTO 留在 agent 会让下层反向依赖上层，见 docs/decisions.md D19）；
本模块保留 re-export，`from selfheal.agent.diagnose import FailureContext` 继续可用（零破坏）。
"""

from __future__ import annotations

import re

from selfheal.collect.collector import Scene
from selfheal.contracts import FailureContext

__all__ = ["Diagnoser", "FailureContext"]

# 引号内的属性值或文本值（[data-testid="submit-btn"]、role=button[name="登录"]、text="提交"）
_QUOTED_VALUE_RE = re.compile(r"""["']([^"']+)["']""")
# 显式 CSS #id / .class 标识符（含中文）
_ID_CLASS_RE = re.compile(r"[#.]([A-Za-z0-9_\u4e00-\u9fff][\w\-\u4e00-\u9fff]*)")
# 无引号的 key=value 右值（如 text=登录、data-testid=foo、role=button）
_UNQUOTED_ASSIGN_RE = re.compile(r"=\s*([A-Za-z0-9_\u4e00-\u9fff][\w\-\u4e00-\u9fff]*)")
# 兜底词元提取（含中文片段）
_SELECTOR_KEY_RE = re.compile(r"[A-Za-z][\w-]*|[\u4e00-\u9fff]+")

# CSS / Playwright 语法关键字、常见属性名、HTML 标签名与布尔字面量：
# 出现在任意页面 DOM 中不代表原定位器目标元素还在，必须过滤以防现代选择器恒判 unknown。
_SYNTAX_AND_TAG_STOPWORDS: frozenset[str] = frozenset(
    {
        # Playwright / CSS 选择器语法关键字与属性名
        "data-testid",
        "data-test",
        "data-cy",
        "data-qa",
        "aria-label",
        "aria-labelledby",
        "aria-describedby",
        "aria-role",
        "placeholder",
        "testid",
        "role",
        "text",
        "xpath",
        "css",
        "name",
        "exact",
        "label",
        "title",
        "alt",
        "id",
        "class",
        "type",
        "href",
        "src",
        "value",
        "for",
        "disabled",
        "checked",
        "selected",
        "hidden",
        "readonly",
        "required",
        "tabindex",
        "has-text",
        "has",
        "not",
        "nth",
        "nth-child",
        "nth-of-type",
        "first",
        "last",
        "visible",
        "true",
        "false",
        "and",
        "or",
        "contains",
        "normalize-space",
        "frame",
        "internal",
        # 常见 HTML 标签名与 ARIA 角色名
        "html",
        "body",
        "div",
        "span",
        "button",
        "input",
        "select",
        "option",
        "textarea",
        "form",
        "fieldset",
        "legend",
        "a",
        "p",
        "ul",
        "ol",
        "li",
        "table",
        "thead",
        "tbody",
        "tfoot",
        "tr",
        "td",
        "th",
        "section",
        "article",
        "header",
        "footer",
        "nav",
        "main",
        "aside",
        "dialog",
        "img",
        "svg",
        "path",
        "icon",
        "i",
        "b",
        "strong",
        "em",
        "small",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "iframe",
        "link",
        "menuitem",
        "tab",
        "checkbox",
        "radio",
        "switch",
        "combobox",
        "textbox",
        "searchbox",
        "heading",
        "listitem",
        "row",
        "cell",
        "gridcell",
        "submit",
        "reset",
    }
)


def _selector_keys(selector: str) -> list[str]:
    """抽取选择器中的有效可辨识主键（优先真实属性值与 #id/.class，过滤语法关键字与常见标签名）。"""
    raw = (selector or "").strip()
    if not raw:
        return []

    keys: list[str] = []
    # 1) 优先提取引号内的真实属性值/文本值（如 [data-testid="submit-btn"]、role=button[name="登录"]）
    for val in _QUOTED_VALUE_RE.findall(raw):
        cleaned = val.strip().lower()
        if cleaned:
            keys.append(cleaned)

    # 剥离引号片段后，从语法骨架提取显式 #id / .class 与无引号赋值右值
    stripped = _QUOTED_VALUE_RE.sub(" ", raw)
    for ident in _ID_CLASS_RE.findall(stripped):
        cleaned = ident.strip().lower()
        if cleaned:
            keys.append(cleaned)

    for rhs in _UNQUOTED_ASSIGN_RE.findall(stripped):
        cleaned = rhs.strip().lower()
        if cleaned and cleaned not in _SYNTAX_AND_TAG_STOPWORDS:
            keys.append(cleaned)

    # 2) 仅当未提取到结构化主键时，才从剩余词元兜底并过滤语法/标签停用词
    if not keys:
        for tok in _SELECTOR_KEY_RE.findall(stripped):
            cleaned = tok.lower()
            if cleaned not in _SYNTAX_AND_TAG_STOPWORDS:
                keys.append(cleaned)

    return list(dict.fromkeys(keys))


def _diagnose_from_failure_message(failure: FailureContext | None) -> str | None:
    """识别 Playwright 失败消息中的确定性运行时根因特征。"""
    if failure is None or not failure.message:
        return None
    msg = failure.message.lower()
    if "intercepts pointer events" in msg:
        return "covered"
    if "not visible" in msg or "is hidden" in msg:
        return "not_visible"
    if "not enabled" in msg or "is disabled" in msg or "not editable" in msg:
        return "not_interactive"
    return None


def _exists_in_native_elements(scene: Scene, keys: list[str]) -> bool:
    """检查候选主键是否出现在 scene.native_elements（覆盖 dom_snapshot 不可见的 Shadow DOM 元素）。"""
    elements = getattr(scene, "native_elements", None)
    if not elements:
        return False
    for el in elements:
        candidates = [
            getattr(el, "text", "") or "",
            getattr(el, "accessible_name", "") or "",
            *(str(v) for v in (getattr(el, "attrs", None) or {}).values() if v),
        ]
        for raw_val in candidates:
            low = raw_val.lower()
            if low and any(k in low for k in keys):
                return True
    return False


class Diagnoser:
    """规则式根因诊断器。"""

    def diagnose(
        self,
        scene: Scene,
        selector: str,
        failure: FailureContext | None = None,
    ) -> str:
        # 1) 优先识别确定性 Playwright 运行时失败特征（covered / not_visible / not_interactive）
        if (runtime_cause := _diagnose_from_failure_message(failure)) is not None:
            return runtime_cause
        # 2) 静态 DOM 与原生元素（含 Shadow DOM）主键存在性判定
        dom = (scene.dom_snapshot or "").lower()
        keys = _selector_keys(selector)
        if not keys:
            return "unknown"
        if any(k in dom for k in keys) or _exists_in_native_elements(scene, keys):
            return "unknown"
        return "not_found"

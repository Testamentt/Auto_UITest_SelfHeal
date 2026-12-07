# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""DOM 解析子模块——HTMLParser 解析 + 可交互候选元素抽取 + Playwright 原生交叉校验。

原 agent/dom.py 按职责拆分而来（见 dom/__init__.py 导出）。
除静态 HTMLParser 解析外，提供 Playwright 原生查询路径（parse_interactive_elements_native）
与两来源交叉校验（cross_validate_interactive）——静态解析是单测主力（无浏览器）、
原生解析在真实页面更鲁棒；策略链经 interactive_candidates 优先用原生结果、静态解析兜底。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

# 视为可交互候选的标签与 ARIA 角色
_INTERACTIVE_TAGS = {"button", "input", "a", "select", "textarea"}
_INTERACTIVE_ROLES = frozenset(
    {
        "button",
        "link",
        "menuitem",
        "tab",
        "option",
        "checkbox",
        "radio",
        "switch",
        "combobox",
        "textbox",
        "searchbox",
    }
)

# HTML void 元素：无结束标签（浏览器 content() 序列化即为无斜杠形式）。
# 若把它们压栈，栈底会残留该元素并持续吸收后续全部文本（文本污染）。
_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)


# 表单/交互控件标签集合：计算祖先 <label> 文本时跳过其子树（避免 <select><option> 文案混入）
_CONTROL_SUBTREE_TAGS = frozenset({"input", "select", "textarea", "button"})
# 非渲染/模板标签：子树内所有标签与文本均不进入候选或污染父文本
_IGNORED_SUBTREE_TAGS = frozenset({"template", "script", "style", "noscript"})


class Element:
    """一个候选 DOM 元素的精简表示（标签 + 属性 + 文本 + W3C 可访问名称 + Shadow DOM 标记）。"""

    __slots__ = ("tag", "attrs", "text", "accessible_name", "in_shadow")

    def __init__(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
        *,
        in_shadow: bool = False,
    ):
        self.tag = tag
        self.attrs = dict(attrs)
        self.text = ""
        self.accessible_name = ""
        self.in_shadow = bool(in_shadow)

    def attr(self, name: str) -> str:
        return (self.attrs.get(name) or "").strip()

    def field(self, name: str) -> str:
        if name == "text":
            return self.text.strip()
        if name == "accessible_name":
            return self.accessible_name.strip()
        return self.attr(name)

    def to_dict(self) -> dict[str, Any]:
        """转为纯 JSON 可序列化字典（供离线结构化快照落盘）。"""
        data: dict[str, Any] = {
            "tag": self.tag,
            "attrs": {
                k: ("" if v is None and k == "contenteditable" else v)
                for k, v in self.attrs.items()
                if v is not None or k == "contenteditable"
            },
            "text": self.text,
            "accessible_name": self.accessible_name,
        }
        if self.in_shadow:
            data["in_shadow"] = True
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Element:
        """从结构化快照字典还原 Element（多余元数据字段如 tag_path 安全忽略）。"""
        raw_attrs = data.get("attrs") or {}
        attrs = [(str(k), str(v)) for k, v in raw_attrs.items() if v is not None]
        el = cls(
            str(data.get("tag") or "").lower(),
            attrs,
            in_shadow=bool(data.get("in_shadow", False)),
        )
        el.text = str(data.get("text") or "").strip()
        el.accessible_name = str(data.get("accessible_name") or "").strip()
        return el


def serialize_elements(elements: Iterable[Element]) -> list[dict[str, Any]]:
    """批量序列化 Element 列表为纯 JSON 字典列表。"""
    return [el.to_dict() for el in elements]


def deserialize_elements(rows: Iterable[Mapping[str, Any]]) -> list[Element]:
    """批量从结构化快照字典还原 Element 列表。"""
    return [Element.from_dict(row) for row in rows]


class _DOMParser(HTMLParser):
    """把 HTML 解析为带属性、文本与 W3C accessible_name 的元素列表。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.elements: list[Element] = []
        self._stack: list[Element] = []
        self._ignored_stack: list[str] = []
        self._control_depth = 0
        self._label_stack: list[tuple[Element, list[str], list[Element]]] = []
        self._label_for: dict[str, list[str]] = {}
        self._id_texts: dict[str, str] = {}
        self._enclosed_labels: dict[int, str] = {}

    def _make_element(self, tag: str, attrs: list[tuple[str, str | None]]) -> Element:
        el = Element(tag, attrs)
        input_type = el.attr("type").lower() if tag == "input" else ""
        if tag == "input" and input_type == "password":
            # 隐私防线：密码框静态 value 属性绝不进入 DOM 候选、快照或模型上下文
            el.attrs.pop("value", None)
        elif tag == "input" and input_type in {"submit", "button", "reset"}:
            el.text = el.attr("value")
        return el

    def handle_starttag(self, tag, attrs):
        if self._ignored_stack:
            if tag in _IGNORED_SUBTREE_TAGS:
                self._ignored_stack.append(tag)
            return
        if tag in _IGNORED_SUBTREE_TAGS:
            self._ignored_stack.append(tag)
            return
        el = self._make_element(tag, attrs)
        self.elements.append(el)
        if self._label_stack and tag in _CONTROL_SUBTREE_TAGS:
            self._label_stack[-1][2].append(el)
        if tag == "label":
            self._label_stack.append((el, [], []))
        # void 元素（input/br/img 等）无结束标签，不入栈：
        # 否则残留栈底、吸收后续全部文本（文本污染）
        if tag not in _VOID_TAGS:
            self._stack.append(el)
            if tag in _CONTROL_SUBTREE_TAGS:
                self._control_depth += 1

    def handle_startendtag(self, tag, attrs):
        if self._ignored_stack or tag in _IGNORED_SUBTREE_TAGS:
            return
        el = self._make_element(tag, attrs)
        self.elements.append(el)
        if self._label_stack and tag in _CONTROL_SUBTREE_TAGS:
            self._label_stack[-1][2].append(el)

    def _pop_one(self) -> None:
        el = self._stack.pop()
        if el.tag in _CONTROL_SUBTREE_TAGS and self._control_depth > 0:
            self._control_depth -= 1
        if el_id := el.attr("id"):
            clean = " ".join(el.text.split())
            if clean:
                self._id_texts[el_id] = clean
        if el.tag == "label" and self._label_stack and self._label_stack[-1][0] is el:
            _, chunks, enclosed = self._label_stack.pop()
            clean_label = " ".join("".join(chunks).split())
            if clean_label:
                if for_id := el.attr("for"):
                    self._label_for.setdefault(for_id, []).append(clean_label)
                else:
                    # 仅无 for 属性的包裹型 <label> 关联内部控件；有 for 时严格指向目标 id
                    for ctrl in enclosed:
                        self._enclosed_labels.setdefault(id(ctrl), clean_label)
        if self._stack:
            self._stack[-1].text += el.text

    def handle_endtag(self, tag):
        if self._ignored_stack:
            for idx in range(len(self._ignored_stack) - 1, -1, -1):
                if self._ignored_stack[idx] == tag:
                    del self._ignored_stack[idx:]
                    break
            return
        # 在栈中自顶向下查找匹配的 tag；若未找到（孤立闭合标签）则忽略。
        # 找到时逐层弹出并向上汇聚文本，避免内层未闭合标签（如 <button><span>x</button>）
        # 导致外层 <button> 永不弹出而吸收后续全部文本。
        match_idx = None
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx].tag == tag:
                match_idx = idx
                break
        if match_idx is None:
            return
        while len(self._stack) > match_idx:
            self._pop_one()

    def handle_data(self, data):
        if self._ignored_stack:
            return
        if self._stack:
            self._stack[-1].text += data
        if self._label_stack and self._control_depth == 0:
            self._label_stack[-1][1].append(data)

    def finalize_accessible_names(self) -> None:
        """按 W3C AccName 核心优先级回填每个元素的 accessible_name（先 flush 未闭合栈）。"""
        while self._stack:
            self._pop_one()
        for el in self.elements:
            if labelledby := el.attr("aria-labelledby"):
                parts = [self._id_texts[ref] for ref in labelledby.split() if ref in self._id_texts]
                if parts:
                    el.accessible_name = " ".join(parts)
                    continue
            if aria_label := el.attr("aria-label"):
                el.accessible_name = aria_label
                continue
            if (el_id := el.attr("id")) and el_id in self._label_for:
                el.accessible_name = " ".join(self._label_for[el_id])
                continue
            if enc := self._enclosed_labels.get(id(el)):
                el.accessible_name = enc
                continue
            el.accessible_name = el.attr("placeholder") or el.attr("alt") or el.attr("title")


def is_native_control(el: Element) -> bool:
    """元素本身是否为原生交互控件或显式交互 ARIA 角色（区别于仅挂 data-testid 的外层容器）。"""
    if el.tag in _INTERACTIVE_TAGS or el.attr("role").lower() in _INTERACTIVE_ROLES:
        return True
    if "contenteditable" in el.attrs:
        ce = (el.attrs["contenteditable"] or "").strip().lower()
        return ce in ("", "true", "plaintext-only")
    return False


def parse_interactive_elements(dom: str | None) -> list[Element]:
    """解析 DOM，返回可交互候选元素列表（含 W3C accessible_name）。"""
    if not dom:
        return []
    parser = _DOMParser()
    parser.feed(dom)
    parser.close()
    parser.finalize_accessible_names()
    return [el for el in parser.elements if is_native_control(el) or bool(el.attr("data-testid"))]


# --- Playwright 原生解析与交叉校验 ---

# 原生查询选择器：与静态 _INTERACTIVE_TAGS + _INTERACTIVE_ROLES + contenteditable + data-testid 一致
_NATIVE_SELECTOR = (
    "button, input, a, select, textarea, "
    "[role='button'], [role='link'], [role='menuitem'], [role='tab'], [role='option'], "
    "[role='checkbox'], [role='radio'], [role='switch'], [role='combobox'], "
    "[role='textbox'], [role='searchbox'], "
    "[contenteditable='true'], [contenteditable=''], [data-testid]"
)

# 浏览器端一次性取回候选元素（tag / 关注的属性 / 展平文本 / W3C AccName），避免逐个 handle 交互
_NATIVE_ATTRS_JS = """els => {
    const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();
    const CTRL_TAGS = new Set(['INPUT', 'SELECT', 'TEXTAREA', 'BUTTON']);
    const labelText = (root) => {
        const parts = [];
        const walk = (node) => {
            if (!node) return;
            if (node.nodeType === 3) {
                parts.push(node.nodeValue || '');
                return;
            }
            if (node.nodeType === 1) {
                if (CTRL_TAGS.has(node.tagName)) return;
                for (const child of node.childNodes) walk(child);
            }
        };
        walk(root);
        return norm(parts.join(''));
    };
    const labelForByRoot = new Map();
    const getLabelForMap = (root) => {
        let map = labelForByRoot.get(root);
        if (map) return map;
        map = new Map();
        const qRoot = root && root.querySelectorAll ? root : document;
        for (const lbl of qRoot.querySelectorAll('label[for]')) {
            const fid = lbl.htmlFor;
            if (!fid) continue;
            const t = labelText(lbl);
            if (!t) continue;
            const list = map.get(fid);
            if (list) list.push(t);
            else map.set(fid, [t]);
        }
        labelForByRoot.set(root, map);
        return map;
    };
    return els.map(el => {
        const get = (n) => el.getAttribute(n);
        const tag = el.tagName.toLowerCase();
        const isPassword = tag === 'input' && (get('type') || '').toLowerCase() === 'password';
        const attrs = {};
        for (const n of ['data-testid', 'id', 'aria-label', 'name', 'placeholder', 'role', 'title', 'alt', 'type', 'value', 'contenteditable']) {
            if (isPassword && n === 'value') continue;
            const v = get(n);
            if (v !== null && (v !== '' || n === 'contenteditable')) attrs[n] = v;
        }
        let text = el.innerText || '';
        if (!text.trim() && tag === 'input' && ['submit', 'button', 'reset'].includes((get('type') || '').toLowerCase())) {
            text = get('value') || '';
        }
        let acc = '';
        const root = (el.getRootNode && el.getRootNode()) || document;
        const inShadow = Boolean(root && root.nodeType === 11);
        const lby = norm(get('aria-labelledby'));
        if (lby) {
            const chunks = [];
            for (const refId of lby.split(/\\s+/)) {
                const ref = (root.getElementById ? root.getElementById(refId) : null) || document.getElementById(refId);
                if (ref) {
                    const t = norm(ref.textContent);
                    if (t) chunks.push(t);
                }
            }
            acc = chunks.join(' ');
        }
        if (!acc) acc = norm(get('aria-label'));
        if (!acc) {
            const elId = get('id');
            if (elId) {
                const matched = getLabelForMap(root).get(elId);
                if (matched && matched.length) acc = matched.join(' ');
            }
        }
        if (!acc && el.closest) {
            const anc = el.closest('label');
            if (anc && !anc.htmlFor) acc = labelText(anc);
        }
        if (!acc) acc = norm(get('placeholder')) || norm(get('alt')) || norm(get('title'));
        return { tag, attrs, text, accessible_name: acc, in_shadow: inShadow };
    });
}"""


def parse_interactive_elements_native(page=None) -> list[Element]:
    """用 Playwright 原生查询抽取可交互候选，替代/交叉校验 HTMLParser 自解析。

    页面不可用（page=None）返回 []；查询/属性读取异常**向上抛**，由采集器 best-effort
    捕获——原生解析是增强，失败必须降级回静态解析，不改变既有行为。
    产物与静态解析同构（Element：tag + attrs + text + accessible_name + in_shadow），可直接用于
    build_stable_selector / 打分 / 防幻觉护栏。
    """
    if page is None:
        return []
    rows = page.locator(_NATIVE_SELECTOR).evaluate_all(_NATIVE_ATTRS_JS)
    elements: list[Element] = []
    for row in rows:
        el = Element(
            row["tag"],
            list((row.get("attrs") or {}).items()),
            in_shadow=bool(row.get("in_shadow", False)),
        )
        el.text = (row.get("text") or "").strip()
        el.accessible_name = (row.get("accessible_name") or "").strip()
        elements.append(el)
    return elements


# 离线结构化快照采集 JS：复用 _NATIVE_ATTRS_JS 单一实现并附带 tag_path（与 extractor._LIVE_EL_JS 同口径）
_NATIVE_SNAPSHOT_JS = (
    "els => {"
    f" const base = ({_NATIVE_ATTRS_JS})(els);"
    " const tagPath = (el) => {"
    "   const path = [];"
    "   let node = el;"
    "   while (node && node.tagName && path.length < 8) {"
    "     const tag = node.tagName.toLowerCase();"
    "     let index = 1;"
    "     let sib = node.previousElementSibling;"
    "     while (sib) {"
    "       if (sib.tagName && sib.tagName.toLowerCase() === tag) index += 1;"
    "       sib = sib.previousElementSibling;"
    "     }"
    "     path.unshift(`${tag}:nth-of-type(${index})`);"
    "     node = node.parentElement || (node.getRootNode && node.getRootNode().host) || null;"
    "   }"
    "   return path.join('>');"
    " };"
    " return base.map((row, idx) => ({"
    "   tag: row.tag,"
    "   attrs: row.attrs || {},"
    "   text: (row.text || '').trim(),"
    "   accessible_name: (row.accessible_name || '').trim(),"
    "   in_shadow: Boolean(row.in_shadow),"
    "   tag_path: tagPath(els[idx]),"
    " }));"
    "}"
)


def capture_native_snapshot(page=None) -> list[dict[str, Any]]:
    """采集浏览器运行时结构化元素快照（含 W3C AccName 与 tag_path，供离线评测集落盘）。"""
    if page is None:
        return []
    rows = page.locator(_NATIVE_SELECTOR).evaluate_all(_NATIVE_SNAPSHOT_JS)
    out: list[dict[str, Any]] = []
    for row in rows:
        item: dict[str, Any] = {
            "tag": str(row.get("tag") or "").lower(),
            "attrs": {str(k): str(v) for k, v in (row.get("attrs") or {}).items() if v is not None},
            "text": str(row.get("text") or "").strip(),
            "accessible_name": str(row.get("accessible_name") or "").strip(),
            "tag_path": str(row.get("tag_path") or "").strip(),
        }
        if row.get("in_shadow"):
            item["in_shadow"] = True
        out.append(item)
    return out


@dataclass(frozen=True)
class CrossCheck:
    """两来源（静态 HTMLParser vs Playwright 原生）交互候选对齐结果。

    对齐键 = 稳定定位器（build_stable_selector 非 None 者才参与——它们是修复候选）。
    仅参与对齐的元素才有意义：无稳定定位器的裸元素两来源都不产生候选，不参与计数。
    """

    total: int  # 两来源稳定候选并集数（0 = 无候选，视图不一致判定）
    matched: int  # 两来源都解析出的稳定定位器数
    only_static: list[str] = field(default_factory=list)  # 静态独有（原生缺失）
    only_native: list[str] = field(default_factory=list)  # 原生独有（静态缺失）
    consistent: bool = False  # total>0 且无单侧缺失 → 两来源一致

    def as_dict(self) -> dict:
        """可序列化摘要（供报告/审计展示）。"""
        return {
            "total": self.total,
            "matched": self.matched,
            "only_static": list(self.only_static),
            "only_native": list(self.only_native),
            "consistent": self.consistent,
        }


def cross_validate_interactive(static: list[Element], native: list[Element]) -> CrossCheck:
    """按稳定定位器对齐两来源的交互候选，判定是否一致。

    差异出现时由调用方（采集器）记 warning 并可在报告里溯源明细；
    一致的静态/原生口径说明自解析 HTMLParser 未偏离真实 DOM 结构。
    """
    # 惰性导入：selector_builder 顶层 import parser（Element），此处再顶层互导会成环
    from selfheal.dom.selector_builder import build_stable_selector

    static_keys = {s for el in static if (s := build_stable_selector(el))}
    native_keys = {s for el in native if (s := build_stable_selector(el))}
    matched = static_keys & native_keys
    only_static = sorted(static_keys - native_keys)
    only_native = sorted(native_keys - static_keys)
    total = len(static_keys | native_keys)
    return CrossCheck(
        total=total,
        matched=len(matched),
        only_static=only_static,
        only_native=only_native,
        consistent=total > 0 and not only_static and not only_native,
    )


def interactive_candidates(scene) -> list[Element]:
    """策略链候选入口：有原生解析结果（page 采集时）优先，否则回退静态 DOM 快照解析。

    原生解析**成功即优先**（含空结果——原生对真实 DOM 更可信，
    空列表说明页面确无可交互候选，不回退静态）；仅原生不可用（字段为 None，如 page
    不可用的纯逻辑场景）才回退静态解析。
    刻意不 import Scene 类型（duck typing），避免 collect ↔ dom 包循环导入。
    返回列表直接供 heuristic / visual / semantic 复用（含 build_stable_selector 护栏逻辑）。
    """
    native = getattr(scene, "native_elements", None)
    if native is not None:
        return native
    return parse_interactive_elements(getattr(scene, "dom_snapshot", None))

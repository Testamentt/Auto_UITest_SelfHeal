# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""失败元素上下文提取子模块——live → snapshot → static 三级回退。

原 agent/dom.py 按职责拆分而来（见 dom/__init__.py 导出）。
全程 try-catch，**绝不先炸**；提取失败返回空上下文（调用方据此跳过 L1 精确键 / L3 语义检索，
降级 L4 视觉）。
"""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass, field

# live evaluate 提取失败时的 JS 兜底：取兄弟文本上限 / 标签路径深度
# 用占位符 + .replace 注入常量（避免 %-format / f-string 与 JS 花括号冲突）
# 路径格式 v2：路径深度 4→8 且带 nth-of-type 索引，支撑 L1 键去文本化后仍能区分同路径兄弟
_MAX_SIBLINGS = 5
_MAX_PATH_DEPTH = 8

_TEXT_SELECTOR_RE = re.compile(
    r'(?:^|>>\s*)text\s*=\s*(?:["\']([^"\']+)["\']|([^\s>]+))'
    r'|:has-text\(\s*["\']([^"\']+)["\']\s*\)'
)
_NON_VISUAL_TAGS = frozenset(
    {"[document]", "head", "script", "style", "title", "meta", "link", "noscript"}
)

_LIVE_EL_JS = """(el) => {
  try {
    if (!el || !el.tagName) return null;
    const path = [];
    let node = el;
    while (node && node.tagName && path.length < _MAX_DEPTH) {
      const tag = node.tagName.toLowerCase();
      // nth-of-type 索引（同类兄弟序号，从 1 起）：区分同路径兄弟，供 L1 键防碰撞
      let index = 1;
      let sib = node.previousElementSibling;
      while (sib) {
        if (sib.tagName && sib.tagName.toLowerCase() === tag) index += 1;
        sib = sib.previousElementSibling;
      }
      path.unshift(`${tag}:nth-of-type(${index})`);
      node = node.parentElement || (node.getRootNode && node.getRootNode().host) || null;
    }
    const siblings = [];
    const parent = el.parentElement;
    if (parent) {
      let node = parent.firstElementChild;
      while (node && siblings.length < _MAX_SIB) {
        if (node !== el) {
          const t = (node.innerText || node.textContent || "").trim();
          if (t) siblings.push(t);
        }
        node = node.nextElementSibling;
      }
    }
    // 元素**自身**的可辨识属性（语义向量输入源，见 ElementContext.semantic_text）：
    // 不含兄弟文本与标签路径——那是结构信号，会把"同页不同元素"的余弦相似度抬到 0.9+。
    const attrs = {};
    for (const n of ['aria-label', 'name', 'placeholder', 'id', 'data-testid', 'title']) {
      const v = el.getAttribute ? el.getAttribute(n) : null;
      if (v !== null && v !== '') attrs[n] = v;
    }
    return {
      text: (el.innerText || el.textContent || "").trim(),
      path: path.join(">"),
      siblings: siblings.slice(0, _MAX_SIB),
      attrs: attrs,
    };
  } catch (e) {
    return null;
  }
}""".replace("_MAX_DEPTH", str(_MAX_PATH_DEPTH)).replace("_MAX_SIB", str(_MAX_SIBLINGS))

_LIVE_JS = f"""(sel) => {{
  try {{
    const el = document.querySelector(sel);
    return el ? ({_LIVE_EL_JS})(el) : null;
  }} catch (e) {{
    return null;
  }}
}}"""


@dataclass
class ElementContext:
    """一次失败元素的三级提取上下文（L1/L3 查询输入源）。

    - text: 元素文本（含嵌套子元素文本，与 parse_interactive_elements 语义一致）。
    - tag_path: 标签路径摘要（html>body>...>button，用于页面内定位与 repair_key）。
    - siblings: 附近兄弟元素文本（最多 5 个，供审计与排障；**不进语义向量**）。
    - attrs: 元素自身的可辨识属性（aria-label / name / placeholder / id / data-testid / title）。
    - source: live / snapshot / static —— 三级回退的落点，便于审计与调试。
    """

    text: str = ""
    tag_path: str = ""
    siblings: list[str] = field(default_factory=list)
    attrs: dict[str, str] = field(default_factory=dict)
    source: str = ""
    accessible_name: str = ""

    @property
    def is_empty(self) -> bool:
        """查询上下文是否为空（为空则跳过 L1 精确键与 L3 语义检索，降级 L4）。"""
        return not (self.query_text.strip() or self.accessible_name.strip())

    @property
    def query_text(self) -> str:
        """全量上下文文本：元素文本 + 附近兄弟 + 标签路径。

        **只用于审计 / 排障与"上下文是否为空"判定**，不得作为 L3 语义向量输入
        （结构性内容会让同页不同元素高度相似，见 `semantic_text`）。
        """
        return " ".join(filter(None, [self.text, *self.siblings, self.tag_path]))

    @property
    def semantic_text(self) -> str:
        """L3 语义向量的输入文本：**只看元素自身**的语义字段。

        为什么必须剔除兄弟文本与标签路径：二者在同一父节点下的任意两个元素之间几乎相同，
        字符 n-gram 会把"登录"和"取消"两个按钮的余弦相似度从 0.00 抬到 0.93+（实测），
        直接越过 `verified_sim`（0.92）被自动采纳——自愈会去点同页另一个元素，
        而 `selector_exists` 只能校验"唯一命中"，校验不了"是不是同一个元素"。

        结构信号（标签路径）由 L1 的 `repair_key` 承担，L3 只负责"文案/可访问名是否同义"。
        元素自身没有任何语义字段时（如无文本的纯图标按钮）返回空串 → L3 跳过、降级 L4，
        这是诚实的降级：没有语义依据就不该做语义匹配。
        """
        parts: list[str] = []
        seen: set[str] = set()

        def _push(raw: str | None) -> None:
            norm = " ".join((raw or "").split())
            if not norm:
                return
            key = norm.lower()
            if key in seen:
                return
            seen.add(key)
            parts.append(norm)

        _push(self.text)
        _push(self.accessible_name)
        for name in ("aria-label", "placeholder", "name", "title", "data-testid", "id"):
            _push((self.attrs or {}).get(name))
        return " ".join(parts).strip()


def _live_element_context(page, failed_selector: str, *, scope=None) -> dict | None:
    """活体提取：优先在目标 scope（Frame / FrameLocator / Page）拿 {text, path, siblings}；失败返回 None。"""
    target = scope if scope is not None else page
    if target is None:
        return None
    evaluate = getattr(target, "evaluate", None)
    if callable(evaluate):
        try:
            res = evaluate(_LIVE_JS, failed_selector)
            if res is not None:
                return res
        except Exception:  # noqa: BLE001 - 活体提取失败降级到 Playwright locator / 快照 / 静态
            pass
    # 兼容 Playwright 非 CSS 选择器（如 text="..."、xpath=...、role=...）与 FrameLocator（无 evaluate）
    try:
        locator = getattr(target, "locator", None)
        if callable(locator):
            loc = locator(failed_selector)
            if loc.count() == 1 and hasattr(loc, "first") and hasattr(loc.first, "evaluate"):
                try:
                    return loc.first.evaluate(_LIVE_EL_JS, timeout=500)
                except TypeError:
                    return loc.first.evaluate(_LIVE_EL_JS)
    except Exception:  # noqa: BLE001 - 降级到快照/静态
        return None
    return None


def _snapshot_element_context(dom_snapshot: str, failed_selector: str) -> dict | None:
    """DOM 快照离线提取（BeautifulSoup，~20ms 稳定兜底，不依赖 live 页面）。

    优先按 CSS 选择器匹配；仅当选择器显式使用 `text="..."` / `:has-text(...)` 语法时
    才按文本包含匹配，避免已失效的 CSS 选择器误匹配注释 / script / style。
    """
    if not dom_snapshot:
        return None
    try:
        from bs4 import BeautifulSoup, Comment
    except ImportError:  # pragma: no cover - beautifulsoup4 为核心依赖
        return None
    try:
        soup = BeautifulSoup(dom_snapshot, "html.parser")
    except Exception:  # noqa: BLE001 - 快照解析失败降级静态
        return None

    el = None
    with contextlib.suppress(Exception):  # 非法 CSS（如 text=）走文本匹配
        el = soup.select_one(failed_selector)
    if el is None:
        m = _TEXT_SELECTOR_RE.search(failed_selector or "")
        target = next((g for g in m.groups() if g), "") if m else ""
        if target:
            found_str = soup.find(
                string=lambda s: (
                    s is not None
                    and not isinstance(s, Comment)
                    and target in str(s)
                    and getattr(s.parent, "name", None) not in _NON_VISUAL_TAGS
                )
            )
            el = found_str.parent if found_str is not None else None
    if el is None or getattr(el, "name", None) in _NON_VISUAL_TAGS:
        return None

    # 标签路径摘要：手动向上走，最多 _MAX_PATH_DEPTH 层（跳过 bs4 的 [document] 根）
    # 带 nth-of-type 索引，与 live JS 路径格式一致（L1 键防碰撞、两端可互换）
    parts: list[str] = []
    node = el
    while node is not None and len(parts) < _MAX_PATH_DEPTH:
        name = getattr(node, "name", None)
        if name in (None, "[document]"):
            break
        index = 1
        for sib in node.previous_siblings:  # 同类兄弟序号（从 1 起），过滤文本节点
            if getattr(sib, "name", None) == name:
                index += 1
        parts.insert(0, f"{name}:nth-of-type({index})")
        node = node.parent
    siblings: list[str] = []
    if el.parent is not None:
        for sib in el.parent.find_all(recursive=False):
            if sib is not el:
                t = (sib.get_text(" ", strip=True) or "").strip()
                if t:
                    siblings.append(t)
                if len(siblings) >= _MAX_SIBLINGS:
                    break
    # 元素自身的可辨识属性（与 live 路径同口径，供 L3 语义向量使用）
    attrs: dict[str, str] = {}
    for name in ("aria-label", "name", "placeholder", "id", "data-testid", "title"):
        value = el.get(name)
        if value:
            attrs[name] = str(value)
    return {
        "text": (el.get_text(" ", strip=True) or "").strip(),
        "path": ">".join(parts),
        "siblings": siblings[:_MAX_SIBLINGS],
        "attrs": attrs,
    }


def extract_element_context(
    page,
    dom_snapshot: str | None,
    failed_selector: str,
    description: str | None = None,
    *,
    scope=None,
) -> ElementContext:
    """三级回退提取元素上下文（L1/L3 查询输入源；支持传入目标 iframe scope）。

    1. **live**：在目标 scope / page 上取「元素文本 + 附近5兄弟 + 标签路径 + 自身属性」；
    2. **snapshot**：DOM 快照 + BeautifulSoup 离线解析（~20ms，页面不可交互时兜底）；
    3. **static**：静态属性/描述兜底（description 或失败 selector 末段），保证查询可进行。
    """
    raw = _live_element_context(page, failed_selector, scope=scope)
    source = "live"
    if raw is None:
        raw = _snapshot_element_context(dom_snapshot or "", failed_selector)
        source = "snapshot"
    if raw is not None:
        return ElementContext(
            text=(raw.get("text") or "").strip(),
            tag_path=(raw.get("path") or "").strip(),
            siblings=[s for s in (raw.get("siblings") or []) if s],
            attrs={k: v for k, v in (raw.get("attrs") or {}).items() if v},
            source=source,
            accessible_name=(raw.get("accessible_name") or "").strip(),
        )
    text = (description or "").strip() or failed_selector.strip()
    return ElementContext(text=text, source="static")

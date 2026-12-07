# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""确定性指纹子模块——DOM / 页面 / repair_key 三个哈希。

原 agent/dom.py 按职责拆分而来（见 dom/__init__.py 导出）。
全部用 hashlib（弃用内置 hash()，避免 PYTHONHASHSEED 跨进程随机化破坏确定性）。
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence

from selfheal.contracts import format_frame_chain
from selfheal.dom.parser import Element, parse_interactive_elements
from selfheal.dom.selector_builder import build_stable_selector


def _url_path(url: str) -> str:
    """取 URL 的**路由标识**（path + 前端路由片段），作为页面隔离的一部分。

    为什么不能只取 `urlparse(url).path`：hash 路由的 SPA（React Router 的 hash 模式、
    早期 Vue 脚手架）所有页面 path 都是 `/`，仅靠 `#/login`、`#/order` 区分；只取 path
    会让这些页面共用同一个 page_fingerprint 桶 → L3 跨页误采纳、L1 键碰撞。

    同时把空 path 与非根路径尾斜杠归一（`https://x` 与 `https://x/`、`/login` 与 `/login/`、
    `#/login?t=1` 与 `#/login/` 落入同一桶），避免同一页面因 query 噪声或尾斜杠分裂知识桶。

    query / fragment 里的**路由段**保留，但剔除 hash 内 `?query` 与纯锚点（`#section`）。
    """
    from urllib.parse import urlparse

    parsed = urlparse(url or "")
    raw_path = parsed.path or "/"
    path = raw_path.rstrip("/") or "/"
    route = ""
    # hash 路由：`#/order/123`；先剥离 hash 内 `?query` 并规整非根尾斜杠；纯锚点（`#section`）忽略
    fragment = (parsed.fragment or "").strip()
    if fragment.startswith(("/", "!")):
        frag_route = fragment.split("?", 1)[0]
        if frag_route not in ("/", "!", "!/"):
            frag_route = frag_route.rstrip("/") or "/"
        route = f"#{frag_route}"
    return f"{path}{route}"


def dom_fingerprint_from_elements(elements: Iterable[Element]) -> str | None:
    """从结构化 Element 列表计算 DOM 指纹（与静态 HTML 解析同源，供离线快照复用）。"""
    selectors = sorted(s for el in elements if (s := build_stable_selector(el)))
    if not selectors:
        return None
    return hashlib.sha1("\n".join(selectors).encode("utf-8")).hexdigest()


def dom_fingerprint(dom: str | None) -> str | None:
    """计算 DOM 指纹：可交互元素稳定定位器排序后的哈希。

    用于知识库相似度匹配——同一页面结构（可交互元素集合一致）指纹相同，
    使修复案例可在"同结构页面"上可靠复用。无可交互元素时返回 None。
    """
    if not dom:
        return None
    return dom_fingerprint_from_elements(parse_interactive_elements(dom))


def compute_page_fingerprint(
    url: str,
    dom: str | None = None,
    *,
    elements: Iterable[Element] | None = None,
    dom_fp: str | None = None,
) -> str:
    """页面指纹 = md5(URL 路径 + DOM 结构指纹)——跨页面隔离（防"张冠李戴"误修复）。

    `dom_fp` 非 None 时直接复用，避免调用方重复解析 DOM；
    否则 `elements` 非 None 时按结构化 Element 列表计算（供离线快照与实时页面同源对齐）。
    确定性：md5（非内置 hash()，避免跨进程随机化）。
    """
    resolved_dom_fp = (
        dom_fp
        if dom_fp is not None
        else (
            dom_fingerprint_from_elements(elements)
            if elements is not None
            else dom_fingerprint(dom)
        )
    ) or ""
    raw = f"{_url_path(url)}\n{resolved_dom_fp}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def compute_repair_key(
    page_fingerprint: str,
    tag_path: str,
    *,
    frame_chain: Sequence[str] | str = "",
) -> str:
    """L1 精确命中键 = md5([frame_chain|]page_fingerprint|tag_path)，带 v2 版本前缀。

    v2 变更：
    - tag_path 含 nth-of-type 索引（如 html>body>div:nth-of-type(2)>button:nth-of-type(1)），
      区分同路径兄弟，防 L1 键碰撞；
    - 不再包含元素文本——文案变化（"提交订单"→"提交"）不破键；结构变动 → L1 miss 交 L2（启发式）补位；
    - 阶段 5 帧隔离：主 frame（`frame_chain == ()` 或 `""`）与旧键逐字同形；非空先经
      `format_frame_chain` 归一为 `frame:<sel1> >> frame:<sel2>` 纳入哈希。
    """
    fc = format_frame_chain(frame_chain)
    raw = f"{fc}|{page_fingerprint}|{tag_path}" if fc else f"{page_fingerprint}|{tag_path}"
    return "v2:" + hashlib.md5(raw.encode("utf-8")).hexdigest()

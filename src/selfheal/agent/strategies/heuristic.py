# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""启发式匹配策略（零模型依赖，规则打分）。

不调用 LLM：解析失败现场的 DOM，抽取可交互候选元素的多维属性
（data-testid / id / aria-label / 文本 / name / placeholder），
与「原选择器 + 自然语言描述」的意图做相似度打分，取最优候选生成稳定新定位器。

打分规则（见 _score）：
- 描述与候选文本/aria-label 互为子串 → 强信号（置信度 ~0.85 起）。
- 否则按意图词元在最佳字段的重叠比例计分（封顶 ~0.8）。

DOM 解析与稳定定位器生成复用 agent/dom.py 公共工具。
后续可扩展：属性权重可配置；候选过多时结合可见性/位置二次筛选。
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Collection

from selfheal.agent.confidence import KEY_HEURISTIC, calibrate
from selfheal.agent.strategies.base import RepairCandidate, RepairStrategy
from selfheal.collect.collector import Scene
from selfheal.dom import (
    Element,
    build_stable_selector,
    interactive_candidates,
    is_native_control,
    parse_interactive_elements,  # score_selector（视觉段静态交叉校验）专用
)

# 词元：连续字母数字 或 连续中文（CJK）。
# 注意：与 llm/embedding.py 的 _TOKEN_RE（单中文字符）粒度不同是有意的——
# 意图词元重叠用连续片段更语义化；embedding 的 n-gram 需单字形成中文二元组。
# 调整任一处分词时需评估另一处（两处重复定义，勿漂移）。
_TOKEN_RE = re.compile(r"[A-Za-z0-9]+|[一-鿿]+")
# 参与打分的字段（仅用于可读性，实际计分见 _score）
_FIELDS = ("data-testid", "id", "aria-label", "accessible_name", "text", "name", "placeholder")

_CONTAIN_BASE = 0.85  # 描述与文本互为子串的基础置信度
_TOKEN_CAP = 0.80  # 纯词元匹配的置信度上限
_MIN_CONTAIN_LEN = 2  # 单字符非全等子串（如 "x" 落在 "next page"）不构成强信号

# 否定/破坏性极性词集合：非精确强包含匹配中，若仅单侧含这些极性词则拒绝强包含，
# 防止 "登录" 误点 "退出登录"、"支付" 误点 "取消支付" 等反向操作误愈。
_CN_NEG_POLARITY: tuple[str, ...] = (
    "退出",
    "登出",
    "注销",
    "取消",
    "删除",
    "移除",
    "关闭",
    "放弃",
    "拒绝",
    "撤销",
    "清空",
    "驳回",
    "禁用",
    "停用",
    "解绑",
    "退订",
    "退款",
    "作废",
    "不同意",
)
_EN_NEG_POLARITY_RE = re.compile(
    r"(?<![a-z0-9])(?:log[\s_-]*out|sign[\s_-]*out|cancel|delete|remove|close|"
    r"dismiss|reject|revoke|clear|discard|disable|abort|undo|refund)(?![a-z0-9])"
)


def _has_neg_polarity(text: str) -> bool:
    """判断归一化文本是否含明确否定/破坏性操作极性词。"""
    return any(w in text for w in _CN_NEG_POLARITY) or (
        _EN_NEG_POLARITY_RE.search(text) is not None
    )


def _has_polarity_conflict(val_norm: str, desc_norm: str) -> bool:
    """仅单侧含否定/破坏性极性词时判定为极性冲突。"""
    return _has_neg_polarity(val_norm) != _has_neg_polarity(desc_norm)


def _tokenize(text: str | None) -> set[str]:
    """切成小写词元集合（英文按词、中文按连续片段）。"""
    if not text:
        return set()
    return {t.lower() for t in _TOKEN_RE.findall(text)}


def score_selector(
    dom_snapshot: str | None,
    selector: str,
    original_selector: str,
    description: str | None,
    *,
    elements: list[Element] | None = None,
) -> float:
    """跨策略一致性校验：给一个已生成的稳定定位器算一次 L2 启发式分数（0~1）。

    供视觉策略在"VLM 选中候选"后交叉验证：若 L2 分数也很低，说明该候选与
    「原选择器 + 描述」的意图严重偏离，应降权/拒绝（防静默误修、置信度自报虚高）。
    反查不到该 selector → 返回 0.0（保守拒绝）。
    """
    candidates = elements if elements is not None else parse_interactive_elements(dom_snapshot)
    if not candidates:
        return 0.0
    intent_tokens = _tokenize(original_selector) | _tokenize(description)
    best = 0.0
    for el in candidates:
        if build_stable_selector(el) == selector:
            best = max(best, _score(el, intent_tokens, description))
    return best


def _strong_contain(val_norm: str, desc_norm: str) -> bool:
    """判断候选取值与意图描述是否存在强包含关系（单字仅整串相等，ASCII 短词按词边界匹配，含极性守卫）。"""
    if val_norm == desc_norm:
        return True
    if _has_polarity_conflict(val_norm, desc_norm):
        return False
    for needle, haystack in ((val_norm, desc_norm), (desc_norm, val_norm)):
        if len(needle) < _MIN_CONTAIN_LEN:
            continue
        if needle.isascii():
            if re.search(rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])", haystack) is not None:
                return True
        elif needle in haystack:
            return True
    return False


def _token_overlap_ratio(el: Element, intent_tokens: set[str]) -> float:
    """计算候选元素在全部打分字段上的最高词元重叠率（0~1）。"""
    if not intent_tokens:
        return 0.0
    ratio = 0.0
    for name in _FIELDS:
        tokens = _tokenize(el.field(name))
        if tokens:
            ratio = max(ratio, len(intent_tokens & tokens) / len(intent_tokens))
    return ratio


def _score(el: Element, intent_tokens: set[str], description: str | None) -> float:
    """计算候选元素与意图的相似度，归一化到 [0, 1]。"""
    # 1) 强信号：描述与候选文本/aria-label/accessible_name 互为强包含（大小写不敏感；ASCII 按词边界）
    contained = False
    if description:
        desc_norm = description.strip().lower()
        if desc_norm:
            for value in (el.field("text"), el.attr("aria-label"), el.field("accessible_name")):
                val_norm = (value or "").strip().lower()
                if val_norm and _strong_contain(val_norm, desc_norm):
                    contained = True
                    break
    # 2) 词元重叠：取所有字段中的最佳重叠比例
    ratio = _token_overlap_ratio(el, intent_tokens)
    if contained:
        return min(_CONTAIN_BASE + (0.10 if ratio > 0 else 0.0), 1.0)
    return min(ratio * _TOKEN_CAP, 1.0)


class HeuristicStrategy(RepairStrategy):
    name = "heuristic"

    def __init__(
        self,
        *,
        excluded_selectors: Collection[str] = (),
        selector_validator: Callable[[str], bool] | None = None,
    ):
        self._excluded_selectors = frozenset(s for s in excluded_selectors if s)
        self._selector_validator = selector_validator
        # 记录因唯一性未通过而被跳过的首个最高分候选（供 FixGenerator 在全军覆没时保留人审审计）
        self.last_rejected: RepairCandidate | None = None

    def repair(self, scene: Scene, original_selector: str, description: str | None = None):
        self.last_rejected = None
        candidates = interactive_candidates(scene)
        if not candidates:
            return None
        intent_tokens = _tokenize(original_selector) | _tokenize(description)
        desc_norm = (description or "").strip().lower()
        sel_counts = Counter(s for el in candidates if (s := build_stable_selector(el)))

        # 候选来源优先 Playwright 原生解析（有 page 采集），静态 DOM 快照解析兜底；
        # 同分裁决顺序：精确等值文案/可访问名 > 更高词元重叠率 > 原生交互控件 > 静态唯一选择器 > 更紧凑文案/可访问名
        # （避免空文本 <input placeholder="搜索..."> 因 -len("")==0 反超精确按钮 <button>搜索</button>）。
        scored: list[tuple[tuple[float, bool, float, bool, bool, int], float, str]] = []
        for el in candidates:
            sel = build_stable_selector(el)
            if not sel or sel in self._excluded_selectors:
                continue
            score = _score(el, intent_tokens, description)
            if score <= 0:
                continue
            exact_desc = bool(
                desc_norm
                and any(
                    (v or "").strip().lower() == desc_norm
                    for v in (el.field("text"), el.attr("aria-label"), el.field("accessible_name"))
                )
            )
            ratio = _token_overlap_ratio(el, intent_tokens)
            label_len = len(el.field("text") or el.field("accessible_name") or "")
            rank_key = (
                score,
                exact_desc,
                ratio,
                is_native_control(el),
                sel_counts[sel] == 1,
                -label_len,
            )
            scored.append((rank_key, score, sel))

        if not scored:
            return None
        scored.sort(key=lambda item: item[0], reverse=True)

        seen: set[str] = set()
        # 跳过非唯一/静态重复候选时，只回退到仍具语义相关性的次优唯一候选（>= 0.50），
        # 避免把得分极低（如 0.16）的无关控件冒充“唯一最佳候选”返回或送入人审。
        min_fallback_score = 0.50
        for _, score, sel in scored:
            if sel in seen:
                continue
            seen.add(sel)
            cand = RepairCandidate(
                selector=sel,
                # 统一置信度标尺出口（本策略恒等，契约见 agent/confidence.py）
                confidence=calibrate(KEY_HEURISTIC, score),
                strategy=self.name,
                calibration_key=KEY_HEURISTIC,
            )
            if self._selector_validator is not None:
                if self.last_rejected is not None and score < min_fallback_score:
                    return None
                if self._selector_validator(sel):
                    return cand
                if self.last_rejected is None:
                    self.last_rejected = cand
                continue
            # 无外部 validator（如离线或无 page）：优先跳过页面中明显静态重复（count > 1）的选择器，
            # 仅在存在相关唯一候选时切换；若全页无相关唯一候选则交回最高分候选供调用方按唯一性底线淘汰。
            if sel_counts[sel] > 1:
                if self.last_rejected is None:
                    self.last_rejected = cand
                continue
            if self.last_rejected is not None and score < min_fallback_score:
                return self.last_rejected
            return cand
        if self._selector_validator is None and self.last_rejected is not None:
            return self.last_rejected
        return None

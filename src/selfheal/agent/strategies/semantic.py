# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""语义定位策略（LLM 语义定位 + 知识库向量检索）。

本策略在调度链中承担 **L3 语义向量检索**：
优先从知识库按 `find_semantic`（page 分桶 + numpy 余弦）命中语义相似的修复案例；
未命中（或上下文为空）时，**退回 LLM 语义定位**（自然语言描述 + 防幻觉护栏）。

**L3 采纳规则（防污染）**：
- sim > 0.92 且 `is_verified`（人审过）→ 自动采纳；
- sim > 0.80 且 `created_at` 在 7 天新鲜窗口内 → 自动采纳（免人审，冷启动）；
- 其余 0.75 < sim ≤ 0.92 → 仅写 `reports/review-queue.md` 人审清单，返回 None 降级 L4（不阻塞流水线）。

不可用（无 client / 无 description / 调用异常 / 解析失败）一律返回 None。

**意图依据闸门（`_description_has_basis`）**：
LLM 段的既有护栏只保证"selector 真实存在 + 置信度合法"，**不保证描述与页面有关**：真实模型对
完全无关的描述（`#ghost-btn-old` + `zzz_不存在的描述`）仍会高置信挑一个候选并被采纳（实测如此）。
本闸门补上这一下限——描述与页面**任一**候选的词元/子串都无交集 → 判定"描述无意图依据"，
记 debug 后返回 None（交下一策略/人审），不采纳候选。

- **刻意不照搬视觉段的交叉降权** `conf × (0.4 + 0.6 × l2)`：该公式把"字面重叠度"当置信度系数，
  而语义定位的前提恰是「描述可能与候选文案同义但字面不重叠」。实测（本机夹具）`#submit-btn-old`
  + `登录按钮` 的 l2 仅约 0.2，融合后 0.9 → 0.468 会跌破 0.6 阈值——真实语义冒烟
  （tests/e2e/test_llm_smoke.py::test_semantic_llm_locate_login_button）会因此误伤失败。
  故本闸门只做**布尔下限**（有/无依据），不动采纳置信度，避免误杀合法改述场景。
- **依据只看描述，不看原选择器**：原选择器与候选的字面重叠正是误采纳的来源
  （`#ghost-btn-old` → `#ghost-btn` 共享 ghost/btn），计入依据会让本缺陷原样复现。
- **后续若要按真实数据标定**（"意图重叠下限 / 描述信息量"）：采集/标定点在
  `agent/confidence.py` 的 `CALIBRATORS[KEY_SEMANTIC_LLM]`（把 l2 作为第二输入做数据标定映射），
  本闸门仅承担"零依据"这一最保守的拒绝，不在此处拍阈值。
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import numpy as np

from selfheal.agent.confidence import (
    KEY_SEMANTIC_L3,
    KEY_SEMANTIC_L25,
    KEY_SEMANTIC_LLM,
    calibrate,
)
from selfheal.agent.strategies.base import RepairCandidate, RepairStrategy
from selfheal.agent.strategies.heuristic import _FIELDS, _tokenize
from selfheal.collect.collector import Scene
from selfheal.config import ZeroShotSemanticConfig
from selfheal.dom import (
    Element,
    ElementContext,
    build_compact_dom,
    build_stable_selector,
    interactive_candidates,
    is_native_control,
)
from selfheal.knowledge.base import KnowledgeBackend, parse_utc_iso
from selfheal.knowledge.schema import CaseRef
from selfheal.llm.base import ChatMessage, LLMClient
from selfheal.llm.embedding import EmbeddingClient, comparable_embedding
from selfheal.llm.io import extract_json, safe_float, safe_str

# L3 语义检索：最低相似度 / 自动采纳阈值 / 新鲜窗口
# 2026-11-12：以下常量降级为**默认值**，实际取值由配置
# `knowledge.semantic` 经 `L3Thresholds` 注入（可按被测系统标定，不必发版）。
L3_MIN_SIM = 0.75
L3_VERIFIED_SIM = 0.92
L3_FRESH_SIM = 0.80
L3_FRESH_DAYS = 7


@dataclass(frozen=True)
class L3Thresholds:
    """L3 语义检索阈值（配置注入载体，默认值即上面的模块常量）。

    由 `agent/fix_generator.py` 从 `settings.knowledge.semantic` 构造并注入策略；
    直接实例化（不传配置）时行为与改动前逐值一致（零回归）。
    """

    min_sim: float = L3_MIN_SIM
    verified_sim: float = L3_VERIFIED_SIM
    fresh_sim: float = L3_FRESH_SIM
    fresh_days: int = L3_FRESH_DAYS

    @classmethod
    def from_config(cls, cfg) -> L3Thresholds:
        """由 `config.SemanticKnowledgeConfig` 构造（None 时返回默认值）。"""
        if cfg is None:
            return cls()
        return cls(
            min_sim=cfg.min_sim,
            verified_sim=cfg.verified_sim,
            fresh_sim=cfg.fresh_sim,
            fresh_days=cfg.fresh_days,
        )


# 意图依据闸门：子串口径的最短有效匹配长度。
# 单字符子串（如候选文本"登"落在描述"登录按钮"里）是噪声，不构成"意图依据"。
INTENT_BASIS_MIN_SPAN = 2

# 常见 UI 交互同义词组：支撑"描述与候选文案无字面重叠但语义等价"（如 确认支付 ↔ 立即下单）
_UI_SYNONYM_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"登录", "登入", "login", "signin"}),
    frozenset({"注册", "signup", "register"}),
    frozenset({"退出", "登出", "注销", "logout", "signout"}),
    frozenset({"提交", "确认", "确定", "保存", "submit", "confirm", "save"}),
    frozenset({"支付", "付款", "结账", "下单", "购买", "pay", "checkout", "buy"}),
    frozenset({"取消", "放弃", "cancel"}),
    frozenset({"关闭", "关掉", "close", "dismiss"}),
    frozenset({"删除", "移除", "delete", "remove"}),
    frozenset({"搜索", "查询", "查找", "search", "query"}),
    frozenset({"添加", "新增", "创建", "add", "create"}),
)


def _matched_synonym_groups(text: str, tokens: set[str]) -> set[int]:
    """返回文本命中的同义词组索引集合（按词元或长度 >= 2 子串匹配）。"""
    hits: set[int] = set()
    for idx, group in enumerate(_UI_SYNONYM_GROUPS):
        if tokens & group or any(
            len(term) >= INTENT_BASIS_MIN_SPAN and term in text for term in group
        ):
            hits.add(idx)
    return hits


def _normalize_semantic_text(text: str | None) -> str:
    """归一化"元素自身语义文本"，用于 L3 身份比对（不是向量化）。

    只做空白折叠与大小写归一——两侧来自同一条写入/读取链路，归一过度会掩盖真实差异
    （而该比对是"拒绝采纳"的门槛，宁可严一点）。
    """
    return " ".join((text or "").split()).lower()


logger = logging.getLogger(__name__)

_PROMPT_TEMPLATE = """你是 Web UI 自动化测试专家。原定位器已失效，请根据描述在页面中重新定位目标元素。
已失效的原始选择器: {selector}
目标描述: {description}
当前页面可交互元素索引（每行一条，含可用的稳定 selector）:
{compact_dom}
要求: 只输出一个 JSON 对象，不要输出解释:
{{"selector": "上面索引中存在的稳定 selector，找不到则留空字符串", "confidence": 0.0~1.0}}"""


def _is_fresh(created_at: str | None, days: int = L3_FRESH_DAYS) -> bool:
    """created_at 是否在新鲜窗口内（容错解析：ISO 'T' / 带 Z / SQLite ' ' 分隔）。

    **必须两端都有界**：早期只判上界（`age <= days*86400`），写入方若把本地时间当 UTC
    （或机器时钟回拨、旧库人工导入未来日期），`age` 为负且恒 ≤ 窗口 → 任意未来时间戳都
    "新鲜"。脏案例因此能获得**无限期**免人审自动采纳权。未来值一律按"不可信 → 不新鲜"
    处理，与解析失败（`ValueError`）分支的保守口径一致。
    """
    if not created_at:
        return False
    try:
        dt = parse_utc_iso(created_at)
    except ValueError:
        return False
    if dt is None:
        return False
    age_seconds = (datetime.now(timezone.utc) - dt).total_seconds()
    return 0 <= age_seconds <= days * 86400


def _description_has_basis(description: str, elements: Iterable[Element]) -> bool:
    """意图依据闸门：描述能否在页面候选中找到**任何**词元/子串落点。

    判定口径（只回答"有没有依据"，不回答"依据强弱"，也不判"LLM 选对了没"）：
    - **词元交集**：与 `heuristic._tokenize` 同一分词器（同层直接复用，防两处分词漂移），
      描述词元与候选任一字段词元有交集即算有依据；
    - **子串交集**：候选字段值与描述互为子串，且匹配片段长度 ≥ `INTENT_BASIS_MIN_SPAN`
      （单字符子串属噪声，不算依据）；
    - **字段口径**：与 L2 打分同一组字段（`heuristic._FIELDS`：data-testid / id / aria-label /
      text / name / placeholder）——闸门与 L2 判据必须同源，否则两者对"同一页面"的结论会互相打架；
    - **任一候选即可**：只看描述是否"指向本页某处"，不要求它指向 LLM 挑中的那个
      （"选得对不对"要真实数据标定，见模块 docstring，不在本闸门职责内）；
    - **不看原选择器**：见模块 docstring（`#ghost-btn-old` → `#ghost-btn` 的字面重叠是缺陷来源）。

    调用方已保证 description 非空；此处再挡一次是为了函数自洽（纯空白 → False，即无依据）。
    """
    desc = (description or "").strip().lower()
    if not desc:
        return False
    desc_tokens = _tokenize(desc)
    desc_groups = _matched_synonym_groups(desc, desc_tokens)
    for el in elements:
        for name in _FIELDS:
            value = (el.field(name) or "").strip().lower()
            if not value:
                continue
            val_tokens = _tokenize(value)
            if desc_tokens & val_tokens:
                return True
            span = len(value) if value in desc else len(desc) if desc in value else 0
            if span >= INTENT_BASIS_MIN_SPAN:
                return True
            if desc_groups and (desc_groups & _matched_synonym_groups(value, val_tokens)):
                return True
    return False


def _comparable_embedding(embedding, text: str) -> bytes | None:
    """把文本向量化为「可比较」的 bytes；不可比较 → None（委托 embedding.comparable_embedding）。"""
    return comparable_embedding(embedding, text, log=logger)


def _element_zero_shot_text(el: Element) -> str:
    """为 L2.5 零样本候选构造元素自身语义文本（按序去重，纯图标元素返回空串）。"""
    parts: list[str] = []
    seen: set[str] = set()
    for raw in (
        el.field("text"),
        el.field("accessible_name"),
        el.attr("aria-label"),
        el.attr("placeholder"),
        el.attr("title"),
    ):
        val = " ".join((raw or "").split()).strip()
        if not val:
            continue
        low = val.lower()
        if low in seen:
            continue
        seen.add(low)
        parts.append(val)
    return " ".join(parts)


def _texts_equivalent(el_a: Element, text_a: str, el_b: Element, text_b: str) -> bool:
    """判断两候选元素文本是否等价（用于识别非交互包装节点与原生按钮同文情形）。"""
    if " ".join(text_a.split()).lower() == " ".join(text_b.split()).lower():
        return True
    ta = " ".join((el_a.field("text") or "").split()).lower()
    tb = " ".join((el_b.field("text") or "").split()).lower()
    return bool(ta and tb and ta == tb)


def _embed_batch(embedding: EmbeddingClient, texts: list[str]) -> list[bytes]:
    """兼容仅实现 embed() 的测试替身与支持 embed_many() 批量 ONNX 推理的真实客户端。"""
    embed_many = getattr(embedding, "embed_many", None)
    if callable(embed_many):
        return list(embed_many(texts))
    return [embedding.embed(t) for t in texts]


class SemanticStrategy(RepairStrategy):
    name = "semantic"

    def __init__(
        self,
        client: LLMClient | None = None,
        *,
        knowledge: KnowledgeBackend | None = None,
        embedding: EmbeddingClient | None = None,
        page_fingerprint: str | None = None,
        element_context: ElementContext | None = None,
        review_writer: Callable | None = None,
        page=None,  # 页面引用（兼容既有调用方；推荐显式注入 selector_validator 解耦）
        shrink_self_reported: bool = False,  # LLM 自报段保守收缩开关（见 agent/confidence.py）
        thresholds: L3Thresholds | None = None,  # 阈值可配；None=用模块默认常量
        zero_shot_cfg: ZeroShotSemanticConfig | None = None,  # L2.5 零样本配置
        excluded_selectors: Collection[str] = (),  # 单动作跨轮已失败定位器集合
        selector_validator: Callable[[str], bool]
        | None = None,  # 唯一性校验注入点（在线/离线同源）
    ):
        self._client = client
        self._knowledge = knowledge
        self._embedding = embedding
        self._page_fingerprint = page_fingerprint or ""
        self._element_context = element_context
        self._page = page
        self._shrink_self_reported = shrink_self_reported
        # L3 未达自动采纳时的人审清单写出（由编排侧注入，策略不再直连 reporting 层）
        self._review_writer = review_writer
        # 阈值外置（配置注入），未注入时回退模块常量（零回归）
        self._thresholds = thresholds or L3Thresholds()
        self._zero_shot_cfg = zero_shot_cfg or ZeroShotSemanticConfig()
        self._excluded_selectors = frozenset(s for s in excluded_selectors if s)
        self._selector_validator = selector_validator

    def _validate_selector(
        self,
        selector: str,
        override: Callable[[str], bool] | None = None,
        *,
        frame_chain: str = "",
    ) -> bool:
        """统一唯一性校验入口：优先显式注入的 selector_validator，缺省回退 selector_exists(page)。"""
        validator = override or self._selector_validator
        if validator is not None:
            return bool(validator(selector))
        from selfheal.agent.context import selector_exists

        return selector_exists(self._page, selector, frame_chain=frame_chain)

    def repair(self, scene: Scene, original_selector: str, description: str | None = None):
        frame_chain = getattr(scene, "frame_chain", "") or ""
        # 1) L3 知识语义向量检索——优先（直接从 scene.frame_chain 读帧链，不污染 __init__）
        if (
            self._knowledge is not None
            and self._embedding is not None
            and self._element_context is not None
            and not self._element_context.is_empty
        ):
            try:
                candidate = self._knowledge_semantic(original_selector, frame_chain=frame_chain)
                if candidate is not None:
                    return candidate
            except Exception:  # noqa: BLE001 - L3 检索/向量异常安全降级至下一子阶段
                logger.warning("L3 语义向量检索异常，降级后续语义子阶段", exc_info=True)
        # 2) L2.5 零样本候选语义打分——仅真实语义向量后端（is_semantic=True）激活，命中则免调 LLM
        try:
            candidate = self._zero_shot_semantic(scene, original_selector, description)
            if candidate is not None:
                return candidate
        except Exception:  # noqa: BLE001 - L2.5 推理异常安全降级至 LLM 语义段
            logger.warning("L2.5 零样本语义打分异常，降级 LLM 语义定位", exc_info=True)
        # 3) LLM 语义定位（防幻觉护栏保留）
        return self._llm_semantic(scene, original_selector, description)

    def _knowledge_semantic(
        self, original_selector: str, *, frame_chain: str = ""
    ) -> RepairCandidate | None:
        """L3：知识库向量检索 → 遍历候选找首个合法自动采纳项，全部未采纳时对首条被拒写一次 review 建议。"""
        query_vec = _comparable_embedding(self._embedding, self._element_context.semantic_text)
        if query_vec is None:
            logger.debug("L3 跳过：元素自身无语义字段或向量不可比较（不进入知识库检索）")
            return None
        fetch_k = max(5, 3 + len(self._excluded_selectors) * 2)
        if frame_chain:
            hits = self._knowledge.find_semantic(
                query_vec,
                self._page_fingerprint,
                self._embedding.embedding_version,
                k=fetch_k,
                threshold=self._thresholds.min_sim,
                frame_chain=frame_chain,
            )
        else:
            hits = self._knowledge.find_semantic(
                query_vec,
                self._page_fingerprint,
                self._embedding.embedding_version,
                k=fetch_k,
                threshold=self._thresholds.min_sim,
            )
        if not hits:
            return None
        first_rejected: tuple[Any, float, str] | None = None
        for case, sim in hits:
            # 单动作跨轮去重 + 帧链强隔离：跳过首轮已失败或帧链不匹配的复用定位器
            if (
                case.new_selector in self._excluded_selectors
                or (getattr(case, "frame_chain", "") or "") != frame_chain
            ):
                continue
            # 身份护栏（与 L1 对称）：L3 只回答"文案是否同义"，回答不了"是不是同一个元素"。
            if not self._identity_matches(case, frame_chain=frame_chain):
                if first_rejected is None:
                    first_rejected = (case, sim, "semantic_identity_mismatch")
                continue
            # 护栏（与 L1 对称）：采纳前验证 new_selector 仍唯一命中
            if not self._validate_selector(case.new_selector, frame_chain=frame_chain):
                if first_rejected is None:
                    first_rejected = (case, sim, "cached_selector_stale")
                continue
            if self._accept(case, sim):
                return RepairCandidate(
                    selector=case.new_selector,
                    # L3 相似度段统一标尺出口（恒等，契约见 agent/confidence.py）；
                    # 热度递增 bump_hit 延迟至引擎重试验证成功后的 confirm_reuse_success，避免脏案例逃逸 prune。
                    confidence=calibrate(KEY_SEMANTIC_L3, sim),
                    strategy=self.name,
                    reused_case=CaseRef.from_case(case),
                    reused_source="l3",
                    calibration_key=KEY_SEMANTIC_L3,
                )
            if first_rejected is None:
                first_rejected = (case, sim, "sim_not_auto_accept")
        if first_rejected is not None and self._review_writer is not None:
            case, sim, reason = first_rejected
            self._review_writer(
                original_selector=original_selector,
                new_selector=case.new_selector,
                confidence=sim,
                page_url=case.page_url,
                strategy=self.name,
                reason=reason,
            )
        return None

    def _zero_shot_semantic(
        self,
        scene: Scene,
        original_selector: str,
        description: str | None = None,
        *,
        selector_validator: Callable[[str], bool] | None = None,
    ) -> RepairCandidate | None:
        """L2.5 零样本候选语义打分：仅真实语义后端（is_semantic=True）激活，含 min_sim + min_margin 防护。"""
        if not self._zero_shot_cfg.enabled:
            return None
        if self._embedding is None or not getattr(self._embedding, "is_semantic", False):
            return None
        query_text = (description or "").strip()
        if not query_text:
            return None

        elements = interactive_candidates(scene)
        sel_counts = Counter(s for el in elements if (s := build_stable_selector(el)))
        has_external_validator = (
            selector_validator is not None
            or self._selector_validator is not None
            or self._page is not None
        )
        candidates: list[tuple[Element, str, str]] = []
        for el in elements:
            text = _element_zero_shot_text(el)
            if not text:
                continue  # 跳过无文本纯图标按钮（交 L4 VLM）
            sel = build_stable_selector(el)
            if not sel or sel in self._excluded_selectors:
                continue
            if not has_external_validator and sel_counts[sel] > 1:
                continue
            candidates.append((el, sel, text))
        if not candidates:
            return None

        raw_vecs = _embed_batch(self._embedding, [query_text, *(c[2] for c in candidates)])
        if not raw_vecs:
            return None
        q_bytes = raw_vecs[0]
        if not self._embedding.is_comparable(q_bytes):
            return None
        qv = self._embedding.to_vector(q_bytes)

        valid_entries: list[tuple[Element, str, str]] = []
        valid_vecs: list[np.ndarray] = []
        for (el, sel, text), vec_bytes in zip(candidates, raw_vecs[1:], strict=False):
            if not self._embedding.is_comparable(vec_bytes):
                continue
            valid_entries.append((el, sel, text))
            valid_vecs.append(self._embedding.to_vector(vec_bytes))
        if not valid_entries:
            return None

        matrix = np.stack(valid_vecs)
        sims = matrix @ qv
        scored = [
            (
                float(sims[i]),
                is_native_control(valid_entries[i][0]),
                -len(
                    valid_entries[i][0].field("text")
                    or valid_entries[i][0].field("accessible_name")
                    or ""
                ),
                valid_entries[i][1],
                valid_entries[i][0],
                valid_entries[i][2],
            )
            for i in range(len(valid_entries))
        ]
        scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)

        top1_sim, top1_native, _, top1_sel, top1_el, top1_text = scored[0]
        if top1_sim < self._zero_shot_cfg.min_sim:
            return None
        competitor = None
        for item in scored[1:]:
            _, cand_native, _, _, cand_el, cand_text = item
            if (
                top1_native
                and not cand_native
                and _texts_equivalent(top1_el, top1_text, cand_el, cand_text)
            ):
                # 非交互包装节点与原生交互控件文本等价，避免包装 div 自杀原生按钮
                continue
            competitor = item
            break
        if competitor is not None:
            top2_sim = competitor[0]
            if (top1_sim - top2_sim) < self._zero_shot_cfg.min_margin:
                logger.debug(
                    "L2.5 零样本间隔不足跳过（orig=%r top1=%s:%.3f top2=%s:%.3f margin<%.3f）",
                    original_selector,
                    top1_sel,
                    top1_sim,
                    competitor[3],
                    top2_sim,
                    self._zero_shot_cfg.min_margin,
                )
                return None
        frame_chain = getattr(scene, "frame_chain", "") or ""
        if not self._validate_selector(
            top1_sel, override=selector_validator, frame_chain=frame_chain
        ):
            return None
        return RepairCandidate(
            selector=top1_sel,
            confidence=calibrate(KEY_SEMANTIC_L25, round(top1_sim, 3)),
            strategy=self.name,
            calibration_key=KEY_SEMANTIC_L25,
        )

    def _identity_matches(self, case, *, frame_chain: str = "") -> bool:
        """L3 候选的身份护栏：**只在能证明"不是同一个元素"时拒绝**。"""
        current = self._element_context
        if current is None or current.is_empty:
            return True  # 当前上下文为空：无从比对，交调用方既有路径

        case_key = getattr(case, "repair_key", None)
        current_key = self._current_repair_key(frame_chain=frame_chain)
        if case_key and current_key and case_key == current_key:
            # ① 结构身份一致 → 放行
            return True

        cached_text = _normalize_semantic_text(getattr(case, "semantic_text", None) or "")
        current_text = _normalize_semantic_text(current.semantic_text)
        if cached_text and current_text:
            # ② 结构不同但语义文本一致（如按钮被新容器包裹）→ 放行；③ 语义文本对不上 → 拒绝
            return cached_text == current_text

        # 缺少可比语义文本且结构键不同 → 无法证明同一元素，保守拒绝；至少一侧缺证据则放行
        return not (case_key and current_key)

    def _current_repair_key(self, *, frame_chain: str = "") -> str | None:
        """当前失败元素的 repair_key（与沉淀侧同一公式；tag_path 为空则不产键）。"""
        current = self._element_context
        if current is None or not current.tag_path:
            return None
        from selfheal.dom import compute_repair_key

        return compute_repair_key(self._page_fingerprint, current.tag_path, frame_chain=frame_chain)

    def _accept(self, case, sim: float) -> bool:
        """L3 采纳规则：已 verified 高相似 / 新鲜窗口内高相似 → 自动采纳（阈值来自配置）。"""
        return (sim > self._thresholds.verified_sim and case.is_verified) or (
            sim > self._thresholds.fresh_sim
            and _is_fresh(case.created_at, self._thresholds.fresh_days)
        )

    def _bump(self, case) -> None:
        """命中递增（热度 / 衰减用）；失败记 warning 不阻塞采纳（不再静默吞错）。"""
        try:
            self._knowledge.bump_hit(case.repair_key)
        except Exception:  # noqa: BLE001 - 热度更新失败不影响已成功的采纳
            logger.warning("知识热度更新失败（repair_key=%s）", case.repair_key, exc_info=True)

    def _llm_semantic(
        self, scene: Scene, original_selector: str, description: str | None = None
    ) -> RepairCandidate | None:
        if self._client is None or not description:
            return None
        # 护栏白名单：页面中真实存在、可由 build_stable_selector 生成的稳定定位器；
        # 同步从送给 LLM 的紧凑 DOM 中剔除已失败与静态重复（多命中）定位器，避免浪费模型调用。
        all_candidates = interactive_candidates(scene)
        sel_counts = Counter(s for el in all_candidates if (s := build_stable_selector(el)))
        frame_chain = getattr(scene, "frame_chain", "") or ""
        has_external_validator = self._selector_validator is not None or self._page is not None
        dup_cache: dict[str, bool] = {}

        def _usable(sel: str) -> bool:
            if sel_counts[sel] <= 1:
                return True
            if not has_external_validator:
                return False
            if sel not in dup_cache:
                dup_cache[sel] = self._validate_selector(sel, frame_chain=frame_chain)
            return dup_cache[sel]

        candidates = [
            el
            for el in all_candidates
            if (s := build_stable_selector(el)) and s not in self._excluded_selectors and _usable(s)
        ]
        real_selectors = {s for el in candidates if (s := build_stable_selector(el))}
        if not real_selectors:
            return None
        # 意图依据闸门（见模块 docstring）：描述与页面候选毫无词元/子串/同义词交集 → 拒绝。
        # 位置在模型调用**之前**：拒绝与否只取决于描述与页面，不依赖模型输出，
        # 既然"无依据"必然不采纳，就不必为它付一次模型调用与延迟。
        if not _description_has_basis(description, candidates):
            logger.debug(
                "语义 LLM 段拒绝：描述与页面候选无词元/子串交集（description=%r，候选 %d 个）",
                description,
                len(candidates),
            )
            return None

        rows = build_compact_dom(scene.dom_snapshot, elements=candidates)
        prompt = _PROMPT_TEMPLATE.format(
            selector=original_selector,
            description=description,
            compact_dom="\n".join(rows),
        )
        try:
            reply = self._client.chat([ChatMessage("user", prompt)])
            data = extract_json(reply)
        except Exception:  # noqa: BLE001 - 模型异常返回 None
            return None
        if not data:
            return None

        selector = safe_str(data, "selector")
        confidence = safe_float(data, "confidence", default=-1.0)
        # 护栏：selector 必须在真实索引中存在；置信度缺失/非法/越界 → 拒绝
        if selector not in real_selectors or not (0.0 <= confidence <= 1.0):
            return None
        return RepairCandidate(
            selector=selector,
            # LLM 自报段统一标尺出口（shrink_self_reported 开启时保守收缩，见 confidence.py）
            confidence=calibrate(
                KEY_SEMANTIC_LLM,
                round(confidence, 3),
                shrink_self_reported=self._shrink_self_reported,
            ),
            strategy=self.name,
            calibration_key=KEY_SEMANTIC_LLM,
        )

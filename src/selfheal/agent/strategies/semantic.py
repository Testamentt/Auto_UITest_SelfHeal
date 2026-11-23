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
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone

from selfheal.agent.confidence import KEY_SEMANTIC_L3, KEY_SEMANTIC_LLM, calibrate
from selfheal.agent.strategies.base import RepairCandidate, RepairStrategy
from selfheal.agent.strategies.heuristic import _FIELDS, _tokenize
from selfheal.collect.collector import Scene
from selfheal.dom import (
    Element,
    ElementContext,
    build_compact_dom,
    build_stable_selector,
    interactive_candidates,
)
from selfheal.knowledge.base import KnowledgeBackend, parse_utc_iso
from selfheal.llm.base import ChatMessage, LLMClient
from selfheal.llm.embedding import EmbeddingClient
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
    for el in elements:
        for name in _FIELDS:
            value = (el.field(name) or "").strip().lower()
            if not value:
                continue
            if desc_tokens & _tokenize(value):
                return True
            span = len(value) if value in desc else len(desc) if desc in value else 0
            if span >= INTENT_BASIS_MIN_SPAN:
                return True
    return False


def _comparable_embedding(embedding, text: str) -> bytes | None:
    """把文本向量化为「可比较」的 bytes；不可比较 → None（跳过检索 / 不落库）。

    契约（与 `agent/persistence.py` 的同名助手一致）：
    - 文本为空/纯空白 → 不向量化直接 None（省一次无意义计算）；
    - `embed()` 返回空 bytes（"不可比较"标记）→ None，无论客户端自报什么；
    - 客户端自报 `is_comparable(data)` 为假 → None（`llm/embedding.py` 的正式口径）；
      签名不符（如无参）时记 debug 并退化为本地判据，不让调用方炸在半路；
    - 客户端尚无 `is_comparable()`（当前 `NgramEmbedding`）→ 本地判据：**全零向量**也不可比较
      （余弦未定义；纯标点文本如 "×" 即产出全零向量）。
    """
    if not (text or "").strip():
        return None
    data = embedding.embed(text)
    if not data:
        return None
    checker = getattr(embedding, "is_comparable", None)
    if callable(checker):
        try:
            return data if checker(data) else None
        except TypeError:  # 期望 is_comparable(bytes) -> bool；不符则退化为本地判据（不静默）
            logger.debug(
                "is_comparable() 签名不符（期望 is_comparable(bytes)->bool），退化本地判据"
            )
    return data if any(data) else None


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
        page=None,  # 页面引用（L3 采纳前验证候选 selector 仍唯一命中）；None=页面不可用，视为可用
        shrink_self_reported: bool = False,  # LLM 自报段保守收缩开关（见 agent/confidence.py）
        thresholds: L3Thresholds | None = None,  # 阈值可配；None=用模块默认常量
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

    def repair(self, scene: Scene, original_selector: str, description: str | None = None):
        # L3 知识语义向量检索——优先；未命中再退回 LLM 语义定位
        if (
            self._knowledge is not None
            and self._embedding is not None
            and self._element_context is not None
            and not self._element_context.is_empty
            and (candidate := self._knowledge_semantic(original_selector)) is not None
        ):
            return candidate
        # LLM 语义定位（防幻觉护栏保留）
        return self._llm_semantic(scene, original_selector, description)

    def _knowledge_semantic(self, original_selector: str) -> RepairCandidate | None:
        """L3：知识库向量检索 → 采纳或建议（不采纳返回 None，由编排继续 L4）。"""
        # 查询向量不可比较（空文本 / 不可比较标记 / 全零向量）→ 直接跳过 L3。
        # 上游 is_empty 已挡过"完全空上下文"，此处挡的是"文本非空但向量退化"（纯标点等），
        # 以及 `llm/embedding.py` 的显式不可比较标记——不必白跑一次检索。
        # **输入只用元素自身的语义字段**（semantic_text），不含兄弟文本与标签路径：
        # 后者是结构信号（由 L1 repair_key 承担），混进向量会让同页不同元素相似度 0.9+。
        query_vec = _comparable_embedding(self._embedding, self._element_context.semantic_text)
        if query_vec is None:
            logger.debug("L3 跳过：元素自身无语义字段或向量不可比较（不进入知识库检索）")
            return None
        hits = self._knowledge.find_semantic(
            query_vec,
            self._page_fingerprint,
            self._embedding.embedding_version,
            k=1,
            threshold=self._thresholds.min_sim,
        )
        if not hits:
            return None
        case, sim = hits[0]
        # 身份护栏（与 L1 对称）：L3 只回答"文案是否同义"，回答不了"是不是同一个元素"。
        # 同一父节点下两个不同控件文案相近（或同为空）时，语义相似度仍可能很高；
        # 采纳前要求结构身份也对得上（repair_key 相同，或用元素自身文本归一后相等），
        # 否则只写人审清单、不采纳（交 L4 重定位）。selector_exists 只能校验"唯一命中"，
        # 校验不了"点的是不是同一个控件"——点错元素的代价远高于放弃这次复用。
        if not self._identity_matches(case):
            if self._review_writer is not None:
                self._review_writer(
                    original_selector=original_selector,
                    new_selector=case.new_selector,
                    confidence=sim,
                    page_url=case.page_url,
                    strategy=self.name,
                    reason="semantic_identity_mismatch",
                )
            return None
        # 护栏（与 L1 对称）：知识库候选可能已再次失效（页面又改版）——
        # 采纳前验证 new_selector 仍**唯一命中**（多命中时重试会 strict-mode 失败）；
        # 可见 / enabled 属瞬态且与动作相关，不作为淘汰条件。
        # 不可用则写人审清单、不采纳（交 L4 重定位）。
        # page=None（页面不可用）时视为可用，与 selector_exists 语义一致。
        # selector_exists 惰性导入：context ↔ strategies 包存在导入环（orchestrator → context → strategies）。
        from selfheal.agent.context import selector_exists

        if not selector_exists(self._page, case.new_selector):
            if self._review_writer is not None:
                self._review_writer(
                    original_selector=original_selector,
                    new_selector=case.new_selector,
                    confidence=sim,
                    page_url=case.page_url,
                    strategy=self.name,
                    reason="cached_selector_stale",
                )
            return None
        if self._accept(case, sim):
            self._bump(case)
            return RepairCandidate(
                selector=case.new_selector,
                # L3 相似度段统一标尺出口（恒等，契约见 agent/confidence.py）
                confidence=calibrate(KEY_SEMANTIC_L3, sim),
                strategy=self.name,
            )
        # 未达自动采纳：写人审清单（经编排侧注入的 review_writer 收敛出口），
        # 不采纳（继续 L4）、不阻塞流水线；writer 未注入则跳过（不写不炸）。
        if self._review_writer is not None:
            self._review_writer(
                original_selector=original_selector,
                new_selector=case.new_selector,
                confidence=sim,
                page_url=case.page_url,
                strategy=self.name,
                reason="sim_not_auto_accept",
            )
        return None

    def _identity_matches(self, case) -> bool:
        """L3 候选的身份护栏：**只在能证明"不是同一个元素"时拒绝**。

        这是"误采纳同页其他元素"缺陷的纵深防御：向量输入已改为只用元素自身语义字段
        （见 `semantic_text`），但"文案相近的不同控件"（如两个都叫「确定」的按钮）
        仍可能相似度很高，而 `selector_exists` 只能校验"唯一命中"，校验不了
        "点的是不是同一个控件"。

        判定（按证据强度）：
        1. **repair_key 相同** → 同一位置，放行；
        2. **元素自身语义文本归一后相等** → 文案相同（结构可能变），放行；
        3. 上述任一**在两侧都有值但不相等** → 证明不是同一元素，**拒绝**；
        4. 两侧都没有可比对的证据（历史案例 `semantic_text` 为空、上下文无 tag_path）
           → 无法证明错，放行（否则升级后旧库的 L3 复用会整体失效）。

        条件 3 是这道护栏的全部价值：有证据且对不上才拦。
        """
        current = self._element_context
        if current is None or current.is_empty:
            return True  # 当前上下文为空：无从比对，交调用方既有路径

        case_key = getattr(case, "repair_key", None)
        current_key = self._current_repair_key()
        if case_key and current_key:
            # ① 结构身份一致 → 放行；③ 都有但对不上 → 不是同一元素（最强反证）
            return case_key == current_key

        cached_text = _normalize_semantic_text(getattr(case, "semantic_text", None) or "")
        current_text = _normalize_semantic_text(current.semantic_text)
        if cached_text and current_text:
            # ② 语义身份一致 → 放行；③ 都有但对不上 → 不是同一元素
            return cached_text == current_text

        # ④ 至少一侧缺证据（历史案例 / 无语义字段的图标按钮）：无从证明错，放行
        return True

    def _current_repair_key(self) -> str | None:
        """当前失败元素的 repair_key（与沉淀侧同一公式；tag_path 为空则不产键）。"""
        current = self._element_context
        if current is None or not current.tag_path:
            return None
        from selfheal.dom import compute_repair_key

        return compute_repair_key(self._page_fingerprint, current.tag_path)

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
        if self._client is None or not description or not scene.dom_snapshot:
            return None
        # 护栏白名单：页面中真实存在、可由 build_stable_selector 生成的稳定定位器。
        # 候选来源优先 Playwright 原生解析（有 page 采集），静态 DOM 快照解析兜底。
        candidates = interactive_candidates(scene)
        real_selectors = {s for el in candidates if (s := build_stable_selector(el))}
        if not real_selectors:
            return None
        # 意图依据闸门（见模块 docstring）：描述与页面候选毫无词元/子串交集 → 拒绝。
        # 位置在模型调用**之前**：拒绝与否只取决于描述与页面，不依赖模型输出，
        # 既然"无依据"必然不采纳，就不必为它付一次模型调用与延迟。
        if not _description_has_basis(description, candidates):
            logger.debug(
                "语义 LLM 段拒绝：描述与页面候选无词元/子串交集（description=%r，候选 %d 个）",
                description,
                len(candidates),
            )
            return None

        rows = build_compact_dom(scene.dom_snapshot)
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
        confidence = safe_float(data, "confidence")
        # 护栏：selector 必须在真实索引中存在；置信度越界 / 空 → 拒绝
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
        )

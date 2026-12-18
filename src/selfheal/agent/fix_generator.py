# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""修复提案生成器 —— 专职「知识库优先 → 诊断 → 策略链调度」。

产出 FixProposal（知识缓存命中 / 最佳候选 / 根因），由 PersistenceHandler 做阈值路由。
策略注册表由 orchestrator 注入（共享同一 dict，测试 monkeypatch 仍生效）。

阈值配置的未登记策略名与 `strategy_order` 一样记 warning（此前静默回退全局，"阈值配了
没生效"无从察觉）；回退行为不变。
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import replace

from selfheal.agent.confidence import (
    KEY_KNOWLEDGE_L1,
    KEY_KNOWLEDGE_LEGACY,
    KEY_SEMANTIC_L3,
    KEY_SEMANTIC_L25,
    KEY_SEMANTIC_LLM,
    KEY_VISUAL,
    STRATEGY_TO_CAL_KEYS,
    apply_bucket_calibration,
    is_bucket_calibrated,
)
from selfheal.agent.context import (
    FixProposal,
    HealingContext,
    HealOutcome,
    action_requires_actionability,
    selector_actionable,
    selector_exists,
)
from selfheal.agent.strategies import HeuristicStrategy, SemanticStrategy, VisualStrategy
from selfheal.agent.strategies.base import RepairCandidate
from selfheal.agent.strategies.semantic import L3Thresholds
from selfheal.config import Settings
from selfheal.dom import compute_repair_key, is_xpath_selector
from selfheal.knowledge.base import KnowledgeBackend, fail_decay_weight
from selfheal.knowledge.schema import CaseRef, RepairQuery
from selfheal.llm._exceptions import CircuitOpenError

logger = logging.getLogger(__name__)

# 按策略阈值配置的键名清单（与 strategy_order 的未知名 warning 对称）
_THRESHOLD_KEY_FIELDS = ("strategy_thresholds", "strategy_early_accept")


def _candidate_meets_threshold(candidate: RepairCandidate | None, healing_cfg) -> bool:
    """按双阈值口径判定候选是否达标：已校准走 prob_threshold，未校准按 raw_confidence 走原始分门槛。"""
    if candidate is None:
        return False
    cal_cfg = getattr(healing_cfg, "calibration", None)
    if cal_cfg is not None and cal_cfg.enabled and getattr(candidate, "is_calibrated", False):
        return candidate.confidence >= cal_cfg.prob_threshold
    raw = (
        candidate.raw_confidence
        if getattr(candidate, "raw_confidence", None) is not None
        else candidate.confidence
    )
    return raw >= healing_cfg.accept_threshold(candidate.strategy)


def _better_rejected(
    current: RepairCandidate | None, candidate: RepairCandidate
) -> RepairCandidate:
    """在被拒候选里保留置信度更高者（仅用于人审建议，不代表可采纳）。"""
    if current is None or candidate.confidence > current.confidence:
        return candidate
    return current


def counting_proxy(client, key: str, stats: dict):
    """计数代理工厂——每次**真实发出的请求**递增 stats[key]。

    语义向量检索（L3）命中时不走 LLM，调用不计数 → 成本看板如实反映"策略短路省下的调用"。

    **熔断短路不计**：代理包在韧性层外侧，而熔断短路时并没有真实请求发出；若照常 +1，
    `llm_calls` 会随熔断期间的每次调用虚增，与韧性层记录的 `llm_attempts`（真实请求数）
    互相矛盾，任何按它算的账都不可信。这里捕获 `CircuitOpenError` 并原样上抛、不计数。

    client 为 None 时返回 None（调用方优雅降级）。
    """
    if client is None:
        return None

    def _call(fn, *args, **kwargs):
        circuit_open = False
        try:
            return fn(*args, **kwargs)
        except CircuitOpenError:
            circuit_open = True
            raise  # 熔断短路：无真实请求发出，不计数
        finally:
            if not circuit_open:
                stats[key] = stats.get(key, 0) + 1

    class _CountingProxy:
        def chat(self, messages, **kwargs):
            return _call(client.chat, messages, **kwargs)

        def analyze_image(self, image, prompt, **kwargs):
            return _call(client.analyze_image, image, prompt, **kwargs)

        def complete(self, prompt, **kwargs):
            return _call(client.complete, prompt, **kwargs)

    return _CountingProxy()


class FixGenerator:
    """专职生成修复提案（知识库优先 → 诊断 → 策略链调度 → LLM 深挖归因）。"""

    def __init__(
        self,
        settings: Settings,
        knowledge: KnowledgeBackend,
        reporter,
        rule_diagnoser,
        llm_diagnoser,
        llm_client,
        vision_client,
        embedding,
        page,
        strategy_registry: dict,
    ):
        self._settings = settings
        self._knowledge = knowledge
        self._reporter = reporter
        self._rule_diagnoser = rule_diagnoser
        self._llm_diagnoser = llm_diagnoser
        self._llm_client = llm_client
        self._vision_client = vision_client
        self._embedding = embedding
        self._page = page
        self._strategy_registry = strategy_registry
        # 已告警过的阈值键（实例级，只提示一次，避免每轮调度刷屏）
        self._warned_threshold_keys: set[tuple[str, str]] = set()

    def generate(
        self,
        context: HealingContext,
        failure=None,
        use_knowledge: bool = True,
        action: str | None = None,
    ) -> FixProposal:
        """一次闭环的中间提案：知识命中短路 / 规则诊断 / 策略链 / LLM 归因。"""
        dry_run = self._settings.healing.dry_run
        # 1) 知识库优先：命中已有修复案例则直接复用（降本增效）。
        #    use_knowledge=False 用于二次自愈（跳过缓存）；dry_run 不走知识早返回。
        if (
            use_knowledge
            and not dry_run
            and self._settings.healing.knowledge_first
            and (hit := self.lookup_knowledge_with_ref(context)) is not None
        ):
            cached, case_ref, source = hit
            return FixProposal(cached_outcome=cached, reused_case=case_ref, reused_source=source)
        # 2) 规则式诊断（零成本恒跑）：成功路径的根因归因，不触发 LLM
        root_cause = self._rule_diagnoser.diagnose(
            context.scene, context.original_selector, failure
        )
        # 3) 策略链调度：**逐候选**先按自身阈值 + 定位器唯一性过滤，再在合格候选里取最优。
        #    透传 use_knowledge，确保 Round 2（use_knowledge=False）与 dry_run 不误走 L3 知识缓存。
        best, rejected = self._select_candidates(context, action, use_knowledge=use_knowledge)
        if _candidate_meets_threshold(best, self._settings.healing):
            assert best is not None
            # 低置信度成功（[threshold, llm_diagnose_threshold)）也补 LLM 归因，
            # 丰富审计与人审清单；高置信成功直接用规则归因，省一次 LLM 调用。
            # 未校准候选按 raw_confidence 比较，避免因 uncalibrated_prob_cap 封顶而白触发 LLMDiagnoser。
            diag_score = (
                best.confidence
                if getattr(best, "is_calibrated", False)
                else (
                    best.raw_confidence
                    if getattr(best, "raw_confidence", None) is not None
                    else best.confidence
                )
            )
            if (
                self._llm_diagnoser is not None
                and diag_score < self._settings.healing.llm_diagnose_threshold
            ):
                root_cause = self._llm_diagnoser.diagnose(
                    context.scene, context.original_selector, failure
                )
                self._bump_diag_count()
            return FixProposal(
                best=best,
                root_cause=root_cause,
                reused_case=best.reused_case,
                reused_source=best.reused_source,
            )
        # 策略链失败（无候选或置信度不足）：LLM 深挖归因，供人审清单/失败报告（诊断后置）
        if self._llm_diagnoser is not None:
            root_cause = self._llm_diagnoser.diagnose(
                context.scene, context.original_selector, failure
            )
            self._bump_diag_count()
        # rejected 一并带出：失败路径的人审建议要用它，过滤不能顺手丢掉审计信息
        return FixProposal(best=best, root_cause=root_cause, rejected=rejected)

    def lookup_knowledge_with_ref(
        self, context: HealingContext
    ) -> tuple[HealOutcome, CaseRef, str] | None:
        """知识库优先查询（带 CaseRef 与来源标签）：L1 repair_key 精确命中优先，未中回退 legacy。

        阶段 3：
        - 单动作跨轮去重：跳过 `context.excluded_selectors` 中已失败的定位器；
        - 失败衰减门槛：采用 `effective_conf = conf * (0.7 ** fail_count)` 与策略阈值比较
          （例：0.9 * 0.7^2 = 0.441 < 0.6，连败 2 次的 L1 案例自动退出短路）。
        """
        fc_key = getattr(context, "frame_chain_key", "")
        fc_chain = getattr(context, "frame_chain", ())
        repair_key: str | None = None
        element_context = context.element_context
        if (
            element_context is not None
            and not element_context.is_empty
            and element_context.tag_path
        ):
            repair_key = compute_repair_key(
                context.page_fingerprint, element_context.tag_path, frame_chain=fc_key
            )
        for case, source in self._knowledge.query(
            RepairQuery(
                original_selector=context.original_selector,
                dom_fingerprint=context.dom_fingerprint,
                repair_key=repair_key,
                frame_chain=fc_key,
            )
        ):
            # 阶段 5 帧链强校验（纵深防御，确保跨帧绝不串用 L1/legacy 缓存）
            if (getattr(case, "frame_chain", "") or "") != fc_key:
                continue
            if case.new_selector in context.excluded_selectors:
                continue
            conf = case.confidence
            if conf is None or not (0.0 <= conf <= 1.0):
                continue
            effective_conf = conf * fail_decay_weight(case.fail_count)
            cal_key = KEY_KNOWLEDGE_L1 if source == "l1" else KEY_KNOWLEDGE_LEGACY
            cal_cfg = self._settings.healing.calibration
            if cal_cfg.enabled:
                mapped_conf, is_cal = apply_bucket_calibration(cal_key, effective_conf, cal_cfg)
                if is_cal:
                    if mapped_conf < cal_cfg.prob_threshold:
                        continue
                    out_conf = mapped_conf
                else:
                    if effective_conf < self._settings.healing.accept_threshold(
                        case.strategy or "knowledge"
                    ):
                        continue
                    out_conf = mapped_conf
            else:
                if effective_conf < self._settings.healing.accept_threshold(
                    case.strategy or "knowledge"
                ):
                    continue
                out_conf = round(effective_conf, 3)
            if not selector_exists(self._page, case.new_selector, frame_chain=fc_chain):
                continue
            root_cause = "cached_l1" if source == "l1" else "cached"
            outcome = HealOutcome(
                success=True,
                new_selector=case.new_selector,
                confidence=out_conf,
                strategy="knowledge",
                root_cause=root_cause,
                calibration_key=cal_key,
                raw_confidence=round(effective_conf, 3),
            )
            return outcome, CaseRef.from_case(case), source
        return None

    def lookup_knowledge(self, context: HealingContext) -> HealOutcome | None:
        """知识库优先查询（兼容既有签名，仅返回 HealOutcome）。"""
        hit = self.lookup_knowledge_with_ref(context)
        return hit[0] if hit is not None else None

    def _warn_unknown_threshold_keys(self) -> None:
        """`strategy_thresholds` / `strategy_early_accept` 里的未登记策略名各记一次 warning。

        与 `strategy_order` 的未知名处理对称：都走 warning + 继续运行。行为**不变**——
        未知名仍"宽待"（`accept_threshold` / `early_accept_for` 回退全局阈值），因为阈值段
        允许先于策略实现落地（先调配置再看行为）；但静默会让"阈值配了没生效"变成纯粹的
        错觉（例如把键写成 `heuristic_strategy` 时表现为"配置似乎不起作用"）。
        每个 (来源字段, 策略名) 只提示一次：本方法每轮调度都会调用，重复告警会淹没日志。
        """
        healing = self._settings.healing
        for field_name in _THRESHOLD_KEY_FIELDS:
            for key in getattr(healing, field_name):
                marker = (field_name, key)
                if key in self._strategy_registry or marker in self._warned_threshold_keys:
                    continue
                self._warned_threshold_keys.add(marker)
                logger.warning(
                    "healing.%s 含未登记策略名 %r，已按全局阈值回退（可用: %s）",
                    field_name,
                    key,
                    list(self._strategy_registry),
                )

    def best_candidate(
        self, context: HealingContext, action: str | None = None
    ) -> RepairCandidate | None:
        """按 strategy_order 逐个尝试策略，返回**合格候选**里的最优者（无合格候选 → None）。

        合格 = 同时通过两项校验：
        1. **定位器唯一命中**（`selector_exists`）——strict-mode 安全底线：多命中的定位器在重试时
           抛 strict-mode violation（非 TimeoutError，不触发自愈），脏案例还会落库；
        2. **达该策略自己的采纳阈值**（`strategy_thresholds`，缺省回退全局）。

        先过滤再比较：旧实现按原始置信度取最大、再用赢家自己的阈值裁决，高置信但未达自身
        阈值的候选会遮蔽低置信但已达标的候选（heuristic 0.75/阈值 0.8 遮蔽 visual
        0.62/阈值 0.6 → 整体误判失败）。早接受（省钱）保留，但要求候选当前可交互才短路
        （`set_input_files` 等不要求可交互的动作除外，见 `action_requires_actionability`）。
        """
        best, _ = self._select_candidates(context, action)
        return best

    def _select_candidates(
        self,
        context: HealingContext,
        action: str | None = None,
        *,
        use_knowledge: bool = True,
    ) -> tuple[RepairCandidate | None, RepairCandidate | None]:
        """策略链调度：返回 `(合格最优, 被拒最优)`。

        合格 = ①唯一命中（硬，`selector_exists`）②达自身策略阈值（硬）。
        可交互性（`selector_actionable`）**不淘汰**候选：它取决于动作（`set_input_files` 对隐藏
        input 同样可用）且 Playwright 会自动等待；硬拒会把"暂不可见但稍后可见"的元素与隐藏
        上传框一起误杀。取舍方式：
        - **置信度优先**：不拿"当前可交互"压过高置信候选（D6：宁可失败，也不错误地动作——
          一个可交互但置信度更低的诱饵候选点错了代价更高）；
        - 可交互性用于两处：要求可交互的动作**不早接受**非可交互候选（给后续策略机会），
          以及**同分 tie-break** 时让可交互者胜出；
        - 最终候选若当前不可交互，仍采纳并记日志（交给 Playwright 自动等待，不放弃修复机会）。
        不要求可交互的动作（`set_input_files` / 未知来源）：不探测、行为与既有实现一致。
        被拒候选（非唯一 / 未达自身阈值）不参与采纳，只回传给 generate() 的 `rejected` 字段，
        供失败路径写人审清单——过滤掉审计信息会让"为什么没修"无从追溯。
        """
        self._warn_unknown_threshold_keys()
        require_actionable = action_requires_actionability(action)
        cal_cfg = self._settings.healing.calibration
        cal_enabled = bool(cal_cfg.enabled)
        emb_ver = (
            str(getattr(self._embedding, "embedding_version", "") or "")
            if self._embedding is not None
            else ""
        )
        strategy_order = list(self._settings.healing.strategy_order)

        best: RepairCandidate | None = None
        best_actionable = False
        uncal_best: RepairCandidate | None = None
        uncal_best_actionable = False
        rejected: RepairCandidate | None = None

        for idx, name in enumerate(strategy_order):
            strategy_cls = self._strategy_registry.get(name)
            if strategy_cls is None:
                # 未知策略名不再静默跳过，记 warning 便于排查配置笔误
                logger.warning(
                    "strategy_order 含未知策略名 %r，已跳过（可用: %s）",
                    name,
                    list(self._strategy_registry),
                )
                continue
            strategy = None
            candidate = None
            try:
                strategy = self._build_strategy(strategy_cls, context, use_knowledge=use_knowledge)
                candidate = strategy.repair(
                    context.scene, context.original_selector, context.description
                )
            except Exception:  # noqa: BLE001 - 单个策略内部异常（数据/embedding 等）不中断策略链
                logger.warning("策略 %s 执行异常，已跳过（继续后续策略）", name, exc_info=True)
            if candidate is None:
                strat_rejected = getattr(strategy, "last_rejected", None)
                if isinstance(strat_rejected, RepairCandidate):
                    if strat_rejected.strategy != name:
                        strat_rejected = replace(
                            strat_rejected,
                            strategy=name,
                            calibration_key=strat_rejected.calibration_key or name,
                        )
                    elif strat_rejected.calibration_key is None:
                        strat_rejected = replace(strat_rejected, calibration_key=name)
                    rejected = _better_rejected(rejected, strat_rejected)
                continue
            # 候选来源策略以**调度键**为准：阈值过滤与后续路由都按同一个键算，
            # 避免插件策略注册名与自报 strategy 不一致时"过滤用 A 阈值、路由按 B 判"的自相矛盾。
            # 用 replace 而非原地改：策略可能返回共享/缓存对象，原地改名会污染调用方。
            if candidate.strategy != name:
                logger.debug(
                    "策略 %r 自报 strategy=%r，按调度键归一（阈值与路由统一口径）",
                    name,
                    candidate.strategy,
                )
                candidate = replace(
                    candidate,
                    strategy=name,
                    calibration_key=candidate.calibration_key or name,
                )
            elif candidate.calibration_key is None:
                candidate = replace(candidate, calibration_key=name)
            # 0) 单动作跨轮去重：跳过本动作已尝试且失败的定位器
            if candidate.selector in context.excluded_selectors:
                logger.debug(
                    "策略 %s 候选 %s 已在本动作前置轮次失败，跳过",
                    name,
                    candidate.selector,
                )
                continue
            # 0.5) open Shadow DOM 强制禁 XPath（Playwright XPath 无法穿透 shadowRoot）
            has_shadow = bool(
                context.scene.native_elements
                and any(getattr(el, "in_shadow", False) for el in context.scene.native_elements)
            )
            if has_shadow and is_xpath_selector(candidate.selector):
                logger.warning(
                    "策略 %s 在 Shadow DOM 场景输出了 XPath 定位器（Playwright 无法穿透），已拒绝：%s",
                    name,
                    candidate.selector,
                )
                rejected = _better_rejected(rejected, candidate)
                continue
            # ① 唯一性（硬）：多命中在重试时必抛 strict-mode violation（非超时，不会二次自愈）
            fc_chain = getattr(context, "frame_chain", ())
            if not selector_exists(self._page, candidate.selector, frame_chain=fc_chain):
                logger.warning(
                    "策略 %s 的候选定位器非唯一命中（或页面不可读），已跳过：%s",
                    name,
                    candidate.selector,
                )
                rejected = _better_rejected(rejected, candidate)
                continue

            if not cal_enabled:
                # ② 未启用分桶校准：沿用既有按策略原始分阈值路径（零回归）
                accept = self._settings.healing.accept_threshold(name)
                if candidate.confidence < accept:
                    logger.info(
                        "策略 %s 候选置信度 %.3f 未达该策略阈值 %.3f，不参与择优",
                        name,
                        candidate.confidence,
                        accept,
                    )
                    rejected = _better_rejected(rejected, candidate)
                    continue
                actionable = (
                    selector_actionable(self._page, candidate.selector, frame_chain=fc_chain)
                    if require_actionable
                    else True
                )
                if best is None or candidate.confidence > best.confidence:
                    best, best_actionable = candidate, actionable
                elif candidate.confidence == best.confidence and actionable and not best_actionable:
                    best, best_actionable = candidate, True
                if (
                    best is candidate
                    and (best_actionable or not require_actionable)
                    and candidate.confidence >= self._settings.healing.early_accept_for(name)
                ):
                    return best, rejected
                continue

            # --- 阶段 5 P2-3：启用分桶校准后的互斥双通道择优 ---
            raw_conf = candidate.confidence
            cal_key = candidate.calibration_key or name
            mapped_conf, is_cal = apply_bucket_calibration(
                cal_key, raw_conf, cal_cfg, embedding_version=emb_ver
            )
            if is_cal:
                # 主通道（已校准概率空间）：全局 prob_threshold + prob_early_accept
                cal_cand = replace(
                    candidate,
                    confidence=mapped_conf,
                    raw_confidence=raw_conf,
                    is_calibrated=True,
                )
                if cal_cand.confidence < cal_cfg.prob_threshold:
                    logger.info(
                        "策略 %s（已校准 %s）后验概率 %.3f 未达全局 prob_threshold %.3f，不参与择优",
                        name,
                        cal_key,
                        cal_cand.confidence,
                        cal_cfg.prob_threshold,
                    )
                    rejected = _better_rejected(rejected, cal_cand)
                    continue
                actionable = (
                    selector_actionable(self._page, cal_cand.selector, frame_chain=fc_chain)
                    if require_actionable
                    else True
                )
                if best is None or cal_cand.confidence > best.confidence:
                    best, best_actionable = cal_cand, actionable
                elif cal_cand.confidence == best.confidence and actionable and not best_actionable:
                    best, best_actionable = cal_cand, True
                if (
                    best is not None
                    and (best_actionable or not require_actionable)
                    and cal_cand.confidence >= cal_cfg.prob_early_accept
                ):
                    return best, rejected
            else:
                # 独立降级通道（未校准 <50 或无匹配桶）：先用原分过 raw_threshold，再封顶展示；
                # 严禁与已校准主通道混排，且仅当下游存在已校准桶时才抑制早接受短路（防成本爆炸）。
                uncal_cand = replace(
                    candidate,
                    confidence=mapped_conf,
                    raw_confidence=raw_conf,
                    is_calibrated=False,
                )
                raw_accept = self._settings.healing.accept_threshold(name)
                if raw_conf < raw_accept:
                    logger.info(
                        "策略 %s（未校准降级通道）原始分 %.3f 未达 raw_threshold %.3f，不参与择优",
                        name,
                        raw_conf,
                        raw_accept,
                    )
                    rejected = _better_rejected(rejected, uncal_cand)
                    continue
                actionable = (
                    selector_actionable(self._page, uncal_cand.selector, frame_chain=fc_chain)
                    if require_actionable
                    else True
                )
                uncal_best_raw = (
                    (
                        uncal_best.raw_confidence
                        if uncal_best.raw_confidence is not None
                        else uncal_best.confidence
                    )
                    if uncal_best is not None
                    else -1.0
                )
                if uncal_best is None or raw_conf > uncal_best_raw:
                    uncal_best, uncal_best_actionable = uncal_cand, actionable
                elif raw_conf == uncal_best_raw and actionable and not uncal_best_actionable:
                    uncal_best, uncal_best_actionable = uncal_cand, True
                downstream_has_calibrated = self._downstream_has_calibrated(
                    strategy_order[idx + 1 :],
                    context,
                    use_knowledge=use_knowledge,
                    emb_ver=emb_ver,
                )
                if (
                    best is None
                    and not downstream_has_calibrated
                    and uncal_best is uncal_cand
                    and (uncal_best_actionable or not require_actionable)
                    and raw_conf >= self._settings.healing.early_accept_for(name)
                ):
                    logger.info(
                        "未校准策略 %s 原始分 %.3f 达早接受门槛且下游无已校准桶，允许早接受短路：%s",
                        name,
                        raw_conf,
                        uncal_best.selector,
                    )
                    return uncal_best, rejected

        if cal_enabled and best is None and uncal_best is not None:
            logger.info(
                "已校准主通道无合格候选，回退未校准降级通道（strategy=%s, raw=%.3f, capped=%.3f）",
                uncal_best.strategy,
                uncal_best.raw_confidence
                if uncal_best.raw_confidence is not None
                else uncal_best.confidence,
                uncal_best.confidence,
            )
            best, best_actionable = uncal_best, uncal_best_actionable

        if require_actionable and best is not None and not best_actionable:
            logger.info(
                "最优候选当前不可交互（动作=%s），仍采纳并交 Playwright 自动等待：%s",
                action,
                best.selector,
            )
        return best, rejected

    def _runnable_cal_keys(
        self,
        strategy_name: str,
        context: HealingContext,
        *,
        use_knowledge: bool,
    ) -> tuple[str, ...]:
        """返回策略在当前运行上下文中实际可执行的校准子键（跳过缺客户端/缺向量/禁用子段）。"""
        strategy_cls = self._strategy_registry.get(strategy_name)
        if strategy_cls is None:
            return ()
        if isinstance(strategy_cls, type) and issubclass(strategy_cls, VisualStrategy):
            if (
                self._vision_client is None
                or not context.description
                or not context.scene.screenshot
            ):
                return ()
            return (KEY_VISUAL,)
        if isinstance(strategy_cls, type) and issubclass(strategy_cls, SemanticStrategy):
            keys: list[str] = []
            if (
                use_knowledge
                and self._knowledge is not None
                and self._embedding is not None
                and context.element_context is not None
                and not context.element_context.is_empty
            ):
                keys.append(KEY_SEMANTIC_L3)
            if (
                self._settings.healing.zero_shot_semantic.enabled
                and self._embedding is not None
                and getattr(self._embedding, "is_semantic", False)
                and bool((context.description or "").strip())
            ):
                keys.append(KEY_SEMANTIC_L25)
            if self._llm_client is not None and bool(context.description):
                keys.append(KEY_SEMANTIC_LLM)
            return tuple(keys)
        return STRATEGY_TO_CAL_KEYS.get(strategy_name, (strategy_name,))

    def _downstream_has_calibrated(
        self,
        remaining_strategies: Sequence[str],
        context: HealingContext,
        *,
        use_knowledge: bool,
        emb_ver: str,
    ) -> bool:
        """判定下游**实际可运行**的策略子段是否持有有效已校准桶，避免不可运行策略抑制上游早接受。"""
        cal_cfg = self._settings.healing.calibration
        for nxt in remaining_strategies:
            for key in self._runnable_cal_keys(nxt, context, use_knowledge=use_knowledge):
                if is_bucket_calibrated(key, cal_cfg, embedding_version=emb_ver):
                    return True
        return False

    def _build_strategy(self, strategy_cls, context: HealingContext, *, use_knowledge: bool = True):
        """实例化策略；语义/视觉策略透传（计数代理包裹的）LLM/VLM client。

        语义策略在 use_knowledge=True 且非 dry_run 时注入 knowledge/embedding 执行 L3 向量检索。
        L3 阈值由 `settings.knowledge.semantic` 注入（可按被测系统标定，不必发版）。
        client 包一层计数代理，真实 LLM/VLM 调用计入 reporter.stats。
        """
        fc_chain = getattr(context, "frame_chain", ())
        live_validator = (
            (lambda sel: selector_exists(self._page, sel, frame_chain=fc_chain))
            if self._page is not None
            else None
        )
        if isinstance(strategy_cls, type) and issubclass(strategy_cls, HeuristicStrategy):
            try:
                return strategy_cls(
                    excluded_selectors=context.excluded_selectors,
                    selector_validator=live_validator,
                )
            except TypeError:
                return strategy_cls(excluded_selectors=context.excluded_selectors)
        if isinstance(strategy_cls, type) and issubclass(strategy_cls, SemanticStrategy):
            # use_knowledge=False 时同步跳过 L3；dry_run=True 下 L3 仍可只读提案（零 bump_hit、
            # 零 _reuse_refs、零 review_writer 落盘，由 PersistenceHandler 截断为 root_cause="dry_run"）。
            allow_l3 = use_knowledge and self._embedding is not None
            return strategy_cls(
                client=self._counting_client(self._llm_client, "llm_calls"),
                knowledge=self._knowledge if allow_l3 else None,
                embedding=self._embedding,
                page_fingerprint=context.page_fingerprint,
                element_context=context.element_context,
                review_writer=None if self._settings.healing.dry_run else self._review_writer,
                page=self._page,  # 兼容既有调用点
                shrink_self_reported=self._settings.healing.shrink_self_reported,  # 自报置信度收缩
                thresholds=L3Thresholds.from_config(self._settings.knowledge.semantic),  # 阈值外置
                zero_shot_cfg=self._settings.healing.zero_shot_semantic,  # L2.5 零样本配置
                excluded_selectors=context.excluded_selectors,  # 跨轮去重
                selector_validator=lambda sel: selector_exists(
                    self._page, sel, frame_chain=fc_chain
                ),  # 显式唯一性校验注入（含帧链）
            )
        if isinstance(strategy_cls, type) and issubclass(strategy_cls, VisualStrategy):
            return strategy_cls(
                client=self._counting_client(self._vision_client, "vlm_calls"),
                excluded_selectors=context.excluded_selectors,
                selector_validator=live_validator,
            )
        try:
            return strategy_cls(excluded_selectors=context.excluded_selectors)
        except TypeError:
            return strategy_cls()

    def _review_writer(self, **kwargs) -> None:
        """L3 人审清单写出（收敛出口）：策略不直连 reporting，由编排侧统一落盘。best-effort。"""
        try:
            from selfheal.reporting.fix_proposals import append_review_proposal

            append_review_proposal(**kwargs)
        except Exception:  # noqa: BLE001 - 人审清单写出失败不阻塞流水线
            logger.warning("L3 人审清单写出失败", exc_info=True)

    def _counting_client(self, client, key: str):
        """计数代理（委托模块级 counting_proxy，与 orchestrator 共享同一实现）。"""
        return counting_proxy(client, key, self._reporter.stats)

    def _bump_diag_count(self) -> None:
        """验证计数器：记录 LLM 诊断触发次数（事后核对触发频率与降频效果）。"""
        stats = self._reporter.stats
        stats["llm_diagnoses"] = stats.get("llm_diagnoses", 0) + 1

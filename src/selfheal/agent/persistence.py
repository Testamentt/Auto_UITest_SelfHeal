# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""持久化处理器 —— 专职「阈值路由 → 知识沉淀 → 审计报告」。

暂存语义：run() 成功修复先 stage 暂存，引擎层重试成功后 commit_pending 才真正落库，
未验证（重试失败）的修复不得进入知识库，防后续 L1/L3 复用到"没生效"的修复。
"""

from __future__ import annotations

import logging
import re
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from selfheal.agent.confidence import VECTOR_CALIBRATION_KEYS
from selfheal.agent.context import (
    FixProposal,
    HealingContext,
    HealOutcome,
    _supports_kwarg,
    selector_exists,
)
from selfheal.agent.diagnose import Diagnoser
from selfheal.collect.collector import (
    ElementClip,
    Scene,
    capture_element_clip,
    resolve_real_frame,
)
from selfheal.config import Settings, should_write_negative_feedback
from selfheal.contracts import FailureContext, format_frame_chain
from selfheal.dom import ElementContext, compute_repair_key
from selfheal.knowledge.base import KnowledgeBackend
from selfheal.knowledge.schema import CaseRef, RepairCase
from selfheal.llm.embedding import comparable_embedding
from selfheal.reporting.evidence import SavedEvidence, persist_evidence
from selfheal.reporting.hooks import HealingRecord, HealingReporter

logger = logging.getLogger(__name__)

# 情况 C 保守负反馈接受的 4 类定位故障及其规则诊断置信映射（>= 0.7 才允许递增 fail_count）
_LOCATOR_FAILURE_CAUSES = frozenset({"not_found", "covered", "not_visible", "not_interactive"})
_RULE_DIAG_CONFIDENCE: dict[str, float] = {
    "not_found": 0.85,
    "covered": 0.85,
    "not_visible": 0.85,
    "not_interactive": 0.85,
}
_MIN_LOCATOR_DIAG_CONF = 0.7


@dataclass(frozen=True)
class ReuseFeedbackResult:
    """一次复用失败负反馈裁决的结构化结果（便于审计日志与单测断言）。"""

    recorded: bool
    reason: str
    source: str
    fail_count: int | None = None
    verified_revoked: bool = False


@dataclass(frozen=True)
class _ReuseEntry:
    """挂起中的知识复用引用（独立于 _pending，不污染 attempt_id）。

    L1/legacy 复用的证据落盘、bump_hit 与审计记录同样延迟至 confirm_reuse_success()，
    重试失败进入 handle_reuse_failure() 时直接释放内存，杜绝虚假 success=True 记录与孤儿 WebP。
    """

    ref: CaseRef
    source: str
    element_context: ElementContext | None
    network_error_cursor: int
    bump_repair_key: str | None = None
    pending_l1_context: HealingContext | None = None
    pending_l1_outcome: HealOutcome | None = None
    pending_l1_after_clip: ElementClip | None = None


_STRICT_MODE_MULTI_RE = re.compile(r"resolved to (?:[2-9]|[1-9]\d+) elements")


def _is_strict_mode_failure(failure: FailureContext | None) -> bool:
    msg = (failure.message or "").lower() if failure is not None else ""
    return "strict mode violation" in msg or bool(_STRICT_MODE_MULTI_RE.search(msg))


def _comparable_embedding(embedding, text: str) -> bytes | None:
    """把文本向量化为「可比较」的 bytes；不可比较 → None（委托 embedding.comparable_embedding）。"""
    return comparable_embedding(embedding, text, log=logger)


def _same_case_identity(
    context: HealingContext,
    outcome: HealOutcome,
    reused_case: CaseRef | None,
) -> bool:
    """判定本次修复与 L3 复用的知识库条目是否指向同一 4 元组唯一键。"""
    if reused_case is None:
        return False
    return (
        context.original_selector,
        outcome.new_selector or "",
        context.dom_fingerprint or None,
        getattr(context, "frame_chain_key", "") or "",
    ) == (
        reused_case.original_selector,
        reused_case.new_selector,
        reused_case.dom_fingerprint or None,
        reused_case.frame_chain or "",
    )


class PersistenceHandler:
    """专职持久化与审计（阈值路由 / dry-run 建议 / 暂存 → 验证后 commit / 写库 + 记录）。

    暂存与幂等窗口的边界：
    - 暂存超上限被淘汰、以及被显式丢弃（如二次自愈改修叶子）时记 warning，不再静默丢修复；
    - `_committed` 有界（防长会话无界增长），幂等语义只对最近 N 次提交负责；
    - `discard_pending()`：二次自愈会替换 `_last_heal_outcome`，被替换的那条暂存必须显式丢弃，
      否则它会一直挂在 `_pending` 里等一个永不到来的 commit。
    """

    _PENDING_LIMIT = 64  # 暂存上限，防引擎失败不 commit 时膨胀
    _COMMITTED_LIMIT = 256  # 已提交 id 记忆上限（幂等窗口）
    _REUSE_LIMIT = 64  # 挂起复用引用上限（覆盖 L1/legacy 与 L3）

    def __init__(
        self,
        settings: Settings,
        knowledge: KnowledgeBackend,
        reporter: HealingReporter,
        embedding,
        page,
        *,
        network_error_cursor_provider: Callable[[], int] | None = None,
        network_errors_since_provider: Callable[[int], list[dict]] | None = None,
        dom_provider: Callable[[], str | None] | None = None,
        url_provider: Callable[[], str] | None = None,
        after_clip_provider: Callable[[str], ElementClip | None] | None = None,
        rule_diagnoser: Diagnoser | None = None,
    ):
        self._settings = settings
        self._knowledge = knowledge
        self._reporter = reporter
        self._embedding = embedding
        self._page = page
        self._network_error_cursor = network_error_cursor_provider or (lambda: 0)
        self._network_errors_since = network_errors_since_provider or (lambda _cursor: [])
        self._dom_provider = dom_provider
        self._url_provider = url_provider
        self._after_clip_provider = after_clip_provider
        self._rule_diagnoser = rule_diagnoser or Diagnoser()
        # 成功修复先暂存，引擎层重试成功后 commit_pending（幂等防重复提交）
        self._pending: dict[str, tuple] = {}
        self._committed: OrderedDict[str, None] = OrderedDict()
        self._attempt_counter = 0
        # 独立复用追踪通道（L1/legacy 不进 _pending、attempt_id 保持 None）
        self._reuse_refs: OrderedDict[str, _ReuseEntry] = OrderedDict()
        self._reuse_counter = 0

    def _capture_live_dom(self, frame_chain: str = "") -> str | None:
        fc = format_frame_chain(frame_chain)
        if self._dom_provider is not None:
            if fc:
                try:
                    return self._dom_provider(frame_chain=fc)
                except TypeError:
                    return self._dom_provider()
            return self._dom_provider()
        if self._page is None:
            return None
        target = self._page
        if fc:
            _, real_frame = resolve_real_frame(self._page, fc)
            if real_frame is None:
                return None
            target = real_frame
        content = getattr(target, "content", None)
        if not callable(content):
            return None
        try:
            return content()
        except Exception:  # noqa: BLE001 - 实时 DOM 不可用视为上下文不完整（保守豁免）
            return None

    def _capture_live_url(self) -> str:
        if self._url_provider is not None:
            return self._url_provider()
        if self._page is None:
            return ""
        try:
            return str(getattr(self._page, "url", "") or "")
        except Exception:  # noqa: BLE001
            return ""

    def _capture_after_clip(
        self, selector: str | None, *, frame_chain: str = ""
    ) -> ElementClip | None:
        """在新定位器唯一命中后、重试动作执行前采集纯内存局部图（不落盘，不碰 DOM，支持跨 iframe）。"""
        if not selector or not self._settings.browser.evidence_screenshots:
            return None
        fc = format_frame_chain(frame_chain)
        try:
            if self._after_clip_provider is not None:
                if fc:
                    try:
                        return self._after_clip_provider(selector, frame_chain=fc)
                    except TypeError:
                        return self._after_clip_provider(selector)
                return self._after_clip_provider(selector)
            if self._page is None:
                return None
            return capture_element_clip(
                self._page,
                selector,
                frame_chain=fc,
                mask_selectors=self._settings.browser.screenshot_mask_selectors,
            )
        except Exception:  # noqa: BLE001 - 取证采集失败绝不阻塞自愈主流程
            logger.debug("动作前 After 局部取证采集失败（忽略）", exc_info=True)
            return None

    def _persist_evidence(
        self,
        before_bytes: bytes | None,
        after_clip: ElementClip | None,
        trace_path: str | None,
    ) -> SavedEvidence:
        """压缩落盘 Before/After 视觉取证图并归一化 trace_path（best-effort）。"""
        try:
            return persist_evidence(
                before_bytes=before_bytes,
                after_clip=after_clip,
                trace_path=trace_path,
                evidence_dir=self._settings.browser.evidence_dir,
                enabled=self._settings.browser.evidence_screenshots,
            )
        except Exception:  # noqa: BLE001 - 取证落盘失败不阻塞自愈与审计
            logger.warning("视觉取证落盘失败（忽略）", exc_info=True)
            return SavedEvidence(trace_path=trace_path)

    def persist_escalation_evidence(
        self, before_bytes: bytes | None, trace_path: str | None
    ) -> SavedEvidence:
        """供轮次耗尽升级人工路径落盘失败瞬间 Before 图与 trace 路径（无 After 图）。"""
        return self._persist_evidence(before_bytes, None, trace_path)

    def _register_reuse(
        self,
        context: HealingContext,
        case_ref: CaseRef,
        source: str,
        *,
        bump_repair_key: str | None = None,
        pending_l1_context: HealingContext | None = None,
        pending_l1_outcome: HealOutcome | None = None,
        pending_l1_after_clip: ElementClip | None = None,
    ) -> str:
        """登记一次挂起的知识复用（L1/legacy 或 L3），记录重试窗口起始网络错误游标。"""
        self._reuse_counter += 1
        reuse_id = f"reuse-{self._reuse_counter}"
        try:
            cursor = int(self._network_error_cursor())
        except Exception:  # noqa: BLE001
            cursor = 0
        self._reuse_refs[reuse_id] = _ReuseEntry(
            ref=case_ref,
            source=source,
            element_context=context.element_context,
            network_error_cursor=cursor,
            bump_repair_key=bump_repair_key,
            pending_l1_context=pending_l1_context,
            pending_l1_outcome=pending_l1_outcome,
            pending_l1_after_clip=pending_l1_after_clip,
        )
        while len(self._reuse_refs) > self._REUSE_LIMIT:
            evicted_id, evicted_entry = self._reuse_refs.popitem(last=False)
            logger.warning(
                "复用追踪队列超过上限 %d，已淘汰最旧记录（reuse_id=%s, source=%s, selector=%s）",
                self._REUSE_LIMIT,
                evicted_id,
                evicted_entry.source,
                evicted_entry.ref.new_selector,
            )
        return reuse_id

    def _embedding_version_for(self, cal_key: str | None) -> str | None:
        if cal_key in VECTOR_CALIBRATION_KEYS and self._embedding is not None:
            ver = getattr(self._embedding, "embedding_version", None)
            return str(ver) if ver else None
        return None

    def resolve(self, context: HealingContext, proposal: FixProposal) -> HealOutcome:
        """阈值路由：知识复用 / dry-run 建议 / 成功暂存 / 失败（含人审建议）。"""
        locator_kind = context.locator_spec.kind if context.locator_spec is not None else "css"
        if proposal.cached_outcome is not None:
            proposal.cached_outcome.locator_kind = locator_kind
            if proposal.cached_outcome.raw_confidence is None:
                proposal.cached_outcome.raw_confidence = proposal.cached_outcome.confidence
            # 动作前纯内存采集目标局部预览（零写盘）；有 reuse_id 通道时延迟至重试验证成功后
            # 在 confirm_reuse_success() 统一 bump_hit + 落盘证据 + _record()（防失败写假成功与孤儿图）。
            after_clip = self._capture_after_clip(
                proposal.cached_outcome.new_selector,
                frame_chain=getattr(context, "frame_chain_key", ""),
            )
            if (
                not self._settings.healing.dry_run
                and isinstance(proposal.reused_case, CaseRef)
                and proposal.reused_source
            ):
                bump_key = (
                    proposal.reused_case.repair_key if proposal.reused_source == "l1" else None
                )
                proposal.cached_outcome.reuse_id = self._register_reuse(
                    context,
                    proposal.reused_case,
                    proposal.reused_source,
                    bump_repair_key=bump_key,
                    pending_l1_context=context,
                    pending_l1_outcome=proposal.cached_outcome,
                    pending_l1_after_clip=after_clip,
                )
                return proposal.cached_outcome
            # 无 reuse_case（兼容直接构造 FixProposal(cached_outcome=...) 的单测调用）
            evidence = self._persist_evidence(
                context.scene.screenshot, after_clip, context.scene.trace_path
            )
            self._record(
                context.original_selector,
                proposal.cached_outcome,
                context=context,
                evidence=evidence,
            )
            return proposal.cached_outcome
        # 采纳门槛双口径：已校准候选按全局 prob_threshold，未校准候选按 raw_confidence 核验原始分门槛（防封顶错杀）
        cal_cfg = self._settings.healing.calibration
        raw_score = (
            proposal.best.raw_confidence
            if proposal.best is not None
            and getattr(proposal.best, "raw_confidence", None) is not None
            else (proposal.best.confidence if proposal.best is not None else 0.0)
        )
        if (
            proposal.best is not None
            and cal_cfg.enabled
            and getattr(proposal.best, "is_calibrated", False)
        ):
            meets_threshold = proposal.best.confidence >= cal_cfg.prob_threshold
        elif proposal.best is not None:
            meets_threshold = raw_score >= self._settings.healing.accept_threshold(
                proposal.best.strategy
            )
        else:
            meets_threshold = False
        if proposal.best is not None and meets_threshold:
            cal_key = proposal.best.calibration_key or proposal.best.strategy
            emb_ver = self._embedding_version_for(cal_key)
            if self._settings.healing.dry_run:
                # dry-run：只生成修复建议、不实际应用（不持久化、不换定位器重试、不登记 _reuse_refs）
                self._emit_proposal(context, proposal.best, proposal.root_cause)
                after_clip = self._capture_after_clip(
                    proposal.best.selector, frame_chain=getattr(context, "frame_chain_key", "")
                )
                evidence = self._persist_evidence(
                    context.scene.screenshot, after_clip, context.scene.trace_path
                )
                self._record_dry_run(
                    context,
                    proposal.best,
                    evidence=evidence,
                    raw_confidence=raw_score,
                    embedding_version=emb_ver,
                )
                return HealOutcome(
                    success=False,
                    confidence=proposal.best.confidence,
                    strategy=proposal.best.strategy,
                    root_cause="dry_run",
                    proposed_selector=proposal.best.selector,
                    locator_kind=locator_kind,
                    calibration_key=cal_key,
                    raw_confidence=raw_score,
                    embedding_version=emb_ver,
                )
            outcome = HealOutcome(
                success=True,
                new_selector=proposal.best.selector,
                confidence=proposal.best.confidence,
                strategy=proposal.best.strategy,
                root_cause=proposal.root_cause,
                locator_kind=locator_kind,
                calibration_key=cal_key,
                raw_confidence=raw_score,
                embedding_version=emb_ver,
            )
            reused_case = (
                proposal.reused_case if isinstance(proposal.reused_case, CaseRef) else None
            )
            self.stage(context, outcome, reused_case=reused_case)  # 暂存，验证后由引擎 commit
            if reused_case is not None and proposal.reused_source:
                outcome.reuse_id = self._register_reuse(
                    context,
                    reused_case,
                    proposal.reused_source,
                    bump_repair_key=reused_case.repair_key,
                )
            return outcome
        # 策略链失败：候选不达标 / 定位器不可用 → 写人审建议（fix-proposals）
        rejected = (
            proposal.best
            if proposal.best is not None and not meets_threshold
            else proposal.rejected
        )
        if rejected is not None:
            self._emit_proposal(context, rejected, proposal.root_cause)
        return HealOutcome(success=False, root_cause=proposal.root_cause, locator_kind=locator_kind)

    def confirm_reuse_success(self, reuse_id: str | None) -> RepairCase | None:
        """复用重试成功：消费 reuse_id（幂等），正向衰减 fail_count、递增热度并落盘 L1 证据与审计。"""
        if not reuse_id:
            return None
        entry = self._reuse_refs.pop(reuse_id, None)
        if entry is None:
            return None
        if entry.bump_repair_key:
            bump = getattr(self._knowledge, "bump_hit", None)
            if callable(bump):
                try:
                    bump(entry.bump_repair_key)
                except Exception:  # noqa: BLE001 - 热度计数失败不阻塞已成功动作
                    logger.warning("复用成功热度递增失败（reuse_id=%s）", reuse_id, exc_info=True)
        if entry.pending_l1_outcome is not None and entry.pending_l1_context is not None:
            evidence = self._persist_evidence(
                entry.pending_l1_context.scene.screenshot,
                entry.pending_l1_after_clip,
                entry.pending_l1_context.scene.trace_path,
            )
            self._record(
                entry.pending_l1_context.original_selector,
                entry.pending_l1_outcome,
                context=entry.pending_l1_context,
                evidence=evidence,
            )
        record_ok = getattr(self._knowledge, "record_reuse_success", None)
        if not callable(record_ok):
            return None
        try:
            return record_ok(entry.ref)
        except Exception:  # noqa: BLE001 - 正向恢复失败不阻断已成功动作
            logger.warning("复用成功正向衰减写回失败（reuse_id=%s）", reuse_id, exc_info=True)
            return None

    def handle_reuse_failure(
        self,
        reuse_id: str | None,
        failure: FailureContext | None = None,
    ) -> ReuseFeedbackResult:
        """L1/legacy 与 L3 统一保守负反馈裁决（4 重门控全部满足才递增 fail_count，宁漏勿错）。

        关键不变量：绝不读取首轮旧 `context.scene` 或首轮原定位器的诊断结论，所有判定均基于
        重试窗口独立网络错误流 + 当前实时页面/DOM + 针对 `ref.new_selector` 的新鲜实时诊断。
        """
        if not reuse_id:
            return ReuseFeedbackResult(False, "unknown_reuse_id", "")
        entry = self._reuse_refs.pop(reuse_id, None)
        if entry is None:
            return ReuseFeedbackResult(False, "unknown_reuse_id", "")

        # 门控 1：环境回写开关（不稳定 CI 可置 false，防止 flaky 污染共享知识库）
        if not should_write_negative_feedback(self._settings.knowledge):
            logger.debug(
                "跳过复用负反馈（配置关闭 write_negative_feedback，source=%s）", entry.source
            )
            return ReuseFeedbackResult(False, "disabled_by_config", entry.source)

        # 门控 2：重试现场上下文完整（需有非空元素上下文与当前实时 DOM；跨 iframe 须采集目标帧 DOM）
        fc = format_frame_chain(entry.ref.frame_chain)
        live_dom = self._capture_live_dom(frame_chain=fc)
        if (
            entry.element_context is None
            or entry.element_context.is_empty
            or not (live_dom and live_dom.strip())
        ):
            logger.debug("跳过复用负反馈（现场上下文不完整，source=%s）", entry.source)
            return ReuseFeedbackResult(False, "incomplete_context", entry.source)

        # 门控 3：重试窗口内无后端 5xx / 断连 / 请求失败（独立错误流，免疫普通请求滑窗挤压）
        try:
            retry_errors = self._network_errors_since(entry.network_error_cursor)
        except Exception:  # noqa: BLE001
            retry_errors = []
        if retry_errors:
            logger.info(
                "跳过复用负反馈（重试窗口存在 %d 条网络故障，source=%s）",
                len(retry_errors),
                entry.source,
            )
            return ReuseFeedbackResult(False, "network_error_present", entry.source)

        # 门控 4：针对复用定位器 ref.new_selector 的新鲜定位类故障判定（A/B/C 三选一，带帧链）
        pass_reason: str | None = None
        live_selector_confirmed_unique = False
        if _is_strict_mode_failure(failure):
            pass_reason = "locator_strict_mode"
        elif self._page is not None:
            if not selector_exists(self._page, entry.ref.new_selector, frame_chain=fc):
                pass_reason = "selector_not_unique"
            else:
                live_selector_confirmed_unique = True
        if pass_reason is None:
            live_url = self._capture_live_url()
            fresh_scene = Scene(url=live_url, dom_snapshot=live_dom, frame_chain=fc)
            diag = self._rule_diagnoser.diagnose(fresh_scene, entry.ref.new_selector, failure)
            # 若活体 page 已确认元素唯一存在（含穿透 open Shadow DOM），静态轻 DOM 检索不到
            # 产出的 not_found 必为假阳性（如 Shadow DOM 元素不在 page.content() 内），必须忽略。
            if live_selector_confirmed_unique and diag == "not_found":
                diag = "unknown"
            diag_conf = _RULE_DIAG_CONFIDENCE.get(diag, 0.0)
            if diag in _LOCATOR_FAILURE_CAUSES and diag_conf >= _MIN_LOCATOR_DIAG_CONF:
                pass_reason = "fresh_locator_diagnosis"

        if pass_reason is None:
            logger.debug(
                "跳过复用负反馈（非明确定位故障，source=%s selector=%s）",
                entry.source,
                entry.ref.new_selector,
            )
            return ReuseFeedbackResult(False, "ambiguous_or_non_locator_failure", entry.source)

        record_fail = getattr(self._knowledge, "record_reuse_failure", None)
        if not callable(record_fail):
            return ReuseFeedbackResult(False, "backend_unsupported", entry.source)
        try:
            updated = record_fail(entry.ref)
        except Exception:  # noqa: BLE001 - 负反馈落库失败不掩盖原始业务异常
            logger.warning("复用负反馈写回失败（source=%s）", entry.source, exc_info=True)
            return ReuseFeedbackResult(False, "write_error", entry.source)
        if updated is None:
            return ReuseFeedbackResult(False, "case_not_found", entry.source)
        revoked = bool(updated.fail_count >= 2 and not updated.is_verified)
        logger.info(
            "已记录复用负反馈（source=%s reason=%s selector=%s fail_count=%d verified_revoked=%s）",
            entry.source,
            pass_reason,
            entry.ref.new_selector,
            updated.fail_count,
            revoked,
        )
        return ReuseFeedbackResult(
            recorded=True,
            reason=pass_reason,
            source=entry.source,
            fail_count=updated.fail_count,
            verified_revoked=revoked,
        )

    def stage(
        self,
        context: HealingContext,
        outcome: HealOutcome,
        reused_case: CaseRef | None = None,
    ) -> None:
        """暂存待验证的修复：动作前内存采集 After 局部图，设置 attempt_id 并入 pending（零写盘）。"""
        self._attempt_counter += 1
        outcome.attempt_id = f"heal-{self._attempt_counter}"
        after_clip = self._capture_after_clip(
            outcome.new_selector, frame_chain=getattr(context, "frame_chain_key", "")
        )
        if reused_case is not None:
            self._pending[outcome.attempt_id] = (outcome, context, after_clip, reused_case)
        else:
            self._pending[outcome.attempt_id] = (outcome, context, after_clip)
        if len(self._pending) > self._PENDING_LIMIT:
            # 上限防膨胀（引擎失败不 commit 时丢弃最旧暂存）——丢弃要可见，不能静默
            dropped, *_ = self._pending.pop(next(iter(self._pending)))
            logger.warning(
                "自愈暂存超过上限 %d，已丢弃最旧暂存（attempt_id=%s，该修复不会沉淀）",
                self._PENDING_LIMIT,
                getattr(dropped, "attempt_id", "?"),
            )

    def discard_pending(self, attempt_id: str | None) -> None:
        """显式丢弃一条暂存：二次自愈替换 `_last_heal_outcome` 或重试失败时释放内存态暂存图。

        被替换的暂存永远不会收到 commit；留在 `_pending` 里只会占额度并掩盖"这次修复没沉淀"。
        """
        if not attempt_id:
            return
        if self._pending.pop(attempt_id, None) is not None:
            logger.warning("自愈暂存被显式丢弃（attempt_id=%s，改用后续修复尝试）", attempt_id)

    def commit_pending(self, attempt_id: str) -> None:
        """验证成功后沉淀知识 + 落盘视觉取证 + 审计。按 attempt_id 幂等：已提交/未知 id → no-op。"""
        if attempt_id in self._committed:
            return
        payload = self._pending.get(attempt_id)
        if payload is None:
            return
        reused_case: CaseRef | None = None
        if len(payload) == 4:
            outcome, context, after_clip, reused_case = payload
        elif len(payload) == 3:
            outcome, context, after_clip = payload
        else:
            outcome, context = payload
            after_clip = None
        persist_kwargs: dict[str, Any] = {}
        if after_clip is not None:
            persist_kwargs["after_clip"] = after_clip
        if reused_case is not None:
            persist_kwargs["reused_case"] = reused_case
        if persist_kwargs:
            self._persist(context, outcome, **persist_kwargs)  # 内部不抛异常（失败记日志）
        else:
            self._persist(context, outcome)  # 无附加参数时保持 2 参数调用兼容外部替身
        self._committed[attempt_id] = None
        # 幂等窗口有界，防长会话/长跑用例无界增长（只影响极旧的重复提交判定）
        while len(self._committed) > self._COMMITTED_LIMIT:
            self._committed.popitem(last=False)
        self._pending.pop(attempt_id, None)

    def _persist(
        self,
        context: HealingContext,
        outcome: HealOutcome,
        *,
        after_clip: ElementClip | None = None,
        reused_case: CaseRef | None = None,
    ) -> None:
        """修复成功后：写入知识库（供后续命中复用）+ 落盘取证 + 可选人审建议 + 审计。"""
        # 沉淀失败不影响已成功的自愈结果；但不能静默吞错，记 warning。
        fc_key = getattr(context, "frame_chain_key", "")
        fc_chain = getattr(context, "frame_chain", ())
        verified = not selector_exists(
            self._page,
            context.original_selector,
            spec=context.locator_spec,
            frame_chain=fc_chain,
        )
        evidence = self._persist_evidence(
            context.scene.screenshot, after_clip, context.scene.trace_path
        )
        try:
            locator_kind = (
                context.locator_spec.kind
                if context.locator_spec is not None
                else outcome.locator_kind
            )
            if _same_case_identity(context, outcome, reused_case):
                # L3 复用命中同一 4 元组记录：跳过 add_repair() 防止覆写 repair_key 与清零 fail_count，
                # 交由 confirm_reuse_success() 完成 bump_hit 与 -1 渐进衰减恢复。
                logger.debug(
                    "L3 复用命中同一知识库记录（selector=%s -> %s），跳过 add_repair 避免覆写状态",
                    context.original_selector,
                    outcome.new_selector,
                )
            else:
                repair_key: str | None = None
                embedding: bytes | None = None
                embedding_version: str | None = None
                element_context = context.element_context
                if element_context is not None and not element_context.is_empty:
                    # L1 键写入不依赖 embedding；仅当有结构上下文（tag_path）时写键，
                    # 静态上下文（tag_path 为空）不产生键，防同页碰撞（与查询侧门控对称）。
                    if element_context.tag_path:
                        repair_key = compute_repair_key(
                            context.page_fingerprint,
                            element_context.tag_path,
                            frame_chain=fc_key,
                        )
                    if self._embedding is not None:
                        # 文本为空 / 向量不可比较 → 不写 embedding（embedding=None +
                        # embedding_version=None），避免零长/全零 BLOB 进库污染 L3 分桶。
                        # **只用元素自身的语义字段**（semantic_text）：把兄弟文本/标签路径写进向量
                        # 会让同页不同元素的余弦相似度逼近 1.0，L3 必然误命中（见 ElementContext）。
                        embedding = _comparable_embedding(
                            self._embedding, element_context.semantic_text
                        )
                        if embedding is None:
                            logger.debug(
                                "跳过 embedding 写入：查询文本为空或向量不可比较（repair_key=%s）",
                                repair_key,
                            )
                        else:
                            embedding_version = self._embedding.embedding_version
                stored_conf = (
                    outcome.raw_confidence
                    if outcome.raw_confidence is not None
                    else outcome.confidence
                )
                self._knowledge.add_repair(
                    RepairCase(
                        original_selector=context.original_selector,
                        new_selector=outcome.new_selector or "",
                        strategy=outcome.strategy or "",
                        confidence=stored_conf,
                        page_url=context.scene.url,
                        dom_fingerprint=context.dom_fingerprint,
                        page_fingerprint=context.page_fingerprint,
                        repair_key=repair_key,
                        # 元素自身的语义字段：L3 采纳前的身份护栏据此判断"是不是同一个控件"
                        semantic_text=(element_context.semantic_text if element_context else None)
                        or None,
                        embedding=embedding,
                        embedding_version=embedding_version,
                        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        locator_kind=locator_kind,
                        frame_chain=fc_key,
                    )
                )
            # 修复写回代码的人审清单——生成「原→新」PR 化建议（不自动改库），供人确认后合入；
            # 显式从 context.locator_spec 透传定位规格，不写图片路径且严禁写 trace_path。
            if self._settings.healing.fix_proposals:
                try:
                    from selfheal.reporting.fix_proposals import write_fix_proposal

                    proposal_kwargs: dict[str, Any] = {
                        "original_selector": context.original_selector,
                        "new_selector": outcome.new_selector or "",
                        "strategy": outcome.strategy or "",
                        "confidence": outcome.confidence,
                        "page_url": context.scene.url,
                        "root_cause": outcome.root_cause,
                        "verified": verified,
                        "defined_at": context.defined_at,
                        "invoked_at": context.invoked_at,
                        "test_nodeid": context.test_nodeid,
                        "locator_kind": locator_kind,
                        "locator_spec": context.locator_spec,
                        "calibration_key": outcome.calibration_key,
                    }
                    if _supports_kwarg(write_fix_proposal, "frame_chain"):
                        proposal_kwargs["frame_chain"] = fc_key
                    write_fix_proposal(**proposal_kwargs)
                except Exception:  # noqa: BLE001 - 建议写出失败不影响已成功的自愈
                    logger.warning("修复建议写出失败", exc_info=True)
        except Exception:  # noqa: BLE001 - 沉淀失败不影响已成功的自愈
            logger.warning("知识沉淀失败（自愈本身已成功）", exc_info=True)
        self._record(
            context.original_selector,
            outcome,
            context=context,
            evidence=evidence,
            verified=verified,
        )

    def _record(
        self,
        original_selector: str,
        outcome: HealOutcome,
        *,
        context: HealingContext | None = None,
        evidence: SavedEvidence | None = None,
        verified: bool | None = None,
    ) -> None:
        """记录一次成功自愈（含知识复用），供审计与指标统计。审计失败不影响主流程。"""
        try:
            # 真自愈 vs flaky——修复后原定位器**仍不可用**（不存在 / 多命中）→ 真修复（verified=True）；
            # 原定位器已恢复可用 → 失败是瞬时的（flaky，verified=False），勿把偶发绿计为修复成功。
            # 口径用"唯一命中"：多命中的旧定位器重试同样会 strict-mode 失败（结构性不可用）；
            # 可见 / enabled 属瞬态（如提交后按钮置灰），不计入真修复判定。
            spec = context.locator_spec if context is not None else None
            fc_chain = getattr(context, "frame_chain", ()) if context is not None else ()
            fc_key = getattr(context, "frame_chain_key", "") if context is not None else ""
            is_verified = (
                verified
                if verified is not None
                else not selector_exists(
                    self._page, original_selector, spec=spec, frame_chain=fc_chain
                )
            )
            locator_kind = spec.kind if spec is not None else outcome.locator_kind
            raw_conf = (
                outcome.raw_confidence if outcome.raw_confidence is not None else outcome.confidence
            )
            emb_ver = (
                outcome.embedding_version
                if outcome.embedding_version is not None
                else self._embedding_version_for(outcome.calibration_key)
            )
            self._reporter.record(
                HealingRecord(
                    original_selector=original_selector,
                    new_selector=outcome.new_selector,
                    strategy=outcome.strategy,
                    confidence=outcome.confidence,
                    root_cause=outcome.root_cause,
                    success=True,
                    verified=is_verified,
                    round=outcome.round,
                    defined_at=context.defined_at if context is not None else None,
                    invoked_at=context.invoked_at if context is not None else None,
                    test_nodeid=context.test_nodeid if context is not None else None,
                    locator_kind=locator_kind,
                    calibration_key=outcome.calibration_key,
                    before_image=evidence.before_image if evidence is not None else None,
                    after_image=evidence.after_image if evidence is not None else None,
                    trace_path=evidence.trace_path if evidence is not None else None,
                    frame_chain=fc_key,
                    raw_confidence=raw_conf,
                    embedding_version=emb_ver,
                )
            )
        except Exception:  # noqa: BLE001 - 审计失败不影响已成功的自愈
            logger.warning("自愈审计记录失败", exc_info=True)

    def _record_dry_run(
        self,
        context: HealingContext,
        best: Any,
        *,
        evidence: SavedEvidence | None = None,
        raw_confidence: float | None = None,
        embedding_version: str | None = None,
    ) -> None:
        """dry_run 模式下写一条未执行的审计记录（不计成功、不标真自愈、不触发升级）。"""
        try:
            locator_kind = context.locator_spec.kind if context.locator_spec is not None else "css"
            cal_key = getattr(best, "calibration_key", None) or best.strategy
            self._reporter.record(
                HealingRecord(
                    original_selector=context.original_selector,
                    new_selector=None,
                    strategy=best.strategy,
                    confidence=best.confidence,
                    root_cause="dry_run",
                    success=False,
                    verified=False,
                    defined_at=context.defined_at,
                    invoked_at=context.invoked_at,
                    test_nodeid=context.test_nodeid,
                    locator_kind=locator_kind,
                    calibration_key=cal_key,
                    before_image=evidence.before_image if evidence is not None else None,
                    after_image=evidence.after_image if evidence is not None else None,
                    trace_path=evidence.trace_path if evidence is not None else None,
                    frame_chain=getattr(context, "frame_chain_key", ""),
                    raw_confidence=raw_confidence
                    if raw_confidence is not None
                    else getattr(best, "raw_confidence", best.confidence),
                    embedding_version=embedding_version
                    if embedding_version is not None
                    else self._embedding_version_for(cal_key),
                )
            )
        except Exception:  # noqa: BLE001 - 审计记录失败不阻塞建议生成
            logger.warning("dry_run 审计记录失败", exc_info=True)

    def _emit_proposal(self, context: HealingContext, best, root_cause: str | None) -> None:
        """把「原→新」建议写出（fix-proposals），供人审后手动采纳。best-effort。"""
        try:
            from selfheal.reporting.fix_proposals import write_fix_proposal

            locator_kind = context.locator_spec.kind if context.locator_spec is not None else "css"
            proposal_kwargs: dict[str, Any] = {
                "original_selector": context.original_selector,
                "new_selector": best.selector,
                "strategy": best.strategy,
                "confidence": best.confidence,
                "page_url": context.scene.url,
                "root_cause": root_cause,
                "verified": False,
                "defined_at": context.defined_at,
                "invoked_at": context.invoked_at,
                "test_nodeid": context.test_nodeid,
                "locator_kind": locator_kind,
                "locator_spec": context.locator_spec,
                "calibration_key": getattr(best, "calibration_key", None) or best.strategy,
            }
            if _supports_kwarg(write_fix_proposal, "frame_chain"):
                proposal_kwargs["frame_chain"] = getattr(context, "frame_chain_key", "")
            write_fix_proposal(**proposal_kwargs)
        except Exception:  # noqa: BLE001 - 建议写出失败不阻塞
            logger.warning("fix-proposal 建议写出失败", exc_info=True)

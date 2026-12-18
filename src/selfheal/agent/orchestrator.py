# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""自愈闭环编排器 —— 本项目最核心的链路。

流程：现场采集 →（知识库优先）→ 智能诊断 → 多策略修复 → 验证与沉淀 → 报告审计。
Playwright 仅作类型依赖（TYPE_CHECKING），核心逻辑可在无浏览器环境下被单元测试覆盖。

职责拆分后本类降为 **Router + 组合根**：run() 只做三件事——
ContextAssembler 组装上下文 → FixGenerator 生成提案 → PersistenceHandler 阈值路由。
业务逻辑已下沉到 `agent/context.py` / `agent/fix_generator.py` / `agent/persistence.py`，
本类保留薄委托器以兼容既有内部方法调用与测试。
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from typing import TYPE_CHECKING

from selfheal.agent.context import (
    ContextAssembler,
    HealingContext,
    HealOutcome,
    selector_exists,
)
from selfheal.agent.diagnose import Diagnoser, FailureContext
from selfheal.agent.diagnose_llm import LLMDiagnoser
from selfheal.agent.fix_generator import FixGenerator, counting_proxy
from selfheal.agent.persistence import PersistenceHandler, ReuseFeedbackResult
from selfheal.agent.strategies import HeuristicStrategy, SemanticStrategy, VisualStrategy
from selfheal.agent.strategies.base import RepairStrategy
from selfheal.config import Settings
from selfheal.contracts import CallSite, LocatorSpec, TraceActiveProvider, format_frame_chain
from selfheal.knowledge.base import KnowledgeBackend
from selfheal.knowledge.factory import build_knowledge_store
from selfheal.llm import get_embedding_for_settings
from selfheal.llm.base import LLMClient, VisionClient
from selfheal.llm.embedding import EmbeddingClient
from selfheal.llm.factory import get_llm_for_settings, get_vision_for_settings
from selfheal.reporting.hooks import HealingRecord, HealingReporter

if TYPE_CHECKING:  # 仅类型检查时导入，避免运行期强依赖 playwright
    from playwright.sync_api import Page

logger = logging.getLogger(__name__)


def _safe_close(obj) -> None:
    """best-effort 关闭带 close() 的对象；失败记 warning（关闭故障不再完全不可见）。"""
    close = getattr(obj, "close", None)
    if close is None:
        return
    try:
        close()
    except Exception as exc:  # noqa: BLE001 - 资源释放失败不阻断业务收口
        logger.warning("best-effort 关闭 %s 失败: %s", type(obj).__name__, exc)


# 策略注册表：名字 → 策略类。新增策略在此登记即可被调度（注入 FixGenerator，测试 monkeypatch 仍生效）。
_STRATEGY_REGISTRY: dict[str, type[RepairStrategy]] = {
    "heuristic": HeuristicStrategy,
    "semantic": SemanticStrategy,
    "visual": VisualStrategy,
}


class SelfHealOrchestrator:
    """编排「感知-诊断-决策-修复」闭环（职责拆分后降为 Router + 组合根）。

    knowledge / reporter 可注入（默认自建），便于测试替换与跨用例复用知识库。
    trace_active 为 trace 录制状态 provider，透传给上下文组装器/采集器；
    close() 级联收口采集器监听。
    """

    supports_attribution_kwargs = True

    def __init__(
        self,
        page: Page | None,
        settings: Settings,
        knowledge: KnowledgeBackend | None = None,
        reporter: HealingReporter | None = None,
        llm_client: LLMClient | None = None,
        vision_client: VisionClient | None = None,
        trace_active: TraceActiveProvider | None = None,
        embedding: EmbeddingClient | None = None,
    ):
        self._page = page
        self._settings = settings
        # 先置安全空值：构造中途失败时 close() 能安全清理"已建成的自有资源"（防泄漏）
        self._knowledge = None
        self._llm_client = None
        self._vision_client = None
        self._assembler = None
        self._owns_knowledge = self._owns_llm = self._owns_vision = False
        # 一次性承接非豁免失败现场（供紧随其后的 record_escalation 消费；run() 入口与 except 必清空）
        self._last_failure_evidence: tuple[bytes | None, str | None] | None = None
        try:
            self._knowledge = knowledge or build_knowledge_store(settings)
            self._owns_knowledge = knowledge is None  # 注入的资源由注入方负责关闭
            self._reporter = reporter or HealingReporter()
            # LLM 可用才构建；缺省时按配置判定，不可用则 None（降级回规则式 / 跳过语义策略）
            # D25：stats 透传给韧性层——重试/熔断计数进成本口径（attempts 为真实调用次数）
            self._llm_client = (
                llm_client
                if llm_client is not None
                else get_llm_for_settings(settings, stats=self._reporter.stats)
            )
            self._owns_llm = llm_client is None
            # VLM 可用才构建；不可用则 None（视觉策略返回 None 被跳过）
            self._vision_client = (
                vision_client
                if vision_client is not None
                else get_vision_for_settings(settings, stats=self._reporter.stats)
            )
            self._owns_vision = vision_client is None
            # Embedding 可用才构建；支持外部注入（便于单测与自定义向量后端），未注入时按配置构建
            self._embedding = (
                embedding if embedding is not None else get_embedding_for_settings(settings)
            )
            # 规则式诊断：零成本恒跑，为成功路径提供根因归因（不触发 LLM，省 Token）
            rule_diagnoser = Diagnoser()
            # LLM 诊断：仅失败/低置信路径触发；client 包计数代理（诊断调用计入成本统计）
            llm_diagnoser = (
                LLMDiagnoser(counting_proxy(self._llm_client, "llm_calls", self._reporter.stats))
                if self._llm_client
                else None
            )
            # 三个协作者：上下文组装 / 修复提案 / 持久化审计
            # trace 录制状态 provider 透传给采集器（None 时回退异常探测）
            self._assembler = ContextAssembler(page, settings, trace_active)
            self._fix_gen = FixGenerator(
                settings,
                self._knowledge,
                self._reporter,
                rule_diagnoser,
                llm_diagnoser,
                self._llm_client,
                self._vision_client,
                self._embedding,
                page,
                _STRATEGY_REGISTRY,
            )
            self._persister = PersistenceHandler(
                settings,
                self._knowledge,
                self._reporter,
                self._embedding,
                page,
                network_error_cursor_provider=getattr(
                    self._assembler, "network_error_cursor", None
                ),
                network_errors_since_provider=getattr(
                    self._assembler, "network_errors_since", None
                ),
                dom_provider=getattr(self._assembler, "capture_dom", None),
                url_provider=getattr(self._assembler, "capture_url", None),
                after_clip_provider=getattr(self._assembler, "capture_after_clip", None),
                rule_diagnoser=rule_diagnoser,
            )
        except Exception:
            # 只清理 owns 标记为 True 的已建资源（幂等），随后原样上抛构造异常
            self.close()
            raise

    def run(
        self,
        original_selector: str,
        description: str | None = None,
        failure: FailureContext | None = None,
        use_knowledge: bool = True,
        action: str | None = None,
        *,
        defined_at: CallSite | None = None,
        invoked_at: CallSite | None = None,
        test_nodeid: str | None = None,
        locator_spec: LocatorSpec | None = None,
        excluded_selectors: Collection[str] | None = None,
        frame_chain: Collection[str] | str | None = None,
    ) -> HealOutcome:
        """执行一次完整自愈闭环（Router：组装 → 生成 → 路由）。

        action：触发自愈的动作名（如 `click` / `set_input_files`），用于候选的可交互性取舍
        （见 `fix_generator._select_candidates`）；未知 / None 时按既有行为处理。
        """
        # 入口第一时间清空旧现场缓存：防止高风险页豁免或跨用例把上一次失败截图串入 record_escalation
        self._last_failure_evidence = None
        try:
            extra_kwargs: dict = {}
            if any(x is not None for x in (defined_at, invoked_at, test_nodeid, locator_spec)):
                extra_kwargs.update(
                    defined_at=defined_at,
                    invoked_at=invoked_at,
                    test_nodeid=test_nodeid,
                    locator_spec=locator_spec,
                )
            if excluded_selectors:
                extra_kwargs["excluded_selectors"] = excluded_selectors
            if frame_chain:
                extra_kwargs["frame_chain"] = frame_chain
            if extra_kwargs:
                context = self._assembler.assemble(original_selector, description, **extra_kwargs)
            else:
                context = self._assembler.assemble(original_selector, description)
            locator_kind = locator_spec.kind if locator_spec is not None else "css"
            # 高风险页豁免——URL 命中 exclude_url_patterns 则不触发自愈（只报告，不动作）；
            # 隐私护栏：支付/强授权/审计页明确不把截图与 trace 落盘进取证目录。
            if context.excluded:
                self._reporter.record(
                    HealingRecord(
                        original_selector=original_selector,
                        new_selector=None,
                        strategy=None,
                        confidence=0.0,
                        root_cause="high_risk_page_excluded",
                        success=False,
                        verified=False,  # 豁免不是修复，勿计入"真自愈"指标
                        defined_at=defined_at,
                        invoked_at=invoked_at,
                        test_nodeid=test_nodeid,
                        locator_kind=locator_kind,
                        frame_chain=getattr(context, "frame_chain_key", ""),
                    )
                )
                return HealOutcome(
                    success=False, root_cause="high_risk_page_excluded", locator_kind=locator_kind
                )
            proposal = self._fix_gen.generate(context, failure, use_knowledge, action=action)
            outcome = self._persister.resolve(context, proposal)
            # 非豁免且非 dry_run 的任意轮次均缓存失败现场，供末轮重试超时后 record_escalation 补齐 Before 截图与 Trace；
            # 若后续重试成功，commit_pending / confirm_reuse_success 会立即清零，绝不串图。
            if not context.excluded and outcome.root_cause != "dry_run":
                self._last_failure_evidence = (context.scene.screenshot, context.scene.trace_path)
            return outcome
        except Exception:
            self._last_failure_evidence = None
            raise

    def commit_pending(self, attempt_id: str) -> None:
        """验证成功后沉淀知识 + 审计（委托 PersistenceHandler；幂等防重复提交）。"""
        self._last_failure_evidence = None
        self._persister.commit_pending(attempt_id)

    def record_escalation(
        self,
        original_selector: str,
        description: str | None = None,
        round_no: int = 1,
        *,
        defined_at: CallSite | None = None,
        invoked_at: CallSite | None = None,
        test_nodeid: str | None = None,
        locator_kind: str = "css",
        frame_chain: Collection[str] | str | None = None,
    ) -> None:
        """轮次耗尽仍修不回：记一条「需人工接手」的失败审计（engine 在抛错前调用）。"""
        failure_ev = self._last_failure_evidence
        self._last_failure_evidence = None
        saved = (
            self._persister.persist_escalation_evidence(failure_ev[0], failure_ev[1])
            if failure_ev is not None
            else None
        )
        self._reporter.record(
            HealingRecord(
                original_selector=original_selector,
                new_selector=None,
                strategy=None,
                confidence=0.0,
                root_cause="rounds_exhausted",
                success=False,
                verified=False,
                round=round_no,
                escalate=True,
                defined_at=defined_at,
                invoked_at=invoked_at,
                test_nodeid=test_nodeid,
                locator_kind=locator_kind,
                before_image=saved.before_image if saved is not None else None,
                after_image=None,
                trace_path=saved.trace_path if saved is not None else None,
                frame_chain=format_frame_chain(frame_chain),
            )
        )

    def discard_pending(self, attempt_id: str | None) -> None:
        """显式丢弃一条不会被 commit 的暂存（委托 PersistenceHandler；未知 id 安全 no-op）。"""
        self._persister.discard_pending(attempt_id)

    def confirm_reuse_success(self, reuse_id: str | None) -> None:
        """复用重试成功回执：正向衰减 fail_count（委托 PersistenceHandler；幂等）。"""
        self._last_failure_evidence = None
        self._persister.confirm_reuse_success(reuse_id)

    def report_reuse_failure(
        self, reuse_id: str | None, failure: FailureContext | None = None
    ) -> ReuseFeedbackResult:
        """复用重试失败回执：进入 4 重保守负反馈裁决（委托 PersistenceHandler）。"""
        return self._persister.handle_reuse_failure(reuse_id, failure=failure)

    def close(self) -> None:
        """释放本实例**自建**的资源（知识库连接 / LLM / VLM 客户端）。

        注入的 knowledge / llm_client / vision_client 由注入方负责关闭（owns 标记）。
        同时收口采集器生命周期（摘除页面上的网络监听，幂等）。
        释放失败不掩盖业务（best-effort）；幂等（重复 close 安全）。
        """
        if self._assembler is not None:
            self._assembler.close()  # HealingPage.close() → 本方法 → 摘除网络监听
        if self._owns_knowledge:
            _safe_close(self._knowledge)
        if self._owns_llm:
            _safe_close(self._llm_client)
        if self._owns_vision:
            _safe_close(self._vision_client)

    def __enter__(self) -> SelfHealOrchestrator:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # --- 薄委托器：兼容既有内部方法调用与测试（逻辑已下沉协作者） ---

    def _counting_client(self, client, key: str):
        """计数代理（委托 FixGenerator，供诊断/测试复用）。"""
        return self._fix_gen._counting_client(client, key)

    def _selector_exists(self, selector: str) -> bool:
        """选择器是否**唯一命中**（缓存复用 / verified 判定的硬底线；可交互性另见候选择优）。"""
        return selector_exists(self._page, selector)

    def _lookup_knowledge(
        self,
        scene,
        selector: str,
        dom_fingerprint: str | None = None,
        page_fingerprint: str = "",
        element_context=None,
    ):
        """知识库优先查询（委托 FixGenerator；保留旧签名兼容测试）。"""
        return self._fix_gen.lookup_knowledge(
            HealingContext(
                scene=scene,
                original_selector=selector,
                description=None,
                dom_fingerprint=dom_fingerprint,
                page_fingerprint=page_fingerprint,
                element_context=element_context,
            )
        )

    def _best_candidate(
        self, scene, selector: str, description: str | None, action: str | None = None
    ):
        """按 strategy_order 取最优候选（委托 FixGenerator；保留旧签名兼容测试）。"""
        return self._fix_gen.best_candidate(
            HealingContext(
                scene=scene,
                original_selector=selector,
                description=description,
                dom_fingerprint=None,
                page_fingerprint="",
                element_context=None,
            ),
            action=action,
        )

    def _persist(
        self,
        scene,
        original_selector: str,
        outcome: HealOutcome,
        dom_fingerprint: str | None = None,
        page_fingerprint: str = "",
        element_context=None,
    ) -> None:
        """修复成功后沉淀 + 审计（委托 PersistenceHandler；保留旧签名兼容测试）。"""
        self._persister._persist(
            HealingContext(
                scene=scene,
                original_selector=original_selector,
                description=None,
                dom_fingerprint=dom_fingerprint,
                page_fingerprint=page_fingerprint,
                element_context=element_context,
            ),
            outcome,
        )

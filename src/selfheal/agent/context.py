# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""自愈管线数据模型 + 上下文组装器。

- HealOutcome / HealingContext / FixProposal：管线共享的不可变 DTO。
  独立成模块避免 orchestrator ↔ 协作者（fix_generator / persistence）循环导入。
  `HealOutcome` 的定义已上移到中立 DTO 层 `selfheal.contracts`（engine 也要构造它，
  DTO 留在 agent 会让下层反向依赖上层，见 docs/decisions.md D19）；本模块保留 re-export，
  既有 `from selfheal.agent.context import HealOutcome` 继续可用（零破坏）。
- ContextAssembler：Pipeline 拆分的第一个协作者——专职「采集 → 高风险页豁免 →
  指纹 → 元素上下文三级回退」，产出 HealingContext；同时持有采集器生命周期
  （close() 摘除监听）。
- selector_exists / selector_actionable：候选定位器的**唯一性**（strict-mode 硬底线）与
  **可交互性**（按动作区分的择优信号）校验。
"""

from __future__ import annotations

import inspect
import logging
from collections import OrderedDict
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from selfheal.agent.strategies.base import RepairCandidate
from selfheal.collect.collector import ElementClip, Scene, SceneCollector, capture_element_clip
from selfheal.config import Settings
from selfheal.contracts import (
    CallSite,
    HealOutcome,
    LocatorSpec,
    TraceActiveProvider,
    format_frame_chain,
    normalize_frame_chain,
    resolve_playwright_locator,
)
from selfheal.dom import (
    ElementContext,
    compute_page_fingerprint,
    dom_fingerprint,
    dom_fingerprint_from_elements,
    extract_element_context,
)
from selfheal.llm.replay import resolve_replay_config

if TYPE_CHECKING:  # 仅类型检查时导入，避免运行期强依赖 playwright
    from playwright.sync_api import Page

logger = logging.getLogger(__name__)

__all__ = [
    "ContextAssembler",
    "FixProposal",
    "HealOutcome",
    "HealingContext",
    "action_requires_actionability",
    "selector_actionable",
    "selector_exists",
]


@dataclass(frozen=True)
class HealingContext:
    """一次自愈闭环的运行上下文：把散落的现场/指纹/元素上下文收拢为不可变对象。

    由 ContextAssembler 组装，供知识库检索、诊断、策略、沉淀复用，
    替代 orchestrator 的实例状态（_page_fingerprint / _current_ctx）与长参数列表。
    """

    scene: Scene
    original_selector: str
    description: str | None
    dom_fingerprint: str | None
    page_fingerprint: str
    excluded: bool = False  # 高风险页豁免命中
    element_context: ElementContext | None = None
    defined_at: CallSite | None = None
    invoked_at: CallSite | None = None
    test_nodeid: str | None = None
    locator_spec: LocatorSpec | None = None
    # 阶段 3：单次动作跨轮已失败的定位器集合（防首轮复用失败后次轮重复撞同一条记录）
    excluded_selectors: frozenset[str] = frozenset()
    # 阶段 5：跨 iframe 帧链元组（主 frame 为 ()；与同帧 LocatorSpec.chain 正交）
    frame_chain: tuple[str, ...] = ()

    @property
    def frame_chain_key(self) -> str:
        """规范化帧链键（主 frame 为 ""；非空为 "frame:<sel1> >> frame:<sel2>"）。"""
        return format_frame_chain(self.frame_chain)


@dataclass
class FixProposal:
    """FixGenerator 的产出：一次闭环中「知识缓存命中 / 最佳候选 / 根因」的中间结果。

    rejected：逐候选过滤后被拒的最优候选（定位器不可用 / 未达自身策略阈值）。它**只**用于
    失败路径的人审建议出口，绝不进入采纳与落库链路；保留它是为了不让"为什么没修"随过滤丢失。
    """

    cached_outcome: HealOutcome | None = None
    best: RepairCandidate | None = None
    root_cause: str | None = None
    rejected: RepairCandidate | None = None
    # 阶段 3：L1/legacy 或 L3 知识复用来源（透传给 PersistenceHandler 登记 reuse_id）
    reused_case: Any = None
    reused_source: str | None = None


# 少数动作在 Playwright 里**不要求元素可见**：标准上传写法就是隐藏 `<input type=file>`，
# `set_input_files` 对 display:none 的 input 同样可用。其余动作（click / fill / ...）由 Playwright
# 自动等待 actionable 后再动作。据此决定候选校验要不要把"当前不可交互"当作早接受门槛 / 同分 tie-break。
_ACTIONS_WITHOUT_ACTIONABILITY = frozenset({"set_input_files"})


def action_requires_actionability(action: str | None) -> bool:
    """该动作是否要求候选元素**当前可交互**。

    None（未知来源，如脚本直调 `run()`）→ 不要求，回退既有行为；
    豁免集合外的动作（含未来新增的 HEALABLE 动作）→ 要求可交互（保守）。
    """
    return action is not None and action not in _ACTIONS_WITHOUT_ACTIONABILITY


def _supports_kwarg(fn: Any, name: str) -> bool:
    """检查目标可调用对象是否接受指定关键字参数（或 **kwargs），用于跨模块向后兼容演进。"""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    if name in sig.parameters:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def _probe_bool(probe: Any, *, timeout: int | None = None) -> bool:
    """调用可选的页面探测方法：方法不存在 → 视为通过；存在但抛异常/返回假 → 不通过。

    Playwright 的 `Locator` 一定实现 `is_visible` / `is_enabled`；无浏览器单测里的简易替身
    可能只实现 `count()`，此时按"可交互"处理（否则替身无法表达既有契约）。生产路径
    永远走真实探测——替身缺探测能力不等于生产缺。
    当调用方传入 `timeout`（如 `is_enabled(timeout=500)`）时优先带短超时探测防 30s 挂起，
    捕获 `TypeError` 后回退无参调用以兼容单测替身。
    """
    if not callable(probe):
        return True
    try:
        if timeout is not None:
            try:
                return bool(probe(timeout=timeout))
            except TypeError:
                return bool(probe())
        return bool(probe())
    except Exception:  # noqa: BLE001 - 探测失败按"不可交互"处理（不阻断自愈主流程）
        return False


def selector_exists(
    page: Any,
    selector: str,
    *,
    spec: LocatorSpec | None = None,
    frame_chain: Sequence[str] | str = (),
) -> bool:
    """校验选择器是否**唯一命中**（`count() == 1`）——候选可用性的硬底线（strict mode 安全，支持跨 iframe）。"""
    if page is None:
        return True
    try:
        return (
            resolve_playwright_locator(page, selector, spec, frame_chain=frame_chain).count() == 1
        )
    except Exception:  # noqa: BLE001 - 页面/定位器不可用按"不可用"处理
        return False


def selector_actionable(
    page: Any,
    selector: str,
    *,
    frame_chain: Sequence[str] | str = (),
) -> bool:
    """命中元素**当前是否可交互**（visible 且 enabled）——早接受门槛 / 同分 tie-break 信号，支持跨 iframe。"""
    if page is None:
        return True
    try:
        locator = resolve_playwright_locator(page, selector, frame_chain=frame_chain)
        if locator.count() != 1:
            return False
        # `.first` 取唯一命中元素；简易替身没有该属性时用 locator 自身（此时语义已足够）
        target = getattr(locator, "first", locator)
        if not _probe_bool(getattr(target, "is_visible", None)):
            return False
        return _probe_bool(getattr(target, "is_enabled", None), timeout=500)
    except Exception:  # noqa: BLE001 - 探测失败按"不可交互"处理
        return False


class ContextAssembler:
    """专职组装运行上下文（采集 → 豁免 → 指纹 → 元素上下文）。

    同时持有采集器的**生命周期**：close() 摘除挂在页面上的网络监听，
    由 SelfHealOrchestrator.close() 级联调用。
    """

    def __init__(
        self,
        page: Page | None,
        settings: Settings,
        trace_active: TraceActiveProvider | None = None,
    ):
        self._page = page
        self._settings = settings
        # 现场内联 trace：录制状态由外层显式注入（provider 读取 CLI 覆盖 / 配置），
        # 未注入（None）时才由采集器回退 tracing.stop() 异常探测（Playwright 版本相关的旧行为）。
        replay_active = resolve_replay_config(settings.replay).mode != "off"
        self._collector = SceneCollector(
            page,
            settings.browser.trace_dir,
            trace_active=trace_active,
            screenshot_mask_selectors=settings.browser.screenshot_mask_selectors,
            freeze_animations=replay_active,
        )
        # 失败上下文缓存（一次提取，知识库检索 / 沉淀复用，避免全量 DOM 解析多次）。
        # 键 = (url, frame_chain, selector, dom_fingerprint, description, spec_key)：同 URL 的 SPA 视图切换与不同规格均不串用；
        # OrderedDict 做 LRU 上限 _CONTEXT_CACHE_LIMIT，防长流程内存膨胀。
        self._failure_context_cache: OrderedDict[
            tuple[str, str, str, str, str, str], ElementContext
        ] = OrderedDict()
        self._context_cache_limit = 256

    def close(self) -> None:
        """生命周期收口：摘除采集器挂在页面上的网络监听（幂等）。

        链路：`HealingPage.close()` → `SelfHealOrchestrator.close()` → 本方法。
        收口后页面不再被监听，同页重建采集器不会因旧实例的挂载而重复计数；
        已采集到的网络日志仍在最后一次 capture() 的结果里带出（证据不丢）。
        """
        self._collector.detach()

    def network_error_cursor(self) -> int:
        """委托采集器返回独立网络错误流游标（供重试失败窗口增量判定）。"""
        return self._collector.network_error_cursor()

    def network_errors_since(self, cursor: int) -> list[dict]:
        """委托采集器返回游标之后新增的网络错误条目。"""
        return self._collector.network_errors_since(cursor)

    def capture_dom(self, frame_chain: Sequence[str] | str = ()) -> str | None:
        """轻量采集当前页面或目标 iframe DOM（不触发截图与 inline trace）。"""
        if frame_chain:
            return self._collector.capture_dom(frame_chain=frame_chain)
        return self._collector.capture_dom()

    def capture_url(self) -> str:
        """轻量采集当前页面 URL。"""
        return self._collector.capture_url()

    def capture_after_clip(
        self,
        selector: str,
        *,
        spec: LocatorSpec | None = None,
        frame_chain: Sequence[str] | str = (),
    ) -> ElementClip | None:
        """动作前采集命中目标的干净局部图（零 DOM 副作用，复用 browser.screenshot_mask_selectors，支持跨 iframe）。"""
        if not self._settings.browser.evidence_screenshots:
            return None
        return capture_element_clip(
            self._page,
            selector,
            spec=spec,
            frame_chain=frame_chain,
            mask_selectors=self._settings.browser.screenshot_mask_selectors,
        )

    def assemble(
        self,
        selector: str,
        description: str | None = None,
        *,
        defined_at: CallSite | None = None,
        invoked_at: CallSite | None = None,
        test_nodeid: str | None = None,
        locator_spec: LocatorSpec | None = None,
        excluded_selectors: Collection[str] | None = None,
        frame_chain: Sequence[str] | str = (),
    ) -> HealingContext:
        """采集当前现场并组装上下文；excluded 标记高风险页豁免命中。"""
        fc = normalize_frame_chain(frame_chain)
        # 高风险页豁免前置短路：先轻量读取 URL，命中 exclude_url_patterns 立即返回，
        # 绝不触发截图、DOM 冻结样式注入或 inline-trace-*.zip 落盘（隐私护栏）。
        if self._settings.healing.exclude_url_patterns:
            capture_url = getattr(self._collector, "capture_url", None)
            current_url = (
                capture_url()
                if callable(capture_url)
                else str(getattr(self._page, "url", "") or "")
            )
            if self._is_excluded(current_url):
                return HealingContext(
                    scene=Scene(url=current_url, frame_chain=format_frame_chain(fc)),
                    original_selector=selector,
                    description=description,
                    excluded=True,
                    dom_fingerprint=None,
                    page_fingerprint="",
                    element_context=None,
                    defined_at=defined_at,
                    invoked_at=invoked_at,
                    test_nodeid=test_nodeid,
                    locator_spec=locator_spec,
                    excluded_selectors=frozenset(s for s in (excluded_selectors or ()) if s),
                    frame_chain=fc,
                )
        scene = self._collector.capture(frame_chain=fc) if fc else self._collector.capture()
        has_shadow = bool(
            scene.native_elements
            and any(getattr(el, "in_shadow", False) for el in scene.native_elements)
        )
        dom_fp = (
            dom_fingerprint_from_elements(scene.native_elements)
            if has_shadow
            else dom_fingerprint(scene.dom_snapshot)
        )
        page_fp_kwargs: dict[str, Any] = {
            "elements": scene.native_elements if has_shadow else None,
        }
        if _supports_kwarg(compute_page_fingerprint, "dom_fp"):
            page_fp_kwargs["dom_fp"] = dom_fp or ""
        page_fp = compute_page_fingerprint(
            scene.url,
            scene.dom_snapshot,
            **page_fp_kwargs,
        )
        return HealingContext(
            scene=scene,
            original_selector=selector,
            description=description,
            excluded=self._is_excluded(scene.url),
            dom_fingerprint=dom_fp,
            page_fingerprint=page_fp,
            element_context=self._element_context(
                scene,
                selector,
                description,
                dom_fp=dom_fp,
                frame_chain=fc,
                locator_spec=locator_spec,
            ),
            defined_at=defined_at,
            invoked_at=invoked_at,
            test_nodeid=test_nodeid,
            locator_spec=locator_spec,
            excluded_selectors=frozenset(s for s in (excluded_selectors or ()) if s),
            frame_chain=fc,
        )

    def _is_excluded(self, url: str) -> bool:
        """URL 是否命中高风险页豁免模式（glob 匹配；无模式 / 空 URL 恒 False）。"""
        patterns = self._settings.healing.exclude_url_patterns
        if not patterns or not url:
            return False
        import fnmatch

        return any(fnmatch.fnmatch(url, p) for p in patterns)

    def _element_context(
        self,
        scene: Scene,
        selector: str,
        description: str | None,
        *,
        dom_fp: str | None = None,
        frame_chain: tuple[str, ...] = (),
        locator_spec: LocatorSpec | None = None,
    ) -> ElementContext:
        """提取失败元素上下文；命中缓存直接复用并刷新 LRU（一次提取原则，避免重复 DOM 解析）。"""
        fp = (
            dom_fp
            if dom_fp is not None
            else (dom_fingerprint(scene.dom_snapshot) if scene else None)
        )
        effective_fc = frame_chain or normalize_frame_chain(
            getattr(scene, "frame_chain", "") if scene is not None else ""
        )
        fc_key = format_frame_chain(effective_fc)
        spec_key = locator_spec.canonical_selector() if locator_spec is not None else ""
        key = (scene.url if scene else "", fc_key, selector, fp or "", description or "", spec_key)
        cached = self._failure_context_cache.get(key)
        if cached is not None:
            self._failure_context_cache.move_to_end(key)
            return cached
        live_page = self._page
        scope = None
        if effective_fc:
            if scene is not None and scene.dom_snapshot is None and scene.native_elements is None:
                # 不可达 / 跨域 iframe：不触碰活体定位，直接落入 static 描述提取
                live_page = None
            elif self._page is not None:
                try:
                    sc = self._page
                    for frame_sel in effective_fc:
                        sc = sc.frame_locator(frame_sel)
                    scope = sc
                except Exception:  # noqa: BLE001
                    live_page = None
        extract_kwargs: dict[str, Any] = {"scope": scope}
        if _supports_kwarg(extract_element_context, "spec"):
            extract_kwargs["spec"] = locator_spec
        if _supports_kwarg(extract_element_context, "frame_chain"):
            extract_kwargs["frame_chain"] = effective_fc
        ctx = extract_element_context(
            live_page,
            scene.dom_snapshot if scene else None,
            selector,
            description,
            **extract_kwargs,
        )
        self._failure_context_cache[key] = ctx
        self._failure_context_cache.move_to_end(key)  # LRU：最近使用排到尾部
        if len(self._failure_context_cache) > self._context_cache_limit:
            self._failure_context_cache.popitem(last=False)  # 淘汰最久未用
        return ctx

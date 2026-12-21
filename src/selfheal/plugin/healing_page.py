# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""自愈 Page 代理 —— 插件装配层（D19）。

`HealingPage` 是自愈插件的**组合根**：开启时构建知识库 → 编排器（orchestrator 及其协作者）
→ 弹窗处理，并把这些资源的所有权（owns 标记）与释放义务收口在 `close()`。
它同时是 `HealingLocator`（engine 原语）的装配方：把编排器、配置、弹窗处理器注入定位器。

**位置约束**：本模块属 plugin 层（可依赖 engine + agent + knowledge + reporting）。
此前它住在 `engine/healing_locator.py`，使 engine 在 import 期反向拉起 agent / knowledge /
reporting（D19 分层倒置）；上移后 engine 只留原语。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from selfheal.agent.orchestrator import SelfHealOrchestrator
from selfheal.config import Settings
from selfheal.contracts import LocatorKind, LocatorSpec, TraceActiveProvider
from selfheal.engine.healing_locator import (
    HealingFrameLocator,
    HealingLocator,
    _capture_call_site,
    _normalize_description,
    _safe_close,
    _split_role_description_args,
)
from selfheal.engine.popup_guard import PopupGuard
from selfheal.knowledge.base import KnowledgeBackend
from selfheal.knowledge.factory import build_knowledge_store
from selfheal.reporting.hooks import HealingReporter

if TYPE_CHECKING:  # 仅类型检查时导入，避免运行期强依赖 playwright / embedding
    from playwright.sync_api import Page

    from selfheal.llm.embedding import EmbeddingClient

__all__ = ["HealingFrameLocator", "HealingPage"]


class HealingPage:
    """带自愈能力的 Page 代理（插件层）。

    扩展 `locator()` 与 7 个语义入口（`get_by_role` / `get_by_label` /
    `get_by_placeholder` / `get_by_text` / `get_by_alt_text` / `get_by_title` /
    `get_by_test_id`，均支持 `description` / `fallback`），提供 `.native` 逃生口对齐
    休眠态 `_PassthroughPage.native`，其余 API 全部透传。
    POM 面向 Page 接口编写，开关自愈都能跑；enabled=False 时行为与原生 Page 一致。

    **能力标记**：`supports_healing_kwargs = True` 供 `BasePage` 做能力探测——
    顶层类型探测不能用 `isinstance(HealingPage)`（engine 层禁止 import plugin，会被
    `tests/unit/test_layering.py` 的分层护栏拦下），因此用鸭子类型标记。

    **自愈边界**：
    - **会自愈**：`HealingPage.locator(...)`、7 个语义入口（`get_by_role` / `get_by_label` /
      `get_by_placeholder` / `get_by_text` / `get_by_alt_text` / `get_by_title` /
      `get_by_test_id`）、`frame_locator(...)`（支持嵌套 iframe 跨帧自愈）以及它们返回的
      `HealingLocator` 上的 HEALABLE 动作与链式派生（含 `get_by_*` / `filter()` / `first` / `nth`）。
    - **不自愈（原样透传原生 Page/Locator）**：`page.click(sel)` / `page.fill(sel, …)`、
      `page.expect_*` 与模块级 `expect(...)` 断言。
    - **断言注意**：Playwright 模块级 `expect()` 只接受原生 Page/Locator，传入代理对象
      会抛 `ValueError: Unsupported type`——断言请用 `healing_page.native`、
      `locator(...).native`、`get_by_*(...).native` 或
      `page.frame_locator(...).locator(...).native`
      （勿将 `HealingFrameLocator.native` 直接传给 `expect()`；`BasePage.expect_text` 已内置解包）。
    """

    # BasePage 的能力探测标记（见类 docstring）：原生 Page 没有该属性。
    supports_healing_kwargs = True

    def __init__(
        self,
        page: Page,
        settings: Settings,
        *,
        knowledge: KnowledgeBackend | None = None,
        reporter: HealingReporter | None = None,
        enabled_override: bool | None = None,
        trace_active: TraceActiveProvider | None = None,
        test_nodeid: str | None = None,
        embedding: EmbeddingClient | None = None,
    ):
        self._page = page
        self._settings = settings
        self._enabled = settings.healing.enabled if enabled_override is None else enabled_override
        self._reporter = reporter or HealingReporter()
        self._test_nodeid = test_nodeid
        # 自建的知识库由本实例负责关闭——此前把同一个对象交给
        # orchestrator 后，orchestrator 视其为"注入资源"（owns=False）而不关闭，
        # HealingPage.close() 也只关 orchestrator → SQLite 连接随每个页面实例泄漏。
        self._owns_knowledge = False
        self._knowledge = knowledge
        self._orchestrator = None
        self._popup_guard = None
        if self._enabled:
            # 仅开启时构建知识库 / 闭环 / 弹窗处理（关闭时零开销、等同原生 Page，不产生文件副作用）
            try:
                self._knowledge = knowledge or build_knowledge_store(settings)
                self._owns_knowledge = knowledge is None
                orch_kwargs: dict[str, Any] = {"trace_active": trace_active}
                if embedding is not None:
                    orch_kwargs["embedding"] = embedding
                self._orchestrator = SelfHealOrchestrator(
                    page,
                    settings,
                    self._knowledge,
                    self._reporter,
                    **orch_kwargs,
                )
                self._popup_guard = PopupGuard(page, self._knowledge)
            except Exception:
                self.close()
                raise

    @property
    def native(self) -> Page:
        """底层原生 Playwright Page（对齐休眠态 `_PassthroughPage.native`，供 `expect(page.native)` 使用）。"""
        return self._page

    @property
    def healing_enabled(self) -> bool:
        return self._enabled

    @property
    def reporter(self) -> HealingReporter:
        return self._reporter

    def close(self) -> None:
        """释放自愈资源（orchestrator 自建的 LLM/VLM 客户端 + 本实例自建的知识库连接）。

        注入的 knowledge 由注入方负责；关闭后本实例不可再用于自愈。幂等。
        同时由 orchestrator 级联摘除采集器挂在页面上的网络监听（生命周期收口）。
        """
        if self._orchestrator is not None:
            self._orchestrator.close()
        if self._owns_knowledge and self._knowledge is not None:
            _safe_close(self._knowledge)
            self._owns_knowledge = False

    def _wrap_locator(
        self,
        raw: Any,
        spec: LocatorSpec,
        *,
        description: Any = None,
        fallback: str | None = None,
        defined_at: Any = None,
    ) -> HealingLocator:
        return HealingLocator(
            raw,
            self._page,
            spec.canonical_selector(),
            self._settings.healing,
            self._orchestrator,
            fallback=fallback,
            description=_normalize_description(description),
            enabled=self._enabled,
            popup_guard=self._popup_guard,
            spec=spec,
            defined_at=defined_at,
            test_nodeid=self._test_nodeid,
        )

    def _wrap_semantic(
        self,
        kind: LocatorKind,
        value: Any,
        method_name: str,
        *,
        description: Any = None,
        fallback: str | None = None,
        options: dict[str, Any],
    ) -> HealingLocator:
        defined_at = _capture_call_site()
        spec = LocatorSpec.create(kind, value, options=options)
        raw = getattr(self._page, method_name)(value, **options)
        return self._wrap_locator(
            raw,
            spec,
            description=description,
            fallback=fallback,
            defined_at=defined_at,
        )

    def locator(
        self,
        selector_or_locator: Any,
        *,
        description: Any = None,
        fallback: str | None = None,
        **kwargs: Any,
    ) -> HealingLocator:
        """返回自愈定位器（支持 CSS / XPath 与 Locator 代理对象解包 .native；description/fallback 关闭时安全忽略）。

        与 7 个 `get_by_*` 语义入口及 `frame_locator` 同为自愈入口；`page.click` 与 `expect` 断言原样透传不自愈。
        """
        defined_at = _capture_call_site()
        raw_target = getattr(selector_or_locator, "native", selector_or_locator)
        unwrapped = dict(kwargs)
        spec_opts: dict[str, Any] = {}
        for key in ("has", "has_not"):
            if key in unwrapped and unwrapped[key] is not None:
                unwrapped[key] = getattr(unwrapped[key], "native", unwrapped[key])
                spec_opts[key] = "*"
        for key in ("has_text", "has_not_text"):
            if key in unwrapped and unwrapped[key] is not None:
                spec_opts[key] = unwrapped[key]
        if isinstance(selector_or_locator, str):
            base_spec = LocatorSpec.from_selector(selector_or_locator)
            spec = (
                LocatorSpec.create(base_spec.kind, base_spec.value, options=spec_opts)
                if spec_opts
                else base_spec
            )
        elif isinstance(selector_or_locator, HealingLocator):
            base_spec = (
                selector_or_locator._spec
                if selector_or_locator._spec is not None
                else LocatorSpec.from_selector(selector_or_locator._selector)
            )
            merged_opts = {**base_spec.options, **spec_opts, "has": "*"}
            spec = LocatorSpec.create(
                base_spec.kind, base_spec.value, options=merged_opts, chain=base_spec.chain
            )
        else:
            spec = LocatorSpec.create("css", "*", options={**spec_opts, "has": "*"})
        raw = self._page.locator(raw_target, **unwrapped)
        return self._wrap_locator(
            raw,
            spec,
            description=description,
            fallback=fallback,
            defined_at=defined_at,
        )

    def frame_locator(self, selector: str) -> Any:
        """返回跨 iframe 自愈代理 `HealingFrameLocator`（关闭自愈时仍保留轻包装透传，确保 .native / description 一致）。

        支持任意嵌套 `.frame_locator(...)` 与帧内自愈定位；断言请使用
        `page.frame_locator(...).locator(...).native`。
        """
        raw = self._page.frame_locator(selector)
        return HealingFrameLocator(
            raw,
            self._page,
            (selector,),
            self._settings.healing,
            self._orchestrator,
            enabled=self._enabled,
            popup_guard=self._popup_guard,
            test_nodeid=self._test_nodeid,
        )

    def get_by_role(
        self,
        role: Any,
        *,
        description: Any = None,
        aria_description: Any = None,
        fallback: str | None = None,
        **kwargs: Any,
    ) -> HealingLocator:
        """按 ARIA 角色返回自愈定位器（支持 aria_description 透传原生 description 及 re.Pattern 区分）。"""
        desc_override, pw_kwargs = _split_role_description_args(
            description, aria_description, kwargs
        )
        return self._wrap_semantic(
            "role",
            role,
            "get_by_role",
            description=desc_override,
            fallback=fallback,
            options=pw_kwargs,
        )

    def get_by_label(
        self,
        text: Any,
        *,
        description: Any = None,
        fallback: str | None = None,
        **kwargs: Any,
    ) -> HealingLocator:
        """按关联 label 返回自愈定位器（自然支持 .native 解包）。"""
        return self._wrap_semantic(
            "label",
            text,
            "get_by_label",
            description=description,
            fallback=fallback,
            options=kwargs,
        )

    def get_by_placeholder(
        self,
        text: Any,
        *,
        description: Any = None,
        fallback: str | None = None,
        **kwargs: Any,
    ) -> HealingLocator:
        """按 placeholder 返回自愈定位器（自然支持 .native 解包）。"""
        return self._wrap_semantic(
            "placeholder",
            text,
            "get_by_placeholder",
            description=description,
            fallback=fallback,
            options=kwargs,
        )

    def get_by_text(
        self,
        text: Any,
        *,
        description: Any = None,
        fallback: str | None = None,
        **kwargs: Any,
    ) -> HealingLocator:
        """按文本返回自愈定位器（自然支持 .native 解包）。"""
        return self._wrap_semantic(
            "text",
            text,
            "get_by_text",
            description=description,
            fallback=fallback,
            options=kwargs,
        )

    def get_by_alt_text(
        self,
        text: Any,
        *,
        description: Any = None,
        fallback: str | None = None,
        **kwargs: Any,
    ) -> HealingLocator:
        """按图片 alt 文本返回自愈定位器（自然支持 .native 解包）。"""
        return self._wrap_semantic(
            "alt_text",
            text,
            "get_by_alt_text",
            description=description,
            fallback=fallback,
            options=kwargs,
        )

    def get_by_title(
        self,
        text: Any,
        *,
        description: Any = None,
        fallback: str | None = None,
        **kwargs: Any,
    ) -> HealingLocator:
        """按 title 属性返回自愈定位器（自然支持 .native 解包）。"""
        return self._wrap_semantic(
            "title",
            text,
            "get_by_title",
            description=description,
            fallback=fallback,
            options=kwargs,
        )

    def get_by_test_id(
        self,
        test_id: Any,
        *,
        description: Any = None,
        fallback: str | None = None,
        **kwargs: Any,
    ) -> HealingLocator:
        """按 data-testid 返回自愈定位器（自然支持 .native 解包）。"""
        return self._wrap_semantic(
            "testid",
            test_id,
            "get_by_test_id",
            description=description,
            fallback=fallback,
            options=kwargs,
        )

    def __getattr__(self, name: str) -> Any:
        # 与 HealingLocator 同源的代理递归风险——内部字段未就绪（构造中途 / 拷贝协议
        # 探测 `__setstate__` 等）时若写成 `self._page`，会再次进入 __getattr__ 无限递归。
        try:
            page = object.__getattribute__(self, "_page")
        except AttributeError:
            raise AttributeError(name) from None
        return getattr(page, name)

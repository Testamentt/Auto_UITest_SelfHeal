# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""POM 基类。

统一"POM 如何拿 page、如何打开、如何定位、如何断言"。POM 只依赖 page 接口
（原生 Page 或 HealingPage 均可），自愈开/关都能跑。

约定：
- 子类声明 `url`（property），`open()` 默认跳转到它。
- 用 property 暴露关键元素，动作写成方法（如 `login()`）。
- `locator()` 透传 description/fallback（HealingPage 增强参数）；原生 Page 下
  **自动丢弃**这两个参数并首次告警（原生 Locator 不接受它们，透传会 TypeError）。
- 断言用 `expect_text()`：Playwright 模块级 `expect()` 不接受 HealingLocator 代理
  （硬 `isinstance` 校验），本方法内部解包为原生 Locator。
"""

from __future__ import annotations

import inspect
import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # 仅类型检查时导入，避免运行期强依赖 playwright
    from playwright.sync_api import Page

logger = logging.getLogger(__name__)


def _accepts_healing_kwargs(method: Any) -> bool:
    """探测目标方法是否真正接受 description/fallback（兼容尚未显式代理某方法的 Page 包装）。"""
    try:
        params = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return True
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return True
    return "description" in params and "fallback" in params


class BasePage:
    """页面对象基类。"""

    def __init__(self, page: Page):
        self.page = page
        # 关闭自愈（原生 Page）时传入增强参数只告警一次，避免每个定位刷屏
        self._healing_kwargs_warned = False

    @property
    def url(self) -> str:
        raise NotImplementedError("子类需声明 url")

    def open(self, url: str | None = None) -> None:
        """打开页面；未传 url 时跳转到子类声明的 url。"""
        self.page.goto(url or self.url)

    def _call_page_locator(
        self,
        method_name: str,
        target: Any,
        *,
        description: str | None = None,
        fallback: str | None = None,
        **kwargs: Any,
    ):
        """统一分派页面定位入口：支持自愈则透传增强参数，否则安全剥离并首次告警。"""
        method = getattr(self.page, method_name)
        if getattr(self.page, "supports_healing_kwargs", False) and _accepts_healing_kwargs(method):
            return method(target, description=description, fallback=fallback, **kwargs)
        if description is not None or fallback is not None:
            self._warn_healing_kwargs_ignored(str(target))
        return method(target, **kwargs)

    def frame_locator(self, selector: str):
        """返回 iframe 帧定位器（HealingPage 下返回 HealingFrameLocator，原生 Page 透传）。"""
        return self.page.frame_locator(selector)

    def locator(
        self,
        selector: str,
        *,
        description: str | None = None,
        fallback: str | None = None,
        **kwargs: Any,
    ):
        """返回定位器。"""
        return self._call_page_locator(
            "locator", selector, description=description, fallback=fallback, **kwargs
        )

    def get_by_role(
        self,
        role: Any,
        *,
        description: str | None = None,
        fallback: str | None = None,
        **kwargs: Any,
    ):
        """按 ARIA 角色返回定位器（自愈开时透传 description/fallback）。"""
        return self._call_page_locator(
            "get_by_role", role, description=description, fallback=fallback, **kwargs
        )

    def get_by_label(
        self,
        text: Any,
        *,
        description: str | None = None,
        fallback: str | None = None,
        **kwargs: Any,
    ):
        """按关联 label 返回定位器（自愈开时透传 description/fallback）。"""
        return self._call_page_locator(
            "get_by_label", text, description=description, fallback=fallback, **kwargs
        )

    def get_by_placeholder(
        self,
        text: Any,
        *,
        description: str | None = None,
        fallback: str | None = None,
        **kwargs: Any,
    ):
        """按 placeholder 返回定位器（自愈开时透传 description/fallback）。"""
        return self._call_page_locator(
            "get_by_placeholder", text, description=description, fallback=fallback, **kwargs
        )

    def get_by_text(
        self,
        text: Any,
        *,
        description: str | None = None,
        fallback: str | None = None,
        **kwargs: Any,
    ):
        """按可见文本返回定位器（自愈开时透传 description/fallback）。"""
        return self._call_page_locator(
            "get_by_text", text, description=description, fallback=fallback, **kwargs
        )

    def get_by_alt_text(
        self,
        text: Any,
        *,
        description: str | None = None,
        fallback: str | None = None,
        **kwargs: Any,
    ):
        """按图片 alt 文本返回定位器（自愈开时透传 description/fallback）。"""
        return self._call_page_locator(
            "get_by_alt_text", text, description=description, fallback=fallback, **kwargs
        )

    def get_by_title(
        self,
        text: Any,
        *,
        description: str | None = None,
        fallback: str | None = None,
        **kwargs: Any,
    ):
        """按 title 属性返回定位器（自愈开时透传 description/fallback）。"""
        return self._call_page_locator(
            "get_by_title", text, description=description, fallback=fallback, **kwargs
        )

    def get_by_test_id(
        self,
        test_id: Any,
        *,
        description: str | None = None,
        fallback: str | None = None,
        **kwargs: Any,
    ):
        """按 data-testid 返回定位器（自愈开时透传 description/fallback）。"""
        return self._call_page_locator(
            "get_by_test_id", test_id, description=description, fallback=fallback, **kwargs
        )

    def _warn_healing_kwargs_ignored(self, selector: str) -> None:
        """关闭自愈时增强参数被忽略——只告警一次，说明原因与出路。"""
        if self._healing_kwargs_warned:
            return
        self._healing_kwargs_warned = True
        logger.warning(
            "当前 page 不支持自愈增强参数（原生 Page）：已忽略 description/fallback"
            "（首次出现在 selector=%r）。需要自愈请注入 healing_page；这是"
            "「关闭自愈=原生行为」的预期语义。",
            selector,
        )

    @staticmethod
    def _native(locator: Any) -> Any:
        """解包为原生 Locator：HealingLocator 有 ``native`` 属性，原生 Locator 原样返回。"""
        return getattr(locator, "native", locator)

    def expect_text(self, text: str, *, timeout_ms: float | None = None) -> None:
        """断言当前页面包含指定文案。

        **刻意不自愈**：断言失败即失败——把"文案变了"当定位问题修，属于改写预期
        （`docs/architecture.md` 的风险边界：禁止为通过而通过）。本方法只负责
        把 HealingLocator 解包成原生 Locator，绕开 Playwright ``expect()``
        对代理对象的 ``ValueError: Unsupported type``。
        """
        from playwright.sync_api import expect  # 惰性导入：本模块可在无浏览器环境被单测导入

        body = self.page.locator("body")
        expect(self._native(body)).to_contain_text(text, timeout=timeout_ms)

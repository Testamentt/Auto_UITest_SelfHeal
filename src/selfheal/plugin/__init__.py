# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""插件装配层（D19）：把「自愈插件」装配成对 POM 可直接使用的对象。

**阶段 5 PEP 562 懒导出**：
- 顶层严禁急切导入 `healing_page`（否则 pytest 加载 `pytest11 = "selfheal.plugin.pytest_plugin"`
  时，在休眠态下就会把 `agent` / `knowledge` / `engine` / `reporting` 全部拉入 `sys.modules`）；
- `from selfheal.plugin import HealingPage, HealingFrameLocator` 通过 `__getattr__` 保持 100% 兼容。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from selfheal.plugin.healing_page import HealingFrameLocator, HealingPage

__all__ = ["HealingFrameLocator", "HealingPage"]


def __getattr__(name: str) -> Any:
    if name in ("HealingPage", "HealingFrameLocator"):
        from selfheal.plugin import healing_page

        return getattr(healing_page, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

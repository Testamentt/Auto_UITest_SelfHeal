# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""自愈定位器 —— 引擎层原语（见 docs/decisions.md D5 / D6；装配层在 plugin/）。

**分层位置（D19）**：本模块只提供 engine 原语——`HealingLocator`（动作包装 + 链式
重放）、`HealingFailedError`、链式常量与 `_safe_close`。import 仅允许
`contracts`（中立 DTO）+ engine 内部（`popup_guard` / `smart_wait`）+ `config`；
**不再** import agent / knowledge / reporting——装配这些上层的职责已上移到
`selfheal/plugin/healing_page.py`（`HealingPage` = 插件组合根）。因此
`import selfheal.engine.healing_locator` 不会在 import 期拉起整个 Agent 层。
编排器依赖改用本模块的窄 Protocol `HealRunner`（结构化类型），engine 无需知道其实现。

设计要点：
- **接口兼容代理**：`HealingLocator` 与 Playwright 的 Locator 接口兼容，面向 Page/Locator
  接口编写的 POM 代码，开 / 关自愈都能运行（POM 无缝切换）。
- **只拦截小集合动作 + 链式定位**：HEALABLE 动作包"失败→自愈→重试"；链式定位
  （locator()/first/nth/filter/get_by_* 等）递归包裹并记录链操作，自愈后重放整条链
  （链式调用同样具备自愈能力）。其余 API 原样透传。
- **可开关、零侵入**：enabled=False 时动作直通、不做任何修复，行为等同原生（插件式开关）。
- **兜底（D6）**：AI 不确定时按 on_uncertain 处理——use_fallback（默认）/ pause（仅交互模式）/ fail。

Playwright 为运行期可选依赖：TimeoutError 导入做了降级，保证本模块可在无浏览器环境被单元测试导入。
"""

from __future__ import annotations

import contextlib
import fnmatch
import logging
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from selfheal.config import HealingConfig
from selfheal.contracts import (
    CallSite,
    FailureContext,
    HealOutcome,
    LocatorKind,
    LocatorSpec,
    encode_pattern_value,
    is_skipped_frame,
    normalize_frame_chain,
    resolve_playwright_locator,
)
from selfheal.engine.popup_guard import PopupGuard
from selfheal.engine.smart_wait import wait_until_stable as _wait_until_stable

if TYPE_CHECKING:  # 仅类型检查时导入
    from playwright.sync_api import Locator, Page

logger = logging.getLogger(__name__)


class HealRunner(Protocol):
    """engine 层对自愈编排器的最小依赖面（D19：窄接口替代 import agent 的类型）。

    由 `agent.orchestrator.SelfHealOrchestrator` 结构化满足（无需显式继承）；
    测试里的编排器替身同样满足。engine 只关心这三件事：跑一次闭环、提交 / 丢弃暂存修复。
    """

    def run(
        self,
        original_selector: str,
        description: str | None = None,
        failure: FailureContext | None = None,
        use_knowledge: bool = True,
        action: str | None = None,
    ) -> HealOutcome:
        """执行一次完整自愈闭环，返回结果（action 供候选可交互性取舍）。"""
        ...

    def commit_pending(self, attempt_id: str) -> None:
        """重试验证成功后沉淀暂存的修复。"""
        ...

    def discard_pending(self, attempt_id: str | None) -> None:
        """显式丢弃一条不会被 commit 的暂存。"""
        ...

    def record_escalation(
        self, original_selector: str, description: str | None = None, round_no: int = 1
    ) -> None:
        """轮次耗尽时记录「需人工接手」（可选实现：单测替身可省略，engine 用 getattr 探测）。"""
        ...


# 运行期可选依赖 playwright：未安装时降级，使纯逻辑单测可导入本模块
try:  # pragma: no cover - 取决于运行环境是否安装 playwright
    from playwright.sync_api import FrameLocator as _PWFrameLocator
    from playwright.sync_api import TimeoutError as _PWTimeoutError
except ImportError:  # pragma: no cover
    _PWFrameLocator = None
    _PWTimeoutError = None


# 自愈失败的兜底基类：同时继承 Playwright 的 TimeoutError 与内置 TimeoutError——
# 开启自愈前，同一调用抛的是 Playwright TimeoutError（POM 通常 catch 它），smart_wait 等
# 路径抛的是内置 TimeoutError。若这里退化成裸 Exception，`except TimeoutError` 会在
# 开/关自愈两种模式下表现不一致；两者都继承后，两种写法都能捕获，
# 原始异常仍经 `raise ... from`/`__context__` 保留因果。
_HealingFailedBases: tuple[type[BaseException], ...] = (
    (_PWTimeoutError, TimeoutError) if _PWTimeoutError is not None else (TimeoutError,)
)


class HealingFailedError(*_HealingFailedBases):  # type: ignore[misc]
    """自愈失败且无可用兜底时抛出，携带诊断报告（兼容 TimeoutError 语义）。"""


class _ProbeTimeout(*_HealingFailedBases):  # type: ignore[misc]
    """快速探测判定"目标当下不可用"。

    继承链与 `HealingFailedError` 相同（Playwright TimeoutError + 内置 TimeoutError），
    因此：
    - `_is_timeout_error()` 视其为超时（它确实是"等待目标可用超时"的语义），
      **自愈触发条件与"等满超时后"完全一致**；
    - 若它意外冒泡到用户代码，`except TimeoutError` 仍能捕获（与原生超时一致）。

    但请注意：它**不是** Playwright 原生 `TimeoutError` 实例，`failure_type` 报的是本类名
    （`_ProbeTimeout`）。诊断侧对此有区分价值（"是我们主动探测判定的"vs"原生等满超时"），
    归因不必与原生完全同形——如需要统一口径，看 `failure.message`（以「快速探测：」开头）。
    """


def _safe_close(obj) -> None:
    """best-effort 关闭带 close() 的对象（engine 层自持，避免为释放资源反向依赖 agent 层）。"""
    close = getattr(obj, "close", None)
    if close is None:
        return
    try:
        close()
    except Exception as exc:  # noqa: BLE001 - 资源释放失败不阻断业务收口
        logger.warning("best-effort 关闭 %s 失败: %s", type(obj).__name__, exc)


def _is_timeout_error(exc: BaseException) -> bool:
    """判定是否为 Playwright 定位/等待超时（自愈的触发条件）。

    优先按 playwright TimeoutError 实例判断；类名粗判（"Timeout" in name）仅作
    无 playwright 环境下的兜底（已知风险：自定义异常类名含 Timeout 会误触发自愈，
    影响面小：最多多跑一轮闭环，随后按结果正常处理）。
    """
    if _PWTimeoutError is not None and isinstance(exc, _PWTimeoutError):
        return True
    return "Timeout" in type(exc).__name__  # 兜底：无 playwright 时按类名粗判


def _interactive() -> bool:
    """是否处于可交互终端（pause 模式仅在此生效，CI 中恒为 False）。"""
    try:
        return sys.stdin.isatty()
    except Exception:  # noqa: BLE001 - stdin 被重定向或关闭时视为非交互终端
        return False


def _normalize_description(description: Any) -> str | None:
    """规整自愈意图描述为 str | None（兼容误传 re.Pattern 等非 str 对象，防下游 .strip() 崩溃）。"""
    if description is None:
        return None
    if isinstance(description, re.Pattern):
        text = description.pattern.strip()
        return text or None
    if isinstance(description, str):
        return description
    text = str(description).strip()
    return text or None


def _split_role_description_args(
    description: Any,
    aria_description: Any,
    kwargs: dict[str, Any],
) -> tuple[str | None, dict[str, Any]]:
    """区分 get_by_role 的自愈意图描述与 Playwright 原生 ARIA description 参数。

    - 显式传 `aria_description`：透传给 Playwright `description=`，同时保留自愈 `description`；
    - 未传 `aria_description` 但把 `re.Pattern` 误传给 `description`：按 Playwright 原生 ARIA 正则透传，
      避免下游启发式对 `re.Pattern` 调用 `.strip()` 崩溃；
    - 其余情形（普通 str / None）：维持既有自愈描述语义。
    """
    pw_kwargs = dict(kwargs)
    if aria_description is not None:
        pw_kwargs["description"] = aria_description
        return _normalize_description(description), pw_kwargs
    if isinstance(description, re.Pattern):
        pw_kwargs["description"] = description
        return None, pw_kwargs
    return _normalize_description(description), pw_kwargs


# --- 链式定位：自愈目标的两档语义 ---
# 引入新 selector 的链环（locator()/get_by_* 等）会成为"叶子修复目标"；
# 纯定位操作（first/last/nth/filter）沿用父目标，只进 chain_ops 用于描述与重放。
# frame_locator 刻意不在其中：跨 iframe 自愈当前不支持，保持原生透传。
CHAIN_SELECTOR_METHODS = frozenset(
    {
        "locator",
        "get_by_role",
        "get_by_text",
        "get_by_label",
        "get_by_placeholder",
        "get_by_alt_text",
        "get_by_title",
        "get_by_test_id",
    }
)
CHAIN_POSITIONAL_METHODS = frozenset({"nth", "filter"})
CHAIN_PROPERTIES = frozenset({"first", "last"})
CHAIN_METHODS = CHAIN_SELECTOR_METHODS | CHAIN_POSITIONAL_METHODS

# auto_description 的链提示只保留最近几层（防描述过长稀释 L2 词元 / L3 embedding）；
# 注意截断只影响描述，_replay_chain 重放始终全量（正确性依赖）。
CHAIN_HINT_LIMIT = 3

# 判定 Locator 形态的核心方法（区分真实/假 Locator 与 FrameLocator/标量）
_LOCATOR_API = ("locator", "nth", "click")

# 不要求元素"当前可交互"的动作（快速探测的可交互性口径）。
# `set_input_files` 对 display:none 的 <input type=file> 同样可用——若按"必须可见"探测，
# 会把隐藏上传框误判为不可用并触发多余自愈。其余 HEALABLE 动作都要求可交互。
#
# **与 agent 层 `context._ACTIONS_WITHOUT_ACTIONABILITY` 同义但各自独立**：engine 不许
# import agent（分层铁律，见 D19 与 test_layering）。两处都收窄到同一单一集合，改动需同步。
_ACTIONS_WITHOUT_ACTIONABILITY = frozenset({"set_input_files"})


def _action_requires_actionability(action: str | None) -> bool:
    """该动作是否要求元素**当前可交互**（None = 未知来源 → 不要求）。"""
    return action is not None and action not in _ACTIONS_WITHOUT_ACTIONABILITY


def _is_locator_like(result: Any) -> bool:
    """链操作结果是否是可自愈的 Locator 形态（排除 FrameLocator 与标量）。"""
    if result is None or isinstance(result, (str, bytes, int, float, bool, list, dict, tuple)):
        return False
    if _PWFrameLocator is not None and isinstance(result, _PWFrameLocator):
        return False
    return all(hasattr(result, m) for m in _LOCATOR_API)


_SELFHEAL_PKG_DIR = str(Path(__file__).resolve().parents[1]).replace("\\", "/")
_REPO_ROOT = Path(__file__).resolve().parents[3]
_PYTEST_STAGE_RE = re.compile(r"\s+\((?:setup|call|teardown)\)$")
_SKIPPED_PATH_FRAGMENTS = ("/_pytest/", "/pytest/", "/pluggy/", "/importlib/", "<frozen ")


def _normalize_frame_file(raw_path: str) -> str:
    norm = raw_path.replace("\\", "/")
    try:
        return Path(raw_path).resolve().relative_to(_REPO_ROOT).as_posix()
    except Exception:  # noqa: BLE001 - 仓外路径或虚拟路径保持归一化 POSIX 串
        return norm


def _should_skip_frame(frame) -> bool:
    code = frame.f_code
    if is_skipped_frame(code):
        return True
    norm = code.co_filename.replace("\\", "/")
    if norm == _SELFHEAL_PKG_DIR or norm.startswith(_SELFHEAL_PKG_DIR + "/"):
        return True
    if "/src/selfheal/" in norm:
        return True
    return any(frag in norm for frag in _SKIPPED_PATH_FRAGMENTS)


def _capture_call_site() -> CallSite | None:
    """使用 sys._getframe(1) 手动沿 f_back 定位首个业务调用帧（零 linecache 磁盘 I/O）。"""
    frame = None
    try:
        frame = sys._getframe(1)
        while frame is not None:
            if not _should_skip_frame(frame):
                self_obj = frame.f_locals.get("self")
                cls_name = (
                    type(self_obj).__name__
                    if self_obj is not None
                    and type(self_obj).__name__
                    not in ("HealingLocator", "HealingPage", "HealingFrameLocator")
                    else None
                )
                return CallSite(
                    file=_normalize_frame_file(frame.f_code.co_filename),
                    line=int(frame.f_lineno),
                    function=frame.f_code.co_name,
                    class_name=cls_name,
                )
            frame = frame.f_back
        return None
    except Exception:  # noqa: BLE001 - 栈采集失败不阻断定位主路径
        return None
    finally:
        del frame


def _resolve_test_nodeid(explicit: str | None) -> str | None:
    """获取当前 pytest nodeid：优先显式注入，否则静默清洗 PYTEST_CURRENT_TEST。

    注意：PYTEST_CURRENT_TEST 兜底在 pytest-xdist 多进程 worker 下彼此隔离，
    但不适用于同进程多线程或 asyncio 并发场景。
    """
    if explicit:
        return explicit
    raw = os.environ.get("PYTEST_CURRENT_TEST")
    if not raw:
        return None
    cleaned = _PYTEST_STAGE_RE.sub("", raw.strip())
    return cleaned or None


def _build_chain_spec_op(name: str, args: tuple, kwargs: dict) -> dict[str, Any] | None:
    if name in ("first", "last"):
        return {"op": name}
    if name == "nth":
        idx = args[0] if args else kwargs.get("index")
        if idx is not None:
            return {"op": "nth", "index": int(idx)}
        return None
    if name == "locator" and args:
        safe_opts: dict[str, Any] = {}
        for k, v in kwargs.items():
            if v is None:
                continue
            if k in ("has", "has_not"):
                safe_opts[k] = "*"
            else:
                safe_opts[k] = encode_pattern_value(v)
        op: dict[str, Any] = {"op": "locator", "value": str(args[0])}
        if safe_opts:
            op["options"] = safe_opts
        return op
    if name in {
        "get_by_role",
        "get_by_text",
        "get_by_label",
        "get_by_placeholder",
        "get_by_alt_text",
        "get_by_title",
        "get_by_test_id",
    }:
        kind_map = {
            "get_by_role": "role",
            "get_by_text": "text",
            "get_by_label": "label",
            "get_by_placeholder": "placeholder",
            "get_by_alt_text": "alt_text",
            "get_by_title": "title",
            "get_by_test_id": "testid",
        }
        val = args[0] if args else ""
        op = {"op": kind_map[name], "value": encode_pattern_value(val)}
        if kwargs:
            op["options"] = encode_pattern_value(kwargs)
        return op
    if name == "filter":
        safe_opts: dict[str, Any] = {}
        if "has_text" in kwargs and kwargs["has_text"] is not None:
            safe_opts["has_text"] = encode_pattern_value(kwargs["has_text"])
        if "has_not_text" in kwargs and kwargs["has_not_text"] is not None:
            safe_opts["has_not_text"] = encode_pattern_value(kwargs["has_not_text"])
        if "visible" in kwargs and kwargs["visible"] is not None:
            safe_opts["visible"] = bool(kwargs["visible"])
        if "has" in kwargs and kwargs["has"] is not None:
            safe_opts["has"] = "*"
        if "has_not" in kwargs and kwargs["has_not"] is not None:
            safe_opts["has_not"] = "*"
        return {"op": "filter", "options": safe_opts}
    return None


def _child_selector(name: str, args: tuple, kwargs: dict) -> str:
    """链环引入的叶子修复目标字符串（二次自愈修叶子时交给编排器做意图匹配）。

    locator(x) 直接用子 selector；get_by_* 转成可被启发式词元化的描述串。
    """
    if name == "locator":
        return str(args[0]) if args else ""
    if name == "get_by_role":
        role = str(args[0]) if args else ""
        label = str(kwargs.get("name", ""))
        return f"[role={role}]{(' ' + label) if label else ''}".strip()
    if name == "get_by_text":
        return f"text={args[0] if args else ''}"
    if name == "get_by_label":
        return f"[aria-label={args[0] if args else ''}]"
    if name == "get_by_placeholder":
        return f"[placeholder={args[0] if args else ''}]"
    if name == "get_by_alt_text":
        return f"[alt={args[0] if args else ''}]"
    if name == "get_by_title":
        return f"[title={args[0] if args else ''}]"
    if name == "get_by_test_id":
        return f"[data-testid={args[0] if args else ''}]"
    return ""


class HealingLocator:
    """带自愈能力的 Locator 代理。

    通过 __getattr__ 透传原生 Locator 的全部属性；仅当开关开启时拦截两类 API：
    - HEALABLE 动作（click/fill 等）→ 包一层"失败→自愈→重试"；
    - 链式定位（locator()/first/nth/filter/get_by_* 等）→ 递归包裹为 HealingLocator，
      记录链操作（chain_ops），自愈后可在修复的根定位器上重放整条链。

    自愈目标两档（覆盖不同断裂点）：
    - 第一次自愈修根（self._selector）+ 重放链，覆盖"根选择器断裂"；
    - 重试仍失败则第二次自愈直接修叶子（self._leaf_selector），覆盖"中段/叶子断裂"。
    """

    # 需要纳入自愈的动作方法（定位失败最可能发生处）
    HEALABLE = (
        "click",
        "dblclick",
        "fill",
        "check",
        "uncheck",
        "press",
        "select_option",
        "hover",
        "tap",
        "set_input_files",
    )

    def __init__(
        self,
        locator: Locator,
        page: Page,
        selector: str,
        cfg: HealingConfig,
        orchestrator: HealRunner | None,
        *,
        fallback: str | None = None,
        leaf_fallback: str | None = None,
        description: str | None = None,
        enabled: bool = True,
        popup_guard: PopupGuard | None = None,
        chain_ops: tuple[tuple[str, tuple, dict, bool], ...] = (),
        leaf_selector: str | None = None,
        spec: LocatorSpec | None = None,
        defined_at: CallSite | None = None,
        test_nodeid: str | None = None,
        frame_chain: tuple[str, ...] = (),
        frame_locator: Any = None,
    ):
        self._locator = locator
        self._page = page
        self._selector = selector  # 根选择器：第一次自愈修根 + 链重放用
        self._cfg = cfg
        self._orch = orchestrator
        self._fallback = fallback
        # 叶子自身显式声明的 fallback：链式定位 Round 2 修叶仅消费本字段，隔离根容器 fallback
        self._leaf_fallback = leaf_fallback
        self._description = _normalize_description(description)
        self._enabled = enabled
        self._popup_guard = popup_guard
        # 链操作记录：不可变元组，_chain 派生时拼接（天然防共享链污染）
        self._chain_ops = chain_ops
        # 叶子修复目标：最后一次引入新 selector 的链环的 selector；无则等于根选择器
        self._leaf_selector = leaf_selector or selector
        # 结构化定位器规格与归因元信息（阶段 1 链式定位器统一沿用根 defined_at）
        self._spec = spec
        self._defined_at = defined_at
        self._test_nodeid = test_nodeid
        # 阶段 5：跨 iframe 帧链（与同帧 LocatorSpec.chain 正交）与目标 FrameLocator
        self._frame_chain = normalize_frame_chain(frame_chain)
        self._frame_locator = frame_locator
        # 最近一次自愈 outcome，供 _healing_action 重试成功后 commit_pending
        self._last_heal_outcome: HealOutcome | None = None
        # pause 兜底返回的已是完整链 locator，Round 1 应直接执行动作而不再重放 _chain_ops
        self._last_resolved_complete: bool = False

    @property
    def native(self) -> Locator:
        """底层原生 Locator（逃生口）。

        本类只代理了**一部分** Locator 能力（HEALABLE 动作 + 链式定位），其余原样透传。
        但 Playwright 的模块级 `expect()` 用的是硬 `isinstance(actual, Locator)` 分支
        （`playwright/sync_api/__init__.py`），代理对象会被判为 Unsupported type 直接
        `ValueError` 抛出——断言因此必须拿原生对象：

        ```python
        expect(page.locator("#x").native).to_be_visible()
        ```

        `BasePage.expect_text()` 已内置该解包，POM 里一般不必手写。
        """
        return self._locator

    def __getattr__(self, name: str) -> Any:
        # 仅对实例上不存在的属性触发；__init__ 设置的属性不走这里。
        # 内部字段必须用 object.__getattribute__ 直接取。拷贝/序列化协议（copy.copy、
        # copy.deepcopy、pickle）会在属性表就绪前探测 `__setstate__`/`__deepcopy__` 这类
        # 协议属性，构造中途也可能被取属性；若此处写成 `self._enabled`，缺失时会再次进入
        # __getattr__ 取 `_enabled` → 无限递归（RecursionError）。缺失即按"属性不存在"抛
        # AttributeError，让 hasattr/拷贝协议走默认路径（copy 退化为 __dict__ 浅拷贝）。
        try:
            enabled = object.__getattribute__(self, "_enabled")
            raw_locator = object.__getattribute__(self, "_locator")
        except AttributeError:
            raise AttributeError(name) from None
        # 链式派生即使在 enabled=False 下也保持 HealingLocator 包装（不触发自愈），
        # 守住 D5「开关自愈 POM 零改动」：确保 .first.native / .nth(0).native / description= 在禁用态可用。
        if name in CHAIN_PROPERTIES:
            return self._chain(name, (), {}, True)
        if name in CHAIN_METHODS:
            return lambda *a, **kw: self._chain(name, a, kw)
        attr = getattr(raw_locator, name)
        if enabled and name in self.HEALABLE and callable(attr):
            return self._healing_action(name, attr)
        return attr

    def _chain(
        self,
        name: str,
        args: tuple,
        kwargs: dict,
        is_property: bool = False,
        *,
        description_override: Any = None,
        fallback_override: str | None = None,
        leaf_selector_override: str | None = None,
        spec_op_override: dict[str, Any] | None = None,
    ) -> Any:
        """执行链操作并递归包裹 Locator 返回值；FrameLocator/标量透传（跨 iframe 自愈不支持）。"""
        if is_property:
            result = getattr(self._locator, name)
        else:
            result = getattr(self._locator, name)(*args, **kwargs)
        if not _is_locator_like(result):
            return result
        new_op = (name, args, kwargs, is_property)
        if leaf_selector_override is not None:
            child_leaf = leaf_selector_override or self._leaf_selector
        elif name in CHAIN_SELECTOR_METHODS:
            child_leaf = _child_selector(name, args, kwargs) or self._leaf_selector
        else:
            child_leaf = self._leaf_selector  # 纯定位操作沿用父叶子目标
        next_spec = self._spec
        if next_spec is not None:
            spec_op = (
                spec_op_override
                if spec_op_override is not None
                else _build_chain_spec_op(name, args, kwargs)
            )
            if spec_op is not None:
                next_spec = next_spec.with_chain_op(spec_op)
        # 根 fallback 与叶子 fallback 隔离：引入新叶子选择器时重置 _leaf_fallback，仅接收叶子显式声明值
        if name in CHAIN_SELECTOR_METHODS:
            next_leaf_fallback = fallback_override
        else:
            next_leaf_fallback = (
                fallback_override if fallback_override is not None else self._leaf_fallback
            )
        norm_desc = (
            _normalize_description(description_override)
            if description_override is not None
            else self._description
        )
        return HealingLocator(
            result,
            self._page,
            self._selector,  # 根选择器不变：第一次自愈修根 + 重放链
            self._cfg,
            self._orch,
            fallback=self._fallback,
            leaf_fallback=next_leaf_fallback,
            description=norm_desc,
            enabled=self._enabled,
            popup_guard=self._popup_guard,
            chain_ops=self._chain_ops + (new_op,),
            leaf_selector=child_leaf,
            spec=next_spec,
            defined_at=self._defined_at,  # 阶段 1 链式定位器统一归因到根构造点
            test_nodeid=self._test_nodeid,
            frame_chain=self._frame_chain,  # 阶段 5：链式派生保留所属 iframe 帧链
            frame_locator=self._frame_locator,
        )

    def locator(
        self,
        selector_or_locator: Any,
        *,
        description: Any = None,
        fallback: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """显式代理子定位器链（兼容 str/Locator 首参解包 .native、description/fallback 覆写与 has/has_not 解包）。"""
        raw_target = getattr(selector_or_locator, "native", selector_or_locator)
        unwrapped = dict(kwargs)
        for key in ("has", "has_not"):
            if key in unwrapped and unwrapped[key] is not None:
                unwrapped[key] = getattr(unwrapped[key], "native", unwrapped[key])
        if isinstance(selector_or_locator, str):
            leaf_override = None
            spec_op_override = None
        else:
            leaf_override = (
                selector_or_locator._leaf_selector
                if isinstance(selector_or_locator, HealingLocator)
                else self._leaf_selector
            )
            spec_opts: dict[str, Any] = {"has": "*"}
            for k, v in unwrapped.items():
                if v is None:
                    continue
                spec_opts[k] = "*" if k in ("has", "has_not") else encode_pattern_value(v)
            spec_val = (
                selector_or_locator._selector
                if isinstance(selector_or_locator, HealingLocator)
                else "*"
            )
            spec_op_override = {"op": "locator", "value": spec_val, "options": spec_opts}
        return self._chain(
            "locator",
            (raw_target,),
            unwrapped,
            description_override=description,
            fallback_override=fallback,
            leaf_selector_override=leaf_override,
            spec_op_override=spec_op_override,
        )

    def get_by_role(
        self,
        role: Any,
        *,
        description: Any = None,
        aria_description: Any = None,
        fallback: str | None = None,
        **kwargs: Any,
    ) -> Any:
        desc_override, pw_kwargs = _split_role_description_args(
            description, aria_description, kwargs
        )
        return self._chain(
            "get_by_role",
            (role,),
            pw_kwargs,
            description_override=desc_override,
            fallback_override=fallback,
        )

    def get_by_text(
        self,
        text: Any,
        *,
        description: Any = None,
        fallback: str | None = None,
        **kwargs: Any,
    ) -> Any:
        return self._chain(
            "get_by_text",
            (text,),
            kwargs,
            description_override=description,
            fallback_override=fallback,
        )

    def get_by_label(
        self,
        text: Any,
        *,
        description: Any = None,
        fallback: str | None = None,
        **kwargs: Any,
    ) -> Any:
        return self._chain(
            "get_by_label",
            (text,),
            kwargs,
            description_override=description,
            fallback_override=fallback,
        )

    def get_by_placeholder(
        self,
        text: Any,
        *,
        description: Any = None,
        fallback: str | None = None,
        **kwargs: Any,
    ) -> Any:
        return self._chain(
            "get_by_placeholder",
            (text,),
            kwargs,
            description_override=description,
            fallback_override=fallback,
        )

    def get_by_alt_text(
        self,
        text: Any,
        *,
        description: Any = None,
        fallback: str | None = None,
        **kwargs: Any,
    ) -> Any:
        return self._chain(
            "get_by_alt_text",
            (text,),
            kwargs,
            description_override=description,
            fallback_override=fallback,
        )

    def get_by_title(
        self,
        text: Any,
        *,
        description: Any = None,
        fallback: str | None = None,
        **kwargs: Any,
    ) -> Any:
        return self._chain(
            "get_by_title",
            (text,),
            kwargs,
            description_override=description,
            fallback_override=fallback,
        )

    def get_by_test_id(
        self,
        test_id: Any,
        *,
        description: Any = None,
        fallback: str | None = None,
        **kwargs: Any,
    ) -> Any:
        return self._chain(
            "get_by_test_id",
            (test_id,),
            kwargs,
            description_override=description,
            fallback_override=fallback,
        )

    def filter(
        self,
        *,
        description: Any = None,
        fallback: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """显式代理 filter()：透传 Playwright 前自动解包 has / has_not 的 .native。"""
        unwrapped = dict(kwargs)
        for key in ("has", "has_not"):
            if key in unwrapped and unwrapped[key] is not None:
                unwrapped[key] = getattr(unwrapped[key], "native", unwrapped[key])
        return self._chain(
            "filter",
            (),
            unwrapped,
            description_override=description,
            fallback_override=fallback,
        )

    def and_(
        self,
        other: Any,
        *,
        description: Any = None,
        fallback: str | None = None,
    ) -> Any:
        """显式代理 Playwright and_()：自动解包 other.native 并重新包装为 HealingLocator。"""
        raw_other = getattr(other, "native", other)
        other_val = other._selector if isinstance(other, HealingLocator) else "*"
        return self._chain(
            "and_",
            (raw_other,),
            {},
            description_override=description,
            fallback_override=fallback,
            spec_op_override={"op": "and_", "value": other_val, "options": {"has": "*"}},
        )

    def or_(
        self,
        other: Any,
        *,
        description: Any = None,
        fallback: str | None = None,
    ) -> Any:
        """显式代理 Playwright or_()：自动解包 other.native 并重新包装为 HealingLocator。"""
        raw_other = getattr(other, "native", other)
        other_val = other._selector if isinstance(other, HealingLocator) else "*"
        return self._chain(
            "or_",
            (raw_other,),
            {},
            description_override=description,
            fallback_override=fallback,
            spec_op_override={"op": "or_", "value": other_val, "options": {"has": "*"}},
        )

    def _replay_chain(self, root_locator: Any, action_name: str, args: tuple, kwargs: dict) -> Any:
        """在修复后的根定位器上重放整条链操作 + 叶子动作（property 走 getattr、method 走调用）。

        链式重放使用探测预算作为**短超时**（`probe.timeout_ms`），让"修根没救回"
        快速暴露并转去修叶子，而不是先白等一个完整默认超时（链式场景实测 -32s 的主因）。
        调用方传入的显式 `timeout` 优先（用户显式控制时不覆盖）。
        """
        target = root_locator
        for op_name, op_args, op_kwargs, is_property in self._chain_ops:
            if is_property:
                target = getattr(target, op_name)
            else:
                target = getattr(target, op_name)(*op_args, **op_kwargs)
        short = self._replay_timeout_ms()
        if short is not None and "timeout" not in kwargs:
            kwargs = {**kwargs, "timeout": short}
        return getattr(target, action_name)(*args, **kwargs)

    def _chain_hint(self) -> str:
        """把链操作格式化为自然语言（仅保留最近 CHAIN_HINT_LIMIT 层，防描述稀释意图）。

        注意：截断只影响描述文本，_replay_chain 重放始终全量（正确性依赖）。
        """
        ops = list(self._chain_ops)
        if not ops:
            return ""
        truncated = len(ops) > CHAIN_HINT_LIMIT
        recent = ops[-CHAIN_HINT_LIMIT:]
        text = "、".join(self._format_op(*op) for op in recent)
        if truncated:
            text = f"…{text}"
        return f"（经过 {text} 后的元素）"

    @staticmethod
    def _format_op(name: str, args: tuple, kwargs: dict, is_property: bool) -> str:
        if is_property:
            return name
        arg_str = ", ".join(repr(a) for a in args)
        kw_str = ", ".join(f"{k}={v!r}" for k, v in kwargs.items())
        body = arg_str
        if kw_str:
            body = f"{body}{', ' if body else ''}{kw_str}"
        return f"{name}({body})"

    def _build_auto_description(self, selector: str) -> str:
        """无用户描述时自动生成定位意图描述（优先提取干净意图词，不含英文属性壳）。"""
        if self._spec is not None:
            intent = self._spec.intent_text()
            if intent:
                return intent
        url = ""
        with contextlib.suppress(Exception):
            url = self._page.url
        return f"元素{selector!r}，位于{url or '当前页面'}{self._chain_hint()}"

    def _healing_action(self, name: str, action: Callable) -> Callable:
        """把原生动作包成：探测/等待 → 失败（超时）→ 自愈 → 用新定位器重试。"""

        def wrapped(*args: Any, **kwargs: Any) -> Any:
            self._wait_before_action()  # 动作前可选的短稳等待（best-effort，失败不阻塞）
            # 快速探测——目标此刻是否可用。不可用则**立刻**进自愈，不必等满默认超时，
            # 把单条失效的代价从 ~30s 降到 ~probe.timeout_ms。探测通过则完全走原路径。
            probe_exc = self._probe_target(
                name,
                explicit_timeout=kwargs.get("timeout"),
                force=bool(kwargs.get("force")),
            )
            if probe_exc is None:
                return self._run_action_with_healing(name, action, args, kwargs, trigger=None)
            logger.info(
                "自愈快速探测未通过（%s 内未就绪），跳过默认超时直接进入自愈：%s",
                f"{self._cfg.probe.timeout_ms}ms",
                probe_exc,
            )
            return self._run_action_with_healing(name, action, args, kwargs, trigger=probe_exc)

        wrapped.__name__ = name
        wrapped.__doc__ = f"自愈包装动作 {name}：探测/失败（超时）→ 自愈 → 重试。"
        return wrapped

    def _probe_target(
        self,
        action_name: str | None = None,
        *,
        explicit_timeout: float | None = None,
        force: bool = False,
    ) -> BaseException | None:
        """自愈触发前的快速探测（`healing.probe`）。

        Returns:
            None：探测通过（目标在探测预算内可用）→ 调用方走原生动作；
            异常实例：探测未通过 → 调用方把它当作"触发自愈的原因"，直接进自愈闭环。

        **核心收益**：选择器失效（UI 改版）时原生动作要白等满默认超时（30s）才抛错；
        探测把这段等待压到 `probe.timeout_ms`（默认 2.5s），单条失效步骤 ~30s → ~2.5s。

        **不改变结论，只改变到达结论的速度**：
        - 探测通过 → 走原生动作，与未开启探测完全一致；
        - 探测未通过 → 走自愈闭环，与"等满超时后"的路径完全一致（兜底/回滚语义不变）。

        **不误杀"稍后渲染"**：判定用 `wait_for(...)` 在探测预算内**等待**，而不是 `count()`
        一次性判死——慢加载元素在预算内出现即视为可用，原生动作照常执行。

        **尊重调用方显式控制**：传了 `force=True` 时只等 `attached`；显式指定了长
        `timeout`（大于 `probe.timeout_ms` 或 `<= 0` 不超时）时跳过短探测交原生动作处理。

        判定口径：
        - `count == 0` → 预算内等 `state`（要求可交互时 `visible`，否则 `attached`）；
        - `count == 1` 且动作要求可交互 → 预算内等 `visible`（存在但被隐藏/覆盖，原生同样超时）；
        - `count > 1` → **返回 None（探测通过）**，交原生动作按 strict-mode 原语义报错。
          多命中是"选择器写得过宽"（编程错误），不是"元素暂时不可用"；提前自愈会掩盖它。

        任何**非超时类**异常（页面已关闭 / 定位器非法）一律视为探测通过，交原生动作抛真正
        的错误——探测只负责提前发现不可用，不负责替换原生错误语义。
        关闭探测（`probe.enabled=false`）或未开启自愈时恒返回 None（零回归）。
        """
        probe = getattr(self._cfg, "probe", None)
        if not self._enabled or probe is None or not probe.enabled:
            return None
        timeout_ms = probe.timeout_ms
        if explicit_timeout is not None and not isinstance(explicit_timeout, bool):
            try:
                explicit_val = float(explicit_timeout)
            except (TypeError, ValueError):
                explicit_val = None
            if explicit_val is not None:
                if explicit_val <= 0 or explicit_val > timeout_ms:
                    return None  # 尊重显式长超时或不限时设置，不提前抢跑自愈
                timeout_ms = max(1, int(explicit_val))
        requires_actionability = False if force else _action_requires_actionability(action_name)
        try:
            # 探测目标是**动作真正作用的那个 locator**：链式定位时是整条链解析出的叶子
            # （`self._locator` 已是链末端），不是根——"根存在但叶子失效"正是链式自愈要救的场景，
            # 只看根会让这类失败照旧等满 30s（链式场景实测 32s）。
            target = self._locator
            count = target.count()
            if count > 1:
                return None  # 见 docstring：strict-mode 属编程错误，不提前自愈
            if count == 0 or requires_actionability:
                target.wait_for(
                    state="visible" if requires_actionability else "attached",
                    timeout=timeout_ms,
                )
            return None
        except Exception as exc:  # noqa: BLE001 - 探测自身失败不等于目标不可用
            if _is_timeout_error(exc):
                return _ProbeTimeout(
                    f"快速探测：元素在 {timeout_ms}ms 内未就绪"
                    f"（selector={self._leaf_selector!r}）：{exc}"
                )
            # 非超时类（页面已关闭 / strict-mode 等）：交原生动作抛真正的错误
            logger.debug("快速探测跳过（非超时异常，回退原生等待）", exc_info=True)
            return None

    def _is_popup_guard_blocked(self) -> bool:
        """dry_run 或高风险页豁免命中时禁止执行任何清弹窗 DOM 交互（D1 风控铁律）。"""
        if getattr(self._cfg, "dry_run", False):
            return True
        patterns = getattr(self._cfg, "exclude_url_patterns", None) or ()
        if not patterns:
            return False
        url = ""
        with contextlib.suppress(Exception):
            url = str(getattr(self._page, "url", "") or "")
        if not url:
            return False
        return any(fnmatch.fnmatch(url, pattern) for pattern in patterns)

    def _run_action_with_healing(
        self,
        name: str,
        action: Callable,
        args: tuple,
        kwargs: dict,
        trigger: BaseException | None,
    ) -> Any:
        """执行动作；失败（或由 `trigger` 预判失败）时走「自愈 → 重试」链路。

        `trigger` 非 None 表示快速探测已判定目标不可用：不再白等原生超时，直接进自愈。
        自愈失败时的兜底语义与"等满超时后自愈失败"完全一致（`_resolve_uncertain`）。
        """
        if trigger is None:
            try:
                return action(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - 需甄别超时后决定自愈或上抛
                if not _is_timeout_error(exc):
                    raise
                trigger = exc
        # 先尝试清除弹窗（"被遮挡"类失败的高频根因）；dry_run / 高风险豁免页严禁清弹窗交互
        if (
            self._popup_guard is not None
            and not self._is_popup_guard_blocked()
            and self._popup_guard.dismiss_if_present()
        ):
            retry_probe_exc = self._probe_target(
                name,
                explicit_timeout=kwargs.get("timeout"),
                force=bool(kwargs.get("force")),
            )
            if retry_probe_exc is None:
                try:
                    return action(*args, **kwargs)
                except Exception as retry_exc:  # noqa: BLE001 - 非超时异常直接上抛，仅超时继续自愈
                    if not _is_timeout_error(retry_exc):
                        raise
                    trigger = retry_exc
                    logger.debug("清弹窗后重试仍超时，继续走自愈闭环", exc_info=True)
            else:
                trigger = retry_probe_exc
                logger.debug(
                    "清弹窗后快速探测仍未就绪，跳过二次默认超时继续走自愈闭环：%s",
                    retry_probe_exc,
                )
        # 第一次自愈：修根（self._selector）+ 重放整条链，覆盖"根选择器断裂"
        invoked_at = _capture_call_site()
        active_nodeid = _resolve_test_nodeid(self._test_nodeid)
        excluded_selectors: set[str] = set()
        try:
            relocated = self._heal_and_resolve(
                trigger,
                action=name,
                round_no=1,
                invoked_at=invoked_at,
                test_nodeid=active_nodeid,
            )
        except HealingFailedError:
            # 高风险页豁免 / dry_run 属主动策略拦截，并非自愈耗尽，不误记 rounds_exhausted
            last_cause = getattr(self._last_heal_outcome, "root_cause", None)
            if last_cause not in ("high_risk_page_excluded", "dry_run"):
                self._record_escalation(
                    round_no=1, invoked_at=invoked_at, test_nodeid=active_nodeid
                )
            raise
        try:
            if self._last_resolved_complete:
                result = getattr(relocated, name)(*args, **kwargs)
            else:
                result = self._replay_chain(relocated, name, args, kwargs)
        except Exception as retry_exc:  # noqa: BLE001 - 自愈后的选择器仍失败
            stale_outcome = self._last_heal_outcome  # 下面会被第二次闭环覆盖或丢弃
            self._report_reuse_failure(retry_exc)
            if not _is_timeout_error(retry_exc):
                self._discard_last_pending()
                raise
            # 首轮已显式丢弃暂存：后续若不走第二轮或第二轮抛错，绝不让首轮暂存滞留 _pending
            self._discard_last_pending()
            stale_cause = getattr(stale_outcome, "root_cause", None)
            # 高风险页豁免 / dry_run 属主动策略拦截：即使 fallback 失败也不得误记升级或进入 Round 2
            if stale_cause in ("high_risk_page_excluded", "dry_run"):
                raise
            # 仅非链式定位（首轮与次轮直接作用同一目标）才排除首轮已失败定位器；
            # 链式定位首轮失败在「根 + 重放链」上，首轮修出的定位器本身可能正是目标叶子，次轮修叶时不得误杀。
            if not self._chain_ops and stale_outcome is not None and stale_outcome.new_selector:
                excluded_selectors.add(stale_outcome.new_selector)
            # 无链式定位且首轮已走 fallback（未修出新选择器）→ 第二轮会原地重跑同一失败，直接收口
            if not self._chain_ops and (stale_outcome is None or not stale_outcome.success):
                self._record_escalation(
                    round_no=1, invoked_at=invoked_at, test_nodeid=active_nodeid
                )
                raise
            # 修根没救回（典型：根本来就没坏，坏的是叶子）→ 立刻转去修叶子，
            # 不必再等一次完整超时。这与"等满超时再修叶子"结论相同，只是更快到。
            logger.info("修根后重放仍失败，直接进入叶子修复（跳过二次默认超时）：%s", retry_exc)
            # 第二次自愈：跳过知识缓存 + 排除首轮已失败定位器；仅在存在子链时置 leaf=True，
            # 非链式语义定位器保留 self._spec 以守住 locator_kind 与真自愈 verified 判定准确。
            use_leaf = bool(self._chain_ops)
            try:
                relocated2 = self._heal_and_resolve(
                    retry_exc,
                    use_knowledge=False,
                    leaf=use_leaf,
                    action=name,
                    round_no=2,
                    invoked_at=invoked_at,
                    test_nodeid=active_nodeid,
                    excluded_selectors=frozenset(excluded_selectors),
                )
            except HealingFailedError:
                # 第二轮仍给不出可用定位（无 fallback）→ 轮次耗尽，升级人工（豁免/dry_run 除外）
                last_cause2 = getattr(self._last_heal_outcome, "root_cause", None)
                if last_cause2 not in ("high_risk_page_excluded", "dry_run"):
                    self._record_escalation(
                        round_no=2, leaf=use_leaf, invoked_at=invoked_at, test_nodeid=active_nodeid
                    )
                raise
            try:
                result = getattr(relocated2, name)(*args, **kwargs)
            except Exception as action_exc:  # noqa: BLE001 - 修复后的定位器仍不可用
                round2_outcome = self._last_heal_outcome
                if round2_outcome is not None and round2_outcome.new_selector:
                    excluded_selectors.add(round2_outcome.new_selector)
                self._report_reuse_failure(action_exc)
                self._discard_last_pending()
                if _is_timeout_error(action_exc):
                    self._record_escalation(
                        round_no=2, leaf=use_leaf, invoked_at=invoked_at, test_nodeid=active_nodeid
                    )
                raise
            self._commit_success()  # 二次重试成功 → 沉淀暂存的修复 & 复用正向衰减
            return result
        # Round 1 重试成功后再提交（位于 try 块外，防止提交异常触发误负反馈或二次重复执行动作）
        self._commit_success()
        return result

    def _report_reuse_failure(self, exc: BaseException | None) -> None:
        """经鸭子类型向编排器回执复用失败（engine 严禁 import agent/knowledge）。"""
        outcome = self._last_heal_outcome
        if self._orch is None or outcome is None or not outcome.reuse_id:
            return
        report = getattr(self._orch, "report_reuse_failure", None)
        if not callable(report):
            return
        failure = (
            FailureContext(failure_type=type(exc).__name__, message=str(exc))
            if exc is not None
            else None
        )
        try:
            report(outcome.reuse_id, failure=failure)
        except Exception:  # noqa: BLE001 - 负反馈回执失败不掩盖原始业务异常
            logger.warning("复用失败负反馈回执异常（reuse_id=%s）", outcome.reuse_id, exc_info=True)

    def _discard_last_pending(self) -> None:
        """丢弃最近一次暂存的修复（未进入 commit 的失败/异常分支释放额度）。"""
        outcome = self._last_heal_outcome
        if self._orch is not None and outcome is not None and outcome.attempt_id:
            self._orch.discard_pending(outcome.attempt_id)

    def _record_escalation(
        self,
        round_no: int,
        *,
        leaf: bool = False,
        invoked_at: CallSite | None = None,
        test_nodeid: str | None = None,
    ) -> None:
        """轮次耗尽：把「需人工接手」写进审计。

        记录职责属 reporting 层，engine 不能 import（D19 分层）；编排器实现
        `record_escalation`，fake runner 没有该方法时安全跳过（单测替身零改动）。
        """
        record = getattr(self._orch, "record_escalation", None)
        if record is None:
            return
        selector = self._leaf_selector if leaf else self._selector
        try:
            if getattr(self._orch, "supports_attribution_kwargs", False):
                esc_kwargs: dict[str, Any] = {
                    "defined_at": self._defined_at,
                    "invoked_at": invoked_at,
                    "test_nodeid": test_nodeid,
                    "locator_kind": self._spec.kind if self._spec is not None else "css",
                }
                if self._frame_chain:
                    esc_kwargs["frame_chain"] = self._frame_chain
                record(selector, self._description, round_no, **esc_kwargs)
            else:
                record(selector, self._description, round_no)
        except Exception:  # noqa: BLE001 - 审计写入失败不改变"自愈失败"这一结论
            logger.warning("自愈升级（需人工）记录写入失败", exc_info=True)

    def _replay_timeout_ms(self) -> int | None:
        """链重放的短超时：修根后重放若注定失败，不必等满默认超时。

        仅在**开启探测且存在链操作**时生效——单步定位没有"重放"这一步，无需缩短；
        返回 None 表示沿用原生默认超时（`probe.enabled=false` 的零回归路径）。
        """
        probe = getattr(self._cfg, "probe", None)
        if not self._enabled or probe is None or not probe.enabled or not self._chain_ops:
            return None
        return probe.timeout_ms

    def _wait_before_action(self) -> None:
        """动作前可选的智能等待（healing.action_wait.enabled）。

        对目标 locator 做一次短稳等待（复用 engine/smart_wait.py 的 wait_until_stable），
        缓解"元素仍在加载/抖动就执行动作"导致的误报超时。**best-effort**：
        等待失败仅记 debug、不阻塞动作——等待是增强而非正确性前提，
        避免把"等待"变成新的超时源（元素不存在时动作照常执行 → 走既有自愈/超时语义）。
        """
        if not self._enabled:
            return
        aw = self._cfg.action_wait
        if not aw.enabled:
            return
        try:
            _wait_until_stable(self._locator, timeout_ms=aw.timeout_ms, stable_ms=aw.stable_ms)
        except Exception:  # noqa: BLE001 - 等待失败不阻塞动作（见 docstring）
            logger.debug("动作前置智能等待跳过（元素未达稳定，不阻塞动作）", exc_info=True)

    def _heal_and_resolve(
        self,
        exc: BaseException | None = None,
        use_knowledge: bool = True,
        leaf: bool = False,
        action: str | None = None,
        round_no: int = 1,
        invoked_at: CallSite | None = None,
        test_nodeid: str | None = None,
        excluded_selectors: frozenset[str] = frozenset(),
    ) -> Locator:
        """运行闭环并决定用哪个定位器重试（含 D6 兜底）。

        leaf=True 时修叶子目标（self._leaf_selector），否则修根（self._selector）。
        use_knowledge=False 用于二次自愈（跳过缓存）。
        action 传给闭环：候选可交互性按动作取舍（如 set_input_files 不要求元素可见）。
        round_no 标记第几轮尝试（1/2），写进 outcome 供审计记录使用。
        顶层兜底：闭环内部异常（采集/知识读取/策略等）不替换原始定位失败异常，
        而是转为"自愈内部失败"outcome 走 D6 兜底（fallback/pause/fail），保留触发自愈的语义。
        """
        selector = self._leaf_selector if leaf else self._selector
        desc = self._description
        if not desc:
            desc = self._build_auto_description(selector)
        elif leaf and self._chain_ops:
            desc = f"{desc}{self._chain_hint()}"
        failure = FailureContext(
            failure_type=type(exc).__name__ if exc is not None else None,
            message=str(exc) if exc is not None else None,
        )
        active_spec = None if leaf else self._spec
        try:
            if getattr(self._orch, "supports_attribution_kwargs", False):
                run_kwargs: dict[str, Any] = {
                    "failure": failure,
                    "use_knowledge": use_knowledge,
                    "action": action,
                    "defined_at": self._defined_at,
                    "invoked_at": invoked_at,
                    "test_nodeid": test_nodeid,
                    "locator_spec": active_spec,
                }
                if excluded_selectors:
                    run_kwargs["excluded_selectors"] = excluded_selectors
                if self._frame_chain:
                    run_kwargs["frame_chain"] = self._frame_chain
                outcome = self._orch.run(selector, desc, **run_kwargs)
            else:
                outcome = self._orch.run(
                    selector, desc, failure=failure, use_knowledge=use_knowledge, action=action
                )
        except Exception as run_exc:  # noqa: BLE001 - 闭环内部异常兜底，不替换原始异常
            logger.warning("自愈闭环内部异常，按不确定兜底处理", exc_info=True)
            outcome = HealOutcome(
                success=False, root_cause=f"heal_internal:{type(run_exc).__name__}"
            )
        outcome.round = round_no  # 供 _record/_record_escalation 标注轮次
        self._last_heal_outcome = (
            outcome  # 闭环结果暂存：供重试成功后 commit_pending（无 attempt_id 则 no-op）
        )
        self._last_resolved_complete = False
        if outcome.success and outcome.new_selector:
            scope = self._frame_locator if self._frame_locator is not None else self._page
            return scope.locator(outcome.new_selector)
        return self._resolve_uncertain(outcome, leaf=leaf)

    def _commit_success(self) -> None:
        """重试验证成功后触发知识沉淀 + 复用正向衰减：把 run() 暂存的修复落库 + 审计。"""
        outcome = self._last_heal_outcome
        if outcome is None or self._orch is None:
            return
        if outcome.attempt_id:
            self._orch.commit_pending(outcome.attempt_id)
        if outcome.reuse_id:
            confirm = getattr(self._orch, "confirm_reuse_success", None)
            if callable(confirm):
                try:
                    confirm(outcome.reuse_id)
                except Exception:  # noqa: BLE001 - 正向衰减异常不阻断已成功业务动作
                    logger.warning(
                        "复用成功正向衰减回执异常（reuse_id=%s）", outcome.reuse_id, exc_info=True
                    )

    def _resolve_uncertain(self, outcome: HealOutcome, *, leaf: bool = False) -> Locator:
        """AI 不确定时的兜底分支（决策 D6；跨 iframe 时在目标帧内解析）。"""
        if outcome.root_cause in ("high_risk_page_excluded", "dry_run"):
            raise HealingFailedError(self._failure_report(outcome, leaf=leaf))
        mode = self._cfg.on_uncertain
        is_chain_leaf_round = bool(self._chain_ops) and (leaf or outcome.round >= 2)
        active_fallback = self._leaf_fallback if is_chain_leaf_round else self._fallback
        if mode == "use_fallback" and active_fallback:
            scope = self._frame_locator if self._frame_locator is not None else self._page
            return scope.locator(active_fallback)
        if mode == "pause" and _interactive():
            target_sel = self._leaf_selector if is_chain_leaf_round else self._selector
            input(f"[自愈] 定位器 {target_sel!r} 失败且无法自动修复，请人工处理后回车继续…")
            self._last_resolved_complete = True
            return resolve_playwright_locator(
                self._page, self._selector, self._spec, frame_chain=self._frame_chain
            )
        raise HealingFailedError(self._failure_report(outcome, leaf=leaf))

    def _failure_report(self, outcome: HealOutcome, *, leaf: bool = False) -> str:
        is_chain_leaf_round = bool(self._chain_ops) and (leaf or outcome.round >= 2)
        target_sel = self._leaf_selector if is_chain_leaf_round else self._selector
        active_fallback = self._leaf_fallback if is_chain_leaf_round else self._fallback
        proposed = (
            f", 建议定位器(dry-run)={outcome.proposed_selector!r}"
            if outcome.proposed_selector
            else ""
        )
        return (
            f"自愈失败：原定位器={target_sel!r}, 描述={self._description!r}, "
            f"根因={outcome.root_cause!r}, 最高置信度={outcome.confidence}, "
            f"备用定位器={active_fallback!r}, on_uncertain={self._cfg.on_uncertain!r}{proposed}"
        )

    def wait_until_stable(
        self, timeout_ms: int = 10000, stable_ms: int = 300, poll_ms: int = 100
    ) -> None:
        """智能等待：等元素可见且位置/尺寸稳定（可选增强，POM 显式调用）。"""
        _wait_until_stable(self._locator, timeout_ms, stable_ms, poll_ms)


class HealingFrameLocator:
    """带跨 iframe 自愈能力的 FrameLocator 代理（engine 层原语，严禁 import 上层）。

    支持任意多层嵌套 `.frame_locator(...)` 与帧内 `.locator(...)` / 5 个 `get_by_*` 入口。
    **断言注意**：Playwright `expect(...)` 只接受原生 `Locator`，断言 iframe 内元素请用
    `page.frame_locator(...).locator(...).native`（勿把 `HealingFrameLocator.native` 传给 `expect`）。
    """

    def __init__(
        self,
        frame_locator: Any,
        page: Page,
        frame_chain: tuple[str, ...],
        cfg: HealingConfig,
        orchestrator: HealRunner | None,
        *,
        enabled: bool = True,
        popup_guard: PopupGuard | None = None,
        test_nodeid: str | None = None,
    ):
        self._frame_locator = frame_locator
        self._page = page
        self._frame_chain = normalize_frame_chain(frame_chain)
        self._cfg = cfg
        self._orch = orchestrator
        self._enabled = enabled
        self._popup_guard = popup_guard
        self._test_nodeid = test_nodeid

    @property
    def native(self) -> Any:
        """底层原生 Playwright FrameLocator（逃生口；注意 `expect()` 须用 `locator(...).native`）。"""
        return self._frame_locator

    @property
    def frame_chain(self) -> tuple[str, ...]:
        """当前 iframe 嵌套选择器链元组。"""
        return self._frame_chain

    def _derive_frame_nth(self, raw_fl: Any, nth_index: int) -> HealingFrameLocator:
        """按 Playwright FrameLocator 内部选择器约定追加 `>> nth=<index>`，保持帧链隔离。"""
        if self._frame_chain:
            updated_chain = (*self._frame_chain[:-1], f"{self._frame_chain[-1]} >> nth={nth_index}")
        else:
            updated_chain = ()
        return HealingFrameLocator(
            raw_fl,
            self._page,
            updated_chain,
            self._cfg,
            self._orch,
            enabled=self._enabled,
            popup_guard=self._popup_guard,
            test_nodeid=self._test_nodeid,
        )

    @property
    def first(self) -> HealingFrameLocator:
        """选中匹配的首个 iframe，保留跨帧自愈代理与帧链隔离。"""
        return self._derive_frame_nth(self._frame_locator.first, 0)

    @property
    def last(self) -> HealingFrameLocator:
        """选中匹配的末尾 iframe，保留跨帧自愈代理与帧链隔离。"""
        return self._derive_frame_nth(self._frame_locator.last, -1)

    def nth(self, index: int) -> HealingFrameLocator:
        """选中第 index 个匹配 iframe，保留跨帧自愈代理与帧链隔离。"""
        idx = int(index)
        return self._derive_frame_nth(self._frame_locator.nth(idx), idx)

    def frame_locator(self, selector: str) -> HealingFrameLocator:
        """嵌套进入下一层 iframe，累积 frame_chain。"""
        nested = self._frame_locator.frame_locator(selector)
        return HealingFrameLocator(
            nested,
            self._page,
            (*self._frame_chain, selector),
            self._cfg,
            self._orch,
            enabled=self._enabled,
            popup_guard=self._popup_guard,
            test_nodeid=self._test_nodeid,
        )

    def _wrap_locator(
        self,
        raw: Any,
        spec: LocatorSpec,
        *,
        description: Any = None,
        fallback: str | None = None,
        defined_at: CallSite | None = None,
    ) -> HealingLocator:
        return HealingLocator(
            raw,
            self._page,
            spec.canonical_selector(),
            self._cfg,
            self._orch,
            fallback=fallback,
            description=_normalize_description(description),
            enabled=self._enabled,
            popup_guard=self._popup_guard,
            spec=spec,
            defined_at=defined_at,
            test_nodeid=self._test_nodeid,
            frame_chain=self._frame_chain,
            frame_locator=self._frame_locator,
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
        raw = getattr(self._frame_locator, method_name)(value, **options)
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
        raw = self._frame_locator.locator(raw_target, **unwrapped)
        return self._wrap_locator(
            raw,
            spec,
            description=description,
            fallback=fallback,
            defined_at=defined_at,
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
        return self._wrap_semantic(
            "testid",
            test_id,
            "get_by_test_id",
            description=description,
            fallback=fallback,
            options=kwargs,
        )

    def __getattr__(self, name: str) -> Any:
        try:
            raw_fl = object.__getattribute__(self, "_frame_locator")
        except AttributeError:
            raise AttributeError(name) from None
        return getattr(raw_fl, name)


# 装配层（HealingPage）已上移到 selfheal/plugin/healing_page.py（D19）：
# engine 只提供原语，不再在 import 期拉起 agent / knowledge / reporting。
# 旧路径 selfheal.engine.healing_locator.HealingPage 不再提供（无兼容 shim，避免分层倒置回流）；
# 迁移方式：from selfheal.plugin.healing_page import HealingPage（或 from selfheal.plugin import HealingPage）。

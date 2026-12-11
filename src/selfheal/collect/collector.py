# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""现场采集器。

把一次失败的多维现场打包成 Scene，供 diagnose 与 strategies 消费。
采集是**尽力而为**：单项失败不炸闭环（置默认值），visual 无截图自然返回 None 被跳过。

网络日志：构造时挂载 page.on('request'/'response') 监听，缓存近期请求/响应
（限长防膨胀），capture() 时随 Scene 带出——供"页面加载分析"展示。

trace：capture() 顺带产出**现场内联 trace**——外层录制中（conftest `--trace-healing`
或 settings.browser.trace）时，把当前片段导出为独立现场 trace 填入 `Scene.trace_path`
（可 show-trace 回放）并恢复录制；未录制则不擅自启动（占位保持 None）。整用例 trace
由测试框架层录制（conftest 经 context.tracing 落盘 + CI 上传），两者职责互补不冲突。
录制状态判定：推荐调用方经构造参数 `trace_active` 显式注入（外层自己就知道是否在
录制）；未注入时保留 `tracing.stop()` 异常探测兜底（该行为属 Playwright 实现细节、跨版本
可能变化，不应作为唯一依据）。

注意：Playwright 仅作类型依赖（TYPE_CHECKING），本模块可在无浏览器环境下被单元测试导入。
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from selfheal.contracts import (
    LocatorSpec,
    format_frame_chain,
    normalize_frame_chain,
    resolve_playwright_locator,
)
from selfheal.dom import (
    CrossCheck,
    Element,
    cross_validate_interactive,
    parse_interactive_elements,
    parse_interactive_elements_native,
)

if TYPE_CHECKING:  # 仅类型检查时导入，避免运行期强依赖 playwright
    from playwright.sync_api import Page

logger = logging.getLogger(__name__)

# 网络日志与独立错误流缓存上限（页面加载请求较多，防内存膨胀）
_NETWORK_LOG_LIMIT = 200
_NETWORK_ERROR_LIMIT = 200


def _is_network_error(entry: dict[str, Any]) -> bool:
    """判定单条网络日志是否属于后端/传输故障（requestfailed 或 5xx / status==0）。"""
    kind = entry.get("type")
    if kind == "requestfailed":
        return True
    if kind == "response":
        status = entry.get("status")
        if isinstance(status, int) and not isinstance(status, bool):
            return status >= 500 or status == 0
    return False


def _filter_network_errors(logs: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """过滤网络日志中的错误条目（Scene.network_errors 与采集器共用同一判定口径）。"""
    return [entry for entry in logs if _is_network_error(entry)]


# trace 录制参数：内联 trace 恢复录制与 conftest context fixture 的 tracing.start
# 必须同参数（两处硬编码会漂移）——改动任一侧需同步另一侧（或都改用本常量）。
TRACE_RECORDING_KWARGS: dict = {"screenshots": True, "snapshots": True}

# 在线 E2E 录放冻结样式：幂等注入，消除动画/过渡/光标闪烁带来的截图非确定性
_FREEZE_STYLE_ID = "__selfheal_freeze_style__"
_FREEZE_JS = """(styleId) => {
    if (document.getElementById(styleId)) return;
    const style = document.createElement('style');
    style.id = styleId;
    style.textContent = (
        '*, *::before, *::after {'
        + ' animation: none !important;'
        + ' transition: none !important;'
        + ' caret-color: transparent !important;'
        + ' }'
    );
    (document.head || document.documentElement).appendChild(style);
}"""


def freeze_page_for_replay(page: Any) -> bool:
    """幂等冻结页面 CSS 动画、过渡与文本光标闪烁（best-effort，失败不阻断）。"""
    if page is None:
        return False
    evaluate = getattr(page, "evaluate", None)
    if not callable(evaluate):
        return False
    try:
        evaluate(_FREEZE_JS, _FREEZE_STYLE_ID)
        return True
    except Exception:  # noqa: BLE001 - 动画冻结失败不阻断截图/采集主流程
        logger.debug("页面动画冻结失败（忽略，继续采集）", exc_info=True)
        return False


@dataclass(frozen=True)
class ElementClip:
    """动作前采集的干净元素局部截图及其相对坐标（CSS 像素，零 DOM 副作用）。

    通过记录 clip_width / clip_height，报告层 Pillow 离屏画框可直接按
    ``img.width / clip_width`` 自动换算任意 HiDPI / device_scale_factor，
    无需额外向页面发 ``evaluate`` 请求。
    """

    image_bytes: bytes
    box_x: float
    box_y: float
    box_width: float
    box_height: float
    clip_width: float
    clip_height: float


def _frame_locator_chain(page: Any, frame_chain: Sequence[str]) -> tuple[Any, ...]:
    """沿 frame_chain 收集从外到内的全部 FrameLocator（含中间层），供跨帧隐私遮罩使用。"""
    if page is None or not frame_chain:
        return ()
    scopes: list[Any] = []
    cur = page
    try:
        for frame_sel in frame_chain:
            cur = cur.frame_locator(frame_sel)
            scopes.append(cur)
    except Exception:  # noqa: BLE001
        return tuple(scopes)
    return tuple(scopes)


def resolve_real_frame(
    page: Any,
    frame_chain: Sequence[str] | str,
    *,
    timeout_ms: int = 1000,
    return_reachable: bool = False,
) -> tuple[Any | None, Any | None] | tuple[Any | None, Any | None, tuple[Any, ...]]:
    """沿 frame_chain 逐层探测解析 `(target_frame_locator, real_frame)`（跨域/不可达安全降级）。

    Playwright 的 `FrameLocator` 不提供 `content()`/`evaluate()`，而 `Locator.content_frame` 是返回
    `FrameLocator` 的属性；获取真实 `Frame` 必须走公开 API `fl.owner.element_handle().content_frame()`，
    并在 `finally` 中释放 `ElementHandle`。任何一层异常或 `None` 均立即中止后续层探测、记 warning 并安全降级。

    `return_reachable=True` 时额外返回第 3 元素 `reachable_scopes`（仅含已验证可达的连续前缀
    FrameLocator），防止嵌套 iframe 中间帧不可达时把不可达帧送入 `screenshot(mask=...)`。
    """
    parts = normalize_frame_chain(frame_chain)
    if page is None or not parts:
        return (None, None, ()) if return_reachable else (None, None)

    scope = page
    reachable_scopes: list[Any] = []
    real_frame: Any | None = None
    last_scope: Any | None = None

    for idx, sel in enumerate(parts):
        try:
            cur = scope.frame_locator(sel)
        except Exception:  # noqa: BLE001 - 帧链构造失败安全降级
            logger.warning(
                "构建 iframe FrameLocator 失败（frame_chain=%s, layer=%d）",
                parts,
                idx,
                exc_info=True,
            )
            return (None, None, tuple(reachable_scopes)) if return_reachable else (None, None)

        last_scope = cur
        handle = None
        layer_frame = None
        try:
            owner = getattr(cur, "owner", None)
            element_handle = getattr(owner, "element_handle", None)
            if not callable(element_handle):
                return (
                    (last_scope, None, tuple(reachable_scopes))
                    if return_reachable
                    else (last_scope, None)
                )
            try:
                handle = element_handle(timeout=timeout_ms)
            except TypeError:
                handle = element_handle()
            if handle is None:
                logger.warning(
                    "目标 iframe 未命中元素句柄（frame_chain=%s, layer=%d），已安全降级",
                    parts,
                    idx,
                )
                return (
                    (last_scope, None, tuple(reachable_scopes))
                    if return_reachable
                    else (last_scope, None)
                )
            content_frame = getattr(handle, "content_frame", None)
            layer_frame = content_frame() if callable(content_frame) else None
            if layer_frame is None:
                logger.warning(
                    "目标 iframe content_frame 不可访问（frame_chain=%s, layer=%d），已安全降级",
                    parts,
                    idx,
                )
                return (
                    (last_scope, None, tuple(reachable_scopes))
                    if return_reachable
                    else (last_scope, None)
                )
        except Exception:  # noqa: BLE001 - 跨域/detached/超时均安全降级，绝不阻断主流程
            logger.warning(
                "解析真实 iframe Frame 失败（跨域或不可达，frame_chain=%s, layer=%d），已安全降级",
                parts,
                idx,
                exc_info=True,
            )
            return (
                (last_scope, None, tuple(reachable_scopes))
                if return_reachable
                else (last_scope, None)
            )
        finally:
            if handle is not None:
                dispose = getattr(handle, "dispose", None)
                if callable(dispose):
                    with contextlib.suppress(Exception):
                        dispose()

        reachable_scopes.append(cur)
        real_frame = layer_frame
        scope = cur

    if return_reachable:
        return last_scope, real_frame, tuple(reachable_scopes)
    return last_scope, real_frame


def screenshot_with_safe_mask(
    page: Any,
    mask_selectors: Sequence[str] = (),
    *,
    full_page: bool = True,
    clip: dict[str, float] | None = None,
    extra_mask_scopes: Sequence[Any] = (),
) -> bytes | None:
    """带独立遮罩 try/except 降级的安全截图原语（Before 全图、After 局部图与跨 iframe 共用）。

    - 支持跨帧遮罩：对 `(page, *extra_mask_scopes)` 中全部作用域构造 `(scope, sel)` 二元组；
    - 快路径：一次性传入全部 mask 定位器；
    - 多遮罩异常降级：逐条按各自所属的 `scope.locator(sel)` 探测（绝不把帧内遮罩退回顶层 `page`），
      剔除抛错选择器并跳过 ``count() == 0`` 的未出现控件，保留有效且在页的子集重试遮罩截图；
    - 兜底：单遮罩失败、有效子集为空或子集仍失败时记 warning 退回干净无遮罩截图。
    """
    if page is None:
        return None
    shot_kwargs: dict[str, Any] = {"full_page": full_page}
    if clip is not None:
        shot_kwargs["clip"] = clip

    selectors = tuple(s for s in mask_selectors if s)
    scopes = tuple(
        sc
        for sc in (page, *extra_mask_scopes)
        if sc is not None and callable(getattr(sc, "locator", None))
    )
    scoped_entries: list[tuple[Any, str]] = [(sc, sel) for sc in scopes for sel in selectors]
    if scoped_entries:
        try:
            mask = [sc.locator(sel) for sc, sel in scoped_entries]
            return page.screenshot(**shot_kwargs, mask=mask)
        except TypeError:
            logger.debug("page.screenshot 不支持 mask 参数，回退无遮罩截图")
        except Exception:  # noqa: BLE001 - mask 失败绝不阻断截图主流程（二.11）
            logger.warning(
                "截图 mask 遮罩失败（selectors=%s），尝试降级处理",
                list(selectors),
                exc_info=True,
            )
            if len(scoped_entries) >= 2:
                valid_locators: list[Any] = []
                valid_selectors: list[str] = []
                for sc, sel in scoped_entries:
                    try:
                        loc = sc.locator(sel)
                        count_fn = getattr(loc, "count", None)
                        if callable(count_fn):
                            cnt = count_fn()
                            if cnt == 0:
                                # 当前作用域无此敏感控件，跳过以防无谓重试且不误报故障
                                continue
                        valid_locators.append(loc)
                        valid_selectors.append(sel)
                    except Exception:  # noqa: BLE001 - 剔除故障遮罩选择器，保留其余有效遮罩
                        logger.warning("单个 mask 遮罩选择器失效（已剔除）：%s", sel, exc_info=True)
                if valid_locators and len(valid_locators) < len(scoped_entries):
                    try:
                        return page.screenshot(**shot_kwargs, mask=valid_locators)
                    except Exception:  # noqa: BLE001 - 子集仍失败则退回干净截图
                        logger.warning(
                            "有效 mask 子集截图仍失败（selectors=%s），已降级为无遮罩截图",
                            valid_selectors,
                            exc_info=True,
                        )
    try:
        return page.screenshot(**shot_kwargs)
    except Exception:  # noqa: BLE001 - 截图失败不炸闭环（visual 无截图自然跳过）
        logger.warning("现场截图采集失败", exc_info=True)
        return None


def capture_element_clip(
    page: Any,
    selector: str,
    *,
    spec: LocatorSpec | None = None,
    frame_chain: Sequence[str] | str = (),
    padding: int = 80,
    mask_selectors: Sequence[str] = (),
    timeout_ms: int = 1000,
) -> ElementClip | None:
    """在重试动作执行之前采集目标元素的干净局部图（零 DOM 副作用、纯内存返回，支持跨 iframe）。

    严格经中立层 ``resolve_playwright_locator`` 解析并校验 ``count() == 1``；
    iframe 内元素的 ``bounding_box()`` 在 Playwright 中已返回相对顶层视口的坐标，
    对超出视口边界的元素同步钳位 clip 与相对高亮框，保证高亮区域恒在图内。
    """
    if page is None or not selector:
        return None
    if not callable(getattr(page, "locator", None)):
        return None
    fc = normalize_frame_chain(frame_chain)
    try:
        loc = resolve_playwright_locator(page, selector, spec, frame_chain=fc)
        count_fn = getattr(loc, "count", None)
        if callable(count_fn) and count_fn() != 1:
            return None
        target = getattr(loc, "first", loc)
        scroll_fn = getattr(target, "scroll_into_view_if_needed", None)
        if callable(scroll_fn):
            with contextlib.suppress(Exception):
                scroll_fn(timeout=timeout_ms)
        bbox_fn = getattr(target, "bounding_box", None)
        if not callable(bbox_fn):
            return None
        try:
            box = bbox_fn(timeout=timeout_ms)
        except TypeError:
            box = bbox_fn()
        if not isinstance(box, dict):
            return None
        bx = float(box.get("x", 0.0))
        by = float(box.get("y", 0.0))
        bw = float(box.get("width", 0.0))
        bh = float(box.get("height", 0.0))
        if bw <= 0.0 or bh <= 0.0:
            return None

        vp = getattr(page, "viewport_size", None)
        if isinstance(vp, dict) and vp.get("width") and vp.get("height"):
            vp_w = float(vp["width"])
            vp_h = float(vp["height"])
        else:
            vp_w = max(1280.0, bx + bw + float(padding))
            vp_h = max(800.0, by + bh + float(padding))

        pad = max(0.0, float(padding))
        clip_x = max(0.0, bx - pad)
        clip_y = max(0.0, by - pad)
        clip_right = min(vp_w, bx + bw + pad)
        clip_bottom = min(vp_h, by + bh + pad)
        clip_w = clip_right - clip_x
        clip_h = clip_bottom - clip_y
        if clip_w < 2.0 or clip_h < 2.0:
            return None

        # 元素部分超出视口时同步把相对高亮框钳位在 [0, clip_w] x [0, clip_h] 内
        rel_x1 = max(0.0, min(clip_w, bx - clip_x))
        rel_y1 = max(0.0, min(clip_h, by - clip_y))
        rel_x2 = max(0.0, min(clip_w, bx + bw - clip_x))
        rel_y2 = max(0.0, min(clip_h, by + bh - clip_y))
        rel_w = rel_x2 - rel_x1
        rel_h = rel_y2 - rel_y1
        if rel_w <= 0.0 or rel_h <= 0.0:
            return None

        extra_scopes = _frame_locator_chain(page, fc) if fc else ()

        raw = screenshot_with_safe_mask(
            page,
            mask_selectors,
            full_page=False,
            clip={"x": clip_x, "y": clip_y, "width": clip_w, "height": clip_h},
            extra_mask_scopes=extra_scopes,
        )
        if not raw:
            return None
        return ElementClip(
            image_bytes=raw,
            box_x=rel_x1,
            box_y=rel_y1,
            box_width=rel_w,
            box_height=rel_h,
            clip_width=clip_w,
            clip_height=clip_h,
        )
    except Exception:  # noqa: BLE001 - After 取证采集失败绝不阻塞自愈主流程
        logger.debug("After 局部取证裁剪失败（忽略，不影响自愈）", exc_info=True)
        return None


@dataclass
class Scene:
    """一次失败的完整现场快照。"""

    url: str
    screenshot: bytes | None = None
    dom_snapshot: str | None = None
    network_logs: list[dict] = field(default_factory=list)
    trace_path: str | None = None
    # Playwright 原生解析的可交互候选 + 与静态解析的交叉校验结果（page 可用时填充，否则 None）
    native_elements: list[Element] | None = None
    dom_cross_check: CrossCheck | None = None
    # 阶段 5：跨 iframe 规范帧链（主 frame 为 ""，非空如 "frame:#outer >> frame:#inner"）
    frame_chain: str = ""

    @property
    def network_errors(self) -> list[dict]:
        """本快照携带的网络故障条目（requestfailed 或 status >= 500 / status == 0）。"""
        return _filter_network_errors(self.network_logs)


class SceneCollector:
    """失败现场采集。page 在构造时不做调用，capture() 时才采集；构造时挂网络监听。

    网络监听可经 detach() / close() 摘除（幂等）。同一页面构造多个采集器会各挂一份
    监听（事件被重复计入各自的 _network_logs），因此不再使用的采集器必须显式 detach()；
    推荐用法是"先 detach 旧实例、再构造新实例"，或整场复用同一个实例。

    现场内联 trace 的录制状态推荐经构造参数 `trace_active` 显式注入；
    未注入时回退"tracing.stop() 异常探测"（Playwright 版本相关），详见 _try_inline_trace。
    """

    # 网络事件 → 处理器（挂载 / 摘除共用同一映射，防止两处事件名漂移）
    NETWORK_EVENTS: tuple[str, ...] = ("request", "response", "requestfailed")

    def __init__(
        self,
        page: Page | None,
        trace_dir: str = "reports/traces",
        *,
        trace_active: Callable[[], bool] | None = None,
        screenshot_mask_selectors: Sequence[str] = (),
        freeze_animations: bool = False,
    ):
        self._page = page
        self._trace_dir = trace_dir  # 现场内联 trace 输出目录（默认与 browser.trace_dir 一致）
        # 可注入的"当前是否在录制 trace"状态提供者（None → 回退异常探测，见 _try_inline_trace）
        self._trace_active = trace_active
        self._screenshot_mask_selectors = tuple(s for s in screenshot_mask_selectors if s)
        self._freeze_animations = bool(freeze_animations)
        self._network_logs: list[dict] = []
        # 独立网络错误流 + 单调游标：彻底免疫 200 条普通请求滑窗把重试窗口内的 5xx 挤掉
        self._network_errors: list[dict] = []
        self._network_error_seq: int = 0
        # 已挂监听的网络事件集合——决定 detach 摘哪些，也保证同一实例不重复挂载
        self._attached_events: set[str] = set()
        # 是否已显式摘除——摘除后即使监听未能真正摘掉也不再累计事件（见 detach 与三个回调）
        self._detached = False
        self._attach_network_listeners(page)

    def _listener(self, event: str) -> Callable[[Any], None]:
        """事件名 → 处理器的唯一映射（挂载与摘除必须取到"同一个"绑定方法）。

        绑定方法每次取属性都是新对象，但 Python 的 `==` 按 (函数, 实例) 比较，且 Playwright
        的 wrap_handler 对绑定方法做了实例级缓存（`_impl_<name>`）→ remove_listener 仍能
        命中挂载时的同一包装函数（实测 sync_api 的 on/remove_listener 走同一 wrapper）。
        """
        if event == "request":
            return self._on_request
        if event == "requestfailed":
            return self._on_request_failed
        return self._on_response

    def _attach_network_listeners(self, page: Any) -> None:
        """挂载请求/响应监听，缓存近期网络日志（best-effort：页面不支持则跳过）。

        按事件记录已挂状态（self._attached_events），已挂事件不再重复挂载；
        单个事件挂载失败只跳过该事件，不影响其余监听与采集主流程。
        """
        if page is None:
            return
        try:
            on = getattr(page, "on", None)
        except Exception:  # noqa: BLE001 - 极端页面对象取属性失败不炸构造
            logger.warning("网络日志监听挂载失败（页面不可用，跳过）", exc_info=True)
            return
        if on is None:
            return
        attached_any = False
        for event in self.NETWORK_EVENTS:
            if event in self._attached_events:
                continue
            try:
                on(event, self._listener(event))
                self._attached_events.add(event)
                attached_any = True
            except Exception:  # noqa: BLE001 - 监听挂载失败不影响采集
                logger.warning("网络日志监听挂载失败（%s，跳过）", event, exc_info=True)
        if attached_any:
            self._detached = False  # 重新挂载成功后恢复计数（detach 可逆）

    def detach(self) -> None:
        """摘除网络监听（幂等）。

        - 用 `page.remove_listener(event, handler)` 摘除，处理器与挂载时同一个绑定方法；
        - 摘除后**不再累计**新事件（见 `_on_request`/`_on_response` 的 `_detached` 守卫），
          已采集到的日志仍在 `capture()` 中带出（证据不丢）；
        - 页面不支持 remove_listener 或摘除抛错**不静默**：记 warning；此时监听可能仍挂在
          页面上，但守卫保证不再计数，调用方可安全继续。
        """
        self._detached = True  # 先置位：摘除失败也不重复计数（守卫生效，见回调）
        pending = sorted(self._attached_events)
        if not pending or self._page is None:
            self._attached_events.clear()
            return
        try:
            remove = getattr(self._page, "remove_listener", None)
        except Exception:  # noqa: BLE001 - 取属性失败按"无摘除手段"处理并告警
            remove = None
        for event in pending:
            self._attached_events.discard(event)  # 先置位：摘除失败也不重复尝试（幂等）
            if remove is None:
                logger.warning("页面不支持 remove_listener，网络监听 %s 无法真正摘除", event)
                continue
            try:
                remove(event, self._listener(event))
            except Exception:  # noqa: BLE001 - 摘除失败不炸调用方
                logger.warning("摘除网络监听失败（%s）", event, exc_info=True)

    def close(self) -> None:
        """关闭采集器（= 摘除网络监听，幂等），便于被通用资源收口（_safe_close 等）调用。"""
        self.detach()

    def _on_request(self, req: Any) -> None:
        if self._detached:
            return  # 已 detach（或摘除失败）→ 忽略后续事件，避免重复计数
        try:
            self._network_logs.append(
                {
                    "type": "request",
                    "url": getattr(req, "url", ""),
                    "method": getattr(req, "method", ""),
                }
            )
            self._trim_network_logs()
        except Exception:  # noqa: BLE001 - 单条日志失败不影响
            # 不静默，但网络事件是高频路径 → debug 级（避免刷屏）
            logger.debug("网络请求日志记录失败（忽略该条）", exc_info=True)

    def _on_response(self, resp: Any) -> None:
        if self._detached:
            return  # 已 detach（或摘除失败）→ 忽略后续事件，避免重复计数
        try:
            entry = {
                "type": "response",
                "url": getattr(resp, "url", ""),
                "status": getattr(resp, "status", ""),
            }
            self._network_logs.append(entry)
            self._trim_network_logs()
            if _is_network_error(entry):
                self._record_network_error(entry)
        except Exception:  # noqa: BLE001 - 单条日志失败不影响
            # 不静默，但网络事件是高频路径 → debug 级（避免刷屏）
            logger.debug("网络响应日志记录失败（忽略该条）", exc_info=True)

    def _on_request_failed(self, req: Any) -> None:
        if self._detached:
            return
        try:
            entry = {
                "type": "requestfailed",
                "url": getattr(req, "url", ""),
                "method": getattr(req, "method", ""),
                "failure": getattr(req, "failure", ""),
            }
            self._network_logs.append(entry)
            self._trim_network_logs()
            self._record_network_error(entry)
        except Exception:  # noqa: BLE001 - 单条日志失败不影响
            logger.debug("网络失败事件记录失败（忽略该条）", exc_info=True)

    def _record_network_error(self, entry: dict[str, Any]) -> None:
        self._network_errors.append(entry)
        self._network_error_seq += 1
        if len(self._network_errors) > _NETWORK_ERROR_LIMIT:
            del self._network_errors[: len(self._network_errors) - _NETWORK_ERROR_LIMIT]

    def _trim_network_logs(self) -> None:
        if len(self._network_logs) > _NETWORK_LOG_LIMIT:
            del self._network_logs[: len(self._network_logs) - _NETWORK_LOG_LIMIT]

    def network_error_cursor(self) -> int:
        """返回独立网络错误流的单调序号游标（供重试窗口增量判定）。"""
        return self._network_error_seq

    def network_errors_since(self, cursor: int) -> list[dict]:
        """返回自给定错误游标之后新增的网络故障条目（不受普通请求 200 条滑窗挤压）。"""
        delta = max(0, self._network_error_seq - int(cursor))
        if delta == 0 or not self._network_errors:
            return []
        return list(self._network_errors[-min(delta, len(self._network_errors)) :])

    def capture_dom(self, frame_chain: Sequence[str] | str = ()) -> str | None:
        """轻量采集当前页面或目标 iframe DOM（不触发截图与 inline trace）。"""
        if self._page is None:
            return None
        fc = normalize_frame_chain(frame_chain)
        if not fc:
            return self._safe_dom()
        _, real_frame = resolve_real_frame(self._page, fc)
        if real_frame is None:
            return None
        return self._safe_dom(real_frame)

    def capture_url(self) -> str:
        """轻量采集当前页面 URL。"""
        if self._page is None:
            return ""
        return self._safe_url()

    def capture(self, frame_chain: Sequence[str] | str = ()) -> Scene:
        """采集当前页面或目标 iframe 现场（尽力而为：单项失败置默认，不中断主流程）。"""
        fc = normalize_frame_chain(frame_chain)
        fc_str = format_frame_chain(fc)
        if self._page is None:  # 允许无 page 构造（便于纯逻辑测试）
            return Scene(url="", frame_chain=fc_str)
        # 顶层页面 URL 始终保持宿主 URL，确保高风险页豁免（exclude_url_patterns）对页内支付 iframe 同样生效
        scene = Scene(url=self._safe_url(), frame_chain=fc_str)
        if fc:
            target_fl, real_frame, reachable_scopes = resolve_real_frame(
                self._page, fc, return_reachable=True
            )
            if real_frame is not None:
                # 包含全部已验证可达的中间层与目标帧，避免嵌套 iframe 中间层密码框在全页截图中明文暴露
                extra_scopes = reachable_scopes or ((target_fl,) if target_fl is not None else ())
                scene.screenshot = self._safe_screenshot(extra_mask_scopes=extra_scopes)
                scene.dom_snapshot = self._safe_dom(real_frame)
                self._try_native_cross_check(scene, scope=real_frame)
            else:
                # 不可达 / 跨域 / detached iframe：仅遮罩已验证可达的连续前缀帧，绝不把不可达中间/目标帧
                # 送入 mask，也绝不回退 target_fl.locator(...).evaluate_all，避免白白卡满默认超时。
                scene.screenshot = self._safe_screenshot(extra_mask_scopes=reachable_scopes)
                logger.warning(
                    "跳过不可达 iframe 内部 DOM/候选采集（frame_chain=%s，可达前缀=%d/%d），保持优雅降级",
                    fc_str,
                    len(reachable_scopes),
                    len(fc),
                )
        else:
            scene.screenshot = self._safe_screenshot()
            scene.dom_snapshot = self._safe_dom()
            self._try_native_cross_check(scene)  # 原生解析 + 交叉校验（best-effort）
        scene.trace_path = self._try_inline_trace()  # 现场内联 trace（未录制则 None）
        scene.network_logs = list(self._network_logs)  # 随现场带出近期请求/响应
        return scene

    def _try_inline_trace(self) -> str | None:
        """失败现场内联 trace（best-effort），使 `Scene.trace_path` 真实落盘而非占位。

        仅当页面 context 的 tracing **正在录制**（外层 conftest `--trace-healing` 或
        settings.browser.trace）时：停止当前片段导出为独立现场 trace（trace_dir /
        inline-trace-<uuid>.zip，随后立即重新 start 恢复录制）——现场 trace 含失败发生
        过程、可独立回放（`playwright show-trace`），整用例 trace 的后半段继续录制不中断。

        录制状态判定：
        - **推荐注入**：构造时传 `trace_active`（`Callable[[], bool]`），由调用方显式告知
          是否在录制——外层（conftest / 夹具）本来就知道 `--trace-healing` / 配置取值。
        - **兜底**：`trace_active` 为 None 时保留原有异常探测（未录制时 `tracing.stop()`
          抛 "Must start tracing before stopping" → 返回 None，零副作用）。该行为属
          Playwright 实现细节、跨版本可能变化，故只作兜底并记 debug 提示注入。
        - provider 自身抛错：按"未录制"处理并记 warning（不静默）——provider 是权威
          判定，不因它故障就回退去动 tracing。
        """
        if self._page is None:
            return None
        if self._trace_active is None:
            logger.debug("未注入 trace_active：回退 tracing.stop 异常探测（Playwright 版本相关）")
            return self._save_inline_trace(confirmed_recording=False)
        try:
            recording = bool(self._trace_active())
        except Exception:  # noqa: BLE001 - provider 故障按未录制处理（不触碰 tracing）
            logger.warning(
                "trace_active 状态提供者调用失败，按未录制处理（不生成现场 trace）", exc_info=True
            )
            return None
        if not recording:
            logger.debug("trace_active 判定未在录制 → 不生成现场 trace（占位保持 None）")
            return None
        return self._save_inline_trace(confirmed_recording=True)

    def _save_inline_trace(self, *, confirmed_recording: bool = False) -> str | None:
        """停止当前 trace 片段导出为现场文件并恢复外层录制（失败返回 None，不抛异常）。

        仅当已确认正在录制（`confirmed_recording=True`）时才预先 `mkdir`；未确认的异常探测路径
        绝不预先创建空目录，避免未录制状态下在磁盘留下空 `reports/traces`。
        """
        try:
            tracing = self._page.context.tracing
            path = self._inline_trace_path(create_dir=confirmed_recording)
            tracing.stop(path=str(path))  # 未录制/保存失败 → 走 except（返回 None）
        except Exception:  # noqa: BLE001 - 未录制/保存失败：不生成现场 trace
            logger.debug(
                "现场内联 trace 不可用（未录制或保存失败），Scene.trace_path 保持占位",
                exc_info=True,
            )
            return None
        # stop 成功：现场 trace 已保存；尽力恢复外层录制（参数与 conftest 同源，见
        # TRACE_RECORDING_KWARGS），恢复失败不丢已保存的现场 trace（仅整用例 trace 后半段缺失）
        try:
            tracing.start(**TRACE_RECORDING_KWARGS)
        except Exception:  # noqa: BLE001 - 恢复录制失败不阻塞
            logger.warning("恢复整用例 trace 录制失败（现场 trace 已单独保存）", exc_info=True)
        return str(path)

    def _inline_trace_path(self, *, create_dir: bool = False) -> Path:
        """现场 trace 输出路径：trace_dir 目录（按需创建）+ 唯一文件名（uuid 前缀防并发冲突）。"""
        directory = Path(self._trace_dir)
        if create_dir:
            directory.mkdir(parents=True, exist_ok=True)
        return directory / f"inline-trace-{uuid4().hex[:8]}.zip"

    def _try_native_cross_check(self, scene: Scene, *, scope: Any = None) -> None:
        """用 Playwright 原生查询解析交互候选，并与静态解析交叉校验。

        结果写入 scene（native_elements / dom_cross_check），供策略链优先原生、
        报告溯源一致性。**best-effort**：原生查询失败仅记 debug，scene 字段保持 None
        （策略链随即回退静态解析，零行为变化）。
        """
        target = scope if scope is not None else self._page
        try:
            native = parse_interactive_elements_native(target)
            static = parse_interactive_elements(scene.dom_snapshot)
            check = cross_validate_interactive(static, native)
            scene.native_elements = native
            scene.dom_cross_check = check
            if check.total > 0 and not check.consistent:
                # 不静默——两来源口径漂移要可发现（明细进 Scene 供报告/审计溯源）
                logger.warning(
                    "DOM 两来源解析不一致：静态独有=%s，原生独有=%s",
                    check.only_static,
                    check.only_native,
                )
        except Exception:  # noqa: BLE001 - 原生解析失败降级静态，不炸采集
            logger.debug("原生 DOM 解析/交叉校验失败（回退静态解析）", exc_info=True)

    def _safe_url(self) -> str:
        try:
            return self._page.url
        except Exception:  # noqa: BLE001 - 页面不可用时 URL 采集失败不炸闭环
            return ""

    def _safe_screenshot(self, *, extra_mask_scopes: Sequence[Any] = ()) -> bytes | None:
        if self._freeze_animations:
            freeze_page_for_replay(self._page)
        return screenshot_with_safe_mask(
            self._page,
            self._screenshot_mask_selectors,
            full_page=True,
            extra_mask_scopes=extra_mask_scopes,
        )

    def _safe_dom(self, target: Any = None) -> str | None:
        obj = target if target is not None else self._page
        if obj is None:
            return None
        try:
            return obj.content()
        except Exception:  # noqa: BLE001 - DOM 采集失败不炸闭环
            logger.warning("DOM 快照采集失败", exc_info=True)
            return None

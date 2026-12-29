# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""单元测试：补齐核心薄弱模块的覆盖缺口（无真实浏览器、无网络）。

覆盖范围：
1. `selfheal.dom.extractor`：`_snapshot_element_context` 与 `_live_element_context` 及三级回退；
2. `selfheal.engine.browser`：`BrowserManager` 渠道参数、上下文跟踪、防重入与前置校验；
3. `selfheal.engine.popup_guard`：`PopupGuard.dismiss_if_present` 遮罩跳过、知识异常隔离、点击回退与强弱信号；
4. `selfheal.engine.smart_wait`：`bounding_box` 瞬时 None 重置计时、`stable_ms=0` 与 `_safe_box` 严格模式透传；
5. `tests.e2e.api.booking_client`：`_derive_phone`、业务 code 非 0、404 转 None 与 `ensure_customer` 幂等逻辑。
"""

from __future__ import annotations

import io
import json
import logging
import types
import urllib.error
import urllib.request
from typing import Any

import pytest

from selfheal.config import Settings
from selfheal.contracts import LocatorSpec, PopupFeature
from selfheal.dom.extractor import (
    _LIVE_EL_JS,
    _LIVE_JS,
    _live_element_context,
    _snapshot_element_context,
    extract_element_context,
)
from selfheal.engine import browser as browser_mod
from selfheal.engine import smart_wait as smart_wait_mod
from selfheal.engine.browser import BrowserManager
from selfheal.engine.popup_guard import PopupGuard
from selfheal.engine.smart_wait import _safe_box, wait_until_stable
from tests.e2e.api.booking_client import (
    BookingAdminCredentials,
    BookingApiClient,
    BookingApiError,
    _derive_phone,
)

pytestmark = pytest.mark.unit


# ===========================================================================
# 1. dom/extractor.py：_snapshot_element_context & _live_element_context
# ===========================================================================


def test_snapshot_element_context_css_id_siblings_and_nth_of_type():
    """#id 命中时准确提取文本、兄弟文本、属性与带 nth-of-type 索引的标签路径。"""
    dom = """
    <html><body>
      <main>
        <section>
          <button id="first-btn">上一步</button>
          <button id="pay-btn" data-testid="pay-now" title="去结算">立即支付</button>
          <span>提示文案</span>
        </section>
      </main>
    </body></html>
    """
    res = _snapshot_element_context(dom, "#pay-btn")
    assert res is not None
    assert res["text"] == "立即支付"
    assert res["path"] == (
        "html:nth-of-type(1)>body:nth-of-type(1)>main:nth-of-type(1)"
        ">section:nth-of-type(1)>button:nth-of-type(2)"
    )
    assert res["siblings"] == ["上一步", "提示文案"]
    assert res["attrs"]["id"] == "pay-btn"
    assert res["attrs"]["data-testid"] == "pay-now"
    assert res["accessible_name"] == "去结算"


def test_snapshot_element_context_text_and_has_text_selectors():
    """支持 Playwright 的 text= 与 :has-text() 选择器，并跳过 <script> 与注释中的同名文本。"""
    dom = """
    <html><head><title>确认订单</title></head><body>
      <!-- 确认订单 -->
      <script>const msg = "确认订单";</script>
      <style>.x { content: "确认订单"; }</style>
      <div>
        <button data-testid="submit-order">确认订单</button>
      </div>
    </body></html>
    """
    by_text_quoted = _snapshot_element_context(dom, 'text="确认订单"')
    by_text_plain = _snapshot_element_context(dom, "text=确认订单")
    by_has_text = _snapshot_element_context(dom, 'button:has-text("确认订单")')

    for res in (by_text_quoted, by_text_plain, by_has_text):
        assert res is not None
        assert res["text"] == "确认订单"
        assert res["attrs"].get("data-testid") == "submit-order"
        assert res["path"].endswith("button:nth-of-type(1)")


def test_snapshot_element_context_skips_script_and_non_visual_tags():
    """直接命中 <script> 或仅在 <script>/注释中出现文本时返回 None。"""
    dom = """
    <html><body>
      <!-- 隐藏文案 -->
      <script id="boot-script">window.x = "隐藏文案";</script>
    </body></html>
    """
    assert _snapshot_element_context(dom, "#boot-script") is None
    assert _snapshot_element_context(dom, 'text="隐藏文案"') is None
    assert _snapshot_element_context("", "#any") is None


def test_snapshot_element_context_accessible_name_priority():
    """校验 W3C AccName 优先级：aria-labelledby > aria-label > label[for] > 祖先 label > placeholder/alt/title。"""
    dom = """
    <html><body>
      <span id="ref1">收件人</span>
      <span id="ref2">姓名</span>
      <input id="f1" aria-labelledby="ref1 ref2" aria-label="低优先" placeholder="占位" />
      <input id="f2" aria-label="登录账号" placeholder="占位" />
      <label for="f3">手机号<input type="checkbox" value="忽略控件文本" /><span>(必填)</span></label>
      <input id="f3" placeholder="请输入" />
      <label>记住密码<input id="f4" type="checkbox" /><button>帮助</button></label>
      <input id="f5" placeholder="搜索关键词" title="标题" />
      <img id="f6" alt="品牌图标" title="次级标题" />
    </body></html>
    """
    assert _snapshot_element_context(dom, "#f1")["accessible_name"] == "收件人 姓名"
    assert _snapshot_element_context(dom, "#f2")["accessible_name"] == "登录账号"
    assert _snapshot_element_context(dom, "#f3")["accessible_name"] == "手机号(必填)"
    assert _snapshot_element_context(dom, "#f4")["accessible_name"] == "记住密码"
    assert _snapshot_element_context(dom, "#f5")["accessible_name"] == "搜索关键词"
    assert _snapshot_element_context(dom, "#f6")["accessible_name"] == "品牌图标"


def test_live_element_context_uses_locator_first_evaluate_even_when_page_evaluate_fails():
    """page.evaluate 不可用或抛错时，经 locator.first.evaluate(_LIVE_EL_JS) 成功提取活体上下文。"""
    expected = {
        "text": "提交",
        "path": "html:nth-of-type(1)>body:nth-of-type(1)>button:nth-of-type(1)",
        "siblings": [],
        "attrs": {"id": "sub"},
        "accessible_name": "提交",
    }
    eval_calls: list[tuple[str, dict[str, Any]]] = []

    class _First:
        def evaluate(self, js, **kwargs):
            eval_calls.append((js, kwargs))
            return expected

    class _Loc:
        first = _First()

        def count(self) -> int:
            return 1

    class _Page:
        def locator(self, sel: str):
            assert sel == "#sub"
            return _Loc()

        def evaluate(self, *_args, **_kwargs):
            raise RuntimeError("page.evaluate unavailable")

    res = _live_element_context(_Page(), "#sub")
    assert res == expected
    assert eval_calls == [(_LIVE_EL_JS, {"timeout": 500})]


def test_live_element_context_retries_without_timeout_on_typeerror():
    """locator.first.evaluate 不接受 timeout 参数时自动无参回退调用。"""
    calls: list[str] = []

    class _First:
        def evaluate(self, js):
            calls.append(js)
            return {"text": "保存", "path": "button:nth-of-type(1)", "siblings": [], "attrs": {}}

    class _Loc:
        first = _First()

        def count(self) -> int:
            return 1

    class _Page:
        def locator(self, _sel: str):
            return _Loc()

    res = _live_element_context(_Page(), "#save")
    assert res is not None and res["text"] == "保存"
    assert calls == [_LIVE_EL_JS]


def test_live_element_context_falls_back_to_page_evaluate_and_respects_non_css_spec():
    """locator 路径失败时：CSS 回退 page.evaluate(_LIVE_JS)，非 CSS LocatorSpec 不调用 CSS evaluate。"""
    page_eval_calls: list[tuple[str, str]] = []

    class _FailingLoc:
        def count(self) -> int:
            raise RuntimeError("locator broken")

    class _Page:
        def locator(self, _sel: str):
            return _FailingLoc()

        def get_by_role(self, *_args, **_kwargs):
            return _FailingLoc()

        def evaluate(self, js: str, sel: str):
            page_eval_calls.append((js, sel))
            return {
                "text": "回退成功",
                "path": "button:nth-of-type(1)",
                "siblings": [],
                "attrs": {},
            }

    css_res = _live_element_context(_Page(), "#fallback-btn")
    assert css_res is not None and css_res["text"] == "回退成功"
    assert page_eval_calls == [(_LIVE_JS, "#fallback-btn")]

    page_eval_calls.clear()
    role_spec = LocatorSpec.create("role", "button", options={"name": "提交"})
    role_res = _live_element_context(_Page(), role_spec.canonical_selector(), spec=role_spec)
    assert role_res is None
    assert page_eval_calls == []


def test_extract_element_context_falls_back_from_live_to_snapshot_to_static():
    """三级回退顺序：live 失败 → snapshot 命中；snapshot 也空 → static 使用 description/selector。"""

    class _DeadPage:
        def locator(self, _sel: str):
            raise RuntimeError("closed")

        def evaluate(self, *_args, **_kwargs):
            raise RuntimeError("closed")

    dom = '<html><body><button id="ok">确定</button></body></html>'
    from_snap = extract_element_context(_DeadPage(), dom, "#ok", description="确定按钮")
    assert from_snap.source == "snapshot"
    assert from_snap.text == "确定"

    from_static = extract_element_context(_DeadPage(), dom, "#missing", description="提交订单")
    assert from_static.source == "static"
    assert from_static.text == "提交订单"


# ===========================================================================
# 2. engine/browser.py：BrowserManager 渠道透传、上下文跟踪与防重入
# ===========================================================================


def _make_fake_playwright(launch_log: list[dict[str, Any]], closed_contexts: list[object]):
    class _FakeContext:
        def __init__(self, opts: dict[str, Any]):
            self.opts = opts
            self._close_handlers: list[Any] = []

        def once(self, event: str, handler):
            if event == "close":
                self._close_handlers.append(handler)

        def trigger_close_event(self):
            for handler in list(self._close_handlers):
                handler()

        def new_page(self):
            return types.SimpleNamespace(context=self)

        def close(self):
            closed_contexts.append(self)

    class _FakeBrowser:
        def __init__(self):
            self.closed = False

        def new_context(self, **opts):
            return _FakeContext(opts)

        def close(self):
            self.closed = True

    class _FakeChromium:
        def launch(self, **kwargs):
            launch_log.append(dict(kwargs))
            return _FakeBrowser()

    class _FakeDriver:
        def __init__(self):
            self.chromium = _FakeChromium()
            self.stopped = False

        def stop(self):
            self.stopped = True

    class _FakeSyncPlaywright:
        def start(self):
            return _FakeDriver()

    return _FakeSyncPlaywright


@pytest.mark.parametrize("channel", ["chromium", "default"])
def test_browser_manager_omits_channel_for_chromium_and_default(monkeypatch, channel):
    """channel 为 'chromium' 或 'default' 时不向 chromium.launch 传递 channel 参数。"""
    launch_log: list[dict[str, Any]] = []
    closed_contexts: list[object] = []
    monkeypatch.setattr(
        browser_mod, "sync_playwright", _make_fake_playwright(launch_log, closed_contexts)
    )

    cfg = Settings()
    cfg.browser.channel = channel
    cfg.browser.headless = True
    cfg.browser.slow_mo = 25

    with BrowserManager(cfg):
        pass

    assert len(launch_log) == 1
    assert "channel" not in launch_log[0]
    assert launch_log[0] == {"headless": True, "slow_mo": 25}


def test_browser_manager_passes_channel_for_chrome(monkeypatch):
    """channel='chrome' 时原样透传给 chromium.launch。"""
    launch_log: list[dict[str, Any]] = []
    closed_contexts: list[object] = []
    monkeypatch.setattr(
        browser_mod, "sync_playwright", _make_fake_playwright(launch_log, closed_contexts)
    )

    cfg = Settings()
    cfg.browser.channel = "chrome"
    cfg.browser.headless = False
    cfg.browser.slow_mo = 10

    with BrowserManager(cfg):
        pass

    assert launch_log == [{"headless": False, "slow_mo": 10, "channel": "chrome"}]


def test_browser_manager_guards_enter_reentry_and_tracks_new_page_contexts(monkeypatch):
    """未 __enter__ 调 new_context 报错、重入 __enter__ 报错、new_page 上下文退出时自动关闭。"""
    launch_log: list[dict[str, Any]] = []
    closed_contexts: list[object] = []
    monkeypatch.setattr(
        browser_mod, "sync_playwright", _make_fake_playwright(launch_log, closed_contexts)
    )

    manager = BrowserManager(Settings())
    with pytest.raises(RuntimeError, match="浏览器尚未启动"):
        manager.new_context()

    with manager:
        with pytest.raises(RuntimeError, match="禁止重入"):
            manager.__enter__()

        p1 = manager.new_page()
        p2 = manager.new_page()
        # 模拟调用方提前自行关闭 p1.context 并触发 close 事件 → 从跟踪列表移除
        p1.context.trigger_close_event()
        assert p1.context not in manager._contexts
        assert p2.context in manager._contexts

    # 仅尚未关闭的 p2.context 在 __exit__ 时被统一关闭
    assert closed_contexts == [p2.context]


# ===========================================================================
# 3. engine/popup_guard.py：遮罩跳过、知识异常隔离、点击失败回退与强弱信号
# ===========================================================================


class _PopupBtn:
    def __init__(
        self,
        *,
        text: str = "",
        aria_label: str | None = None,
        testid: str | None = None,
        el_id: str | None = None,
        visible: bool = True,
        fail_click: bool = False,
    ):
        self._text = text
        self._attrs = {
            "aria-label": aria_label,
            "data-testid": testid,
            "id": el_id,
        }
        self._visible = visible
        self._fail_click = fail_click
        self.clicks = 0

    def is_visible(self) -> bool:
        return self._visible

    def get_attribute(self, name: str, timeout: int = 1000):  # noqa: ARG002
        return self._attrs.get(name)

    def inner_text(self, timeout: int = 1000) -> str:  # noqa: ARG002
        return self._text

    def click(self, timeout: int = 2000) -> None:  # noqa: ARG002
        if self._fail_click:
            raise RuntimeError("click intercepted")
        self.clicks += 1


class _PopupLocList:
    def __init__(self, items: list[Any]):
        self._items = items

    def count(self) -> int:
        return len(self._items)

    def nth(self, idx: int):
        return self._items[idx]

    @property
    def first(self):
        return self._items[0]


class _PopupContainer:
    def __init__(
        self,
        *,
        text: str = "",
        buttons: list[_PopupBtn] | None = None,
        by_selector: dict[str, list[_PopupBtn]] | None = None,
        visible: bool = True,
    ):
        self._text = text
        self._buttons = buttons or []
        self._by_selector = by_selector or {}
        self._visible = visible

    def is_visible(self) -> bool:
        return self._visible

    def inner_text(self, timeout: int = 1000) -> str:  # noqa: ARG002
        return self._text

    def locator(self, selector: str):
        if selector == "button, a, [role='button']":
            return _PopupLocList(self._buttons)
        return _PopupLocList(self._by_selector.get(selector, []))


class _PopupPage:
    def __init__(self, containers: list[_PopupContainer]):
        self._containers = containers

    def locator(self, _selector: str):
        return _PopupLocList(self._containers)


def test_popup_guard_skips_backdrop_overlay_and_dismisses_next_dialog():
    """前置透明遮罩无关闭按钮时跳过，继续处理后续真实对话框并返回 True。"""
    backdrop = _PopupContainer(text="", buttons=[])
    close_btn = _PopupBtn(aria_label="关闭", testid="promo-close")
    dialog = _PopupContainer(text="新人优惠券弹窗", buttons=[close_btn])

    guard = PopupGuard(_PopupPage([backdrop, dialog]), knowledge=None)
    assert guard.dismiss_if_present() is True
    assert close_btn.clicks == 1


def test_popup_guard_isolates_knowledge_read_and_write_exceptions(caplog):
    """知识库 find_popup / add_popup 抛错时隔离降级：记 warning 且不影响启发式关闭。"""

    class _BrokenKnowledge:
        def find_popup(self, _signature: str):
            raise RuntimeError("sqlite read error")

        def add_popup(self, _feature: PopupFeature):
            raise RuntimeError("sqlite write error")

    close_btn = _PopupBtn(text="×", testid="x-close")
    dialog = _PopupContainer(text="系统通知", buttons=[close_btn])
    guard = PopupGuard(_PopupPage([dialog]), knowledge=_BrokenKnowledge())

    with caplog.at_level(logging.WARNING, logger="selfheal.engine.popup_guard"):
        assert guard.dismiss_if_present() is True

    assert close_btn.clicks == 1
    assert "弹窗特征读取失败" in caplog.text
    assert "弹窗特征沉淀失败" in caplog.text


def test_popup_guard_knowledge_click_failure_falls_back_to_heuristic(caplog):
    """知识库命中的关闭选择器点击失败时，自动回退启发式找到新关闭按钮并沉淀更新。"""
    stale_btn = _PopupBtn(testid="old-close", fail_click=True)
    real_btn = _PopupBtn(text="关闭", testid="new-close")
    added: list[PopupFeature] = []

    class _Knowledge:
        def find_popup(self, _signature: str):
            return PopupFeature(signature="活动公告", dismiss_selector='[data-testid="old-close"]')

        def add_popup(self, feature: PopupFeature):
            added.append(feature)

    dialog = _PopupContainer(
        text="活动公告",
        buttons=[real_btn],
        by_selector={'[data-testid="old-close"]': [stale_btn]},
    )
    guard = PopupGuard(_PopupPage([dialog]), knowledge=_Knowledge())

    with caplog.at_level(logging.WARNING, logger="selfheal.engine.popup_guard"):
        assert guard.dismiss_if_present() is True

    assert real_btn.clicks == 1
    assert "弹窗知识定位器点击失败" in caplog.text
    assert len(added) == 1 and added[0].dismiss_selector == '[data-testid="new-close"]'


def test_popup_guard_signal_priority_and_ignores_cancel_button():
    """强信号优先于弱信号；仅有业务「取消」按钮时不误关对话弹窗。"""
    cancel_only = _PopupContainer(text="确认删除？", buttons=[_PopupBtn(text="取消")])
    assert PopupGuard(_PopupPage([cancel_only]), knowledge=None).dismiss_if_present() is False

    weak = _PopupBtn(text="关闭订单")
    strong = _PopupBtn(text="×")
    mixed = _PopupContainer(text="订单提醒", buttons=[weak, strong])
    assert PopupGuard(_PopupPage([mixed]), knowledge=None).dismiss_if_present() is True
    assert (weak.clicks, strong.clicks) == (0, 1)


# ===========================================================================
# 4. engine/smart_wait.py：瞬时 None 重置计时、stable_ms=0、_safe_box 异常语义
# ===========================================================================


def test_wait_until_stable_resets_timer_when_bounding_box_returns_none(monkeypatch):
    """bounding_box 瞬时返回 None 必须重置稳定计时，重新累计满 stable_ms 后才返回。"""
    box = {"x": 10.0, "y": 20.0, "width": 80.0, "height": 30.0}
    # poll_ms=100, stable_ms=300：
    # t=0.0(box 起算) → t=0.1(box) → t=0.2(None 必须重置！)
    # → t=0.3(box 重新起算) → t=0.4(box) → t=0.5(box) → t=0.6(box 满 300ms 返回)
    boxes = iter([box, box, None, box, box, box, box])
    clock = {"now": 0.0}
    sleeps: list[float] = []

    def _fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["now"] = round(clock["now"] + seconds, 6)

    class _FlakyBoxLocator:
        def wait_for(self, state, timeout):  # noqa: ARG002
            return None

        def bounding_box(self, timeout=1000):  # noqa: ARG002
            return next(boxes)

    monkeypatch.setattr(
        smart_wait_mod,
        "time",
        types.SimpleNamespace(monotonic=lambda: clock["now"], sleep=_fake_sleep),
    )

    wait_until_stable(_FlakyBoxLocator(), timeout_ms=2000, stable_ms=300, poll_ms=100)
    # 若 None 未重置计时会在 t=0.3 返回；重置后必须等到 t=0.6（6 次 sleep）才返回
    assert len(sleeps) == 6
    assert clock["now"] == pytest.approx(0.6)


def test_wait_until_stable_returns_immediately_when_stable_ms_is_zero(monkeypatch):
    """stable_ms=0 时拿到非 None 的 bounding_box 立即返回，不触发任何 sleep。"""
    sleeps: list[float] = []
    monkeypatch.setattr(
        smart_wait_mod,
        "time",
        types.SimpleNamespace(monotonic=lambda: 10.0, sleep=sleeps.append),
    )

    class _SteadyLoc:
        def wait_for(self, state, timeout):  # noqa: ARG002
            return None

        def bounding_box(self, timeout=1000):  # noqa: ARG002
            return {"x": 0.0, "y": 0.0, "width": 50.0, "height": 20.0}

    wait_until_stable(_SteadyLoc(), timeout_ms=1000, stable_ms=0, poll_ms=50)
    assert sleeps == []


def test_safe_box_degrades_ordinary_errors_and_propagates_strict_mode_violation():
    """_safe_box：普通异常降级 None；支持无 timeout 签名；strict mode violation 必须直接上抛。"""

    class _NoTimeoutLoc:
        def bounding_box(self):
            return {"x": 1.0, "y": 2.0, "width": 3.0, "height": 4.0}

    class _DetachedLoc:
        def bounding_box(self, timeout=1000):  # noqa: ARG002
            raise RuntimeError("Element is not attached to the DOM")

    class _StrictLoc:
        def wait_for(self, state, timeout):  # noqa: ARG002
            return None

        def bounding_box(self, timeout=1000):  # noqa: ARG002
            raise RuntimeError(
                "Error: strict mode violation: locator('.btn') resolved to 2 elements"
            )

    assert _safe_box(_NoTimeoutLoc()) == {"x": 1.0, "y": 2.0, "width": 3.0, "height": 4.0}
    assert _safe_box(_DetachedLoc()) is None
    with pytest.raises(RuntimeError, match="strict mode violation"):
        _safe_box(_StrictLoc())
    with pytest.raises(RuntimeError, match="strict mode violation"):
        wait_until_stable(_StrictLoc(), timeout_ms=1000, stable_ms=100)


# ===========================================================================
# 5. tests/e2e/api/booking_client.py：离线 mock urllib.request.urlopen
# ===========================================================================


class _FakeHttpResponse:
    def __init__(self, payload: Any):
        self._raw = (
            payload.encode("utf-8")
            if isinstance(payload, str)
            else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        )

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None


def test_derive_phone_is_valid_deterministic_and_distinct():
    """_derive_phone 生成合法 11 位 13 开头手机号，同用户幂等、不同用户区分。"""
    p1 = _derive_phone("selfheal_customer")
    p2 = _derive_phone("selfheal_customer")
    p3 = _derive_phone("another_user")

    assert p1 == p2
    assert p1 != p3
    assert len(p1) == 11 and p1.startswith("13") and p1.isdigit()


def test_booking_client_business_error_code_and_404_semantics(monkeypatch):
    """HTTP 200 但 code != 0 抛 BookingApiError(code=...)；404 转 None，500/URLError 上抛。"""
    creds = BookingAdminCredentials(username="admin", password="secret")
    client = BookingApiClient("http://booking.local/api", creds)

    # 1) HTTP 200 + 业务 code=1001 → 抛 BookingApiError 且携带 code
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=15.0: _FakeHttpResponse({"code": 1001, "message": "密码错误"}),
    )
    with pytest.raises(BookingApiError, match="业务失败 code=1001") as exc_info:
        client.login_admin()
    assert exc_info.value.code == 1001

    # 2) HTTP 404 → get_user_by_username 返回 None
    def _raise_404(req, timeout=15.0):
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))

    monkeypatch.setattr(urllib.request, "urlopen", _raise_404)
    assert client.get_user_by_username("nobody") is None

    # 3) HTTP 500 → 非业务错误照常上抛 BookingApiError(code=None)
    def _raise_500(req, timeout=15.0):
        raise urllib.error.HTTPError(req.full_url, 500, "Server Error", {}, io.BytesIO(b""))

    monkeypatch.setattr(urllib.request, "urlopen", _raise_500)
    with pytest.raises(BookingApiError, match="HTTP 500") as err500:
        client.get_user_by_username("nobody")
    assert err500.value.code is None

    # 4) URLError → 连接失败上抛 BookingApiError
    def _raise_url_error(req, timeout=15.0):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", _raise_url_error)
    with pytest.raises(BookingApiError, match="连接失败"):
        client.get_user_by_username("nobody")


def test_booking_client_ensure_customer_idempotent_existing_and_register(monkeypatch):
    """ensure_customer：已存在复用不重复注册；不存在则注册并返回新 userId，同时透传 Bearer token。"""
    creds = BookingAdminCredentials(username="admin", password="secret")
    client = BookingApiClient("http://booking.local/api/", creds)
    seen_requests: list[tuple[str, str, dict[str, str], dict[str, Any] | None]] = []

    def _fake_urlopen(req: urllib.request.Request, timeout: float = 15.0):  # noqa: ARG001
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        headers = {k.lower(): v for k, v in req.header_items()}
        seen_requests.append((req.get_method(), req.full_url, headers, body))

        if req.full_url.endswith("/admin/login"):
            return _FakeHttpResponse({"code": 0, "data": {"token": "tok-xyz"}})
        if req.full_url.endswith("/user/username/existing_user"):
            return _FakeHttpResponse(
                {"code": 0, "data": {"userId": 42, "username": "existing_user"}}
            )
        if req.full_url.endswith("/user/username/new_user"):
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))
        if req.full_url.endswith("/user/register"):
            return _FakeHttpResponse({"code": 0, "data": 99})
        raise AssertionError(f"意外请求: {req.full_url}")

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    assert client.login_admin() == "tok-xyz"
    # 1) 已存在客户：直接返回 userId=42，不发起 /user/register
    assert client.ensure_customer("existing_user", "pwd123") == 42
    assert all("/user/register" not in url for _, url, _, _ in seen_requests)

    # 2) 不存在客户：GET 返回 404 后自动 POST /user/register 并带上派生手机号与 Bearer token
    assert client.ensure_customer("new_user", "pwd123") == 99
    reg_req = seen_requests[-1]
    assert reg_req[0] == "POST" and reg_req[1].endswith("/user/register")
    assert reg_req[2].get("authorization") == "Bearer tok-xyz"
    assert reg_req[3] == {
        "username": "new_user",
        "password": "pwd123",
        "phone": _derive_phone("new_user"),
        "nickname": "new_user",
    }

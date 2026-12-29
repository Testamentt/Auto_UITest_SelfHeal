# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""单元测试：Contracts / DOM / Collector / Engine 审计修复回归覆盖（无浏览器、无网络）。"""

from __future__ import annotations

import json
import re
import types
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from selfheal.collect.collector import SceneCollector, resolve_real_frame
from selfheal.config import HealingConfig, ProbeConfig, Settings
from selfheal.contracts import CallSite, HealOutcome, LocatorSpec, resolve_playwright_locator
from selfheal.dom import (
    Element,
    build_compact_dom,
    build_stable_selector,
    compute_page_fingerprint,
    extract_element_context,
    is_native_control,
    is_xpath_selector,
    parse_interactive_elements,
)
from selfheal.dom.compact import _truncate
from selfheal.dom.extractor import _LIVE_EL_JS
from selfheal.dom.fingerprint import _url_path
from selfheal.dom.parser import _NATIVE_ATTRS_JS, _NATIVE_SELECTOR
from selfheal.engine.base_page import BasePage
from selfheal.engine.healing_locator import (
    HealingFailedError,
    HealingFrameLocator,
    HealingLocator,
)
from selfheal.engine.smart_wait import _safe_box, wait_until_stable

pytestmark = pytest.mark.unit


class _TimeoutErr(Exception):
    """类名含 Timeout 以触发自愈分支。"""


# ---------------------------------------------------------------------------
# 1. contracts.py
# ---------------------------------------------------------------------------


def test_resolve_playwright_locator_strips_has_placeholders_and_forwards_visible():
    """根 css/xpath 与链环 locator 仅透传 has_text/has_not_text，剥离 has/has_not；filter 保留 visible。"""
    calls: list[tuple[str, tuple, dict]] = []

    class _DummyLoc:
        def locator(self, *a, **kw):
            calls.append(("locator", a, kw))
            return self

        def filter(self, *a, **kw):
            calls.append(("filter", a, kw))
            return self

    class _DummyPage:
        def locator(self, *a, **kw):
            calls.append(("page.locator", a, kw))
            return _DummyLoc()

    spec = LocatorSpec.create(
        "css",
        ".card",
        options={"has": "*", "has_not": "*", "has_text": "VIP", "has_not_text": "已过期"},
        chain=[
            {
                "op": "locator",
                "value": ".row",
                "options": {"has": "*", "has_text": re.compile(r"价格\d+")},
            },
            {
                "op": "filter",
                "options": {"has": "*", "has_not": "*", "visible": False, "has_text": "可用"},
            },
        ],
    )
    resolve_playwright_locator(_DummyPage(), spec.canonical_selector(), spec)

    assert calls[0] == ("page.locator", (".card",), {"has_text": "VIP", "has_not_text": "已过期"})
    assert calls[1][0] == "locator"
    assert calls[1][1] == (".row",)
    assert set(calls[1][2].keys()) == {"has_text"}
    assert isinstance(calls[1][2]["has_text"], re.Pattern)
    assert calls[2] == ("filter", (), {"has_text": "可用", "visible": False})


def test_locatorspec_has_opaque_filter():
    """has_opaque_filter 准确识别根与链环中的 has / has_not 占位符。"""
    plain = LocatorSpec.create("css", ".card", options={"has_text": "VIP"})
    assert plain.has_opaque_filter() is False

    root_has = LocatorSpec.create("css", ".card", options={"has": "*"})
    assert root_has.has_opaque_filter() is True

    root_has_not = LocatorSpec.create("css", ".card", options={"has_not": "*"})
    assert root_has_not.has_opaque_filter() is True

    chain_has = plain.with_chain_op({"op": "filter", "options": {"visible": True}})
    assert chain_has.has_opaque_filter() is False

    chain_opaque = chain_has.with_chain_op(
        {"op": "locator", "value": ".x", "options": {"has": "*"}}
    )
    assert chain_opaque.has_opaque_filter() is True


def test_locatorspec_canonical_selector_preserves_css_options_and_compat():
    """无选项 css/xpath 保持 L1 原样兼容；带 has_text 等选项拼后缀防撞键。"""
    assert LocatorSpec.from_selector("#submit").canonical_selector() == "#submit"
    assert LocatorSpec.from_selector("//button").canonical_selector() == "//button"

    spec_a = LocatorSpec.create("css", ".row", options={"has_text": "订单A"})
    spec_b = LocatorSpec.create("css", ".row", options={"has_text": "订单B"})
    assert spec_a.canonical_selector() == '.row[has_text="订单A"]'
    assert spec_b.canonical_selector() == '.row[has_text="订单B"]'
    assert spec_a.canonical_selector() != spec_b.canonical_selector()

    chained = spec_a.with_chain_op({"op": "first"})
    assert chained.canonical_selector() == '.row[has_text="订单A"] >> first'


def test_locatorspec_intent_text_extracts_css_and_chain_locator_has_text_and_alt_title():
    """intent_text 补提 css/xpath 根与 op=locator 子链的 has_text，及 alt_text/title。"""
    spec = LocatorSpec.create(
        "css",
        ".card",
        options={"has_text": "VIP套餐"},
        chain=[{"op": "locator", "value": ".btn", "options": {"has_text": "立即购买"}}],
    )
    assert spec.intent_text() == "VIP套餐 立即购买"

    assert LocatorSpec.create("alt_text", "企业Logo").intent_text() == "企业Logo"
    assert LocatorSpec.create("title", "关闭弹窗").intent_text() == "关闭弹窗"


@pytest.mark.parametrize(
    ("selector", "expected_kind"),
    [
        ("//button[@id='ok']", "xpath"),
        ("XPATH=//button", "xpath"),
        ("XPath=//button", "xpath"),
        (".//span", "xpath"),
        ("(//div)[1]", "xpath"),
        ("(.//div)[1]", "xpath"),
        ("..", "xpath"),
        ("div >> //button", "xpath"),
        ("#submit", "css"),
        ('[title="a >> //b"]', "css"),
    ],
)
def test_locatorspec_from_selector_aligns_with_is_xpath_selector(selector, expected_kind):
    spec = LocatorSpec.from_selector(selector)
    assert spec.kind == expected_kind
    assert is_xpath_selector(selector) is (expected_kind == "xpath")


def test_locatorspec_alt_text_and_title_first_class_resolve():
    """alt_text 与 title 作为一等 LocatorKind 在根定位器直接经 get_by_alt_text / get_by_title 回放。"""
    seen: list[tuple] = []

    class _P:
        def get_by_alt_text(self, val, **kw):
            seen.append(("alt_text", val, kw))
            return "ALT_LOC"

        def get_by_title(self, val, **kw):
            seen.append(("title", val, kw))
            return "TITLE_LOC"

    spec_alt = LocatorSpec.create("alt_text", "品牌图标", options={"exact": True})
    spec_title = LocatorSpec.create("title", re.compile("帮助"))
    assert resolve_playwright_locator(_P(), spec_alt.canonical_selector(), spec_alt) == "ALT_LOC"
    assert (
        resolve_playwright_locator(_P(), spec_title.canonical_selector(), spec_title) == "TITLE_LOC"
    )
    assert seen[0] == ("alt_text", "品牌图标", {"exact": True})
    assert seen[1][0] == "title" and isinstance(seen[1][1], re.Pattern)


def test_callsite_from_mapping_handles_non_mapping_and_bad_line():
    """损坏 JSON 中的非 Mapping（list/str/int）安全返回 None，非法 line 回落 0。"""
    for bad in ([1, 2], "oops", 42, True, object()):
        assert CallSite.from_mapping(bad) is None  # type: ignore[arg-type]
    cs = CallSite.from_mapping({"file": "a.py", "line": "not-an-int", "function": "f"})
    assert cs == CallSite(file="a.py", line=0, function="f", class_name=None)


# ---------------------------------------------------------------------------
# 2. engine/healing_locator.py
# ---------------------------------------------------------------------------


class _StubRawLocator:
    def __init__(
        self, name: str = "raw", *, raises: BaseException | None = None, count_val: int = 1
    ):
        self.name = name
        self._raises = raises
        self._count = count_val
        self.calls: list[tuple] = []
        self.clicked = 0

    @property
    def first(self):
        return self

    @property
    def last(self):
        return self

    def count(self):
        return self._count

    def wait_for(self, **kw):
        if self._raises is not None:
            raise self._raises
        return None

    def nth(self, idx: int = 0, **kw):
        self.calls.append(("nth", idx, kw))
        return _StubRawLocator(f"{self.name}.nth({idx})")

    def locator(self, target, **kw):
        self.calls.append(("locator", target, kw))
        return _StubRawLocator(f"{self.name}.locator")

    def filter(self, **kw):
        self.calls.append(("filter", kw))
        return _StubRawLocator(f"{self.name}.filter")

    def get_by_role(self, role, **kw):
        self.calls.append(("get_by_role", role, kw))
        return _StubRawLocator(f"{self.name}.role")

    def get_by_alt_text(self, text, **kw):
        self.calls.append(("get_by_alt_text", text, kw))
        return _StubRawLocator(f"{self.name}.alt")

    def get_by_title(self, text, **kw):
        self.calls.append(("get_by_title", text, kw))
        return _StubRawLocator(f"{self.name}.title")

    def and_(self, other):
        self.calls.append(("and_", other))
        return _StubRawLocator(f"{self.name}.and")

    def or_(self, other):
        self.calls.append(("or_", other))
        return _StubRawLocator(f"{self.name}.or")

    def click(self, *a, **kw):
        self.clicked += 1
        if self._raises is not None:
            raise self._raises
        return f"clicked:{self.name}"


class _StubPage:
    def __init__(self, locators: dict[str, _StubRawLocator], url: str = "https://shop.local/home"):
        self._locators = locators
        self.url = url

    def locator(self, sel, **kw):
        return self._locators[sel]


class _StubOrch:
    def __init__(self, outcomes: list[HealOutcome]):
        self._outcomes = list(outcomes)
        self.runs: list[tuple] = []

    def run(self, sel, desc=None, failure=None, use_knowledge=True, action=None):
        self.runs.append((sel, desc, use_knowledge))
        return self._outcomes.pop(0)

    def commit_pending(self, aid):
        return None

    def discard_pending(self, aid):
        return None


@pytest.mark.parametrize("root_cause", ["high_risk_page_excluded", "dry_run"])
def test_p0_2_resolve_uncertain_blocks_fallback_on_excluded_and_dry_run(root_cause):
    """P0-2：高风险页豁免与 dry_run 强制抛 HealingFailedError，绝不允许 fallback 绕过。"""
    cfg = HealingConfig(on_uncertain="use_fallback")
    fb_loc = _StubRawLocator("fb")
    page = _StubPage({"#old": _StubRawLocator("old", raises=_TimeoutErr("t")), "#fb": fb_loc})
    orch = _StubOrch([HealOutcome(success=False, root_cause=root_cause, proposed_selector="#prop")])
    hl = HealingLocator(page.locator("#old"), page, "#old", cfg, orch, fallback="#fb")

    with pytest.raises(HealingFailedError) as ei:
        hl._heal_and_resolve()
    assert root_cause in str(ei.value)
    assert fb_loc.clicked == 0


def test_p0_2_popup_guard_skipped_on_dry_run_and_excluded_url():
    """P0-2：dry_run 或命中 exclude_url_patterns 时跳过 PopupGuard.dismiss_if_present()。"""

    class _SpyPopup:
        def __init__(self):
            self.calls = 0

        def dismiss_if_present(self):
            self.calls += 1
            return True

    # 1) dry_run=True → 跳过清弹窗
    cfg_dry = HealingConfig(dry_run=True, probe=ProbeConfig(enabled=False))
    popup1 = _SpyPopup()
    page1 = _StubPage({"#old": _StubRawLocator("old", raises=_TimeoutErr("t"))})
    hl1 = HealingLocator(
        page1.locator("#old"),
        page1,
        "#old",
        cfg_dry,
        _StubOrch([HealOutcome(success=False, root_cause="dry_run")]),
        popup_guard=popup1,  # type: ignore[arg-type]
    )
    with pytest.raises(HealingFailedError):
        hl1.click()
    assert popup1.calls == 0

    # 2) URL 命中 exclude_url_patterns → 跳过清弹窗
    cfg_ex = HealingConfig(
        exclude_url_patterns=["*://*/pay*"],
        probe=ProbeConfig(enabled=False),
    )
    popup2 = _SpyPopup()
    page2 = _StubPage(
        {"#old": _StubRawLocator("old", raises=_TimeoutErr("t"))},
        url="https://shop.local/pay/checkout",
    )
    hl2 = HealingLocator(
        page2.locator("#old"),
        page2,
        "#old",
        cfg_ex,
        _StubOrch([HealOutcome(success=False, root_cause="high_risk_page_excluded")]),
        popup_guard=popup2,  # type: ignore[arg-type]
    )
    with pytest.raises(HealingFailedError):
        hl2.click()
    assert popup2.calls == 0


def test_p0_3_healing_locator_alt_text_title_and_or_and_locator_unwrap():
    """P0-3：get_by_alt_text/title 剥离增强参数；locator/and_/or_ 自动解包 .native 且 spec 可 JSON 化。"""
    raw_root = _StubRawLocator("root")
    raw_other = _StubRawLocator("other")
    page = _StubPage({"#root": raw_root, "#other": raw_other})
    cfg = HealingConfig()
    root = HealingLocator(
        raw_root, page, "#root", cfg, None, spec=LocatorSpec.from_selector("#root")
    )
    other = HealingLocator(
        raw_other, page, "#other", cfg, None, spec=LocatorSpec.from_selector("#other")
    )

    alt_loc = root.get_by_alt_text("Logo", description="图标", fallback="#fb", exact=True)
    title_loc = root.get_by_title("关闭", description="关闭按钮", fallback="#fb")
    nested = root.locator(other)
    and_loc = root.and_(other)
    or_loc = root.or_(other)

    assert ("get_by_alt_text", "Logo", {"exact": True}) in raw_root.calls
    assert ("get_by_title", "关闭", {}) in raw_root.calls
    assert ("locator", raw_other, {}) in raw_root.calls
    assert ("and_", raw_other) in raw_root.calls
    assert ("or_", raw_other) in raw_root.calls
    assert isinstance(and_loc, HealingLocator) and isinstance(or_loc, HealingLocator)
    assert nested._spec is not None and nested._spec.has_opaque_filter() is True
    assert and_loc._spec is not None and and_loc._spec.has_opaque_filter() is True
    assert or_loc._spec is not None and or_loc._spec.has_opaque_filter() is True
    for loc in (alt_loc, title_loc, nested, and_loc, or_loc):
        json.dumps(asdict(loc._spec), ensure_ascii=False)


def test_p0_3_healing_frame_locator_first_last_nth_alt_title_and_locator_unwrap():
    """P0-3：HealingFrameLocator 补齐 first/last/nth、alt_text/title 与 locator(HealingLocator) 解包。"""

    class _FakeRawFL:
        def __init__(self, tag: str = "fl"):
            self.tag = tag
            self.calls: list[tuple] = []

        @property
        def first(self):
            return _FakeRawFL(f"{self.tag}.first")

        @property
        def last(self):
            return _FakeRawFL(f"{self.tag}.last")

        def nth(self, idx: int):
            return _FakeRawFL(f"{self.tag}.nth({idx})")

        def locator(self, target, **kw):
            self.calls.append(("locator", target, kw))
            return _StubRawLocator("fl_loc")

        def get_by_alt_text(self, text, **kw):
            self.calls.append(("get_by_alt_text", text, kw))
            return _StubRawLocator("fl_alt")

        def get_by_title(self, text, **kw):
            self.calls.append(("get_by_title", text, kw))
            return _StubRawLocator("fl_title")

    raw_fl = _FakeRawFL()
    cfg = HealingConfig()
    fl = HealingFrameLocator(
        raw_fl, SimpleNamespace(url="https://demo"), ("iframe.card",), cfg, None
    )

    assert fl.first.frame_chain == ("iframe.card >> nth=0",)
    assert fl.last.frame_chain == ("iframe.card >> nth=-1",)
    assert fl.nth(2).frame_chain == ("iframe.card >> nth=2",)

    alt = fl.get_by_alt_text("头像", description="用户头像", fallback="#fb", exact=True)
    title = fl.get_by_title("详情", description="查看详情")
    assert alt._spec is not None and alt._spec.kind == "alt_text"
    assert title._spec is not None and title._spec.kind == "title"
    assert ("get_by_alt_text", "头像", {"exact": True}) in raw_fl.calls
    assert ("get_by_title", "详情", {}) in raw_fl.calls

    raw_child = _StubRawLocator("child")
    child_hl = HealingLocator(
        raw_child,
        SimpleNamespace(url=""),
        "#child",
        cfg,
        None,
        spec=LocatorSpec.from_selector("#child"),
    )
    fl_loc = fl.locator(child_hl)
    assert ("locator", raw_child, {}) in raw_fl.calls
    assert fl_loc._spec is not None and fl_loc._spec.has_opaque_filter() is True


def test_p0_3_get_by_role_aria_description_and_regex_normalization():
    """P0-3：get_by_role 支持 aria_description 透传，误传 re.Pattern 给 description 不致 .strip() 崩溃。"""
    raw = _StubRawLocator("root")
    page = _StubPage({"#root": raw})
    cfg = HealingConfig()
    hl = HealingLocator(raw, page, "#root", cfg, None, spec=LocatorSpec.from_selector("#root"))

    # 1) aria_description 显式透传给 Playwright 原生 description=
    r1 = hl.get_by_role("button", name="删除", description="删除按钮", aria_description="高危操作")
    assert r1._description == "删除按钮"
    assert ("get_by_role", "button", {"name": "删除", "description": "高危操作"}) in raw.calls

    # 2) 误传 re.Pattern 给 description → 按 Playwright 原生 ARIA description 透传，_description 不为 Pattern
    pat = re.compile(r"危险.*")
    r2 = hl.get_by_role("button", description=pat)
    assert r2._description is None
    assert ("get_by_role", "button", {"description": pat}) in raw.calls

    # 3) 直接构造 HealingLocator 传入 re.Pattern 也安全规整为 str
    hl_pat = HealingLocator(raw, page, "#root", cfg, None, description=re.compile(r"提交订单"))
    assert hl_pat._description == "提交订单"


def test_p0_6_chain_spec_preserves_filter_visible_and_nth_keyword():
    """P0-6：LocatorSpec 保留 filter(visible=...) 与 nth(index=...) 并可经 resolve_playwright_locator 回放。"""
    raw = _StubRawLocator("root")
    page = _StubPage({"#root": raw})
    hl = HealingLocator(
        raw, page, "#root", HealingConfig(), None, spec=LocatorSpec.from_selector("#root")
    )
    derived = hl.filter(visible=False, has_text="隐藏").nth(index=2)
    assert derived._spec is not None
    assert derived._spec.chain == (
        {"op": "filter", "options": {"has_text": "隐藏", "visible": False}},
        {"op": "nth", "index": 2},
    )
    replayed_calls: list[tuple] = []

    class _ReplayLoc:
        def filter(self, **kw):
            replayed_calls.append(("filter", kw))
            return self

        def nth(self, idx):
            replayed_calls.append(("nth", idx))
            return self

    class _ReplayPage:
        def locator(self, sel, **kw):
            return _ReplayLoc()

    resolve_playwright_locator(_ReplayPage(), derived._spec.canonical_selector(), derived._spec)
    assert replayed_calls == [("filter", {"has_text": "隐藏", "visible": False}), ("nth", 2)]


def test_p1_1_popup_retry_uses_probe_and_reraises_non_timeout():
    """P1-1：清弹窗后先走快速探测防二次 30s 阻塞，且非超时异常（如 strict-mode）直接上抛。"""

    class _Popup:
        def dismiss_if_present(self):
            return True

    # 场景 A：清弹窗后快速探测仍超时 → 直接进自愈，不再调用原生动作等满 30s
    raw_broken = _StubRawLocator("old", raises=_TimeoutErr("timeout"), count_val=0)
    raw_new = _StubRawLocator("new")
    page_a = _StubPage({"#old": raw_broken, "#new": raw_new})
    orch_a = _StubOrch([HealOutcome(success=True, new_selector="#new", confidence=0.9)])
    hl_a = HealingLocator(
        raw_broken,
        page_a,
        "#old",
        HealingConfig(probe=ProbeConfig(enabled=True, timeout_ms=200)),
        orch_a,
        popup_guard=_Popup(),  # type: ignore[arg-type]
    )
    assert hl_a.click() == "clicked:new"
    assert raw_broken.clicked == 0  # 探测拦截，未白等原生动作

    # 场景 B：清弹窗后重试抛非超时异常（如 strict-mode）→ 直接上抛，不进自愈
    class _FirstTimeoutThenStrict(_StubRawLocator):
        def __init__(self):
            super().__init__("strict", count_val=1)
            self._attempt = 0

        def click(self, *a, **kw):
            self._attempt += 1
            if self._attempt == 1:
                raise _TimeoutErr("blocked by modal")
            raise RuntimeError("strict mode violation: resolved to 2 elements")

    strict_loc = _FirstTimeoutThenStrict()
    page_b = _StubPage({"#old": strict_loc})
    orch_b = _StubOrch([])
    hl_b = HealingLocator(
        strict_loc,
        page_b,
        "#old",
        HealingConfig(probe=ProbeConfig(enabled=False)),
        orch_b,
        popup_guard=_Popup(),  # type: ignore[arg-type]
    )
    with pytest.raises(RuntimeError, match="strict mode violation"):
        hl_b.click()
    assert orch_b.runs == []


def test_p1_10_chain_round2_isolates_root_fallback_from_leaf():
    """P1-10：链式定位 Round 2 修叶仅消费叶子显式 fallback，绝不误点根容器 fallback。"""

    class _ChainLoc:
        def __init__(self, key: str, broken: set[str], clicked: list[str]):
            self.key = key
            self._broken = broken
            self._clicked = clicked

        @property
        def first(self):
            return _ChainLoc(f"{self.key}.first", self._broken, self._clicked)

        def locator(self, sub: str, **kw):
            return _ChainLoc(f"{self.key}>>{sub}", self._broken, self._clicked)

        def nth(self, idx: int):
            return self

        def click(self, *a, **kw):
            if any(b in self.key for b in self._broken):
                raise _TimeoutErr(f"{self.key} timeout")
            self._clicked.append(self.key)
            return f"ok:{self.key}"

    clicked: list[str] = []
    broken = {"#leaf"}

    class _P:
        url = "https://demo"

        def locator(self, sel, **kw):
            return _ChainLoc(sel, broken, clicked)

    cfg = HealingConfig(on_uncertain="use_fallback", probe=ProbeConfig(enabled=False))

    # 1) 仅根有 fallback="#root-fb"，叶子无 fallback → Round 2 失败必须抛错，绝不点击 #root-fb
    orch1 = _StubOrch(
        [
            HealOutcome(success=True, new_selector="#form", confidence=0.9),
            HealOutcome(success=False, root_cause="not_found"),
        ]
    )
    page = _P()
    btn_no_leaf_fb = HealingLocator(
        page.locator("#form"), page, "#form", cfg, orch1, fallback="#root-fb"
    ).locator("#leaf")
    with pytest.raises(HealingFailedError):
        btn_no_leaf_fb.click()
    assert "#root-fb" not in clicked

    # 2) 叶子显式声明 fallback="#backup-btn"（经 .first 派生仍保留）→ Round 2 使用 #backup-btn
    orch2 = _StubOrch(
        [
            HealOutcome(success=True, new_selector="#form", confidence=0.9),
            HealOutcome(success=False, root_cause="not_found"),
        ]
    )
    btn_with_leaf_fb = (
        HealingLocator(page.locator("#form"), page, "#form", cfg, orch2, fallback="#root-fb")
        .locator("#leaf", fallback="#backup-btn")
        .first
    )
    assert btn_with_leaf_fb.click() == "ok:#backup-btn"
    assert clicked == ["#backup-btn"]


# ---------------------------------------------------------------------------
# 3. engine/base_page.py, browser.py, smart_wait.py
# ---------------------------------------------------------------------------


def test_base_page_frame_locator_alt_text_and_title():
    """BasePage 补齐 frame_locator / get_by_alt_text / get_by_title，并安全兼容原生/未代理方法。"""

    class _HealingLikePage:
        supports_healing_kwargs = True

        def __init__(self):
            self.calls: list[tuple] = []

        def frame_locator(self, sel):
            self.calls.append(("frame_locator", sel))
            return ("FL", sel)

        def get_by_alt_text(self, text, *, description=None, fallback=None, **kw):
            self.calls.append(("alt", text, description, fallback, kw))
            return ("ALT", text)

        # 模拟尚未代理 get_by_title 的严格底层签名（不接受 description/fallback）
        def get_by_title(self, text, *, exact=None):
            self.calls.append(("title", text, exact))
            return ("TITLE", text)

    class _Demo(BasePage):
        url = "https://demo"

    p = _HealingLikePage()
    demo = _Demo(p)  # type: ignore[arg-type]
    assert demo.frame_locator("#f1") == ("FL", "#f1")
    assert demo.get_by_alt_text("Logo", description="图标", fallback="#fb", exact=True) == (
        "ALT",
        "Logo",
    )
    assert demo.get_by_title("提示", description="忽略", exact=True) == ("TITLE", "提示")
    assert ("alt", "Logo", "图标", "#fb", {"exact": True}) in p.calls
    assert ("title", "提示", True) in p.calls


def test_browser_manager_drops_closed_context_and_blocks_reentry(monkeypatch):
    """BrowserManager 监听 context.once('close') 及时释放引用，并拒绝重复 __enter__ 防止驱动泄漏。"""
    from selfheal.engine import browser as browser_mod

    class _Ctx:
        def __init__(self):
            self._close_cbs = []
            self.closed = 0

        def once(self, event, cb):
            if event == "close":
                self._close_cbs.append(cb)

        def close(self):
            self.closed += 1
            while self._close_cbs:
                self._close_cbs.pop(0)(self)

    class _Browser:
        def new_context(self, **kw):
            return _Ctx()

        def close(self):
            pass

    class _Driver:
        chromium = SimpleNamespace(launch=lambda **kw: _Browser())

        def stop(self):
            pass

    monkeypatch.setattr(browser_mod, "sync_playwright", lambda: SimpleNamespace(start=_Driver))

    mgr = browser_mod.BrowserManager(Settings())
    with mgr:
        c1 = mgr.new_context()
        c2 = mgr.new_context()
        assert len(mgr._contexts) == 2
        c1.close()
        assert mgr._contexts == [c2]  # c1 已关闭即移出列表，无内存泄漏
        with pytest.raises(RuntimeError, match="禁止重入"):
            mgr.__enter__()
    assert mgr._contexts == []
    assert c2.closed == 1


def test_smart_wait_buffers_near_visible_timeout_and_reraises_strict_mode(monkeypatch):
    """smart_wait：临近 visible_timeout 返回后给予一次性稳定缓冲不误报超时；_safe_box 不吞 strict-mode。"""
    from selfheal.engine import smart_wait

    # 1) 模拟 wait_for 恰在 1.71s（超过 visible_timeout=1.7s 的 10ms RPC 抖动）才返回，
    #    但元素本身完全静止 → 应通过稳定窗口而非伪超时
    class _StaticNearBoundary:
        def wait_for(self, state, timeout):
            assert timeout == 1700

        def bounding_box(self, timeout=None):
            return {"x": 10, "y": 20, "width": 50, "height": 30}

    # ticks: 入口 0.0 -> iter1 before 1.71, after 1.72 -> iter2 before 1.82, after 1.82
    #        -> iter3 before 1.92, after 1.92 -> iter4 before 2.02, after 2.03 (elapsed 310ms >= 300ms)
    ticks = iter([0.0, 1.71, 1.72, 1.82, 1.82, 1.92, 1.92, 2.02, 2.03])
    monkeypatch.setattr(
        smart_wait,
        "time",
        types.SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda _s: None),
    )
    wait_until_stable(_StaticNearBoundary(), timeout_ms=2000, stable_ms=300, poll_ms=100)

    # 2) _safe_box 绝不吞掉 strict mode violation
    class _StrictLoc:
        def bounding_box(self, timeout=None):
            raise RuntimeError(
                "Error: strict mode violation: locator('button') resolved to 3 elements"
            )

    with pytest.raises(RuntimeError, match="strict mode violation"):
        _safe_box(_StrictLoc(), timeout_ms=100)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 4. collect/collector.py
# ---------------------------------------------------------------------------


def test_p1_3_inline_trace_no_empty_dir_when_not_recording(tmp_path):
    """P1-3：未注入 trace_active 且未录制（tracing.stop 抛错）时，绝不预先创建空 trace 目录。"""

    class _Tracing:
        def stop(self, path=None):
            raise RuntimeError("Must start tracing before stopping")

    class _Page:
        url = "https://demo"
        context = SimpleNamespace(tracing=_Tracing())

        def screenshot(self, **kw):
            return b""

        def content(self):
            return "<html></html>"

    trace_dir = tmp_path / "never-created-traces"
    scene = SceneCollector(_Page(), trace_dir=str(trace_dir)).capture()
    assert scene.trace_path is None
    assert not trace_dir.exists()


def test_p1_10_resolve_real_frame_3_layers_middle_unreachable_masks_only_prefix():
    """P1-10：3 层嵌套 iframe 第 2 层不可达时中止探测，仅把第 1 层可达前缀送入 screenshot(mask=...)。"""
    probed_layers: list[str] = []
    masked_labels: list[str] = []

    class _FakeLoc:
        def __init__(self, label: str):
            self.label = label

        def count(self):
            return 1

    class _FakeHandle:
        def __init__(self, rf):
            self._rf = rf
            self.disposed = False

        def content_frame(self):
            return self._rf

        def dispose(self):
            self.disposed = True

    class _FakeOwner:
        def __init__(self, name: str, rf):
            self._name = name
            self._rf = rf

        def element_handle(self, timeout=1000):
            probed_layers.append(self._name)
            return _FakeHandle(self._rf)

    class _FakeFL:
        def __init__(self, name: str, children=None, rf=None):
            self.name = name
            self._children = children or {}
            self.owner = _FakeOwner(name, rf)

        def frame_locator(self, sel: str):
            return self._children[sel]

        def locator(self, sel: str):
            return _FakeLoc(f"{self.name}:{sel}")

    f3 = _FakeFL("#f3", rf=object())
    f2 = _FakeFL("#f2", children={"#f3": f3}, rf=None)  # 中间层不可达
    f1 = _FakeFL("#f1", children={"#f2": f2}, rf=object())

    class _FakePage:
        url = "https://demo/nest3"

        def on(self, *a, **kw):
            pass

        def remove_listener(self, *a, **kw):
            pass

        def frame_locator(self, sel: str):
            return {"#f1": f1}[sel]

        def locator(self, sel: str):
            return _FakeLoc(f"page:{sel}")

        def screenshot(self, **kw):
            masked_labels.clear()
            masked_labels.extend(m.label for m in kw.get("mask") or ())
            return b"PNG"

    page = _FakePage()
    # 默认 2 元组兼容校验
    fl_default, rf_default = resolve_real_frame(page, ("#f1", "#f2", "#f3"))
    assert fl_default is f2 and rf_default is None
    assert probed_layers == ["#f1", "#f2"]  # 未触碰 #f3

    probed_layers.clear()
    _, rf_3, reachable = resolve_real_frame(page, ("#f1", "#f2", "#f3"), return_reachable=True)
    assert rf_3 is None
    assert reachable == (f1,)
    assert probed_layers == ["#f1", "#f2"]

    collector = SceneCollector(page, screenshot_mask_selectors=["input[type='password']"])
    scene = collector.capture(frame_chain=("#f1", "#f2", "#f3"))
    assert scene.screenshot == b"PNG"
    assert masked_labels == ["page:input[type='password']", "#f1:input[type='password']"]
    collector.close()


# ---------------------------------------------------------------------------
# 5. dom/ (fingerprint, parser, selector_builder, extractor, compact)
# ---------------------------------------------------------------------------


def test_fingerprint_reuses_dom_fp_and_normalizes_hash_query_and_trailing_slash(monkeypatch):
    """compute_page_fingerprint 复用 dom_fp 不重复解析 DOM；_url_path 剥 hash ?query 与非根尾斜杠。"""
    from selfheal.dom import fingerprint as fp_mod

    assert _url_path("https://x/#/login?utm=1&t=2") == "/#/login"
    assert _url_path("https://x/#/login/") == "/#/login"
    assert _url_path("https://x/orders/") == "/orders"
    assert _url_path("https://x/") == "/"
    assert _url_path("https://x/#/") == "/#/"

    dom = '<button id="ok">OK</button>'
    expected = compute_page_fingerprint("https://x/#/login", dom)
    assert compute_page_fingerprint("https://x/#/login/?tab=1", dom) == expected

    # 传入 dom_fp 时绝不触发 dom_fingerprint 解析
    def _boom(_dom):
        raise AssertionError("不应重复解析 DOM")

    monkeypatch.setattr(fp_mod, "dom_fingerprint", _boom)
    assert compute_page_fingerprint("https://x/#/login", dom, dom_fp="precomputed") == (
        compute_page_fingerprint("https://x/#/login/?k=v", None, dom_fp="precomputed")
    )


def test_dom_parser_skips_template_script_style_noscript_and_flushes_unclosed():
    """DOMParser 跳过 template/script/style/noscript 子树，并在 finalize 开头 flush 未闭合栈。"""
    dom = (
        "<html><body>"
        '<template><button id="tpl-btn">假按钮</button>'
        '<template><input id="nested-tpl"></template></template>'
        '<noscript><a id="nojs">无JS</a></noscript>'
        '<button id="real"><style>.x{color:red}</style><script>var a=1;</script>真按钮</button>'
        '<label>手机号 <input id="tel">'  # 故意未闭合 </label>
        '<button id="unclosed"><span>未闭合文本'  # 故意未闭合 </span></button>
    )
    els = parse_interactive_elements(dom)
    by_id = {e.attr("id"): e for e in els}
    assert "tpl-btn" not in by_id
    assert "nested-tpl" not in by_id
    assert "nojs" not in by_id
    assert by_id["real"].field("text") == "真按钮"
    assert by_id["tel"].field("accessible_name") == "手机号"
    assert by_id["unclosed"].field("text") == "未闭合文本"


def test_dom_parser_label_for_other_and_contenteditable_empty_and_js_map():
    """<label for='other'> 不错赋给嵌套控件；兼容空值 contenteditable；JS 预建 labelForByRoot Map。"""
    dom = (
        "<html><body>"
        '<input id="other" type="text">'
        '<label for="other">目标标签 <input id="inner" type="text"></label>'
        '<div id="ce-bare" contenteditable>可编辑1</div>'
        '<div id="ce-empty" contenteditable="">可编辑2</div>'
        '<div id="ce-false" contenteditable="false">不可编辑</div>'
        "</body></html>"
    )
    els = parse_interactive_elements(dom)
    by_id = {e.attr("id"): e for e in els}
    assert by_id["other"].field("accessible_name") == "目标标签"
    assert by_id["inner"].field("accessible_name") == ""
    assert "ce-bare" in by_id and is_native_control(by_id["ce-bare"]) is True
    assert "ce-empty" in by_id and is_native_control(by_id["ce-empty"]) is True
    assert "ce-false" not in by_id
    assert is_native_control(Element("div", [("contenteditable", "false")])) is False
    assert "[contenteditable='']" in _NATIVE_SELECTOR
    assert "labelForByRoot" in _NATIVE_ATTRS_JS
    assert "anc && !anc.htmlFor" in _NATIVE_ATTRS_JS


def test_selector_builder_collapses_text_whitespace_and_css_escapes_attr_newlines():
    """text="..." 折叠连续空白；CSS 属性选择器换行转义为 \\a 。"""
    el_text = Element("button", [])
    el_text.text = "确认   \n\t  支付"
    assert build_stable_selector(el_text) == 'text="确认 支付"'

    el_attr = Element("button", [("aria-label", "第一行\n第二行")])
    assert build_stable_selector(el_attr) == '[aria-label="第一行\\a 第二行"]'


def test_extractor_uses_spec_frame_chain_and_extracts_accname_and_shadow_siblings():
    """extract_element_context 优先走 resolve_playwright_locator，live/snapshot 补齐 accessible_name。"""
    seen: list[tuple] = []

    class _FakeLoc:
        def count(self):
            return 1

        @property
        def first(self):
            return self

        def evaluate(self, js, timeout=None):
            seen.append(("evaluate", js == _LIVE_EL_JS, timeout))
            return {
                "text": "",
                "path": "form:nth-of-type(1)>input:nth-of-type(1)",
                "siblings": ["标签"],
                "attrs": {"id": "tel"},
                "accessible_name": "联系手机",
            }

    class _FakeFL:
        def get_by_label(self, val, **kw):
            seen.append(("fl.get_by_label", val, kw))
            return _FakeLoc()

        def locator(self, sel, **kw):
            return _FakeLoc()

    class _FakePage:
        def locator(self, sel, **kw):
            raise AssertionError("有 spec 时不应退化为裸 page.locator")

        def frame_locator(self, sel):
            seen.append(("frame_locator", sel))
            return _FakeFL()

    spec = LocatorSpec.create("label", "联系手机")
    ctx_live = extract_element_context(
        _FakePage(),
        None,
        spec.canonical_selector(),
        spec=spec,
        frame_chain=("#f1",),
    )
    assert ctx_live.source == "live"
    assert ctx_live.accessible_name == "联系手机"
    assert seen == [
        ("frame_locator", "#f1"),
        ("fl.get_by_label", "联系手机", {}),
        ("evaluate", True, 500),
    ]
    assert "el.parentElement || el.parentNode" in _LIVE_EL_JS
    assert "accessible_name: acc" in _LIVE_EL_JS

    # snapshot 路径同样提取 accessible_name
    snap = (
        "<html><body>"
        '<label for="addr"><b>收货</b>地址</label>'
        '<input id="addr" type="text">'
        "</body></html>"
    )
    ctx_snap = extract_element_context(None, snap, "#addr")
    assert ctx_snap.source == "snapshot"
    assert ctx_snap.accessible_name == "收货地址"


def test_compact_dom_truncate_bounds_newlines_and_role_type_attrs():
    """compact_dom：修复 max_chars<=1 负切片，折叠文本换行，输出 role 与 type 属性。"""
    assert _truncate("abcdef", 0) == ""
    assert _truncate("abcdef", -3) == ""
    assert _truncate("abcdef", 1) == "…"
    assert _truncate("a", 1) == "a"
    assert _truncate("abcdef", 3) == "ab…"

    dom = (
        "<html><body>"
        '<input id="email" type="email" role="textbox" placeholder="邮箱">'
        '<button id="go" type="submit">立即\n  提交</button>'
        "</body></html>"
    )
    rows = build_compact_dom(dom)
    joined = "\n".join(rows)
    assert "type='email'" in joined
    assert "role='textbox'" in joined
    assert "type='submit'" in joined
    assert "text='立即 提交'" in joined
    assert all("\n" not in row for row in rows)

"""单元测试：阶段 1 契约（CallSite / LocatorSpec / @skip_selfheal_frame）、双栈归因、AccName 与简报。"""

from __future__ import annotations

import json
import re
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest
from scripts import heal_brief

from selfheal.agent.context import selector_exists
from selfheal.agent.persistence import PersistenceHandler
from selfheal.agent.strategies.heuristic import HeuristicStrategy
from selfheal.collect.collector import Scene
from selfheal.config import Settings
from selfheal.contracts import (
    CallSite,
    HealOutcome,
    LocatorSpec,
    resolve_playwright_locator,
    skip_selfheal_frame,
)
from selfheal.dom import ElementContext, build_compact_dom, parse_interactive_elements
from selfheal.engine.healing_locator import _resolve_test_nodeid
from selfheal.knowledge.store import KnowledgeStore
from selfheal.plugin.healing_page import HealingPage
from selfheal.reporting.hooks import HealingRecord, HealingReporter

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 1. LocatorSpec：正则序列化、深拷贝隔离、canonical_selector 与 resolve_playwright_locator
# ---------------------------------------------------------------------------


def test_locatorspec_regex_json_roundtrip_and_resolve():
    """re.Pattern 出现在 value / options['name'] / filter(has_text=...) 均严格可 JSON 序列化并可还原。"""
    pat_name = re.compile(r"提交|下单", re.IGNORECASE)
    pat_text = re.compile(r"价格\d+", re.MULTILINE)
    pat_root = re.compile(r"欢迎.*")

    spec_role = LocatorSpec.create(
        "role",
        "button",
        options={"name": pat_name, "exact": False},
        chain=[{"op": "filter", "options": {"has_text": pat_text}}],
    )
    spec_text = LocatorSpec.create("text", pat_root)

    # 必须能 100% 经过 asdict + json.dumps 往返
    dumped = json.dumps(asdict(spec_role), ensure_ascii=False)
    assert '"__regex__"' in dumped
    json.dumps(asdict(spec_text), ensure_ascii=False)

    calls: list[tuple] = []

    class _FakeLoc:
        def filter(self, **kw):
            calls.append(("filter", kw))
            return self

        def count(self):
            return 1

    class _FakePage:
        def locator(self, sel, **kw):
            calls.append(("locator", sel, kw))
            return _FakeLoc()

        def get_by_role(self, role, **kw):
            calls.append(("get_by_role", role, kw))
            return _FakeLoc()

        def get_by_text(self, text, **kw):
            calls.append(("get_by_text", text, kw))
            return _FakeLoc()

    page = _FakePage()
    resolve_playwright_locator(page, spec_role.canonical_selector(), spec_role)
    assert calls[0][0] == "get_by_role"
    assert calls[0][1] == "button"
    assert isinstance(calls[0][2]["name"], re.Pattern)
    assert calls[0][2]["name"].pattern == r"提交|下单"
    assert calls[0][2]["name"].flags & re.IGNORECASE
    assert calls[1][0] == "filter"
    assert isinstance(calls[1][1]["has_text"], re.Pattern)
    assert calls[1][1]["has_text"].pattern == r"价格\d+"

    calls.clear()
    resolve_playwright_locator(page, spec_text.canonical_selector(), spec_text)
    assert calls[0][0] == "get_by_text"
    assert isinstance(calls[0][1], re.Pattern)
    assert calls[0][1].pattern == r"欢迎.*"


def test_locatorspec_create_defensive_copy_isolates_caller_mutation():
    """LocatorSpec.create 必须深拷贝隔离外部传入的 options 与 chain，事后修改原容器不影响 spec。"""
    opts = {"name": "提交", "exact": True}
    chain = [{"op": "filter", "options": {"has_text": "订单"}}]
    spec = LocatorSpec.create("role", "button", options=opts, chain=chain)

    opts["name"] = "篡改"
    chain[0]["options"]["has_text"] = "篡改2"
    chain.append({"op": "first"})

    assert spec.options["name"] == "提交"
    assert len(spec.chain) == 1
    assert spec.chain[0]["options"]["has_text"] == "订单"


def test_locatorspec_canonical_selector_compat_and_escaping():
    """css/xpath 零链保持原样（L1 兼容）；文本含 `>>` 转义防拆分；filter(has=*) 占位可 JSON 化。"""
    assert LocatorSpec.from_selector("#submit-btn").canonical_selector() == "#submit-btn"
    assert (
        LocatorSpec.from_selector("//button[@id='ok']").canonical_selector() == "//button[@id='ok']"
    )
    assert (
        LocatorSpec.from_selector("xpath=//button[@id='ok']").canonical_selector()
        == "xpath=//button[@id='ok']"
    )

    spec_arrows = LocatorSpec.create("text", "下一步 >>")
    canon = spec_arrows.canonical_selector()
    assert canon == 'text:"下一步 >>"'

    chained = spec_arrows.with_chain_op({"op": "filter", "options": {"has": "*"}})
    assert chained.canonical_selector() == 'text:"下一步 >>" >> filter[has=*]'
    json.dumps(asdict(chained), ensure_ascii=False)


def test_resolve_playwright_locator_without_spec_uses_page_locator():
    """无 spec 时直接走 page.locator(selector)，不反解析规范串。"""
    seen: list[str] = []

    class _P:
        def locator(self, sel):
            seen.append(sel)
            return self

        def count(self):
            return 1

    page = _P()
    assert selector_exists(page, "#old") is True
    assert seen == ["#old"]


# ---------------------------------------------------------------------------
# 2. 双栈归因、@skip_selfheal_frame、链式 get_by_* & filter(has=.native)
# ---------------------------------------------------------------------------


class _FakeRawLocator:
    def __init__(self, *, count_val: int = 1, raises: BaseException | None = None):
        self._count = count_val
        self._raises = raises
        self.received_filters: list[dict] = []

    @property
    def first(self):
        return self

    def count(self):
        return self._count

    def nth(self, idx: int):
        return self

    def wait_for(self, **kwargs):
        return None

    def locator(self, sel, **kw):
        return _FakeRawLocator(count_val=self._count, raises=self._raises)

    def get_by_role(self, role, **kw):
        return _FakeRawLocator(count_val=self._count, raises=self._raises)

    def get_by_label(self, text, **kw):
        return _FakeRawLocator(count_val=self._count, raises=self._raises)

    def get_by_placeholder(self, text, **kw):
        return _FakeRawLocator(count_val=self._count, raises=self._raises)

    def get_by_text(self, text, **kw):
        return _FakeRawLocator(count_val=self._count, raises=self._raises)

    def get_by_test_id(self, tid, **kw):
        return _FakeRawLocator(count_val=self._count, raises=self._raises)

    def filter(self, **kw):
        self.received_filters.append(kw)
        return self

    def click(self, *args, **kwargs):
        if self._raises is not None:
            raise self._raises
        return "clicked"


class _FakeRawPage:
    def __init__(self, raw_map: dict[str, _FakeRawLocator] | None = None):
        self.url = "https://example.com/order"
        self.raw_map = raw_map or {}
        self.calls: list[tuple[str, Any, dict]] = []

    def locator(self, sel, **kw):
        self.calls.append(("locator", sel, kw))
        return self.raw_map.get(sel, _FakeRawLocator())

    def get_by_role(self, role, **kw):
        self.calls.append(("get_by_role", role, kw))
        return self.raw_map.get(f"role:{role}", _FakeRawLocator())

    def get_by_label(self, text, **kw):
        self.calls.append(("get_by_label", text, kw))
        return self.raw_map.get(f"label:{text}", _FakeRawLocator())

    def get_by_placeholder(self, text, **kw):
        self.calls.append(("get_by_placeholder", text, kw))
        return _FakeRawLocator()

    def get_by_text(self, text, **kw):
        self.calls.append(("get_by_text", text, kw))
        return _FakeRawLocator()

    def get_by_test_id(self, tid, **kw):
        self.calls.append(("get_by_test_id", tid, kw))
        return _FakeRawLocator()


class _TimeoutErr(Exception):
    """类名含 Timeout 以触发自愈分支。"""


class _PomBaseHelper:
    @skip_selfheal_frame
    def build_btn(self, page, role, name):
        return page.get_by_role(role, name=name)

    @skip_selfheal_frame
    def click_loc(self, loc):
        return loc.click()


class _DemoOrderPom(_PomBaseHelper):
    def __init__(self, page):
        self.page = page
        # 在 __init__ 构造，经过 @skip_selfheal_frame 基类方法，defined_at 必须落在本方法行
        self.submit_btn = self.build_btn(page, "button", "提交")

    def trigger_submit(self):
        # 在另一业务方法触发动作，invoked_at 必须落在本方法行（!= defined_at）
        return self.click_loc(self.submit_btn)


def test_dual_callsite_attribution_and_skip_decorator():
    """验证 POM 构造点 vs 触发点双栈分离、类名识别与 @skip_selfheal_frame 零开销穿透。"""
    settings = Settings()
    settings.healing.probe.enabled = False
    settings.llm.enabled = False
    settings.vision.enabled = False

    failing = _FakeRawLocator(count_val=0, raises=_TimeoutErr("timeout"))
    raw_page = _FakeRawPage({"role:button": failing, "#new-ok": _FakeRawLocator()})
    hp = HealingPage(
        raw_page,
        settings,
        knowledge=KnowledgeStore(),
        enabled_override=True,
        test_nodeid="tests/t.py::test_ok",
    )

    class _FakeOrch:
        supports_attribution_kwargs = True

        def __init__(self):
            self.runs: list[dict] = []

        def run(self, sel, desc=None, **kw):
            self.runs.append({"sel": sel, "desc": desc, **kw})
            return HealOutcome(
                success=True,
                new_selector="#new-ok",
                confidence=0.95,
                strategy="heuristic",
                locator_kind=kw["locator_spec"].kind,
            )

        def commit_pending(self, aid):
            return None

        def discard_pending(self, aid):
            return None

    fake_orch = _FakeOrch()
    hp._orchestrator = fake_orch  # 注入受控替身收集透传参数

    pom = _DemoOrderPom(hp)
    assert pom.trigger_submit() == "clicked"
    assert len(fake_orch.runs) == 1
    captured = fake_orch.runs[0]
    assert captured["defined_at"] is not None
    assert captured["invoked_at"] is not None
    assert captured["defined_at"].class_name == "_DemoOrderPom"
    assert captured["invoked_at"].class_name == "_DemoOrderPom"
    assert captured["defined_at"].function == "__init__"
    assert captured["invoked_at"].function == "trigger_submit"
    assert captured["defined_at"].line != captured["invoked_at"].line
    assert captured["test_nodeid"] == "tests/t.py::test_ok"
    assert captured["locator_spec"].kind == "role"
    # auto_description 干净意图词：不能包含 "role=" 英文壳
    assert captured["desc"] == "提交"


def test_healing_locator_chained_get_by_and_filter_has_native_unwrap():
    """验证 HealingLocator.filter(has=other_healing_locator) 解包 .native 与链式 get_by_* 归因到根。"""
    settings = Settings()
    settings.llm.enabled = False
    settings.vision.enabled = False
    raw_item = _FakeRawLocator()
    raw_badge = _FakeRawLocator()
    raw_page = _FakeRawPage({".item": raw_item, ".badge": raw_badge})
    hp = HealingPage(raw_page, settings, knowledge=KnowledgeStore(), enabled_override=True)

    root = hp.locator(".item")
    badge = hp.locator(".badge")
    target = root.filter(has=badge, has_text="VIP").get_by_role("button", name="删除")

    assert len(raw_item.received_filters) == 1
    # 传给底层 Playwright 的必须是原生 Locator（badge.native），而非 HealingLocator 代理
    assert raw_item.received_filters[0]["has"] is raw_badge
    assert target._defined_at == root._defined_at
    assert target._spec is not None
    canon = target._spec.canonical_selector()
    assert "filter[has=*" in canon
    assert 'role:"button"[name="删除"]' in canon
    # 确保 LocatorSpec 依然 100% 可 JSON 序列化
    json.dumps(asdict(target._spec), ensure_ascii=False)


# ---------------------------------------------------------------------------
# 3. test_nodeid 清洗 & HealingRecord / xdist 分片 CallSite 往返
# ---------------------------------------------------------------------------


def test_resolve_test_nodeid_prefers_explicit_and_strips_pytest_stage(monkeypatch):
    assert _resolve_test_nodeid("tests/a.py::test_x") == "tests/a.py::test_x"
    for stage in ("setup", "call", "teardown"):
        monkeypatch.setenv("PYTEST_CURRENT_TEST", f"tests/e2e/test_demo.py::test_one ({stage})")
        assert _resolve_test_nodeid(None) == "tests/e2e/test_demo.py::test_one"
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert _resolve_test_nodeid(None) is None


def test_healing_record_asdict_and_shard_roundtrip_preserves_callsite(tmp_path):
    """asdict + JSON 落盘后通过 HealingRecord(**d) 反序列化必须还原为 CallSite 实例。"""
    from tests.conftest import _read_shards, _write_shard

    rec = HealingRecord(
        original_selector='role:"button"[name="旧"]',
        new_selector="#new-btn",
        strategy="heuristic",
        confidence=0.92,
        root_cause="not_found",
        success=True,
        verified=True,
        defined_at=CallSite(
            file="tests/pom.py", line=12, function="__init__", class_name="OrderPom"
        ),
        invoked_at=CallSite(file="tests/pom.py", line=25, function="submit", class_name="OrderPom"),
        test_nodeid="tests/test_order.py::test_submit",
        locator_kind="role",
    )
    _write_shard(tmp_path, "gw0", [rec], {"llm_calls": 0})
    records, _ = _read_shards(tmp_path)
    assert len(records) == 1
    restored = records[0]
    assert isinstance(restored.defined_at, CallSite)
    assert isinstance(restored.invoked_at, CallSite)
    assert restored.defined_at == rec.defined_at
    assert restored.invoked_at == rec.invoked_at
    assert restored.test_nodeid == "tests/test_order.py::test_submit"
    assert restored.locator_kind == "role"


def test_persistence_verified_uses_spec_for_get_by_role():
    """PersistenceHandler._record 必须经 resolve_playwright_locator 校验原 get_by_* 是否仍失效。"""

    class _P:
        def locator(self, sel):
            raise AssertionError(f"不应该用裸 locator() 解析 {sel}")

        def get_by_role(self, role, **kw):
            # 返回 0 个匹配：说明旧 get_by_role 已确定失效 → verified=True（真自愈）
            return _FakeRawLocator(count_val=0)

    reporter = HealingReporter()
    handler = PersistenceHandler(Settings(), KnowledgeStore(), reporter, embedding=None, page=_P())
    spec = LocatorSpec.create("role", "button", options={"name": "旧按钮"})
    from selfheal.agent.context import HealingContext

    ctx = HealingContext(
        scene=Scene(url="https://example.com"),
        original_selector=spec.canonical_selector(),
        description="旧按钮",
        dom_fingerprint=None,
        page_fingerprint="fp",
        defined_at=CallSite("tests/p.py", 10, "__init__", "Pom"),
        invoked_at=CallSite("tests/p.py", 18, "click", "Pom"),
        test_nodeid="tests/t.py::test_1",
        locator_spec=spec,
    )
    outcome = HealOutcome(success=True, new_selector="#new", strategy="heuristic", confidence=0.95)
    handler._record(spec.canonical_selector(), outcome, context=ctx)
    assert len(reporter.records) == 1
    rec = reporter.records[0]
    assert rec.verified is True
    assert rec.locator_kind == "role"
    assert rec.defined_at == ctx.defined_at


# ---------------------------------------------------------------------------
# 4. W3C AccName 静态解析、semantic_text 去重、启发式与简报对齐
# ---------------------------------------------------------------------------


def test_w3c_accname_priority_and_label_control_exclusion():
    """静态 DOMParser 与浏览器端对齐：aria-labelledby > aria-label > label[for] > 祖先label > placeholder > alt > title。"""
    dom = """
    <html><body>
      <span id="lbl-hidden" style="display:none">手机号</span>
      <input id="in-lby" aria-labelledby="lbl-hidden" aria-label="忽略label" />
      <label for="in-for"><b>收货</b>地址</label>
      <input id="in-for" placeholder="默认占位" />
      <label>所在城市 <select id="sel-city"><option>北京</option><option>上海</option></select></label>
      <input id="in-alt" alt="图标alt" title="图标title" />
      <input id="in-ph" placeholder="请输入备注" />
    </body></html>
    """
    els = parse_interactive_elements(dom)
    by_id = {e.attr("id"): e for e in els}
    assert by_id["in-lby"].field("accessible_name") == "手机号"
    assert by_id["in-for"].field("accessible_name") == "收货地址"
    assert by_id["sel-city"].field("accessible_name") == "所在城市"
    assert "北京" not in by_id["sel-city"].field("accessible_name")
    assert by_id["in-alt"].field("accessible_name") == "图标alt"
    assert by_id["in-ph"].field("accessible_name") == "请输入备注"

    # 启发式能靠 <label for> 命中有 accessible_name 但无 innerText 的受控 <input>
    cand = HeuristicStrategy().repair(Scene(url="u", dom_snapshot=dom), "#old-addr", "收货地址")
    assert cand is not None
    assert cand.selector == "#in-for"
    assert cand.confidence >= 0.85

    # 紧凑 DOM 展示 acc=，但不重复冗余 text / aria-label
    rows = build_compact_dom(dom)
    joined = "\n".join(rows)
    assert "acc='收货地址'" in joined or 'acc="收货地址"' in joined


def test_element_context_semantic_text_deduplicates_accessible_name():
    """placeholder 提升为 accessible_name 时，semantic_text 不得重复计入两次。"""
    ctx = ElementContext(
        text="",
        accessible_name="请输入手机号",
        attrs={"placeholder": "请输入手机号", "title": "请输入手机号"},
    )
    tokens = ctx.semantic_text.split()
    assert tokens == ["请输入手机号"]


def test_heal_brief_stage1_columns_separation():
    """阶段 1 records 传入 heal_brief 时：模块/写法 与 Page/层 三列语义明确区分。"""
    rec = {
        "original_selector": 'role:"button"[name="提交"]',
        "new_selector": '[data-testid="submit-btn"]',
        "strategy": "heuristic",
        "confidence": 0.95,
        "root_cause": "not_found",
        "success": True,
        "verified": True,
        "round": 1,
        "escalate": False,
        "defined_at": {
            "file": "tests/e2e/pages/order_page.py",
            "line": 14,
            "function": "__init__",
            "class_name": "OrderPage",
        },
        "invoked_at": {
            "file": "tests/e2e/pages/order_page.py",
            "line": 28,
            "function": "submit",
            "class_name": "OrderPage",
        },
        "test_nodeid": "tests/e2e/test_order.py::test_checkout",
        "locator_kind": "role",
    }
    md = heal_brief.render_brief([rec])
    assert "| 模块 / 写法 | tests/e2e/pages/order_page.py · role |" in md
    assert (
        "| Page 或层 | OrderPage · 定义 tests/e2e/pages/order_page.py:14 → 触发 tests/e2e/pages/order_page.py:28 |"
        in md
    )
    assert "| 失败阶段 | tests/e2e/test_order.py::test_checkout |" in md
    assert "未采集" not in md.split("## 明细", 1)[1]
    assert Path("README.md").exists()

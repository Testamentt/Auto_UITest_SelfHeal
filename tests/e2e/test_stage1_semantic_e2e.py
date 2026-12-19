"""端到端测试：阶段 1 浏览器端 W3C AccName 提取、get_by_* / 链式 filter(.native) 自愈与双栈归因。"""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import expect

from selfheal.contracts import CallSite, skip_selfheal_frame
from selfheal.dom.parser import parse_interactive_elements_native

pytestmark = [pytest.mark.e2e, pytest.mark.healing]

_PAGE_URL = (Path(__file__).resolve().parent / "pages" / "stage1_semantic_page.html").as_uri()


class _Stage1Base:
    @skip_selfheal_frame
    def build_label(self, page, label_text: str):
        return page.get_by_label(label_text)

    @skip_selfheal_frame
    def fill_loc(self, loc, value: str):
        loc.fill(value)


class _Stage1OrderPom(_Stage1Base):
    def __init__(self, page):
        self.page = page
        self.phone_input = page.locator("#phone-old", description="联系手机")
        # 故意使用旧 role name，触发 get_by_role 自愈为 [data-testid="stage1-submit"]
        self.submit_btn = page.get_by_role("button", name="确认提交订单")

    def complete_order(self, phone: str):
        self.phone_input.fill(phone)
        self.submit_btn.click()


def test_native_accname_handles_hidden_labelledby_and_select_label(offline_healing_page):
    """浏览器端 _NATIVE_ATTRS_JS 正确处理 display:none 的 aria-labelledby 并跳过 <select><option> 文本。"""
    offline_healing_page.goto(_PAGE_URL)
    elements = parse_interactive_elements_native(offline_healing_page._page)
    by_id = {e.attr("id"): e for e in elements}

    assert by_id["phone-v2"].field("accessible_name") == "联系手机"
    assert by_id["city-v2"].field("accessible_name") == "所在城市"
    assert "北京" not in by_id["city-v2"].field("accessible_name")


def test_stage1_get_by_role_accname_and_attribution_e2e(offline_healing_page):
    """验证 <label>/aria-labelledby 受控输入与 get_by_role 自愈、expect(.native) 及阶段 1 白名单归因字段。"""
    offline_healing_page.goto(_PAGE_URL)
    pom = _Stage1OrderPom(offline_healing_page)
    pom.complete_order("13800138000")

    expect(offline_healing_page.locator("#stage1-result").native).to_have_text(
        "submitted:13800138000"
    )
    # get_by_role().native 解包可直接交给 Playwright expect()
    expect(offline_healing_page.get_by_role("button", name="提交订单").native).to_be_visible()

    records = offline_healing_page.reporter.records
    assert len(records) >= 2
    role_rec = next(r for r in records if r.locator_kind == "role")
    assert role_rec.success is True
    assert role_rec.verified is True
    assert isinstance(role_rec.defined_at, CallSite)
    assert isinstance(role_rec.invoked_at, CallSite)
    assert role_rec.defined_at.class_name == "_Stage1OrderPom"
    assert role_rec.invoked_at.class_name == "_Stage1OrderPom"
    assert role_rec.defined_at.function == "__init__"
    assert role_rec.invoked_at.function == "complete_order"
    assert role_rec.defined_at.line != role_rec.invoked_at.line
    assert (
        role_rec.test_nodeid
        and "test_stage1_get_by_role_accname_and_attribution_e2e" in role_rec.test_nodeid
    )


def test_stage1_chained_filter_has_native_unwrap(offline_healing_page):
    """验证 page.locator(...).filter(has=healing_locator).get_by_role(...) 真实执行与重定位自愈。"""
    offline_healing_page.goto(_PAGE_URL)
    child_marker = offline_healing_page.get_by_text("普通商品")
    # 故意写失效子选择器 .act-old（fallback 不提供），触发链中段自愈
    target = (
        offline_healing_page.locator(".item")
        .filter(has=child_marker)
        .locator(".act-old", description="删除")
    )
    target.click()

    expect(offline_healing_page.locator("#stage1-result").native).to_have_text("item-deleted")

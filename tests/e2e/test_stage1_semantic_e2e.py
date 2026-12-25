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


def test_native_accname_handles_hidden_labelledby_and_select_label(offline_healing_page, tmp_path):
    """浏览器端 _NATIVE_ATTRS_JS 严格遵循 W3C 优先级：display:none 的 aria-labelledby 优先于 <label for>，并跳过 <select><option>。"""
    # 1) 验证归档演示页基础行为
    offline_healing_page.goto(_PAGE_URL)
    elements = parse_interactive_elements_native(offline_healing_page._page)
    by_id = {e.attr("id"): e for e in elements}
    assert by_id["phone-v2"].field("accessible_name") == "联系手机"
    assert by_id["city-v2"].field("accessible_name") == "所在城市"
    assert "北京" not in by_id["city-v2"].field("accessible_name")

    # 2) 防假绿专项页：hidden aria-labelledby 文本与可见 <label for> 刻意不同，证明确实取自 hidden 节点
    distinct_html = tmp_path / "hidden_labelledby.html"
    distinct_html.write_text(
        """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
        <style>.sr-only { display: none; }</style></head><body>
        <span id="hidden-lbl" class="sr-only">收货人联系电话</span>
        <label for="distinct-phone">普通标签</label>
        <input id="distinct-phone" type="text" aria-labelledby="hidden-lbl" />
        </body></html>""",
        encoding="utf-8",
    )
    offline_healing_page.goto(distinct_html.as_uri())
    d_elems = parse_interactive_elements_native(offline_healing_page._page)
    d_by_id = {e.attr("id"): e for e in d_elems}
    assert d_by_id["distinct-phone"].field("accessible_name") == "收货人联系电话"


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


def test_stage1_all_four_remaining_semantic_entries_heal(offline_healing_page, tmp_path):
    """补齐 get_by_label / get_by_placeholder / get_by_test_id / get_by_text 四个语义入口的真实浏览器自愈闭环。"""
    sem_html = tmp_path / "four_semantic_entries.html"
    sem_html.write_text(
        """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"></head><body>
        <form>
          <label for="email-v2">电子邮箱</label>
          <input id="email-v2" type="email" />
          <input id="note-v2" type="text" placeholder="请输入备注信息" />
          <button type="button" id="help-v2" data-testid="stage1-help">查看配送说明</button>
          <button type="button" id="del-v2">删除</button>
        </form>
        <div id="stage1-result"></div>
        <script>
          document.getElementById("help-v2").addEventListener("click", function () {
            document.getElementById("stage1-result").textContent =
              "help:" + document.getElementById("email-v2").value + "|" + document.getElementById("note-v2").value;
          });
          document.getElementById("del-v2").addEventListener("click", function () {
            document.getElementById("stage1-result").textContent = "item-deleted";
          });
        </script>
        </body></html>""",
        encoding="utf-8",
    )
    offline_healing_page.goto(sem_html.as_uri())

    # 1) get_by_label 漂移（「电子邮箱地址」→ 匹配 <label for="email-v2">电子邮箱）
    offline_healing_page.get_by_label("电子邮箱地址", description="电子邮箱").fill("qa@example.com")
    # 2) get_by_placeholder 漂移（「请输入备注说明」→ 经 W3C AccName placeholder 回退匹配 #note-v2）
    offline_healing_page.get_by_placeholder("请输入备注说明", description="备注信息").fill(
        "加急发货"
    )
    # 3) get_by_test_id 漂移（stage1-help-old → 匹配 data-testid="stage1-help"）
    offline_healing_page.get_by_test_id("stage1-help-old", description="查看配送说明").click()
    expect(offline_healing_page.locator("#stage1-result").native).to_have_text(
        "help:qa@example.com|加急发货"
    )
    # 4) get_by_text 漂移（确认删除 → 匹配按钮文本「删除」）
    offline_healing_page.get_by_text("确认删除", description="删除").click()
    expect(offline_healing_page.locator("#stage1-result").native).to_have_text("item-deleted")

    kinds = {r.locator_kind for r in offline_healing_page.reporter.records if r.success}
    assert {"label", "placeholder", "testid", "text"}.issubset(kinds)

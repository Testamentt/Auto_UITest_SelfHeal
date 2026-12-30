# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""端到端测试：风控硬边界的真实链路验证（需浏览器内核，-m e2e）。

`healing.dry_run` 与 `healing.exclude_url_patterns` 是项目对外的两条"安全闸门"
（架构文档「预期与风险」明确把它们列为生产使用前必须对齐的边界），但此前只有
手写字符串匹配的单元测试：真实 `page.url` 与 glob 的匹配、dry_run 下"不换定位器 /
不落库 / 只出建议"的端到端语义，都没有浏览器级护栏。

另外 `tests/conftest.py` 的 e2e 基线守卫会在本机 `dry_run: true` 时直接 fail ——
等于把这两条最该守的风控边界排除在每个 e2e 之外。本文件用**显式注入配置**的方式
（不经 session 级 settings）绕开该守卫，把边界真正跑一遍。

用例统一使用**无 fallback** 的失效定位器：带 fallback 的定位器在 dry_run 下会走 D6
兜底正常完成动作，反而测不到"只报告不执行"的语义。
"""

from pathlib import Path

import pytest

from selfheal.config import Settings
from selfheal.engine.healing_locator import HealingFailedError
from selfheal.knowledge.schema import RepairCase
from selfheal.knowledge.store import KnowledgeStore
from selfheal.plugin.healing_page import HealingPage
from tests.e2e.pages.demo_page import DemoPage

pytestmark = [pytest.mark.e2e, pytest.mark.healing]

# 演示页里真实存在的元素：`#user-field-old` 已失效（改版后是 [data-testid="username"]）
# 而**没有 fallback** —— dry_run / 豁免下必须按原生语义失败，不会被兜底掩盖。
STALE_NO_FALLBACK = "#user-field-old"


def _offline(settings: Settings, tmp_path: Path) -> Settings:
    """关掉模型与持久化知识库并重定向取证目录：风控边界测试不该依赖网络或污染仓库目录。"""
    settings.knowledge.backend = "memory"
    settings.llm.enabled = False
    settings.vision.enabled = False
    settings.embedding.enabled = False
    settings.browser.evidence_dir = str(tmp_path / "evidence")
    return settings


def _dry_run_settings(tmp_path: Path) -> Settings:
    """开启 dry_run 的独立配置（不改 session 级 settings，避免污染其它用例）。"""
    settings = Settings()
    settings.healing.dry_run = True
    settings.healing.fix_proposals = True  # dry_run 的建议要能写出来才有可观测落点
    return _offline(settings, tmp_path)


@pytest.fixture
def dry_run_page(context, tmp_path, monkeypatch):
    """注入 dry_run 的自愈页面（独立内存知识库 + 建议产物落到 tmp）。"""
    from selfheal.reporting import fix_proposals

    monkeypatch.setattr(fix_proposals, "FIX_PROPOSALS_DIR", tmp_path / "fix-proposals")
    monkeypatch.setattr(fix_proposals, "FIX_PROPOSALS_MD", tmp_path / "fix-proposals.md")
    monkeypatch.setattr(fix_proposals, "REVIEW_QUEUE_PATH", tmp_path / "review-queue.md")

    store = KnowledgeStore()
    page = HealingPage(context.new_page(), _dry_run_settings(tmp_path), knowledge=store)
    page._dry_run_tmp = tmp_path  # 供断言使用
    page._dry_run_store = store
    yield page
    page.close()


def test_dry_run_reports_proposal_but_does_not_apply(dry_run_page):
    """dry_run：建议产出，但**不实际换定位器**——原失效步骤仍然失败。

    关键语义：dry_run 是"仅报告不执行"，所以失效定位器依旧点不到、fill 不了；
    不会出现"看起来通过了但其实没修"的假绿灯。
    """
    demo = DemoPage(dry_run_page)
    demo.open()
    with pytest.raises(HealingFailedError):
        demo_run = dry_run_page.locator(STALE_NO_FALLBACK, description="用户名输入框")
        demo_run.fill("tester")  # 无 fallback → 自愈被 dry_run 拦住 → 明确失败

    # 没有真的填入（未应用建议）
    assert dry_run_page.locator('[data-testid="username"]').input_value() == ""
    # 但建议已落盘（人审出口有东西可看）
    assert (dry_run_page._dry_run_tmp / "fix-proposals").exists()
    # 未沉淀知识库（dry_run 不得写库）
    assert dry_run_page._dry_run_store.count_repairs() == 0
    # 审计记录必须自解释：dry_run 的修复建议不得被当成"真修好了"，
    # 且审计明确记为 dry_run（主动拦截未应用），不得误标成 rounds_exhausted/escalate
    roots = {record.root_cause for record in dry_run_page.reporter.records}
    assert "dry_run" in roots
    assert "rounds_exhausted" not in roots
    assert not [record for record in dry_run_page.reporter.records if record.success]
    assert not any(record.escalate for record in dry_run_page.reporter.records)


def test_dry_run_does_not_reuse_cached_knowledge(context, tmp_path, monkeypatch):
    """dry_run 命中知识库也不复用（跳过知识早返回），仍只产建议。"""
    from selfheal.reporting import fix_proposals

    monkeypatch.setattr(fix_proposals, "FIX_PROPOSALS_DIR", tmp_path / "fix-proposals")
    monkeypatch.setattr(fix_proposals, "FIX_PROPOSALS_MD", tmp_path / "fix-proposals.md")
    monkeypatch.setattr(fix_proposals, "REVIEW_QUEUE_PATH", tmp_path / "review-queue.md")

    store = KnowledgeStore()
    store.add_repair(
        RepairCase(
            original_selector=STALE_NO_FALLBACK,
            new_selector='[data-testid="username"]',
            strategy="heuristic",
            confidence=0.99,
            page_url="file:///demo",
        )
    )
    page = HealingPage(context.new_page(), _dry_run_settings(tmp_path), knowledge=store)
    try:
        DemoPage(page).open()
        with pytest.raises(HealingFailedError):
            page.locator(STALE_NO_FALLBACK, description="用户名输入框").fill("tester")
        # 未填入：dry_run 没有"应用"缓存修复
        assert page.locator('[data-testid="username"]').input_value() == ""
        # 知识库条数未增加（没有回写）
        assert store.count_repairs() == 1
    finally:
        page.close()


# --- 高风险页豁免 ---

# 演示页 URL 形如 file:///E:/.../demo_page.html：下面两种 glob 写法都是真实用法
EXCLUDE_PATTERNS = [["file://*"], ["*demo_page.html*"]]


@pytest.fixture
def excluded_page(context, request, tmp_path):
    """按给定 glob 模式注入豁免页面（参数化为 patterns 列表）。"""
    settings = Settings()
    settings.healing.exclude_url_patterns = request.param
    store = KnowledgeStore()
    page = HealingPage(context.new_page(), _offline(settings, tmp_path), knowledge=store)
    page._guard_store = store
    yield page
    page.close()


@pytest.mark.parametrize("excluded_page", EXCLUDE_PATTERNS, indirect=True)
def test_excluded_url_blocks_healing(excluded_page):
    """URL 命中 exclude_url_patterns → 不触发自愈，原步骤按原生超时失败。

    真实 `page.url` 是 `file:///E:/.../demo_page.html`：`file://*` 与 `*demo_page.html*`
    两种常见写法都要能命中（证明 glob 匹配在真实 URL 上成立，而不只是手写字符串）。
    """
    DemoPage(excluded_page).open()
    with pytest.raises(HealingFailedError):
        excluded_page.locator(STALE_NO_FALLBACK, description="用户名输入框").fill("tester")

    # 未做任何修复动作（无成功自愈记录）
    assert not [record for record in excluded_page.reporter.records if record.success]
    # 知识库无沉淀
    assert excluded_page._guard_store.count_repairs() == 0
    # 豁免事件本身被记录（"只报告"的落点，供看板追溯）
    reasons = {record.root_cause for record in excluded_page.reporter.records}
    assert "high_risk_page_excluded" in reasons


def test_unmatched_url_pattern_still_heals(context, tmp_path):
    """模式不匹配时自愈必须照常工作（豁免不能误伤整条链路）。"""
    settings = Settings()
    settings.healing.exclude_url_patterns = ["*://example.com/pay*"]  # 不匹配 file:// 演示页
    store = KnowledgeStore()
    page = HealingPage(context.new_page(), _offline(settings, tmp_path), knowledge=store)
    try:
        demo = DemoPage(page)
        demo.open()
        # 同一失效定位器：未被豁免 → 自愈把它修好并完成 fill
        page.locator(STALE_NO_FALLBACK, description="用户名输入框").fill("tester")
        assert page.locator('[data-testid="username"]').input_value() == "tester"
    finally:
        page.close()

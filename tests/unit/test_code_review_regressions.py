# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""单元测试：专项回归测试（DOM/启发式/语义/编排/熔断/前端/配置/脚本）。"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

import numpy as np
import pytest
from pydantic import ValidationError
from scripts import ab_compare, knowledge_admin, notify, verify_case

from selfheal.agent.context import HealingContext
from selfheal.agent.diagnose import Diagnoser
from selfheal.agent.fix_generator import FixGenerator
from selfheal.agent.orchestrator import HealOutcome
from selfheal.agent.strategies.base import RepairCandidate
from selfheal.agent.strategies.heuristic import HeuristicStrategy
from selfheal.agent.strategies.semantic import SemanticStrategy, _description_has_basis
from selfheal.collect.collector import Scene
from selfheal.config import (
    ActionWaitConfig,
    BrowserConfig,
    CircuitBreakerConfig,
    HealingConfig,
    Settings,
    VisionConfig,
)
from selfheal.dom import (
    Element,
    ElementContext,
    build_stable_selector,
    extract_element_context,
    parse_interactive_elements,
)
from selfheal.engine.healing_locator import HealingFailedError, HealingLocator
from selfheal.engine.popup_guard import PopupGuard
from selfheal.knowledge.schema import RepairCase
from selfheal.knowledge.sqlite_store import SqliteKnowledgeStore
from selfheal.knowledge.store import KnowledgeStore
from selfheal.llm._exceptions import TransientUnavailableError
from selfheal.llm.base import LLMClient
from selfheal.llm.embedding import NgramEmbedding
from selfheal.llm.io import extract_json
from selfheal.llm.resilience import CircuitBreaker, ResilientLLMClient, RetryPolicy
from selfheal.reporting.dashboard import render_dashboard
from selfheal.reporting.hooks import HealingRecord, HealingReporter

pytestmark = pytest.mark.unit


def test_build_stable_selector_escapes_numeric_and_hyphen_ids():
    """数字或连字符数字开头的 id 不能直接拼成 CSS `#id`。"""
    assert build_stable_selector(Element(tag="button", attrs={"id": "123"})) == '[id="123"]'
    assert build_stable_selector(Element(tag="button", attrs={"id": "-1"})) == '[id="-1"]'
    assert build_stable_selector(Element(tag="button", attrs={"id": "submit_1"})) == "#submit_1"


def test_snapshot_context_ignores_comments_script_style_and_keeps_explicit_text():
    """静态上下文提取跳过注释/脚本/样式，但保留显式文本选择器匹配。"""
    dom = (
        "<html><head><style>.btn{content:'登录'}</style></head>"
        "<body><!-- 登录 --><script>const label='登录';</script>"
        '<div><button id="real-login">登录</button></div></body></html>'
    )
    ctx_css = extract_element_context(None, dom, "#real-login")
    ctx_txt = extract_element_context(None, dom, 'text="登录"')
    ctx_has = extract_element_context(None, dom, ':has-text("登录")')

    assert "button" in ctx_css.tag_path
    assert "button" in ctx_txt.tag_path
    assert "button" in ctx_has.tag_path


def test_dom_parser_handles_unclosed_nested_tags_and_submit_input_value():
    """未闭合嵌套标签不串入后续按钮文本，且 submit 输入框提取 value。"""
    dom = (
        "<div><span>旧标签</div>"
        '<button id="ok">确认</button>'
        '<input type="submit" id="send" value="提交表单">'
    )
    elements = parse_interactive_elements(dom)
    by_id = {el.attr("id"): el for el in elements}
    assert by_id["ok"].field("text") == "确认"
    assert by_id["send"].field("text") == "提交表单"


def test_heuristic_guards_single_char_word_boundary_and_native_control_tie_break():
    """单字与非整词不触发强包含信号；大小写不敏感与原生控件平局优先。"""
    dom = (
        "<html><body>"
        '<form data-testid="submit-form"><span>提交订单</span>'
        '<button id="x-btn">x</button>'
        '<button id="login-btn">login</button>'
        '<button id="submit-btn">Submit</button>'
        "</form></body></html>"
    )
    strategy = HeuristicStrategy()

    # 单字 "x" 不应因落在 "next" 中而命中 0.85+ 强信号
    c_single = strategy.repair(Scene(url="u", dom_snapshot=dom), "#old", "next")
    assert c_single is None or c_single.confidence < 0.85

    # 短 ASCII 词 "in" 不应因包含在 "login" 中而误命中强信号
    c_substr = strategy.repair(Scene(url="u", dom_snapshot=dom), "#old", "in")
    assert c_substr is None or c_substr.confidence < 0.85

    # 大小写不敏感匹配 Submit
    c_case = strategy.repair(Scene(url="u", dom_snapshot=dom), "#old", "submit")
    assert c_case is not None and c_case.selector == "#submit-btn"
    assert c_case.confidence >= 0.85


def test_semantic_identity_and_synonym_basis():
    """结构漂移时靠语义文本放行或拦截；同义词通过意图依据闸门。"""
    emb = NgramEmbedding()
    store = KnowledgeStore()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    case_same_text = RepairCase(
        original_selector="#old",
        new_selector='[data-testid="pay-btn"]',
        strategy="heuristic",
        confidence=0.95,
        page_url="https://example.com/order",
        page_fingerprint="fp-page",
        repair_key="old-struct-key",
        semantic_text="确认支付",
        embedding=emb.embed("确认支付"),
        embedding_version=emb.embedding_version,
        hit_count=2,
        is_verified=True,
        created_at=now,
    )
    case_diff_text = RepairCase(
        original_selector="#old",
        new_selector='[data-testid="cancel-btn"]',
        strategy="heuristic",
        confidence=0.95,
        page_url="https://example.com/order",
        page_fingerprint="fp-page",
        repair_key="old-struct-key",
        semantic_text="取消订单",
        embedding=emb.embed("取消订单"),
        embedding_version=emb.embedding_version,
        hit_count=2,
        is_verified=True,
        created_at=now,
    )

    strat = SemanticStrategy(
        store,
        embedding=emb,
        page_fingerprint="fp-page",
        element_context=ElementContext(tag_path="div > section > button", text="确认支付"),
    )
    assert strat._identity_matches(case_same_text) is True
    assert strat._identity_matches(case_diff_text) is False

    # 同义词："确认支付" 与候选 "立即下单" 满足意图依据；"删除订单" 不满足
    el = Element("button", [])
    el.text = "立即下单"
    assert _description_has_basis("确认支付", [el]) is True
    assert _description_has_basis("删除订单", [el]) is False


def test_fix_generator_early_accept_returns_highest_best():
    """后续策略触发 early_accept 时，若前面已有更高分合格候选，仍返回更高分的 best。"""
    settings = Settings()
    settings.healing.strategy_order = ["first", "second"]
    settings.healing.strategy_thresholds = {"first": 0.6, "second": 0.6}
    settings.healing.strategy_early_accept = {"first": 0.95, "second": 0.80}

    class _First:
        name = "first"

        def repair(self, scene, original_selector, description=None):
            return RepairCandidate(selector="#first", confidence=0.90, strategy="first")

    class _Second:
        name = "second"

        def repair(self, scene, original_selector, description=None):
            return RepairCandidate(selector="#second", confidence=0.82, strategy="second")

    gen = FixGenerator(
        settings=settings,
        knowledge=KnowledgeStore(),
        reporter=HealingReporter(),
        rule_diagnoser=Diagnoser(),
        llm_diagnoser=None,
        llm_client=None,
        vision_client=None,
        embedding=None,
        page=None,
        strategy_registry={"first": _First, "second": _Second},
    )
    ctx = HealingContext(
        scene=Scene(url="https://example.com", dom_snapshot="<button id='first'>A</button>"),
        original_selector="#old",
        description="A",
        dom_fingerprint=None,
        page_fingerprint="",
        element_context=None,
    )
    best, _ = gen._select_candidates(ctx, action="click")
    assert best is not None
    assert best.selector == "#first"
    assert best.confidence == pytest.approx(0.90)


class _TimeoutErr(Exception):
    """类名含 Timeout 以模拟 Playwright 超时异常。"""


class _MockActionLoc:
    def __init__(self, *, raises: BaseException | None = None, result: str = "ok"):
        self.raises = raises
        self.result = result
        self.wait_calls = 0

    def click(self, *args, **kwargs):
        if self.raises is not None:
            raise self.raises
        return self.result

    def locator(self, *args, **kwargs):
        return self

    def count(self):
        return 1

    def wait_for(self, **kwargs):
        self.wait_calls += 1


class _MockPage:
    def __init__(self, mapping):
        self.mapping = mapping

    def locator(self, selector, **kwargs):
        return self.mapping[selector]


def test_healing_locator_escalation_pending_discard_and_probe_respects_explicit_timeout():
    """校验高风险豁免不记升级、失败丢弃暂存、二级失败记录叶子、显式超时跳过快速探测。"""
    # 1) high_risk_page_excluded 与 dry_run 不记录 rounds_exhausted
    for cause in ("high_risk_page_excluded", "dry_run"):
        escalations: list[tuple] = []

        class _RiskOrch:
            def __init__(self, root_cause: str, out: list[tuple]):
                self._cause = root_cause
                self._out = out

            def run(self, sel, desc, failure=None, use_knowledge=True, action=None):
                return HealOutcome(success=False, new_selector=None, root_cause=self._cause)

            def commit_pending(self, aid):
                return None

            def discard_pending(self, aid):
                return None

            def record_escalation(self, selector, description=None, round_no=1):
                self._out.append((selector, round_no))

        cfg = HealingConfig()
        cfg.probe.enabled = False
        loc = HealingLocator(
            _MockActionLoc(raises=_TimeoutErr("timeout")),
            _MockPage({}),
            "#pay",
            cfg,
            _RiskOrch(cause, escalations),
        )
        with pytest.raises(HealingFailedError):
            loc.click()
        assert escalations == []

    # 2) 二轮叶子修复失败后，升级记录必须写 _leaf_selector 且暂存已丢弃
    discarded: list[str] = []
    escalated_selectors: list[tuple] = []

    class _ChainOrch:
        def __init__(self):
            self.n = 0

        def run(self, sel, desc, failure=None, use_knowledge=True, action=None):
            self.n += 1
            return HealOutcome(
                success=True,
                new_selector=f"#fixed-{self.n}",
                attempt_id=f"aid-{self.n}",
            )

        def commit_pending(self, aid):
            raise AssertionError("不应该提交失败的暂存")

        def discard_pending(self, aid):
            discarded.append(aid)

        def record_escalation(self, selector, description=None, round_no=1):
            escalated_selectors.append((selector, round_no))

    root_loc = _MockActionLoc(raises=_TimeoutErr("root fail"))
    leaf_loc = _MockActionLoc(raises=_TimeoutErr("leaf fail"))
    page = _MockPage(
        {
            "#fixed-1": _MockActionLoc(raises=_TimeoutErr("replay fail")),
            "#fixed-2": leaf_loc,
        }
    )
    cfg = HealingConfig()
    cfg.probe.enabled = False
    chained = HealingLocator(
        root_loc,
        page,
        "#root",
        cfg,
        _ChainOrch(),
        chain_ops=(("locator", ("#leaf",), {}, False),),
        leaf_selector="#leaf",
    )
    with pytest.raises(_TimeoutErr):
        chained.click()
    assert discarded == ["aid-1", "aid-2"]
    assert escalated_selectors == [("#leaf", 2)]

    # 3) 显式长 timeout 与 force=True 时跳过短超时探测或跳过可见性 wait_for
    explicit_loc = _MockActionLoc()
    cfg_probe = HealingConfig()
    cfg_probe.probe.enabled = True
    cfg_probe.probe.timeout_ms = 500
    hl_explicit = HealingLocator(explicit_loc, _MockPage({}), "#btn", cfg_probe, _ChainOrch())
    assert hl_explicit.click(timeout=5000) == "ok"
    assert explicit_loc.wait_calls == 0  # 显式 5000ms > 500ms 跳过快速探测
    assert hl_explicit.click(force=True) == "ok"
    assert explicit_loc.wait_calls == 0  # force=True 不做可见性等待（count == 1 直接放行）


def test_popup_guard_skips_empty_backdrop_and_closes_dialog():
    """首个匹配的透明遮罩无按钮时，继续遍历并关闭后续真实弹窗。"""

    class _Btn:
        def __init__(self, label, text):
            self._attrs = {"aria-label": label}
            self._text = text
            self.clicked = False

        def is_visible(self):
            return True

        def get_attribute(self, name):
            return self._attrs.get(name)

        def inner_text(self):
            return self._text

        def click(self, **kwargs):
            self.clicked = True

    class _BtnGroup:
        def __init__(self, items):
            self._items = items

        def count(self):
            return len(self._items)

        def nth(self, idx):
            return self._items[idx]

    class _Container:
        def __init__(self, text, buttons):
            self._text = text
            self._buttons = buttons

        def is_visible(self):
            return True

        def inner_text(self):
            return self._text

        def locator(self, sel):
            return _BtnGroup(self._buttons)

    class _ContainerGroup:
        def __init__(self, items):
            self._items = items

        def count(self):
            return len(self._items)

        def nth(self, idx):
            return self._items[idx]

    close_btn = _Btn("关闭", "关闭")
    backdrop = _Container("", [])
    dialog = _Container("系统公告", [close_btn])
    guard = PopupGuard(_MockPage({"_all": _ContainerGroup([backdrop, dialog])}))
    # 让任意容器查询返回组
    guard._page = type("P", (), {"locator": lambda self, s: _ContainerGroup([backdrop, dialog])})()
    assert guard.dismiss_if_present() is True
    assert close_btn.clicked is True


def test_knowledge_store_parity_tie_break_multi_row_update_and_semantic_guards(tmp_path):
    """内存与 SQLite 后端在同分取最新、多行更新与空/错维向量保护上保持一致。"""
    db_file = tmp_path / "k.db"
    mem = KnowledgeStore()
    sql = SqliteKnowledgeStore(str(db_file))
    try:
        emb = NgramEmbedding()
        vec = emb.embed("确认提交")
        c1 = RepairCase(
            "#old",
            "#first",
            "heuristic",
            0.9,
            "https://example.com",
            page_fingerprint="fp",
            repair_key="rk1",
            embedding=vec,
            embedding_version=emb.embedding_version,
        )
        c2 = RepairCase(
            "#old",
            "#second",
            "heuristic",
            0.9,
            "https://example.com",
            page_fingerprint="fp",
            repair_key="rk1",
            embedding=vec,
            embedding_version=emb.embedding_version,
        )
        for store in (mem, sql):
            store.add_repair(c1)
            store.add_repair(c2)

            best = store.find_by_repair_key("rk1")
            assert best is not None and best.new_selector == "#second"

            store.bump_hit("rk1")
            store.set_verified("rk1", True)
            assert store.find_semantic(b"", "fp", emb.embedding_version, k=3) == []
            assert store.find_semantic(b"123", "fp", emb.embedding_version, k=3) == []
            assert store.find_semantic(vec[:8], "fp", emb.embedding_version, k=3) == []
            assert store.find_semantic(vec, "fp", emb.embedding_version, k=0) == []
            assert len(store.find_semantic(vec, "fp", emb.embedding_version, k=2)) >= 1

        # SQLite 下两条同 repair_key 行都应被 bump_hit 与 set_verified 更新
        rows = sql._conn.execute("SELECT hit_count, is_verified FROM repairs").fetchall()
        assert all(r["hit_count"] >= 1 and r["is_verified"] == 1 for r in rows)
    finally:
        sql.close()


def test_extract_json_prefers_markdown_fence_over_prose_braces():
    """正文里含花括号干扰时，优先提取完整 JSON 围栏块。"""
    raw = '说明 {非JSON提示}\n```json\n{"selector": "#ok", "confidence": 0.9}\n```'
    parsed = extract_json(raw)
    assert parsed == {"selector": "#ok", "confidence": 0.9}


def test_embedding_is_comparable_guards():
    """向量比较前置校验：拒绝全零、错维与 NaN。"""
    emb = NgramEmbedding(dim=8)
    valid = emb.embed("提交按钮")
    assert emb.is_comparable(valid) is True
    assert emb.is_comparable(np.zeros(8, dtype=np.float32).tobytes()) is False
    assert emb.is_comparable(valid[:4]) is False
    nan_vec = np.frombuffer(valid, dtype=np.float32).copy()
    nan_vec[0] = float("nan")
    assert emb.is_comparable(nan_vec.tobytes()) is False


def test_resilience_half_open_probe_single_attempt_and_sanitized_key():
    """半开探针只发单次请求且熔断键剥离 URL 凭据与尾斜杠。"""

    class _FailTwiceLLM(LLMClient):
        def __init__(self):
            self.calls = 0

        def chat(self, messages, **kwargs):
            self.calls += 1
            raise TransientUnavailableError("429")

    now = [0.0]
    breaker = CircuitBreaker(failure_threshold=1, cooldown_s=10.0, clock=lambda: now[0])
    inner = _FailTwiceLLM()
    stats: dict[str, int | float] = {}
    client = ResilientLLMClient(
        inner,
        policy=RetryPolicy(max_retries=2, base_delay_s=0.1, jitter=False),
        breaker=breaker,
        stats=stats,
        sleep=lambda _: None,
    )
    # 第一次逻辑调用耗尽 3 次尝试并打开熔断
    with pytest.raises(TransientUnavailableError):
        client.chat([])
    assert inner.calls == 3

    # 冷却期满进入半开：探针只能试 1 次（max_retries=0），失败后立刻重开熔断
    now[0] = 11.0
    with pytest.raises(TransientUnavailableError):
        client.chat([])
    assert inner.calls == 4  # 3 + 1（不退避重试）

    # 校验 _breaker_key 脱敏且统一尾斜杠
    from selfheal.llm.resilience import _breaker_key

    bcfg = CircuitBreakerConfig()
    k1 = _breaker_key("llm", "openai", "https://user:secret@api.example.com/v1/", "m", bcfg)
    k2 = _breaker_key("llm", "openai", "https://api.example.com/v1", "m", bcfg)
    assert k1 == k2
    assert "secret" not in str(k1)


def test_config_strict_bounds_validation():
    """配置校验拒绝负数 slow_mo、越界 action_wait、倒挂单策略阈值，支持 max_tokens_field。"""
    with pytest.raises(ValidationError):
        BrowserConfig(slow_mo=-1)
    with pytest.raises(ValidationError):
        ActionWaitConfig(enabled=True, timeout_ms=300, stable_ms=300)
    with pytest.raises(ValidationError):
        HealingConfig(
            strategy_thresholds={"heuristic": 0.9}, strategy_early_accept={"heuristic": 0.8}
        )

    vcfg = VisionConfig(max_tokens_field="max_completion_tokens")
    assert vcfg.max_tokens_field == "max_completion_tokens"


def test_dashboard_responsive_a11y_dirty_records_and_inline_controls():
    """看板兼容脏数据、展示升级与韧性指标、保留 XSS 转义及交互脚本。"""
    records = [
        HealingRecord(
            "#<script>", '[data-testid="ok"]', "heuristic", 0.95, "not_found", True, True
        ),
        HealingRecord(
            "#fail", None, None, None, "rounds_exhausted", False, False, round=2, escalate=True
        ),
    ]
    records[0].confidence = "bad"  # 模拟外部 JSON 脏字段
    cost = {
        "llm_calls": 1,
        "vlm_calls": 0,
        "llm_retries": 2,
        "vlm_retries": 1,
        "circuit_open": 1,
        "llm_cost": 0.0,
        "vlm_cost": 0.0,
        "total_cost": 0.0,
    }

    html = render_dashboard(records, cost)
    assert '<meta name="viewport"' in html
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert '<script type="text/javascript">' in html
    assert "需人工 (escalated)" in html
    assert "重试次数" in html
    assert "熔断短路" in html


def test_cli_scripts_fixes_ab_skip_run_notify_verify_and_export(tmp_path, monkeypatch, capsys):
    """验证 ab_compare 去重、notify 真自愈口径、verify_case 假 key 防护与 export 完整列。"""
    # 1) notify.build_summary：success=False & verified=True 不计入 healing_verified
    summary = notify.build_summary(
        [
            {"strategy": "heuristic", "success": True, "verified": True},
            {"strategy": None, "success": False, "verified": True},
        ]
    )
    assert summary["healing_total"] == 2
    assert summary["healing_success"] == 1
    assert summary["healing_verified"] == 1

    # 2) ab_compare --skip-run 不双算 ab-records.json 与 healing-records.json
    j_dis = tmp_path / "dis.xml"
    j_heal = tmp_path / "heal.xml"
    xml = '<testsuite><testcase name="test_ab_demo[{var}]" time="0.1"/></testsuite>'
    j_dis.write_text(xml.format(var="disabled"), encoding="utf-8")
    j_heal.write_text(xml.format(var="healing"), encoding="utf-8")
    ab_rec = tmp_path / "ab-records.json"
    heal_rec = tmp_path / "healing-records.json"
    payload = {
        "records": [{"strategy": "heuristic", "success": True, "verified": True}],
        "cost": None,
    }
    ab_rec.write_text(json.dumps(payload), encoding="utf-8")
    heal_rec.write_text(json.dumps(payload), encoding="utf-8")
    out_md = tmp_path / "ab.md"

    monkeypatch.setattr(ab_compare, "AB_RECORDS_BASE", ab_rec)
    monkeypatch.setattr(ab_compare, "HEALING_RECORDS", heal_rec)
    rc = ab_compare.main(
        [
            "--skip-run",
            "--junit-disabled",
            str(j_dis),
            "--junit-healing",
            str(j_heal),
            "--out",
            str(out_md),
        ]
    )
    assert rc == 0
    md_text = out_md.read_text(encoding="utf-8")
    assert "1/1" in md_text

    # 3) verify_case 对不存在的 repair-key 返回退出码 1
    db_path = tmp_path / "verify.db"
    store = SqliteKnowledgeStore(str(db_path))
    store.add_repair(
        RepairCase(
            "#old",
            "#new",
            "heuristic",
            0.9,
            "https://example.com",
            repair_key="real-rk",
            semantic_text="提交",
        )
    )
    store.close()
    assert verify_case.main(["--db", str(db_path), "--repair-key", "nonexistent-rk"]) == 1
    assert verify_case.main(["--db", str(db_path), "--repair-key", "real-rk"]) == 0

    # 4) knowledge_admin.export_cases 包含 semantic_text 且向量转 hex
    conn = sqlite3.connect(str(db_path))
    store2 = SqliteKnowledgeStore(str(db_path))
    store2.add_repair(
        RepairCase(
            "#old2",
            "#new2",
            "heuristic",
            0.9,
            "https://example.com",
            repair_key="rk-emb",
            semantic_text="下单",
            embedding=NgramEmbedding().embed("下单"),
        )
    )
    store2.close()
    exported = knowledge_admin.export_cases(conn)
    conn.close()
    assert any(item.get("semantic_text") == "下单" for item in exported)
    assert any(
        isinstance(item.get("embedding"), str) and len(item["embedding"]) > 0 for item in exported
    )
    capsys.readouterr()

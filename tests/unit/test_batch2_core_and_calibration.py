# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""Batch 2 回归单测：P1-1 禁用/休眠透传一致、P1-2 校准闭环与数学门控、
P1-3 两轮闭环 4 处状态机修复、P1-4 L1 延迟确认与 L3 透传、P1-7 链式 XPath、
P1-8 has 解包与 alt_text/title 子链、P1-9 PopupGuard/smart_wait 短超时、
P2-1 早接受 best is candidate、P2-4 脱敏正则、P2-13 L3 分母、P2-14 PAVA 端点与导入过滤、
P2-15 熔断非探针隔离与 ReplayStore 并发原子写。
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from pydantic import ValidationError

from selfheal.agent.confidence import apply_bucket_calibration
from selfheal.agent.context import FixProposal, HealingContext
from selfheal.agent.fix_generator import FixGenerator
from selfheal.agent.persistence import PersistenceHandler
from selfheal.agent.strategies.base import RepairCandidate
from selfheal.collect.collector import ElementClip, Scene
from selfheal.config import (
    BrowserConfig,
    CalibrationBucketParams,
    CalibrationConfig,
    HealingConfig,
    Settings,
)
from selfheal.contracts import (
    FailureContext,
    HealOutcome,
    LocatorSpec,
    resolve_playwright_locator,
)
from selfheal.dom.selector_builder import is_xpath_selector
from selfheal.engine.healing_locator import HealingFrameLocator, HealingLocator
from selfheal.engine.popup_guard import PopupGuard
from selfheal.engine.smart_wait import wait_until_stable
from selfheal.knowledge.schema import CaseRef, RepairCase
from selfheal.knowledge.store import KnowledgeStore
from selfheal.llm._exceptions import FatalUnavailableError
from selfheal.llm.replay import ReplayStore, sanitize_text
from selfheal.llm.resilience import CircuitBreaker, CircuitState, RetryPolicy, _Resilience
from selfheal.plugin.healing_page import HealingPage
from selfheal.plugin.pytest_plugin import _PassthroughPage
from selfheal.reporting.hooks import HealingReporter

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import calibrate_confidence as cal_mod  # noqa: E402
import label_eval_cases as label_mod  # noqa: E402
import offline_eval as eval_mod  # noqa: E402

pytestmark = pytest.mark.unit


# --- P1-1: disabled_page 与休眠态 _PassthroughPage POM 一致性 ---


class _MiniRawLocator:
    def __init__(self, desc: str = "loc"):
        self.desc = desc
        self.calls: list[tuple[str, tuple, dict]] = []

    def locator(self, sel, **kw):
        self.calls.append(("locator", (sel,), kw))
        return _MiniRawLocator(f"{self.desc}>>{sel}")

    def filter(self, **kw):
        self.calls.append(("filter", (), kw))
        return _MiniRawLocator(f"{self.desc}>>filter")

    @property
    def first(self):
        return _MiniRawLocator(f"{self.desc}>>first")

    def nth(self, idx):
        return _MiniRawLocator(f"{self.desc}>>nth({idx})")

    def click(self, **kw):
        self.calls.append(("click", (), kw))
        return "clicked"


class _MiniRawFrameLocator:
    def __init__(self, sel: str):
        self.sel = sel

    def frame_locator(self, sel: str):
        return _MiniRawFrameLocator(f"{self.sel}>>{sel}")

    def locator(self, sel: str, **kw):
        assert "description" not in kw and "fallback" not in kw
        return _MiniRawLocator(f"frame:{self.sel}>>{sel}")

    def get_by_role(self, role: str, **kw):
        assert "description" not in kw and "fallback" not in kw
        return _MiniRawLocator(f"frame:{self.sel}>>role:{role}")


class _MiniRawPage:
    url = "https://demo.local"

    def locator(self, sel: str, **kw):
        assert "description" not in kw and "fallback" not in kw
        return _MiniRawLocator(sel)

    def get_by_role(self, role: str, **kw):
        assert "description" not in kw and "fallback" not in kw
        return _MiniRawLocator(f"role:{role}")

    def frame_locator(self, sel: str):
        return _MiniRawFrameLocator(sel)


def test_p1_1_disabled_page_and_dormant_passthrough_preserve_native_and_kwargs():
    raw_page = _MiniRawPage()
    dp = HealingPage(raw_page, Settings(), enabled_override=False)
    assert dp.locator(".row").first.native.desc == ".row>>first"
    assert dp.locator(".row").nth(0).native.desc == ".row>>nth(0)"
    assert dp.locator(".row").first.locator(".btn", description="删除").click() == "clicked"
    fl = dp.frame_locator("#f")
    assert isinstance(fl, HealingFrameLocator)
    assert not isinstance(fl, HealingLocator)
    assert fl.locator("#b", description="提交").native.desc == "frame:#f>>#b"

    # 休眠态零重依赖 _PassthroughPage
    pp = _PassthroughPage(raw_page)
    assert pp.healing_enabled is False
    assert pp.locator("#x", description="登录", fallback="#y").native.desc == "#x"
    assert pp.locator(".row").first.native.desc == ".row>>first"
    assert pp.locator(".row").nth(1).native.desc == ".row>>nth(1)"
    assert pp.frame_locator("#f").locator("#b", description="提交").native.desc == "frame:#f>>#b"


# --- P1-2 & P2-14: 校准 NaN 防御、常量 0.5 T=1.0、identity 绝对 ECE 门槛、PAVA 端点、导入过滤 ---


def test_p1_2_calibration_nan_flat_identity_gate_and_isotonic_endpoints():
    # 1) NaN 过滤不产出伪造 T=0.055
    scores = [0.2, 0.8] * 40 + [float("nan")]
    labels = [False, True] * 40 + [True]
    res = cal_mod.calibrate_bucket("heuristic", "", scores, labels)
    assert res.sample_count == 80
    assert math.isfinite(res.temperature)

    # 2) 全 0.5 平坦损失返回 T=1.0
    assert cal_mod.fit_temperature(np.full(60, 0.5), np.array([0, 1] * 30)) == 1.0

    # 3) identity 胜出 CV：绝对 ECE 很差（~0.30）仍为 uncalibrated；绝对 ECE <= 0.05 才标 calibrated
    good_raw = [0.0] * 120 + [1.0] * 120
    good_lbl = [False] * 120 + [True] * 120
    res_good = cal_mod.calibrate_bucket("heuristic", "", good_raw, good_lbl, identity_max_ece=0.05)
    assert res_good.status == "calibrated" and res_good.method == "identity"

    bad_raw = [0.5] * 80
    bad_lbl = [True] * 64 + [False] * 16  # 真实正率 0.8，raw=0.5 → ECE=0.30
    res_bad = cal_mod.calibrate_bucket("heuristic", "", bad_raw, bad_lbl, identity_max_ece=0.05)
    assert res_bad.status == "uncalibrated"

    # 4) PAVA 保留合并块双端点，不扭曲块内预测
    iso_x, iso_y = cal_mod.fit_isotonic(
        np.array([0.0, 0.25, 0.5, 0.6, 0.8, 1.0]),
        np.array([0, 0, 0, 1, 1, 1]),
    )
    assert cal_mod.apply_isotonic(np.array([0.5]), iso_x, iso_y)[0] == pytest.approx(0.0, abs=1e-6)
    assert cal_mod.apply_isotonic(np.array([0.6]), iso_x, iso_y)[0] == pytest.approx(1.0, abs=1e-6)

    # 5) 配置校验拒绝 NaN / 非单调 iso_y；运行时拒绝 NaN
    with pytest.raises(ValidationError):
        CalibrationBucketParams(method="isotonic", iso_x=[0.1, float("nan")], iso_y=[0.2, 0.8])
    with pytest.raises(ValidationError):
        CalibrationBucketParams(method="isotonic", iso_x=[0.1, 0.9], iso_y=[0.8, 0.2])
    cfg = CalibrationConfig(enabled=True)
    assert apply_bucket_calibration("heuristic", float("nan"), cfg) == (0.0, False)


def test_p2_14_label_import_filters_non_repair_records_and_uses_raw_confidence(tmp_path):
    rec_path = tmp_path / "healing-records.json"
    rec_path.write_text(
        json.dumps(
            {
                "records": [
                    {
                        "original_selector": "#a",
                        "new_selector": "#b",
                        "strategy": "semantic",
                        "calibration_key": "semantic_l25",
                        "confidence": 0.75,
                        "raw_confidence": 0.91,
                        "embedding_version": "v2-fastembed-bge-small-zh-v1.5-sem2",
                        "root_cause": "not_found",
                        "success": True,
                        "verified": True,
                    },
                    {
                        "original_selector": "#x",
                        "new_selector": None,
                        "strategy": None,
                        "confidence": 0.0,
                        "root_cause": "rounds_exhausted",
                        "success": False,
                        "escalate": True,
                    },
                    {
                        "original_selector": "#y",
                        "new_selector": None,
                        "strategy": "heuristic",
                        "confidence": 0.9,
                        "root_cause": "dry_run",
                        "success": False,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    labels_path = tmp_path / "labels.jsonl"
    added, skipped = label_mod.import_samples(rec_path, labels_path)
    assert (added, skipped) == (1, 0)
    rows = label_mod.load_labels(labels_path)
    assert rows[0]["raw_confidence"] == 0.91
    assert rows[0]["embedding_version"] == "v2-fastembed-bge-small-zh-v1.5-sem2"


# --- P1-3: 两轮闭环状态机（Round 1 commit 在 try 外 / pause 不重放链 / Round 2 非链保 spec / 豁免守卫） ---


class _TimeoutErr(Exception):
    pass


def test_p1_3_round1_commit_exception_does_not_reclick_or_report_reuse_failure():
    clicks = {"count": 0}
    reuse_fails = {"count": 0}

    class _Loc:
        def click(self, **kw):
            clicks["count"] += 1
            if clicks["count"] == 1:
                raise _TimeoutErr("first fail")
            return "ok"

        def count(self):
            return 1

    class _Page:
        url = "https://x"

        def locator(self, sel):
            return _Loc()

    class _Orch:
        def run(self, *a, **kw):
            return HealOutcome(
                success=True,
                new_selector="#ok",
                confidence=0.95,
                strategy="heuristic",
                attempt_id="a-1",
                reuse_id="r-1",
            )

        def commit_pending(self, aid):
            raise _TimeoutErr("db lock timeout")

        def discard_pending(self, aid):
            pass

        def confirm_reuse_success(self, rid):
            pass

        def report_reuse_failure(self, rid, failure=None):
            reuse_fails["count"] += 1

    cfg = HealingConfig()
    cfg.probe.enabled = False
    hl = HealingLocator(_Loc(), _Page(), "#old", cfg, _Orch())
    with pytest.raises(_TimeoutErr, match="db lock timeout"):
        hl.click()
    assert clicks["count"] == 2  # 原动作 1 次 + 重试 1 次；绝不因 commit 抛超时再点第 3 次
    assert reuse_fails["count"] == 0


def test_p1_3_non_chained_semantic_round2_keeps_locator_spec():
    seen_specs: list[LocatorSpec | None] = []

    class _Loc:
        def click(self, **kw):
            raise _TimeoutErr("always timeout")

        def count(self):
            return 1

    class _Page:
        url = "https://x"

        def locator(self, sel):
            return _Loc()

    class _Orch:
        supports_attribution_kwargs = True

        def run(self, selector, desc=None, **kw):
            seen_specs.append(kw.get("locator_spec"))
            return HealOutcome(
                success=True,
                new_selector=f"#cand-{len(seen_specs)}",
                confidence=0.9,
                strategy="heuristic",
            )

        def commit_pending(self, aid):
            pass

        def discard_pending(self, aid):
            pass

    cfg = HealingConfig()
    cfg.probe.enabled = False
    spec = LocatorSpec.create("role", "button", options={"name": "提交"})
    hl = HealingLocator(_Loc(), _Page(), spec.canonical_selector(), cfg, _Orch(), spec=spec)
    with pytest.raises(_TimeoutErr):
        hl.click()
    assert len(seen_specs) == 2
    assert seen_specs[0] == spec
    assert seen_specs[1] == spec  # 非链式 Round 2 保留 LocatorSpec，不降级为 None/css


# --- P1-4: L1 复用失败不留虚假 success=True 记录与孤儿 WebP ---


def test_p1_4_l1_reuse_failure_leaves_zero_success_records_and_zero_orphan_evidence(tmp_path):
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (60, 40), (20, 40, 60)).save(buf, format="PNG")
    png = buf.getvalue()

    ev_dir = tmp_path / "evidence"
    settings = Settings(browser=BrowserConfig(evidence_screenshots=True, evidence_dir=str(ev_dir)))
    store = KnowledgeStore()
    case = RepairCase("#old", "#cached", "heuristic", 0.95, "https://x", repair_key="rk-1")
    store.add_repair(case)
    reporter = HealingReporter()
    clip = ElementClip(png, 5, 5, 20, 10, 60, 40)
    handler = PersistenceHandler(
        settings,
        store,
        reporter,
        embedding=None,
        page=None,
        after_clip_provider=lambda _s: clip,
    )
    ctx = HealingContext(
        scene=Scene(
            url="https://x", screenshot=png, dom_snapshot="<button id='cached'>OK</button>"
        ),
        original_selector="#old",
        description="OK",
        dom_fingerprint="fp",
        page_fingerprint="pfp",
    )
    cached = HealOutcome(
        success=True, new_selector="#cached", confidence=0.95, strategy="knowledge"
    )
    out = handler.resolve(
        ctx,
        FixProposal(
            cached_outcome=cached,
            reused_case=CaseRef.from_case(case),
            reused_source="l1",
        ),
    )
    assert out.attempt_id is None and handler._pending == {}
    assert out.reuse_id is not None
    assert reporter.records == []
    assert not ev_dir.exists() or list(ev_dir.iterdir()) == []

    # 模拟重试失败：走 handle_reuse_failure，不落盘图片、不记 success=True
    handler.handle_reuse_failure(out.reuse_id, FailureContext("TimeoutError", "timeout"))
    assert reporter.records == []
    assert not ev_dir.exists() or list(ev_dir.iterdir()) == []


# --- P1-7 & P1-8: 链式 XPath 禁令、alt_text/title 子链回放、has 解包 JSON 序列化 ---


@pytest.mark.parametrize(
    "sel",
    [
        "div>>xpath=//button",
        "div >>  xpath=//button",
        "div >> (//button)[1]",
        "div >> .//button",
        "div >> ..",
    ],
)
def test_p1_7_is_xpath_selector_catches_chained_variants(sel):
    assert is_xpath_selector(sel) is True


def test_p1_8_alt_text_and_title_chain_replayed_and_has_json_safe():
    calls: list[tuple[str, tuple, dict]] = []

    class _ChainDummy:
        def locator(self, *a, **kw):
            calls.append(("locator", a, kw))
            return self

        def get_by_alt_text(self, *a, **kw):
            calls.append(("get_by_alt_text", a, kw))
            return self

        def get_by_title(self, *a, **kw):
            calls.append(("get_by_title", a, kw))
            return self

    spec = (
        LocatorSpec.from_selector("#card")
        .with_chain_op({"op": "alt_text", "value": "Logo"})
        .with_chain_op({"op": "title", "value": "Close"})
    )
    resolve_playwright_locator(_ChainDummy(), "#card", spec)
    assert [c[0] for c in calls] == ["locator", "get_by_alt_text", "get_by_title"]

    # locator(has=HealingLocator) 自动解包 .native 且 canonical_selector() 可 JSON 序列化
    raw_page = _MiniRawPage()
    hp = HealingPage(raw_page, Settings(), enabled_override=False)
    child = hp.locator("span")
    chained = hp.locator(".card").locator("button", has=child)
    assert chained._spec is not None
    assert "has=*" in chained._spec.canonical_selector()


# --- P1-9: PopupGuard 与 smart_wait 短超时传递 ---


def test_p1_9_popup_guard_and_smart_wait_pass_timeout():
    seen_timeouts: list[int | None] = []

    class _TimedLoc:
        def wait_for(self, state=None, timeout=None):
            pass

        def bounding_box(self, *, timeout=None):
            seen_timeouts.append(timeout)
            return {"x": 0, "y": 0, "width": 10, "height": 10}

        def inner_text(self, *, timeout=None):
            seen_timeouts.append(timeout)
            return "关闭"

        def get_attribute(self, name, *, timeout=None):
            seen_timeouts.append(timeout)
            return "close-btn" if name == "data-testid" else None

    wait_until_stable(_TimedLoc(), timeout_ms=1000, stable_ms=0, poll_ms=50)
    assert seen_timeouts[-1] is not None and seen_timeouts[-1] <= 1000
    assert PopupGuard._safe_text(_TimedLoc()) == "关闭"
    assert PopupGuard._stable_selector(_TimedLoc()) == '[data-testid="close-btn"]'
    assert all(t is not None and t <= 1000 for t in seen_timeouts)


# --- P2-1: 早接受短路必须校验 best is candidate ---


def test_p2_1_early_accept_requires_best_is_current_candidate():
    class _S1:
        def repair(self, *a, **kw):
            return RepairCandidate("#h", 0.80, "s1")

    class _S2:
        def repair(self, *a, **kw):
            return RepairCandidate("#s", 0.78, "s2")

    class _S3:
        called = False

        def repair(self, *a, **kw):
            _S3.called = True
            return RepairCandidate("#v", 0.92, "s3")

    settings = Settings()
    settings.healing.strategy_order = ["s1", "s2", "s3"]
    settings.healing.strategy_thresholds = {"s1": 0.6, "s2": 0.6, "s3": 0.6}
    settings.healing.strategy_early_accept = {"s1": 0.95, "s2": 0.75, "s3": 0.95}
    fg = FixGenerator(
        settings,
        KnowledgeStore(),
        HealingReporter(),
        rule_diagnoser=SimpleNamespace(diagnose=lambda *a: "unknown"),
        llm_diagnoser=None,
        llm_client=None,
        vision_client=None,
        embedding=None,
        page=None,
        strategy_registry={"s1": _S1, "s2": _S2, "s3": _S3},
    )
    ctx = HealingContext(
        scene=Scene(url="https://x"),
        original_selector="#old",
        description="btn",
        dom_fingerprint=None,
        page_fingerprint="",
    )
    best, _ = fg._select_candidates(ctx)
    assert _S3.called is True
    assert best is not None and best.selector == "#v"


# --- P2-4: 默认脱敏正则不误伤普通 DOM 标识符，且覆盖显式凭据 ---


def test_p2_4_redact_pattern_preserves_dom_ids_and_masks_explicit_secrets():
    dom_text = (
        'id="skip-navigation" class="skeleton-loader" data-testid="sku-selector" id="token-input"'
    )
    assert sanitize_text(dom_text) == dom_text

    secret_text = (
        "token=mysecretvalue123 api_key: supersecret456 Bearer abcdef1234567890 sk-secretkey999999"
    )
    cleaned = sanitize_text(secret_text)
    for raw in ("mysecretvalue123", "supersecret456", "abcdef1234567890", "sk-secretkey999999"):
        assert raw not in cleaned


# --- P2-13: offline_eval L3-local 报告分子分母分离 ---


def test_p2_13_offline_eval_l3_report_separates_pos_and_neg_false_positives():
    stats = {
        "embedding_method": "ngram",
        "embedding_version": "v1-ngram-512-sem2",
        "l2_threshold": 0.6,
        "total_cases": 10,
        "dropped_invalid_mutations": 0,
        "l1": {"pos_total": 1, "pos_hit": 1, "neg_total": 1, "neg_miss": 1, "false_positive": 0},
        "l2": {
            "standard_total": 1,
            "standard_hit": 1,
            "standard_false_positive": 0,
            "cold_total": 1,
            "cold_must_fail_passed": 1,
        },
        "l25": "N/A (ngram)",
        "l3_local": {
            "pos_total": 4,
            "retrieval_hit": 2,
            "e2e_accept_hit": 2,
            "neg_total": 2,
            "pos_false_positive": 2,
            "neg_false_positive": 0,
            "false_positive": 2,
            "l1_miss_violations": [],
        },
        "l4": "N/A (offline)",
    }
    report = eval_mod.render_offline_report(stats)
    assert "负样本误采纳 0/2（0.0%）" in report
    assert "正例误愈 2/4（50.0%）" in report


# --- P2-15: 熔断非探针失败不中断半开探针 & ReplayStore overwrite=False 原子性 ---


def test_p2_15_non_probe_fatal_does_not_abort_other_half_open_probe(tmp_path):
    now = [0.0]
    cb = CircuitBreaker(failure_threshold=1, cooldown_s=10.0, clock=lambda: now[0])
    res = _Resilience(
        name="LLM",
        prefix="llm",
        policy=RetryPolicy(max_retries=0),
        breaker=cb,
        stats={},
        sleep=lambda _: None,
    )

    def _run_concurrent():
        # 先在 CLOSED 期进入 run()，在调用体内部模拟外部把熔断器推进到 HALF_OPEN 且另一线程领走探针
        def _fn():
            cb.record_failure()  # -> OPEN
            now[0] = 20.0
            assert cb.before_call() is True  # 另一线程拿走半开探针
            raise FatalUnavailableError("401")

        with pytest.raises(FatalUnavailableError):
            res.run(_fn)

    _run_concurrent()
    # 非探针调用抛 Fatal 不应把另一线程正在执行的 HALF_OPEN 探针打回 OPEN
    assert cb.state == CircuitState.HALF_OPEN

    # ReplayStore overwrite=False 原子写入不覆盖已有文件
    store = ReplayStore(tmp_path)
    assert store.save("llm", "aabbcc", {"v": 1}, overwrite=False) is True
    assert store.save("llm", "aabbcc", {"v": 2}, overwrite=False) is False
    assert store.load("llm", "aabbcc") == {"v": 1}


def test_heuristic_tiebreaker_prefers_exact_button_over_placeholder_input():
    """真实票多星回归：同得 0.95 时，精确文案 <button>搜索</button> 必须胜过空文本 <input placeholder='搜索演出...'>。"""
    from selfheal.agent.strategies.heuristic import HeuristicStrategy

    dom = (
        "<html><body><form>"
        '<input data-testid="shop-search-input" placeholder="搜索演出、艺人、场馆..." />'
        '<div><button data-testid="shop-search-submit">搜索</button></div>'
        "</form></body></html>"
    )
    cand = HeuristicStrategy().repair(
        Scene(url="http://localhost:3001/shop", dom_snapshot=dom),
        'form > [data-testid="shop-search-submit"]',
        description="搜索",
    )
    assert cand is not None
    assert cand.selector == '[data-testid="shop-search-submit"]'
    assert cand.confidence == 0.95

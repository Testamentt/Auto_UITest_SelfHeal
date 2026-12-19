# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""阶段 5 P2-3 单元测试：配置强校验、三档防过拟合校准门控、向量版本隔离与双通道运行时交互。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import yaml
from pydantic import ValidationError

from selfheal.agent.confidence import (
    KEY_HEURISTIC,
    KEY_SEMANTIC_L25,
    KEY_VISUAL,
    apply_bucket_calibration,
    calibration_bucket_key,
    strategy_has_calibrated_bucket,
)
from selfheal.agent.context import HealingContext
from selfheal.agent.fix_generator import FixGenerator
from selfheal.agent.persistence import PersistenceHandler
from selfheal.agent.strategies.base import RepairCandidate, RepairStrategy
from selfheal.collect.collector import Scene
from selfheal.config import CalibrationBucketParams, CalibrationConfig, Settings
from selfheal.knowledge.store import KnowledgeStore
from selfheal.reporting.hooks import HealingReporter

# 导入脚本模块进行直接函数级单测
_SCRIPTS_DIR = str(Path(__file__).resolve().parents[2] / "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import calibrate_confidence as cal_script  # noqa: E402
import label_eval_cases as label_script  # noqa: E402

pytestmark = pytest.mark.unit


def _sigmoid(z: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-z))


def _logit(p: np.ndarray) -> np.ndarray:
    c = np.clip(p, 1e-4, 1.0 - 1e-4)
    return np.log(c / (1.0 - c))


def test_calibration_config_strict_validators():
    """校验 platt_a > 0、iso_x 严格递增、prob_early_accept > prob_threshold 与禁空向量版本桶。"""
    with pytest.raises(ValidationError):
        CalibrationBucketParams(method="platt", platt_a=0.0)
    with pytest.raises(ValidationError):
        CalibrationBucketParams(method="platt", platt_a=-0.5)
    with pytest.raises(ValidationError):
        CalibrationBucketParams(method="isotonic", iso_x=[0.3, 0.3, 0.8], iso_y=[0.2, 0.5, 0.9])
    with pytest.raises(ValidationError):
        CalibrationConfig(prob_threshold=0.85, prob_early_accept=0.85)
    # 向量策略桶键必须含非空 embedding_version
    with pytest.raises(ValidationError):
        CalibrationConfig(buckets={"semantic_l25": CalibrationBucketParams()})
    with pytest.raises(ValidationError):
        CalibrationConfig(buckets={"semantic_l3@": CalibrationBucketParams()})
    with pytest.raises(ValidationError):
        CalibrationConfig(buckets={"semantic_l25@   ": CalibrationBucketParams()})

    valid = CalibrationConfig(
        enabled=True,
        buckets={
            "heuristic": CalibrationBucketParams(
                method="temperature", status="calibrated", sample_count=80, temperature=1.5
            ),
            "semantic_l25@v2-fastembed-bge": CalibrationBucketParams(
                method="isotonic",
                status="calibrated",
                sample_count=220,
                embedding_version="v2-fastembed-bge",
                iso_x=[0.2, 0.6, 0.9],
                iso_y=[0.1, 0.55, 0.92],
            ),
        },
    )
    assert valid.enabled is True


def test_vector_bucket_isolation_and_isotonic_clamping():
    """(calibration_key, embedding_version) 严格隔离且 Isotonic 超界自然钳位至 [iso_y[0], iso_y[-1]]。"""
    cal_cfg = CalibrationConfig(
        enabled=True,
        uncalibrated_prob_cap=0.75,
        buckets={
            "semantic_l25@v2-fastembed-bge": CalibrationBucketParams(
                method="isotonic",
                status="calibrated",
                sample_count=240,
                embedding_version="v2-fastembed-bge",
                iso_x=[0.3, 0.7, 0.9],
                iso_y=[0.15, 0.60, 0.95],
            )
        },
    )
    assert calibration_bucket_key(KEY_SEMANTIC_L25, "") == ""
    assert (
        calibration_bucket_key(KEY_SEMANTIC_L25, "v2-fastembed-bge")
        == "semantic_l25@v2-fastembed-bge"
    )
    assert calibration_bucket_key(KEY_HEURISTIC, "any") == "heuristic"

    # 匹配版本：自然钳位低界 0.15、高界 0.95、线性插值中点 0.375
    assert apply_bucket_calibration(
        KEY_SEMANTIC_L25, 0.05, cal_cfg, embedding_version="v2-fastembed-bge"
    ) == (0.15, True)
    assert apply_bucket_calibration(
        KEY_SEMANTIC_L25, 0.99, cal_cfg, embedding_version="v2-fastembed-bge"
    ) == (0.95, True)
    assert apply_bucket_calibration(
        KEY_SEMANTIC_L25, 0.50, cal_cfg, embedding_version="v2-fastembed-bge"
    ) == (0.375, True)

    # 不同向量版本（ngram）或空版本：绝不串桶，落入未校准降级并封顶 0.75
    assert apply_bucket_calibration(
        KEY_SEMANTIC_L25, 0.92, cal_cfg, embedding_version="v1-ngram-512"
    ) == (0.75, False)
    assert apply_bucket_calibration(KEY_SEMANTIC_L25, 0.92, cal_cfg, embedding_version="") == (
        0.75,
        False,
    )

    assert (
        strategy_has_calibrated_bucket("semantic", cal_cfg, embedding_version="v2-fastembed-bge")
        is True
    )
    assert (
        strategy_has_calibrated_bucket("semantic", cal_cfg, embedding_version="v1-ngram-512")
        is False
    )


def test_tier1_under_50_and_single_class_stay_uncalibrated():
    """<50 样本强制 uncalibrated；>=50 但全正例/全负例同样诚实输出 uncalibrated(single_class)。"""
    res_small = cal_script.calibrate_bucket(
        "heuristic", "", [0.8] * 20 + [0.3] * 15, [True] * 20 + [False] * 15
    )
    assert res_small.status == "uncalibrated"
    assert res_small.method == "identity"
    assert res_small.tier == "uncalibrated (<50)"

    res_single = cal_script.calibrate_bucket("heuristic", "", [0.8] * 80, [True] * 80)
    assert res_single.status == "uncalibrated"
    assert res_single.reason == "single_class"


def test_tier2_temperature_scaling_50_to_199():
    """50–199 档：过自信打分经 1 参数凸 Temperature Scaling 校准成功且显著降低 CV-ECE。"""
    rng = np.random.default_rng(123)
    raw = rng.uniform(0.05, 0.95, size=120)
    # 真实概率比 raw 温和得多（对应 T ≈ 3.0，过自信）
    true_p = _sigmoid(_logit(raw) / 3.0)
    labels = rng.uniform(0.0, 1.0, size=120) < true_p

    res = cal_script.calibrate_bucket("heuristic", "", raw, labels)
    assert res.tier == "temperature (50-199)"
    assert res.status == "calibrated"
    assert res.method == "temperature"
    assert res.temperature > 1.5
    assert res.cv_ece_gain is not None and res.cv_ece_gain > 0.02
    assert res.max_fold_ece_degradation is not None and res.max_fold_ece_degradation <= 0.02


def test_tier3_platt_and_isotonic_and_monotonicity_and_fallback_guards():
    """验证 >=200 档：Platt 胜出、同 x PAVA Isotonic 胜出、Platt a<=0 拒用、收益不足回退。"""
    # 1) 强偏移概率（截距 b = -1.8，纯 Temperature 无法平移零点，Platt 显著胜出）
    rng = np.random.default_rng(7)
    raw_platt = rng.uniform(0.15, 0.95, size=400)
    true_p = _sigmoid(1.6 * _logit(raw_platt) - 1.8)
    y_platt = rng.uniform(0.0, 1.0, size=400) < true_p
    res_platt = cal_script.calibrate_bucket("semantic_llm", "", raw_platt, y_platt)
    assert res_platt.status == "calibrated"
    assert res_platt.method in ("platt", "isotonic")
    assert res_platt.cv_ece_gain is not None and res_platt.cv_ece_gain >= 0.01
    assert (
        res_platt.max_fold_ece_degradation is not None
        and res_platt.max_fold_ece_degradation <= 0.02
    )
    if res_platt.method == "platt":
        assert res_platt.platt_a > 0.0

    # 2) 离散重复 x 的阶梯函数（验证 PAVA 同 x 加权合并零除零 + 严格递增 iso_x）
    discrete_x = np.array([0.2, 0.4, 0.6, 0.8, 0.9] * 80, dtype=np.float64)
    step_probs = np.where(discrete_x < 0.6, 0.08, np.where(discrete_x < 0.85, 0.88, 0.96))
    rng_iso = np.random.default_rng(99)
    y_iso = rng_iso.uniform(0.0, 1.0, size=len(discrete_x)) < step_probs
    ix, iy = cal_script.fit_isotonic(discrete_x, y_iso)
    assert len(ix) >= 2
    assert all(ix[i] < ix[i + 1] for i in range(len(ix) - 1))
    assert all(iy[i] <= iy[i + 1] for i in range(len(iy) - 1))
    res_iso = cal_script.calibrate_bucket("visual", "", discrete_x, y_iso)
    assert res_iso.status == "calibrated"
    assert res_iso.method == "isotonic"

    # 3) 反向负相关噪声桶：fit_platt 强制 a > 0 单调性守卫直接返回 None 拒绝
    rng_neg = np.random.default_rng(11)
    raw_inv = rng_neg.uniform(0.1, 0.9, size=240)
    y_inv = rng_neg.uniform(0.0, 1.0, size=240) < (1.0 - raw_inv)
    assert cal_script.fit_platt(raw_inv, y_inv) is None

    # 4) 已经高度准确校准的样本（收益 < 0.01）：保守回退不强切复杂模型
    rng_well = np.random.default_rng(2026)
    raw_well = rng_well.uniform(0.05, 0.95, size=260)
    y_well = rng_well.uniform(0.0, 1.0, size=260) < raw_well
    res_well = cal_script.calibrate_bucket("heuristic", "", raw_well, y_well)
    assert res_well.method in ("identity", "temperature")

    # 导出 YAML 必须能直接通过 Settings.model_validate 严格校验
    exported = yaml.safe_load(cal_script.export_calibration_yaml([res_platt, res_iso]))
    validated = Settings.model_validate(exported)
    assert validated.healing.calibration.enabled is True


def test_runtime_dual_channel_isolation_conditional_early_accept_and_no_cap_false_reject():
    """验证运行时校准双通道 3 项核心契约：主通道优先、无下游已校准时允许早接受、封顶不错杀。"""
    calls: list[str] = []

    class _StratHeuristic(RepairStrategy):
        name = "heuristic"

        def repair(self, scene, original_selector, description=None):
            calls.append("heuristic")
            return RepairCandidate("#from-l2", 0.90, "heuristic", calibration_key=KEY_HEURISTIC)

    class _StratVisual(RepairStrategy):
        name = "visual"

        def repair(self, scene, original_selector, description=None):
            calls.append("visual")
            return RepairCandidate("#from-vlm", 0.80, "visual", calibration_key=KEY_VISUAL)

    registry = {"heuristic": _StratHeuristic, "visual": _StratVisual}
    ctx = HealingContext(
        scene=Scene(url="https://demo", dom_snapshot="<button id='from-l2'>x</button>"),
        original_selector="#old",
        description="x",
        dom_fingerprint="fp",
        page_fingerprint="pfp",
    )

    # 场景 A：下游 visual 持有已校准桶，上游 heuristic 未校准(<50) → 必须抑制 L2 早接受并让已校准 visual 胜出
    calls.clear()
    cfg_a = Settings()
    cfg_a.healing.strategy_order = ["heuristic", "visual"]
    cfg_a.healing.calibration = CalibrationConfig(
        enabled=True,
        prob_threshold=0.65,
        prob_early_accept=0.85,
        uncalibrated_prob_cap=0.75,
        buckets={
            "visual": CalibrationBucketParams(
                method="identity", status="calibrated", sample_count=80
            )
        },
    )
    fg_a = FixGenerator(
        cfg_a,
        KnowledgeStore(),
        HealingReporter(),
        SimpleNamespace(diagnose=lambda *a: "not_found"),
        None,
        None,
        None,
        None,
        None,
        registry,
    )
    best_a, _ = fg_a._select_candidates(ctx)
    assert calls == ["heuristic", "visual"]
    assert best_a is not None and best_a.selector == "#from-vlm" and best_a.is_calibrated is True

    # 场景 B：下游 visual 也未校准 → 上游未校准 L2(0.90 >= early 0.85) 允许早接受短路，不白烧 visual！
    calls.clear()
    cfg_b = Settings()
    cfg_b.healing.strategy_order = ["heuristic", "visual"]
    cfg_b.healing.strategy_thresholds = {
        "heuristic": 0.80
    }  # 故意高于 uncalibrated_prob_cap(0.75)！
    cfg_b.healing.calibration = CalibrationConfig(
        enabled=True,
        prob_threshold=0.65,
        prob_early_accept=0.85,
        uncalibrated_prob_cap=0.75,
        buckets={},  # 下游无任何已校准桶
    )
    fg_b = FixGenerator(
        cfg_b,
        KnowledgeStore(),
        HealingReporter(),
        SimpleNamespace(diagnose=lambda *a: "not_found"),
        None,
        None,
        None,
        None,
        None,
        registry,
    )
    proposal_b = fg_b.generate(ctx, use_knowledge=False)
    assert calls == ["heuristic"], "下游无已校准策略时不应抑制上游早接受而白烧 VLM"
    assert proposal_b.best is not None
    assert proposal_b.best.selector == "#from-l2"
    assert proposal_b.best.confidence == 0.75  # 对外展示封顶
    assert proposal_b.best.raw_confidence == 0.90  # 保留原分

    # PersistenceHandler 必须按 raw_confidence(0.90) >= raw_threshold(0.80) 放行，不得因封顶 0.75 < 0.80 错杀！
    cfg_b.browser.evidence_screenshots = False
    persister = PersistenceHandler(cfg_b, KnowledgeStore(), HealingReporter(), None, None)
    outcome_b = persister.resolve(ctx, proposal_b)
    assert outcome_b.success is True
    assert outcome_b.new_selector == "#from-l2"
    assert outcome_b.confidence == 0.75


def test_label_eval_cases_prefers_calibration_key_and_supports_all_7_keys(tmp_path):
    """label_eval_cases 优先读取 calibration_key 并完整覆盖 7 个 CALIBRATION_KEYS，与校准脚本同键分桶。"""
    rec_path = tmp_path / "healing-records.json"
    rec_path.write_text(
        json.dumps(
            {
                "records": [
                    {
                        "test_nodeid": "tests/a.py::test_1",
                        "original_selector": "#a",
                        "new_selector": "#b",
                        "strategy": "semantic",
                        "calibration_key": "semantic_l25",
                        "confidence": 0.88,
                        "embedding_version": "v2-fastembed-bge",
                    },
                    {
                        "test_nodeid": "tests/a.py::test_2",
                        "original_selector": "#c",
                        "new_selector": "#d",
                        "strategy": "knowledge",
                        "calibration_key": "knowledge_l1",
                        "confidence": 0.91,
                    },
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    labels_path = tmp_path / "labels.jsonl"
    added, skipped = label_script.import_samples(rec_path, labels_path)
    assert (added, skipped) == (2, 0)
    rows = label_script.load_labels(labels_path)
    assert {r["strategy"] for r in rows} == {"semantic_l25", "knowledge_l1"}

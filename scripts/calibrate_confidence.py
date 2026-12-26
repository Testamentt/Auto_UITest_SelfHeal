# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""按 `(calibration_key, embedding_version)` 分桶的三档防过拟合置信度校准脚本（阶段 5 P2-3）。

纯 `numpy` + Python 标准库实现（零 `scipy` / `scikit-learn` 重依赖）：
- 严格分桶：`semantic_l25` / `semantic_l3` 强绑非空 `embedding_version`，绝不混用 `ngram` 与 `fastembed`；
- 三档防过拟合门控：
  1. `n < 50`：强制保持恒等映射（`status="uncalibrated"`）；
  2. `50 <= n < 200`：仅拟合 1 参数凸 Temperature Scaling（经分层 5-Fold CV 稳定性门控）；
  3. `n >= 200`：分层 5-Fold CV 对比 `identity` / `temperature` / `platt`（带 L2 正则 `1e-3` 与
     正斜率单调性守卫 `a > 0`）与 `isotonic`（同 `x` 先加权合并再执行 PAVA，防插值除零）；
     仅当复杂校准相对基线同时满足 `cv_ece_gain >= 0.01` 且 `max_fold_ece_degradation <= 0.02`
     时才切换，否则保守回退 `temperature` 或 `identity`。

用法：
    python scripts/calibrate_confidence.py --labels reports/eval/labels.jsonl
    python scripts/calibrate_confidence.py --labels reports/eval/labels.jsonl \\
        --out-report reports/eval/calibration-report.md \\
        --out-yaml reports/eval/calibration-buckets.yaml
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

# 允许直接 `python scripts/calibrate_confidence.py` 运行（无需先安装）
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from selfheal.agent.confidence import (  # noqa: E402
    VECTOR_CALIBRATION_KEYS,
    calibration_bucket_key,
)

logger = logging.getLogger(__name__)

TIER2_MIN_SAMPLES = 50
TIER3_MIN_SAMPLES = 200
CV_ECE_MIN_GAIN = 0.01
MAX_FOLD_ECE_DEGRADATION = 0.02
PLATT_L2_REG = 1e-3
DEFAULT_N_SPLITS = 5
DEFAULT_ECE_BINS = 10


@dataclass(frozen=True)
class BucketCalibrationResult:
    """单个 `(calibration_key, embedding_version)` 分桶的校准结果。"""

    bucket_key: str
    calibration_key: str
    embedding_version: str
    sample_count: int
    pos_count: int
    neg_count: int
    tier: str
    status: str  # "uncalibrated" | "calibrated"
    method: str  # "identity" | "temperature" | "platt" | "isotonic"
    reason: str
    baseline_cv_ece: float | None = None
    selected_cv_ece: float | None = None
    cv_ece_gain: float | None = None
    max_fold_ece_degradation: float | None = None
    temperature: float = 1.0
    platt_a: float = 1.0
    platt_b: float = 0.0
    iso_x: list[float] = field(default_factory=list)
    iso_y: list[float] = field(default_factory=list)

    def to_config_dict(self) -> dict[str, Any]:
        """转为可直接写入 `healing.calibration.buckets.<bucket_key>` 的配置字典。"""
        data: dict[str, Any] = {
            "method": self.method,
            "status": self.status,
            "sample_count": int(self.sample_count),
            "embedding_version": self.embedding_version,
        }
        if self.method == "temperature":
            data["temperature"] = round(float(self.temperature), 6)
        elif self.method == "platt":
            data["platt_a"] = round(float(self.platt_a), 6)
            data["platt_b"] = round(float(self.platt_b), 6)
        elif self.method == "isotonic":
            data["iso_x"] = [round(float(x), 6) for x in self.iso_x]
            data["iso_y"] = [round(float(y), 6) for y in self.iso_y]
        return data


def _logit_vec(probs: np.ndarray) -> np.ndarray:
    clipped = np.clip(np.asarray(probs, dtype=np.float64), 1e-4, 1.0 - 1e-4)
    return np.log(clipped / (1.0 - clipped))


def _sigmoid_vec(z: np.ndarray) -> np.ndarray:
    arr = np.asarray(z, dtype=np.float64)
    out = np.empty_like(arr)
    pos = arr >= 0.0
    out[pos] = 1.0 / (1.0 + np.exp(-arr[pos]))
    ez = np.exp(arr[~pos])
    out[~pos] = ez / (1.0 + ez)
    return out


def compute_ece(
    probs: Sequence[float] | np.ndarray,
    labels: Sequence[int | bool] | np.ndarray,
    n_bins: int = DEFAULT_ECE_BINS,
) -> float:
    """等宽分桶 Expected Calibration Error（覆盖闭区间 [0.0, 1.0] 全样本）。"""
    p = np.clip(np.asarray(probs, dtype=np.float64), 0.0, 1.0)
    y = np.asarray(labels, dtype=np.float64)
    n = len(p)
    if n == 0:
        return 0.0
    edges = np.linspace(0.0, 1.0, n_bins + 1)
    ece = 0.0
    for idx in range(n_bins):
        lo, hi = edges[idx], edges[idx + 1]
        mask = (p >= lo) & (p <= hi) if idx == 0 else (p > lo) & (p <= hi)
        cnt = int(np.sum(mask))
        if cnt == 0:
            continue
        ece += (cnt / n) * abs(float(np.mean(p[mask])) - float(np.mean(y[mask])))
    return float(ece)


def compute_nll(probs: np.ndarray, labels: np.ndarray) -> float:
    """二元交叉熵（负对数似然）。"""
    p = np.clip(np.asarray(probs, dtype=np.float64), 1e-6, 1.0 - 1e-6)
    y = np.asarray(labels, dtype=np.float64)
    return float(-np.mean(y * np.log(p) + (1.0 - y) * np.log(1.0 - p)))


def stratified_kfold_indices(
    labels: np.ndarray,
    n_splits: int = DEFAULT_N_SPLITS,
    *,
    seed: int = 42,
) -> list[tuple[np.ndarray, np.ndarray]]:
    """确定性分层 K 折划分（固定种子，保持各折正负例比例一致）。"""
    y = np.asarray(labels, dtype=np.int64)
    pos_idx = np.flatnonzero(y == 1)
    neg_idx = np.flatnonzero(y == 0)
    min_class = min(len(pos_idx), len(neg_idx))
    k = min(n_splits, min_class)
    if k < 2:
        return []
    rng = np.random.default_rng(seed)
    pos_perm = rng.permutation(pos_idx)
    neg_perm = rng.permutation(neg_idx)
    folds: list[list[int]] = [[] for _ in range(k)]
    for i, idx in enumerate(pos_perm):
        folds[i % k].append(int(idx))
    for i, idx in enumerate(neg_perm):
        folds[i % k].append(int(idx))
    all_indices = np.arange(len(y), dtype=np.int64)
    splits: list[tuple[np.ndarray, np.ndarray]] = []
    for f in range(k):
        val = np.array(sorted(folds[f]), dtype=np.int64)
        mask = np.ones(len(y), dtype=bool)
        mask[val] = False
        train = all_indices[mask]
        splits.append((train, val))
    return splits


def fit_temperature(raw: np.ndarray, labels: np.ndarray) -> float:
    """1 参数凸 Temperature Scaling：最小化 log(T) ∈ [-3, 3] 上的 NLL（网格粗搜 + 黄金分割）。"""
    logits = _logit_vec(raw)
    if logits.size == 0 or np.allclose(logits, 0.0, atol=1e-9):
        return 1.0
    y = np.asarray(labels, dtype=np.float64)

    def _loss(log_t: float) -> float:
        t = float(np.exp(log_t))
        z = logits / t
        # log(1 + exp(z)) - y * z，数值稳定无溢出
        return float(np.mean(np.logaddexp(0.0, z) - y * z))

    grid = np.linspace(-3.0, 3.0, 61)
    losses = [_loss(float(g)) for g in grid]
    if any(not np.isfinite(v) for v in losses) or (max(losses) - min(losses) < 1e-12):
        return 1.0
    best_idx = int(np.argmin(losses))
    left = float(grid[max(0, best_idx - 1)])
    right = float(grid[min(len(grid) - 1, best_idx + 1)])

    phi = (5.0**0.5 - 1.0) / 2.0
    c = right - phi * (right - left)
    d = left + phi * (right - left)
    fc, fd = _loss(c), _loss(d)
    for _ in range(40):
        if fc < fd:
            right, d, fd = d, c, fc
            c = right - phi * (right - left)
            fc = _loss(c)
        else:
            left, c, fc = c, d, fd
            d = left + phi * (right - left)
            fd = _loss(d)
    best_log_t = 0.5 * (left + right)
    return float(np.exp(best_log_t))


def apply_temperature(raw: np.ndarray, temperature: float) -> np.ndarray:
    return _sigmoid_vec(_logit_vec(raw) / float(temperature))


def fit_platt(
    raw: np.ndarray,
    labels: np.ndarray,
    *,
    l2: float = PLATT_L2_REG,
    max_iter: int = 60,
) -> tuple[float, float] | None:
    """2 参数 Platt Scaling（带 L2 正则阻尼牛顿法 + `a > 0` 单调性守卫）。

    模型：`p = sigmoid(a * logit(raw) + b)`；若拟合斜率 `a <= 0`（违反高分高概率单调性）
    或数值异常，直接返回 `None` 拒绝 Platt 并交由上层回退。
    """
    x = _logit_vec(raw)
    y = np.asarray(labels, dtype=np.float64)
    n = float(len(x))
    if n < 2:
        return None
    a = 1.0
    b = 0.0

    def _obj(pa: float, pb: float) -> float:
        z = pa * x + pb
        nll = float(np.mean(np.logaddexp(0.0, z) - y * z))
        reg = 0.5 * l2 * ((pa - 1.0) ** 2 + pb * pb)
        return nll + reg

    cur_loss = _obj(a, b)
    for _ in range(max_iter):
        z = a * x + b
        p = _sigmoid_vec(z)
        diff = p - y
        ga = float(np.mean(diff * x)) + l2 * (a - 1.0)
        gb = float(np.mean(diff)) + l2 * b
        if max(abs(ga), abs(gb)) < 1e-8:
            break
        w = np.maximum(p * (1.0 - p), 1e-9)
        haa = float(np.mean(w * x * x)) + l2
        hab = float(np.mean(w * x))
        hbb = float(np.mean(w)) + l2
        det = haa * hbb - hab * hab
        if not np.isfinite(det) or det <= 1e-12:
            return None
        da = -(hbb * ga - hab * gb) / det
        db = -(-hab * ga + haa * gb) / det
        step = 1.0
        improved = False
        for _ls in range(25):
            na = a + step * da
            nb = b + step * db
            new_loss = _obj(na, nb)
            if np.isfinite(new_loss) and new_loss <= cur_loss + 1e-12:
                a, b, cur_loss = na, nb, new_loss
                improved = True
                break
            step *= 0.5
        if not improved:
            break
        if max(abs(step * da), abs(step * db)) < 1e-8:
            break

    if not (np.isfinite(a) and np.isfinite(b)) or a <= 1e-6:
        return None
    return float(a), float(b)


def apply_platt(raw: np.ndarray, a: float, b: float) -> np.ndarray:
    return _sigmoid_vec(float(a) * _logit_vec(raw) + float(b))


def fit_isotonic(raw: np.ndarray, labels: np.ndarray) -> tuple[list[float], list[float]]:
    """精确 PAVA 等渗回归（先按相同 `x` 加权合并，确保输出 `iso_x` 严格递增且防插值除零）。"""
    x = np.clip(np.asarray(raw, dtype=np.float64), 0.0, 1.0)
    y = np.asarray(labels, dtype=np.float64)
    order = np.argsort(x, kind="mergesort")
    xs = x[order]
    ys = y[order]

    # 步骤 1：合并相同 x 的样本为加权块 [x_min, x_max, sum_y, weight]
    merged: list[list[float]] = []
    for xi, yi in zip(xs, ys, strict=False):
        fxi = float(xi)
        fyi = float(yi)
        if merged and abs(fxi - merged[-1][1]) <= 1e-12:
            merged[-1][1] = max(merged[-1][1], fxi)
            merged[-1][2] += fyi
            merged[-1][3] += 1.0
        else:
            merged.append([fxi, fxi, fyi, 1.0])

    # 步骤 2：栈式 PAVA（Pool Adjacent Violators Algorithm）保证 y 单调非降，同时保留块端点 [x_min, x_max]
    stack: list[list[float]] = []
    for blk in merged:
        stack.append(blk)
        while len(stack) >= 2:
            prev_mean = stack[-2][2] / stack[-2][3]
            curr_mean = stack[-1][2] / stack[-1][3]
            if prev_mean > curr_mean:
                top = stack.pop()
                stack[-1][1] = max(stack[-1][1], top[1])
                stack[-1][2] += top[2]
                stack[-1][3] += top[3]
            else:
                break

    # 步骤 3：输出每个 PAVA 块的端点 (x_min, mean_y) 与 (x_max, mean_y)，保持阶梯块内常数不扭曲
    knots: list[tuple[float, float]] = []
    for x_min, x_max, sum_y, weight in stack:
        ky = round(min(max(sum_y / weight, 0.0), 1.0), 6)
        pts = [round(x_min, 6)]
        if round(x_max, 6) > pts[0]:
            pts.append(round(x_max, 6))
        for kx in pts:
            if knots and kx <= knots[-1][0]:
                px, py = knots[-1]
                knots[-1] = (px, max(py, ky))
            else:
                knots.append((kx, max(ky, knots[-1][1] if knots else 0.0)))

    if len(knots) < 2:
        const_y = knots[0][1] if knots else float(np.mean(y))
        const_y = round(min(max(const_y, 0.0), 1.0), 6)
        return [0.0, 1.0], [const_y, const_y]
    return [k[0] for k in knots], [k[1] for k in knots]


def apply_isotonic(raw: np.ndarray, iso_x: Sequence[float], iso_y: Sequence[float]) -> np.ndarray:
    """分段线性插值并自然钳位至 [iso_y[0], iso_y[-1]]。"""
    return np.interp(
        np.clip(np.asarray(raw, dtype=np.float64), 0.0, 1.0),
        np.asarray(iso_x, dtype=np.float64),
        np.asarray(iso_y, dtype=np.float64),
    )


def _eval_cv_identity(
    raw: np.ndarray, labels: np.ndarray, splits: list[tuple[np.ndarray, np.ndarray]]
) -> tuple[list[float], float]:
    eces = [compute_ece(raw[val], labels[val]) for _tr, val in splits]
    nll = float(np.mean([compute_nll(raw[val], labels[val]) for _tr, val in splits]))
    return eces, nll


def _eval_cv_temperature(
    raw: np.ndarray, labels: np.ndarray, splits: list[tuple[np.ndarray, np.ndarray]]
) -> tuple[list[float], float]:
    fold_eces: list[float] = []
    fold_nlls: list[float] = []
    for tr, val in splits:
        t = fit_temperature(raw[tr], labels[tr])
        preds = apply_temperature(raw[val], t)
        fold_eces.append(compute_ece(preds, labels[val]))
        fold_nlls.append(compute_nll(preds, labels[val]))
    return fold_eces, float(np.mean(fold_nlls))


def _eval_cv_platt(
    raw: np.ndarray, labels: np.ndarray, splits: list[tuple[np.ndarray, np.ndarray]]
) -> tuple[list[float], float] | None:
    fold_eces: list[float] = []
    fold_nlls: list[float] = []
    for tr, val in splits:
        params = fit_platt(raw[tr], labels[tr])
        if params is None:
            return None  # 任一折违反 a > 0 单调性守卫即拒绝 Platt
        a, b = params
        preds = apply_platt(raw[val], a, b)
        fold_eces.append(compute_ece(preds, labels[val]))
        fold_nlls.append(compute_nll(preds, labels[val]))
    return fold_eces, float(np.mean(fold_nlls))


def _eval_cv_isotonic(
    raw: np.ndarray, labels: np.ndarray, splits: list[tuple[np.ndarray, np.ndarray]]
) -> tuple[list[float], float]:
    fold_eces: list[float] = []
    fold_nlls: list[float] = []
    for tr, val in splits:
        ix, iy = fit_isotonic(raw[tr], labels[tr])
        preds = apply_isotonic(raw[val], ix, iy)
        fold_eces.append(compute_ece(preds, labels[val]))
        fold_nlls.append(compute_nll(preds, labels[val]))
    return fold_eces, float(np.mean(fold_nlls))


def _max_fold_degradation(cand_folds: Sequence[float], base_folds: Sequence[float]) -> float:
    return float(max(c - b for c, b in zip(cand_folds, base_folds, strict=True)))


def calibrate_bucket(
    calibration_key: str,
    embedding_version: str,
    raw_scores: Sequence[float],
    labels: Sequence[bool | int],
    *,
    identity_max_ece: float = 0.05,
) -> BucketCalibrationResult:
    """对单个分桶执行三档防过拟合校准与 5-Fold CV 门控裁决（自动剔除非有限值，identity 须过绝对 ECE 门槛）。"""
    emb_ver = (
        (embedding_version or "").strip() if calibration_key in VECTOR_CALIBRATION_KEYS else ""
    )
    bkey = calibration_bucket_key(calibration_key, emb_ver) or calibration_key
    filtered_scores: list[float] = []
    filtered_labels: list[int] = []
    for s, lbl in zip(raw_scores, labels, strict=False):
        try:
            fs = float(s)
        except (TypeError, ValueError):
            continue
        if not np.isfinite(fs):
            continue
        filtered_scores.append(fs)
        filtered_labels.append(1 if bool(lbl) else 0)
    raw = np.clip(np.asarray(filtered_scores, dtype=np.float64), 0.0, 1.0)
    y = np.asarray(filtered_labels, dtype=np.int64)
    n = int(len(y))
    pos = int(np.sum(y == 1))
    neg = int(n - pos)

    if n < TIER2_MIN_SAMPLES:
        tier = "uncalibrated (<50)"
    elif n < TIER3_MIN_SAMPLES:
        tier = "temperature (50-199)"
    else:
        tier = "platt_or_isotonic_cv (>=200)"

    if pos == 0 or neg == 0:
        return BucketCalibrationResult(
            bucket_key=bkey,
            calibration_key=calibration_key,
            embedding_version=emb_ver,
            sample_count=n,
            pos_count=pos,
            neg_count=neg,
            tier=tier,
            status="uncalibrated",
            method="identity",
            reason="single_class",
        )

    if n < TIER2_MIN_SAMPLES:
        return BucketCalibrationResult(
            bucket_key=bkey,
            calibration_key=calibration_key,
            embedding_version=emb_ver,
            sample_count=n,
            pos_count=pos,
            neg_count=neg,
            tier=tier,
            status="uncalibrated",
            method="identity",
            reason="insufficient_samples (<50)",
        )

    splits = stratified_kfold_indices(y, n_splits=DEFAULT_N_SPLITS)
    if not splits:
        return BucketCalibrationResult(
            bucket_key=bkey,
            calibration_key=calibration_key,
            embedding_version=emb_ver,
            sample_count=n,
            pos_count=pos,
            neg_count=neg,
            tier=tier,
            status="uncalibrated",
            method="identity",
            reason="insufficient_minority_class",
        )

    id_folds, id_cv_nll = _eval_cv_identity(raw, y, splits)
    id_cv_ece = float(np.mean(id_folds))
    temp_folds, temp_cv_nll = _eval_cv_temperature(raw, y, splits)
    temp_cv_ece = float(np.mean(temp_folds))
    temp_gain = id_cv_ece - temp_cv_ece
    temp_max_deg = _max_fold_degradation(temp_folds, id_folds)
    # 必须对 identity 有实质性改善（> 1e-6）才算 temperature 胜出；
    # 零增益（如全 0.5 退化 T=1.0）应回落 identity 分支，由绝对 ECE 门槛把关。
    temp_ok = temp_gain > 1e-6 and temp_max_deg <= MAX_FOLD_ECE_DEGRADATION

    # 档位 2（50–199）：仅允许单参数凸 Temperature Scaling
    if n < TIER3_MIN_SAMPLES:
        if temp_ok:
            t_full = fit_temperature(raw, y)
            return BucketCalibrationResult(
                bucket_key=bkey,
                calibration_key=calibration_key,
                embedding_version=emb_ver,
                sample_count=n,
                pos_count=pos,
                neg_count=neg,
                tier=tier,
                status="calibrated",
                method="temperature",
                reason="tier2_temperature_accepted",
                baseline_cv_ece=round(id_cv_ece, 6),
                selected_cv_ece=round(temp_cv_ece, 6),
                cv_ece_gain=round(temp_gain, 6),
                max_fold_ece_degradation=round(temp_max_deg, 6),
                temperature=t_full,
            )
        # identity 胜出 CV 时不无条件标 calibrated：仅当绝对质量达标（id_cv_ece <= identity_max_ece）才认证
        id_verified = id_cv_ece <= identity_max_ece
        return BucketCalibrationResult(
            bucket_key=bkey,
            calibration_key=calibration_key,
            embedding_version=emb_ver,
            sample_count=n,
            pos_count=pos,
            neg_count=neg,
            tier=tier,
            status="calibrated" if id_verified else "uncalibrated",
            method="identity",
            reason="tier2_identity_verified"
            if id_verified
            else "tier2_temperature_cv_guard_failed",
            baseline_cv_ece=round(id_cv_ece, 6),
            selected_cv_ece=round(id_cv_ece, 6),
            cv_ece_gain=0.0,
            max_fold_ece_degradation=round(temp_max_deg, 6),
        )

    # 档位 3（>=200）：以稳定基线（temperature 若合格否则 identity）对比 platt 与 isotonic
    if temp_ok:
        base_method = "temperature"
        base_folds = temp_folds
        base_cv_ece = temp_cv_ece
        base_cv_nll = temp_cv_nll
    else:
        base_method = "identity"
        base_folds = id_folds
        base_cv_ece = id_cv_ece
        base_cv_nll = id_cv_nll

    qualified: list[tuple[float, int, str, float, float]] = []

    platt_eval = _eval_cv_platt(raw, y, splits)
    platt_full = fit_platt(raw, y) if platt_eval is not None else None
    if platt_eval is not None and platt_full is not None:
        platt_folds, platt_cv_nll = platt_eval
        platt_cv_ece = float(np.mean(platt_folds))
        platt_gain = base_cv_ece - platt_cv_ece
        platt_deg = _max_fold_degradation(platt_folds, base_folds)
        if (
            platt_gain >= CV_ECE_MIN_GAIN
            and platt_deg <= MAX_FOLD_ECE_DEGRADATION
            and platt_cv_nll <= base_cv_nll
        ):
            # 优先级 0（同分时 Platt 优先于 Isotonic，方差更低）
            qualified.append((platt_cv_ece, 0, "platt", platt_gain, platt_deg))

    iso_folds, iso_cv_nll = _eval_cv_isotonic(raw, y, splits)
    iso_cv_ece = float(np.mean(iso_folds))
    iso_gain = base_cv_ece - iso_cv_ece
    iso_deg = _max_fold_degradation(iso_folds, base_folds)
    # 除 ECE 收益与折间退化护栏外，叠加严格正则评分规则（CV NLL 不劣化）防止 Isotonic
    # 在已良好校准的连续分布上借台阶分箱过拟合。
    if (
        iso_gain >= CV_ECE_MIN_GAIN
        and iso_deg <= MAX_FOLD_ECE_DEGRADATION
        and iso_cv_nll <= base_cv_nll
    ):
        qualified.append((iso_cv_ece, 1, "isotonic", iso_gain, iso_deg))

    if qualified:
        qualified.sort(key=lambda item: (item[0], item[1]))
        sel_ece, _, sel_method, sel_gain, sel_deg = qualified[0]
        if sel_method == "platt":
            assert platt_full is not None
            return BucketCalibrationResult(
                bucket_key=bkey,
                calibration_key=calibration_key,
                embedding_version=emb_ver,
                sample_count=n,
                pos_count=pos,
                neg_count=neg,
                tier=tier,
                status="calibrated",
                method="platt",
                reason=f"tier3_platt_beat_{base_method}",
                baseline_cv_ece=round(base_cv_ece, 6),
                selected_cv_ece=round(sel_ece, 6),
                cv_ece_gain=round(sel_gain, 6),
                max_fold_ece_degradation=round(sel_deg, 6),
                platt_a=platt_full[0],
                platt_b=platt_full[1],
            )
        ix, iy = fit_isotonic(raw, y)
        return BucketCalibrationResult(
            bucket_key=bkey,
            calibration_key=calibration_key,
            embedding_version=emb_ver,
            sample_count=n,
            pos_count=pos,
            neg_count=neg,
            tier=tier,
            status="calibrated",
            method="isotonic",
            reason=f"tier3_isotonic_beat_{base_method}",
            baseline_cv_ece=round(base_cv_ece, 6),
            selected_cv_ece=round(sel_ece, 6),
            cv_ece_gain=round(sel_gain, 6),
            max_fold_ece_degradation=round(sel_deg, 6),
            iso_x=ix,
            iso_y=iy,
        )

    if base_method == "temperature":
        t_full = fit_temperature(raw, y)
        return BucketCalibrationResult(
            bucket_key=bkey,
            calibration_key=calibration_key,
            embedding_version=emb_ver,
            sample_count=n,
            pos_count=pos,
            neg_count=neg,
            tier=tier,
            status="calibrated",
            method="temperature",
            reason="tier3_cv_guard_fallback_temperature",
            baseline_cv_ece=round(id_cv_ece, 6),
            selected_cv_ece=round(temp_cv_ece, 6),
            cv_ece_gain=round(temp_gain, 6),
            max_fold_ece_degradation=round(temp_max_deg, 6),
            temperature=t_full,
        )

    id_verified = id_cv_ece <= identity_max_ece
    return BucketCalibrationResult(
        bucket_key=bkey,
        calibration_key=calibration_key,
        embedding_version=emb_ver,
        sample_count=n,
        pos_count=pos,
        neg_count=neg,
        tier=tier,
        status="calibrated" if id_verified else "uncalibrated",
        method="identity",
        reason="tier3_identity_verified" if id_verified else "tier3_cv_guard_fallback_identity",
        baseline_cv_ece=round(id_cv_ece, 6),
        selected_cv_ece=round(id_cv_ece, 6),
        cv_ece_gain=0.0,
        max_fold_ece_degradation=0.0,
    )


def load_labeled_rows(path: Path) -> list[dict[str, Any]]:
    """读取 `labels.jsonl` 全部样本行（坏 JSON 报精确行号；未标注行交分桶阶段过滤并统计）。"""
    if not path.exists():
        raise FileNotFoundError(f"标注文件不存在: {path}")
    rows: list[dict[str, Any]] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{lineno} JSON 解析失败: {exc}") from exc
        if not isinstance(obj, dict):
            raise ValueError(f"{path}:{lineno} 期望 JSON 对象，实得 {type(obj).__name__}")
        rows.append(obj)
    return rows


def calibrate_dataset(
    rows: Sequence[Mapping[str, Any]],
    *,
    identity_max_ece: float = 0.05,
) -> tuple[list[BucketCalibrationResult], dict[str, int]]:
    """按 `(calibration_key, embedding_version)` 聚合已标注样本并运行三档校准。"""
    grouped: dict[tuple[str, str], tuple[list[float], list[bool]]] = defaultdict(lambda: ([], []))
    meta = {
        "total_rows": len(rows),
        "labeled_rows": 0,
        "skipped_unlabeled": 0,
        "skipped_missing_vector_version": 0,
        "skipped_non_finite": 0,
    }
    for row in rows:
        if not isinstance(row, Mapping):
            meta["skipped_unlabeled"] += 1
            continue
        label = row.get("human_label")
        if not isinstance(label, bool):
            meta["skipped_unlabeled"] += 1
            continue
        cal_key = str(row.get("calibration_key") or row.get("strategy") or "").strip().lower()
        if not cal_key:
            meta["skipped_unlabeled"] += 1
            continue
        emb_ver = str(row.get("embedding_version") or "").strip()
        if cal_key in VECTOR_CALIBRATION_KEYS:
            if not emb_ver:
                meta["skipped_missing_vector_version"] += 1
                logger.warning(
                    "跳过缺少 embedding_version 的向量策略样本（sample_id=%s, key=%s）",
                    row.get("sample_id"),
                    cal_key,
                )
                continue
        else:
            emb_ver = ""
        raw_conf = row.get("raw_confidence")
        if raw_conf is None or isinstance(raw_conf, bool):
            meta["skipped_non_finite"] += 1
            logger.warning(
                "跳过缺失或非数值置信度样本（sample_id=%s, raw_confidence=%r）",
                row.get("sample_id"),
                raw_conf,
            )
            continue
        try:
            raw_val = float(raw_conf)
        except (TypeError, ValueError):
            meta["skipped_non_finite"] += 1
            continue
        if not np.isfinite(raw_val):
            meta["skipped_non_finite"] += 1
            logger.warning(
                "跳过非有限置信度样本（sample_id=%s, raw_confidence=%r）",
                row.get("sample_id"),
                raw_conf,
            )
            continue
        scores_list, labels_list = grouped[(cal_key, emb_ver)]
        scores_list.append(raw_val)
        labels_list.append(label)
        meta["labeled_rows"] += 1

    results = [
        calibrate_bucket(cal_key, emb_ver, scores, lbls, identity_max_ece=identity_max_ece)
        for (cal_key, emb_ver), (scores, lbls) in sorted(grouped.items())
    ]
    return results, meta


def render_calibration_report(
    results: Sequence[BucketCalibrationResult],
    meta: Mapping[str, int],
) -> str:
    """渲染分桶三档校准 Markdown 报告。"""
    lines = [
        "# 置信度分桶校准报告（阶段 5 P2-3）",
        "",
        f"- 总记录数：{meta.get('total_rows', 0)}（已标注 `{meta.get('labeled_rows', 0)}`，"
        f"未标注跳过 `{meta.get('skipped_unlabeled', 0)}`，"
        f"缺向量版本跳过 `{meta.get('skipped_missing_vector_version', 0)}`，"
        f"缺失/非有限置信度跳过（skipped_non_finite） `{meta.get('skipped_non_finite', 0)}`）",
        f"- 门控门槛：`<50` 恒等未校准、`50–199` Temperature、`>=200` 5-Fold CV 切换需同时满足 "
        f"`cv_ece_gain >= {CV_ECE_MIN_GAIN}` 且 `max_fold_ece_degradation <= {MAX_FOLD_ECE_DEGRADATION}`",
        "",
        "| bucket_key | n (pos/neg) | 档位 | status | method | base_ece | sel_ece | gain | max_fold_deg | reason |",
        "| :--- | ---: | :--- | :--- | :--- | ---: | ---: | ---: | ---: | :--- |",
    ]
    if not results:
        lines.append(
            "| (无已标注样本) | 0 (0/0) | — | uncalibrated | identity | — | — | — | — | no_labeled_samples |"
        )
        return "\n".join(lines) + "\n"

    def _fmt(v: float | None) -> str:
        return f"{v:.4f}" if v is not None else "—"

    lines.extend(
        f"| `{r.bucket_key}` | {r.sample_count} ({r.pos_count}/{r.neg_count}) | "
        f"{r.tier} | {r.status} | `{r.method}` | {_fmt(r.baseline_cv_ece)} | "
        f"{_fmt(r.selected_cv_ece)} | {_fmt(r.cv_ece_gain)} | "
        f"{_fmt(r.max_fold_ece_degradation)} | {r.reason} |"
        for r in results
    )
    return "\n".join(lines) + "\n"


def export_calibration_yaml(results: Sequence[BucketCalibrationResult]) -> str:
    """导出可粘贴至 `config/settings.yaml` 的 `healing.calibration.buckets` YAML 片段。"""
    import yaml

    payload = {
        "healing": {
            "calibration": {
                "enabled": any(r.status == "calibrated" for r in results),
                "prob_threshold": 0.65,
                "prob_early_accept": 0.85,
                "uncalibrated_prob_cap": 0.75,
                "buckets": {r.bucket_key: r.to_config_dict() for r in results},
            }
        }
    }
    return yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(
        description="AutoAiSelfHeal 按向量版本分桶三档置信度校准（纯 numpy + 标准库）"
    )
    parser.add_argument(
        "--labels", required=True, help="labels.jsonl 路径（来自 label_eval_cases.py）"
    )
    parser.add_argument("--out-report", default=None, help="可选：写出 Markdown 校准报告路径")
    parser.add_argument("--out-yaml", default=None, help="可选：写出可粘贴配置 YAML 路径")
    parser.add_argument(
        "--identity-max-ece",
        type=float,
        default=0.05,
        help="identity 胜出 CV 时标为 calibrated 的绝对 CV-ECE 上限（默认 0.05）",
    )
    args = parser.parse_args(argv)

    try:
        rows = load_labeled_rows(Path(args.labels))
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"加载标注文件失败：{exc}", file=sys.stderr)
        return 1
    results, meta = calibrate_dataset(rows, identity_max_ece=args.identity_max_ece)
    report = render_calibration_report(results, meta)
    print(report)

    if args.out_report:
        out_md = Path(args.out_report)
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(report, encoding="utf-8")
    if args.out_yaml:
        out_yml = Path(args.out_yaml)
        out_yml.parent.mkdir(parents=True, exist_ok=True)
        out_yml.write_text(export_calibration_yaml(results), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

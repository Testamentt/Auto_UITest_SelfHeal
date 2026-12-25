# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""阶段 2 人工标注存储协议与无状态 CLI（承接阶段 5 分桶置信度校准）。

仅保留 3 个确定性无状态命令（零终端交互、零第三方依赖）：
- `--import-from <predictions.jsonl|healing-records.json> --file <labels.jsonl>`：
  增量导入样本（按 `sample_id` 幂等去重，**绝不覆盖**已存在的非 null `human_label`；
  绝不把自动比对或录放回放结果静默写为 `human_label=true`）。
- `--set <sample_id> --label <true|false|null> --file <labels.jsonl>`：
  确定性设置单条样本人工真值标签并原子写盘。
- `--stats --file <labels.jsonl>`：
  按 `(strategy, embedding_version)` 分桶统计已标注/待标注数、正负例分布及阶段 5 校准档位。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# 规范策略键（与 src/selfheal/agent/confidence.py 全部 7 个 CALIBRATION_KEYS 对齐，并兼容旧 knowledge）
VALID_STRATEGY_KEYS = frozenset(
    {
        "knowledge_l1",
        "knowledge_legacy",
        "heuristic",
        "semantic_l3",
        "semantic_l25",
        "semantic_llm",
        "visual",
        "knowledge",
    }
)


def _validate_human_label(value: Any) -> bool | None:
    """严格校验 human_label 只允许 True / False / None（拒绝弱类型字符串/整数）。"""
    if value is None or isinstance(value, bool):
        return value
    raise ValueError(f"human_label 必须是 bool 或 None，收到 {type(value).__name__}: {value!r}")


def parse_label_arg(raw: str) -> bool | None:
    """解析 CLI `--label` 参数（仅接受 true / false / null）。"""
    norm = (raw or "").strip().lower()
    if norm == "true":
        return True
    if norm == "false":
        return False
    if norm == "null":
        return None
    raise ValueError(f"--label 非法取值: {raw!r}（仅支持 true / false / null）")


def _normalize_record_strategy(rec: Mapping[str, Any]) -> str:
    """将 healing-records.json 中的策略字段归一为置信度校准策略键（优先读取 calibration_key）。"""
    cal_key = str(rec.get("calibration_key") or "").strip().lower()
    if cal_key in VALID_STRATEGY_KEYS:
        return cal_key
    raw = str(rec.get("strategy") or "").strip().lower()
    if raw == "knowledge":
        root = str(rec.get("root_cause") or "").strip().lower()
        if "l1" in root:
            return "knowledge_l1"
        if root == "cached":
            return "knowledge_legacy"
        return "knowledge"
    if raw in VALID_STRATEGY_KEYS:
        return raw
    if raw == "semantic":
        root = str(rec.get("root_cause") or "").strip().lower()
        if "l25" in root or "zero_shot" in root:
            return "semantic_l25"
        return "semantic_l3" if "cached" in root or "l3" in root else "semantic_llm"
    return raw or "unknown"


def build_healing_record_sample_id(rec: Mapping[str, Any]) -> str:
    """为 `healing-records.json` 记录生成防撞键确定性 sample_id。

    公式：`f"{nodeid}::{sha256(original_selector + new_selector)[:8]}::{strategy}"`
    避免同一测试内触发多次不同定位器自愈时按 `test_nodeid::strategy` 发生撞键吞记录。
    """
    nodeid = str(rec.get("test_nodeid") or "unknown_test").strip() or "unknown_test"
    orig = str(rec.get("original_selector") or "")
    new_sel = str(rec.get("new_selector") or "")
    strategy = _normalize_record_strategy(rec)
    digest = hashlib.sha256((orig + new_sel).encode("utf-8")).hexdigest()[:8]
    return f"{nodeid}::{digest}::{strategy}"


def load_labels(path: Path) -> list[dict[str, Any]]:
    """读取 JSONL 标注文件（文件不存在时返回空列表）。"""
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        item = json.loads(stripped)
        _validate_human_label(item.get("human_label"))
        rows.append(item)
    return rows


def save_labels(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    """原子写盘 JSONL 标注文件（UTF-8 无 BOM）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for row in rows:
        _validate_human_label(row.get("human_label"))
        lines.append(json.dumps(dict(row), ensure_ascii=False))
    content = ("\n".join(lines) + "\n") if lines else ""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{id(rows):x}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _load_import_source(source_path: Path) -> list[dict[str, Any]]:
    """支持从 `predictions.jsonl` 或 `healing-records.json` 解析标准标注样本。"""
    text = source_path.read_text(encoding="utf-8").strip()
    if not text:
        return []

    # 尝试按整体 JSON（healing-records.json）解析；JSONL 多行或多对象则回落按行解析
    payload: Any = None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        payload = None

    if isinstance(payload, dict) and isinstance(payload.get("records"), list):
        records = payload["records"]
        imported: list[dict[str, Any]] = []
        for rec in records:
            if not isinstance(rec, dict):
                continue
            # 过滤非修复记录（升级人工/高风险豁免/dry_run/无策略/无新定位器），避免污染标注队列
            if rec.get("escalate") or rec.get("root_cause") in (
                "rounds_exhausted",
                "high_risk_page_excluded",
                "dry_run",
            ):
                continue
            if not rec.get("strategy") or not rec.get("new_selector"):
                continue
            strategy = _normalize_record_strategy(rec)
            raw_conf = rec.get("raw_confidence")
            if raw_conf is None:
                raw_conf = rec.get("confidence")
            imported.append(
                {
                    "sample_id": build_healing_record_sample_id(rec),
                    "case_id": str(rec.get("test_nodeid") or "unknown_test"),
                    "caliber": "runtime_e2e",
                    "strategy": strategy,
                    "embedding_version": str(rec.get("embedding_version") or ""),
                    "raw_confidence": round(float(raw_conf or 0.0), 3),
                    "expected_selector": None,
                    "predicted_selector": rec.get("new_selector"),
                    "human_label": None,  # 严禁自动填充 human_label
                    "labeled_at": None,
                    "source": "healing_records",
                }
            )
        return imported

    # 按 JSONL（predictions.jsonl）逐行解析
    imported = []
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped:
            continue
        item = json.loads(stripped)
        if not isinstance(item, dict) or not item.get("sample_id"):
            raise ValueError(f"{source_path}:{lineno} 缺少 sample_id")
        imported.append(
            {
                "sample_id": str(item["sample_id"]),
                "case_id": str(item.get("case_id") or item["sample_id"]),
                "caliber": str(item.get("caliber") or "offline_eval"),
                "strategy": str(item.get("strategy") or "unknown"),
                "embedding_version": str(item.get("embedding_version") or ""),
                "raw_confidence": round(float(item.get("raw_confidence") or 0.0), 3),
                "expected_selector": item.get("expected_selector"),
                "predicted_selector": item.get("predicted_selector"),
                "human_label": None,  # 导入新样本默认 null，不静默自动标注
                "labeled_at": None,
                "source": str(item.get("source") or "offline_eval"),
            }
        )
    return imported


def import_samples(source_path: Path, labels_path: Path) -> tuple[int, int]:
    """增量合并导入样本；返回 `(新增条数, 跳过已存在条数)`，绝不覆盖已有人工标注。"""
    existing = load_labels(labels_path)
    by_id: dict[str, dict[str, Any]] = {str(r["sample_id"]): r for r in existing}
    incoming = _load_import_source(source_path)

    added = 0
    skipped = 0
    for item in incoming:
        sid = str(item["sample_id"])
        if sid in by_id:
            skipped += 1
            continue
        by_id[sid] = item
        existing.append(item)
        added += 1
    save_labels(labels_path, existing)
    return added, skipped


def set_sample_label(labels_path: Path, sample_id: str, label: bool | None) -> dict[str, Any]:
    """设置单条样本的 `human_label` 并原子落盘；找不到样本抛 `KeyError`。"""
    _validate_human_label(label)
    rows = load_labels(labels_path)
    for row in rows:
        if str(row.get("sample_id")) == sample_id:
            row["human_label"] = label
            row["labeled_at"] = (
                None if label is None else datetime.now(timezone.utc).isoformat(timespec="seconds")
            )
            save_labels(labels_path, rows)
            return row
    raise KeyError(f"未找到 sample_id={sample_id!r}（文件：{labels_path}）")


def _calibration_tier(labeled_count: int) -> str:
    """对照阶段 5 三档样本量门控返回当前桶的校准档位。"""
    if labeled_count < 50:
        return "uncalibrated (<50)"
    if labeled_count < 200:
        return "temperature (50-199)"
    return "platt_or_isotonic_cv (>=200)"


def compute_label_stats(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """按 `(strategy, embedding_version)` 分桶统计标注覆盖与阶段 5 校准档位。"""
    buckets: dict[tuple[str, str], dict[str, int]] = defaultdict(
        lambda: {"total": 0, "labeled": 0, "true": 0, "false": 0, "null": 0}
    )
    for row in rows:
        strategy = str(row.get("strategy") or "unknown")
        emb_ver = str(row.get("embedding_version") or "")
        label = _validate_human_label(row.get("human_label"))
        b = buckets[(strategy, emb_ver)]
        b["total"] += 1
        if label is None:
            b["null"] += 1
        else:
            b["labeled"] += 1
            b["true" if label else "false"] += 1

    bucket_rows = []
    for (strategy, emb_ver), counts in sorted(buckets.items()):
        bucket_rows.append(
            {
                "strategy": strategy,
                "embedding_version": emb_ver,
                **counts,
                "calibration_tier": _calibration_tier(counts["labeled"]),
            }
        )
    total = len(rows)
    labeled = sum(b["labeled"] for b in bucket_rows)
    return {
        "total": total,
        "labeled": labeled,
        "unlabeled": total - labeled,
        "buckets": bucket_rows,
    }


def format_stats_table(stats: Mapping[str, Any]) -> str:
    """将分桶统计格式化为易读 Markdown 表。"""
    lines = [
        f"总样本数：{stats['total']}（已标注：{stats['labeled']}，待标注：{stats['unlabeled']}）",
        "",
        "| strategy | embedding_version | total | labeled | true | false | null | 阶段 5 校准档位 |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]
    for b in stats["buckets"]:
        emb = b["embedding_version"] or "-"
        lines.append(
            f"| {b['strategy']} | {emb} | {b['total']} | {b['labeled']} | "
            f"{b['true']} | {b['false']} | {b['null']} | {b['calibration_tier']} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="AutoAiSelfHeal 评估样本人工标注 CLI（无状态）")
    parser.add_argument("--file", required=True, help="labels.jsonl 文件路径")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--import-from", help="从 predictions.jsonl 或 healing-records.json 增量导入"
    )
    group.add_argument(
        "--set", dest="sample_id", help="设置单条样本的 human_label（须配合 --label）"
    )
    group.add_argument(
        "--stats", action="store_true", help="按 (strategy, embedding_version) 分桶统计"
    )
    parser.add_argument("--label", help="与 --set 配合：true / false / null")
    args = parser.parse_args(argv)

    labels_path = Path(args.file)
    if args.import_from:
        added, skipped = import_samples(Path(args.import_from), labels_path)
        print(f"导入完成：新增 {added} 条，跳过已存在 {skipped} 条（目标：{labels_path}）")
        return 0

    if args.sample_id:
        if args.label is None:
            print("错误：使用 --set 时必须同时提供 --label {true|false|null}")
            return 2
        try:
            label = parse_label_arg(args.label)
            updated = set_sample_label(labels_path, args.sample_id, label)
        except (ValueError, KeyError) as exc:
            print(f"错误：{exc}")
            return 1
        print(
            f"已更新：{updated['sample_id']} -> human_label={updated['human_label']} "
            f"(labeled_at={updated['labeled_at']})"
        )
        return 0

    stats = compute_label_stats(load_labels(labels_path))
    print(format_stats_table(stats))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""单元测试：阶段 2 DOM 序列化/指纹、离线结构化快照评测、变异门禁与人工标注 CLI。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import ab_compare  # noqa: E402
import label_eval_cases  # noqa: E402
import offline_eval  # noqa: E402

from selfheal.dom import (  # noqa: E402
    Element,
    build_stable_selector,
    compute_page_fingerprint,
    deserialize_elements,
    dom_fingerprint,
    dom_fingerprint_from_elements,
    parse_interactive_elements,
    serialize_elements,
)

pytestmark = pytest.mark.unit


def test_element_roundtrip_and_fingerprint_equivalence():
    """Element 序列化还原与结构化元素指纹和静态 HTML 指纹完全一致。"""
    html = (
        "<html><body><form>"
        '<label for="tel">联系手机</label><input id="tel" type="text" />'
        '<button data-testid="ok-btn" aria-label="确认">提交</button>'
        "</form></body></html>"
    )
    parsed = parse_interactive_elements(html)
    rows = serialize_elements(parsed)
    restored = deserialize_elements(rows)
    assert [e.to_dict() for e in restored] == rows
    assert restored[0].accessible_name == "联系手机"

    assert dom_fingerprint_from_elements(restored) == dom_fingerprint(html)
    url = "file:///demo/form.html"
    assert compute_page_fingerprint(url, elements=restored) == compute_page_fingerprint(url, html)


def test_count_selector_matches_covers_all_templates_and_playwright_text_semantics():
    """覆盖 selector_builder 全模板、复合属性选择器，以及带引号精确 vs 无引号包含文本语义。"""
    els = [
        Element(
            "input",
            [
                ("id", "u-1"),
                ("name", "user_email"),
                ("placeholder", "请输入邮箱"),
                ("type", "email"),
            ],
        ),
        Element(
            "button", [("data-testid", "pay-btn"), ("aria-label", "立即支付"), ("title", "付款")]
        ),
        Element("button", [("id", "go-1")]),
        Element("button", [("id", "go-2")]),
    ]
    els[1].text = "  确认   支付  "
    els[2].text = "Go"
    els[3].text = "Go Next"

    assert offline_eval.count_selector_matches(els, '[data-testid="pay-btn"]') == 1
    assert offline_eval.count_selector_matches(els, "#u-1") == 1
    assert offline_eval.count_selector_matches(els, "input#u-1") == 1
    assert offline_eval.count_selector_matches(els, "button#u-1") == 0
    assert offline_eval.count_selector_matches(els, '[id="u-1"]') == 1
    assert offline_eval.count_selector_matches(els, '[aria-label="立即支付"]') == 1
    assert offline_eval.count_selector_matches(els, 'input[name="user_email"]') == 1
    assert offline_eval.count_selector_matches(els, 'input[placeholder="请输入邮箱"]') == 1
    assert offline_eval.count_selector_matches(els, '[title="付款"]') == 1
    assert offline_eval.count_selector_matches(els, 'input[type="email"][name="user_email"]') == 1

    # 带引号 text="..."：Playwright 精确匹配（折叠空白、区分大小写）
    assert offline_eval.count_selector_matches(els, 'text="确认 支付"') == 1
    assert offline_eval.count_selector_matches(els, 'text="Go"') == 1  # 不误匹配 "Go Next"
    assert offline_eval.count_selector_matches(els, 'text="go"') == 0  # 区分大小写
    # 无引号 text=：Playwright 大小写不敏感包含匹配
    assert offline_eval.count_selector_matches(els, "text=go") == 2
    assert offline_eval.count_selector_matches(els, "text=确认") == 1


def test_every_archived_snapshot_stable_selector_matches_at_least_once():
    """强制自检：全部归档快照中每个 build_stable_selector(el) 都必须能被 count_selector_matches 命中。"""
    snapshots = offline_eval.load_snapshots(offline_eval.DEFAULT_SNAPSHOTS_DIR)
    assert set(snapshots) == {
        "demo_page_v1",
        "popup_page_v1",
        "stage1_semantic_v1",
        "benchmark_challenge_v1",
    }
    checked = 0
    for snap_id, snap in snapshots.items():
        elements = deserialize_elements(snap["elements"])
        for el in elements:
            sel = build_stable_selector(el)
            if sel is not None:
                checked += 1
                assert offline_eval.count_selector_matches(elements, sel) >= 1, (
                    f"{snap_id} 元素稳定选择器未被匹配: {sel}"
                )
    assert checked >= 20


def test_mutation_operators_and_uniqueness_gate():
    """仅保留 4 种算子（拒绝已删算子），且 match_count != 1 的无效变异必须被门禁丢弃。"""
    assert set(offline_eval.ALLOWED_MUTATION_OPS) == {
        "rename_attr",
        "drop_attr",
        "set_text",
        "wrap_tag_path",
    }
    base_rows = [
        {
            "tag": "button",
            "attrs": {"data-testid": "b1", "id": "b1"},
            "text": "提交",
            "accessible_name": "提交",
            "tag_path": "html:nth-of-type(1)>body:nth-of-type(1)>button:nth-of-type(1)",
        },
        {
            "tag": "button",
            "attrs": {"data-testid": "b2", "id": "b2"},
            "text": "取消",
            "accessible_name": "取消",
            "tag_path": "html:nth-of-type(1)>body:nth-of-type(1)>button:nth-of-type(2)",
        },
    ]
    # 拒绝已砍掉的算子
    for removed_op in ("set_accessible_name", "add_element"):
        with pytest.raises(ValueError, match="不支持的变异算子"):
            offline_eval.apply_mutations(base_rows, [{"op": removed_op, "index": 0}])

    # 1) match_count == 0：把 b1 的 testid 删掉后，expected=[data-testid="b1"] 失效 → 丢弃
    dropped_rows = offline_eval.apply_mutations(
        base_rows,
        [{"op": "drop_attr", "target_selector": '[data-testid="b1"]', "attr": "data-testid"}],
    )
    ok0, cnt0 = offline_eval.validate_mutated_case(
        deserialize_elements(dropped_rows), '[data-testid="b1"]'
    )
    assert ok0 is False and cnt0 == 0

    # 2) match_count == 2：把 b2 改成与 b1 同 testid → 多命中违反唯一性 → 丢弃
    dup_rows = offline_eval.apply_mutations(
        base_rows,
        [
            {
                "op": "rename_attr",
                "target_selector": '[data-testid="b2"]',
                "attr": "data-testid",
                "value": "b1",
            }
        ],
    )
    ok2, cnt2 = offline_eval.validate_mutated_case(
        deserialize_elements(dup_rows), '[data-testid="b1"]'
    )
    assert ok2 is False and cnt2 == 2

    # 3) wrap_tag_path 在末段前插入外层容器
    wrapped = offline_eval.apply_mutations(
        base_rows,
        [
            {
                "op": "wrap_tag_path",
                "target_selector": '[data-testid="b1"]',
                "wrapper": "div:nth-of-type(1)",
            }
        ],
    )
    assert wrapped[0]["tag_path"].endswith(">div:nth-of-type(1)>button:nth-of-type(1)")


def test_offline_eval_full_dataset_and_report_boundaries(tmp_path):
    """30 条离线样本无网无浏览器运行通过，L2 必败与口径 B L1 miss 全部达标，报告边界合规。"""
    snapshots = offline_eval.load_snapshots(offline_eval.DEFAULT_SNAPSHOTS_DIR)
    cases = offline_eval.load_cases(offline_eval.DEFAULT_DATASET_PATH)
    assert len(cases) == 30

    stats, predictions = offline_eval.evaluate_offline_dataset(cases, snapshots)
    assert stats["dropped_invalid_mutations"] == 0
    assert stats["l1"]["pos_hit"] == stats["l1"]["pos_total"] == 4
    assert stats["l1"]["neg_miss"] == stats["l1"]["neg_total"] == 2
    assert stats["l2"]["standard_hit"] == stats["l2"]["standard_total"] == 10
    assert stats["l2"]["cold_must_fail_passed"] == stats["l2"]["cold_total"] == 6
    assert stats["l2"]["cold_failed_ids"] == []
    assert stats["l25"] == "N/A (ngram)"
    assert stats["l4"] == "N/A (offline)"
    assert stats["l3_local"]["l1_miss_violations"] == []
    assert stats["l3_local"]["false_positive"] == 0
    assert stats["l3_local"]["neg_total"] == 2
    assert len(predictions) == 24  # 10 l2_standard + 6 cold_zero_shot + 8 l3_drift
    assert all(p["human_label"] is None for p in predictions)

    report_path = offline_eval.write_outputs(stats, predictions, out_dir=tmp_path)
    report = report_path.read_text(encoding="utf-8")
    assert "N/A (ngram)" in report
    assert "N/A (offline)" in report
    assert "在线/离线相关性锚点" in report
    assert (tmp_path / "predictions.jsonl").exists()
    assert (tmp_path / "summary.json").exists()


def test_label_eval_cases_cli_import_idempotent_collision_free_and_stats(tmp_path, capsys):
    """验证 --import-from（predictions + healing-records 防撞键）、--set、--stats 三命令。"""
    labels_file = tmp_path / "labels.jsonl"

    # 1) 导入 predictions.jsonl
    preds_file = tmp_path / "predictions.jsonl"
    preds_file.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "sample_id": "c1::heuristic",
                        "case_id": "c1",
                        "strategy": "heuristic",
                        "embedding_version": "",
                        "raw_confidence": 0.95,
                        "expected_selector": "#ok",
                        "predicted_selector": "#ok",
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "sample_id": "c2::semantic_l3",
                        "case_id": "c2",
                        "strategy": "semantic_l3",
                        "embedding_version": "v1-ngram-512-sem2",
                        "raw_confidence": 0.88,
                        "expected_selector": "#ok2",
                        "predicted_selector": "#ok2",
                    },
                    ensure_ascii=False,
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert (
        label_eval_cases.main(["--file", str(labels_file), "--import-from", str(preds_file)]) == 0
    )

    # 2) 手工设置 c1=true，再次导入同一个文件绝不覆盖已有人工标注
    assert (
        label_eval_cases.main(
            ["--file", str(labels_file), "--set", "c1::heuristic", "--label", "true"]
        )
        == 0
    )
    assert (
        label_eval_cases.main(["--file", str(labels_file), "--import-from", str(preds_file)]) == 0
    )
    rows = {r["sample_id"]: r for r in label_eval_cases.load_labels(labels_file)}
    assert rows["c1::heuristic"]["human_label"] is True
    assert rows["c1::heuristic"]["labeled_at"] is not None
    assert rows["c2::semantic_l3"]["human_label"] is None

    # 3) 导入 healing-records.json：同一 test_nodeid + 同策略触发两次不同定位器自愈不撞键
    hr_file = tmp_path / "healing-records.json"
    hr_file.write_text(
        json.dumps(
            {
                "records": [
                    {
                        "test_nodeid": "tests/e2e/test_demo.py::test_two_heals",
                        "original_selector": "#btn-a-old",
                        "new_selector": "#btn-a-v2",
                        "strategy": "heuristic",
                        "confidence": 0.9,
                        "success": True,
                    },
                    {
                        "test_nodeid": "tests/e2e/test_demo.py::test_two_heals",
                        "original_selector": "#btn-b-old",
                        "new_selector": "#btn-b-v2",
                        "strategy": "heuristic",
                        "confidence": 0.88,
                        "success": True,
                    },
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    added, skipped = label_eval_cases.import_samples(hr_file, labels_file)
    assert added == 2 and skipped == 0
    all_rows = label_eval_cases.load_labels(labels_file)
    assert len(all_rows) == 4
    # 确认导入不会自动把 success=True 填为 human_label=True
    imported_hr = [r for r in all_rows if r["source"] == "healing_records"]
    assert len(imported_hr) == 2 and all(r["human_label"] is None for r in imported_hr)

    # 4) --set 拒绝非法值与不存在的 sample_id
    assert (
        label_eval_cases.main(
            ["--file", str(labels_file), "--set", "c1::heuristic", "--label", "yes"]
        )
        == 1
    )
    assert (
        label_eval_cases.main(["--file", str(labels_file), "--set", "missing", "--label", "false"])
        == 1
    )

    # 5) --stats 分桶输出含 (strategy, embedding_version) 与校准档位
    capsys.readouterr()
    assert label_eval_cases.main(["--file", str(labels_file), "--stats"]) == 0
    out = capsys.readouterr().out
    assert "v1-ngram-512-sem2" in out
    assert "uncalibrated (<50)" in out


def test_ab_compare_caliber_flag_backward_compatible():
    rows, summary = ab_compare.build_rows(
        {"test_ab_s1[disabled]": {"result": "xfail", "time": 0.5}},
        {"test_ab_s1[healing]": {"result": "passed", "time": 1.0}},
    )
    default_md = ab_compare.render_markdown(rows, summary, None)
    assert "评测口径" not in default_md
    cold_md = ab_compare.render_markdown(rows, summary, None, caliber="cold")
    assert "评测口径（cold）" in cold_md
    assert "不代表正确性标签" in cold_md

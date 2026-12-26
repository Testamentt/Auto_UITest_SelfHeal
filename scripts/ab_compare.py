# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""自愈价值 A/B 对比：同一组失效场景 ×（关闭/开启自愈）双轮运行 → 对比报告。

核心卖点「自愈提升 UI 自动化稳定性」的量化实证：
- A 组（disabled）：强制关闭自愈——失效定位器超时失败 = 「需人工修复」；
- B 组（healing）：开启自愈——自动修复后通过；
- 对比产物：`reports/ab-compare.md`（通过率 / 需人工修复数 / 耗时 / 自愈成本）。

设计：
- 标准库零第三方依赖（subprocess / xml.etree / json）；
- pytest 解析与对比统计均为**纯函数**（parse_junit / build_rows / render_markdown，
  tests/unit/test_ab_compare.py 快照覆盖）；
- 两轮定向运行以 `-k "[variant]"` 按**参数化 ID** 过滤变体（同一份用例代码，见
  tests/e2e/test_ab_scenarios.py）。不能写裸变体名：`-k` 同时匹配 marker 名，而 A/B 模块带
  模块级 `pytest.mark.healing`，裸 `-k healing` 会收齐两个变体（20 条），使 B 轮多跑一遍
  A 组用例、并可能因 XPASS(strict) 把流水线刷红；
- 守卫：两变体 `--collect-only` 用例数必须一致且非 0（不一致 = 隔离失效，直接中止）；
  A/B 组结果为空 → 中止并说明原因；个别行「未运行」→ 报告显式告警。

用法：
    python scripts/ab_compare.py            # 两轮运行 + 产出 reports/ab-compare.md
    python scripts/ab_compare.py --skip-run # 仅用既有 junitxml 重渲染（调试用）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SCENARIO_FILE = "tests/e2e/test_ab_scenarios.py"
REPORT_PATH = ROOT / "reports" / "ab-compare.md"
HEALING_RECORDS = ROOT / "reports" / "healing-records.json"
# healing 轮自愈记录快照（每轮一份，供多轮聚合策略分布 / 误愈率）；缺失不阻塞报告
AB_RECORDS_BASE = ROOT / "reports" / "ab-records.json"

# 变体 → (过滤关键字, 报告列名)；顺序即运行顺序
VARIANTS: dict[str, str] = {"disabled": "无自愈", "healing": "开启自愈"}


def build_round_cmd(variant: str, junitxml: Path, scenario_file: str = SCENARIO_FILE) -> list[str]:
    """组装单轮 pytest 命令（`-k` 定向变体 + junitxml 收集）。

    **`-k` 必须按参数化 ID 匹配**（`[variant]`，见 `_variant_expression`）：裸变体名会与
    模块级 `pytest.mark.healing` 撞车——早期 `-k healing` 实测收齐**两个变体**（20 条）：
    ① 每轮多跑一遍 A 组的 800ms 超时用例（耗时翻倍）；
    ② A 组参数挂 `xfail(strict=True)`，某场景原定位器若仍有效，B 轮会因 XPASS(strict)
       变红并把 `ab_compare.main` 的退出码带成非 0（报告生成失败 / 误报）；
    ③ `docs/evidence/ab-*.md` 写明的复现前提失真。
    """
    return [
        sys.executable,
        "-m",
        "pytest",
        scenario_file,
        "-m",
        "e2e and ab",
        "-k",
        _variant_expression(variant),
        f"--junitxml={junitxml}",
        "-q",
        "--no-header",
    ]


def run_round(variant: str, junitxml: Path, scenario_file: str = SCENARIO_FILE) -> int:
    """运行单轮（A 组预期有失败/xfail，不据此判定脚本失败）。"""
    print(f"\n>>> 运行 {VARIANTS[variant]} 组（-k {_variant_expression(variant)}）...")
    return subprocess.call(build_round_cmd(variant, junitxml, scenario_file), cwd=str(ROOT))


def _variant_expression(variant: str) -> str:
    """本变体的 `-k` 表达式：按**参数化 ID** `[variant]` 匹配，而不是裸变体名。

    为什么不能用裸名 + `and not <另一变体>`：`-k` 同时匹配 marker 名，A/B 模块带模块级
    `pytest.mark.healing`，于是 `not healing` 会把**所有**用例排除（实测收 0 条）。
    而 `[healing]` / `[disabled]` 是 parametrize 生成的参数化 ID，只出现在节点 ID 末尾，
    与 marker 名不会撞车（实测各收 10 条，B 组旧写法收 20 条）。
    """
    return f"[{variant}]"


def _safe_float(value: Any, default: float = 0.0) -> float:
    """安全解析浮点数（NaN / Inf / bool / 非法文本回落 default）。"""
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def _safe_int(value: Any, default: int = 0) -> int:
    """安全解析整数（NaN / Inf / bool / 非法文本回落 default）。"""
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    return int(parsed)


def _file_fingerprint(path: Path) -> tuple[int, int, str] | None:
    """文件变化指纹 `(mtime_ns, st_size, sha256)`，避免同秒/低精度时钟漏检轮次写入。"""
    if not path.exists():
        return None
    try:
        st = path.stat()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return (st.st_mtime_ns, st.st_size, digest)
    except OSError:
        return None


def collect_count(variant: str, scenario_file: str = SCENARIO_FILE) -> int:
    """`--collect-only` 统计本变体被选中的用例数（守卫用：必须等于场景数）。

    变体隔离一旦失效（marker 名与 `-k` 撞车、场景文件改了参数化方式等），
    这里会立刻暴露，而不是等报告里的通过数看起来"差不多"。
    """
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        scenario_file,
        "-m",
        "e2e and ab",
        "-k",
        _variant_expression(variant),
        "--collect-only",
        "-q",
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode not in (0, 5):
        detail = (proc.stderr or proc.stdout or "").strip()
        print(
            f"collect_count 收集失败（variant={variant}, rc={proc.returncode}）：{detail}",
            file=sys.stderr,
        )
        return 0
    # `--collect-only -q` 输出每行一个 `tests/x.py::test_a[healing]`（末行是统计摘要）
    lines = [line for line in (proc.stdout or "").splitlines() if "::" in line]
    return len(lines)


def parse_junit(path: str | Path) -> dict[str, dict[str, float | str]]:
    """解析 junitxml 文件 → {用例名: {result, time}}；文件缺失或损坏返回空字典。"""
    p = Path(path)
    if not p.exists():
        return {}
    try:
        return _parse_tree(ET.parse(p).getroot())
    except ET.ParseError:
        return {}


def parse_junit_from_str(text: str) -> dict[str, dict[str, float | str]]:
    """解析 junitxml 字符串（单测便捷入口），行为同 parse_junit。"""
    from io import StringIO

    return _parse_tree(ET.parse(StringIO(text)).getroot())


def _parse_tree(root: ET.Element) -> dict[str, dict[str, float | str]]:
    """junit 树 → {用例名: {result, time}}。

    result 归类：passed（无失败子元素）/ failed（<failure> 或 <error>）/
    xfail（<skipped type="pytest.xfail">，A 组预期失败 = 无自愈需人工修复）/
    skipped（其余真跳过）。
    """
    cases: dict[str, dict[str, float | str]] = {}
    for tc in root.iter("testcase"):
        status = "passed"
        if tc.find("failure") is not None or tc.find("error") is not None:
            status = "failed"
        else:
            skipped = tc.find("skipped")
            if skipped is not None:
                status = "xfail" if "xfail" in (skipped.get("type") or "") else "skipped"
        cases[tc.get("name", "")] = {"result": status, "time": _safe_float(tc.get("time"), 0.0)}
    return cases


def _base_name(case_name: str) -> str:
    """用例名去参数后缀（test_ab_s1_login_button[disabled] → test_ab_s1_login_button）。"""
    return case_name.split("[", 1)[0]


def build_rows(
    junit_disabled: dict, junit_healing: dict
) -> tuple[list[dict[str, str | float]], dict[str, str]]:
    """按场景基名对齐两轮结果 → 对比行 + 汇总统计（纯函数）。

    价值判定：
    - 无自愈 failed / 开启自愈 passed → 「自愈修复 ✓」
    - 双 failed → 「自愈未救回（需人工）」
    - 双 passed → 「原定位器仍有效（非失效场景）」

    任一轮缺该场景结果（值为「未运行」）的行数进 `summary["not_run"]`，
    由 render_markdown 在报告里显式告警——作废行不得静默混进结论。
    """
    rows: list[dict[str, str | float]] = []
    for base in sorted(
        {_base_name(n) for n in junit_disabled} | {_base_name(n) for n in junit_healing}
    ):
        a = junit_disabled.get(f"{base}[disabled]", {"result": "未运行", "time": 0.0})
        b = junit_healing.get(f"{base}[healing]", {"result": "未运行", "time": 0.0})
        a_res, b_res = str(a["result"]), str(b["result"])
        no_heal_broken = a_res in ("failed", "xfail")  # xfail = 无自愈时预期失败（需人工修复）
        if a_res == "skipped" or b_res == "skipped":
            value = "—"
        elif no_heal_broken and b_res == "passed":
            value = "自愈修复 ✓"
        elif no_heal_broken:
            value = "自愈未救回（需人工）"
        elif a_res == "passed":
            value = "原定位器仍有效（非失效场景）"
        else:
            value = "—"
        rows.append(
            {
                "scenario": base.replace("test_ab_", ""),
                "no_heal": a_res,
                "no_heal_time": _safe_float(a.get("time"), 0.0),
                "with_heal": b_res,
                "with_heal_time": _safe_float(b.get("time"), 0.0),
                "value": value,
            }
        )
    healed = sum(1 for r in rows if r["value"] == "自愈修复 ✓")
    # 任一轮缺该场景结果（junit 未收集到）→ 该行结论无意义；统计出来供报告显式告警，
    # 避免"部分未运行"的作废表格被当成有效对比（render_markdown 会渲染 ⚠️ 行）。
    not_run = sum(
        1
        for r in rows
        if r["no_heal"] in ("未运行", "skipped") or r["with_heal"] in ("未运行", "skipped")
    )
    summary = {
        "no_heal_pass": str(sum(1 for r in rows if r["no_heal"] == "passed")),
        "with_heal_pass": str(sum(1 for r in rows if r["with_heal"] == "passed")),
        "manual_fixes": str(sum(1 for r in rows if r["no_heal"] in ("failed", "xfail"))),
        "auto_healed": str(healed),
        "not_run": str(not_run),
        "no_heal_time": f"{sum(float(r['no_heal_time']) for r in rows):.2f}s",
        "with_heal_time": f"{sum(float(r['with_heal_time']) for r in rows):.2f}s",
    }
    return rows, summary


def build_rows_multi(
    disabled_runs: list[dict], healing_runs: list[dict]
) -> tuple[list[dict], dict[str, str]]:
    """多轮（`--rounds N`）聚合：每场景统计 N 轮里各有几轮通过（纯函数）。

    单轮口径（build_rows）回答"能不能修"；多轮口径回答"修得稳不稳"——
    同一个构造场景跑 N 轮，开启自愈不是每轮都过 = 不稳定（flaky 场景），
    这类数据比单轮 3/3 更接近真实稳定性叙事。
    """
    rounds = max(len(disabled_runs), len(healing_runs)) or 1
    bases = sorted(
        {_base_name(n) for run in disabled_runs for n in run}
        | {_base_name(n) for run in healing_runs for n in run}
    )
    rows: list[dict] = []
    for base in bases:
        a_pass = b_pass = 0
        missing = False
        skipped = False
        for run in disabled_runs:
            item = run.get(f"{base}[disabled]")
            if item is None:
                missing = True
            elif item["result"] == "skipped":
                skipped = True
            elif item["result"] == "passed":
                a_pass += 1
        for run in healing_runs:
            item = run.get(f"{base}[healing]")
            if item is None:
                missing = True
            elif item["result"] == "skipped":
                skipped = True
            elif item["result"] == "passed":
                b_pass += 1
        if missing:
            value = "—（未运行）"
        elif skipped:
            value = "—（已跳过）"
        elif a_pass == 0 and b_pass == rounds:
            value = "自愈修复 ✓"
        elif b_pass == 0:
            value = "自愈未救回（需人工）"
        elif 0 < b_pass < rounds:
            value = f"不稳定（{b_pass}/{rounds} 轮通过）"
        else:
            value = "原定位器仍有效（非失效场景）"
        rows.append(
            {
                "scenario": base.replace("test_ab_", ""),
                "no_heal": f"{a_pass}/{rounds}",
                "with_heal": f"{b_pass}/{rounds}",
                "no_heal_pass": a_pass,
                "with_heal_pass": b_pass,
                "value": value,
            }
        )
    total_heal = rounds * len(rows) or 1
    summary = {
        "rounds": str(rounds),
        "no_heal_pass": str(sum(r["no_heal_pass"] for r in rows)),
        "with_heal_pass": str(sum(r["with_heal_pass"] for r in rows)),
        "pass_rate": f"{sum(r['with_heal_pass'] for r in rows)}/{total_heal}",
        "manual_fixes": str(sum(1 for r in rows if r["no_heal_pass"] == 0)),
        "auto_healed": str(sum(1 for r in rows if r["value"] == "自愈修复 ✓")),
        "unstable": str(sum(1 for r in rows if r["value"].startswith("不稳定"))),
        "not_run": str(sum(1 for r in rows if r["value"].startswith("—"))),
    }
    return rows, summary


# 口径标签说明（向后兼容：未传 --caliber 时不改写旧报告标题与正文）
CALIBER_DESCRIPTIONS: dict[str, str] = {
    "legacy": "传统确定性启发式基线（零模型调用）",
    "cold": "口径 A · 冷库零样本挑战（3 类 L2 必败场景；若启用录放仅保证调用可复现，不代表正确性标签）",
    "drift": "口径 B · L3 跨版本二次漂移挑战（L1 失效后衡量 L3 召回与负样本误愈率）",
}


def render_markdown(
    rows: list[dict],
    summary: dict[str, str],
    cost: dict | None,
    *,
    rounds: int = 1,
    records: dict | None = None,
    caliber: str = "",
) -> str:
    """对比结果 → Markdown 报告（纯函数；cost / records 存在时附对应指标行）。

    rounds > 1 时渲染"稳定性口径"：每场景展示 N 轮里通过几轮，并把
    "部分轮次通过"单列为不稳定——单轮 3/3 不能回答"稳不稳"。
    records 来自 healing 轮自愈记录聚合（策略分布 / 误愈率），缺失时整段省略。
    """
    if rounds > 1:
        return _render_stability(rows, summary, cost, rounds, records, caliber=caliber)
    total = len(rows) or 1
    lines = [
        "# 自愈价值 A/B 对比报告",
        "",
        "> 同一组失效场景 ×（关闭/开启自愈）双轮运行 · 生成于 CI/本地，数据源：junitxml",
    ]
    if caliber and caliber in CALIBER_DESCRIPTIONS:
        lines.append(f"> **评测口径（{caliber}）**：{CALIBER_DESCRIPTIONS[caliber]}")
    lines += [
        "",
        "| 场景 | 无自愈 | 开启自愈 | 结论 |",
        "| --- | --- | --- | --- |",
    ]
    for r in rows:
        lines.append(f"| {r['scenario']} | {r['no_heal']} | {r['with_heal']} | {r['value']} |")
    not_run = int(summary.get("not_run", 0) or 0)
    if not_run:
        # 把"未运行"从表格里的一格提升为报告级告警——否则读者会把作废对比当结论
        lines += [
            "",
            f"> ⚠️ **告警**：{not_run} 行「未运行」——A/B 至少一轮没有该场景的结果"
            "（junit 缺失或 `-k` 过滤未命中）。这些行不参与结论，本报告**不完整**，"
            "请先确认两轮都真正跑过再解读数字。",
        ]
    need_manual_b = sum(1 for r in rows if r.get("with_heal") in ("failed", "xfail"))
    lines += [
        "",
        "| 指标 | 关闭自愈 | 开启自愈 |",
        "| --- | --- | --- |",
        f"| 用例通过 | {summary['no_heal_pass']}/{total} | {summary['with_heal_pass']}/{total} |",
        f"| 需人工修复的失效 | **{summary['manual_fixes']}** | **{need_manual_b}** |",
        f"| 总耗时 | {summary['no_heal_time']} | {summary['with_heal_time']} |",
        "",
        # 口径声明：两组耗时**不可直接横向对比**，避免读者误读成"自愈更快/更慢"
        "> ⚠️ **耗时口径**：两组超时设置不同——无自愈组用 `set_default_timeout(800ms)` 快速失败，"
        "开启自愈组沿用用例默认超时。**总耗时不可横向对比**，本表只用于说明"
        "「通过数」差异；单条失效的耗时收益请看 `docs/architecture.md` 的探测小节。",
    ]
    if records:
        lines += _records_lines(records)
    if isinstance(cost, dict) and cost:
        lines.append(
            f"\n> 自愈成本：LLM {_safe_int(cost.get('llm_calls'))} 次 / "
            f"VLM {_safe_int(cost.get('vlm_calls'))} 次，"
            f"估算费用约 ¥{_safe_float(cost.get('total_cost')):.4f}（成本看板口径）"
        )
    lines.append("\n> 复现：`python scripts/ab_compare.py`")
    return "\n".join(lines) + "\n"


def _render_stability(
    rows: list[dict],
    summary: dict[str, str],
    cost: dict | None,
    rounds: int,
    records: dict | None = None,
    *,
    caliber: str = "",
) -> str:
    """多轮稳定性报告（rounds > 1）。"""
    lines = [
        f"# 自愈稳定性 A/B 报告（{rounds} 轮）",
        "",
        f"> 同一组失效场景 ×（关闭/开启自愈）× {rounds} 轮 · 数据源：junitxml",
    ]
    if caliber and caliber in CALIBER_DESCRIPTIONS:
        lines.append(f"> **评测口径（{caliber}）**：{CALIBER_DESCRIPTIONS[caliber]}")
    lines += [
        "",
        "| 场景 | 关闭自愈（通过轮次） | 开启自愈（通过轮次） | 结论 |",
        "| --- | --- | --- | --- |",
    ]
    for r in rows:
        lines.append(f"| {r['scenario']} | {r['no_heal']} | {r['with_heal']} | {r['value']} |")
    not_run = int(summary.get("not_run", 0) or 0)
    if not_run:
        lines += [
            "",
            f"> ⚠️ **告警**：{not_run} 行「未运行」——至少一轮缺少该场景结果，"
            "这些行不参与结论，本报告**不完整**。",
        ]
    lines += [
        "",
        "| 指标 | 值 |",
        "| --- | --- |",
        f"| 轮次 | {rounds} |",
        f"| 开启自愈通过率（轮次口径） | {summary['pass_rate']} |",
        f"| 全轮稳定修复场景 | {summary['auto_healed']} |",
        f"| 不稳定场景（部分轮次通过） | **{summary['unstable']}** |",
        f"| 需人工修复的失效场景 | {summary['manual_fixes']} |",
        "",
        "> ⚠️ **口径**：通过率 = 各场景各轮通过数之和 /（场景数 × 轮次）；"
        "「不稳定」= 同一个构造场景 N 轮里时过时不过（模型/时序抖动），"
        "这部分必须单列，不能并进「自愈成功」。",
        "> 场景为**构造/半真实**时须在结论里注明来源，不能当生产指标。",
    ]
    if records:
        lines += _records_lines(records)
    if isinstance(cost, dict) and cost:
        lines.append(
            f"\n> 自愈成本：LLM {_safe_int(cost.get('llm_calls'))} 次 / "
            f"VLM {_safe_int(cost.get('vlm_calls'))} 次，"
            f"估算费用约 ¥{_safe_float(cost.get('total_cost')):.4f}（成本看板口径）"
        )
    lines.append(f"\n> 复现：`python scripts/ab_compare.py --rounds {rounds}`")
    return "\n".join(lines) + "\n"


def _load_cost() -> dict | None:
    """读 healing 轮自愈成本（healing-records.json）；缺失返回 None（不阻塞报告）。"""
    if not HEALING_RECORDS.exists():
        return None
    try:
        payload = json.loads(HEALING_RECORDS.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return None
        cost = payload.get("cost")
        return cost if isinstance(cost, dict) else None
    except Exception:  # noqa: BLE001 - 成本缺失不影响对比报告
        return None


def summarize_records(payloads: list[dict]) -> dict | None:
    """自愈记录（healing 轮快照）→ 策略分布 / 误愈率 / 成本聚合（纯函数）。

    payloads 为 `healing-records.json` 反序列化后的字典列表（每轮一份）。
    无记录也无成本时返回 None（报告不渲染该段，不伪造 0）。
    """
    valid_payloads = [p for p in payloads if isinstance(p, dict)]
    records = [
        r
        for p in valid_payloads
        for r in (p.get("records") if isinstance(p.get("records"), list) else [])
        if isinstance(r, dict)
    ]
    costs = [p["cost"] for p in valid_payloads if isinstance(p.get("cost"), dict) and p.get("cost")]
    if not records and not costs:
        return None
    cost = {
        "llm_calls": sum(_safe_int(c.get("llm_calls")) for c in costs),
        "vlm_calls": sum(_safe_int(c.get("vlm_calls")) for c in costs),
        "llm_cost": sum(_safe_float(c.get("llm_cost")) for c in costs),
        "vlm_cost": sum(_safe_float(c.get("vlm_cost")) for c in costs),
        "total_cost": sum(_safe_float(c.get("total_cost")) for c in costs),
    }
    strategies: dict[str, int] = {}
    for rec in records:
        raw_name = rec.get("strategy")
        name = (
            raw_name
            if isinstance(raw_name, str) and raw_name
            else (str(raw_name) if raw_name else "unknown")
        )
        strategies[name] = strategies.get(name, 0) + 1
    success = sum(1 for rec in records if rec.get("success"))
    verified = sum(1 for rec in records if rec.get("success") and rec.get("verified", True))
    flaky = max(success - verified, 0)
    return {
        "cost": cost,
        "total": len(records),
        "strategies": strategies,
        "success": success,
        "verified": verified,
        "flaky": flaky,
        "escalate": sum(1 for rec in records if not rec.get("success") and rec.get("escalate")),
        "misheal_rate": (flaky / success) if success else None,
    }


def _format_strategies(strategies: dict[str, int]) -> str:
    """策略分布 → 固定顺序的可读串（未知策略名排在后面，不吞数据）。"""
    order = ["knowledge", "heuristic", "semantic", "visual"]
    parts = [f"{name} {strategies[name]}" for name in order if strategies.get(name)]
    parts += [f"{name} {count}" for name, count in sorted(strategies.items()) if name not in order]
    return " / ".join(parts) if parts else "—"


def _records_lines(records: dict) -> list[str]:
    """自愈记录指标表（策略分布 + 误愈率 + 升级人工）。"""
    rate = records.get("misheal_rate")
    if rate is None:
        rate_text = "—（无成功记录）"
    else:
        rate_text = f"{records['flaky']}/{records['success']}（{rate:.1%}）"
    return [
        "",
        "| 自愈记录指标 | 值 |",
        "| --- | --- |",
        f"| 自愈记录数 | {records['total']} |",
        f"| 策略分布 | {_format_strategies(records.get('strategies') or {})} |",
        f"| 误愈率（flaky/success） | {rate_text} |",
        f"| 达轮次上限转人工 | {records.get('escalate', 0)} |",
        "",
        "> 策略分布与误愈率来自 healing 轮 `reports/ab-records*.json` 自愈记录快照。"
        "误愈率 = flaky/success（原定位器已恢复可用 = 偶发变绿，不算真修复）。",
    ]


def _load_records(paths: list[Path]) -> dict | None:
    """读自愈记录快照并聚合；文件缺失/损坏返回 None（不阻塞报告）。"""
    payloads: list[dict] = []
    for path in paths:
        if not path.exists():
            continue
        try:
            payloads.append(json.loads(path.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001 - 记录损坏不影响对比报告
            continue
    return summarize_records(payloads)


def _round_path(base: Path, round_no: int, rounds: int) -> Path:
    """多轮时为每轮生成独立 junitxml 路径；单轮沿用原路径（零回归）。"""
    if rounds <= 1:
        return base
    return base.with_name(f"{base.stem}-r{round_no}{base.suffix}")


def main(argv: list[str] | None = None) -> int:
    # Windows GBK 控制台无法编码 ¥/emoji：stdout/stderr 均按 UTF-8 容错输出（报告文件本就是 UTF-8）
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="自愈价值 A/B 对比")
    parser.add_argument("--skip-run", action="store_true", help="跳过运行，仅重渲染既有 junitxml")
    parser.add_argument(
        "--scenario-file",
        default=SCENARIO_FILE,
        help="场景文件路径（默认自建 demo 页；真实 SUT 用 tests/e2e/test_ab_booking_scenarios.py）",
    )
    parser.add_argument("--junit-disabled", default=str(ROOT / "reports" / "ab-junit-disabled.xml"))
    parser.add_argument("--junit-healing", default=str(ROOT / "reports" / "ab-junit-healing.xml"))
    parser.add_argument(
        "--rounds",
        type=int,
        default=1,
        help="每组运行轮数（默认 1 = 单轮能不能修；>1 = 稳定性口径，观察 flaky 场景）",
    )
    parser.add_argument(
        "--out",
        default=str(REPORT_PATH),
        help="报告输出路径（默认 reports/ab-compare.md；可指向 docs/evidence/ 归档）",
    )
    parser.add_argument(
        "--caliber",
        default="",
        choices=["", "legacy", "cold", "drift"],
        help="可选评测口径标注（legacy / cold / drift；默认空以保持向后兼容）",
    )
    args = parser.parse_args(argv)
    if args.rounds < 1:
        print("--rounds 必须 >= 1")
        return 2

    base_disabled = Path(args.junit_disabled)
    base_healing = Path(args.junit_healing)
    exit_code = 0
    records_paths: list[Path] = []
    if not args.skip_run:
        # 变体隔离守卫：两个变体必须收齐同样数量的用例。
        # 不等 = `-k` 表达式失效（例如 marker 名与变体名撞车），此时跑出来的 A/B 数字
        # 没有对照意义，宁可中止也不产出一份看起来正常的错报告。
        counts = {name: collect_count(name, args.scenario_file) for name in VARIANTS}
        print(f">>> 变体用例数：{counts}")
        if len(set(counts.values())) != 1 or 0 in counts.values():
            print(
                "变体隔离失效：各变体收集到的用例数不一致或为空 "
                f"{counts} —— -k 表达式未能精确区分变体，中止（报告无对照意义）"
            )
            return 1
        for round_no in range(1, args.rounds + 1):
            for variant, base in (("disabled", base_disabled), ("healing", base_healing)):
                xml = _round_path(base, round_no, args.rounds)
                # healing 轮会重写 healing-records.json；用 (mtime_ns, st_size, sha256) 判断
                # 本轮是否真产生新内容，避免同秒/低精度时钟或旧快照误判。
                before = _file_fingerprint(HEALING_RECORDS)
                code = run_round(variant, xml, args.scenario_file)
                # A 组预期失败（xfail 记绿），脚本退出码只看 B 组
                exit_code = max(exit_code, code if variant == "healing" else 0)
                if variant == "healing":
                    after = _file_fingerprint(HEALING_RECORDS)
                    if after is not None and after != before:
                        snapshot = _round_path(AB_RECORDS_BASE, round_no, args.rounds)
                        snapshot.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(HEALING_RECORDS, snapshot)
                        records_paths.append(snapshot)

    if not records_paths and args.skip_run:
        # 仅 --skip-run 时从既有快照重渲染；实跑但本轮未产生新记录时不回退旧快照，避免错读历史数据
        if args.rounds > 1:
            round_snaps = [
                _round_path(AB_RECORDS_BASE, r, args.rounds) for r in range(1, args.rounds + 1)
            ]
            records_paths = [p for p in round_snaps if p.exists()]
        if not records_paths:
            records_paths = [AB_RECORDS_BASE] if AB_RECORDS_BASE.exists() else [HEALING_RECORDS]
    records = _load_records(records_paths) if records_paths else None

    disabled_runs = [
        parse_junit(_round_path(base_disabled, r, args.rounds)) for r in range(1, args.rounds + 1)
    ]
    healing_runs = [
        parse_junit(_round_path(base_healing, r, args.rounds)) for r in range(1, args.rounds + 1)
    ]
    # A 组为空同样中止（此前只守 B 组）——A 组空 = 没有"无自愈"基线，
    # 生成的表格全是「未运行」，任何"自愈提升"结论都不成立，属作废产物。
    if not any(disabled_runs):
        print(f"A 组结果为空（{base_disabled} 无用例结果？），无对照基线，中止报告生成")
        return 1
    if not any(healing_runs):
        print(f"B 组结果为空（{base_healing} 无用例结果？），中止报告生成")
        return 1

    if args.rounds > 1:
        rows, summary = build_rows_multi(disabled_runs, healing_runs)
    else:
        rows, summary = build_rows(disabled_runs[0], healing_runs[0])
    effective_cost = (records.get("cost") if records and records.get("cost") else None) or (
        _load_cost() if args.skip_run else None
    )
    report = render_markdown(
        rows, summary, effective_cost, rounds=args.rounds, records=records, caliber=args.caliber
    )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    print(report)
    print(f"报告已写入 {out}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

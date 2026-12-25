# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""修复建议自动开草稿 PR：把人审清单变成一键可审的草稿 PR。

职责边界（守人审原则）：
- 默认模式只做「PR 内容组装 + 查重 + 调 gh 开**草稿** PR」，**零 selfheal 依赖**、**绝不自动合并**；
- 传入 ``--apply-patches`` 时惰性调用 ``selfheal.reporting.code_patcher`` 对高置信真自愈建议
  应用 LibCST 白名单补丁（缺 ``libcst`` 时输出 ``::warning::`` 注解并自动退回纯 Markdown 模式）；
- 隐私硬底线：**严禁**将任何 Playwright Trace ``.zip`` 文件或 ``trace_path`` 附进 PR；
- 无建议产物 / 已有同名标签 open PR / gh 不可用 → 全部安全跳过（exit 0，不炸流水线）。

用法（CI 默认纯 Markdown）：
    python scripts/propose_pr.py \\
        --proposals-dir reports/fix-proposals \\
        --head-branch selfheal/proposals \\
        --label selfheal-proposal

用法（本地/显式启用 LibCST 白名单补丁）：
    python scripts/propose_pr.py --apply-patches [--patch-multi-ref] [--min-confidence 0.80]
"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger("selfheal.propose_pr")

ROOT = Path(__file__).resolve().parents[1]


def warn_annotation(message: str) -> None:
    """GitHub Actions 注解：best-effort 失败必须在流水线页面可见。

    与 `scripts/notify.py` 同名助手保持一致的语义（脚本间零共享依赖，各自本地一份）：
    退出码恒 0，但 `::warning::` 会进 Actions 注解面板，长期故障不再只能翻日志。
    """
    print(f"::warning::{message}")


CHECKLIST = """## ⚠️ 人审清单（草稿 PR，绝不自动合并）

- [ ] 逐条核对「原 → 新」映射是否与真实 UI 一致（截图 / 手工点验）
- [ ] 确认 `verified` 标记：真自愈（原定位器确已失效）≠ flaky 侥幸通过
- [ ] 按建议**手动更新 POM/测试代码**（本 PR 仅提交建议文件作为存档，不含代码改动）
- [ ] 合并本 PR 仅表示建议已采纳；代码改动请另行提交
"""

PATCH_CHECKLIST = """## ⚠️ 人审清单（草稿 PR，绝不自动合并）

- [ ] 逐条核对「原 → 新」映射与自动生成的 LibCST 补丁 diff 是否与真实 UI 一致
- [ ] 确认 `verified` 标记：仅高置信真自愈进入自动补丁，flaky 与复杂链式调用已保守跳过
- [ ] 若下方存在「多引用常量人工核对清单」，请逐行确认是否需同步修改常量或拆分常量（引用计数作用域仅限当前模块内，跨模块 import 需人工核对）
- [ ] 本地/CI 跑通相关用例后再由人工解除草稿并合入（本脚本绝不自动合并，且绝不附带 Trace `.zip`）
"""


def load_proposals(proposals_dir: str | Path) -> list[dict[str, Any]]:
    """读取 fix-proposals 目录全部 JSON 建议；坏文件跳过、目录缺失返回空，强制剥离 trace_path。"""
    directory = Path(proposals_dir)
    if not directory.exists():
        return []
    proposals: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("original_selector"):
                # 硬隐私防线：绝不把 trace_path 或任何 .zip 回放文件带入 PR 链路
                data.pop("trace_path", None)
                proposals.append(data)
        except Exception:  # noqa: BLE001 - 单个坏文件不阻塞其余建议
            logger.warning("建议文件解析失败（跳过）: %s", path, exc_info=True)
    return proposals


def _escape(text: str) -> str:
    """转义 Markdown 表格中的竖线/换行（与 fix_proposals.html_escape 同款约定；
    本地实现保持脚本默认零 selfheal 依赖——propose-pr CI job 不安装项目包）。"""
    return (
        (text or "").replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("|", "\\|")
    )


def _format_patch_sections(patch_report: Any) -> list[str]:
    """渲染 LibCST 补丁结果区（已应用 / 保守跳过 / 多引用常量单模块行号清单）。"""
    lines: list[str] = []
    if not getattr(patch_report, "libcst_available", False):
        lines += [
            "",
            '> ⚠️ 当前环境未安装 `libcst`（`pip install -e ".[patch]"`），`--apply-patches` 已自动降级为纯 Markdown 建议模式。',
        ]
        return lines

    applied = list(getattr(patch_report, "applied", []))
    skipped = list(getattr(patch_report, "skipped", []))
    multi_refs = list(getattr(patch_report, "multi_ref_items", []))

    lines += ["", "## 自动代码补丁（LibCST 白名单）", ""]
    if applied:
        lines += [
            "| 文件 | 行号 | 操作类型 | 原定位器 | 新定位器 |",
            "| --- | --- | --- | --- | --- |",
        ]
        for item in applied:
            lines.append(
                f"| `{_escape(item.target_file or '')}` | {item.target_line or ''} "
                f"| `{_escape(item.action)}` | `{_escape(item.original_selector)}` "
                f"| `{_escape(item.new_selector)}` |"
            )
        diffs = [item.diff_preview.strip() for item in applied if item.diff_preview.strip()]
        if diffs:
            lines += [
                "",
                "<details><summary>展开补丁 Diff 预览</summary>",
                "",
                "```diff",
                "\n".join(diffs),
                "```",
                "",
                "</details>",
            ]
    else:
        lines.append("本次无满足白名单门槛的自动补丁改动。")

    if skipped:
        lines += [
            "",
            "### 保守跳过（需人工处理）",
            "",
            "| 文件 | 行号 | 原定位器 | 跳过原因 |",
            "| --- | --- | --- | --- |",
        ]
        for item in skipped:
            lines.append(
                f"| `{_escape(item.target_file or '—')}` | {item.target_line or '—'} "
                f"| `{_escape(item.original_selector)}` | `{_escape(item.reason)}` |"
            )

    if multi_refs:
        lines += [
            "",
            "### 多引用常量人工核对清单",
            "",
            "> 注意：常量引用计数作用域仅限**当前模块内**（跨模块 `import` 引用需人工核对）。",
            "",
        ]
        for item in multi_refs:
            ref_lines = ", ".join(f"`{ref.file}:{ref.line}`" for ref in item.constant_refs)
            status_note = (
                "已按 `--patch-multi-ref` 仅改写失效调用点，原常量保持不动"
                if item.status == "applied"
                else "已默认保守跳过"
            )
            lines.append(
                f"- `{_escape(item.constant_name or '')}`（{status_note}；模块内共 "
                f"{len(item.constant_refs)} 处引用）：{ref_lines}"
            )
    return lines


def build_pr_body(proposals: list[dict[str, Any]], *, patch_report: Any = None) -> str:
    """建议列表 → PR body（人审 checklist 头 + 摘要表 + 可选补丁报告；纯函数可快照）。"""
    header = (
        PATCH_CHECKLIST
        if (patch_report is not None and getattr(patch_report, "applied", []))
        else CHECKLIST
    )
    lines = [
        header,
        "## 建议摘要",
        "",
        "| 时间 | 原定位器 | 新定位器 | 策略 | 置信度 | 验证 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for p in proposals:
        verified = "✅ 真自愈" if p.get("verified") else "⚠️ flaky"
        conf_val = float(p.get("confidence") or 0.0)
        lines.append(
            f"| {p.get('created_at', '')} | `{_escape(p.get('original_selector', ''))}` "
            f"| `{_escape(p.get('new_selector', ''))}` | {p.get('strategy', '')} "
            f"| {conf_val:.2f} | {verified} |"
        )
    if patch_report is not None:
        lines.extend(_format_patch_sections(patch_report))
        applied_count = len(getattr(patch_report, "applied", []))
        lines += [
            "",
            f"共 **{len(proposals)}** 条建议（自动应用补丁 **{applied_count}** 条，草稿态待人审，绝不自动合并）。",
        ]
    else:
        lines += [
            "",
            f"共 **{len(proposals)}** 条建议（`applied=false`，人确认后按建议手动改代码）。",
        ]
    return "\n".join(lines) + "\n"


def _run_code_patcher(
    proposals: list[dict[str, Any]],
    *,
    repo_root: str | Path,
    min_confidence: float,
    patch_multi_ref: bool,
) -> Any:
    """惰性加载 selfheal.reporting.code_patcher 并执行白名单补丁（缺包优雅降级）。"""
    src_dir = str(ROOT / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    try:
        from selfheal.reporting.code_patcher import apply_proposals
    except ImportError:
        warn_annotation(
            "未安装 selfheal / libcst，--apply-patches 已自动降级为纯 Markdown 建议模式"
        )
        return type(
            "_FallbackPatchReport",
            (),
            {
                "libcst_available": False,
                "applied_files": (),
                "results": (),
                "applied": [],
                "skipped": [],
                "multi_ref_items": [],
            },
        )()

    report = apply_proposals(
        proposals,
        repo_root=repo_root,
        min_confidence=min_confidence,
        patch_multi_ref=patch_multi_ref,
    )
    if not report.libcst_available:
        warn_annotation(
            "未安装 libcst（pip install -e '.[patch]'），--apply-patches 已降级为纯 Markdown 建议模式"
        )
    return report


def _run_gh(args: list[str], timeout_s: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout_s)


def has_open_pr(label: str) -> bool:
    """已有该标签的 open PR → True（防重复开）。gh 不可用按 False 处理（由 create 兜底报错）。"""
    try:
        result = _run_gh(["pr", "list", "--label", label, "--state", "open", "--json", "number"])
    except Exception:  # noqa: BLE001 - gh 缺失/超时：按无 open PR 处理
        logger.warning("gh pr list 失败（按无 open PR 处理）", exc_info=True)
        return False
    return result.returncode == 0 and result.stdout.strip() not in ("", "[]")


def create_draft_pr(head_branch: str, title: str, body: str, label: str) -> bool:
    """调 gh 开草稿 PR（best-effort：失败记 warning 返回 False，不抛）。"""
    try:
        result = _run_gh(
            [
                "pr",
                "create",
                "--draft",
                "--head",
                head_branch,
                "--title",
                title,
                "--body",
                body,
                "--label",
                label,
            ]
        )
        if result.returncode != 0:
            logger.warning("gh pr create 失败：%s", (result.stderr or "")[:300])
            return False
        return True
    except Exception:  # noqa: BLE001 - gh 缺失/网络失败不炸 CI
        logger.warning("gh pr create 异常（best-effort 忽略）", exc_info=True)
        return False


def _commit_and_push_patches(
    repo_root: str | Path,
    applied_files: tuple[str, ...] | list[str],
    head_branch: str,
    run_url: str = "",
) -> bool:
    """将已应用的 LibCST 白名单补丁文件提交并推送到 head_branch（best-effort，不炸流水线）。"""
    if not applied_files:
        return True
    cwd = str(Path(repo_root).resolve())
    try:
        add_res = subprocess.run(
            ["git", "add", "--", *applied_files],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=30.0,
        )
        if add_res.returncode != 0:
            logger.warning("git add 补丁文件失败：%s", (add_res.stderr or "")[:300])
            return False
        suffix = f" ({run_url})" if run_url else ""
        msg = f"chore(selfheal): 自动应用 LibCST 白名单定位器补丁（{len(applied_files)} 文件）{suffix}"
        commit_res = subprocess.run(
            ["git", "commit", "-m", msg],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=30.0,
        )
        if commit_res.returncode != 0:
            logger.warning("git commit 补丁文件失败：%s", (commit_res.stderr or "")[:300])
            return False
        push_res = subprocess.run(
            ["git", "push", "--force-with-lease", "origin", f"HEAD:{head_branch}"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=60.0,
        )
        if push_res.returncode != 0:
            logger.warning("git push 补丁分支失败：%s", (push_res.stderr or "")[:300])
            return False
        return True
    except Exception:  # noqa: BLE001
        logger.warning("提交/推送自动补丁异常", exc_info=True)
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="修复建议自动开草稿 PR")
    parser.add_argument("--proposals-dir", default="reports/fix-proposals")
    parser.add_argument("--head-branch", default="selfheal/proposals")
    parser.add_argument("--label", default="selfheal-proposal")
    parser.add_argument("--run-url", default="", help="触发本次运行的 CI 链接（写进 PR 标题摘要）")
    parser.add_argument(
        "--apply-patches",
        action="store_true",
        default=False,
        help="启用 LibCST 白名单补丁修改本地代码（缺 libcst 自动降级为纯 Markdown 建议）",
    )
    parser.add_argument(
        "--commit-patches",
        action="store_true",
        default=False,
        help="配合 --apply-patches：将已修改的白名单 .py 补丁文件 git commit 并推送至 --head-branch",
    )
    parser.add_argument(
        "--patch-multi-ref",
        action="store_true",
        default=False,
        help="多引用常量（模块内 >=2 处引用）显式改写失效调用点，原常量保持不动",
    )
    parser.add_argument(
        "--min-confidence",
        type=float,
        default=0.80,
        help="自动应用代码补丁的最低置信度门槛（默认 0.80）",
    )
    parser.add_argument(
        "--repo-root",
        default=str(ROOT),
        help="代码仓库根目录（用于路径穿越防线与补丁读写）",
    )
    args = parser.parse_args(argv)

    proposals = load_proposals(args.proposals_dir)
    if not proposals:
        print("无修复建议产物，跳过开 PR（exit 0）")
        return 0

    # 先查重再改盘：已有同名标签 open PR 时直接短路，绝不在本地工作区留下未提交脏改动
    if has_open_pr(args.label):
        print(f"已存在标签 [{args.label}] 的 open PR，跳过重复创建（exit 0）")
        return 0

    patch_report = None
    if args.apply_patches:
        patch_report = _run_code_patcher(
            proposals,
            repo_root=args.repo_root,
            min_confidence=args.min_confidence,
            patch_multi_ref=args.patch_multi_ref,
        )
        applied_files = tuple(getattr(patch_report, "applied_files", ()) or ())
        if (
            args.commit_patches
            and applied_files
            and not _commit_and_push_patches(
                args.repo_root, applied_files, args.head_branch, args.run_url
            )
        ):
            warn_annotation(
                f"LibCST 补丁文件提交/推送至 {args.head_branch} 失败，草稿 PR 正文仍保留 Diff 预览"
            )

    suffix = f"（run: {args.run_url}）" if args.run_url else ""
    title = f"🔧 自愈修复建议人审清单（{len(proposals)} 条）{suffix}".strip()
    body = build_pr_body(proposals, patch_report=patch_report)

    ok = create_draft_pr(args.head_branch, title, body, args.label)
    if not ok:
        # 开 PR 失败仍 exit 0（人审链路的产物已上传 artifact，不炸流水线），但
        # "建议产出了却从没开成 PR"必须冒泡——此前只有日志 + 一行 print。
        warn_annotation(
            f"草稿 PR 创建失败（gh 不可用 / 权限不足 / 网络失败）：{len(proposals)} 条修复建议"
            "仍在 reports/fix-proposals 产物中，请人工核对"
        )
        print("草稿 PR 创建失败（已忽略，退出码保持 0）")
        return 0
    print("草稿 PR 已创建（草稿态，绝不自动合并）")
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())

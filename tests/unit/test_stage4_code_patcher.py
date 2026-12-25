# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""阶段 4 单元测试（P1-3）：白名单 LibCST 补丁引擎与 propose_pr 集成。"""

from __future__ import annotations

import builtins
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import propose_pr  # noqa: E402

from selfheal.config import Settings
from selfheal.contracts import LocatorSpec
from selfheal.engine.base_page import BasePage
from selfheal.plugin.healing_page import HealingPage
from selfheal.reporting import code_patcher
from selfheal.reporting.code_patcher import apply_proposals

pytestmark = pytest.mark.unit

_requires_libcst = pytest.mark.skipif(
    not code_patcher.is_libcst_available(),
    reason="未安装可选依赖 libcst（pip install -e '.[patch]'）",
)


def _proposal(
    file_rel: str,
    line: int,
    orig: str,
    new: str,
    *,
    verified: bool = True,
    confidence: float = 0.95,
    locator_kind: str = "css",
    locator_spec: dict | None = None,
    **extra,
) -> dict:
    data = {
        "created_at": "2026-12-19T10:00:00+00:00",
        "original_selector": orig,
        "new_selector": new,
        "strategy": "heuristic",
        "confidence": confidence,
        "page_url": "file:///demo",
        "root_cause": "not_found",
        "verified": verified,
        "applied": False,
        "locator_kind": locator_kind,
        "defined_at": {"file": file_rel, "line": line, "function": "act", "class_name": "Demo"},
        "invoked_at": {"file": file_rel, "line": line, "function": "act", "class_name": "Demo"},
    }
    if locator_spec is not None:
        data["locator_spec"] = locator_spec
    data.update(extra)
    return data


# --- 1. 同类型替换与注释/格式保留 ---


@_requires_libcst
def test_same_kind_literal_update_preserves_comments_and_kwargs(tmp_path):
    src = (
        "class LoginPage:\n"
        "    def submit(self):\n"
        "        # 保留这条中文注释\n"
        '        self.locator("#submit-old", description="登录按钮", fallback="#fb").click()\n'
    )
    target = tmp_path / "tests" / "pages" / "login.py"
    target.parent.mkdir(parents=True)
    target.write_text(src, encoding="utf-8")

    report = apply_proposals(
        [_proposal("tests/pages/login.py", 4, "#submit-old", '[data-testid="submit-v2"]')],
        repo_root=tmp_path,
    )
    assert report.libcst_available is True
    assert report.applied_files == ("tests/pages/login.py",)
    assert report.results[0].status == "applied"
    assert report.results[0].action == "same_kind_update"

    updated = target.read_text(encoding="utf-8")
    assert "# 保留这条中文注释" in updated
    assert (
        """self.locator('[data-testid="submit-v2"]', description="登录按钮", fallback="#fb").click()"""
        in updated
    )


# --- 2. 跨类型白名单迁移（消费 locator_spec + 运行期零 TypeError） ---


@_requires_libcst
def test_cross_kind_rewrite_strips_semantic_kwargs_and_executes_zero_typeerror(tmp_path):
    src = (
        "class OrderPage(BasePage):\n"
        "    url = 'file:///order'\n"
        "    def confirm(self):\n"
        "        return self.get_by_role(\n"
        '            "button",\n'
        '            name="确认下单",\n'
        "            exact=True,\n"
        "            level=2,\n"
        '            description="下单按钮",\n'
        '            fallback="#fb-order",\n'
        "        ).native\n"
    )
    target = tmp_path / "tests" / "pages" / "order.py"
    target.parent.mkdir(parents=True)
    target.write_text(src, encoding="utf-8")

    spec = LocatorSpec.create(
        "role", "button", options={"name": "确认下单", "exact": True, "level": 2}
    )
    # 注意：多行调用的 f_lineno 落在中间行（第 6 行）依然能凭区间包含精确命中
    prop = _proposal(
        "tests/pages/order.py",
        6,
        spec.canonical_selector(),
        '[data-testid="order-submit"]',
        locator_kind="role",
        locator_spec={
            "kind": spec.kind,
            "value": spec.value,
            "options": dict(spec.options),
            "chain": [],
        },
    )
    report = apply_proposals([prop], repo_root=tmp_path)
    assert report.results[0].status == "applied"
    assert report.results[0].action == "cross_kind_rewrite"

    updated = target.read_text(encoding="utf-8")
    assert "get_by_role" not in updated
    assert "exact=" not in updated and "name=" not in updated and "level=" not in updated
    assert (
        """self.locator('[data-testid="order-submit"]', description="下单按钮", fallback="#fb-order").native"""
        in updated
    )

    # 运行期零 TypeError 验证：真正 exec 改写后代码并经 HealingPage.locator 执行
    class _RawPage:
        def __init__(self):
            self.seen: list[tuple[str, dict]] = []

        def locator(self, selector: str, **kwargs):
            self.seen.append((selector, kwargs))
            return f"RAW({selector})"

    ns = {"BasePage": BasePage}
    exec(compile(updated, str(target), "exec"), ns)
    raw_page = _RawPage()
    hpage = HealingPage(raw_page, Settings(), enabled_override=False)
    pom = ns["OrderPage"](hpage)
    res = pom.confirm()
    assert res == 'RAW([data-testid="order-submit"])'
    assert raw_page.seen == [('[data-testid="order-submit"]', {})]


@_requires_libcst
def test_cross_kind_missing_locator_spec_is_conservatively_skipped(tmp_path):
    """缺 locator_spec 的跨类型旧提案绝不拿规范串硬比对，必须返回 missing_locator_spec。"""
    src = 'def act(page):\n    page.get_by_role("button", name="提交", exact=True).click()\n'
    target = tmp_path / "tests" / "test_old.py"
    target.parent.mkdir(parents=True)
    target.write_text(src, encoding="utf-8")

    prop = _proposal(
        "tests/test_old.py",
        2,
        'role:"button"[exact=true,name="提交"]',
        "#new-btn",
        locator_kind="role",
        locator_spec=None,
    )
    report = apply_proposals([prop], repo_root=tmp_path)
    assert report.results[0].status == "skipped"
    assert report.results[0].reason == "missing_locator_spec"
    assert target.read_text(encoding="utf-8") == src


# --- 3. 完整链式修饰、动态参数、规范前缀与安全防线 ---


@pytest.mark.parametrize(
    ("code_line", "expected_reason", "kind", "spec"),
    [
        (
            'page.get_by_role("button", name="删除").filter(has_text="订单1").click()',
            "has_filter_chain",
            "role",
            {"kind": "role", "value": "button", "options": {"name": "删除"}, "chain": []},
        ),
        (
            'page.locator(".item").nth(0).click()',
            "chained_locator_call",
            "css",
            None,
        ),
        (
            'page.locator(".item").first.click()',
            "chained_locator_call",
            "css",
            None,
        ),
        (
            'page.locator(".item").last.click()',
            "chained_locator_call",
            "css",
            None,
        ),
        (
            'page.locator(".item").and_(page.locator(".active")).click()',
            "chained_locator_call",
            "css",
            None,
        ),
        (
            'page.locator(".item").or_(page.locator(".alt")).click()',
            "chained_locator_call",
            "css",
            None,
        ),
        (
            'page.locator(".card").get_by_role("button", name="删除").click()',
            "chained_locator_call",
            "role",
            {"kind": "role", "value": "button", "options": {"name": "删除"}, "chain": []},
        ),
        (
            'page.locator(".item", has_text="订单").click()',
            "locator_has_filter_kwargs",
            "css",
            None,
        ),
        (
            'page.locator(f"#btn-{idx}").click()',
            "complex_or_dynamic_arg",
            "css",
            None,
        ),
        (
            'page.locator("#" + prefix).click()',
            "complex_or_dynamic_arg",
            "css",
            None,
        ),
        (
            'page.get_by_role("button", name=re.compile(r"提交")).click()',
            "complex_or_dynamic_arg",
            "role",
            {
                "kind": "role",
                "value": "button",
                "options": {"name": {"__regex__": "提交", "flags": 0}},
                "chain": [],
            },
        ),
        (
            'page.get_by_role("button", name="提交", custom_flag=1).click()',
            "unsupported_kwargs_or_star_args",
            "role",
            {"kind": "role", "value": "button", "options": {"name": "提交"}, "chain": []},
        ),
    ],
)
@_requires_libcst
def test_conservative_skip_matrix(tmp_path, code_line, expected_reason, kind, spec):
    src = f"import re\ndef act(page, idx=1, prefix='x'):\n    {code_line}\n"
    target = tmp_path / "tests" / "test_skip.py"
    target.parent.mkdir(parents=True)
    target.write_text(src, encoding="utf-8")

    orig = ".item" if kind == "css" else 'role:"button"[name="删除"]'
    prop = _proposal("tests/test_skip.py", 3, orig, "#healed", locator_kind=kind, locator_spec=spec)
    report = apply_proposals([prop], repo_root=tmp_path)
    assert report.results[0].status == "skipped"
    assert report.results[0].reason == expected_reason
    assert target.read_text(encoding="utf-8") == src


@_requires_libcst
def test_gates_reject_unverified_low_conf_canonical_prefix_and_path_traversal(tmp_path):
    target = tmp_path / "tests" / "t.py"
    target.parent.mkdir(parents=True)
    target.write_text('def f(page):\n    page.locator("#old").click()\n', encoding="utf-8")
    fw = tmp_path / "src" / "selfheal" / "internal.py"
    fw.parent.mkdir(parents=True)
    fw.write_text('def f(page):\n    page.locator("#old").click()\n', encoding="utf-8")

    props = [
        _proposal("tests/t.py", 2, "#old", "#new", verified=False),
        _proposal("tests/t.py", 2, "#old", "#new", confidence=0.79),
        _proposal("tests/t.py", 2, "#old", 'role:"button"[name="提交"]'),
        _proposal("../outside.py", 2, "#old", "#new"),
        _proposal("src/selfheal/internal.py", 2, "#old", "#new"),
    ]
    report = apply_proposals(props, repo_root=tmp_path, min_confidence=0.80)
    assert [r.reason for r in report.results] == [
        "not_verified",
        "low_confidence",
        "canonical_selector_not_executable",
        "unsafe_or_missing_target_file",
        "unsafe_or_missing_target_file",
    ]
    assert report.applied_files == ()


# --- 4. 单模块常量引用计数：单引用更新 / 多引用默认跳过与 --patch-multi-ref / import 跳过 ---


@_requires_libcst
def test_single_ref_module_constant_ignores_shadowed_param_and_updates_in_place(tmp_path):
    src = (
        'SUBMIT_BTN: str = "#submit-old"  # 登录按钮\n'
        "def submit(page):\n"
        "    page.locator(SUBMIT_BTN).click()\n"
        "def other(page, SUBMIT_BTN):\n"
        "    page.locator(SUBMIT_BTN).click()\n"
    )
    target = tmp_path / "tests" / "test_mod_const.py"
    target.parent.mkdir(parents=True)
    target.write_text(src, encoding="utf-8")

    report = apply_proposals(
        [_proposal("tests/test_mod_const.py", 3, "#submit-old", "#submit-v2")],
        repo_root=tmp_path,
    )
    assert report.results[0].status == "applied"
    assert report.results[0].action == "constant_update"
    assert report.results[0].constant_name == "SUBMIT_BTN"
    assert [r.line for r in report.results[0].constant_refs] == [3]

    updated = target.read_text(encoding="utf-8")
    assert (
        "SUBMIT_BTN: str = '#submit-v2'  # 登录按钮" in updated
        or 'SUBMIT_BTN: str = "#submit-v2"' in updated
    )
    assert "page.locator(SUBMIT_BTN).click()" in updated


@_requires_libcst
def test_single_ref_class_constant_updates_in_place(tmp_path):
    src = (
        "class LoginPage:\n"
        '    SUBMIT_BTN = "#submit-old"\n'
        "    def submit(self):\n"
        "        self.locator(self.SUBMIT_BTN, description='登录').click()\n"
    )
    target = tmp_path / "tests" / "test_cls_const.py"
    target.parent.mkdir(parents=True)
    target.write_text(src, encoding="utf-8")

    report = apply_proposals(
        [_proposal("tests/test_cls_const.py", 4, "#submit-old", '[data-testid="login-ok"]')],
        repo_root=tmp_path,
    )
    assert report.results[0].status == "applied"
    assert report.results[0].action == "constant_update"
    assert report.results[0].constant_name == "LoginPage.SUBMIT_BTN"
    updated = target.read_text(encoding="utf-8")
    assert """    SUBMIT_BTN = '[data-testid="login-ok"]'""" in updated


@_requires_libcst
def test_multi_ref_constant_default_skips_with_lines_and_opt_in_patches_callsite(tmp_path):
    src = (
        "class AdminPage:\n"
        '    SUBMIT_BTN = "#submit-old"\n'
        "    def submit_a(self):\n"
        "        self.locator(self.SUBMIT_BTN).click()\n"
        "    def submit_b(self):\n"
        "        self.locator(self.SUBMIT_BTN).click()\n"
    )
    target = tmp_path / "tests" / "test_multi.py"
    target.parent.mkdir(parents=True)
    target.write_text(src, encoding="utf-8")

    prop = _proposal("tests/test_multi.py", 4, "#submit-old", "#submit-v2")

    # 默认模式：保守跳过 + 列出单模块全部引用行号（4 与 6）
    r_default = apply_proposals([prop], repo_root=tmp_path, patch_multi_ref=False)
    assert r_default.results[0].status == "skipped"
    assert r_default.results[0].reason == "multi_ref_constant"
    assert r_default.results[0].constant_name == "AdminPage.SUBMIT_BTN"
    assert [ref.line for ref in r_default.results[0].constant_refs] == [4, 6]
    assert target.read_text(encoding="utf-8") == src

    # 显式 --patch-multi-ref：共享常量保持不变，仅改写第 4 行失效调用点
    r_optin = apply_proposals([prop], repo_root=tmp_path, patch_multi_ref=True)
    assert r_optin.results[0].status == "applied"
    assert r_optin.results[0].action == "multi_ref_callsite_update"
    assert [ref.line for ref in r_optin.results[0].constant_refs] == [4, 6]
    updated_lines = target.read_text(encoding="utf-8").splitlines()
    assert updated_lines[1] == '    SUBMIT_BTN = "#submit-old"'
    assert "#submit-v2" in updated_lines[3]
    assert "self.SUBMIT_BTN" in updated_lines[5]


@_requires_libcst
def test_imported_and_dynamic_constants_strictly_skipped_even_with_patch_multi_ref(tmp_path):
    src = (
        "from other_mod import EXT_BTN\n"
        'DYN_BTN = "#" + "old"\n'
        "def f(page):\n"
        "    page.locator(EXT_BTN).click()\n"
        "    page.locator(DYN_BTN).click()\n"
    )
    target = tmp_path / "tests" / "test_ext.py"
    target.parent.mkdir(parents=True)
    target.write_text(src, encoding="utf-8")

    props = [
        _proposal("tests/test_ext.py", 4, "#ext-old", "#ext-new"),
        _proposal("tests/test_ext.py", 5, "#old", "#dyn-new"),
    ]
    report = apply_proposals(props, repo_root=tmp_path, patch_multi_ref=True)
    assert [r.status for r in report.results] == ["skipped", "skipped"]
    assert [r.reason for r in report.results] == [
        "imported_or_dynamic_constant",
        "imported_or_dynamic_constant",
    ]
    assert target.read_text(encoding="utf-8") == src


# --- 5. 同文件多补丁零行号漂移 + ast.parse 语法失败回滚 ---


@_requires_libcst
def test_same_file_multiple_patches_descending_order_no_line_drift(tmp_path):
    src = (
        "def flow(page):\n"
        "    page.get_by_role(\n"
        '        "button",\n'
        '        name="第一步",\n'
        "        exact=True,\n"
        '        description="首步按钮",\n'
        "    ).click()\n"
        '    page.locator("#step2-old").click()\n'
    )
    target = tmp_path / "tests" / "test_flow.py"
    target.parent.mkdir(parents=True)
    target.write_text(src, encoding="utf-8")

    spec1 = LocatorSpec.create("role", "button", options={"name": "第一步", "exact": True})
    props = [
        _proposal(
            "tests/test_flow.py",
            2,
            spec1.canonical_selector(),
            "#step1-new",
            locator_kind="role",
            locator_spec={
                "kind": "role",
                "value": "button",
                "options": {"name": "第一步", "exact": True},
                "chain": [],
            },
        ),
        _proposal("tests/test_flow.py", 8, "#step2-old", "#step2-new"),
    ]
    report = apply_proposals(props, repo_root=tmp_path)
    assert [r.status for r in report.results] == ["applied", "applied"]
    updated = target.read_text(encoding="utf-8")
    assert "page.locator('#step1-new', description=\"首步按钮\").click()" in updated
    assert "#step2-new" in updated


@_requires_libcst
def test_ast_parse_failure_rolls_back_without_writing_disk(tmp_path, monkeypatch):
    src = 'def f(page):\n    page.locator("#old").click()\n'
    target = tmp_path / "tests" / "test_syntax.py"
    target.parent.mkdir(parents=True)
    target.write_text(src, encoding="utf-8")

    monkeypatch.setattr(code_patcher, "_apply_planned_edit", lambda *a, **k: "def broken(:\n")
    report = apply_proposals(
        [_proposal("tests/test_syntax.py", 2, "#old", "#new")],
        repo_root=tmp_path,
    )
    assert report.results[0].status == "skipped"
    assert report.results[0].reason == "syntax_check_failed"
    assert report.applied_files == ()
    assert target.read_text(encoding="utf-8") == src


@_requires_libcst
def test_duplicate_conflict_and_cross_kind_constant_skip(tmp_path):
    """重复提案去重、同槽位冲突全跳过、语义常量参数保守跳过。"""
    src = (
        'TID = "old-tid"\n'
        "def act(page):\n"
        '    page.locator("#dup-old").click()\n'
        '    page.locator("#conflict-old").click()\n'
        "    page.get_by_test_id(TID).click()\n"
    )
    target = tmp_path / "tests" / "test_edge.py"
    target.parent.mkdir(parents=True)
    target.write_text(src, encoding="utf-8")

    props = [
        _proposal("tests/test_edge.py", 3, "#dup-old", "#dup-new"),
        _proposal("tests/test_edge.py", 3, "#dup-old", "#dup-new"),
        _proposal("tests/test_edge.py", 4, "#conflict-old", "#c1"),
        _proposal("tests/test_edge.py", 4, "#conflict-old", "#c2"),
        _proposal(
            "tests/test_edge.py",
            5,
            'testid:"old-tid"',
            '[data-testid="new-tid"]',
            locator_kind="testid",
            locator_spec={"kind": "testid", "value": "old-tid", "options": {}, "chain": []},
        ),
    ]
    report = apply_proposals(props, repo_root=tmp_path)
    assert [(r.status, r.reason) for r in report.results] == [
        ("applied", "applied"),
        ("skipped", "duplicate_proposal"),
        ("skipped", "conflicting_proposals"),
        ("skipped", "conflicting_proposals"),
        ("skipped", "cross_kind_constant_arg"),
    ]
    updated = target.read_text(encoding="utf-8")
    assert "#dup-new" in updated
    assert "#conflict-old" in updated
    assert "page.get_by_test_id(TID).click()" in updated


# --- 6. 缺 libcst 优雅降级 & propose_pr --apply-patches 闭环 + Trace 隔离 ---


@_requires_libcst
def test_propose_pr_apply_patches_and_trace_isolation(tmp_path, monkeypatch):
    src = (
        "class PageObj:\n"
        '    SHARED = "#shared-old"\n'
        "    def a(self):\n"
        "        self.locator(self.SHARED).click()\n"
        "    def b(self):\n"
        "        self.locator(self.SHARED).click()\n"
        "    def single(self):\n"
        '        self.locator("#one-old").click()\n'
    )
    pom_file = tmp_path / "tests" / "pom.py"
    pom_file.parent.mkdir(parents=True)
    pom_file.write_text(src, encoding="utf-8")

    pdir = tmp_path / "proposals"
    pdir.mkdir()
    # 故意混入 trace_path 校验 load_proposals 强制剥离
    (pdir / "p1.json").write_text(
        json.dumps(
            _proposal(
                "tests/pom.py", 8, "#one-old", "#one-new", trace_path="reports/traces/secret.zip"
            )
        ),
        encoding="utf-8",
    )
    (pdir / "p2.json").write_text(
        json.dumps(_proposal("tests/pom.py", 4, "#shared-old", "#shared-new")),
        encoding="utf-8",
    )

    captured = {}
    monkeypatch.setattr(propose_pr, "has_open_pr", lambda label: False)

    def _fake_create(head, title, body, label):
        captured["body"] = body
        return True

    monkeypatch.setattr(propose_pr, "create_draft_pr", _fake_create)

    rc = propose_pr.main(
        ["--proposals-dir", str(pdir), "--apply-patches", "--repo-root", str(tmp_path)]
    )
    assert rc == 0
    assert "#one-new" in pom_file.read_text(encoding="utf-8")
    assert 'SHARED = "#shared-old"' in pom_file.read_text(encoding="utf-8")

    body = captured["body"]
    assert "自动代码补丁（LibCST 白名单）" in body
    assert "多引用常量人工核对清单" in body
    assert "当前模块内" in body
    assert "tests/pom.py:4" in body and "tests/pom.py:6" in body
    assert "secret.zip" not in body and "trace_path" not in body


def test_propose_pr_degrades_to_markdown_when_libcst_missing(tmp_path, monkeypatch, capsys):
    """屏蔽 libcst 模拟无 patch 依赖环境：输出 ::warning:: 并退回纯 Markdown 草稿 PR（exit 0）。"""
    pdir = tmp_path / "proposals"
    pdir.mkdir()
    (pdir / "p1.json").write_text(
        json.dumps(_proposal("tests/pom.py", 2, "#old", "#new")),
        encoding="utf-8",
    )

    real_import = builtins.__import__

    def _block_libcst(name, *args, **kwargs):
        if name == "libcst" or name.startswith("libcst."):
            raise ImportError("No module named 'libcst'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _block_libcst)
    monkeypatch.delitem(sys.modules, "libcst", raising=False)
    monkeypatch.setattr(propose_pr, "has_open_pr", lambda label: False)
    captured = {}
    monkeypatch.setattr(
        propose_pr,
        "create_draft_pr",
        lambda head, title, body, label: captured.update(body=body) or True,
    )

    rc = propose_pr.main(
        ["--proposals-dir", str(pdir), "--apply-patches", "--repo-root", str(tmp_path)]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "::warning::" in out and "libcst" in out
    assert "已自动降级为纯 Markdown 建议模式" in captured["body"]

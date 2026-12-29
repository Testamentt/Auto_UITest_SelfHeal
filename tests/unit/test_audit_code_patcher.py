# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""LibCST 代码补丁引擎审计修复单测（P0-2 / P0-3 / P0-4 / P1-4 / P2-2）。"""

from __future__ import annotations

from pathlib import Path

import pytest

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
        "created_at": "2026-12-28T00:00:00+00:00",
        "original_selector": orig,
        "new_selector": new,
        "strategy": "heuristic",
        "confidence": confidence,
        "page_url": "file:///demo",
        "root_cause": "not_found",
        "verified": verified,
        "applied": False,
        "locator_kind": locator_kind,
        "defined_at": {"file": file_rel, "line": line, "function": "act", "class_name": "Page"},
        "invoked_at": {"file": file_rel, "line": line, "function": "act", "class_name": "Page"},
    }
    if locator_spec is not None:
        data["locator_spec"] = locator_spec
    data.update(extra)
    return data


def _write(tmp_path: Path, rel: str, content: str) -> Path:
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


# --- P0-2：line_shifts 顺序坐标变换与 target_line 原行号保真 ---


@_requires_libcst
def test_p0_2_multiple_multiline_constant_shifts_sequential_coords_and_target_line(tmp_path):
    """连续两次多行常量缩行分别位于中间调用点上方与下方时，中间调用点仍准确命中且报告保留原行号。"""
    src = (
        "CONST_A = (\n"  # 1
        '    "#a"\n'  # 2
        '    "-old"\n'  # 3
        ")\n"  # 4
        "def f1(page):\n"  # 5
        '    page.locator("#mid-old").click()\n'  # 6
        "CONST_B = (\n"  # 7
        '    "#b"\n'  # 8
        '    "-old"\n'  # 9
        ")\n"  # 10
        "def f2(page):\n"  # 11
        "    page.locator(CONST_B).click()\n"  # 12
        "def f3(page):\n"  # 13
        "    page.locator(CONST_A).click()\n"  # 14
    )
    target = _write(tmp_path, "tests/multi_shift.py", src)

    props = [
        _proposal("tests/multi_shift.py", 14, "#a-old", "#a-new", proposal_id="p-a"),
        _proposal("tests/multi_shift.py", 12, "#b-old", "#b-new", proposal_id="p-b"),
        _proposal("tests/multi_shift.py", 6, "#mid-old", "#mid-new", proposal_id="p-mid"),
    ]
    report = apply_proposals(props, repo_root=tmp_path)

    assert [r.status for r in report.results] == ["applied", "applied", "applied"]
    # target_line 必须严格保留原文件行号，不得漂移为工作源码中的 9 或 3
    assert [r.target_line for r in report.results] == [14, 12, 6]

    updated = target.read_text(encoding="utf-8")
    assert "CONST_A = '#a-new'" in updated
    assert "CONST_B = '#b-new'" in updated
    assert "page.locator('#mid-new').click()" in updated


@_requires_libcst
def test_p0_2_skipped_result_after_earlier_shift_preserves_original_target_line(tmp_path):
    """前序多行改写缩减行数后，后续被跳过的提案仍须在 PatchResult.target_line 报告原行号。"""
    src = (
        "TOP = (\n"  # 1
        '    "#top"\n'  # 2
        '    "-old"\n'  # 3
        ")\n"  # 4
        "def act(page):\n"  # 5
        '    page.locator("#chained").first.click()\n'  # 6
        "    page.locator(TOP).click()\n"  # 7
    )
    _write(tmp_path, "tests/shift_skip.py", src)

    props = [
        _proposal("tests/shift_skip.py", 7, "#top-old", "#top-new"),
        _proposal("tests/shift_skip.py", 6, "#chained", "#chained-new"),
    ]
    report = apply_proposals(props, repo_root=tmp_path)
    assert [(r.status, r.reason, r.target_line) for r in report.results] == [
        ("applied", "applied", 7),
        ("skipped", "chained_locator_call", 6),
    ]


# --- P0-3：_is_assignment_target 与 _MutationFinder 解包 Element / StarredElement ---


@pytest.mark.parametrize(
    "mutation_line",
    [
        'self.BTN, self.X = "#mut", "x"',
        '[self.X, *self.BTN] = ["x", "#mut"]',
        '(a, (self.BTN, b)) = (1, ("#mut", 2))',
        "del self.BTN, self.X",
        "del [self.X, self.BTN]",
    ],
)
@_requires_libcst
def test_p0_3_unpacked_assign_and_del_mutations_block_patching(tmp_path, mutation_line):
    """元组/列表/星号解包赋值与多目标 del 均须识别为属性重赋值并拦截改写。"""
    src = (
        "class P:\n"
        '    BTN = "#old"\n'
        "    def mutate(self):\n"
        f"        {mutation_line}\n"
        "    def click_btn(self):\n"
        "        self.locator(self.BTN).click()\n"
    )
    target = _write(tmp_path, "tests/unpack_mut.py", src)

    report = apply_proposals(
        [_proposal("tests/unpack_mut.py", 6, "#old", "#new")],
        repo_root=tmp_path,
    )
    assert report.results[0].status == "skipped"
    assert report.results[0].reason == "reassigned_constant"
    assert target.read_text(encoding="utf-8") == src


@_requires_libcst
def test_p0_3_is_assignment_target_handles_element_and_distinguishes_rhs(tmp_path):
    """解包左值应判定为赋值目标，而右侧元组/列表中的读取仍应计为读引用。"""
    import libcst as cst
    from libcst.metadata import MetadataWrapper, ParentNodeProvider

    src = (
        "class P:\n"
        '    BTN = "#old"\n'
        "    def f(self):\n"
        '        self.BTN, self.X = "#a", "#b"\n'
        "        [self.Y, *self.BTN] = [1, 2]\n"
        "        del self.BTN, self.X\n"
        "        a, b = self.BTN, self.X\n"
        "        return [self.BTN]\n"
    )
    wrapper = MetadataWrapper(cst.parse_module(src))
    parents = wrapper.resolve(ParentNodeProvider)
    hits: list[bool] = []

    class _Scan(cst.CSTVisitor):
        def visit_Attribute(self, node):
            if node.attr.value == "BTN":
                hits.append(code_patcher._is_assignment_target(cst, node, parents))
            return True

    wrapper.visit(_Scan())
    # 前 3 处为解包左值/多目标 del（True），后 2 处为右值元组与列表读取（False）
    assert hits == [True, True, True, False, False]


# --- P0-4：类常量安全扫描 3 处盲区 ---


@pytest.mark.parametrize(
    "class_body",
    [
        '    BTN = "#old"\n    if True:\n        BTN = "#alt"\n',
        '    BTN = "#old"\n    try:\n        BTN = "#try"\n    except Exception:\n        pass\n',
        '    BTN = "#old"\n    for _ in range(1):\n        BTN = "#loop"\n',
        '    if True:\n        BTN = "#old"\n',
        '    BTN = "#old"\n    BTN += "-v2"\n',
        '    BTN = "#old"\n    del BTN\n',
    ],
)
@_requires_libcst
def test_p0_4_class_body_branch_loop_try_augassign_del_reassigned(tmp_path, class_body):
    """类体内条件/异常/循环块重赋值、非顶层定义、增强赋值或删除一律判 reassigned_constant。"""
    src = f"class P:\n{class_body}    def act(self):\n        self.locator(self.BTN).click()\n"
    target = _write(tmp_path, "tests/cls_branch.py", src)
    call_line = len(src.splitlines())

    report = apply_proposals(
        [_proposal("tests/cls_branch.py", call_line, "#old", "#new")],
        repo_root=tmp_path,
    )
    assert report.results[0].status == "skipped"
    assert report.results[0].reason == "reassigned_constant"
    assert target.read_text(encoding="utf-8") == src


@_requires_libcst
def test_p0_4_method_local_same_name_does_not_block_class_constant(tmp_path):
    """方法体内的同名局部变量赋值不影响类常量本身，单引用类常量应正常更新。"""
    src = (
        "class P:\n"
        '    BTN = "#old"\n'
        "    def helper(self):\n"
        '        BTN = "#local-only"\n'
        "        return BTN\n"
        "    def act(self):\n"
        "        self.locator(self.BTN).click()\n"
    )
    target = _write(tmp_path, "tests/cls_local.py", src)

    report = apply_proposals(
        [_proposal("tests/cls_local.py", 7, "#old", "#new")],
        repo_root=tmp_path,
    )
    assert report.results[0].status == "applied"
    assert report.results[0].action == "constant_update"
    assert "BTN = '#new'" in target.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "extra_member",
    [
        "    def helper(self, sel=BTN):\n        return sel\n",
        "    @dec(BTN)\n    def helper(self):\n        pass\n",
        "    def helper(self, sel: BTN):\n        return sel\n",
        "    def helper(self) -> BTN:\n        return ''\n",
        "    fn = lambda x=BTN: x\n",
    ],
)
@_requires_libcst
def test_p0_4_method_default_decorator_annotation_bare_refs_counted(tmp_path, extra_member):
    """类体内方法默认参数、装饰器、类型注解与 Lambda 默认值中的裸名 BTN 均须计入类常量引用。"""
    src = (
        "def dec(x):\n"
        "    return lambda f: f\n"
        "class P:\n"
        '    BTN = "#old"\n'
        f"{extra_member}"
        "    def act(self):\n"
        "        self.locator(self.BTN).click()\n"
    )
    target = _write(tmp_path, "tests/cls_sig_ref.py", src)
    call_line = len(src.splitlines())

    report = apply_proposals(
        [_proposal("tests/cls_sig_ref.py", call_line, "#old", "#new")],
        repo_root=tmp_path,
    )
    assert report.results[0].status == "skipped"
    assert report.results[0].reason == "multi_ref_constant"
    assert len(report.results[0].constant_refs) >= 2
    assert target.read_text(encoding="utf-8") == src


@_requires_libcst
def test_p0_4_method_body_bare_name_param_name_and_outer_class_decorator_not_counted(tmp_path):
    """类外部装饰器、形参名与方法体裸名不属于该类体作用域，不误计为类常量多引用。"""
    src = (
        'BTN = "#module-global"\n'
        "def dec(x):\n"
        "    return lambda c: c\n"
        "@dec(BTN)\n"
        "class P:\n"
        '    BTN = "#old"\n'
        "    def helper(self, BTN=1):\n"
        "        return BTN\n"
        "    def act(self):\n"
        "        self.locator(self.BTN).click()\n"
    )
    target = _write(tmp_path, "tests/cls_non_ref.py", src)

    report = apply_proposals(
        [_proposal("tests/cls_non_ref.py", 10, "#old", "#new")],
        repo_root=tmp_path,
    )
    assert report.results[0].status == "applied"
    assert report.results[0].action == "constant_update"
    assert "    BTN = '#new'" in target.read_text(encoding="utf-8")
    assert 'BTN = "#module-global"' in target.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "tail_code",
    [
        "class Sub(Base):\n    def mut(self):\n        self.BTN = '#sub'\n",
        (
            "class Sub(Base):\n    pass\n"
            "class Grand(Sub):\n    @classmethod\n    def mut(cls):\n        cls.BTN = '#g'\n"
        ),
        "class Sub(Base):\n    pass\nSub.BTN = '#sub-cls'\n",
        "p = Base()\np.BTN = '#inst'\n",
        "class Sub(Base):\n    pass\ns = Sub()\ns.BTN, x = '#sub-inst', 1\n",
        "p: Base = make_base()\ndel p.BTN\n",
    ],
)
@_requires_libcst
def test_p0_4_subclass_and_module_instance_mutations_blocked(tmp_path, tail_code):
    """子类 self/cls 篡改、子类属性篡改及同模块实例属性篡改/删除均须判 reassigned_constant。"""
    src = (
        "class Base:\n"
        '    BTN = "#old"\n'
        "    def act(self):\n"
        "        self.locator(self.BTN).click()\n"
        f"{tail_code}"
    )
    target = _write(tmp_path, "tests/sub_inst_mut.py", src)

    report = apply_proposals(
        [_proposal("tests/sub_inst_mut.py", 4, "#old", "#new")],
        repo_root=tmp_path,
    )
    assert report.results[0].status == "skipped"
    assert report.results[0].reason == "reassigned_constant"
    assert target.read_text(encoding="utf-8") == src


@_requires_libcst
def test_p0_4_unrelated_and_nested_non_subclass_mutations_do_not_block(tmp_path):
    """无关类或嵌套辅助类中的同名 self.BTN 赋值不得误拦截目标类常量。"""
    src = (
        "class Base:\n"
        '    BTN = "#old"\n'
        "    class InnerHelper:\n"
        "        def mut(self):\n"
        '            self.BTN = "#inner"\n'
        "    def act(self):\n"
        "        self.locator(self.BTN).click()\n"
        "class Unrelated:\n"
        "    def mut(self):\n"
        '        self.BTN = "#other"\n'
    )
    target = _write(tmp_path, "tests/unrelated_mut.py", src)

    report = apply_proposals(
        [_proposal("tests/unrelated_mut.py", 7, "#old", "#new")],
        repo_root=tmp_path,
    )
    assert report.results[0].status == "applied"
    assert report.results[0].action == "constant_update"
    assert "    BTN = '#new'" in target.read_text(encoding="utf-8")


# --- P1-4：非 UTF-8 容错、写盘 OSError 隔离、CST 解析缓存、链式优先级 ---


@_requires_libcst
def test_p1_4_non_utf8_file_marks_file_read_error_without_aborting_batch(tmp_path):
    """非 UTF-8 编码目标文件应标记 file_read_error，且不影响同批其余文件正常应用补丁。"""
    bad = tmp_path / "tests" / "bad_utf8.py"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_bytes(b"\xff\xfe\x80\x81")

    good = _write(
        tmp_path,
        "tests/good.py",
        'def act(page):\n    page.locator("#old").click()\n',
    )

    report = apply_proposals(
        [
            _proposal("tests/bad_utf8.py", 1, "#x", "#y"),
            _proposal("tests/good.py", 2, "#old", "#new"),
        ],
        repo_root=tmp_path,
    )
    assert [(r.status, r.reason) for r in report.results] == [
        ("skipped", "file_read_error"),
        ("applied", "applied"),
    ]
    assert report.applied_files == ("tests/good.py",)
    assert "page.locator('#new').click()" in good.read_text(encoding="utf-8")


@_requires_libcst
def test_p1_4_atomic_write_oserror_marks_file_write_error_and_preserves_other_files(
    tmp_path, monkeypatch
):
    """单文件原子写盘发生 OSError 时仅将该文件已应用项记为 file_write_error，其余文件不受影响。"""
    fa = _write(
        tmp_path,
        "tests/a.py",
        (
            "def act(page):\n"
            '    page.locator("#a-old").click()\n'
            '    page.locator("#a-chain").first.click()\n'
        ),
    )
    fb = _write(
        tmp_path,
        "tests/b.py",
        'def act(page):\n    page.locator("#b-old").click()\n',
    )

    real_write = code_patcher._atomic_write_text

    def _flaky_write(target: Path, content: str) -> None:
        if target.name == "a.py":
            raise PermissionError("simulated read-only file")
        real_write(target, content)

    monkeypatch.setattr(code_patcher, "_atomic_write_text", _flaky_write)

    report = apply_proposals(
        [
            _proposal("tests/a.py", 2, "#a-old", "#a-new"),
            _proposal("tests/a.py", 3, "#a-chain", "#a-chain-new"),
            _proposal("tests/b.py", 2, "#b-old", "#b-new"),
        ],
        repo_root=tmp_path,
    )
    assert [(r.status, r.reason) for r in report.results] == [
        ("skipped", "file_write_error"),
        ("skipped", "chained_locator_call"),
        ("applied", "applied"),
    ]
    assert report.applied_files == ("tests/b.py",)
    assert "#a-old" in fa.read_text(encoding="utf-8")
    assert "page.locator('#b-new').click()" in fb.read_text(encoding="utf-8")


@_requires_libcst
def test_p1_4_cst_parse_cache_skips_reparse_when_working_source_unchanged(tmp_path, monkeypatch):
    """同一源码在多条连续跳过提案间必须复用 CST 解析缓存，仅在源码真正变更后重解析。"""
    import libcst as cst

    src = (
        "def act(page):\n"
        '    page.locator("#hit-1").click()\n'  # 2
        '    page.locator("#skip-1").first.click()\n'  # 3
        '    page.locator("#skip-2").last.click()\n'  # 4
        '    page.locator("#hit-2").click()\n'  # 5
    )
    _write(tmp_path, "tests/cache_demo.py", src)

    parse_calls = 0
    real_parse = cst.parse_module

    def _counting_parse(source: str, *args, **kwargs):
        nonlocal parse_calls
        parse_calls += 1
        return real_parse(source, *args, **kwargs)

    monkeypatch.setattr(cst, "parse_module", _counting_parse)

    # 降序执行顺序：line 5(applied) -> line 4(skipped) -> line 3(skipped) -> line 2(applied)
    # 预期解析次数：初始解析 1 次（供 snapshot + line 5），line 5 改写后解析 1 次（供 line 4/3/2 复用）= 共 2 次
    report = apply_proposals(
        [
            _proposal("tests/cache_demo.py", 2, "#hit-1", "#hit-1-new"),
            _proposal("tests/cache_demo.py", 3, "#skip-1", "#skip-1-new"),
            _proposal("tests/cache_demo.py", 4, "#skip-2", "#skip-2-new"),
            _proposal("tests/cache_demo.py", 5, "#hit-2", "#hit-2-new"),
        ],
        repo_root=tmp_path,
    )
    assert [r.status for r in report.results] == ["applied", "skipped", "skipped", "applied"]
    assert parse_calls == 2


@_requires_libcst
def test_p1_4_unrelated_chained_call_on_same_line_does_not_mask_multi_ref_constant(tmp_path):
    """同行靠前的无关链式 locator 调用不得抢先返回 chained_locator_call 掩盖真正命中的 multi_ref_constant。"""
    src = (
        'SHARED_BTN = "#submit-old"\n'
        "def act(page):\n"
        '    page.locator(".other").first.is_visible() and page.locator(SHARED_BTN).click()\n'
        "def other(page):\n"
        "    page.locator(SHARED_BTN).click()\n"
    )
    _write(tmp_path, "tests/same_line_chain.py", src)

    report = apply_proposals(
        [_proposal("tests/same_line_chain.py", 3, "#submit-old", "#submit-new")],
        repo_root=tmp_path,
    )
    res = report.results[0]
    assert res.status == "skipped"
    assert res.reason == "multi_ref_constant"
    assert res.constant_name == "SHARED_BTN"
    assert [ref.line for ref in res.constant_refs] == [3, 5]


@_requires_libcst
def test_p1_4_unrelated_chained_semantic_call_does_not_mask_matching_semantic_skip(tmp_path):
    """同行靠前的无关链式语义调用不得掩盖后方真正匹配提案的跳过原因。"""
    src = (
        "def act(page):\n"
        '    page.get_by_role("link", name="其他").first.is_visible() '
        'and page.get_by_role("button", name="提交", custom_flag=1).click()\n'
    )
    _write(tmp_path, "tests/same_line_sem.py", src)

    report = apply_proposals(
        [
            _proposal(
                "tests/same_line_sem.py",
                2,
                'role:"button"[name="提交"]',
                "#submit-v2",
                locator_kind="role",
                locator_spec={"kind": "role", "value": "button", "options": {"name": "提交"}},
            )
        ],
        repo_root=tmp_path,
    )
    assert report.results[0].status == "skipped"
    assert report.results[0].reason == "unsupported_kwargs_or_star_args"


# --- P2-2：get_by_alt_text / get_by_title 与同类型语义定位器风格保真 ---


@pytest.mark.parametrize(
    ("code_line", "kind", "spec", "new_sel", "expected_snippet"),
    [
        (
            'page.get_by_test_id("old-id", description="登录").click()',
            "testid",
            {"kind": "testid", "value": "old-id", "options": {}, "chain": []},
            '[data-testid="new-id"]',
            "page.get_by_test_id('new-id', description=\"登录\").click()",
        ),
        (
            'page.get_by_test_id("old-id").click()',
            "testid",
            {"kind": "testid", "value": "old-id", "options": {}, "chain": []},
            "[data-testid='new-single']",
            "page.get_by_test_id('new-single').click()",
        ),
        (
            'page.get_by_text("旧文案").click()',
            "text",
            {"kind": "text", "value": "旧文案", "options": {}, "chain": []},
            'text="新文案"',
            "page.get_by_text('新文案').click()",
        ),
        (
            'page.get_by_text("旧文案", exact=True).click()',
            "text",
            {"kind": "text", "value": "旧文案", "options": {"exact": True}, "chain": []},
            "text='新文案'",
            "page.get_by_text('新文案', exact=True).click()",
        ),
        (
            'page.get_by_placeholder("旧提示").click()',
            "placeholder",
            {"kind": "placeholder", "value": "旧提示", "options": {}, "chain": []},
            '[placeholder="新提示"]',
            "page.get_by_placeholder('新提示').click()",
        ),
        (
            'page.get_by_placeholder("旧提示").click()',
            "placeholder",
            {"kind": "placeholder", "value": "旧提示", "options": {}, "chain": []},
            'input[placeholder="新提示"]',
            "page.get_by_placeholder('新提示').click()",
        ),
        (
            'page.get_by_alt_text("旧海报").click()',
            "alt_text",
            {"kind": "alt_text", "value": "旧海报", "options": {}, "chain": []},
            '[alt="新海报"]',
            "page.get_by_alt_text('新海报').click()",
        ),
        (
            'page.get_by_alt_text("旧海报").click()',
            "alt_text",
            {"kind": "alt_text", "value": "旧海报", "options": {}, "chain": []},
            'img[alt="新海报"]',
            "page.get_by_alt_text('新海报').click()",
        ),
        (
            'page.get_by_title("旧标题").click()',
            "title",
            {"kind": "title", "value": "旧标题", "options": {}, "chain": []},
            '[title="新标题"]',
            "page.get_by_title('新标题').click()",
        ),
    ],
)
@_requires_libcst
def test_p2_2_same_kind_semantic_style_preservation(
    tmp_path, code_line, kind, spec, new_sel, expected_snippet
):
    """等价简单选择器应原地更新同类型语义定位器主参，保留 get_by_* 语义 API 风格。"""
    src = f"def act(page):\n    {code_line}\n"
    target = _write(tmp_path, "tests/sem_keep.py", src)

    report = apply_proposals(
        [
            _proposal(
                "tests/sem_keep.py",
                2,
                f'{kind}:"{spec["value"]}"',
                new_sel,
                locator_kind=kind,
                locator_spec=spec,
            )
        ],
        repo_root=tmp_path,
    )
    assert report.results[0].status == "applied"
    assert report.results[0].action == "same_kind_update"
    assert expected_snippet in target.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("code_line", "kind", "spec", "new_sel", "expected_snippet"),
    [
        (
            'page.get_by_test_id("old-id").click()',
            "testid",
            {"kind": "testid", "value": "old-id", "options": {}, "chain": []},
            'button[data-testid="new-id"]',
            """page.locator('button[data-testid="new-id"]').click()""",
        ),
        (
            'page.get_by_placeholder("旧提示").click()',
            "placeholder",
            {"kind": "placeholder", "value": "旧提示", "options": {}, "chain": []},
            'input.primary[placeholder="新提示"]',
            """page.locator('input.primary[placeholder="新提示"]').click()""",
        ),
        (
            'page.get_by_alt_text("旧海报", exact=True, description="海报").click()',
            "alt_text",
            {"kind": "alt_text", "value": "旧海报", "options": {"exact": True}, "chain": []},
            "#banner-v2",
            """page.locator('#banner-v2', description="海报").click()""",
        ),
        (
            'page.get_by_title("旧标题", exact=True, description="关闭").click()',
            "title",
            {"kind": "title", "value": "旧标题", "options": {"exact": True}, "chain": []},
            '[data-testid="close-v2"]',
            """page.locator('[data-testid="close-v2"]', description="关闭").click()""",
        ),
    ],
)
@_requires_libcst
def test_p2_2_non_equivalent_and_alt_title_css_fallback_to_cross_kind_rewrite(
    tmp_path, code_line, kind, spec, new_sel, expected_snippet
):
    """含额外标签/类约束或跨类型 CSS 选择器时回退到 cross_kind_rewrite，并正确支持 alt_text / title。"""
    src = f"def act(page):\n    {code_line}\n"
    target = _write(tmp_path, "tests/sem_cross.py", src)

    report = apply_proposals(
        [
            _proposal(
                "tests/sem_cross.py",
                2,
                f'{kind}:"{spec["value"]}"',
                new_sel,
                locator_kind=kind,
                locator_spec=spec,
            )
        ],
        repo_root=tmp_path,
    )
    assert report.results[0].status == "applied"
    assert report.results[0].action == "cross_kind_rewrite"
    updated = target.read_text(encoding="utf-8")
    assert expected_snippet in updated
    assert "exact=" not in updated


@_requires_libcst
def test_p2_2_canonical_alt_text_and_title_prefixes_rejected(tmp_path):
    """alt_text: 与 title: 规范前缀严禁作为可执行选择器写入业务代码。"""
    _write(tmp_path, "tests/pfx.py", 'def act(page):\n    page.locator("#old").click()\n')

    report = apply_proposals(
        [
            _proposal("tests/pfx.py", 2, "#old", 'alt_text:"海报"'),
            _proposal("tests/pfx.py", 2, "#old", 'title:"关闭"'),
        ],
        repo_root=tmp_path,
    )
    assert [(r.status, r.reason) for r in report.results] == [
        ("skipped", "canonical_selector_not_executable"),
        ("skipped", "canonical_selector_not_executable"),
    ]

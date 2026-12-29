# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""单元测试：不依赖浏览器与网络。"""

import pytest

from selfheal.config import Settings, load_settings
from selfheal.knowledge.schema import RepairCase
from selfheal.knowledge.store import KnowledgeStore

pytestmark = pytest.mark.unit  # 测试分层配套约定


def test_default_settings(tmp_path):
    settings = load_settings(tmp_path / "nonexistent.yaml")
    assert isinstance(settings, Settings)
    assert settings.healing.strategy_order[0] == "heuristic"
    assert settings.healing.knowledge_first is True


def test_knowledge_store_roundtrip():
    store = KnowledgeStore()
    case = RepairCase(
        original_selector="#old-btn",
        new_selector="button.submit",
        strategy="heuristic",
        confidence=0.9,
        page_url="https://example.com",
    )
    store.add_repair(case)
    found = store.find_repair("#old-btn")
    assert found is not None
    assert found.new_selector == "button.submit"

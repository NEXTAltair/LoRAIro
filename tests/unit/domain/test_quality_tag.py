"""品質タグ解決・挿入ヘルパー (ADR 0119, #1765) のテスト。"""

import pytest

from lorairo.domain.quality_tag import prepend_quality_tag, resolve_quality_tag

pytestmark = pytest.mark.unit


def test_resolve_quality_tag_picks_label_of_named_model() -> None:
    """指定モデル名に一致する score_label を返し、無ければ None を返す。"""
    labels = [
        {"model": "aesthetic_shadow_v1", "label": "aesthetic"},
        {"model": "pony_v7_aesthetic", "label": "score_7"},
    ]

    assert resolve_quality_tag(labels, "pony_v7_aesthetic") == "score_7"
    assert resolve_quality_tag(labels, "missing_model") is None


def test_resolve_quality_tag_ignores_empty_or_non_string_labels() -> None:
    """空文字や文字列以外のラベルは無視する。"""
    labels = [
        {"model": "pony_v7_aesthetic", "label": ""},
        {"model": "other_model", "label": None},
    ]

    assert resolve_quality_tag(labels, "pony_v7_aesthetic") is None
    assert resolve_quality_tag(labels, "other_model") is None


def test_prepend_quality_tag() -> None:
    """品質タグが指定されれば先頭に挿入し、None なら元の順序のまま新しいリストを返す。"""
    original = ["mychar", "1girl"]

    assert prepend_quality_tag(original, "score_7") == ["score_7", "mychar", "1girl"]
    result_none = prepend_quality_tag(["1girl"], None)
    assert result_none == ["1girl"]
    assert prepend_quality_tag(original, None) is not original

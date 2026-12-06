"""タグの出所による絞り込み (ADR 0118, #1760) のテスト。"""

import pytest

from lorairo.domain.tag_source import filter_tags_by_source

pytestmark = pytest.mark.unit

_TAGS = [
    {"tag": "a", "model_id": 1},
    {"tag": "b", "model_id": 2},
    {"tag": "c", "model_id": 3},
    {"tag": "d", "model_id": None},
    {"tag": "e"},
]


def test_none_returns_every_row_in_order() -> None:
    """出所を指定しない (None) ときは出所不明の行も含め、全行を元の順序で返す。"""
    assert filter_tags_by_source(_TAGS, None) == _TAGS


def test_none_returns_a_new_list() -> None:
    """None でも入力と別のリストを返し、呼び出し側の変更が元に波及しない。"""
    result = filter_tags_by_source(_TAGS, None)

    assert result is not _TAGS


def test_keeps_only_listed_sources() -> None:
    """指定した出所の行だけが残り、順序は保たれる。"""
    assert [t["tag"] for t in filter_tags_by_source(_TAGS, {3, 1})] == ["a", "c"]


def test_rows_without_model_id_never_match() -> None:
    """model_id が None または無い行は、どの出所を指定しても残らない。"""
    assert filter_tags_by_source(_TAGS, {1, 2, 3}) == _TAGS[:3]


def test_empty_selection_removes_everything() -> None:
    """空の集合を指定すると全行が除かれる。"""
    assert filter_tags_by_source(_TAGS, frozenset()) == []

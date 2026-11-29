"""StagingTagAggregationService のユニットテスト（Issue #945）。

TDD: テストを先に書き、RED → GREEN → REFACTOR サイクルで実装する。
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from lorairo.services.staging_tag_aggregation import (
    StagingTagAggregationService,
    TagCount,
)

pytestmark = [pytest.mark.unit]


# ---------------------------------------------------------------------------
# テスト補助
# ---------------------------------------------------------------------------


def _make_service(
    tag_rows: list[tuple[int, str, bool | None]],
) -> StagingTagAggregationService:
    """StagingTagAggregationService をモック DB でインスタンス化する。

    Args:
        tag_rows: ``_load_tags_for_images`` が返す (image_id, tag, is_edited_manually) のリスト。
                  soft-reject 済み行は呼び出し元で除外済み（このメソッドは有効タグのみ返す）。

    Returns:
        モック DB を持つ StagingTagAggregationService。
    """
    db_manager = MagicMock()
    svc = StagingTagAggregationService(db_manager)
    svc._load_tags_for_images = MagicMock(return_value=tag_rows)  # type: ignore[method-assign]
    return svc


# ---------------------------------------------------------------------------
# TagCount データクラス
# ---------------------------------------------------------------------------


class TestTagCount:
    def test_fields_accessible(self) -> None:
        tc = TagCount(tag="smile", count=5, manual=False)
        assert tc.tag == "smile"
        assert tc.count == 5
        assert tc.manual is False

    def test_manual_flag_true(self) -> None:
        tc = TagCount(tag="custom_tag", count=1, manual=True)
        assert tc.manual is True


# ---------------------------------------------------------------------------
# aggregate - 件数降順・タグ名昇順ソート
# ---------------------------------------------------------------------------


class TestAggregateSorting:
    def test_sorted_by_count_descending(self) -> None:
        """件数降順で返すこと。"""
        rows: list[tuple[int, str, bool | None]] = [
            (1, "rare_tag", False),
            (1, "common_tag", False),
            (2, "common_tag", False),
            (3, "common_tag", False),
        ]
        svc = _make_service(rows)
        result = svc.aggregate([1, 2, 3])

        assert result[0].tag == "common_tag"
        assert result[0].count == 3
        assert result[1].tag == "rare_tag"
        assert result[1].count == 1

    def test_same_count_sorted_by_tag_name_ascending(self) -> None:
        """同数タグはタグ名昇順（安定ソート）で返すこと。"""
        rows: list[tuple[int, str, bool | None]] = [
            (1, "zebra", False),
            (2, "apple", False),
            (3, "mango", False),
        ]
        svc = _make_service(rows)
        result = svc.aggregate([1, 2, 3])

        assert [tc.tag for tc in result] == ["apple", "mango", "zebra"]

    def test_mixed_count_and_name_sort(self) -> None:
        """件数 2 のタグが 1 件のタグより先に来ること。同数はタグ名昇順。"""
        rows: list[tuple[int, str, bool | None]] = [
            (1, "beta", False),
            (1, "alpha", False),
            (2, "alpha", False),
        ]
        svc = _make_service(rows)
        result = svc.aggregate([1, 2])

        assert result[0].tag == "alpha"
        assert result[0].count == 2
        assert result[1].tag == "beta"
        assert result[1].count == 1


# ---------------------------------------------------------------------------
# aggregate - manual フラグ集約
# ---------------------------------------------------------------------------


class TestAggregateManualFlag:
    def test_manual_true_if_any_image_has_manual(self) -> None:
        """1 画像でも is_edited_manually=True ならば manual=True になること。"""
        rows: list[tuple[int, str, bool | None]] = [
            (1, "smile", True),  # 画像 1 は手動
            (2, "smile", False),  # 画像 2 は非手動
        ]
        svc = _make_service(rows)
        result = svc.aggregate([1, 2])

        assert len(result) == 1
        assert result[0].tag == "smile"
        assert result[0].manual is True

    def test_manual_false_if_no_image_is_manual(self) -> None:
        """全画像が is_edited_manually=False / None なら manual=False になること。"""
        rows: list[tuple[int, str, bool | None]] = [
            (1, "smile", False),
            (2, "smile", None),
        ]
        svc = _make_service(rows)
        result = svc.aggregate([1, 2])

        assert result[0].tag == "smile"
        assert result[0].manual is False

    def test_manual_none_treated_as_false(self) -> None:
        """is_edited_manually=None は False 扱いになること。"""
        rows: list[tuple[int, str, bool | None]] = [
            (1, "tag_a", None),
        ]
        svc = _make_service(rows)
        result = svc.aggregate([1])

        assert result[0].manual is False


# ---------------------------------------------------------------------------
# aggregate - 基本的な集計
# ---------------------------------------------------------------------------


class TestAggregateBasic:
    def test_empty_image_ids_returns_empty(self) -> None:
        """image_ids が空リストなら空リストを返すこと。"""
        svc = _make_service([])
        result = svc.aggregate([])
        assert result == []

    def test_single_image_single_tag(self) -> None:
        rows: list[tuple[int, str, bool | None]] = [(1, "smile", False)]
        svc = _make_service(rows)
        result = svc.aggregate([1])

        assert len(result) == 1
        assert result[0].tag == "smile"
        assert result[0].count == 1

    def test_multiple_images_count_per_tag(self) -> None:
        """タグの出現画像数を正しく集計すること。"""
        rows: list[tuple[int, str, bool | None]] = [
            (1, "smile", False),
            (2, "smile", False),
            (3, "smile", False),
            (1, "hair", False),
            (2, "hair", False),
        ]
        svc = _make_service(rows)
        result = svc.aggregate([1, 2, 3])

        tag_map = {tc.tag: tc.count for tc in result}
        assert tag_map["smile"] == 3
        assert tag_map["hair"] == 2

    def test_returns_list_of_tagcount(self) -> None:
        rows: list[tuple[int, str, bool | None]] = [(1, "smile", False)]
        svc = _make_service(rows)
        result = svc.aggregate([1])
        assert all(isinstance(tc, TagCount) for tc in result)


# ---------------------------------------------------------------------------
# aggregate - N+1 回避（バルク呼び出し確認）
# ---------------------------------------------------------------------------


class TestAggregateNoPlusOneQuery:
    def test_bulk_load_called_once_regardless_of_image_count(self) -> None:
        """多数の画像があっても _load_tags_for_images は1回だけ呼ばれること（N+1 禁止）。"""
        db_manager = MagicMock()
        svc = StagingTagAggregationService(db_manager)
        many_rows: list[tuple[int, str, bool | None]] = [(i, "tag", False) for i in range(100)]
        svc._load_tags_for_images = MagicMock(return_value=many_rows)  # type: ignore[method-assign]

        image_ids = list(range(100))
        svc.aggregate(image_ids)

        # DB アクセスが1回だけであること
        assert svc._load_tags_for_images.call_count == 1
        # 正しい image_ids を渡していること
        svc._load_tags_for_images.assert_called_once_with(image_ids)

    def test_bulk_load_called_once_for_images_with_tag(self) -> None:
        """images_with_tag も _load_tags_for_images は1回だけ呼ばれること。"""
        db_manager = MagicMock()
        svc = StagingTagAggregationService(db_manager)
        rows: list[tuple[int, str, bool | None]] = [
            (1, "smile", False),
            (2, "smile", False),
            (3, "hair", False),
        ]
        svc._load_tags_for_images = MagicMock(return_value=rows)  # type: ignore[method-assign]

        image_ids = [1, 2, 3]
        svc.images_with_tag(image_ids, "smile")

        assert svc._load_tags_for_images.call_count == 1
        svc._load_tags_for_images.assert_called_once_with(image_ids)


# ---------------------------------------------------------------------------
# images_with_tag
# ---------------------------------------------------------------------------


class TestImagesWithTag:
    def test_returns_image_ids_with_tag(self) -> None:
        """指定タグを非 reject で持つ画像 ID のみ返すこと。"""
        rows: list[tuple[int, str, bool | None]] = [
            (1, "smile", False),
            (2, "smile", False),
            (3, "hair", False),
        ]
        svc = _make_service(rows)
        result = svc.images_with_tag([1, 2, 3], "smile")

        assert sorted(result) == [1, 2]

    def test_tag_not_found_returns_empty(self) -> None:
        rows: list[tuple[int, str, bool | None]] = [
            (1, "hair", False),
        ]
        svc = _make_service(rows)
        result = svc.images_with_tag([1], "smile")
        assert result == []

    def test_empty_image_ids_returns_empty(self) -> None:
        svc = _make_service([])
        result = svc.images_with_tag([], "smile")
        assert result == []

    def test_no_duplicate_image_ids(self) -> None:
        """同一画像にタグが複数行あっても重複しないこと。"""
        rows: list[tuple[int, str, bool | None]] = [
            (1, "smile", False),
            (1, "smile", True),  # 同じ画像・同じタグで2行
        ]
        svc = _make_service(rows)
        result = svc.images_with_tag([1], "smile")

        # image_id の重複がないこと
        assert result.count(1) == 1


# ---------------------------------------------------------------------------
# aggregate - 複数モデル由来タグの重複除去
# ---------------------------------------------------------------------------


class TestAggregateDeduplication:
    def test_same_tag_from_multiple_models_counted_once_per_image(self) -> None:
        """同一画像の同タグが複数モデルから登録されていても画像1枚として数えること。"""
        rows: list[tuple[int, str, bool | None]] = [
            (1, "1girl", False),  # model A
            (1, "1girl", True),  # model B（同一画像・同一タグ）
        ]
        svc = _make_service(rows)
        result = svc.aggregate([1])

        assert len(result) == 1
        assert result[0].tag == "1girl"
        assert result[0].count == 1  # 画像1枚なので count=1
        assert result[0].manual is True  # いずれかのモデルで manual なので True

    def test_cross_image_no_dedup(self) -> None:
        """異なる画像の同タグは重複除去されず正しく集計されること。"""
        rows: list[tuple[int, str, bool | None]] = [
            (1, "smile", False),
            (1, "smile", False),  # 同画像・同タグ（2モデル）→ 除去
            (2, "smile", False),  # 別画像
        ]
        svc = _make_service(rows)
        result = svc.aggregate([1, 2])

        assert len(result) == 1
        assert result[0].tag == "smile"
        assert result[0].count == 2  # 画像1・画像2 の各1カウント


# ---------------------------------------------------------------------------
# _load_tags_for_images - チャンク分割
# ---------------------------------------------------------------------------


class TestLoadTagsChunking:
    def test_chunks_large_image_id_lists(self) -> None:
        """_CHUNK_SIZE を超える image_ids をチャンク分割してクエリを発行すること。"""
        from unittest.mock import MagicMock

        from lorairo.services.staging_tag_aggregation import _CHUNK_SIZE

        db_manager = MagicMock()
        svc = StagingTagAggregationService(db_manager)

        # セッションモック（コンテキストマネージャ対応）
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)
        mock_session.execute.return_value.all.return_value = []
        db_manager.image_repo.get_session.return_value = mock_session

        # _CHUNK_SIZE + 1 件の image_ids で 2 チャンクになること
        image_ids = list(range(_CHUNK_SIZE + 1))
        svc._load_tags_for_images(image_ids)

        assert mock_session.execute.call_count == 2

    def test_single_chunk_for_small_list(self) -> None:
        """_CHUNK_SIZE 以下の image_ids は 1 クエリのみ発行すること。"""
        from unittest.mock import MagicMock

        db_manager = MagicMock()
        svc = StagingTagAggregationService(db_manager)

        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)
        mock_session.execute.return_value.all.return_value = []
        db_manager.image_repo.get_session.return_value = mock_session

        image_ids = [1, 2, 3]
        svc._load_tags_for_images(image_ids)

        assert mock_session.execute.call_count == 1


# ---------------------------------------------------------------------------
# tag_ids_by_tag - 翻訳表示用の tag_id 対応 (#1685)
# ---------------------------------------------------------------------------


class TestTagIdsByTag:
    def _service_with_rows(self, rows: list[tuple[str, int | None]]):
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        db_manager = MagicMock()
        svc = StagingTagAggregationService(db_manager)
        mock_session = MagicMock()
        mock_session.__enter__ = MagicMock(return_value=mock_session)
        mock_session.__exit__ = MagicMock(return_value=False)
        mock_session.execute.return_value.all.return_value = [
            SimpleNamespace(tag=tag, tag_id=tag_id) for tag, tag_id in rows
        ]
        db_manager.image_repo.get_session.return_value = mock_session
        return svc, mock_session

    def test_maps_tag_to_first_tag_id(self) -> None:
        """タグ文字列ごとに最初の tag_id を返し、NULL は含めないこと。"""
        svc, _session = self._service_with_rows([("smile", 10), ("smile", 11), ("1girl", 3), ("odd", None)])
        assert svc.tag_ids_by_tag([1, 2]) == {"smile": 10, "1girl": 3}

    def test_empty_image_ids_skips_query(self) -> None:
        """image_ids が空ならクエリを発行しないこと。"""
        svc, session = self._service_with_rows([])
        assert svc.tag_ids_by_tag([]) == {}
        session.execute.assert_not_called()

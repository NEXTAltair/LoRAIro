"""
AI評価レーティングフィルタの完全統合テスト

SearchConditions → SearchCriteriaProcessor → ImageDatabaseManager → ImageRepository
の完全なデータフローを検証します。
"""

from unittest.mock import MagicMock, Mock

import pytest

from lorairo.database.db_manager import ImageDatabaseManager
from lorairo.database.filter_criteria import ImageFilterCriteria
from lorairo.database.repository.image import ImageRepository
from lorairo.services.search_criteria_processor import SearchCriteriaProcessor
from lorairo.services.search_models import SearchConditions


@pytest.fixture
def mock_repository():
    """モックRepository"""
    repo = Mock(spec=ImageRepository)
    repo.get_images_by_filter = Mock(return_value=([], 0))
    return repo


@pytest.fixture
def mock_db_manager(mock_repository):
    """モックManager（実際のRepositoryメソッド呼び出しを記録）"""
    manager = Mock(spec=ImageDatabaseManager)
    manager.repository = mock_repository

    # Managerの実際のメソッドを模倣
    def get_images_by_filter_wrapper(**kwargs):
        return mock_repository.get_images_by_filter(**kwargs)

    manager.get_images_by_filter = Mock(side_effect=get_images_by_filter_wrapper)
    return manager


@pytest.fixture
def criteria_processor(mock_db_manager):
    """SearchCriteriaProcessor（モックManagerを使用）"""
    return SearchCriteriaProcessor(mock_db_manager)


class TestAIRatingFilterIntegration:
    """AI評価レーティングフィルタ統合テスト"""

    def test_ai_rating_filter_complete_flow(self, criteria_processor, mock_repository):
        """SearchConditions から Repository までの完全なデータフロー"""
        # SearchConditions を作成
        conditions = SearchConditions(
            search_type="tags",
            keywords=["test"],
            tag_logic="and",
            ai_rating_filter="PG",
        )

        # SearchCriteriaProcessor 経由で検索実行
        _results, _count = criteria_processor.execute_search_with_filters(conditions)

        # Repository が正しいパラメータで呼ばれたことを確認
        mock_repository.get_images_by_filter.assert_called_once()
        call_kwargs = mock_repository.get_images_by_filter.call_args.kwargs

        # ImageFilterCriteria オブジェクトから値を確認
        criteria = call_kwargs.get("criteria")
        assert criteria is not None, "criteria should be passed"
        assert criteria.ai_rating_filter == "PG"
        # Issue #1681: GUI の検索は未設定の画像を除外する切替を持たない
        assert criteria.include_unrated is True

    def test_priority_based_filtering_flow(self, criteria_processor, mock_repository):
        """優先順位ベースフィルタリングの完全フロー"""
        # 両方のレーティングフィルタを指定
        conditions = SearchConditions(
            search_type="tags",
            keywords=["test"],
            tag_logic="and",
            rating_filter="PG",  # manual (優先)
            ai_rating_filter="R",  # AI (無視されるはず)
        )

        # 検索実行
        criteria_processor.execute_search_with_filters(conditions)

        # Repository が呼ばれたことを確認
        mock_repository.get_images_by_filter.assert_called_once()
        call_kwargs = mock_repository.get_images_by_filter.call_args.kwargs

        # ImageFilterCriteria オブジェクトから値を確認
        criteria = call_kwargs.get("criteria")
        assert criteria is not None
        assert criteria.manual_rating_filter == "PG"
        assert criteria.ai_rating_filter == "R"

    def test_gui_search_always_includes_unrated_and_nsfw_flow(self, criteria_processor, mock_repository):
        """Issue #1681: GUI の検索は「未設定を含める」/ NSFW 除外の切替を廃止し、常に含めて問い合わせる。

        repository の include_unrated=False の処理は TestManagerLayerParameterForwarding と
        repository の単体テストで引き続き確かめる。
        """
        conditions = SearchConditions(
            search_type="tags",
            keywords=["test"],
            tag_logic="and",
        )

        criteria_processor.execute_search_with_filters(conditions)

        mock_repository.get_images_by_filter.assert_called_once()
        call_kwargs = mock_repository.get_images_by_filter.call_args.kwargs

        criteria = call_kwargs.get("criteria")
        assert criteria is not None
        assert criteria.include_unrated is True
        assert criteria.include_nsfw is True

    def test_default_values_flow(self, criteria_processor, mock_repository):
        """デフォルト値の完全フロー"""
        # デフォルト値を使用
        conditions = SearchConditions(
            search_type="tags",
            keywords=["test"],
            tag_logic="and",
            # ai_rating_filter と include_unrated はデフォルト値
        )

        criteria_processor.execute_search_with_filters(conditions)

        mock_repository.get_images_by_filter.assert_called_once()
        call_kwargs = mock_repository.get_images_by_filter.call_args.kwargs

        criteria = call_kwargs.get("criteria")
        assert criteria is not None
        assert criteria.ai_rating_filter is None
        assert criteria.include_unrated is True

    def test_nsfw_and_ai_rating_interaction_flow(self, criteria_processor, mock_repository):
        """NSFW と AI レーティングフィルタの相互作用フロー"""
        conditions = SearchConditions(
            search_type="tags",
            keywords=["test"],
            tag_logic="and",
            ai_rating_filter="R",  # NSFW値
        )

        criteria_processor.execute_search_with_filters(conditions)

        mock_repository.get_images_by_filter.assert_called_once()
        call_kwargs = mock_repository.get_images_by_filter.call_args.kwargs

        criteria = call_kwargs.get("criteria")
        assert criteria is not None
        assert criteria.ai_rating_filter == "R"
        # Issue #1681: R / X / XXX を選んだ検索で NSFW 除外が掛かって 0 件にならない
        assert criteria.include_nsfw is True


class TestManagerLayerParameterForwarding:
    """Manager層のパラメータ転送テスト"""

    def test_manager_forwards_all_new_parameters(self, mock_repository):
        """Manager が criteria をそのまま Repository に転送"""
        # 実際のManager（モックRepositoryを使用）を作成
        from lorairo.services.configuration_service import ConfigurationService

        config_service = MagicMock(spec=ConfigurationService)
        manager = ImageDatabaseManager(
            config_service=config_service,
            image_repo=mock_repository,
        )

        # criteria を明示構築して呼び出す
        manager.get_images_by_filter(
            ImageFilterCriteria(
                tags=["test"],
                ai_rating_filter="PG",
                include_unrated=False,
            )
        )

        # Repository が正しいパラメータで呼ばれた
        mock_repository.get_images_by_filter.assert_called_once()

        # ImageFilterCriteria オブジェクトから値を確認
        # Managerは位置引数で渡すか、キーワード引数で渡すかを確認
        call_args = mock_repository.get_images_by_filter.call_args
        if call_args.kwargs:
            # キーワード引数で渡された場合
            criteria = call_args.kwargs.get("criteria")
        else:
            # 位置引数で渡された場合
            criteria = call_args.args[0] if call_args.args else None

        assert criteria is not None, (
            f"criteria should be passed, got args={call_args.args}, kwargs={call_args.kwargs}"
        )
        assert criteria.tags == ["test"]
        assert criteria.ai_rating_filter == "PG"
        assert criteria.include_unrated is False

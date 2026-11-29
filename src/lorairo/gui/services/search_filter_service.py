# src/lorairo/gui/services/search_filter_service.py

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from functools import partial
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import SQLAlchemyError

from ...database.db_manager import ImageDatabaseManager
from ...services.model_registry_protocol import (
    ModelRegistryServiceProtocol,
    NullModelRegistry,
)
from ...services.model_selection_service import ModelSelectionCriteria, ModelSelectionService
from ...services.search_condition_summary import describe_search_conditions
from ...services.search_criteria_processor import build_tag_resolver
from ...services.search_models import SearchConditions, ValidationResult
from ...services.search_review_status import apply_review_filter
from ...utils.log import logger

if TYPE_CHECKING:
    from ...database.filter_criteria import ImageFilterCriteria
    from ...database.repository.dataset import VersionSummary
    from ...services.annotation_review_service import AnnotationReviewService
    from ...services.annotation_review_store import AnnotationReviewStore


@dataclass
class AnnotationStatusCounts:
    """アノテーション状態カウント情報"""

    total: int = 0
    completed: int = 0
    error: int = 0

    @property
    def completion_rate(self) -> float:
        """完了率を取得"""
        if self.total == 0:
            return 0.0
        return (self.completed / self.total) * 100.0


class SearchFilterService:
    """GUI専用検索フィルターサービス(純化版・150行目標)

    責任:
    - UI入力の解析と変換
    - 検索条件プレビューの生成
    - GUI固有の設定データ提供
    - ビジネスロジックサービスとの統合
    """

    def __init__(
        self,
        db_manager: ImageDatabaseManager,
        model_selection_service: ModelSelectionService,
        model_registry: ModelRegistryServiceProtocol | None = None,
    ):
        """SearchFilterServiceを初期化(純化版)

        Args:
            db_manager: 件数見積もりと検索処理委譲に使うDBマネージャー
            model_selection_service: モデル選択サービス
            model_registry: モデルレジストリ(オプション)

        """
        self.db_manager = db_manager
        self.model_selection_service = model_selection_service
        self.model_registry = model_registry or NullModelRegistry()

        # 検索実行は SearchCriteriaProcessor を正規経路とし、GUI サービスは条件構築に寄せる。
        from ...services.search_criteria_processor import SearchCriteriaProcessor

        self.criteria_processor = SearchCriteriaProcessor(db_manager)

        # UI状態管理
        self.current_conditions: SearchConditions | None = None
        self._review_service: AnnotationReviewService | None = None
        self._review_store: AnnotationReviewStore | None = None

        logger.info("SearchFilterService (純化版) initialized with new service layer integration")

    def set_review_context(
        self, service: "AnnotationReviewService | None", store: "AnnotationReviewStore | None"
    ) -> None:
        """Set the context used by background warning count estimates."""
        self._review_service = service
        self._review_store = store

    def parse_search_input(self, input_text: str) -> tuple[list[str], list[str]]:
        """UI入力テキストの解析とキーワード抽出

        Args:
            input_text: ユーザー入力テキスト

        Returns:
            tuple[list[str], list[str]]: (通常キーワード, 除外キーワード)

        """
        if not input_text:
            return [], []

        # 基本的なキーワード分割(カンマ区切り、タグ内スペース保持)
        keywords: list[str] = []
        excluded_keywords: list[str] = []
        for raw_keyword in input_text.split(","):
            keyword = raw_keyword.strip()
            if not keyword:
                continue
            if keyword.startswith("-") and len(keyword) > 1:
                excluded_keywords.append(keyword[1:].strip())
            else:
                keywords.append(keyword)

        logger.debug(f"入力解析完了: '{input_text}' -> keywords={keywords}, excluded={excluded_keywords}")
        return keywords, excluded_keywords

    def create_search_conditions(
        self,
        search_type: str = "tags",
        keywords: list[str] | None = None,
        excluded_keywords: list[str] | None = None,
        tag_logic: str = "and",
        search_tags: bool | None = None,
        search_caption: bool | None = None,
        min_resolution: int | None = None,
        min_resolution_side: str = "short",
        date_filter_enabled: bool = False,
        date_range_start: datetime | None = None,
        date_range_end: datetime | None = None,
        only_untagged: bool = False,
        only_uncaptioned: bool = False,
        exclude_duplicates: bool = False,
        model_criteria: ModelSelectionCriteria | None = None,
        annotation_provider_filter: list[str] | None = None,
        annotation_function_filter: list[str] | None = None,
        rating_filter: str | list[str] | None = None,
        ai_rating_filter: str | list[str] | None = None,
        rating_combine: str = "and",
        score_min: float | None = None,
        score_max: float | None = None,
        manual_edit_filter: bool | None = None,
        reviewed_at_filter: str | None = None,
        error_state_filter: str | None = None,
        model_filter: list[str] | None = None,
        annotation_review_warnings_only: bool = False,
        generation_status: str | None = None,
        generation_tool: str | None = None,
        generation_model: str | None = None,
        generation_lora: str | None = None,
        generation_prompt: str | None = None,
        dataset_name: str | None = None,
        dataset_version_name: str | None = None,
    ) -> SearchConditions:
        """UIフォームデータからSearchConditionsオブジェクトを作成

        Args:
            各種UI入力パラメータ

        Returns:
            SearchConditions: 検索条件オブジェクト

        """
        conditions = SearchConditions(
            search_type=search_type,
            keywords=list(keywords) if keywords else [],
            search_tags=search_tags,
            search_caption=search_caption,
            excluded_keywords=list(excluded_keywords) if excluded_keywords else [],
            tag_logic=tag_logic,
            min_resolution=min_resolution,
            min_resolution_side=min_resolution_side,
            date_filter_enabled=date_filter_enabled,
            date_range_start=date_range_start,
            date_range_end=date_range_end,
            only_untagged=only_untagged,
            only_uncaptioned=only_uncaptioned,
            exclude_duplicates=exclude_duplicates,
            model_criteria=model_criteria,
            annotation_provider_filter=annotation_provider_filter,
            annotation_function_filter=annotation_function_filter,
            rating_filter=rating_filter,
            ai_rating_filter=ai_rating_filter,
            rating_combine=rating_combine,
            score_min=score_min,
            score_max=score_max,
            manual_edit_filter=manual_edit_filter,
            reviewed_at_filter=reviewed_at_filter,
            error_state_filter=error_state_filter,
            model_filter=model_filter,
            annotation_review_warnings_only=annotation_review_warnings_only,
            generation_status=generation_status,
            generation_tool=generation_tool,
            generation_model=generation_model,
            generation_lora=generation_lora,
            generation_prompt=generation_prompt,
            dataset_name=dataset_name,
            dataset_version_name=dataset_version_name,
        )

        self.current_conditions = conditions
        logger.debug(f"検索条件作成完了: {conditions}")
        return conditions

    def execute_search_with_filters(
        self, conditions: SearchConditions | None = None
    ) -> tuple[list[dict[str, Any]], int]:
        """検索条件に基づいて画像検索を実行する。

        Args:
            conditions: 検索条件。省略時は current_conditions または空条件 (全件検索) を使用する。

        Returns:
            tuple[list[dict[str, Any]], int]: (検索結果リスト, 総件数)
        """
        target_conditions = conditions or self.current_conditions or SearchConditions()
        return self.criteria_processor.execute_search_with_filters(target_conditions)

    def build_filter_criteria_factory(
        self, conditions: SearchConditions
    ) -> Callable[[], "ImageFilterCriteria"]:
        """検索条件を DB 層の条件へ変換する callable を返す (Issue #1661)。

        タグ語の翻訳解決はタグ DB を引くため、呼び出し (変換) は worker スレッドで行う前提にする。
        画面側だけで絞り込む条件 (重複除外・要確認) は含まない。データセット / 版はプロジェクトごとの
        ものなので、呼び出し側が外してから渡す (Issue #1681)。

        Args:
            conditions: 画面の入力から作った検索条件。

        Returns:
            呼ぶと ``ImageFilterCriteria`` を返す callable。
        """
        return partial(conditions.to_filter_criteria, tag_resolver=build_tag_resolver(self.db_manager))

    def create_search_preview(self, conditions: SearchConditions) -> str:
        """人間が読みやすい検索条件プレビューの生成

        Args:
            conditions: 検索条件

        Returns:
            str: プレビューテキスト

        """
        # 「効いている条件」の一覧と同じ対応表から文を作る (Issue #1681)
        preview_parts = [item.label for item in describe_search_conditions(conditions)]

        if not preview_parts:
            return "すべての画像"

        preview = " | ".join(preview_parts)
        logger.debug(f"プレビュー生成完了: {preview}")
        return preview

    def get_available_resolutions(self) -> list[str]:
        """UI選択肢用の利用可能解像度リストを取得（LoRA最適化版）

        Returns:
            list: 解像度選択肢リスト

        """
        return [
            "512x512",  # レガシーSD1.5
            "1024x1024",  # SDXL標準（メイン）
            "1280x720",  # 16:9横長
            "720x1280",  # 9:16縦長
            "1920x1080",  # フルHD
            "1536x1536",  # SDXL高解像度
        ]

    def validate_ui_inputs(self, inputs: dict[str, Any]) -> ValidationResult:
        """UI入力の妥当性検証

        Args:
            inputs: UI入力データ辞書

        Returns:
            ValidationResult: 検証結果

        """
        errors = []
        warnings = []

        # キーワード検証
        keywords = inputs.get("keywords", [])
        if not keywords and not any(
            [
                inputs.get("excluded_keywords"),
                inputs.get("only_untagged"),
                inputs.get("only_uncaptioned"),
                inputs.get("min_resolution"),
                inputs.get("date_filter_enabled"),
            ],
        ):
            warnings.append("検索条件が指定されていません。すべての画像が対象になります。")

        # 解像度検証は不要（固定選択肢のみ）

        # 日付範囲検証
        if inputs.get("date_filter_enabled"):
            start_date = inputs.get("date_range_start")
            end_date = inputs.get("date_range_end")
            if start_date and end_date and start_date > end_date:
                errors.append("開始日付は終了日付より前に設定してください。")

        is_valid = len(errors) == 0
        return ValidationResult(is_valid=is_valid, errors=errors, warnings=warnings)

    def clear_conditions(self) -> None:
        """UI状態管理:検索条件をクリア"""
        self.current_conditions = None

    def get_current_conditions(self) -> SearchConditions | None:
        """UI状態管理:現在の検索条件を取得"""
        return self.current_conditions

    def get_estimated_count(self, conditions: SearchConditions) -> int:
        """現在の検索条件に対する概算件数を取得する。

        Raises:
            Exception: DB 検索や件数集計でエラーが発生した場合。
                呼び出し元 (CountEstimateWidget 等) が 0 件と取得失敗を区別できるよう再送出する (#1541)。
        """
        try:
            if conditions.annotation_review_warnings_only:
                if self._review_service is None or self._review_store is None:
                    return 0
                images, _ = self.criteria_processor.execute_search_with_filters(conditions)
                return len(
                    apply_review_filter(
                        images, self._review_service, self._review_store, warnings_only=True
                    )
                )
            # #1094: 件数見積もりも検索本体と同じタグ翻訳解決を適用して整合させる
            tag_resolver = build_tag_resolver(self.db_manager)
            criteria = conditions.to_filter_criteria(tag_resolver=tag_resolver)
            return self.db_manager.get_images_count_only(criteria=criteria)
        except Exception as e:
            # 下位層 (ImageRepository) で既にエラーログ出力済みのため重複 ERROR ログを避け、
            # 0 件と取得失敗を区別できるよう呼び出し元へ再送出する (#1541)。
            logger.debug(f"概算件数の取得中にエラーが発生しました: {e}")
            raise

    def filter_models_by_criteria(
        self,
        models: list[dict[str, Any]],
        function_types: list[str],
        providers: list[str],
    ) -> list[dict[str, Any]]:
        """モデルリストを機能タイプとプロバイダーでフィルタリングする。

        Args:
            models: フィルタリング対象のモデルリスト
            function_types: 絞り込む機能タイプリスト（空リストの場合は全て）
            providers: 絞り込むプロバイダーリスト（空リストの場合は全て）

        Returns:
            フィルタリング済みモデルリスト
        """
        filtered = models
        if function_types:
            filtered = [
                m for m in filtered if any(ft in m.get("capabilities", []) for ft in function_types)
            ]
        if providers:
            filtered = [
                m for m in filtered if str(m.get("provider", "")).lower() in [p.lower() for p in providers]
            ]
        return filtered

    def get_annotation_status_counts(self) -> AnnotationStatusCounts:
        """アノテーション状態カウントを取得（GUI用）

        Manager から dict 取得して AnnotationStatusCounts に変換

        Returns:
            AnnotationStatusCounts: 状態カウント情報

        """
        try:
            # Manager から dict 取得
            counts_dict = self.db_manager.get_annotation_status_counts()

            # AnnotationStatusCounts に変換
            return AnnotationStatusCounts(
                total=int(counts_dict["total"]),
                completed=int(counts_dict["completed"]),
                error=int(counts_dict["error"]),
            )

        except Exception as e:
            logger.opt(exception=True).error(f"状態カウント取得エラー: {e}")
            return AnnotationStatusCounts()  # デフォルト値（全て0）

    def get_recently_used_model_ids(self, limit: int = 10) -> list[str]:
        """アノテーション実績があるモデルの litellm_model_id を返す。

        Args:
            limit: 最大件数（デフォルト 10）。

        Returns:
            litellm_model_id のリスト。エラー時は空リスト。
        """
        try:
            return self.db_manager.get_recently_used_model_ids(limit=limit)
        except SQLAlchemyError as e:
            logger.opt(exception=True).error(f"最近使用モデル取得エラー: {e}")
            return []

    def get_created_at_histogram(self, bins: int = 20) -> list[tuple[date, date, int]]:
        """Image.created_at 分布ヒストグラムを取得する。

        Args:
            bins: ヒストグラムのビン数（デフォルト 20）。

        Returns:
            (開始日, 終了日 (含む), count) のリスト (ローカル暦日)。エラー時は空リスト。
        """
        try:
            return self.db_manager.get_created_at_histogram(bins=bins)
        except SQLAlchemyError as e:
            logger.opt(exception=True).error(f"ヒストグラム取得エラー: {e}")
            return []

    def list_dataset_versions(self) -> list["VersionSummary"]:
        """検索の絞り込みに使える、確定済みのデータセットの版を返す (Issue #1681)。

        作業中の版 (``is_working=True``) は含めない。GUI スレッドで DB を叩かないよう、
        ファセット取得 worker から呼ぶ。

        Returns:
            データセット名・版 ID 順の版の一覧。取得に失敗した場合は空。
        """
        from ...database.repository.dataset import DatasetRepository

        try:
            repository = DatasetRepository(session_factory=self.db_manager.image_repo.session_factory)
            return [summary for summary in repository.list_versions() if not summary.is_working]
        except SQLAlchemyError as e:
            logger.opt(exception=True).error(f"データセットの版一覧の取得エラー: {e}")
            return []

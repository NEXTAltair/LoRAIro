"""SearchModels - 検索・フィルタリング用データクラス定義

このモジュールはサービス層で共通利用される検索・フィルタリング関連の
データクラスを定義します。依存関係の正常化のため、GUI層から分離されました。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .model_selection_service import ModelSelectionCriteria

if TYPE_CHECKING:
    from ..database.filter_criteria import ImageFilterCriteria


@dataclass
class SearchConditions:
    """検索条件データクラス"""

    search_type: str = "tags"  # 後方互換の主検索タイプ ("tags" or "caption")。search_tags/search_caption 未指定時のフォールバック。
    keywords: list[str] = field(default_factory=list)
    tag_logic: str = "and"  # "and" or "or"
    # Issue #1093: タグ / キャプションを独立した検索対象として ON/OFF する。
    # 両方 ON の場合は OR 結合 (どちらかにヒットで表示)。None のときは search_type から導出する。
    search_tags: bool | None = None
    search_caption: bool | None = None
    excluded_keywords: list[str] | None = None
    # Issue #1681: 元画像の最低解像度 (低解像度の除外)。None は指定なし。
    min_resolution: int | None = None
    min_resolution_side: str = "short"  # "short" (短辺) | "long" (長辺)
    date_filter_enabled: bool = False
    # 登録日 (Image.created_at) の範囲 (ADR 0100)。lorairo.domain.registration_date_range.to_utc_bounds
    # が作る naive UTC の半開区間: start は含む、end は含まない (終了日の翌日 00:00)。
    date_range_start: datetime | None = None
    date_range_end: datetime | None = None
    only_untagged: bool = False
    only_uncaptioned: bool = False
    exclude_duplicates: bool = False

    # Phase 3: Advanced Model Filtering Extensions
    model_criteria: ModelSelectionCriteria | None = None
    annotation_provider_filter: list[str] | None = None  # ["web_api", "local"]
    annotation_function_filter: list[str] | None = None  # ["caption", "tags", "scores"]

    # Rating Filter Extensions
    # Issue #1681: GUI の検索はレーティング条件が無いとき R / X / XXX も含めてすべて表示する。
    # NSFW 除外と未評価除外の切替は持たない (CLI / 公開 API の既定 include_nsfw=False とは別)。
    # Issue #811: マルチセレクト chip 対応で単一値 (str) / 複数値 (list[str]) を受ける。
    # 複数値は選択集合の OR。
    rating_filter: str | list[str] | None = None  # 手動Rating値でフィルタ ('PG', 'PG-13', 'R', 'X', 'XXX')
    ai_rating_filter: str | list[str] | None = None  # AI評価Rating値 (多数決) でフィルタ
    rating_combine: str = "and"  # manual / AI レーティングの組合せ ("and" | "or")

    # Score Filter Extensions
    score_min: float | None = None  # 最小スコア値（0.0-10.0）
    score_max: float | None = None  # 最大スコア値（0.0-10.0）

    # Phase 4: Search サイドバー強化 facet fields
    manual_edit_filter: bool | None = None  # 手動編集あり/なし/全て
    reviewed_at_filter: str | None = None  # "unreviewed" | "reviewed" | None=全て
    error_state_filter: str | None = None  # "has_error" | "no_error" | None=全て
    model_filter: list[str] | None = None  # litellm_id リスト。None=全モデル
    annotation_review_warnings_only: bool = False  # 現在の保存済み Clef 警告のみ

    # Issue #1483: 生成メタデータ検索条件
    generation_status: str | None = None
    generation_tool: str | None = None
    generation_model: str | None = None
    generation_lora: str | None = None
    generation_prompt: str | None = None

    # Issue #1681: 取り込んだデータセット / 版 (名前)。版は dataset_name と組で使う。
    dataset_name: str | None = None
    dataset_version_name: str | None = None

    def is_tag_search_enabled(self) -> bool:
        """タグを検索対象にするか。search_tags 未指定時は search_type から導出 (後方互換)。"""
        if self.search_tags is not None:
            return self.search_tags
        return self.search_type == "tags"

    def is_caption_search_enabled(self) -> bool:
        """キャプションを検索対象にするか。search_caption 未指定時は search_type から導出。"""
        if self.search_caption is not None:
            return self.search_caption
        return self.search_type == "caption"

    def to_filter_criteria(
        self,
        tag_resolver: Callable[[list[str]], list[str]] | None = None,
    ) -> ImageFilterCriteria:
        """DB層のImageFilterCriteriaオブジェクトに変換

        Args:
            tag_resolver: 入力タグキーワードを翻訳解決して検索対象タグ名へ拡張する
                コールバック (#1094)。1 キーワードずつ渡され、翻訳ヒットした正規タグ名を
                含む「エイリアス群」を返す。指定なしなら元キーワードのみを対象にする。

        Returns:
            ImageFilterCriteria: データベース層のフィルター条件オブジェクト

        Note:
            #1093/#1094: タグ / キャプションを独立検索対象として per-keyword の
            ``keyword_groups`` に組む。各キーワードは (自身のタグエイリアス群のいずれか
            OR キャプション語のいずれか) にマッチすればよく (ターゲット横断 OR)、
            キーワード間は ``tag_logic`` で AND / OR 結合する。翻訳エイリアスは
            キーワード内 OR に閉じるため、AND 検索でも「元語 AND 翻訳語」を要求しない。
        """
        from ..database.filter_criteria import ImageFilterCriteria, KeywordSearchGroup

        tag_search = self.is_tag_search_enabled()
        caption_search = self.is_caption_search_enabled()

        keyword_groups: list[KeywordSearchGroup] | None = None
        if self.keywords and (tag_search or caption_search):
            groups: list[KeywordSearchGroup] = []
            for keyword in self.keywords:
                # タグ検索対象語 = 元キーワード + 翻訳エイリアス (キーワード内 OR)
                if tag_search:
                    tag_terms = tag_resolver([keyword]) if tag_resolver is not None else [keyword]
                else:
                    tag_terms = []
                caption_terms = [keyword] if caption_search else []
                groups.append(KeywordSearchGroup(tag_terms=tag_terms, caption_terms=caption_terms))
            keyword_groups = groups

        return ImageFilterCriteria(
            tags=None,
            excluded_tags=self.excluded_keywords if tag_search else None,
            caption=None,
            keyword_groups=keyword_groups,
            # 検索結果は元画像で返す (処理済み画像の解像度で絞らない)
            resolution=0,
            min_short_side=self.min_resolution if self.min_resolution_side == "short" else None,
            min_long_side=self.min_resolution if self.min_resolution_side == "long" else None,
            dataset_name=self.dataset_name or None,
            dataset_version_name=(self.dataset_version_name or None) if self.dataset_name else None,
            use_and=self.tag_logic == "and",
            include_untagged=self.only_untagged,
            start_date=self.date_range_start.isoformat() if self.date_range_start else None,
            # date_range_end は排他境界 (ADR 0100)。CLI 互換の inclusive な end_date とは別に渡す
            end_date_exclusive=self.date_range_end.isoformat() if self.date_range_end else None,
            include_nsfw=True,
            include_unrated=True,
            manual_rating_filter=self.rating_filter,
            ai_rating_filter=self.ai_rating_filter,
            rating_combine=self.rating_combine,
            score_min=self.score_min,
            score_max=self.score_max,
            manual_edit_filter=self.manual_edit_filter,
            reviewed_at_filter=self.reviewed_at_filter,
            error_state_filter=self.error_state_filter,
            model_filter=self.model_filter,
            generation_status=self.generation_status,
            generation_tool=self.generation_tool,
            generation_model=self.generation_model,
            generation_lora=self.generation_lora,
            generation_prompt=self.generation_prompt,
            # Issue #965: 検索フェーズではアノテーションを先読みしない。
            # tags/captions/scores 等はサムネ選択 → プレビュー表示時に遅延取得する。
            include_annotations=False,
        )


@dataclass
class FilterConditions:
    """フィルター条件データクラス(検索条件から抽出)"""

    resolution: tuple[int, int] | None = None
    aspect_ratio: str | None = None
    date_range: tuple[datetime, datetime] | None = None
    only_untagged: bool = False
    only_uncaptioned: bool = False
    exclude_duplicates: bool = False


@dataclass
class ValidationResult:
    """アノテーション設定検証結果(拡張版)"""

    is_valid: bool
    errors: list[str] | None = None
    warnings: list[str] | None = None
    settings: dict[str, Any] | None = None
    error_message: str | None = None

    def __post_init__(self) -> None:
        """デフォルト値設定"""
        if self.errors is None:
            self.errors = []
        if self.warnings is None:
            self.warnings = []

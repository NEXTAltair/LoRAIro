"""検索条件の表示名を作る対応表 (Issue #1681)。

検索パネルの「効いている条件」の一覧と、条件の説明文 (``SearchFilterService.create_search_preview``)
は、どちらもこのモジュールの :func:`describe_search_conditions` から作る。対応表を 2 つ持たない。

各項目は ``key`` を持つ。GUI はこの ``key`` で「外す操作」と「属するまとまり」を引く。
"""

from __future__ import annotations

from dataclasses import dataclass

from ..domain.registration_date_range import utc_bounds_to_day_range
from .search_models import SearchConditions

# 「効いている条件」の key。GUI 側の外す操作・まとまりの対応表と共有する。
KEY_KEYWORDS = "keywords"
KEY_EXCLUDED_KEYWORDS = "excluded_keywords"
KEY_ONLY_UNTAGGED = "only_untagged"
KEY_ONLY_UNCAPTIONED = "only_uncaptioned"
KEY_EXCLUDE_DUPLICATES = "exclude_duplicates"
KEY_MANUAL_EDIT = "manual_edit"
KEY_REVIEWED = "reviewed"
KEY_REVIEW_WARNINGS = "review_warnings"
KEY_ERROR_STATE = "error_state"
KEY_MANUAL_RATING = "manual_rating"
KEY_AI_RATING = "ai_rating"
KEY_RATING_COMBINE = "rating_combine"
KEY_SCORE = "score"
KEY_MIN_RESOLUTION = "min_resolution"
KEY_DATE = "date"
KEY_DATASET = "dataset"
KEY_DATASET_VERSION = "dataset_version"
KEY_MODEL = "model"
KEY_GENERATION_STATUS = "generation_status"
KEY_GENERATION_TOOL = "generation_tool"
KEY_GENERATION_MODEL = "generation_model"
KEY_GENERATION_LORA = "generation_lora"
KEY_GENERATION_PROMPT = "generation_prompt"

# キーワード系はパネル最上段の入力欄に常に見えているため、「効いている条件」の一覧には出さない。
KEYWORD_KEYS: frozenset[str] = frozenset({KEY_KEYWORDS, KEY_EXCLUDED_KEYWORDS})

# レーティングの番兵値の表示名。「レーティングが無い」は手動・AI とも「未設定」に統一する
# (選択肢のボタン名)。条件の説明では「その行のレーティングが無い画像だけ」を表す「未設定のみ」とする。
RATING_VALUE_LABELS: dict[str, str] = {"UNRATED": "未設定", "RATED": "レーティング済み"}
_RATING_CONDITION_LABELS: dict[str, str] = {"UNRATED": "未設定のみ", "RATED": "レーティング済み"}

MIN_RESOLUTION_SIDE_LABELS: dict[str, str] = {"short": "短辺", "long": "長辺"}


@dataclass(frozen=True)
class ConditionLabel:
    """既定値から変わっている検索条件 1 件。

    Attributes:
        key: 条件の種類 (``KEY_*``)。GUI はこれで外す操作とまとまりを引く。
        label: 利用者に見せる表示名。
    """

    key: str
    label: str


def _rating_text(rating_filter: str | list[str]) -> str:
    values = [rating_filter] if isinstance(rating_filter, str) else list(rating_filter)
    return " / ".join(_RATING_CONDITION_LABELS.get(v, v) for v in values if v)


def _rating_is_specific(rating_filter: str | list[str]) -> bool:
    """番兵以外の具体レーティング (PG 等) を含むか。AI の多数決はこのときだけ効く。"""
    values = [rating_filter] if isinstance(rating_filter, str) else list(rating_filter)
    return any(v and v not in _RATING_CONDITION_LABELS for v in values)


def _keyword_labels(conditions: SearchConditions) -> list[ConditionLabel]:
    labels: list[ConditionLabel] = []
    if conditions.keywords:
        keyword_text = f" {conditions.tag_logic.upper()} ".join(conditions.keywords)
        targets = []
        if conditions.is_tag_search_enabled():
            targets.append("タグ")
        if conditions.is_caption_search_enabled():
            targets.append("キャプション")
        target_text = " / ".join(targets) if targets else conditions.search_type
        labels.append(ConditionLabel(KEY_KEYWORDS, f"キーワード: {keyword_text} ({target_text})"))
    if conditions.excluded_keywords:
        labels.append(
            ConditionLabel(
                KEY_EXCLUDED_KEYWORDS, f"除外キーワード: {', '.join(conditions.excluded_keywords)}"
            )
        )
    return labels


def _image_state_labels(conditions: SearchConditions) -> list[ConditionLabel]:
    labels: list[ConditionLabel] = []
    if conditions.only_untagged:
        labels.append(ConditionLabel(KEY_ONLY_UNTAGGED, "未タグのみ"))
    if conditions.only_uncaptioned:
        labels.append(ConditionLabel(KEY_ONLY_UNCAPTIONED, "未キャプションのみ"))
    if conditions.exclude_duplicates:
        labels.append(ConditionLabel(KEY_EXCLUDE_DUPLICATES, "重複を除外"))
    if conditions.manual_edit_filter is not None:
        text = "手動編集あり" if conditions.manual_edit_filter else "手動編集なし"
        labels.append(ConditionLabel(KEY_MANUAL_EDIT, text))
    if conditions.reviewed_at_filter == "unreviewed":
        labels.append(ConditionLabel(KEY_REVIEWED, "未レビュー"))
    elif conditions.reviewed_at_filter == "reviewed":
        labels.append(ConditionLabel(KEY_REVIEWED, "レビュー済み"))
    if conditions.annotation_review_warnings_only:
        labels.append(ConditionLabel(KEY_REVIEW_WARNINGS, "要確認あり"))
    if conditions.error_state_filter == "has_error":
        labels.append(ConditionLabel(KEY_ERROR_STATE, "エラーあり"))
    elif conditions.error_state_filter == "no_error":
        labels.append(ConditionLabel(KEY_ERROR_STATE, "エラーなし"))
    return labels


def _rating_score_labels(conditions: SearchConditions) -> list[ConditionLabel]:
    labels: list[ConditionLabel] = []
    if conditions.rating_filter:
        labels.append(
            ConditionLabel(KEY_MANUAL_RATING, f"手動レーティング: {_rating_text(conditions.rating_filter)}")
        )
    if conditions.ai_rating_filter:
        ai_text = f"AIレーティング: {_rating_text(conditions.ai_rating_filter)}"
        if _rating_is_specific(conditions.ai_rating_filter):
            ai_text += " (多数決)"
        labels.append(ConditionLabel(KEY_AI_RATING, ai_text))
    # 手動と AI の両方を指定したときだけ、組合せ方 (OR) が意味を持つ
    if conditions.rating_filter and conditions.ai_rating_filter and conditions.rating_combine == "or":
        labels.append(ConditionLabel(KEY_RATING_COMBINE, "レーティング結合: いずれか (OR)"))
    if conditions.score_min is not None or conditions.score_max is not None:
        low = conditions.score_min if conditions.score_min is not None else 0.0
        high = conditions.score_max if conditions.score_max is not None else 10.0
        labels.append(ConditionLabel(KEY_SCORE, f"スコア: {low:.2f} - {high:.2f}"))
    return labels


def _shape_and_date_labels(conditions: SearchConditions) -> list[ConditionLabel]:
    labels: list[ConditionLabel] = []
    if conditions.min_resolution:
        side = MIN_RESOLUTION_SIDE_LABELS.get(
            conditions.min_resolution_side, conditions.min_resolution_side
        )
        labels.append(
            ConditionLabel(KEY_MIN_RESOLUTION, f"解像度: {side} {conditions.min_resolution}px 以上")
        )
    if conditions.date_filter_enabled and conditions.date_range_start and conditions.date_range_end:
        # 境界 (naive UTC の半開区間) をローカル暦日へ戻して表示する (ADR 0100)
        day_range = utc_bounds_to_day_range(conditions.date_range_start, conditions.date_range_end)
        labels.append(
            ConditionLabel(KEY_DATE, f"登録日: {day_range.start.isoformat()} - {day_range.end.isoformat()}")
        )
    return labels


def _dataset_labels(conditions: SearchConditions) -> list[ConditionLabel]:
    labels: list[ConditionLabel] = []
    if conditions.dataset_name:
        labels.append(ConditionLabel(KEY_DATASET, f"データセット: {conditions.dataset_name}"))
        if conditions.dataset_version_name:
            labels.append(ConditionLabel(KEY_DATASET_VERSION, f"版: {conditions.dataset_version_name}"))
    return labels


def _model_and_generation_labels(conditions: SearchConditions) -> list[ConditionLabel]:
    labels: list[ConditionLabel] = []
    if conditions.model_filter:
        labels.append(ConditionLabel(KEY_MODEL, f"使用モデル: {', '.join(conditions.model_filter)}"))
    for key, title, value in (
        (KEY_GENERATION_STATUS, "生成状態", conditions.generation_status),
        (KEY_GENERATION_TOOL, "生成ツール", conditions.generation_tool),
        (KEY_GENERATION_MODEL, "生成モデル", conditions.generation_model),
        (KEY_GENERATION_LORA, "LoRA", conditions.generation_lora),
        (KEY_GENERATION_PROMPT, "プロンプト", conditions.generation_prompt),
    ):
        if value:
            labels.append(ConditionLabel(key, f"{title}: {value}"))
    return labels


def describe_search_conditions(conditions: SearchConditions) -> list[ConditionLabel]:
    """既定値から変わっている検索条件を、表示名つきで列挙する。

    Args:
        conditions: 検索条件。

    Returns:
        既定値から変わっている条件の一覧 (パネルのまとまりの順)。何も変わっていなければ空。
    """
    return [
        *_keyword_labels(conditions),
        *_image_state_labels(conditions),
        *_rating_score_labels(conditions),
        *_shape_and_date_labels(conditions),
        *_dataset_labels(conditions),
        *_model_and_generation_labels(conditions),
    ]

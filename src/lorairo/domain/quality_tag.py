"""TXT エクスポート向けの品質タグ (``score_N`` 等) 解決・挿入ヘルパー (ADR 0119)。"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ScoreLabelSource:
    """対象画像集合で ``score_labels`` を持つ scorer モデルと対象画像数 (ADR 0119)。

    Attributes:
        model_name: scorer モデル名 (``models.name``)。
        image_count: このモデルの ``score_labels`` を持つ画像の枚数。
    """

    model_name: str
    image_count: int


def resolve_quality_tag(score_labels: Iterable[dict[str, Any]], model_name: str) -> str | None:
    """``score_labels`` リストから指定モデルに一致するラベルを返す。

    Args:
        score_labels: ``{"model": str, "label": str, ...}`` 形式の辞書反復可能オブジェクト。
        model_name: 採用する scorer モデル名 (``models.name``)。

    Returns:
        一致したモデルの非空ラベル文字列。見つからない場合は None。
    """
    for entry in score_labels:
        if entry.get("model") != model_name:
            continue
        label = entry.get("label")
        if isinstance(label, str) and label:
            return label
    return None


def prepend_quality_tag(tags: Iterable[str], quality_tag: str | None) -> list[str]:
    """タグ列の最先頭 (trigger より前) に品質タグを挿入する。

    Args:
        tags: 翻訳・overlay 適用後の最終タグ列。
        quality_tag: 先頭に追加する品質タグ。None または空文字なら元の並びで新リストを返す。

    Returns:
        品質タグを先頭に置いた新しいタグリスト。
    """
    tag_list = list(tags)
    if not quality_tag:
        return tag_list
    return [quality_tag, *tag_list]

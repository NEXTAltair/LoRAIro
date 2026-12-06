"""タグの出所 (``tags.model_id``) による絞り込み (ADR 0118)。

タグは ``model_id`` で出所を持つ (KOHYA_DATASET 取り込み、MANUAL_EDIT、タガーなど)。
エクスポートと画像詳細のタグ表示が同じ規則で絞り込めるよう、Qt にも DB にも依存しない
純粋関数として 1 箇所に置く。
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class TagSource:
    """タグの出所 1 件 (``models`` の 1 行) と、対象画像集合での使われ方。

    Attributes:
        model_id: ``tags.model_id``。
        name: 表示名 (``models.name``。KOHYA_DATASET / MANUAL_EDIT / タガー名など)。
        tag_count: 対象画像集合にある、この出所の採用中 (soft-reject されていない) タグ行の数。
        image_count: その行を持つ画像の枚数。
    """

    model_id: int
    name: str
    tag_count: int
    image_count: int


def filter_tags_by_source(
    tags: Iterable[dict[str, Any]], model_ids: Collection[int] | None
) -> list[dict[str, Any]]:
    """タグ行を出所で絞り込む。

    ``model_ids`` が None なら出所を指定しない既定の挙動で、全行をそのまま返す。
    指定があるときは ``model_id`` が含まれる行だけを残す。``model_id`` が無い行 (出所不明) は
    どの出所とも一致しないので、指定時は除かれる。

    Args:
        tags: ``{"tag": ..., "model_id": ...}`` 形式のタグ行。
        model_ids: 残す出所の ``model_id`` 集合。None で絞り込まない。空集合は全行を除く。

    Returns:
        絞り込み後のタグ行 (元の順序を保つ)。
    """
    if model_ids is None:
        return list(tags)
    return [tag for tag in tags if tag.get("model_id") in model_ids]

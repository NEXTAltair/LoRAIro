"""エクスポートタブのキャプション直接編集・一括編集ロジック (Qt 非依存、Issue #1685)。

エクスポートで書き出されるキャプションは「採用中 (非 reject) の行のうち手動編集を優先し、
次に更新日時が新しい行」1 つである (``resolve_export_caption``)。直接編集・一括編集は
その行を書き換え、行が無い画像には手動キャプション行を新規作成する。書き込みは既存の
``ImageDBWriteService.edit_caption`` / ``save_manual_caption`` に委譲する。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol

from loguru import logger

CaptionEditMode = Literal["prepend", "append", "replace", "set_if_empty"]

# 一括編集モードの (値, 表示ラベル)。GUI のコンボボックスが参照する。
CAPTION_EDIT_MODES: list[tuple[CaptionEditMode, str]] = [
    ("prepend", "先頭に追記"),
    ("append", "末尾に追記"),
    ("replace", "文字列を置換"),
    ("set_if_empty", "未設定の画像にのみ設定"),
]

# 追記時に既存キャプションとの間へ挟む区切り。キャプションは自然文が多いため半角スペースにする。
CAPTION_JOIN_SEPARATOR = " "


class CaptionWriter(Protocol):
    """キャプション書き込みの構造的インターフェイス (``ImageDBWriteService`` が満たす)。"""

    def save_manual_caption(self, image_id: int, caption: str) -> bool: ...

    def edit_caption(self, image_id: int, caption_id: int, text: str, *, expected_text: str) -> bool: ...


def resolve_export_caption(captions: list[dict[str, Any]]) -> dict[str, Any] | None:
    """採用中のキャプション行から、エクスポートで使う 1 行を選ぶ。

    手動編集の行を優先し、次に更新日時 (無ければ作成日時) が新しい行、同順位なら先頭の行を返す。

    Args:
        captions: リポジトリ形式のキャプション行 (``caption`` / ``rejected_at`` /
            ``is_edited_manually`` / ``updated_at`` / ``created_at`` キー)。

    Returns:
        エクスポート対象の行。採用中の行が無ければ None。
    """
    adopted = [
        caption_data
        for caption_data in captions
        if caption_data.get("rejected_at") is None and caption_data.get("caption")
    ]
    if not adopted:
        return None

    def sort_key(indexed_caption: tuple[int, dict[str, Any]]) -> tuple[bool, float, int]:
        index, caption_data = indexed_caption
        timestamp = caption_data.get("updated_at") or caption_data.get("created_at")
        timestamp_value = timestamp.timestamp() if isinstance(timestamp, datetime) else 0.0
        return (bool(caption_data.get("is_edited_manually")), timestamp_value, -index)

    return max(enumerate(adopted), key=sort_key)[1]


def compute_caption_edit(current: str, mode: CaptionEditMode, text: str, find: str = "") -> str | None:
    """一括編集 1 件分の新しいキャプションを計算する。

    Args:
        current: 現在のエクスポート用キャプション (未設定なら空文字)。
        mode: 編集モード。
        text: 追記・設定する文字列、または置換後の文字列。
        find: ``replace`` モードの置換前文字列。

    Returns:
        書き込むべき新しいキャプション。変更が無い (書き込み不要) 場合は None。
    """
    current = current.strip()
    addition = text.strip()
    if mode == "prepend":
        if not addition:
            return None
        new = f"{addition}{CAPTION_JOIN_SEPARATOR}{current}" if current else addition
    elif mode == "append":
        if not addition:
            return None
        new = f"{current}{CAPTION_JOIN_SEPARATOR}{addition}" if current else addition
    elif mode == "replace":
        if not find or not current or find not in current:
            return None
        new = current.replace(find, text).strip()
    elif mode == "set_if_empty":
        if current or not addition:
            return None
        new = addition
    else:
        raise ValueError(f"未知のキャプション編集モード: {mode}")
    if not new or new == current:
        return None
    return new


@dataclass
class CaptionBatchEditResult:
    """一括編集の結果件数。"""

    updated: list[int] = field(default_factory=list)
    skipped: list[int] = field(default_factory=list)
    failed: list[int] = field(default_factory=list)


def save_caption(
    writer: CaptionWriter, image_id: int, captions: list[dict[str, Any]], new_text: str
) -> bool:
    """画像のエクスポート用キャプションを ``new_text`` にする。

    エクスポート対象の行があればその行を書き換え (同時編集は expected_text で検出)、
    無ければ手動キャプション行を新規作成する (同じ文章の reject 済み行は復元する)。

    Args:
        writer: キャプション書き込み先。
        image_id: 対象画像 ID。
        captions: 対象画像の現在のキャプション行。
        new_text: 保存する文字列 (空は不可)。

    Returns:
        保存に成功したら True。
    """
    text = new_text.strip()
    if not text:
        return False
    row = resolve_export_caption(captions)
    caption_id = row.get("id") if row is not None else None
    if row is not None and isinstance(caption_id, int):
        return writer.edit_caption(image_id, caption_id, text, expected_text=str(row.get("caption", "")))
    # 新規作成は手動保存専用の経路を使い、同じ文章の reject 済み行があれば復元して採用する
    # (update_caption は reject 済み行に一致しても採用しないため, #1685 Codex P2)。
    return writer.save_manual_caption(image_id, text)


def apply_caption_batch_edit(
    writer: CaptionWriter,
    captions_by_image: Mapping[int, list[dict[str, Any]]],
    image_ids: list[int],
    mode: CaptionEditMode,
    text: str,
    find: str = "",
) -> CaptionBatchEditResult:
    """複数画像のエクスポート用キャプションを一括編集する。

    Args:
        writer: キャプション書き込み先。
        captions_by_image: 画像 ID → 現在のキャプション行。
        image_ids: 編集対象の画像 ID (この順で処理する)。
        mode: 編集モード。
        text: 追記・設定する文字列、または置換後の文字列。
        find: ``replace`` モードの置換前文字列。

    Returns:
        更新・スキップ・失敗した画像 ID。
    """
    result = CaptionBatchEditResult()
    for image_id in image_ids:
        captions = captions_by_image.get(image_id, [])
        row = resolve_export_caption(captions)
        current = str(row.get("caption", "")) if row is not None else ""
        new_text = compute_caption_edit(current, mode, text, find)
        if new_text is None:
            result.skipped.append(image_id)
            continue
        if save_caption(writer, image_id, captions, new_text):
            result.updated.append(image_id)
        else:
            result.failed.append(image_id)
    logger.debug(
        f"キャプション一括編集: mode={mode}, 更新={len(result.updated)}, "
        f"スキップ={len(result.skipped)}, 失敗={len(result.failed)}"
    )
    return result

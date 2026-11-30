"""Find and optionally remove caption-like tags from image DB.

タグとして登録されているが実質キャプション文 (冠詞・句読点・長文など) である
レコードを画像 DB (`image_database.db`) の `tags` テーブルからヒューリスティック
スコアで検出する、一次データクレンジング用の手動運用スクリプト。デフォルトは
dry-run (件数表示のみ)。`--apply` で実際に削除、`--move-to-captions` で
`captions` テーブルへ移動する。

Makefile / CI からは呼ばれない。手動実行専用 (DB メンテナンス用ワンオフツール)。

Usage:
    # dry-run (検出のみ、上位50件を表示)
    uv run python scripts/filter_caption_like_tags.py

    # CSV エクスポート
    uv run python scripts/filter_caption_like_tags.py --export candidates.csv

    # captions テーブルへ移動 (実施)
    uv run python scripts/filter_caption_like_tags.py --move-to-captions 3 --apply

    # tags テーブルから削除 (実施、move-to-captions 未指定時)
    uv run python scripts/filter_caption_like_tags.py --apply
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path


@dataclass
class TagScore:
    tag: str
    count: int
    score: int
    reasons: list[str]


def _word_count(text: str) -> int:
    return len([w for w in text.strip().split(" ") if w])


# (スコア加減算, 理由) の組。理由の出力順は `_score_tag` の呼び出し順で決まる。
_Signal = tuple[int, str]

_STRONG_EN_TOKENS = (" is ", " a ", " an ", " the ", " and ", " with ")
_ROMANIZED_TITLE_PATTERN = r"[a-z0-9\s\\\(\)\-'\?!~]+"


def _has_none(tag: str, chars: str) -> bool:
    """tag が chars のどの文字も含まないかを返す。"""
    return all(p not in tag for p in chars)


def _article_signals(tag: str, lower: str) -> list[_Signal]:
    """先頭空白・冠詞・be 動詞など、文の特徴を示す強いシグナル。"""
    signals: list[_Signal] = []
    if tag.startswith(" "):
        signals.append((2, "leading_space"))
    if " is " in lower:
        signals.append((2, "contains_is"))
    if " a " in lower or lower.startswith("a "):
        signals.append((2, "contains_a"))
    if " an " in lower or lower.startswith("an "):
        signals.append((2, "contains_an"))
    if " the " in lower or lower.startswith("the "):
        signals.append((2, "contains_the"))
    return signals


def _punctuation_signals(tag: str, lower: str) -> list[_Signal]:
    """句読点・接続詞による弱いシグナル。"""
    signals: list[_Signal] = []
    comma_count = tag.count(",")
    if comma_count >= 2:
        signals.append((2, "commas_2plus"))
    elif comma_count == 1:
        signals.append((1, "comma_1"))

    for ch in (".", "!", "?", ":", ";"):
        if ch in tag:
            signals.append((1, f"punct_{ch}"))
            break

    if " and " in lower:
        signals.append((1, "contains_and"))
    if " with " in lower:
        signals.append((1, "contains_with"))
    return signals


def _length_signals(wc: int, length: int) -> list[_Signal]:
    """語数・文字数による弱いシグナル。"""
    signals: list[_Signal] = []
    if wc >= 8:
        signals.append((2, "words_8plus"))
    elif wc >= 4:
        signals.append((1, "words_4plus"))

    if length >= 60:
        signals.append((2, "len_60plus"))
    elif length >= 40:
        signals.append((1, "len_40plus"))
    return signals


def _escaped_paren_signals(tag: str, wc: int, length: int) -> list[_Signal]:
    """エスケープ括弧はタグ記法の目印だが、長文にも現れるため減点で補正する。"""
    if "\\(" not in tag and "\\)" not in tag:
        return []
    signals: list[_Signal] = [(0, "escaped_paren")]
    if wc <= 4 and length <= 40 and "," not in tag and _has_none(tag, ".!?:;"):
        signals.append((-2, "escaped_paren_short_tag_bias"))
    # Tag-style "name (title) (series)" pattern, even if long.
    paren_pattern = r"^[^,]+\\\([^,]+\\\)(?:\s*\\\([^,]+\\\))*$"
    if re.match(paren_pattern, tag) and _has_none(tag, ".!?:;") and "," not in tag:
        signals.append((-3, "escaped_paren_title_pattern"))
    return signals


def _romanized_title_signals(tag: str, lower: str, wc: int) -> list[_Signal]:
    """ローマ字表記のタイトル風フレーズ (ラノベ題名など) を減点する。"""
    signals: list[_Signal] = []
    is_lower = tag == lower
    has_strong_en = any(tok in lower for tok in _STRONG_EN_TOKENS)

    # Romanized title-like phrases ending with "?" (often LN titles).
    if (
        tag.endswith("?")
        and is_lower
        and not has_strong_en
        and "," not in tag
        and _has_none(tag, ".!;:")
        and re.fullmatch(r"[a-z0-9\s\\\(\)\-']+\?", tag)
        and wc >= 6
    ):
        signals.append((-3, "romanized_title_question"))

    # Romanized title-like phrases ending with "!" or "?!" (often LN titles).
    if (
        tag.endswith(("!", "?!", "!?", "!?~", "?!~"))
        and is_lower
        and not has_strong_en
        and "," not in tag
        and _has_none(tag, ".:;")
        and re.fullmatch(_ROMANIZED_TITLE_PATTERN, tag)
        and wc >= 6
    ):
        signals.append((-3, "romanized_title_exclaim_combo"))

    # Romanized title-like phrases wrapped by "~...~".
    if (
        tag.count("~") >= 2
        and is_lower
        and "," not in tag
        and _has_none(tag, ".:;")
        and re.fullmatch(_ROMANIZED_TITLE_PATTERN, tag)
        and wc >= 6
    ):
        signals.append((-2, "romanized_title_tilde_wrap"))
    return signals


def _name_descriptor_signals(tag: str, wc: int) -> list[_Signal]:
    """Short name with escaped paren descriptor (often character tags)."""
    has_escaped_paren = "\\(" in tag or "\\)" in tag
    if has_escaped_paren and re.fullmatch(r"[^,]+\\\([^,]+\\\)", tag) and wc <= 6 and "," not in tag:
        return [(-2, "escaped_paren_name_descriptor")]
    return []


def _colon_exclaim_signals(tag: str, lower: str) -> list[_Signal]:
    """コロン付き・途中に感嘆符を含む作品題名風のタグを減点する。"""
    signals: list[_Signal] = []
    # Title-like with colon and optional escaped parens (e.g., "the x: y (series)").
    if (
        ":" in tag
        and re.fullmatch(r"[a-z0-9\s\\\(\)\-:'&]+\Z", lower)
        and "," not in tag
        and _has_none(tag, "!?;.")
    ):
        signals.append((-2, "romanized_title_colon"))
        if re.match(r"^the [a-z0-9\s]+: [a-z0-9\s]+$", lower):
            signals.append((-2, "romanized_title_colon_definite"))

    # Franchise-style exclamation in the middle (e.g., "yu-gi-oh! the ...").
    if (
        "!" in tag
        and not tag.endswith("!")
        and re.fullmatch(r"[a-z0-9\s\\\(\)\-!'&]+", lower)
        and "," not in tag
        and _has_none(tag, "?.:;")
    ):
        signals.append((-2, "romanized_title_mid_exclaim"))
    return signals


def _score_tag(tag: str) -> TagScore:
    lower = tag.lower()
    wc = _word_count(tag)
    length = len(tag)

    signals: list[_Signal] = [
        *_article_signals(tag, lower),
        *_punctuation_signals(tag, lower),
        *_length_signals(wc, length),
        *_escaped_paren_signals(tag, wc, length),
        *_romanized_title_signals(tag, lower, wc),
        *_name_descriptor_signals(tag, wc),
        *_colon_exclaim_signals(tag, lower),
    ]
    return TagScore(
        tag=tag,
        count=0,
        score=sum(delta for delta, _ in signals),
        reasons=[reason for _, reason in signals],
    )


def _chunked(items: list[str], size: int) -> list[list[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _find_base_db_paths() -> list[Path]:
    cache_root = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".cache" / "huggingface" / "hub"
    if not cache_root.exists():
        return []
    return sorted(cache_root.rglob("genai-image-tag-db-*.sqlite"))


def _collect_base_tags(tags: list[str], base_paths: list[Path]) -> set[str]:
    if not base_paths:
        return set()
    base_tags: set[str] = set()
    conns = [sqlite3.connect(path) for path in base_paths]
    try:
        for chunk in _chunked(tags, 900):
            placeholders = ",".join(["?"] * len(chunk))
            for conn in conns:
                cur = conn.cursor()
                cur.execute(f"SELECT tag FROM TAGS WHERE tag IN ({placeholders})", chunk)
                base_tags.update(row[0] for row in cur.fetchall())
    finally:
        for conn in conns:
            conn.close()
    return base_tags


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Detect caption-like tags in image DB.")
    parser.add_argument(
        "--image-db",
        type=Path,
        default=None,
        help="Path to image_database.db (default: from db_core).",
    )
    parser.add_argument(
        "--threshold",
        type=int,
        default=3,
        help="Score threshold to flag caption-like tags.",
    )
    parser.add_argument(
        "--sample",
        type=int,
        default=50,
        help="Sample size to print.",
    )
    parser.add_argument(
        "--export",
        type=Path,
        default=None,
        help="Export CSV of candidates.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Delete caption-like tags from tags table.",
    )
    parser.add_argument(
        "--exclude-tag",
        action="append",
        default=[],
        help="Exclude specific tag text from processing (repeatable).",
    )
    parser.add_argument(
        "--move-to-captions",
        type=int,
        default=None,
        help="Move tags with score >= threshold to captions table.",
    )
    return parser


def _detect_candidates(
    rows: list[tuple[str, int]], threshold: int, excluded_explicit: set[str]
) -> list[TagScore]:
    """base DB に無い明示除外外のタグをスコアリングし、閾値以上を (score, count) 降順で返す。"""
    tag_clean_map = {tag: tag.lstrip() for tag, _ in rows if tag}

    base_paths = _find_base_db_paths()
    base_tags = _collect_base_tags(list(tag_clean_map.values()), base_paths)
    if base_paths:
        print(f"base DBs: {len(base_paths)}")
    print(f"excluded base tags: {len(base_tags)}")

    scored: list[TagScore] = []
    for tag, count in rows:
        if not tag or tag in excluded_explicit or tag_clean_map[tag] in base_tags:
            continue
        scored_item = _score_tag(tag)
        scored_item.count = int(count)
        if scored_item.score >= threshold:
            scored.append(scored_item)

    scored.sort(key=lambda x: (x.score, x.count), reverse=True)
    return scored


def _export_csv(path: Path, scored: list[TagScore]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["tag", "score", "count", "reasons"])
        for item in scored:
            writer.writerow([item.tag, item.score, item.count, ";".join(item.reasons)])
    print(f"exported: {path}")


def _count_tag_rows(cur: sqlite3.Cursor, chunk: list[str]) -> int:
    placeholders = ",".join(["?"] * len(chunk))
    cur.execute(f"SELECT COUNT(*) FROM tags WHERE tag IN ({placeholders})", chunk)
    return int(cur.fetchone()[0])


def _move_to_captions(conn: sqlite3.Connection, tags_to_move: list[str], apply: bool) -> None:
    """tags の行を captions へ移動する (apply=False のときは件数表示のみ)。"""
    cur = conn.cursor()
    if not apply:
        total_rows = sum(_count_tag_rows(cur, chunk) for chunk in _chunked(tags_to_move, 900))
        print(f"would move to captions: {total_rows} tag rows")
        return

    moved_rows = 0
    with conn:
        for chunk in _chunked(tags_to_move, 900):
            placeholders = ",".join(["?"] * len(chunk))
            moved_rows += _count_tag_rows(cur, chunk)
            conn.execute(
                f"""
                INSERT OR IGNORE INTO captions
                    (image_id, model_id, caption, existing, is_edited_manually)
                SELECT image_id, model_id, tag, existing, is_edited_manually
                FROM tags
                WHERE tag IN ({placeholders})
                """,
                chunk,
            )
            conn.execute(f"DELETE FROM tags WHERE tag IN ({placeholders})", chunk)
    print(f"moved to captions: {moved_rows} tag rows")


def _delete_tags(conn: sqlite3.Connection, tags_to_delete: list[str]) -> None:
    with conn:
        for chunk in _chunked(tags_to_delete, 900):
            placeholders = ",".join(["?"] * len(chunk))
            conn.execute(f"DELETE FROM tags WHERE tag IN ({placeholders})", chunk)
    print("deleted caption-like tags")


def main() -> int:
    args = _build_parser().parse_args()

    from lorairo.database import db_core

    image_db_path = args.image_db or db_core.IMG_DB_PATH
    if not image_db_path.exists():
        raise FileNotFoundError(f"image DB not found: {image_db_path}")

    conn = sqlite3.connect(image_db_path)
    rows = conn.execute("SELECT tag, COUNT(*) FROM tags GROUP BY tag").fetchall()

    scored = _detect_candidates(rows, args.threshold, {t for t in args.exclude_tag if t})

    total_candidates = len(scored)
    total_rows = sum(item.count for item in scored)
    print(f"candidates: {total_candidates} tags, {total_rows} rows")

    print("sample:")
    for item in scored[: args.sample]:
        reasons = ",".join(item.reasons)
        print(f"{item.score}\t{item.count}\t{item.tag}\t{reasons}")

    if args.export:
        _export_csv(args.export, scored)

    if args.move_to_captions is not None:
        tags_to_move = [item.tag for item in scored if item.score >= args.move_to_captions]
        if tags_to_move:
            _move_to_captions(conn, tags_to_move, args.apply)

    if args.apply and scored and args.move_to_captions is None:
        _delete_tags(conn, [item.tag for item in scored])

    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

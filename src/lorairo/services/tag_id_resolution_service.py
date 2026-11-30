"""表記を保ったままのタグ文字列に、外部 tag_db の tag_id を一括照会で紐付ける (Issue #1705)。

学習テキスト由来の `KOHYA_DATASET` タグのように、`Tag.tag` の表記を書き換えずに保存するタグ向けの
共通処理。照会キーは既存の保存経路と同じ `TagCleaner.clean_format().strip()` で作り、表記そのものは
変えない。照会は `AnnotationRepository.resolve_tag_ids()` (アノテーション保存の
`batch_resolve_tag_ids()` と同じ経路) に委ねる。

2 段で使う:

- 照会のみ (`lookup`): 既存タグの tag_id と、tag_db に無い (未登録の) タグ一覧を返す。user DB は変えない。
- 指定したタグの登録 (`resolve(..., register=...)`): 呼び出し元が選んだ未登録タグだけを user DB へ
  登録して tag_id を確定する。選ばれなかったタグは tag_id 無しのまま残る。

Qt に依存しないため GUI・CLI のどちらからも使う。
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import Protocol

from genai_tag_db_tools.utils.cleanup_str import TagCleaner

from ..database.repository.annotation_record import TagIdResolution


class TagIdResolutionBackend(Protocol):
    """照会キーで tag_id を一括照会・登録するもの (`AnnotationRepository`)。"""

    def resolve_tag_ids(
        self, normalized_tags: set[str], *, register: Collection[str] | None = None
    ) -> TagIdResolution:
        """照会キーを一括照会し、`register` のキーだけ登録する。"""
        ...


def tag_lookup_key(tag: str) -> str:
    """タグ文字列を tag_db 照会用のキーにする (表記そのものは変えない)。"""
    cleaned: str = TagCleaner.clean_format(tag)
    return cleaned.strip()


@dataclass(frozen=True)
class TagIdLookup:
    """表記のままのタグ文字列ごとの照会結果。

    Attributes:
        tag_ids: 解決できたタグ (表記のまま) → tag_id。
        unregistered: tag_db に無く、登録もしなかったタグ (表記のまま、昇順)。
        registered: この呼び出しで user DB へ登録したタグ (表記のまま、昇順)。
        available: tag_db を照会できたか。False なら未登録かどうかは分からない。
    """

    tag_ids: dict[str, int]
    unregistered: tuple[str, ...]
    registered: tuple[str, ...]
    available: bool


class TagIdResolutionService:
    """表記のままのタグ文字列を、照会キー経由で tag_id に紐付ける。"""

    def __init__(self, backend: TagIdResolutionBackend) -> None:
        """サービスを初期化する。

        Args:
            backend: 照会キーで一括照会・登録するもの (通常は `AnnotationRepository`)。
        """
        self._backend = backend

    def lookup(self, tags: Iterable[str]) -> TagIdLookup:
        """既存タグの tag_id を一括照会する。user DB には何も登録しない。

        Args:
            tags: 表記のままのタグ文字列。

        Returns:
            解決済み tag_id と未登録タグの一覧。
        """
        return self.resolve(tags)

    @staticmethod
    def same_key_tags(selected: Iterable[str], candidates: Iterable[str]) -> set[str]:
        """`candidates` のうち、`selected` のいずれかと照会キーが同じタグを返す。

        `resolve(register=selected)` は照会キー単位で登録するため、表記違いで同じキーのタグも
        一緒に紐付く。dry-run の見込みをこれと揃えるために使う。

        Args:
            selected: 登録を選んだタグ (表記のまま)。
            candidates: 判定するタグ (表記のまま)。

        Returns:
            選んだタグと照会キーが同じ `candidates` のタグ。
        """
        keys = {key for tag in selected if (key := tag_lookup_key(tag))}
        return {tag for tag in candidates if tag_lookup_key(tag) in keys}

    def resolve(self, tags: Iterable[str], *, register: Collection[str] | None = None) -> TagIdLookup:
        """一括照会し、`register` に含まれる未登録タグだけを user DB へ登録する。

        照会キーが空になるタグ (記号だけ等) は照会も登録もせず、結果に含めない。

        Args:
            tags: 表記のままのタグ文字列。
            register: 未登録なら登録してよいタグ (表記のまま)。`None` なら照会のみ。

        Returns:
            解決済み tag_id、未登録タグ、登録したタグ。
        """
        keys_by_tag = {tag: key for tag in set(tags) if (key := tag_lookup_key(tag))}
        register_keys = (
            {key for tag in register if (key := tag_lookup_key(tag))} if register is not None else None
        )
        resolution = self._backend.resolve_tag_ids(set(keys_by_tag.values()), register=register_keys)
        if not resolution.available:
            return TagIdLookup(tag_ids={}, unregistered=(), registered=(), available=False)
        tag_ids = {
            tag: tag_id
            for tag, key in keys_by_tag.items()
            if (tag_id := resolution.tag_ids.get(key)) is not None
        }
        unregistered = sorted(tag for tag, key in keys_by_tag.items() if key in resolution.unregistered)
        registered = sorted(tag for tag, key in keys_by_tag.items() if key in resolution.registered)
        return TagIdLookup(
            tag_ids=tag_ids,
            unregistered=tuple(unregistered),
            registered=tuple(registered),
            available=True,
        )

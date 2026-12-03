"""Kohya-ss 学習データセット (版・フォルダ・学習テキスト・学習設定) の Repository (Issue #1413)。

設計書: `docs/superpowers/specs/2026-11-05-kohya-dataset-roundtrip-design.md`。

- 学習テキストは画像直下の `Tag` とは別に、フォルダ内の画像ごとに保持する。
- 版の `raw_text` は取り込み後に書き換えない。本 Repository は `raw_text` の更新 API を持たない。
- 同名の版・フォルダの作成や、フォルダ追加中の制約違反は `DatasetConflictError` とし、
  フォルダ追加は 1 トランザクションで中途半端な行を残さない。
- 学習テキストは擬似モデル `KOHYA_DATASET` の行としてライブラリの `Tag` へ写す (ADR 0104)。
  取り込みの最後に `add_kohya_tags_for_version` で `KOHYA_DATASET` 行の無い画像にだけ足す (追加だけ)。
  選んだ版に揃える操作 (`copy_learning_texts_to_tags(align=True)`) と、行の無い画像の修復
  (`fill_missing_kohya_tags`) は明示的に実行する。いずれも同じ語の `MANUAL_EDIT` 行がある要素と
  却下済みの語は作らない (Issue #1736)。
- `Tag.tag` の表記は学習テキストのまま保ち、`tag_id` は tag_db の既存タグを照会して紐付ける
  (Issue #1705)。未登録タグは登録せず `tag_id` を空のまま残し、利用者が選んだタグだけを
  `backfill_kohya_tag_ids` で user DB へ登録する。
"""

from __future__ import annotations

import datetime
import json
from collections.abc import Callable, Collection
from dataclasses import dataclass, field, fields
from typing import TYPE_CHECKING, Literal

from genai_tag_db_tools.utils.cleanup_str import TagCleaner
from sqlalchemy import ColumnElement, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from ...utils.log import logger
from ..schema import (
    KOHYA_DATASET_LITELLM_ID,
    MANUAL_EDIT_LITELLM_ID,
    Dataset,
    DatasetFolder,
    DatasetFolderImage,
    DatasetImage,
    DatasetLearningText,
    DatasetVersion,
    DatasetVersionOrigin,
    Model,
    Tag,
    TrainingConfig,
)
from .base import BaseRepository
from .model import ModelRepository

if TYPE_CHECKING:
    from ...services.tag_id_resolution_service import TagIdLookup, TagIdResolutionService

__all__ = [
    "DatasetConflictError",
    "DatasetFolderImage",
    "DatasetImage",
    "DatasetRepository",
    "FolderImageSnapshot",
    "FolderImageSpec",
    "FolderSnapshot",
    "FolderSpec",
    "LearningTextSnapshot",
    "LearningTextSpec",
    "TagCopyResult",
    "TagSyncResult",
    "TrainingConfigSnapshot",
    "TrainingConfigSpec",
    "VersionOriginSnapshot",
    "VersionSnapshot",
    "VersionSummary",
]


class DatasetConflictError(ValueError):
    """同名の版・フォルダの作成や、取り込み中の制約違反で登録できないときの例外。"""


@dataclass(frozen=True)
class FolderSpec:
    """版に追加するフォルダの値。"""

    dir_name: str
    name: str
    num_repeats: int
    trigger_word: str | None
    position: int


@dataclass(frozen=True)
class LearningTextSpec:
    """画像 1 枚分の学習テキスト (`.txt` / `.caption`)。"""

    extension: str
    raw_text: str
    elements: list[str]


@dataclass(frozen=True)
class FolderImageSpec:
    """フォルダに所属させる画像と、その学習テキスト。"""

    image_id: int
    file_stem: str
    texts: list[LearningTextSpec]


@dataclass(frozen=True)
class LearningTextSnapshot:
    """保存済みの学習テキスト。"""

    id: int
    extension: str
    raw_text: str
    elements: list[str]
    is_edited: bool


@dataclass(frozen=True)
class FolderImageSnapshot:
    """保存済みのフォルダ内画像。"""

    image_id: int
    file_stem: str
    texts: list[LearningTextSnapshot]


@dataclass(frozen=True)
class FolderSnapshot:
    """保存済みのフォルダ。"""

    id: int
    dir_name: str
    name: str
    num_repeats: int
    trigger_word: str | None
    position: int
    images: list[FolderImageSnapshot]


@dataclass(frozen=True)
class VersionSnapshot:
    """版の中身一式。"""

    dataset_name: str
    version_name: str
    parent_version_id: int | None
    folders: list[FolderSnapshot]
    is_working: bool = False


@dataclass(frozen=True)
class VersionSummary:
    """版の一覧の 1 行。"""

    version_id: int
    version_name: str
    dataset_id: int
    dataset_name: str
    parent_version_id: int | None
    created_at: datetime.datetime | None
    folder_count: int
    image_count: int
    is_working: bool = False


@dataclass(frozen=True)
class VersionOriginSnapshot:
    """統合先の版 1 つと、その由来 (統合元のプロジェクトの版) 1 件 (ADR 0113, Issue #1660)。

    Attributes:
        version_id: この DB の `dataset_versions.id`。
        dataset_name: この DB のデータセット名。
        version_name: この DB の版の名前。
        parent_version_id: この DB の派生元の版 ID。
        is_working: 作業中の版か。
        source_project_name: 統合元のプロジェクト名。
        source_dataset_name: 統合元のデータセット名。
        source_version_id: 統合元の DB での版 ID。
        source_version_name: 統合元での版の名前。
        transfer_run_id: 取り込んだ操作 (`project_transfer_runs.id`)。
    """

    version_id: int
    dataset_name: str
    version_name: str
    parent_version_id: int | None
    is_working: bool
    source_project_name: str
    source_dataset_name: str
    source_version_id: int
    source_version_name: str
    transfer_run_id: int | None


@dataclass(frozen=True)
class ImageDatasetUsage:
    """画像が使われたデータセット・版・フォルダ・学習テキストの 1 件 (フォルダ所属単位)。"""

    image_id: int
    dataset_id: int
    dataset_name: str
    version_id: int
    version_name: str
    parent_version_id: int | None
    folder_id: int
    dir_name: str
    folder_name: str
    num_repeats: int
    trigger_word: str | None
    file_stem: str
    texts: list[LearningTextSnapshot]


@dataclass(frozen=True)
class TrainingConfigSpec:
    """追加する学習設定 (`TrainingConfig` の列と同名)。秘密の値は呼び出し側で除去済みであること。"""

    source_kind: str
    source_file_name: str
    raw_content: str
    normalized_json: str
    unmapped_json: str
    target_script: str | None = None
    output_name: str | None = None
    base_model: str | None = None
    resolution: str | None = None
    network_dim: int | None = None
    network_alpha: float | None = None
    learning_rate: float | None = None


@dataclass(frozen=True)
class TrainingConfigSnapshot:
    """保存済みの学習設定 (`TrainingConfig` の列と同名)。"""

    id: int
    dataset_id: int
    version_id: int | None
    source_kind: str
    source_file_name: str
    raw_content: str
    normalized_json: str
    unmapped_json: str
    target_script: str | None
    output_name: str | None
    base_model: str | None
    resolution: str | None
    network_dim: int | None
    network_alpha: float | None
    learning_rate: float | None
    created_at: datetime.datetime


@dataclass(frozen=True)
class TagCopyResult:
    """学習テキストをライブラリの `Tag` へ写した結果。"""

    folders: int
    images: int
    tags_added: int
    tags_skipped: int
    dry_run: bool
    # 追加 (予定) の行のうち tag_db の既存タグへ紐付いた行数と、tag_db に無かったタグ (Issue #1705)
    tags_with_tag_id: int = 0
    unregistered_tags: tuple[str, ...] = ()
    # `register_unknown_tags=True` で user DB へ登録した (dry-run では登録する予定の) タグ
    registered_tags: tuple[str, ...] = ()
    # `align=True` で削除した (dry-run では削除する予定の) 行数 (Issue #1736)
    tags_removed: int = 0
    # 同じ語の却下されていない MANUAL_EDIT 行がある / 却下済みの語のため作らなかった要素数 (ADR 0104 §3)
    tags_skipped_manual: int = 0
    tags_skipped_rejected: int = 0


@dataclass(frozen=True)
class TagSyncResult:
    """擬似モデル `KOHYA_DATASET` の `Tag` 行を、取り込み・修復で足した結果 (ADR 0104 §1・§4)。

    取り込み・修復は追加だけを行うため、`tags_removed` は常に 0。
    """

    images: int
    tags_added: int
    tags_removed: int
    # 追加した行のうち tag_db の既存タグへ紐付いた行数と、tag_db に無かったタグ (Issue #1705)
    tags_with_tag_id: int = 0
    unregistered_tags: tuple[str, ...] = ()
    # 同じ語の却下されていない MANUAL_EDIT 行がある / 却下済みの語のため作らなかった要素数 (ADR 0104 §3)
    tags_skipped_manual: int = 0
    tags_skipped_rejected: int = 0


@dataclass(frozen=True)
class TagIdBackfillResult:
    """`KOHYA_DATASET` の `tag_id` が空の行を tag_db で再照会して埋めた結果 (Issue #1705)。

    Attributes:
        rows: 対象にした `tag_id` が空の行数。
        tags: 対象の行の、異なるタグ (表記) の数。
        rows_filled: `tag_id` を埋めた (dry-run では埋める予定の) 行数。
        registered_tags: user DB へ登録した (dry-run では登録する予定の) タグ。
        unregistered_tags: tag_db に無く、登録しなかったタグ (dry-run では登録予定を除く)。
        available: tag_db を照会できたか。False なら何も変えていない。
        dry_run: 書き込まなかったか。
    """

    rows: int
    tags: int
    rows_filled: int
    registered_tags: tuple[str, ...]
    unregistered_tags: tuple[str, ...]
    available: bool
    dry_run: bool


@dataclass(frozen=True)
class TagRevokeResult:
    """擬似モデル `KOHYA_DATASET` の `Tag` 行を取り消した結果。"""

    folders: int
    images: int
    tags_removed: int
    dry_run: bool

    @property
    def tags_revoked(self) -> int:
        """`tags_removed` の別名。"""
        return self.tags_removed


def _dump_elements(elements: list[str]) -> str:
    # 日本語などをエスケープせずに保存する
    return json.dumps(elements, ensure_ascii=False)


def _load_elements(elements_json: str) -> list[str]:
    loaded = json.loads(elements_json)
    return [str(element) for element in loaded]


def _append_unique(collected: list[str], elements: Collection[str]) -> None:
    """空でなく未収集の要素だけを、順序を保って `collected` へ足す。"""
    for element in elements:
        if element and element not in collected:
            collected.append(element)


def _text_elements(folder_image: DatasetFolderImage, extension: str) -> list[str] | None:
    """フォルダ内の画像の `extension` の学習テキストの要素を返す。その学習テキストが無ければ None。"""
    texts = [
        text
        for text in sorted(folder_image.learning_texts, key=lambda t: t.id)
        if text.extension == extension
    ]
    if not texts:
        return None
    elements: list[str] = []
    for text in texts:
        _append_unique(elements, _load_elements(text.elements_json))
    return elements


def _term_key(tag: str) -> str:
    """手動タグ・却下済みの語と同じ語かを比べる照合キー (ADR 0104 §3)。

    タグ照会と同じ `TagCleaner.clean_format().strip()` に、大文字小文字の違いを無視するための
    `lower()` を足す (`tags` コマンドの照合と同じ)。表記の書き換えには使わない。
    """
    # TagCleaner は型注釈を持たないため、str として受け取ってから整える
    cleaned: str = TagCleaner.clean_format(tag)
    return cleaned.strip().lower()


@dataclass
class _BlockedTerms:
    """画像ごとの、`KOHYA_DATASET` 行を作らない語の照合キー (ADR 0104 §3)。"""

    manual: dict[int, set[str]] = field(default_factory=dict)
    rejected: dict[int, set[str]] = field(default_factory=dict)
    _keys: dict[str, str] = field(default_factory=dict)

    def key(self, tag: str) -> str:
        cached = self._keys.get(tag)
        if cached is None:
            cached = self._keys[tag] = _term_key(tag)
        return cached

    def reason(self, image_id: int, element: str) -> Literal["manual", "rejected"] | None:
        """要素を作らない理由。却下を手動タグより優先する。作ってよければ None。"""
        rejected = self.rejected.get(image_id)
        manual = self.manual.get(image_id)
        if not rejected and not manual:
            return None
        term = self.key(element)
        if rejected and term in rejected:
            return "rejected"
        if manual and term in manual:
            return "manual"
        return None


@dataclass
class _KohyaAdditionPlan:
    """足す要素と、既存の行・§3 の規則で足さない要素の件数。"""

    pending: list[tuple[int, str]] = field(default_factory=list)
    unchanged: int = 0
    skipped_manual: int = 0
    skipped_rejected: int = 0


def _new_kohya_tags(model_id: int, pending: list[tuple[int, str]], lookup: TagIdLookup | None) -> list[Tag]:
    """足す要素から `KOHYA_DATASET` の `Tag` 行を作る。表記は要素のまま、`tag_id` は照会結果から。"""
    tag_ids = lookup.tag_ids if lookup is not None else {}
    return [
        Tag(
            image_id=image_id,
            model_id=model_id,
            tag=element,
            tag_id=tag_ids.get(element),
            confidence_score=None,
            existing=True,
            is_edited_manually=False,
        )
        for image_id, element in pending
    ]


def _join_elements(elements: list[str]) -> str:
    return ", ".join(elements)


def _resolve_version_id(version_or_id: int | DatasetVersion) -> int:
    return version_or_id.id if isinstance(version_or_id, DatasetVersion) else version_or_id


def _normalize_extension(extension: str) -> str:
    return extension if extension.startswith(".") else f".{extension}"


def _collect_elements_by_image(folders: list[DatasetFolder], extension: str) -> dict[int, list[str]]:
    """フォルダ群の学習テキストの要素を、画像ごとの和集合 (最初に現れた順) にまとめる。"""
    elements_by_image: dict[int, list[str]] = {}
    for folder in folders:
        for folder_image in sorted(folder.images, key=lambda i: i.id):
            for text in folder_image.learning_texts:
                if text.extension != extension:
                    continue
                collected = elements_by_image.setdefault(folder_image.image_id, [])
                for element in _load_elements(text.elements_json):
                    if element and element not in collected:
                        collected.append(element)
    return elements_by_image


def _to_config_snapshot(config: TrainingConfig) -> TrainingConfigSnapshot:
    return TrainingConfigSnapshot(
        id=config.id,
        dataset_id=config.dataset_id,
        version_id=config.version_id,
        source_kind=config.source_kind,
        source_file_name=config.source_file_name,
        raw_content=config.raw_content,
        normalized_json=config.normalized_json,
        unmapped_json=config.unmapped_json,
        target_script=config.target_script,
        output_name=config.output_name,
        base_model=config.base_model,
        resolution=config.resolution,
        network_dim=config.network_dim,
        network_alpha=config.network_alpha,
        learning_rate=config.learning_rate,
        created_at=config.created_at,
    )


def _copy_folders_from_version(base_version: DatasetVersion) -> list[DatasetFolder]:
    """派生元の版のフォルダ・画像所属・学習テキストを全量コピーした新しい ORM 行群を返す。"""
    copied_folders: list[DatasetFolder] = []
    for base_folder in sorted(base_version.folders, key=lambda f: (f.position, f.id)):
        folder = DatasetFolder(
            dir_name=base_folder.dir_name,
            name=base_folder.name,
            num_repeats=base_folder.num_repeats,
            trigger_word=base_folder.trigger_word,
            position=base_folder.position,
        )
        for base_image in sorted(base_folder.images, key=lambda i: i.id):
            folder_image = DatasetFolderImage(
                image_id=base_image.image_id,
                file_stem=base_image.file_stem,
            )
            folder_image.learning_texts = [
                DatasetLearningText(
                    extension=base_text.extension,
                    raw_text=base_text.raw_text,
                    elements_json=base_text.elements_json,
                    is_edited=base_text.is_edited,
                )
                for base_text in sorted(base_image.learning_texts, key=lambda t: t.id)
            ]
            folder.images.append(folder_image)
        copied_folders.append(folder)
    return copied_folders


def _reset_folder_image_texts(folder_image: DatasetFolderImage, trigger_word: str | None) -> None:
    """画像の差し替え時に学習テキストをリセットする (既存拡張子を保ちトリガーワードがあればそれだけ残す)。"""
    target_ext: str | None = None
    if any(t.extension == ".txt" for t in folder_image.learning_texts):
        target_ext = ".txt"
    elif folder_image.learning_texts:
        target_ext = folder_image.learning_texts[0].extension
    for text in folder_image.learning_texts:
        if text.extension == target_ext:
            reset_elements = [trigger_word] if trigger_word else []
        else:
            reset_elements = []
        text.elements_json = _dump_elements(reset_elements)
        text.raw_text = _join_elements(reset_elements)
        text.is_edited = True
    if target_ext is None and trigger_word:
        folder_image.learning_texts.append(
            DatasetLearningText(
                extension=".txt",
                raw_text=trigger_word,
                elements_json=_dump_elements([trigger_word]),
                is_edited=True,
            )
        )


def _retarget_trigger_word(
    elements: list[str], old_trigger: str | None, new_trigger: str | None
) -> list[str]:
    """学習テキストの要素のトリガーワードを付け替える (#1699)。

    先頭要素が旧トリガーワードなら取り除き、新しいトリガーワードを先頭に置く。新しいトリガーワードが
    先頭以外にあれば先頭へ移す (版作成ダイアログで付けるときと同じ並び)。先頭以外にある旧トリガーワードは、
    利用者が付けたタグかもしれないので残す。

    Args:
        elements: 学習テキストの要素。
        old_trigger: 付け替える前のトリガーワード。
        new_trigger: 付け替えた後のトリガーワード。`None` なら先頭の旧トリガーワードを外すだけにする。

    Returns:
        付け替えた後の要素。
    """
    result = list(elements)
    if old_trigger and result and result[0] == old_trigger:
        result = result[1:]
    if new_trigger:
        result = [new_trigger, *(element for element in result if element != new_trigger)]
    return result


def _image_has_trigger_word(folder_image: DatasetFolderImage, trigger_word: str, extension: str) -> bool:
    """指定拡張子の学習テキスト要素にトリガーワードが含まれるか判定する。"""
    for text in folder_image.learning_texts:
        if text.extension == extension and trigger_word in _load_elements(text.elements_json):
            return True
    return False


class DatasetRepository(BaseRepository):
    """学習データセットの版・フォルダ・学習テキスト・学習設定を扱う Repository。"""

    def __init__(
        self,
        session_factory: Callable[[], Session] | None = None,
        *,
        tag_id_resolver: TagIdResolutionService | None = None,
    ) -> None:
        """Repository を初期化する。

        Args:
            session_factory: SQLAlchemy セッションファクトリ。`None` なら既定のもの。
            tag_id_resolver: `KOHYA_DATASET` 行の `tag_id` を tag_db で照会するもの (Issue #1705)。
                `None` なら照会せず `tag_id` を空のまま保存する。
        """
        if session_factory is None:
            super().__init__()
        else:
            super().__init__(session_factory)
        self._tag_id_resolver = tag_id_resolver

    def _lookup_tag_ids(self, tags: set[str], *, register: set[str] | None = None) -> TagIdLookup | None:
        """表記のままのタグを tag_db で照会し、`register` のタグだけ登録する。照会できなければ None。"""
        if self._tag_id_resolver is None or not tags:
            return None
        lookup = self._tag_id_resolver.resolve(tags, register=register)
        return lookup if lookup.available else None

    def ensure_dataset(self, name: str, description: str | None = None) -> int:
        """同名のデータセットがあればその ID を、無ければ作成して ID を返す。

        Args:
            name: データセット名 (UNIQUE)。
            description: 新規作成時の説明。既存のデータセットは変更しない。

        Returns:
            `datasets.id`。

        Raises:
            DatasetConflictError: 同時に同名で作成され一意制約に違反した場合。
        """
        with self.session_factory() as session:
            existing_id = session.execute(
                select(Dataset.id).where(Dataset.name == name)
            ).scalar_one_or_none()
            if existing_id is not None:
                return existing_id
            dataset = Dataset(name=name, description=description)
            session.add(dataset)
            try:
                session.commit()
            except IntegrityError as e:
                session.rollback()
                raise DatasetConflictError(f"データセットを作成できません: name='{name}'") from e
            dataset_id: int = dataset.id
            logger.debug(f"データセットを作成: id={dataset_id}, name='{name}'")
            return dataset_id

    def create_version(
        self,
        dataset_id: int,
        name: str,
        parent_version_id: int | None = None,
        *,
        is_working: bool = False,
    ) -> int:
        """データセットに版を作成する。

        Args:
            dataset_id: `datasets.id`。
            name: 版の名前。同じデータセット内で一意。
            parent_version_id: 派生元の版 ID。
            is_working: True なら未確定の「作業中の版」として作る。取り込みが、中身を書き終えるまで
                確定済みの版として見えないようにするために使う。

        Returns:
            `dataset_versions.id`。

        Raises:
            DatasetConflictError: 同じデータセットに同名の版がある、または参照先が存在しない場合。
        """
        with self.session_factory() as session:
            version = DatasetVersion(
                dataset_id=dataset_id, name=name, parent_version_id=parent_version_id, is_working=is_working
            )
            session.add(version)
            try:
                session.commit()
            except IntegrityError as e:
                session.rollback()
                raise DatasetConflictError(
                    f"版を作成できません: dataset_id={dataset_id}, name='{name}'"
                ) from e
            version_id: int = version.id
            logger.debug(f"版を作成: id={version_id}, dataset_id={dataset_id}, name='{name}'")
            return version_id

    def add_folder(self, version_id: int, spec: FolderSpec, images: list[FolderImageSpec]) -> int:
        """版にフォルダと、その画像の所属・学習テキストを 1 トランザクションで追加する。

        途中で制約違反が起きた場合は全体をロールバックし、フォルダ行も画像行も残さない。

        Args:
            version_id: `dataset_versions.id`。
            spec: フォルダの値。
            images: フォルダに所属させる画像と学習テキスト。

        Returns:
            `dataset_folders.id`。

        Raises:
            DatasetConflictError: 同じ版に同名のフォルダがある、同じフォルダに同じ `file_stem` が
                重複する、存在しない画像 ID を参照するなど、制約に違反した場合。
        """
        with self.session_factory() as session:
            folder = DatasetFolder(
                version_id=version_id,
                dir_name=spec.dir_name,
                name=spec.name,
                num_repeats=spec.num_repeats,
                trigger_word=spec.trigger_word,
                position=spec.position,
            )
            for image_spec in images:
                folder_image = DatasetFolderImage(
                    image_id=image_spec.image_id, file_stem=image_spec.file_stem
                )
                folder_image.learning_texts = [
                    DatasetLearningText(
                        extension=text.extension,
                        raw_text=text.raw_text,
                        elements_json=_dump_elements(text.elements),
                        is_edited=False,
                    )
                    for text in image_spec.texts
                ]
                folder.images.append(folder_image)
            session.add(folder)
            try:
                session.commit()
            except IntegrityError as e:
                # UNIQUE / FK 違反はまとめて衝突として扱い、行を一切残さない
                session.rollback()
                raise DatasetConflictError(
                    f"フォルダを追加できません: version_id={version_id}, dir_name='{spec.dir_name}'"
                ) from e
            folder_id: int = folder.id
            logger.debug(
                f"フォルダを追加: id={folder_id}, version_id={version_id}, "
                f"dir_name='{spec.dir_name}', images={len(images)}"
            )
            return folder_id

    def get_version_snapshot(self, version_id: int) -> VersionSnapshot:
        """版の中身 (フォルダ・画像・学習テキスト) を取得する。

        フォルダは `position` 順、画像と学習テキストは登録順に並ぶ。

        Args:
            version_id: `dataset_versions.id`。

        Returns:
            版のスナップショット。

        Raises:
            LookupError: 版が存在しない場合。
        """
        with self.session_factory() as session:
            stmt = (
                select(DatasetVersion)
                .where(DatasetVersion.id == version_id)
                .options(
                    selectinload(DatasetVersion.dataset),
                    selectinload(DatasetVersion.folders)
                    .selectinload(DatasetFolder.images)
                    .selectinload(DatasetFolderImage.learning_texts),
                )
            )
            version = session.execute(stmt).scalar_one_or_none()
            if version is None:
                raise LookupError(f"版が見つかりません: version_id={version_id}")

            folders = [
                FolderSnapshot(
                    id=folder.id,
                    dir_name=folder.dir_name,
                    name=folder.name,
                    num_repeats=folder.num_repeats,
                    trigger_word=folder.trigger_word,
                    position=folder.position,
                    images=[
                        FolderImageSnapshot(
                            image_id=folder_image.image_id,
                            file_stem=folder_image.file_stem,
                            texts=[
                                LearningTextSnapshot(
                                    id=text.id,
                                    extension=text.extension,
                                    raw_text=text.raw_text,
                                    elements=_load_elements(text.elements_json),
                                    is_edited=text.is_edited,
                                )
                                for text in sorted(folder_image.learning_texts, key=lambda t: t.id)
                            ],
                        )
                        for folder_image in sorted(folder.images, key=lambda i: i.id)
                    ],
                )
                for folder in sorted(version.folders, key=lambda f: (f.position, f.id))
            ]
            return VersionSnapshot(
                dataset_name=version.dataset.name,
                version_name=version.name,
                parent_version_id=version.parent_version_id,
                folders=folders,
                is_working=version.is_working,
            )

    def create_working_version(
        self,
        dataset_id: int,
        base_version_id: int | None = None,
        version_name: str | None = None,
    ) -> DatasetVersion:
        """確定済みの版を全量コピーして、編集可能な「作業中の版」(`is_working=True`) を作成する。

        Args:
            dataset_id: `datasets.id`。
            base_version_id: 派生元の確定済み版の ID。`None` なら最新の確定済み版を使う。
            version_name: 作業中の版の名前。`None` なら派生元の名前から自動採番する。

        Returns:
            作成した作業中の版 (`DatasetVersion`)。

        Raises:
            ValueError: 同じデータセットに未確定の作業中の版が既にある、派生元の確定済み版が
                存在しない、または同名の版と衝突した場合。
        """
        if version_name is not None and not version_name.strip():
            raise ValueError("版の名前を空にはできません")

        with self.session_factory() as session:
            existing_working_id = session.execute(
                select(DatasetVersion.id).where(
                    DatasetVersion.dataset_id == dataset_id,
                    DatasetVersion.is_working.is_(True),
                )
            ).scalar_one_or_none()
            if existing_working_id is not None:
                raise ValueError(
                    f"作業中の版が既に存在します: dataset_id={dataset_id}, version_id={existing_working_id}"
                )

            base_stmt = (
                select(DatasetVersion)
                .where(
                    DatasetVersion.dataset_id == dataset_id,
                    DatasetVersion.is_working.is_(False),
                )
                .options(
                    selectinload(DatasetVersion.folders)
                    .selectinload(DatasetFolder.images)
                    .selectinload(DatasetFolderImage.learning_texts)
                )
            )
            if base_version_id is not None:
                base_stmt = base_stmt.where(DatasetVersion.id == base_version_id)
            else:
                base_stmt = base_stmt.order_by(DatasetVersion.id.desc()).limit(1)
            base_version = session.execute(base_stmt).scalar_one_or_none()
            if base_version is None:
                raise ValueError(
                    f"派生元となる確定済みの版が見つかりません: dataset_id={dataset_id}, "
                    f"base_version_id={base_version_id}"
                )

            resolved_name = version_name or self._propose_working_version_name(
                dataset_id, base_version.name, session
            )
            working = DatasetVersion(
                dataset_id=dataset_id,
                name=resolved_name,
                parent_version_id=base_version.id,
                is_working=True,
                folders=_copy_folders_from_version(base_version),
            )
            session.add(working)
            try:
                session.commit()
            except IntegrityError as e:
                session.rollback()
                raise DatasetConflictError(
                    f"作業中の版を作成できません: dataset_id={dataset_id}, name='{resolved_name}'"
                ) from e

            loaded = self._load_detached_version(session, working.id)
            logger.debug(
                f"作業中の版を作成: id={loaded.id}, dataset_id={dataset_id}, "
                f"base_version_id={loaded.parent_version_id}, name='{loaded.name}'"
            )
            return loaded

    @staticmethod
    def _propose_working_version_name(dataset_id: int, base_name: str, session: Session) -> str:
        existing_names = set(
            session.execute(
                select(DatasetVersion.name).where(DatasetVersion.dataset_id == dataset_id)
            ).scalars()
        )
        candidate = f"{base_name}-working"
        suffix = 2
        while candidate in existing_names:
            candidate = f"{base_name}-working-{suffix}"
            suffix += 1
        return candidate

    @staticmethod
    def _load_detached_version(session: Session, version_id: int) -> DatasetVersion:
        stmt = (
            select(DatasetVersion)
            .where(DatasetVersion.id == version_id)
            .options(
                selectinload(DatasetVersion.dataset),
                selectinload(DatasetVersion.folders)
                .selectinload(DatasetFolder.images)
                .selectinload(DatasetFolderImage.learning_texts),
            )
        )
        loaded = session.execute(stmt).scalar_one()
        session.expunge_all()
        return loaded

    @staticmethod
    def _get_working_folder(session: Session, folder_id: int) -> DatasetFolder:
        stmt = (
            select(DatasetFolder)
            .where(DatasetFolder.id == folder_id)
            .options(selectinload(DatasetFolder.version))
        )
        folder = session.execute(stmt).scalar_one_or_none()
        if folder is None:
            raise LookupError(f"フォルダが見つかりません: folder_id={folder_id}")
        if not folder.version.is_working:
            raise ValueError(f"確定済みの版は編集できません: version_id={folder.version.id}")
        return folder

    def update_learning_text_elements(
        self,
        text_id: int | None = None,
        elements: list[str] | None = None,
        *,
        learning_text_id: int | None = None,
    ) -> None:
        """作業中の版の学習テキスト要素を更新し、編集済みにする。`raw_text` は変更しない。

        確定済みの版 (`is_working=False`) に対して呼ぶと ADR 0098 の「版は後から書き換えない」に
        反するため `ValueError` で拒否する。

        Args:
            text_id: `dataset_learning_texts.id`。
            elements: 新しい要素のリスト。
            learning_text_id: `text_id` のキーワード別名。

        Raises:
            LookupError: 学習テキストが存在しない場合。
            ValueError: 確定済みの版 (`is_working=False`) の学習テキストを編集しようとした場合。
        """
        resolved_id = text_id if text_id is not None else learning_text_id
        if resolved_id is None or elements is None:
            raise TypeError("text_id (または learning_text_id) と elements を指定してください")
        with self.session_factory() as session:
            stmt = (
                select(DatasetLearningText)
                .where(DatasetLearningText.id == resolved_id)
                .options(
                    selectinload(DatasetLearningText.folder_image)
                    .selectinload(DatasetFolderImage.folder)
                    .selectinload(DatasetFolder.version)
                )
            )
            text = session.execute(stmt).scalar_one_or_none()
            if text is None:
                raise LookupError(f"学習テキストが見つかりません: text_id={resolved_id}")
            version = text.folder_image.folder.version
            if not version.is_working:
                raise ValueError(f"確定済みの版は編集できません: version_id={version.id}")
            text.elements_json = _dump_elements(elements)
            text.is_edited = True
            session.commit()
            logger.debug(f"学習テキストの要素を更新: id={resolved_id}, elements={len(elements)}")

    def update_working_folder_trigger_word(self, folder_id: int, trigger_word: str | None) -> None:
        """作業中の版のフォルダのトリガーワードを更新する。

        Args:
            folder_id: `dataset_folders.id`。
            trigger_word: トリガーワード。`None` または空文字で解除する。

        Raises:
            LookupError: フォルダが存在しない場合。
            ValueError: 確定済みの版 (`is_working=False`) のフォルダを編集しようとした場合。
        """
        with self.session_factory() as session:
            folder = self._get_working_folder(session, folder_id)
            cleaned = trigger_word.strip() if trigger_word is not None else None
            folder.trigger_word = cleaned or None
            session.commit()
            logger.debug(
                f"トリガーワードを設定: folder_id={folder_id}, trigger_word={folder.trigger_word!r}"
            )

    def set_folder_trigger_word(self, folder_id: int, trigger_word: str | None) -> None:
        """作業中の版のフォルダのトリガーワードを設定する (`update_working_folder_trigger_word` の別名)。"""
        self.update_working_folder_trigger_word(folder_id, trigger_word)

    def update_working_folder_settings(
        self, folder_id: int, num_repeats: int, trigger_word: str | None
    ) -> None:
        """作業中の版のフォルダの繰り返し回数とトリガーワードを 1 トランザクションで更新する (#1699)。

        繰り返し回数を変えたら、Kohya の決まりに合わせてフォルダ名 (`dir_name`) も
        `<繰り返し回数>_<名前>` に付け替える。トリガーワードを変えたら、フォルダ内の `.txt` の
        学習テキストの先頭を付け替える (`_retarget_trigger_word`)。書き出しは学習テキストを
        トリガーワードで書き換えないため (ADR 0098 §5)、編集した時点で学習テキストへ反映する。

        Args:
            folder_id: `dataset_folders.id`。
            num_repeats: 繰り返し回数 (1 以上)。
            trigger_word: トリガーワード。`None` または空文字で解除する。

        Raises:
            LookupError: フォルダが存在しない場合。
            ValueError: 確定済みの版のフォルダを編集しようとした場合、または繰り返し回数が 1 未満の場合。
            DatasetConflictError: 付け替えたフォルダ名が同じ版の別のフォルダと重なる場合 (何も変えない)。
        """
        if num_repeats < 1:
            raise ValueError(f"繰り返し回数は 1 以上にしてください: {num_repeats}")
        cleaned = (trigger_word.strip() if trigger_word is not None else "") or None
        with self.session_factory() as session:
            folder = self._get_working_folder(session, folder_id)
            old_trigger = folder.trigger_word
            dir_name = folder.dir_name
            if folder.num_repeats != num_repeats:
                dir_name = f"{num_repeats}_{folder.name}"
                folder.num_repeats = num_repeats
                folder.dir_name = dir_name
            rewritten = 0
            if old_trigger != cleaned:
                folder.trigger_word = cleaned
                folder_images = session.execute(
                    select(DatasetFolderImage)
                    .where(DatasetFolderImage.folder_id == folder.id)
                    .options(selectinload(DatasetFolderImage.learning_texts))
                ).scalars()
                for folder_image in folder_images:
                    for text in folder_image.learning_texts:
                        if text.extension != ".txt":
                            continue
                        elements = _load_elements(text.elements_json)
                        retargeted = _retarget_trigger_word(elements, old_trigger, cleaned)
                        if retargeted == elements:
                            continue
                        text.elements_json = _dump_elements(retargeted)
                        text.raw_text = _join_elements(retargeted)
                        text.is_edited = True
                        rewritten += 1
            try:
                session.commit()
            except IntegrityError as e:
                session.rollback()
                raise DatasetConflictError(
                    f"フォルダ名が同じ版の別のフォルダと重なります: folder_id={folder_id}, dir_name='{dir_name}'"
                ) from e
            logger.debug(
                f"フォルダ設定を更新: folder_id={folder_id}, dir_name='{dir_name}', "
                f"num_repeats={num_repeats}, trigger_word={cleaned!r}, rewritten_texts={rewritten}"
            )

    def add_image_to_working_folder(
        self,
        folder_id: int,
        image_id: int,
        file_stem: str,
        elements: list[str] | None = None,
        extension: str = ".txt",
        auto_prepend_trigger_word: bool = True,
    ) -> DatasetFolderImage:
        """作業中の版のフォルダに画像と学習テキストを追加する。

        `auto_prepend_trigger_word=True` かつフォルダに `trigger_word` が設定されていて、
        まだ `elements` に含まれていない場合は先頭に付与する。

        Args:
            folder_id: `dataset_folders.id`。
            image_id: 追加する `images.id`。
            file_stem: フォルダ内でのファイル名 (拡張子なし)。
            elements: 学習テキストの要素リスト。
            extension: 学習テキストの拡張子 (既定 `.txt`)。
            auto_prepend_trigger_word: トリガーワードを先頭に自動付与するか。

        Returns:
            追加した `DatasetFolderImage`。

        Raises:
            LookupError: フォルダが存在しない場合。
            ValueError: 確定済みの版に対して呼んだ場合、または同名 `file_stem`・不正 `image_id` 等の制約違反。
        """
        normalized_ext = _normalize_extension(extension)
        with self.session_factory() as session:
            folder = self._get_working_folder(session, folder_id)
            final_elements = list(elements) if elements is not None else []
            if (
                auto_prepend_trigger_word
                and folder.trigger_word
                and folder.trigger_word not in final_elements
            ):
                final_elements = [folder.trigger_word, *final_elements]

            folder_image = DatasetFolderImage(
                folder_id=folder.id,
                image_id=image_id,
                file_stem=file_stem,
                learning_texts=[
                    DatasetLearningText(
                        extension=normalized_ext,
                        raw_text=_join_elements(final_elements),
                        elements_json=_dump_elements(final_elements),
                        is_edited=True,
                    )
                ],
            )
            session.add(folder_image)
            try:
                session.commit()
            except IntegrityError as e:
                session.rollback()
                raise DatasetConflictError(
                    f"フォルダに画像を追加できません: folder_id={folder_id}, file_stem='{file_stem}'"
                ) from e

            loaded = session.execute(
                select(DatasetFolderImage)
                .where(DatasetFolderImage.id == folder_image.id)
                .options(selectinload(DatasetFolderImage.learning_texts))
            ).scalar_one()
            session.expunge_all()
            logger.debug(
                f"作業中のフォルダに画像を追加: folder_id={folder_id}, image_id={image_id}, "
                f"file_stem='{file_stem}'"
            )
            return loaded

    def replace_image_in_working_folder(
        self,
        folder_id: int,
        old_file_stem: str,
        new_image_id: int,
        new_file_stem: str | None = None,
        inherit_texts: bool = True,
    ) -> DatasetFolderImage:
        """作業中の版のフォルダ内の画像を別画像に差し替える。

        `inherit_texts=True` (既定) のときは旧画像の学習テキスト (`raw_text`・`elements`) をそのまま
        引き継ぐ。`False` のときは学習テキストをリセットする (フォルダに `trigger_word` があれば
        `.txt` にそのトリガーワードだけを残し、無ければ空にする)。

        Args:
            folder_id: `dataset_folders.id`。
            old_file_stem: 差し替え元の `file_stem`。
            new_image_id: 差し替え先の `images.id`。
            new_file_stem: 新しい `file_stem`。`None` なら `old_file_stem` を維持する。
            inherit_texts: 旧画像の学習テキストを引き継ぐか (既定 `True`)。

        Returns:
            更新後の `DatasetFolderImage`。

        Raises:
            LookupError: フォルダまたは差し替え元の画像が存在しない場合。
            ValueError: 確定済みの版に対して呼んだ場合、または制約違反。
        """
        with self.session_factory() as session:
            folder = self._get_working_folder(session, folder_id)
            folder_image = session.execute(
                select(DatasetFolderImage)
                .where(
                    DatasetFolderImage.folder_id == folder_id,
                    DatasetFolderImage.file_stem == old_file_stem,
                )
                .options(selectinload(DatasetFolderImage.learning_texts))
            ).scalar_one_or_none()
            if folder_image is None:
                raise LookupError(
                    f"フォルダ内に画像が見つかりません: folder_id={folder_id}, file_stem='{old_file_stem}'"
                )

            folder_image.image_id = new_image_id
            if new_file_stem is not None:
                folder_image.file_stem = new_file_stem
            if not inherit_texts:
                _reset_folder_image_texts(folder_image, folder.trigger_word)

            try:
                session.commit()
            except IntegrityError as e:
                session.rollback()
                raise DatasetConflictError(
                    f"フォルダ内の画像を差し替えできません: folder_id={folder_id}, "
                    f"old_file_stem='{old_file_stem}'"
                ) from e

            loaded = session.execute(
                select(DatasetFolderImage)
                .where(DatasetFolderImage.id == folder_image.id)
                .options(selectinload(DatasetFolderImage.learning_texts))
            ).scalar_one()
            session.expunge_all()
            logger.debug(
                f"作業中のフォルダの画像を差し替え: folder_id={folder_id}, "
                f"file_stem='{loaded.file_stem}', new_image_id={new_image_id}, "
                f"inherit_texts={inherit_texts}"
            )
            return loaded

    def remove_image_from_working_folder(self, folder_id: int, file_stem: str) -> None:
        """作業中の版のフォルダから画像とその学習テキストを削除する。

        Args:
            folder_id: `dataset_folders.id`。
            file_stem: 削除する画像の `file_stem`。

        Raises:
            LookupError: フォルダまたは対象の画像が存在しない場合。
            ValueError: 確定済みの版に対して呼んだ場合。
        """
        with self.session_factory() as session:
            self._get_working_folder(session, folder_id)
            folder_image = session.execute(
                select(DatasetFolderImage).where(
                    DatasetFolderImage.folder_id == folder_id,
                    DatasetFolderImage.file_stem == file_stem,
                )
            ).scalar_one_or_none()
            if folder_image is None:
                raise LookupError(
                    f"フォルダ内に画像が見つかりません: folder_id={folder_id}, file_stem='{file_stem}'"
                )
            session.delete(folder_image)
            session.commit()
            logger.debug(f"作業中のフォルダから画像を削除: folder_id={folder_id}, file_stem='{file_stem}'")

    def find_images_missing_trigger_word(
        self,
        version_id: int | DatasetVersion,
        extension: str = ".txt",
    ) -> list[DatasetFolderImage]:
        """トリガーワードが設定されたフォルダ内で、学習テキスト要素にそのトリガーワードを含まない画像を返す。

        Args:
            version_id: `dataset_versions.id` または `DatasetVersion`。
            extension: 検査する学習テキストの拡張子 (既定 `.txt`)。

        Returns:
            トリガーワードが欠落している `DatasetFolderImage` のリスト。

        Raises:
            LookupError: 版が存在しない場合。
        """
        resolved_id = _resolve_version_id(version_id)
        normalized_ext = _normalize_extension(extension)
        with self.session_factory() as session:
            if session.get(DatasetVersion, resolved_id) is None:
                raise LookupError(f"版が見つかりません: version_id={resolved_id}")
            stmt = (
                select(DatasetFolder)
                .where(DatasetFolder.version_id == resolved_id)
                .options(
                    selectinload(DatasetFolder.images).selectinload(DatasetFolderImage.learning_texts),
                    selectinload(DatasetFolder.images).selectinload(DatasetFolderImage.image),
                    selectinload(DatasetFolder.images).selectinload(DatasetFolderImage.folder),
                )
                .order_by(DatasetFolder.position, DatasetFolder.id)
            )
            folders = list(session.execute(stmt).scalars())
            missing: list[DatasetFolderImage] = []
            for folder in folders:
                if not folder.trigger_word:
                    continue
                for folder_image in sorted(folder.images, key=lambda i: i.id):
                    if not _image_has_trigger_word(folder_image, folder.trigger_word, normalized_ext):
                        missing.append(folder_image)
            session.expunge_all()
            return missing

    def commit_working_version(
        self,
        version_id: int | DatasetVersion,
        version_name: str | None = None,
    ) -> DatasetVersion:
        """作業中の版を確定して不変 (`is_working=False`) にする。

        Args:
            version_id: 確定する作業中の版の ID または `DatasetVersion`。
            version_name: 確定時の新しい版名。`None` なら現在の名前を維持する。

        Returns:
            確定した `DatasetVersion` (`is_working=False`)。

        Raises:
            LookupError: 版が存在しない場合。
            ValueError: 既に確定済みの版に対して呼んだ場合、版名が空の場合、または版名が衝突した場合。
        """
        resolved_id = _resolve_version_id(version_id)
        if version_name is not None and not version_name.strip():
            raise ValueError("版の名前を空にはできません")
        with self.session_factory() as session:
            version = session.get(DatasetVersion, resolved_id)
            if version is None:
                raise LookupError(f"版が見つかりません: version_id={resolved_id}")
            if not version.is_working:
                raise ValueError(f"既に確定済みの版です: version_id={resolved_id}")
            if version_name is not None:
                version.name = version_name
            version.is_working = False
            try:
                session.commit()
            except IntegrityError as e:
                session.rollback()
                raise DatasetConflictError(
                    f"作業中の版を確定できません: version_id={resolved_id}, name={version.name!r}"
                ) from e
            loaded = self._load_detached_version(session, resolved_id)
            logger.debug(f"作業中の版を確定: id={loaded.id}, name='{loaded.name}'")
            return loaded

    def finalize_imported_version(self, version_id: int) -> None:
        """取り込みで作った作業中の版を、中身を読み戻さずに確定済み (`is_working=False`) にする。

        `commit_working_version` と同じ確定だが、版全体を読み込んで返さない。取り込みの最後に使う。

        Args:
            version_id: 確定する作業中の版の ID。

        Raises:
            LookupError: 版が存在しない場合。
            ValueError: 既に確定済みの版に対して呼んだ場合。
        """
        with self.session_factory() as session:
            version = session.get(DatasetVersion, version_id)
            if version is None:
                raise LookupError(f"版が見つかりません: version_id={version_id}")
            if not version.is_working:
                raise ValueError(f"既に確定済みの版です: version_id={version_id}")
            version.is_working = False
            session.commit()
            logger.debug(f"取り込んだ版を確定: id={version_id}")

    def delete_imported_version(self, version_id: int, training_config_ids: list[int]) -> None:
        """取り込みの途中で失敗した版を、確定済みかどうかによらず、フォルダ・学習設定ごと削除する。

        取り込みの後始末専用。取り込みの最後の工程 (タグ同期) が失敗した場合は、版が既に確定済みなので
        `discard_working_version` では消せない。版の削除でフォルダ・画像所属・学習テキストも消える。
        学習設定は版の削除で `version_id` が NULL になるだけなので、渡された ID を明示的に削除する。

        Args:
            version_id: 削除する版の ID。無ければ何もしない。
            training_config_ids: 同じ取り込みで追加した学習設定の ID。
        """
        with self.session_factory() as session:
            if training_config_ids:
                session.execute(delete(TrainingConfig).where(TrainingConfig.id.in_(training_config_ids)))
            version = session.get(DatasetVersion, version_id)
            if version is not None:
                session.delete(version)
            session.commit()
            logger.debug(f"取り込みの途中の版を削除: id={version_id}, configs={len(training_config_ids)}")

    def discard_working_version(self, version_id: int | DatasetVersion) -> None:
        """作業中の版 (`is_working=True`) を破棄し、そのフォルダ・画像所属・学習テキストを削除する。

        確定済みの版 (`is_working=False`) は破棄できない。

        Args:
            version_id: 破棄する作業中の版の ID または `DatasetVersion`。

        Raises:
            LookupError: 版が存在しない場合。
            ValueError: 確定済みの版 (`is_working=False`) を破棄しようとした場合。
        """
        resolved_id = _resolve_version_id(version_id)
        with self.session_factory() as session:
            version = session.get(DatasetVersion, resolved_id)
            if version is None:
                raise LookupError(f"版が見つかりません: version_id={resolved_id}")
            if not version.is_working:
                raise ValueError(f"確定済みの版は破棄できません: version_id={resolved_id}")
            session.delete(version)
            session.commit()
            logger.debug(f"作業中の版を破棄: id={resolved_id}")

    def add_training_config(self, dataset_id: int, version_id: int | None, spec: TrainingConfigSpec) -> int:
        """学習設定を追加する。

        Args:
            dataset_id: `datasets.id`。
            version_id: 対応する版の ID。版に紐づかない場合は `None`。
            spec: 学習設定の値。

        Returns:
            `training_configs.id`。

        Raises:
            DatasetConflictError: 参照先のデータセット・版が存在しない場合。
        """
        with self.session_factory() as session:
            values = {field.name: getattr(spec, field.name) for field in fields(spec)}
            config = TrainingConfig(dataset_id=dataset_id, version_id=version_id, **values)
            session.add(config)
            try:
                session.commit()
            except IntegrityError as e:
                session.rollback()
                raise DatasetConflictError(
                    f"学習設定を追加できません: dataset_id={dataset_id}, version_id={version_id}"
                ) from e
            config_id: int = config.id
            logger.debug(
                f"学習設定を追加: id={config_id}, dataset_id={dataset_id}, source_kind='{spec.source_kind}'"
            )
            return config_id

    def list_training_configs(self, dataset_id: int) -> list[TrainingConfigSnapshot]:
        """データセットの学習設定を登録順に返す。

        Args:
            dataset_id: `datasets.id`。

        Returns:
            学習設定のリスト。無ければ空。
        """
        with self.session_factory() as session:
            stmt = (
                select(TrainingConfig)
                .where(TrainingConfig.dataset_id == dataset_id)
                .order_by(TrainingConfig.id)
            )
            return [_to_config_snapshot(config) for config in session.execute(stmt).scalars()]

    def get_training_config(self, config_id: int) -> TrainingConfigSnapshot:
        """学習設定を 1 件取得する。

        Args:
            config_id: `training_configs.id`。

        Returns:
            学習設定。

        Raises:
            LookupError: 学習設定が存在しない場合。
        """
        with self.session_factory() as session:
            config = session.get(TrainingConfig, config_id)
            if config is None:
                raise LookupError(f"学習設定が見つかりません: config_id={config_id}")
            return _to_config_snapshot(config)

    def copy_learning_texts_to_tags(
        self,
        version_id: int,
        dir_names: list[str] | None = None,
        extension: str = ".txt",
        dry_run: bool = False,
        register_unknown_tags: bool = False,
        align: bool = False,
    ) -> TagCopyResult:
        """版の学習テキストの要素を、画像直下の `Tag` へ擬似モデル `KOHYA_DATASET` の行として写す。

        ADR 0104 の規則に従う:

        - 対象は選んだフォルダ (`None` なら版の全フォルダ) の、指定した拡張子の学習テキスト。
          同じ画像が対象の複数フォルダにあるときは要素の和集合を写す。
        - 表記は要素のまま (`clean_format` で書き換えない)。`tag_id` は tag_db の既存タグを照会して
          紐付け、未登録のタグは登録せず空にする (Issue #1705)。`register_unknown_tags=True` なら
          写す要素の未登録タグだけを user DB へ登録して紐付ける。`existing=True`, `is_edited_manually=False`。
        - 同じ画像に同じ語の却下されていない `MANUAL_EDIT` 行がある要素と、その画像でどれかのモデルの
          行が却下している語の要素は作らない (ADR 0104 §3、Issue #1736)。
        - 既定は追加だけを行う。`KOHYA_DATASET` の同じ行が既にあれば飛ばし、他のモデルの行には触れない。
        - `align=True` なら、対象の学習テキストを持つ画像の `KOHYA_DATASET` 行を選んだ版の要素に揃える
          (Issue #1736)。要素に無い行を削除する。却下済みの行は却下の記録として残し、学習テキストの
          無い画像は揃える対象にしない。
        - 1 トランザクションで行い、途中で失敗したら何も残さない。

        Args:
            version_id: `dataset_versions.id`。
            dir_names: 対象のフォルダ名。`None` なら版の全フォルダ。
            extension: 写す学習テキストの拡張子 (例: `.txt`)。
            dry_run: True なら件数だけ数えて書き込まない (擬似モデル行も作らない)。
            register_unknown_tags: True なら写す要素のうち tag_db に無いタグを user DB へ登録する。
                dry-run では登録せず、登録予定として `registered_tags` に返す。
            align: True なら追加に加えて、選んだ版の要素に無い `KOHYA_DATASET` 行を削除する。

        Returns:
            追加・削除・飛ばした件数。

        Raises:
            LookupError: 版、または指定したフォルダが存在しない場合。
        """
        with self.session_factory() as session:
            if session.get(DatasetVersion, version_id) is None:
                raise LookupError(f"版が見つかりません: version_id={version_id}")
            folders = self._load_version_folders(session, version_id)
            if dir_names is not None:
                unknown = sorted(set(dir_names) - {folder.dir_name for folder in folders})
                if unknown:
                    raise LookupError(f"フォルダが見つかりません: {', '.join(unknown)}")
                folders = [folder for folder in folders if folder.dir_name in set(dir_names)]

            elements_by_image = _collect_elements_by_image(folders, _normalize_extension(extension))

            model_id = ModelRepository.get_or_create_kohya_dataset_model(session)
            existing = self._load_kohya_rows(session, model_id, list(elements_by_image))
            plan = self._plan_kohya_additions(session, elements_by_image, existing)
            remove_ids: list[int] = []
            if align:
                remove_ids = [
                    row_id
                    for (image_id, tag), (row_id, rejected) in existing.items()
                    if not rejected and tag not in elements_by_image[image_id]
                ]

            elements = {element for _, element in plan.pending}
            lookup = self._lookup_tag_ids(
                elements, register=elements if register_unknown_tags and not dry_run else None
            )
            registered = lookup.registered if lookup is not None else ()
            unregistered = lookup.unregistered if lookup is not None else ()
            if register_unknown_tags and dry_run:
                # dry-run では登録しないため、未登録タグ全部を登録予定として返す
                registered, unregistered = unregistered, ()
            new_tags = _new_kohya_tags(model_id, plan.pending, lookup)
            result = TagCopyResult(
                folders=len(folders),
                images=len(elements_by_image),
                tags_added=len(new_tags),
                tags_skipped=plan.unchanged,
                dry_run=dry_run,
                # dry-run の登録予定のタグも、実行すれば紐付くので数える
                tags_with_tag_id=sum(
                    1 for tag in new_tags if tag.tag_id is not None or (dry_run and tag.tag in registered)
                ),
                unregistered_tags=unregistered,
                registered_tags=registered,
                tags_removed=len(remove_ids),
                tags_skipped_manual=plan.skipped_manual,
                tags_skipped_rejected=plan.skipped_rejected,
            )
            if dry_run:
                session.rollback()
                return result
            for offset in range(0, len(remove_ids), self.BATCH_CHUNK_SIZE):
                chunk = remove_ids[offset : offset + self.BATCH_CHUNK_SIZE]
                session.execute(delete(Tag).where(Tag.id.in_(chunk)))
            session.add_all(new_tags)
            session.commit()
            logger.debug(
                f"学習テキストを Tag へ写す: version_id={version_id}, align={align}, "
                f"folders={result.folders}, images={result.images}, added={result.tags_added}, "
                f"removed={result.tags_removed}, skipped={result.tags_skipped}, "
                f"skipped_manual={result.tags_skipped_manual}, skipped_rejected={result.tags_skipped_rejected}"
            )
            return result

    def add_kohya_tags_for_version(self, version_id: int, extension: str = ".txt") -> TagSyncResult:
        """取り込んだ版の学習テキストを、`KOHYA_DATASET` 行が 1 件も無い画像にだけ足す (ADR 0104 §1)。

        Kohya 取り込みと版の作成の最後に呼ぶ。追加だけを行い、行の削除も版の新旧の判定もしない。
        `KOHYA_DATASET` 行を 1 件でも持つ画像 (却下済みの行だけでも) には触れない。同じ語の却下されて
        いない `MANUAL_EDIT` 行がある要素と、その画像で却下された語の要素は作らない (§3)。

        Args:
            version_id: `dataset_versions.id`。
            extension: 写す学習テキストの拡張子 (例: `.txt`)。

        Returns:
            対象にした画像数 (学習テキストを持ち `KOHYA_DATASET` 行の無い画像) と、追加・飛ばした件数。

        Raises:
            LookupError: 版が存在しない場合。
        """
        with self.session_factory() as session:
            if session.get(DatasetVersion, version_id) is None:
                raise LookupError(f"版が見つかりません: version_id={version_id}")
            folders = self._load_version_folders(session, version_id)
            elements_by_image = _collect_elements_by_image(folders, _normalize_extension(extension))
            model_id = ModelRepository.get_or_create_kohya_dataset_model(session)
            has_rows = self._images_with_kohya_rows(session, model_id, list(elements_by_image))
            targets = {
                image_id: elements
                for image_id, elements in elements_by_image.items()
                if image_id not in has_rows
            }
            result = self._add_planned_kohya_tags(session, model_id, targets)
            session.commit()
        logger.debug(
            f"取り込んだ版の学習テキストを Tag へ足す: version_id={version_id}, images={result.images}, "
            f"added={result.tags_added}, skipped_manual={result.tags_skipped_manual}, "
            f"skipped_rejected={result.tags_skipped_rejected}"
        )
        return result

    def fill_missing_kohya_tags(
        self, dataset_ids: Collection[int] | None = None, extension: str = ".txt", dry_run: bool = False
    ) -> TagSyncResult:
        """`KOHYA_DATASET` 行が 1 件も無い画像へ、学習テキストの要素を足す (ADR 0104 §4、Issue #1736)。

        取り込み直さずに既存のプロジェクトを修復する入口。既存の行は消さない。写す要素と §3 の規則は
        `fill_missing_kohya_tags_in_session` を参照。

        Args:
            dataset_ids: 対象の `datasets.id`。`None` ならプロジェクトの全データセット。
            extension: 写す学習テキストの拡張子 (例: `.txt`)。
            dry_run: True なら件数だけを数えて書き込まない。

        Returns:
            足した画像数と、追加・飛ばした件数。

        Raises:
            LookupError: 指定したデータセットが存在しない場合。
        """
        with self.session_factory() as session:
            result = self.fill_missing_kohya_tags_in_session(session, dataset_ids, extension)
            if dry_run:
                session.rollback()
            else:
                session.commit()
        logger.info(
            f"KOHYA_DATASET の Tag が無い画像へ学習テキストを足す: images={result.images}, "
            f"added={result.tags_added}, skipped_manual={result.tags_skipped_manual}, "
            f"skipped_rejected={result.tags_skipped_rejected}, dry_run={dry_run}"
        )
        return result

    def fill_missing_kohya_tags_in_session(
        self, session: Session, dataset_ids: Collection[int] | None = None, extension: str = ".txt"
    ) -> TagSyncResult:
        """`fill_missing_kohya_tags` と同じ追加を、呼び出し元のセッションで行う。commit はしない。

        対象は、対象のデータセットのいずれかの版に属し、`KOHYA_DATASET` 行を 1 件も持たない画像。
        画像ごとに、対象のデータセットごとに「その画像が属するフォルダに学習テキストがある確定済みの版の
        うち最も新しい版」の要素をとり、データセット間の和集合を足す。版の新旧は `_versions_newest_first`
        の規則で決める。§3 の規則 (同じ語の `MANUAL_EDIT` 行・却下済みの語は作らない) に従う。
        プロジェクトの統合 (#1660) も、版の取り込みと同じトランザクションでこれを使う。

        Args:
            session: 書き込み先のセッション。
            dataset_ids: 対象の `datasets.id`。`None` ならプロジェクトの全データセット。
            extension: 写す学習テキストの拡張子 (例: `.txt`)。

        Returns:
            足した画像数と、追加・飛ばした件数。

        Raises:
            LookupError: 指定したデータセットが存在しない場合。
        """
        known = set(session.execute(select(Dataset.id)).scalars().all())
        if dataset_ids is None:
            targets = known
        else:
            targets = set(dataset_ids)
            missing = sorted(targets - known)
            if missing:
                raise LookupError(
                    f"データセットが見つかりません: dataset_id={', '.join(map(str, missing))}"
                )
        image_ids = (
            sorted(
                session.execute(
                    select(DatasetFolderImage.image_id)
                    .join(DatasetFolder, DatasetFolder.id == DatasetFolderImage.folder_id)
                    .join(DatasetVersion, DatasetVersion.id == DatasetFolder.version_id)
                    .where(DatasetVersion.dataset_id.in_(targets))
                    .distinct()
                )
                .scalars()
                .all()
            )
            if targets
            else []
        )
        if not image_ids:
            return TagSyncResult(images=0, tags_added=0, tags_removed=0)
        model_id = ModelRepository.get_or_create_kohya_dataset_model(session)
        has_rows = self._images_with_kohya_rows(session, model_id, image_ids)
        without_rows = [image_id for image_id in image_ids if image_id not in has_rows]
        versions = {
            dataset_id: version_ids
            for dataset_id, version_ids in self._versions_newest_first(session).items()
            if dataset_id in targets
        }
        desired = self._collect_desired_elements(
            session, versions, without_rows, _normalize_extension(extension)
        )
        result = self._add_planned_kohya_tags(session, model_id, desired)
        logger.debug(
            f"KOHYA_DATASET の Tag が無い画像へ足す: datasets={sorted(targets)}, images={result.images}, "
            f"added={result.tags_added}"
        )
        return result

    @staticmethod
    def _load_version_folders(session: Session, version_id: int) -> list[DatasetFolder]:
        """版のフォルダを、画像と学習テキストを読み込んだ状態で並び順に返す。"""
        stmt = (
            select(DatasetFolder)
            .where(DatasetFolder.version_id == version_id)
            .options(selectinload(DatasetFolder.images).selectinload(DatasetFolderImage.learning_texts))
            .order_by(DatasetFolder.position, DatasetFolder.id)
        )
        return list(session.execute(stmt).scalars())

    def _images_with_kohya_rows(self, session: Session, model_id: int, image_ids: list[int]) -> set[int]:
        """`KOHYA_DATASET` 行を 1 件以上 (却下済みを含む) 持つ画像 ID を返す。"""
        found: set[int] = set()
        for offset in range(0, len(image_ids), self.BATCH_CHUNK_SIZE):
            chunk = image_ids[offset : offset + self.BATCH_CHUNK_SIZE]
            found.update(
                image_id
                for image_id in session.execute(
                    select(Tag.image_id).where(Tag.model_id == model_id, Tag.image_id.in_(chunk)).distinct()
                ).scalars()
                if image_id is not None
            )
        return found

    def _load_kohya_rows(
        self, session: Session, model_id: int, image_ids: list[int]
    ) -> dict[tuple[int, str], tuple[int, bool]]:
        """画像の `KOHYA_DATASET` 行を (画像, 表記) -> (行 ID, 却下済みか) で返す。"""
        rows: dict[tuple[int, str], tuple[int, bool]] = {}
        for offset in range(0, len(image_ids), self.BATCH_CHUNK_SIZE):
            chunk = image_ids[offset : offset + self.BATCH_CHUNK_SIZE]
            for row in session.execute(
                select(Tag.id, Tag.image_id, Tag.tag, Tag.rejected_at).where(
                    Tag.model_id == model_id, Tag.image_id.in_(chunk)
                )
            ).all():
                if row.image_id is not None:
                    rows[(row.image_id, row.tag)] = (row.id, row.rejected_at is not None)
        return rows

    def _load_blocked_terms(self, session: Session, image_ids: list[int]) -> _BlockedTerms:
        """画像ごとに、`KOHYA_DATASET` 行を作らない語 (§3) を照合キーで一括に読む。

        却下されていない `MANUAL_EDIT` 行の語と、どれかのモデルの行が却下 (`rejected_at`) している語。
        """
        manual_model_id = session.execute(
            select(Model.id).where(Model.litellm_model_id == MANUAL_EDIT_LITELLM_ID)
        ).scalar_one_or_none()
        condition: ColumnElement[bool] = Tag.rejected_at.is_not(None)
        if manual_model_id is not None:
            condition = or_(condition, Tag.model_id == manual_model_id)
        blocked = _BlockedTerms()
        for offset in range(0, len(image_ids), self.BATCH_CHUNK_SIZE):
            chunk = image_ids[offset : offset + self.BATCH_CHUNK_SIZE]
            for row in session.execute(
                select(Tag.image_id, Tag.tag, Tag.rejected_at).where(Tag.image_id.in_(chunk), condition)
            ).all():
                if row.image_id is None:
                    continue
                target = blocked.rejected if row.rejected_at is not None else blocked.manual
                target.setdefault(row.image_id, set()).add(blocked.key(row.tag))
        return blocked

    def _plan_kohya_additions(
        self,
        session: Session,
        elements_by_image: dict[int, list[str]],
        existing: dict[tuple[int, str], tuple[int, bool]],
    ) -> _KohyaAdditionPlan:
        """足す要素を、既存の行と §3 の規則 (手動タグ・却下済みの語) で分ける。"""
        blocked = self._load_blocked_terms(session, list(elements_by_image))
        plan = _KohyaAdditionPlan()
        for image_id, elements in elements_by_image.items():
            for element in elements:
                current = existing.get((image_id, element))
                if current is not None:
                    if current[1]:
                        plan.skipped_rejected += 1
                    else:
                        plan.unchanged += 1
                    continue
                reason = blocked.reason(image_id, element)
                if reason == "rejected":
                    plan.skipped_rejected += 1
                elif reason == "manual":
                    plan.skipped_manual += 1
                else:
                    plan.pending.append((image_id, element))
        return plan

    def _add_planned_kohya_tags(
        self, session: Session, model_id: int, elements_by_image: dict[int, list[str]]
    ) -> TagSyncResult:
        """`KOHYA_DATASET` 行の無い画像へ、§3 の規則で要素を足して flush する。"""
        plan = self._plan_kohya_additions(session, elements_by_image, {})
        lookup = self._lookup_tag_ids({element for _, element in plan.pending})
        new_tags = _new_kohya_tags(model_id, plan.pending, lookup)
        session.add_all(new_tags)
        session.flush()
        return TagSyncResult(
            images=len(elements_by_image),
            tags_added=len(new_tags),
            tags_removed=0,
            tags_with_tag_id=sum(1 for tag in new_tags if tag.tag_id is not None),
            unregistered_tags=lookup.unregistered if lookup is not None else (),
            tags_skipped_manual=plan.skipped_manual,
            tags_skipped_rejected=plan.skipped_rejected,
        )

    def backfill_kohya_tag_ids(
        self,
        *,
        register_tags: Collection[str] | None = None,
        register_all: bool = False,
        dry_run: bool = False,
    ) -> TagIdBackfillResult:
        """`KOHYA_DATASET` の `tag_id` が空の行を tag_db で再照会して埋める (Issue #1705)。

        表記 (`Tag.tag`) は変えない。tag_db に既にあるタグの行は `tag_id` を埋める。tag_db に無いタグは
        `register_tags` に含まれるものだけを user DB へ登録して埋め、ほかは空のまま残す。
        照会は `TagIdResolutionService` (アノテーション保存の tag_id 解決と同じ経路) で一括に行う。

        Args:
            register_tags: 未登録なら user DB へ登録してよいタグ (表記のまま)。`None` なら登録しない。
            register_all: True なら対象の未登録タグをすべて登録する (`register_tags` より優先)。
            dry_run: True なら照会だけを行い、登録も書き込みもしない。

        Returns:
            対象の行数、埋めた行数、登録したタグ、未登録のまま残るタグ。
        """
        with self.session_factory() as session:
            kohya_model_id = session.execute(
                select(Model.id).where(Model.litellm_model_id == KOHYA_DATASET_LITELLM_ID)
            ).scalar_one_or_none()
            rows = (
                session.execute(
                    select(Tag.id, Tag.tag).where(Tag.model_id == kohya_model_id, Tag.tag_id.is_(None))
                ).all()
                if kohya_model_id is not None
                else []
            )
            tags = {row.tag for row in rows}
            if self._tag_id_resolver is None or not tags:
                return TagIdBackfillResult(
                    rows=len(rows),
                    tags=len(tags),
                    rows_filled=0,
                    registered_tags=(),
                    unregistered_tags=(),
                    available=self._tag_id_resolver is not None,
                    dry_run=dry_run,
                )
            requested: set[str] | None = None
            if register_all:
                requested = set(tags)
            elif register_tags is not None:
                requested = set(register_tags) & tags
            register = None if dry_run else requested
            lookup = self._tag_id_resolver.resolve(tags, register=register)
            if not lookup.available:
                return TagIdBackfillResult(
                    rows=len(rows),
                    tags=len(tags),
                    rows_filled=0,
                    registered_tags=(),
                    unregistered_tags=(),
                    available=False,
                    dry_run=dry_run,
                )
            if dry_run:
                # 登録は照会キー単位なので、表記違いで同じキーのタグも登録予定に含める
                planned = self._tag_id_resolver.same_key_tags(requested or (), lookup.unregistered)
                registered = tuple(sorted(planned))
                unregistered = tuple(tag for tag in lookup.unregistered if tag not in planned)
                rows_filled = sum(1 for row in rows if row.tag in lookup.tag_ids or row.tag in planned)
                session.rollback()
            else:
                registered = lookup.registered
                unregistered = lookup.unregistered
                updates = [
                    {"id": row.id, "tag_id": lookup.tag_ids[row.tag]}
                    for row in rows
                    if row.tag in lookup.tag_ids
                ]
                rows_filled = len(updates)
                for offset in range(0, len(updates), self.BATCH_CHUNK_SIZE):
                    session.execute(update(Tag), updates[offset : offset + self.BATCH_CHUNK_SIZE])
                session.commit()
            result = TagIdBackfillResult(
                rows=len(rows),
                tags=len(tags),
                rows_filled=rows_filled,
                registered_tags=registered,
                unregistered_tags=unregistered,
                available=True,
                dry_run=dry_run,
            )
            logger.debug(
                f"KOHYA_DATASET の tag_id 再照会: rows={result.rows}, filled={result.rows_filled}, "
                f"registered={len(result.registered_tags)}, unregistered={len(result.unregistered_tags)}, "
                f"dry_run={dry_run}"
            )
            return result

    @staticmethod
    def _versions_newest_first(session: Session) -> dict[int, list[int]]:
        """データセットごとに、確定済みの版の ID を新しい順に並べて返す。

        最も新しい版は、確定済み (`is_working=False`) の版のうち、同じデータセットの他の確定済みの版の
        `parent_version_id` に指されていない版 (親の版の連鎖の末端) で、ID が最大のもの。
        取り込みの順番の指定 (`parent_version_id` の連鎖) が無ければ、最後に取り込んだ版になる。
        2 番目以降は、それより新しい版を除いた残りに同じ規則を繰り返して決める。したがって版は必ず
        その子孫より古く、同じ親を持つ版 (連鎖の分岐) があるときは、その時点で末端にある版のうち
        ID の大きい版から順に新しいとみなす。
        `parent_version_id` が循環していて末端が無いときは、残りの ID が最大の版を新しいとみなす。
        作業中の版は並べない。
        """
        rows = session.execute(
            select(DatasetVersion.id, DatasetVersion.dataset_id, DatasetVersion.parent_version_id).where(
                DatasetVersion.is_working.is_(False)
            )
        ).all()
        parents_by_dataset: dict[int, dict[int, int | None]] = {}
        for row in rows:
            parents_by_dataset.setdefault(row.dataset_id, {})[row.id] = row.parent_version_id
        ordered: dict[int, list[int]] = {}
        for dataset_id, parents in parents_by_dataset.items():
            remaining = dict(parents)
            order: list[int] = []
            while remaining:
                referenced = {parent for parent in remaining.values() if parent in remaining}
                leaves = [version_id for version_id in remaining if version_id not in referenced]
                newest = max(leaves) if leaves else max(remaining)
                order.append(newest)
                del remaining[newest]
            ordered[dataset_id] = order
        return ordered

    def _collect_desired_elements(
        self,
        session: Session,
        versions_newest_first: dict[int, list[int]],
        image_ids: list[int],
        extension: str,
    ) -> dict[int, list[str]]:
        """画像ごとに、その画像の学習テキストを持つ最も新しい版の要素を集める (ADR 0104 §1)。

        データセットごとに、画像が属するフォルダに `extension` の学習テキストがある確定済みの版のうち
        最も新しい版を選び、その版で画像が属するフォルダの要素の和集合をとる。データセットごとの
        結果をさらに和集合にする。要素が空の学習テキストも「学習テキストを持つ版」に数える。
        """
        rank: dict[int, tuple[int, int]] = {}
        for dataset_id, version_ids in versions_newest_first.items():
            for position, version_id in enumerate(version_ids):
                rank[version_id] = (dataset_id, position)
        if not rank:
            return {}
        # (画像, データセット) -> (版の新しさの順位, 版 ID, フォルダの並び順で集めた要素)
        chosen: dict[tuple[int, int], tuple[int, int, list[str]]] = {}
        version_ids = sorted(rank)
        for offset in range(0, len(image_ids), self.BATCH_CHUNK_SIZE):
            chunk = image_ids[offset : offset + self.BATCH_CHUNK_SIZE]
            stmt = (
                select(DatasetFolderImage, DatasetFolder.version_id)
                .join(DatasetFolder, DatasetFolder.id == DatasetFolderImage.folder_id)
                .where(DatasetFolder.version_id.in_(version_ids), DatasetFolderImage.image_id.in_(chunk))
                .options(selectinload(DatasetFolderImage.learning_texts))
                .order_by(
                    DatasetFolder.version_id,
                    DatasetFolder.position,
                    DatasetFolder.id,
                    DatasetFolderImage.id,
                )
            )
            for folder_image, version_id in session.execute(stmt).all():
                elements = _text_elements(folder_image, extension)
                if elements is None:
                    continue
                dataset_id, position = rank[version_id]
                key = (folder_image.image_id, dataset_id)
                current = chosen.get(key)
                if current is None or current[0] > position:
                    chosen[key] = (position, version_id, elements)
                elif current[0] == position:
                    # 同じ版の複数フォルダに属する画像はフォルダ間の和集合
                    _append_unique(current[2], elements)
        elements_by_image: dict[int, list[str]] = {}
        for (image_id, _), (_, _, elements) in sorted(chosen.items(), key=lambda item: item[1][1]):
            _append_unique(elements_by_image.setdefault(image_id, []), elements)
        return elements_by_image

    def revoke_learning_texts_from_tags(
        self,
        version_id: int | None = None,
        dir_names: list[str] | None = None,
        dry_run: bool = False,
    ) -> TagRevokeResult:
        """擬似モデル `KOHYA_DATASET` の `Tag` 行だけを一括削除する (Issue #1490 / ADR 0104)。

        - `Tag.model_id` が `KOHYA_DATASET` (`__kohya_dataset__`) の行だけを対象とし、
          `MANUAL_EDIT`・`GENERATION_METADATA`・AI モデルの `Tag` 行には一切触れない。
        - `version_id` を指定したときはその版 (さらに `dir_names` 指定時はそのフォルダ群) に
          所属する画像の `KOHYA_DATASET` 行だけを削除する。
        - `version_id=None` のときはプロジェクト全体の `KOHYA_DATASET` 行を削除する。
        - `dry_run=True` のときは削除される件数だけを数えて書き込まない (擬似モデル行も作らない)。

        Args:
            version_id: `dataset_versions.id`。`None` ならプロジェクト全体。
            dir_names: 対象のフォルダ名 (`version_id` 指定時のみ有効)。`None` なら版の全フォルダ。
            dry_run: True なら件数だけ数えて削除しない。

        Returns:
            取り消した件数。

        Raises:
            ValueError: `version_id=None` で `dir_names` を指定した場合。
            LookupError: 指定した版またはフォルダが存在しない場合。
        """
        if version_id is None and dir_names is not None:
            raise ValueError("dir_names を指定するときは version_id も指定してください")

        with self.session_factory() as session:
            kohya_model_id = session.execute(
                select(Model.id).where(Model.litellm_model_id == KOHYA_DATASET_LITELLM_ID)
            ).scalar_one_or_none()

            if version_id is not None:
                result = self._revoke_version_tags(
                    session,
                    version_id=version_id,
                    dir_names=dir_names,
                    kohya_model_id=kohya_model_id,
                    dry_run=dry_run,
                )
            else:
                result = self._revoke_all_tags(session, kohya_model_id=kohya_model_id, dry_run=dry_run)

            if dry_run:
                session.rollback()
                return result
            session.commit()
            logger.debug(
                f"KOHYA_DATASET の Tag を取り消す: version_id={version_id}, folders={result.folders}, "
                f"images={result.images}, removed={result.tags_removed}"
            )
            return result

    def _revoke_version_tags(
        self,
        session: Session,
        *,
        version_id: int,
        dir_names: list[str] | None,
        kohya_model_id: int | None,
        dry_run: bool,
    ) -> TagRevokeResult:
        if session.get(DatasetVersion, version_id) is None:
            raise LookupError(f"版が見つかりません: version_id={version_id}")
        stmt = (
            select(DatasetFolder)
            .where(DatasetFolder.version_id == version_id)
            .options(selectinload(DatasetFolder.images))
            .order_by(DatasetFolder.position, DatasetFolder.id)
        )
        folders = list(session.execute(stmt).scalars())
        if dir_names is not None:
            unknown = sorted(set(dir_names) - {folder.dir_name for folder in folders})
            if unknown:
                raise LookupError(f"フォルダが見つかりません: {', '.join(unknown)}")
            folders = [folder for folder in folders if folder.dir_name in set(dir_names)]

        image_ids = sorted({folder_image.image_id for folder in folders for folder_image in folder.images})
        tag_ids_to_delete = self._collect_kohya_tag_ids(session, kohya_model_id, image_ids)
        if not dry_run and tag_ids_to_delete:
            for offset in range(0, len(tag_ids_to_delete), self.BATCH_CHUNK_SIZE):
                chunk = tag_ids_to_delete[offset : offset + self.BATCH_CHUNK_SIZE]
                session.execute(delete(Tag).where(Tag.id.in_(chunk)))

        return TagRevokeResult(
            folders=len(folders),
            images=len(image_ids),
            tags_removed=len(tag_ids_to_delete),
            dry_run=dry_run,
        )

    def _collect_kohya_tag_ids(
        self, session: Session, kohya_model_id: int | None, image_ids: list[int]
    ) -> list[int]:
        if kohya_model_id is None or not image_ids:
            return []
        tag_ids: list[int] = []
        for offset in range(0, len(image_ids), self.BATCH_CHUNK_SIZE):
            chunk = image_ids[offset : offset + self.BATCH_CHUNK_SIZE]
            rows = (
                session.execute(
                    select(Tag.id).where(Tag.model_id == kohya_model_id, Tag.image_id.in_(chunk))
                )
                .scalars()
                .all()
            )
            tag_ids.extend(rows)
        return tag_ids

    @staticmethod
    def _revoke_all_tags(session: Session, *, kohya_model_id: int | None, dry_run: bool) -> TagRevokeResult:
        if kohya_model_id is None:
            return TagRevokeResult(folders=0, images=0, tags_removed=0, dry_run=dry_run)
        rows = session.execute(select(Tag.id, Tag.image_id).where(Tag.model_id == kohya_model_id)).all()
        affected_images = {row.image_id for row in rows if row.image_id is not None}
        tags_removed = len(rows)
        if not dry_run and tags_removed > 0:
            session.execute(delete(Tag).where(Tag.model_id == kohya_model_id))
        return TagRevokeResult(
            folders=0,
            images=len(affected_images),
            tags_removed=tags_removed,
            dry_run=dry_run,
        )

    revoke_copied_tags = revoke_learning_texts_from_tags

    def list_versions(self) -> list[VersionSummary]:
        """全データセットの版を、フォルダ数・画像数 (フォルダごとの所属数の合計) とともに返す。

        Returns:
            データセット名、版 ID の順に並べた版の一覧。無ければ空。
        """
        with self.session_factory() as session:
            folder_counts = (
                select(DatasetFolder.version_id, func.count(DatasetFolder.id).label("folders"))
                .group_by(DatasetFolder.version_id)
                .subquery()
            )
            image_counts = (
                select(DatasetFolder.version_id, func.count(DatasetFolderImage.id).label("images"))
                .join(DatasetFolderImage, DatasetFolderImage.folder_id == DatasetFolder.id)
                .group_by(DatasetFolder.version_id)
                .subquery()
            )
            stmt = (
                select(
                    DatasetVersion.id,
                    DatasetVersion.name,
                    Dataset.id,
                    Dataset.name,
                    DatasetVersion.parent_version_id,
                    DatasetVersion.created_at,
                    func.coalesce(folder_counts.c.folders, 0),
                    func.coalesce(image_counts.c.images, 0),
                    DatasetVersion.is_working,
                )
                .join(Dataset, Dataset.id == DatasetVersion.dataset_id)
                .outerjoin(folder_counts, folder_counts.c.version_id == DatasetVersion.id)
                .outerjoin(image_counts, image_counts.c.version_id == DatasetVersion.id)
                .order_by(Dataset.name, DatasetVersion.id)
            )
            return [
                VersionSummary(
                    version_id=row[0],
                    version_name=row[1],
                    dataset_id=row[2],
                    dataset_name=row[3],
                    parent_version_id=row[4],
                    created_at=row[5],
                    folder_count=int(row[6]),
                    image_count=int(row[7]),
                    is_working=bool(row[8]),
                )
                for row in session.execute(stmt).all()
            ]

    def list_image_usage(self, image_id: int) -> list[ImageDatasetUsage]:
        """画像が使われたデータセット・版・フォルダ・学習テキストの一覧を返す。

        使われていない画像 (または存在しない画像 ID) では空のリストを返す。
        所属行と親テーブルは JOIN の 1 クエリ、学習テキストは `selectinload` の 1 クエリで
        まとめて引き、N+1 にしない。

        Args:
            image_id: `images.id`。

        Returns:
            データセット名、版 ID、フォルダ順 (`position`, `id`)、所属 ID 順に並べた一覧。
        """
        with self.session_factory() as session:
            stmt = (
                select(DatasetFolderImage, DatasetFolder, DatasetVersion, Dataset)
                .join(DatasetFolder, DatasetFolder.id == DatasetFolderImage.folder_id)
                .join(DatasetVersion, DatasetVersion.id == DatasetFolder.version_id)
                .join(Dataset, Dataset.id == DatasetVersion.dataset_id)
                .where(DatasetFolderImage.image_id == image_id)
                .options(selectinload(DatasetFolderImage.learning_texts))
                .order_by(
                    Dataset.name,
                    DatasetVersion.id,
                    DatasetFolder.position,
                    DatasetFolder.id,
                    DatasetFolderImage.id,
                )
            )
            rows = session.execute(stmt).all()
            return [
                ImageDatasetUsage(
                    image_id=folder_image.image_id,
                    dataset_id=dataset.id,
                    dataset_name=dataset.name,
                    version_id=version.id,
                    version_name=version.name,
                    parent_version_id=version.parent_version_id,
                    folder_id=folder.id,
                    dir_name=folder.dir_name,
                    folder_name=folder.name,
                    num_repeats=folder.num_repeats,
                    trigger_word=folder.trigger_word,
                    file_stem=folder_image.file_stem,
                    texts=[
                        LearningTextSnapshot(
                            id=text.id,
                            extension=text.extension,
                            raw_text=text.raw_text,
                            elements=_load_elements(text.elements_json),
                            is_edited=text.is_edited,
                        )
                        for text in sorted(folder_image.learning_texts, key=lambda t: t.id)
                    ],
                )
                for folder_image, folder, version, dataset in rows
            ]

    def list_version_origins(self) -> list[VersionOriginSnapshot]:
        """由来 (`dataset_version_origins`) を持つ版の一覧を返す (ADR 0113, Issue #1660)。

        プロジェクトの統合で取り込んだ版ごとに、統合元のプロジェクト・データセット・版 ID・版名を示す。

        Returns:
            データセット名、版 ID、由来の記録順に並べた一覧。無ければ空。
        """
        with self.session_factory() as session:
            stmt = (
                select(DatasetVersionOrigin, DatasetVersion, Dataset)
                .join(DatasetVersion, DatasetVersion.id == DatasetVersionOrigin.version_id)
                .join(Dataset, Dataset.id == DatasetVersion.dataset_id)
                .order_by(Dataset.name, DatasetVersion.id, DatasetVersionOrigin.id)
            )
            return [
                VersionOriginSnapshot(
                    version_id=version.id,
                    dataset_name=dataset.name,
                    version_name=version.name,
                    parent_version_id=version.parent_version_id,
                    is_working=version.is_working,
                    source_project_name=origin.source_project_name,
                    source_dataset_name=origin.source_dataset_name,
                    source_version_id=origin.source_version_id,
                    source_version_name=origin.source_version_name,
                    transfer_run_id=origin.transfer_run_id,
                )
                for origin, version, dataset in session.execute(stmt).all()
            ]

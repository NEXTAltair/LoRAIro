"""Image / ProcessedImage / FilenameAlias 永続化担当 Repository (ADR 0035 §1)。

`ImageRepository` god class 分割の段階 4 として、Image エンティティおよび
関連する ProcessedImage / FilenameAlias の CRUD・検索・フィルタ・メタデータ取得を
本 Repository に集約する。

管轄 entity:
  - `Image` (CRUD、pHash 重複検出、フィルタリング検索)
  - `ProcessedImage` (CRUD、解像度別 lookup、batch resolution map)
  - `ImageFilenameAlias` (重複スキップ画像の filename alias)

カバー領域:
  - 画像 CRUD: 登録 / 存在チェック / Processed 画像追加
  - 検索: pHash 一致 / annotated 画像 ID / filename index
  - メタデータ取得: 単体 / バッチ / 解像度別 (annotation 読み込み込み)
  - フィルタリング: タグ / キャプション / 評価 / NSFW / スコア / 日付 / project
  - File path 解決: 単体 / batch (N+1 回避)

段階 5 領域 (本 Repository には含めない):
  - Annotation 書き込み (`save_annotations`, `_save_*`, `update_*_batch`)
  - Tag DB 統合 (`MergedTagReader` / `TagRegisterService`)
  - genai-tag-db-tools 連携 (`batch_resolve_tag_ids`, `_register_*`)

段階 1 で確立した `BaseRepository` (`session_factory` + `BATCH_CHUNK_SIZE`) を継承する。
"""

from __future__ import annotations

import datetime
from collections.abc import Iterator
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from typing import Any, ClassVar

from sqlalchemy import (
    ColumnElement,
    Select,
    and_,
    case,
    delete,
    exists,
    func,
    not_,
    or_,
    select,
    text,
)
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, joinedload, selectinload

from ...domain.quality_tag import ScoreLabelSource
from ...domain.quality_tier import compute_quality_summary
from ...domain.registration_date_range import (
    build_histogram_day_bins,
    to_utc_bounds,
    utc_to_local_date,
)
from ...domain.score_scaler import calibrate_to_display, display_weight_for
from ...domain.tag_source import TagSource
from ...utils.log import logger
from ..filter_criteria import ImageFilterCriteria, KeywordSearchGroup
from ..schema import (
    IMAGE_PROCESSING_LITELLM_ID,
    KOHYA_DATASET_LITELLM_ID,
    MANUAL_EDIT_LITELLM_ID,
    MANUAL_EDIT_NAME,
    PSEUDO_MODEL_LITELLM_IDS,
    SIDECAR_IMPORT_LITELLM_ID,
    Caption,
    CropRelation,
    Dataset,
    DatasetFolder,
    DatasetFolderImage,
    DatasetVersion,
    ErrorRecord,
    GenerationMetadata,
    Image,
    ImageFilenameAlias,
    Model,
    ProcessedImage,
    Project,
    Rating,
    Score,
    ScoreLabel,
    Tag,
)
from .base import BaseRepository


class PhashClassification(StrEnum):
    """pHash 完全一致候補の分類結果 (ADR 0061)。

    pHash 完全一致は「重複確定」ではなく候補にすぎない。追加属性比較を経て、
    既存画像と完全に同一なら ``DUPLICATE``、属性差が重要な別版なら ``VARIANT``、
    候補が一つも無ければ ``NEW`` に分類する。
    """

    DUPLICATE = "duplicate"
    VARIANT = "variant"
    NEW = "new"


def tag_source_label(
    litellm_model_id: str | None, is_edited_manually: bool | None, existing: bool | None
) -> str:
    """タグ 1 行の出所区分 (表示用) を、行のモデルとフラグから返す (ADR 0111)。

    Args:
        litellm_model_id: 行のモデルの ``litellm_model_id`` (モデルが無ければ None)。
        is_edited_manually: 行の手動編集フラグ。
        existing: 行の既存タグフラグ。

    Returns:
        ``"Import"`` / ``"Dataset"`` / ``"Processing"`` / ``"Manual"`` / ``"AI"`` のいずれか。
    """
    if litellm_model_id == SIDECAR_IMPORT_LITELLM_ID:
        return "Import"
    if litellm_model_id == KOHYA_DATASET_LITELLM_ID:
        # existing=True で写すため、Manual 判定より前に分ける
        return "Dataset"
    if litellm_model_id == IMAGE_PROCESSING_LITELLM_ID:
        return "Processing"
    if litellm_model_id == MANUAL_EDIT_LITELLM_ID or is_edited_manually or existing:
        return "Manual"
    return "AI"


class ImageRepository(BaseRepository):
    """Image / ProcessedImage / FilenameAlias の永続化を担当する Repository (ADR 0035 §1)。

    管轄 entity:
      - `Image` (CRUD・検索・フィルタ・メタデータ)
      - `ProcessedImage` (CRUD・解像度別 lookup)
      - `ImageFilenameAlias` (filename alias)
    """

    # exact-set selector (`image_ids`) の最大 ID 数 (ADR 0056)。
    # = StagingWidget.MAX_STAGING_IMAGES。エクスポート集合 (ステージング由来) の有界性を
    # リポジトリ層の契約として持たせる。Qt-free (ADR 0001) のため GUI 定数を import せず、
    # 値の drift は test で assert する。バインド安全 (BATCH_CHUNK_SIZE) は副次的に満たす。
    EXACT_SET_MAX_IDS: ClassVar[int] = 500
    MAX_TAG_FILTER_TERMS: ClassVar[int] = 500

    # --- Read-only maintenance scans (ADR 0099) ---

    def iter_stored_image_paths(self, chunk_size: int = 1000) -> Iterator[tuple[int, str]]:
        """全画像の ``(image_id, stored_image_path)`` を ID 昇順で返す。

        keyset pagination で chunk ごとに短いセッションを使うため、呼び出し側が
        ファイル存在確認など時間のかかる処理を挟んでも読み取りトランザクションを保持しない。

        Args:
            chunk_size: 1 回のクエリで取得する行数。

        Yields:
            ``(image_id, stored_image_path)``。
        """
        last_id = 0
        while True:
            with self.session_factory() as session:
                try:
                    rows = session.execute(
                        select(Image.id, Image.stored_image_path)
                        .where(Image.id > last_id)
                        .order_by(Image.id)
                        .limit(chunk_size)
                    ).all()
                except SQLAlchemyError as e:
                    logger.opt(exception=True).error(f"画像パスの走査中にエラーが発生しました: {e}")
                    raise
            if not rows:
                return
            yield from ((image_id, stored_path) for image_id, stored_path in rows)
            last_id = rows[-1][0]

    def iter_processed_image_paths(self, chunk_size: int = 1000) -> Iterator[tuple[int, int, str]]:
        """全処理済み画像の ``(processed_id, image_id, stored_image_path)`` を ID 昇順で返す。

        Args:
            chunk_size: 1 回のクエリで取得する行数。

        Yields:
            ``(processed_image_id, image_id, stored_image_path)``。
        """
        last_id = 0
        while True:
            with self.session_factory() as session:
                try:
                    rows = session.execute(
                        select(ProcessedImage.id, ProcessedImage.image_id, ProcessedImage.stored_image_path)
                        .where(ProcessedImage.id > last_id)
                        .order_by(ProcessedImage.id)
                        .limit(chunk_size)
                    ).all()
                except SQLAlchemyError as e:
                    logger.opt(exception=True).error(f"処理済み画像パスの走査中にエラーが発生しました: {e}")
                    raise
            if not rows:
                return
            yield from (
                (processed_id, image_id, stored_path) for processed_id, image_id, stored_path in rows
            )
            last_id = rows[-1][0]

    # --- Filename Alias ---

    def get_all_image_filename_index(self) -> dict[str, int]:
        """全画像のfilename stem → image_id インデックスを構築する。

        バッチインポート時のcustom_id照合用。N+1クエリを回避するため
        1回のクエリで全画像のファイル名とIDを取得する。

        Returns:
            {filename_stem: image_id} の辞書。重複stem時は最新IDを優先。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。
        """
        with self.session_factory() as session:
            try:
                stmt = select(Image.id, Image.filename).where(Image.filename.isnot(None))
                results = session.execute(stmt).all()
                index: dict[str, int] = {}
                for image_id, filename in results:
                    assert filename is not None  # The query excludes NULL filenames.
                    stem = Path(filename).stem
                    index[stem] = image_id

                # エイリアス（重複スキップされた画像のファイル名）もインデックスに追加
                alias_stmt = select(ImageFilenameAlias.image_id, ImageFilenameAlias.stem)
                alias_results = session.execute(alias_stmt).all()
                for image_id, stem in alias_results:
                    if stem not in index:
                        index[stem] = image_id

                return index
            except SQLAlchemyError as e:
                logger.opt(exception=True).error(f"ファイル名インデックス構築エラー: {e}")
                raise

    def add_filename_alias(self, image_id: int, stem: str) -> None:
        """重複スキップされた画像のファイル名エイリアスを登録する。

        Args:
            image_id: 重複元の画像ID。
            stem: スキップされた画像のファイル名stem。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。
        """
        with self.session_factory() as session:
            try:
                alias = ImageFilenameAlias(image_id=image_id, stem=stem)
                session.add(alias)
                session.commit()
                logger.debug(f"ファイル名エイリアス登録: {stem} → image_id={image_id}")
            except IntegrityError:
                session.rollback()
                logger.debug(f"エイリアス既存のためスキップ: {stem}")
            except SQLAlchemyError as e:
                session.rollback()
                logger.opt(exception=True).error(f"エイリアス登録エラー: {e}")
                raise

    def delete_image_with_dependents(self, image_id: int) -> list[str]:
        """画像行と従属レコードを削除し、削除対象の画像ファイルの stored path 一覧を返す。

        クロップ作成 (ADR 0092) の補償処理専用。画像登録後にタグ・レーティング・
        親子関係の保存が失敗した場合、半端に登録された子画像を取り消して
        pHash 重複判定による再試行不能を防ぐ。通常運用で登録済み画像を削除する
        API ではない (画像削除機能は対象外)。

        ORM の cascade (processed_images / tags / captions / scores / ratings /
        error_records) と crop_relations の明示削除で従属行を消す。ファイル自体は
        削除しないので、呼び出し側が戻り値のパスを削除する。

        Args:
            image_id: 削除する画像の ID。

        Returns:
            削除した画像 (オリジナル + 加工済み) の stored path 一覧。画像が無ければ空。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。
        """
        with self.session_factory() as session:
            try:
                image = session.get(Image, image_id)
                if image is None:
                    return []
                stored_paths = [image.stored_image_path]
                stored_paths.extend(processed.stored_image_path for processed in image.processed_images)
                session.execute(
                    delete(CropRelation).where(
                        or_(
                            CropRelation.child_image_id == image_id,
                            CropRelation.parent_image_id == image_id,
                        )
                    )
                )
                session.delete(image)
                session.commit()
                logger.debug(f"画像と従属レコードを削除 (補償処理): image_id={image_id}")
                return stored_paths
            except SQLAlchemyError:
                session.rollback()
                logger.opt(exception=True).error(f"画像削除 (補償処理) エラー: image_id={image_id}")
                raise

    # --- Image CRUD ---

    def _image_exists(self, image_id: int) -> bool:
        """指定された画像IDが images テーブルに存在するかを確認します。

        Args:
            image_id (int): 確認する画像のID。

        Returns:
            bool: 画像が存在する場合はTrue、存在しない場合はFalse。

        """
        with self.session_factory() as session:
            try:
                stmt = select(Image.id).where(Image.id == image_id)
                # exists() など、より効率的な方法も検討できるが、まずはシンプルに
                result = session.execute(stmt).scalar_one_or_none()
                return result is not None
            except SQLAlchemyError as e:
                logger.opt(exception=True).error(
                    f"画像存在チェック中にエラーが発生しました (ID: {image_id}): {e}"
                )
                raise

    def find_duplicate_image_by_phash(self, phash: str) -> int | None:
        """指定されたpHashに一致する画像をデータベースから検索し、Image IDを返します。
        pHashはNULL不可のため、完全一致で検索します。

        Args:
            phash (str): 検索するpHash。

        Returns:
            int | None: 重複する画像のID。見つからない場合はNone。

        """
        if not phash:  # pHashが空文字列やNoneの場合は検索しない
            return None
        with self.session_factory() as session:
            try:
                # ID を返す必要があるので、ID を SELECT するように修正
                stmt_id = select(Image.id).where(Image.phash == phash).limit(1)
                image_id = session.execute(stmt_id).scalar_one_or_none()
                if image_id:
                    logger.debug(f"pHashによる重複画像が見つかりました: ID {image_id}, pHash {phash}")
                return image_id
            except SQLAlchemyError as e:
                logger.opt(exception=True).error(f"pHashによる重複画像の検索中にエラーが発生しました: {e}")
                raise

    # 分類に用いる属性キー (ADR 0061 §2)。width / height / has_alpha /
    # is_grayscale_like が全て一致する候補のみを「重複確定」とみなす。
    # colorfulness_score は閾値調整・診断用の連続値で直接条件には用いない。
    CLASSIFICATION_ATTRS: ClassVar[tuple[str, ...]] = (
        "width",
        "height",
        "has_alpha",
        "is_grayscale_like",
    )

    def find_phash_candidates(self, phash: str) -> list[dict[str, Any]]:
        """指定 pHash に完全一致する候補画像の分類用属性を取得する (ADR 0061)。

        pHash 完全一致を「重複確定」とせず候補として扱うための検索。
        複数行が同一 pHash を共有し得る (別版が複数登録されている) ため、
        ``limit(1)`` せず全候補を返す。

        Args:
            phash: 検索する pHash。空文字列の場合は候補なし扱い。

        Returns:
            候補ごとの ``id`` と分類用属性 (``width`` / ``height`` /
            ``has_alpha`` / ``is_grayscale_like``) を含む辞書のリスト。
            一致が無い場合は空リスト。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。

        """
        if not phash:
            return []
        with self.session_factory() as session:
            try:
                stmt = select(
                    Image.id,
                    Image.width,
                    Image.height,
                    Image.has_alpha,
                    Image.is_grayscale_like,
                ).where(Image.phash == phash)
                rows = session.execute(stmt).all()
                candidates = [
                    {
                        "id": row.id,
                        "width": row.width,
                        "height": row.height,
                        "has_alpha": row.has_alpha,
                        "is_grayscale_like": row.is_grayscale_like,
                    }
                    for row in rows
                ]
                logger.debug(f"pHash 候補検索: {len(candidates)}件 (pHash={phash})")
                return candidates
            except SQLAlchemyError as e:
                logger.opt(exception=True).error(f"pHash 候補検索中にエラーが発生しました: {e}")
                raise

    def get_phash_classification_by_ids(self, image_ids: list[int]) -> dict[int, dict[str, Any]]:
        """指定 image_id のオリジナル画像の pHash + 分類属性を返す (重複除外用, #1106)。

        解像度フィルタ検索では返却メタデータが ``processed_images`` 由来となり、
        ``phash`` やオリジナルの分類属性 (width/height/has_alpha/is_grayscale_like) を
        欠く。重複除外フィルタが元画像単位で判定できるよう、``images`` テーブルから
        直接取得して補完する。

        Args:
            image_ids: 対象の image_id リスト。

        Returns:
            ``{image_id: {"phash", "width", "height", "has_alpha", "is_grayscale_like"}}``。
            見つからない id は結果に含めない。
        """
        if not image_ids:
            return {}
        result: dict[int, dict[str, Any]] = {}
        with self.session_factory() as session:
            for start in range(0, len(image_ids), self.BATCH_CHUNK_SIZE):
                chunk = image_ids[start : start + self.BATCH_CHUNK_SIZE]
                stmt = select(
                    Image.id,
                    Image.phash,
                    Image.width,
                    Image.height,
                    Image.has_alpha,
                    Image.is_grayscale_like,
                ).where(Image.id.in_(chunk))
                for row in session.execute(stmt).all():
                    result[row.id] = {
                        "phash": row.phash,
                        "width": row.width,
                        "height": row.height,
                        "has_alpha": row.has_alpha,
                        "is_grayscale_like": row.is_grayscale_like,
                    }
        return result

    @classmethod
    def _candidate_attr_matches(cls, new_value: Any, candidate_value: Any) -> bool:
        """1 属性について登録対象と候補が「一致」とみなせるか判定する。

        ADR 0061 §6 (遅延 backfill): 既存 DB の行は `is_grayscale_like` 等が NULL
        (未判定) のまま残る。NULL を「不明」として扱い、候補側が NULL の属性は
        差分とみなさない (一致扱い)。NULL を不一致にすると、#631 以前に登録した行の
        完全な再インポートが別版に誤分類され、重複スキップされず行/ファイルが増える。

        Args:
            new_value: 登録対象画像の属性値。
            candidate_value: 候補 (既存行) の属性値。

        Returns:
            候補側が NULL (未判定) なら常に True、それ以外は厳密一致のとき True。

        """
        if candidate_value is None or new_value is None:
            # 候補側 (既存行) の NULL は遅延 backfill 未済、登録側の欠落は
            # caller が分類属性を省略したケース。どちらも「不明」として一致扱いにし、
            # 旧 pHash ガードの「完全一致 pHash は既存 ID に寄せる」挙動を保つ。
            return True
        return bool(new_value == candidate_value)

    @classmethod
    def classify_phash_candidate(
        cls,
        new_attrs: dict[str, Any],
        candidates: list[dict[str, Any]],
    ) -> tuple[PhashClassification, int | None]:
        """pHash 完全一致候補を属性比較で重複/別版/新規に分類する (ADR 0061 §2)。

        ``CLASSIFICATION_ATTRS`` (width / height / has_alpha / is_grayscale_like)
        が全て一致する候補が 1 件でもあれば「重複確定」とし、その既存 ID を返す。
        候補は存在するが属性が一致しない場合は「別版」、候補が無い場合は「新規」。
        候補側が NULL の属性は「未判定」として一致扱いにする (ADR 0061 §6 遅延 backfill)。

        ハミング距離による近似重複は導入せず、pHash 完全一致候補のみを起点とする。

        Args:
            new_attrs: 登録対象画像の属性辞書 (``width`` / ``height`` /
                ``has_alpha`` / ``is_grayscale_like`` を含む)。
            candidates: ``find_phash_candidates`` が返す候補リスト。

        Returns:
            ``(分類結果, 既存ID)`` のタプル。重複時のみ既存 ID を返し、
            別版 / 新規時は None。

        """
        if not candidates:
            return PhashClassification.NEW, None

        for candidate in candidates:
            if all(
                cls._candidate_attr_matches(new_attrs.get(attr), candidate.get(attr))
                for attr in cls.CLASSIFICATION_ATTRS
            ):
                return PhashClassification.DUPLICATE, candidate["id"]

        return PhashClassification.VARIANT, None

    def find_image_ids_by_phashes(self, phashes: set[str]) -> dict[str, int]:
        """複数pHashに対応する画像IDを一括取得する。

        BATCH_CHUNK_SIZE を超える場合はチャンク分割してクエリを実行する。

        Args:
            phashes: 検索するpHashのセット。

        Returns:
            pHash → image_id のマッピング。見つからなかったpHashは含まれない。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。

        """
        if not phashes:
            return {}

        phash_list = list(phashes)

        with self.session_factory() as session:
            try:
                phash_to_id: dict[str, int] = {}
                for i in range(0, len(phash_list), self.BATCH_CHUNK_SIZE):
                    chunk = phash_list[i : i + self.BATCH_CHUNK_SIZE]
                    stmt = select(Image.phash, Image.id).where(Image.phash.in_(chunk))
                    results = session.execute(stmt).all()
                    phash_to_id.update({row.phash: row.id for row in results})
                logger.debug(f"pHash一括検索: {len(phash_to_id)}/{len(phashes)}件見つかりました")
                return phash_to_id
            except SQLAlchemyError as e:
                logger.opt(exception=True).error(f"pHash一括検索中にエラー: {e}")
                raise

    def find_image_ids_by_phashes_multi(self, phashes: set[str]) -> dict[str, list[int]]:
        """複数 pHash に対応する全 image_id を pHash 単位の昇順リストで一括取得する (#633)。

        ``find_image_ids_by_phashes`` は pHash → 単一 image_id を返すため、#630 以降に
        同一 pHash の別版が複数行登録された状況で取りこぼす。本メソッドは同一 pHash に
        紐づく全 image_id を漏れなく返し、別版が複数 image_id になり得る突合
        (アノテーション保存 / キャッシュ更新) で全レコードを対象にできるようにする。

        Args:
            phashes: 検索する pHash のセット。

        Returns:
            pHash → image_id 昇順リスト のマッピング。見つからない pHash は含まれない。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。

        """
        if not phashes:
            return {}

        phash_list = list(phashes)
        with self.session_factory() as session:
            try:
                phash_to_ids: dict[str, list[int]] = {}
                for i in range(0, len(phash_list), self.BATCH_CHUNK_SIZE):
                    chunk = phash_list[i : i + self.BATCH_CHUNK_SIZE]
                    stmt = select(Image.phash, Image.id).where(Image.phash.in_(chunk))
                    for row in session.execute(stmt).all():
                        phash_to_ids.setdefault(row.phash, []).append(row.id)
                for ids in phash_to_ids.values():
                    ids.sort()
                logger.debug(
                    f"pHash一括検索 (multi): {sum(len(v) for v in phash_to_ids.values())}件 "
                    f"(対象pHash {len(phashes)}件)"
                )
                return phash_to_ids
            except SQLAlchemyError as e:
                logger.opt(exception=True).error(f"pHash一括検索 (multi) 中にエラー: {e}")
                raise

    def find_image_ids_by_phash_long_edge(self, phashes: set[str]) -> dict[tuple[str, int], list[int]]:
        """複数pHashについて (pHash, 長辺解像度) → image_id 群の対応を一括取得する。

        ADR 0062: Provider Batch の custom_id (``ph:{phash}:le:{long_edge}``) 突合用。
        同一 pHash でも長辺解像度が異なるレコードを区別する必要があるため、pHash 単独ではなく
        (pHash, 長辺) を複合キーにする。同一 (pHash, 長辺) が複数レコード存在する場合 (= 同一素材の
        重複登録) は、取りこぼし無く全 image_id を昇順リストで返す (ADR 0062 fan-out 契約)。

        Args:
            phashes: 検索するpHashのセット。

        Returns:
            ``(phash, long_edge)`` → image_id 昇順リスト のマッピング。見つからない組は含まれない。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。
        """
        if not phashes:
            return {}

        phash_list = list(phashes)
        with self.session_factory() as session:
            try:
                result: dict[tuple[str, int], list[int]] = {}
                for i in range(0, len(phash_list), self.BATCH_CHUNK_SIZE):
                    chunk = phash_list[i : i + self.BATCH_CHUNK_SIZE]
                    stmt = select(Image.phash, Image.width, Image.height, Image.id).where(
                        Image.phash.in_(chunk)
                    )
                    for row in session.execute(stmt).all():
                        long_edge = max(int(row.width), int(row.height))
                        result.setdefault((row.phash, long_edge), []).append(row.id)
                for key in result:
                    result[key].sort()
                logger.debug(f"pHash+長辺一括検索: {len(result)}キー (対象pHash {len(phashes)}件)")
                return result
            except SQLAlchemyError as e:
                logger.opt(exception=True).error(f"pHash+長辺一括検索中にエラー: {e}")
                raise

    def get_annotated_image_ids(self, image_ids: list[int]) -> set[int]:
        """指定IDリストからアノテーション済み画像IDを一括取得する。

        タグまたはキャプションが存在する画像IDのセットを返す。
        BATCH_CHUNK_SIZE を超える場合はチャンク分割してクエリを実行する。

        Args:
            image_ids: 検査対象の画像IDリスト。

        Returns:
            アノテーションが存在する画像IDのセット。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。

        """
        if not image_ids:
            return set()

        with self.session_factory() as session:
            try:
                annotated_ids: set[int] = set()
                for i in range(0, len(image_ids), self.BATCH_CHUNK_SIZE):
                    chunk = image_ids[i : i + self.BATCH_CHUNK_SIZE]
                    # EXISTS サブクエリでタグまたはキャプションの存在を判定
                    stmt = (
                        select(Image.id)
                        .where(Image.id.in_(chunk))
                        .where(
                            or_(
                                exists().where(
                                    Tag.image_id == Image.id,
                                    Tag.rejected_at.is_(None),
                                ),
                                exists().where(
                                    Caption.image_id == Image.id,
                                    Caption.rejected_at.is_(None),
                                ),
                            ),
                        )
                    )
                    result = session.execute(stmt).scalars().all()
                    annotated_ids.update(result)
                logger.debug(
                    f"アノテーション存在一括チェック: "
                    f"{len(annotated_ids)}/{len(image_ids)}件にアノテーションあり",
                )
                return annotated_ids
            except SQLAlchemyError as e:
                logger.opt(exception=True).error(f"アノテーション存在一括チェック中にエラー: {e}")
                raise

    def add_original_image(self, info: dict[str, Any]) -> tuple[int, bool]:
        """オリジナル画像のメタデータを images テーブルに追加します。
        pHash計算失敗時は例外を送出します。

        ADR 0061: 挿入の直前に classification-aware な内部ガードを常に実行する。
        pHash 完全一致候補を属性比較し、「重複確定」なら既存 ID を返して挿入しない。
        「別版 (variant)」または「新規」なら同一 pHash でも新規行を挿入する。これにより
        並行登録レースで分類後・コミット前の隙間に同一の重複/別版が割り込んでも、
        最終的な dedup 判断はこの単一地点で行われ、重複行や孤児行の生成を防ぐ。

        Args:
            info (dict[str, Any]): 画像情報を含む辞書。
                                   `calculate_phash` が成功した前提で `phash` キーも含まれる想定。
                                   以下のキーが必須: uuid, phash, original_image_path,
                                   stored_image_path, width, height, format, extension。
                                   その他は Optional (分類属性 has_alpha / is_grayscale_like を
                                   省略した場合は「不明」として既存候補と一致扱いになる)。

        Returns:
            tuple[int, bool]: ``(image_id, was_inserted)``。新規行を挿入したときは
                ``was_inserted=True``、重複確定で既存 ID を返したときは ``False``。
                呼び出し元は ``False`` のとき保存済みファイルの cleanup を行う。

        Raises:
            ValueError: 必須情報が不足している場合、またはpHash計算済みでない場合。
            SQLAlchemyError: データベース操作でエラーが発生した場合。

        """
        required_keys = {
            "uuid",
            "phash",
            "original_image_path",
            "stored_image_path",
            "width",
            "height",
            "format",
            "extension",
        }
        if not required_keys.issubset(info.keys()):
            missing_keys = required_keys - info.keys()
            raise ValueError(f"必須情報が不足しています: {', '.join(missing_keys)}")

        phash = info["phash"]

        # 挿入直前の classification-aware 重複ガード (ADR 0061)。
        # 重複確定なら既存 ID を返して挿入しない。別版/新規なら同一 pHash でも挿入する。
        # 並行登録レースで同一の重複/別版が割り込んでも、最終 dedup 判断はこの 1 地点に集約。
        candidates = self.find_phash_candidates(phash)
        classification, existing_id = self.classify_phash_candidate(info, candidates)
        if classification is PhashClassification.DUPLICATE and existing_id is not None:
            logger.warning(f"pHashが一致する画像が既に存在します: ID {existing_id} (pHash: {phash})")
            return existing_id, False
        if classification is PhashClassification.VARIANT:
            logger.debug(f"別版を検出: 同一pHashの新規行として挿入します (pHash: {phash})")

        # 新しい Image オブジェクトを作成
        new_image = Image(
            uuid=info["uuid"],
            phash=phash,
            original_image_path=str(info["original_image_path"]).replace("\\", "/"),
            stored_image_path=str(info["stored_image_path"]).replace("\\", "/"),
            width=info["width"],
            height=info["height"],
            format=info["format"],
            mode=info.get("mode"),
            has_alpha=info.get("has_alpha"),
            filename=info.get("filename"),
            extension=info["extension"],
            color_space=info.get("color_space"),
            icc_profile=info.get("icc_profile"),
            is_grayscale_like=info.get("is_grayscale_like"),
            colorfulness_score=info.get("colorfulness_score"),
            project_id=info.get("project_id"),
            # created_at, updated_at は server_default で設定される
        )

        with self.session_factory() as session:
            try:
                session.add(new_image)
                session.flush()  # ID を取得するために flush
                image_id = new_image.id
                session.commit()  # コミットは flush 後でもOK
                logger.debug(f"オリジナル画像をDBに追加しました: ID={image_id}, UUID={new_image.uuid}")
                return image_id, True
            except IntegrityError as e:
                # uuid の UNIQUE 制約違反など
                session.rollback()
                logger.opt(exception=True).error(f"オリジナル画像の追加中に整合性エラーが発生しました: {e}")
                # uuid重複の場合、既存IDを探して返すか、あるいは単にエラーとするか?
                # ここではエラーを再発生させる
                raise
            except SQLAlchemyError as e:
                session.rollback()
                logger.opt(exception=True).error(
                    f"オリジナル画像の追加中にデータベースエラーが発生しました: {e}"
                )
                raise

    def _find_existing_processed_image_id(
        self,
        image_id: int,
        width: int,
        height: int,
        filename: str | None,
    ) -> int | None:
        """指定された条件に一致する既存の processed_image の ID を検索します。
        add_processed_image で IntegrityError が発生した場合に使用します。

        Args:
            image_id (int): 元画像の ID。
            width (int): 幅。
            height (int): 高さ。
            filename (Optional[str]): ファイル名。

        Returns:
            Optional[int]: 既存レコードの ID。見つからない場合は None。

        """
        with self.session_factory() as session:
            try:
                stmt = select(ProcessedImage.id).where(
                    ProcessedImage.image_id == image_id,
                    ProcessedImage.width == width,
                    ProcessedImage.height == height,
                    # filename が None の場合も考慮して比較
                    (ProcessedImage.filename == filename)
                    if filename is not None
                    else (ProcessedImage.filename.is_(None)),
                )
                existing_id = session.execute(stmt).scalar_one_or_none()
                return existing_id
            except SQLAlchemyError as e:
                logger.opt(exception=True).error(f"既存の処理済み画像ID検索中にエラー: {e}")
                # この検索自体が失敗した場合は None を返すか、エラーを再発生させるか検討
                return None  # ここでは None を返す

    def add_processed_image(self, info: dict[str, Any]) -> int | None:
        """処理済み画像のメタデータを processed_images テーブルに追加します。
        重複する場合は既存の ID を返します。

        Args:
            info (dict[str, Any]): 処理済み画像情報を含む辞書。
                                   必須キー: image_id, stored_image_path, width, height, has_alpha。
                                   その他は Optional。

        Returns:
            int | None: 挿入された処理済み画像のID、または重複していた既存画像のID。
                        検索に失敗した場合は None を返す可能性あり。

        Raises:
            ValueError: 必須情報が不足している場合、または関連する Image が存在しない場合。
            SQLAlchemyError: 予期せぬデータベース操作でエラーが発生した場合 (IntegrityError 以外)。

        """
        required_keys = {"image_id", "stored_image_path", "width", "height", "has_alpha"}
        if not required_keys.issubset(info.keys()):
            missing_keys = required_keys - info.keys()
            raise ValueError(f"必須情報が不足しています: {', '.join(missing_keys)}")

        image_id = info["image_id"]
        width = info["width"]
        height = info["height"]
        filename = info.get("filename")  # filename は Optional

        # 関連する Image レコードが存在するか確認 (FK制約のため)
        if not self._image_exists(image_id):
            raise ValueError(f"関連するオリジナル画像が見つかりません: image_id={image_id}")

        # 新しい ProcessedImage オブジェクトを作成
        new_processed_image = ProcessedImage(
            image_id=image_id,
            stored_image_path=str(info["stored_image_path"]).replace("\\", "/"),
            width=width,
            height=height,
            mode=info.get("mode"),
            has_alpha=info["has_alpha"],
            filename=filename,
            color_space=info.get("color_space"),
            icc_profile=info.get("icc_profile"),
            upscaler_used=info.get("upscaler_used"),  # アップスケーラー情報を追加
            # created_at, updated_at は server_default で設定される
        )

        with self.session_factory() as session:
            try:
                session.add(new_processed_image)
                session.flush()  # ID を取得するために flush
                processed_image_id = new_processed_image.id
                session.commit()
                logger.debug(
                    f"処理済み画像をDBに追加しました: ID={processed_image_id}, 親画像ID={image_id}",
                )
                return processed_image_id
            except IntegrityError:
                # UNIQUE 制約違反 (image_id, width, height, filename)
                session.rollback()
                logger.warning(
                    f"処理済み画像の追加中に整合性エラーが発生しました。"
                    f" (おそらく重複: image_id={image_id}, width={width}, height={height}, filename={filename})."
                    f" 既存のIDを検索します。",
                )
                # 既存のIDを検索して返す
                existing_id = self._find_existing_processed_image_id(image_id, width, height, filename)
                if existing_id:
                    logger.debug(f"既存の処理済み画像IDが見つかりました: {existing_id}")
                else:
                    # 通常ここには来ないはずだが、もし検索でも見つからなければ警告
                    logger.error(
                        f"整合性エラー後、既存の処理済み画像が見つかりませんでした。"
                        f" 条件: image_id={image_id}, width={width}, height={height}, filename={filename}",
                    )
                return existing_id  # None の可能性もある
            except SQLAlchemyError as e:
                session.rollback()
                logger.opt(exception=True).error(
                    f"処理済み画像の追加中に予期せぬデータベースエラーが発生しました: {e}"
                )
                raise  # IntegrityError 以外の DB エラーは再発生させる

    # --- Metadata ---

    def get_image_metadata(self, image_id: int) -> dict[str, Any] | None:
        """指定されたIDのオリジナル画像メタデータを辞書形式で取得します。

        Args:
            image_id (int): 取得する画像のID。

        Returns:
            Optional[dict[str, Any]]: 画像メタデータを含む辞書。画像が見つからない場合はNone。
                - rating_value: 最新のRating値（ratingsテーブルから取得）
                - score_value: 最新のScore値（scoresテーブルから取得）

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。

        """
        with self.session_factory() as session:
            try:
                # 主キー検索には session.get が効率的
                # relationshipをeager loadingで取得（ratings, scores）
                stmt = (
                    select(Image)
                    .where(Image.id == image_id)
                    .options(
                        selectinload(Image.ratings).selectinload(Rating.model),
                        selectinload(Image.scores),
                    )
                )
                image: Image | None = session.execute(stmt).scalar_one_or_none()

                if image is None:
                    logger.warning(f"画像メタデータが見つかりません: image_id={image_id}")
                    return None

                # SQLAlchemy オブジェクトを辞書に変換
                metadata = {c.name: getattr(image, c.name) for c in image.__table__.columns}

                # Rating/Score情報を整形して追加（Issue #4対応）
                annotations = self._format_annotations_for_metadata(image)
                metadata.update(annotations)

                logger.debug(f"画像メタデータを取得しました: image_id={image_id}")
                return metadata

            except SQLAlchemyError as e:
                logger.opt(exception=True).error(
                    f"画像メタデータの取得中にエラーが発生しました (ID: {image_id}): {e}"
                )
                raise

    def set_image_reviewed(self, image_id: int, *, reviewed: bool) -> bool:
        """画像のレビュー完了状態 (reviewed_at) を設定/解除する。

        Wireframes v11 Frame 5 · Results の accept (採用) 永続化。
        accept で ``reviewed_at`` に現在時刻を、undo で NULL を設定する。

        Args:
            image_id: 対象画像 ID。
            reviewed: True なら accept (reviewed_at=now)、False なら undo (NULL)。

        Returns:
            対象画像が存在し更新できた場合 True、未登録なら False。

        Raises:
            SQLAlchemyError: DB 操作に失敗した場合は呼び出し元に伝播させる。
        """
        with self.session_factory() as session:
            try:
                image: Image | None = session.get(Image, image_id)
                if image is None:
                    logger.warning(f"レビュー状態設定対象が見つかりません: image_id={image_id}")
                    return False
                image.reviewed_at = datetime.datetime.now(datetime.UTC) if reviewed else None
                session.commit()
                return True
            except SQLAlchemyError as e:
                session.rollback()
                logger.opt(exception=True).error(f"レビュー状態の設定に失敗しました (ID: {image_id}): {e}")
                raise

    def set_images_reviewed_batch(self, image_ids: list[int], *, reviewed: bool = True) -> int:
        """複数画像のレビュー完了状態 (reviewed_at) を単一トランザクションで一括設定/解除する (#1545)。

        Args:
            image_ids: 対象画像 ID リスト。
            reviewed: True なら accept (reviewed_at=now)、False なら undo (NULL)。

        Returns:
            実際に更新できた画像の件数。

        Raises:
            SQLAlchemyError: DB 操作に失敗した場合はロールバック後に呼び出し元に伝播させる。
        """
        if not image_ids:
            return 0

        now = datetime.datetime.now(datetime.UTC) if reviewed else None
        updated_count = 0
        with self.session_factory() as session:
            try:
                for i in range(0, len(image_ids), self.BATCH_CHUNK_SIZE):
                    chunk = image_ids[i : i + self.BATCH_CHUNK_SIZE]
                    images = session.execute(select(Image).where(Image.id.in_(chunk))).scalars().all()
                    for image in images:
                        image.reviewed_at = now
                        updated_count += 1
                session.commit()
                return updated_count
            except SQLAlchemyError as e:
                session.rollback()
                logger.opt(exception=True).error(
                    f"レビュー状態の一括設定に失敗しました (count={len(image_ids)}): {e}"
                )
                raise

    def get_images_metadata_batch(
        self, image_ids: list[int], *, include_annotations: bool = True
    ) -> list[dict[str, Any]]:
        """指定された複数IDのオリジナル画像メタデータを一括取得する。

        内部的に _fetch_filtered_metadata() を使用し、joinedloadで取得する。
        BATCH_CHUNK_SIZE を超える場合はチャンク分割してクエリを実行する。

        Args:
            image_ids: 取得する画像IDのリスト。
            include_annotations: アノテーション (tags/captions/scores/score_labels/
                ratings) を先読みするか。アノテーションを別経路で取得済みで metadata の
                列 (uuid/寸法/reviewed_at/path 等) だけ欲しい場合は False にして二重
                フェッチを避ける (Issue #1140 / #965)。

        Returns:
            画像メタデータ辞書のリスト。見つからなかったIDは結果に含まれない。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。

        """
        if not image_ids:
            return []

        with self.session_factory() as session:
            try:
                # チャンク分割でSQLiteバインド変数上限を回避
                result: list[dict[str, Any]] = []
                for i in range(0, len(image_ids), self.BATCH_CHUNK_SIZE):
                    chunk = image_ids[i : i + self.BATCH_CHUNK_SIZE]
                    result.extend(
                        self._fetch_filtered_metadata(
                            session, chunk, resolution=0, include_annotations=include_annotations
                        )
                    )
                return result
            except SQLAlchemyError as e:
                logger.opt(exception=True).error(f"画像メタデータの一括取得中にエラーが発生しました: {e}")
                raise

    def get_image_annotation_metadata(self, image_id: int) -> dict[str, Any] | None:
        """単一画像のアノテーションを表示用フォーマットで取得する (Issue #965)。

        検索フェーズ (include_annotations=False) でアノテーションを先読みしない構成に
        おいて、サムネイル選択 → プレビュー/詳細表示の時点で対象 1 件だけ遅延取得する
        ために使う。返り値は ``_format_annotations_for_metadata`` と同じキー形状
        (tags / tags_text / captions / caption_text / scores / score_value /
        score_labels / ratings / quality_summary 等) で、検索キャッシュ dict へ
        そのまま merge できる。

        Args:
            image_id: 取得対象の画像ID。

        Returns:
            アノテーション辞書。画像が存在しない場合は None。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。
        """
        with self.session_factory() as session:
            try:
                stmt = (
                    select(Image)
                    .where(Image.id == image_id)
                    .options(
                        selectinload(Image.tags).selectinload(Tag.model),
                        selectinload(Image.captions).selectinload(Caption.model),
                        selectinload(Image.scores).selectinload(Score.model),
                        selectinload(Image.score_labels).selectinload(ScoreLabel.model),
                        selectinload(Image.ratings).selectinload(Rating.model),
                    )
                )
                img = session.execute(stmt).scalars().first()
                if img is None:
                    return None
                return self._format_annotations_for_metadata(img)
            except SQLAlchemyError as e:
                logger.opt(exception=True).error(
                    f"画像アノテーションの遅延取得中にエラーが発生しました: image_id={image_id}: {e}"
                )
                raise

    def get_batch_available_resolutions(self, image_ids: list[int]) -> dict[int, list[int]]:
        """複数画像の利用可能な処理済み解像度を一括取得する。

        1クエリで全 ProcessedImage を取得し、Python側で解像度マッピングを構築する。
        N+1ループ（image_id × resolution の組み合わせ）の代替として使用する。

        Args:
            image_ids: 画像IDリスト

        Returns:
            image_id -> 利用可能な解像度リスト のマッピング。
            ProcessedImage が存在しない image_id は空リストになる。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。

        """
        if not image_ids:
            return {}

        by_image: dict[int, list[dict[str, Any]]] = {image_id: [] for image_id in image_ids}
        with self.session_factory() as session:
            for i in range(0, len(image_ids), self.BATCH_CHUNK_SIZE):
                chunk = image_ids[i : i + self.BATCH_CHUNK_SIZE]
                rows = (
                    session.execute(select(ProcessedImage).where(ProcessedImage.image_id.in_(chunk)))
                    .scalars()
                    .all()
                )
                for row in rows:
                    metadata = {c.name: getattr(row, c.name) for c in row.__table__.columns}
                    if row.image_id in by_image:
                        by_image[row.image_id].append(metadata)

        target_resolutions = [512, 768, 1024, 1536]
        return {
            image_id: [
                target
                for target in target_resolutions
                if self._filter_by_resolution(by_image[image_id], target) is not None
            ]
            for image_id in image_ids
        }

    def get_tag_sources(self, image_ids: list[int]) -> list[TagSource]:
        """対象画像にある採用中タグの出所 (``tags.model_id``) を件数付きで一覧する (ADR 0118)。

        Args:
            image_ids: 対象の画像 ID。

        Returns:
            出所ごとの ``TagSource``。タグ行数の多い順 (同数は名前順)。``model_id`` が NULL の行は
            出所として選べないので含めない。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。
        """
        if not image_ids:
            return []

        tag_counts: dict[int, int] = {}
        image_sets: dict[int, set[int]] = {}
        names: dict[int, str] = {}
        with self.session_factory() as session:
            for i in range(0, len(image_ids), self.BATCH_CHUNK_SIZE):
                chunk = image_ids[i : i + self.BATCH_CHUNK_SIZE]
                rows = session.execute(
                    select(Tag.model_id, Model.name, Tag.image_id)
                    .join(Model, Model.id == Tag.model_id)
                    .where(Tag.image_id.in_(chunk), Tag.rejected_at.is_(None))
                ).all()
                for model_id, name, image_id in rows:
                    if model_id is None or image_id is None:
                        continue  # join と IN 条件で除かれているが、型を int に絞る
                    names[model_id] = name
                    tag_counts[model_id] = tag_counts.get(model_id, 0) + 1
                    image_sets.setdefault(model_id, set()).add(image_id)

        sources = [
            TagSource(
                model_id=model_id,
                name=names[model_id],
                tag_count=tag_counts[model_id],
                image_count=len(image_sets[model_id]),
            )
            for model_id in tag_counts
        ]
        return sorted(sources, key=lambda source: (-source.tag_count, source.name))

    def get_score_label_sources(self, image_ids: list[int]) -> list[ScoreLabelSource]:
        """対象画像に ``score_labels`` を持つ scorer モデルを画像数付きで一覧する (ADR 0119)。

        Args:
            image_ids: 対象の画像 ID。

        Returns:
            モデルごとの ``ScoreLabelSource``。画像数の多い順 (同数はモデル名順)。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。
        """
        if not image_ids:
            return []

        image_sets: dict[str, set[int]] = {}
        with self.session_factory() as session:
            for i in range(0, len(image_ids), self.BATCH_CHUNK_SIZE):
                chunk = image_ids[i : i + self.BATCH_CHUNK_SIZE]
                rows = session.execute(
                    select(Model.name, ScoreLabel.image_id)
                    .join(Model, Model.id == ScoreLabel.model_id)
                    .where(ScoreLabel.image_id.in_(chunk))
                ).all()
                for model_name, image_id in rows:
                    if not model_name or image_id is None:
                        continue
                    image_sets.setdefault(model_name, set()).add(image_id)

        sources = [
            ScoreLabelSource(model_name=model_name, image_count=len(ids))
            for model_name, ids in image_sets.items()
        ]
        return sorted(sources, key=lambda source: (-source.image_count, source.model_name))

    def get_processed_image(
        self,
        image_id: int,
        resolution: int = 0,
        all_data: bool = False,
    ) -> dict[str, Any] | list[dict[str, Any]] | None:  # 戻り値の型を調整
        """指定された image_id に関連する処理済み画像のメタデータを取得します。
        resolution に基づいてフィルタリングするか、all_data=True で全て取得します。

        Args:
            image_id (int): 元画像のID。
            resolution (int): フィルタリングの基準となる解像度 (長辺)。
                              0 の場合は最も解像度が低いものを返します。
            all_data (bool): True の場合はフィルタリングせず、関連する全ての
                             処理済み画像メタデータをリストで返します。

        Returns:
            Optional[Union[dict[str, Any], list[dict[str, Any]]]]:
                - all_data=True: 処理済み画像メタデータの辞書のリスト。見つからない場合は空リスト。
                - all_data=False: 条件に一致した処理済み画像メタデータの辞書。見つからない場合は None。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。

        """
        with self.session_factory() as session:
            try:
                # image_id に紐づく全ての処理済み画像を取得
                stmt = select(ProcessedImage).where(ProcessedImage.image_id == image_id)
                results: list[ProcessedImage] = list(session.execute(stmt).scalars().all())

                if not results:
                    logger.warning(f"処理済み画像が見つかりません: image_id={image_id}")
                    return [] if all_data else None

                # モデルオブジェクトを辞書のリストに変換
                metadata_list = [
                    {c.name: getattr(img, c.name) for c in img.__table__.columns} for img in results
                ]

                if all_data:
                    logger.debug(
                        f"全 {len(metadata_list)} 件の処理済み画像メタデータを取得しました: image_id={image_id}",
                    )
                    return metadata_list

                # 解像度に基づいてフィルタリング
                selected_metadata: dict[str, Any] | None = None
                if resolution == 0:
                    # 最も解像度が低いもの (面積で比較)
                    selected_metadata = min(metadata_list, key=lambda x: x["width"] * x["height"])
                    logger.debug(
                        f"最低解像度の処理済み画像を選択しました: image_id={image_id}, id={selected_metadata['id']}",
                    )
                else:
                    # 指定解像度に最も近いものを選択
                    selected_metadata = self._filter_by_resolution(metadata_list, resolution)

                # all_data=False の場合、ここで選択されたメタデータ (またはNone) を返す
                if not all_data:
                    if selected_metadata:
                        logger.debug(
                            f"解像度 {resolution} に一致する処理済み画像を選択しました: image_id={image_id}, id={selected_metadata.get('id')}",
                        )
                    else:
                        logger.warning(
                            f"解像度 {resolution} に一致する処理済み画像が見つかりませんでした: image_id={image_id}",
                        )
                    return selected_metadata

            except SQLAlchemyError as e:
                logger.opt(exception=True).error(
                    f"処理済み画像の取得中にエラーが発生しました (ID: {image_id}): {e}"
                )
                raise

    def get_processed_image_paths_by_resolution(
        self, image_ids: list[int], resolution: int
    ) -> dict[int, str]:
        """指定解像度に最も近い処理済み画像パスを image_id ごとに一括取得する (Issue #706)。

        Args:
            image_ids: 対象画像 ID リスト。
            resolution: 目標解像度 (長辺ピクセル数)。

        Returns:
            {image_id: stored_image_path} マッピング。該当解像度がない画像は含まない。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。
        """
        if not image_ids:
            return {}
        with self.session_factory() as session:
            stmt = select(ProcessedImage).where(ProcessedImage.image_id.in_(image_ids))
            all_proc = list(session.execute(stmt).scalars().all())

        by_image: dict[int, list[dict[str, Any]]] = {}
        for img in all_proc:
            entry = {c.name: getattr(img, c.name) for c in img.__table__.columns}
            by_image.setdefault(img.image_id, []).append(entry)

        result: dict[int, str] = {}
        for image_id, metadata_list in by_image.items():
            selected = (
                min(metadata_list, key=lambda item: item["width"] * item["height"])
                if resolution == 0
                else self._filter_by_resolution(metadata_list, resolution)
            )
            if selected:
                result[image_id] = selected["stored_image_path"]
        return result

    def _filter_by_resolution(
        self,
        metadata_list: list[dict[str, Any]],
        resolution: int,
    ) -> dict[str, Any] | None:
        """解像度に基づいてメタデータをフィルタリングします。
        指定された解像度に最も近いもの (面積比で許容誤差20%以内) を返します。

        Args:
            metadata_list (list[dict[str, Any]]): ProcessedImageのメタデータの辞書のリスト。
            resolution (int): 目標解像度 (長辺)。

        Returns:
            dict[str, Any] | None: フィルタリングされたメタデータの辞書。見つからない場合はNone。

        """
        # 型安全性チェック: resolution が文字列の場合は int に変換
        if isinstance(resolution, str):
            try:
                resolution = int(resolution)
                logger.warning(
                    f"解像度パラメータが文字列として渡されました: '{resolution}' -> {resolution}",
                )
            except ValueError:
                logger.error(f"解像度パラメータの変換に失敗しました: '{resolution}'")
                return None

        best_match: dict[str, Any] | None = None
        min_error_ratio = float("inf")

        target_area = resolution * resolution  # Target area based on square of the long side

        for metadata in metadata_list:
            width = metadata.get("width", 0)
            height = metadata.get("height", 0)
            if not width or not height:
                continue

            # 1. Check for exact match on the longer side
            long_side = max(width, height)
            if long_side == resolution:
                # per-item firehose (1 操作で 画像数×解像度数 出る) → TRACE (#1141, logging.md)
                logger.trace(f"Exact resolution match found: {metadata['id']}")
                return metadata  # Exact match found, return immediately

            # 2. Calculate area ratio difference if no exact match yet
            short_side = min(width, height)
            actual_area = long_side * short_side

            # Avoid division by zero if target_area is 0 (resolution is 0)
            # Though resolution=0 should be handled before calling this function
            if target_area == 0:
                error_ratio = float("inf")  # Or handle as a special case if needed
            else:
                error_ratio = abs(target_area - actual_area) / target_area

            # Check if within 20% tolerance and better than the current best match
            if error_ratio <= 0.2 and error_ratio < min_error_ratio:
                min_error_ratio = error_ratio
                best_match = metadata

        # per-item firehose (1 操作で 画像数×解像度数 出る) → TRACE (#1141, logging.md)
        if best_match:
            logger.trace(
                f"Closest resolution match found (error: {min_error_ratio:.2f}): {best_match['id']}",
            )
        else:
            logger.trace(f"No suitable processed image found for resolution {resolution}")

        return best_match  # Return the best match found within tolerance, or None

    # --- Annotation Read Helpers (single image, per-item formatters) ---

    @staticmethod
    def _format_tag_annotation(tag: Any) -> dict[str, Any]:
        """タグアノテーションをdict形式にフォーマットする。

        Args:
            tag: タグORMオブジェクト。

        Returns:
            フォーマット済み辞書。

        """
        return {
            "id": tag.id,
            "tag": tag.tag,
            "tag_id": tag.tag_id,
            "model_id": tag.model_id,
            "existing": tag.existing,
            "is_edited_manually": tag.is_edited_manually,
            "confidence_score": tag.confidence_score,
            "rejected_at": tag.rejected_at,
            "created_at": tag.created_at,
            "updated_at": tag.updated_at,
        }

    @staticmethod
    def _format_caption_annotation(caption: Any) -> dict[str, Any]:
        """キャプションアノテーションをdict形式にフォーマットする。

        Args:
            caption: キャプションORMオブジェクト。

        Returns:
            フォーマット済み辞書。

        """
        return {
            "id": caption.id,
            "caption": caption.caption,
            "model_id": caption.model_id,
            "existing": caption.existing,
            "is_edited_manually": caption.is_edited_manually,
            "rejected_at": caption.rejected_at,
            "created_at": caption.created_at,
            "updated_at": caption.updated_at,
        }

    @staticmethod
    def _format_score_annotation(score: Any) -> dict[str, Any]:
        """スコアアノテーションをdict形式にフォーマットする。

        Args:
            score: スコアORMオブジェクト。

        Returns:
            フォーマット済み辞書。

        """
        return {
            "id": score.id,
            "score": score.score,
            "model_id": score.model_id,
            "is_edited_manually": score.is_edited_manually,
            "created_at": score.created_at,
            "updated_at": score.updated_at,
        }

    @staticmethod
    def _format_rating_annotation(rating: Any) -> dict[str, Any]:
        """レーティングアノテーションをdict形式にフォーマットする。

        Args:
            rating: レーティングORMオブジェクト。

        Returns:
            フォーマット済み辞書。

        """
        model_name = rating.model.name if rating.model else "Unknown"
        litellm_model_id = rating.model.litellm_model_id if rating.model else None
        is_manual = litellm_model_id == MANUAL_EDIT_LITELLM_ID or model_name == MANUAL_EDIT_NAME
        return {
            "id": rating.id,
            "raw_rating_value": rating.raw_rating_value,
            "normalized_rating": rating.normalized_rating,
            "model_id": rating.model_id,
            "model": model_name,
            "model_name": model_name,
            "source": "Manual" if is_manual else "AI",
            "confidence_score": rating.confidence_score,
            "created_at": rating.created_at,
            "updated_at": rating.updated_at,
        }

    @staticmethod
    def _format_score_label_annotation(sl: Any) -> dict[str, Any]:
        """スコアラベルアノテーション (ADR 0028) を dict 形式にフォーマットする。

        ADR 0028 で「常に model 名と組で保持」と決定したため、他 per-item helper と
        異なり ``model`` (model.name) を含める。``sl.model`` relationship が eager
        load されている前提 (``joinedload(ScoreLabel.model)`` 等)。

        Args:
            sl: ScoreLabel ORM オブジェクト。

        Returns:
            フォーマット済み辞書 (model 含む)。
        """
        return {
            "id": sl.id,
            "label": sl.label,
            "model_id": sl.model_id,
            "model": sl.model.name if sl.model else "Unknown",
            "is_edited_manually": sl.is_edited_manually,
            "created_at": sl.created_at,
            "updated_at": sl.updated_at,
        }

    def get_image_annotations(self, image_id: int, *, include_rejected: bool = False) -> dict[str, Any]:
        """指定された画像IDのアノテーション(タグ、キャプション、スコア、スコアラベル、レーティング)を取得する。

        Eager Loadingを使用して関連データを効率的に取得する。

        Args:
            image_id: アノテーションを取得する画像のID。
            include_rejected: True の場合、soft-rejected Tag/Caption も返す。

        Returns:
            アノテーションデータを含む辞書。
            キー: 'tags', 'captions', 'scores', 'score_labels', 'ratings',
            'quality_summary' (ADR 0029、derived view)
            画像が存在しない場合は空のリストを持つ辞書を返す。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。

        """
        logger.debug(f"Getting annotations for image_id: {image_id}")
        annotations: dict[str, Any] = {
            "tags": [],
            "captions": [],
            "scores": [],
            "score_labels": [],
            "ratings": [],
            "quality_summary": {},
        }

        with self.session_factory() as session:
            try:
                stmt = (
                    select(Image)
                    .where(Image.id == image_id)
                    .options(
                        joinedload(Image.tags),
                        joinedload(Image.captions),
                        joinedload(Image.scores),
                        # ADR 0028: score_labels は model 名と組で返すため
                        # ScoreLabel.model も eager load する
                        joinedload(Image.score_labels).joinedload(ScoreLabel.model),
                        joinedload(Image.ratings).joinedload(Rating.model),
                        joinedload(Image.processed_images),
                    )
                )
                image = session.execute(stmt).unique().scalar_one_or_none()

                if image is None:
                    logger.warning(f"画像が見つかりません: image_id={image_id}")
                    return annotations

                annotations = self._assemble_annotations(image, include_rejected=include_rejected)

                logger.debug(
                    f"取得したアノテーション数: tags={len(annotations['tags'])}, "
                    f"captions={len(annotations['captions'])}, scores={len(annotations['scores'])}, "
                    f"score_labels={len(annotations['score_labels'])}, "
                    f"ratings={len(annotations['ratings'])} for image_id={image_id}",
                )
                return annotations

            except SQLAlchemyError as e:
                logger.opt(exception=True).error(
                    f"画像ID {image_id} のアノテーション取得中にエラーが発生しました: {e}"
                )
                raise

    def _assemble_annotations(self, image: Image, *, include_rejected: bool) -> dict[str, Any]:
        """eager-load 済み ``Image`` から 6-key アノテーション dict を組み立てる。

        ``get_image_annotations`` と ``get_image_annotations_batch`` で共有し、単一/一括で
        返り値の形状が完全一致することを保証する (#1140)。soft-reject フィルタは
        tags/captions のみに適用する (scores/score_labels/ratings は非対象)。
        """
        annotations: dict[str, Any] = {
            "tags": [],
            "captions": [],
            "scores": [],
            "score_labels": [],
            "ratings": [],
            "quality_summary": {},
        }
        if image.tags:
            tags = image.tags if include_rejected else [t for t in image.tags if t.rejected_at is None]
            annotations["tags"] = [self._format_tag_annotation(t) for t in tags]
        if image.captions:
            captions = (
                image.captions if include_rejected else [c for c in image.captions if c.rejected_at is None]
            )
            annotations["captions"] = [self._format_caption_annotation(c) for c in captions]
        if image.scores:
            annotations["scores"] = [self._format_score_annotation(s) for s in image.scores]
        if image.score_labels:
            annotations["score_labels"] = [
                self._format_score_label_annotation(sl) for sl in image.score_labels
            ]
        if image.ratings:
            annotations["ratings"] = [self._format_rating_annotation(r) for r in image.ratings]
        # ADR 0029: derived view、永続化しない。raw annotation から毎回計算する。
        annotations["quality_summary"] = compute_quality_summary(
            annotations["score_labels"], annotations["scores"]
        )
        return annotations

    def get_image_annotations_batch(
        self, image_ids: list[int], *, include_rejected: bool = False
    ) -> dict[int, dict[str, Any]]:
        """複数画像のアノテーションを 1 クエリで一括取得する (#1140 N+1 解消)。

        ``get_image_annotations`` と同じ 6-key dict を image_id ごとに返す。
        ``joinedload`` による行増殖を避けるため ``selectinload`` を使う (tag/caption/
        score は ``.model`` を参照しないので relation のみ、rating/score_label は
        ``.model`` も先読みする)。存在しない image_id は空スケルトンを返す (単一版と
        同じ振る舞い)。

        Args:
            image_ids: 取得対象の画像 ID リスト。
            include_rejected: True の場合 soft-rejected Tag/Caption も含める。

        Returns:
            ``{image_id: {tags/captions/scores/score_labels/ratings/quality_summary}}``。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。
        """
        result: dict[int, dict[str, Any]] = {
            image_id: {
                "tags": [],
                "captions": [],
                "scores": [],
                "score_labels": [],
                "ratings": [],
                "quality_summary": {},
            }
            for image_id in image_ids
        }
        if not image_ids:
            return result

        with self.session_factory() as session:
            try:
                # チャンク分割で SQLite バインド変数上限を回避 (数百件なら 1 チャンク)。
                for i in range(0, len(image_ids), self.BATCH_CHUNK_SIZE):
                    chunk = image_ids[i : i + self.BATCH_CHUNK_SIZE]
                    stmt = (
                        select(Image)
                        .where(Image.id.in_(chunk))
                        .options(
                            selectinload(Image.tags),
                            selectinload(Image.captions),
                            selectinload(Image.scores),
                            selectinload(Image.score_labels).selectinload(ScoreLabel.model),
                            selectinload(Image.ratings).selectinload(Rating.model),
                        )
                    )
                    for image in session.execute(stmt).unique().scalars():
                        result[image.id] = self._assemble_annotations(
                            image, include_rejected=include_rejected
                        )
                return result
            except SQLAlchemyError as e:
                logger.opt(exception=True).error(
                    f"アノテーションの一括取得中にエラーが発生しました (count={len(image_ids)}): {e}"
                )
                raise

    def get_low_res_image_paths_batch(self, image_ids: list[int]) -> dict[int, str]:
        """複数画像の最低解像度処理済み画像パスを 1 クエリで一括取得する (#1140)。

        ``get_processed_image(resolution=0)`` と同じ「面積最小」選択を image_id ごとに
        行い、``{image_id: stored_image_path}`` を返す。処理済み画像が無い image_id は
        結果に含めない (単一版の ``get_low_res_image_path`` が None を返すのと整合)。

        Args:
            image_ids: 取得対象の画像 ID リスト。

        Returns:
            ``{image_id: 最低解像度の stored_image_path}``。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。
        """
        if not image_ids:
            return {}

        with self.session_factory() as session:
            try:
                grouped: dict[int, list[ProcessedImage]] = {}
                for i in range(0, len(image_ids), self.BATCH_CHUNK_SIZE):
                    chunk = image_ids[i : i + self.BATCH_CHUNK_SIZE]
                    stmt = select(ProcessedImage).where(ProcessedImage.image_id.in_(chunk))
                    for processed in session.execute(stmt).scalars():
                        grouped.setdefault(processed.image_id, []).append(processed)

                paths: dict[int, str] = {}
                for image_id, processed_list in grouped.items():
                    # 面積最小 (最低解像度) を選ぶ (get_processed_image の resolution==0 と同一基準)。
                    lowest = min(processed_list, key=lambda p: p.width * p.height)
                    stored_path = lowest.stored_image_path
                    if isinstance(stored_path, str) and stored_path:
                        paths[image_id] = stored_path
                return paths
            except SQLAlchemyError as e:
                logger.opt(exception=True).error(
                    f"最低解像度パスの一括取得中にエラーが発生しました (count={len(image_ids)}): {e}"
                )
                raise

    # --- Filter Helpers ---

    def _parse_datetime_str(self, date_str: str | None) -> datetime.datetime | None:
        """日付文字列を UTC timezone-aware datetime オブジェクトに変換。

        アプリケーション全体でUTC統一方針に従い、入力文字列をUTCとして解釈します。
        データベースは TIMESTAMP(timezone=True) でUTC保存されているため、
        フィルタリング時の比較もUTC基準で行います。

        Args:
            date_str: ISO 8601形式の日付文字列 (YYYY-MM-DDTHH:MM:SS or YYYY-MM-DD HH:MM:SS)

        Returns:
            datetime.datetime | None: UTC timezone-aware datetime オブジェクト、無効な場合は None

        """
        if not date_str:
            return None
        try:
            # ISO 8601形式 (YYYY-MM-DDTHH:MM:SS or YYYY-MM-DD HH:MM:SS) を想定
            # スペース区切りも考慮
            date_str = date_str.replace(" ", "T")
            # 小数秒は保持する (切り捨てると境界の前の時刻まで含んでしまう, #1457)

            # naive datetime としてパースしてからUTCタイムゾーンを設定
            # 入力文字列はUTC時刻として解釈する（アプリケーション統一方針）
            parsed_dt = datetime.datetime.fromisoformat(date_str)

            # タイムゾーン情報がない場合はUTCとして扱う
            if parsed_dt.tzinfo is None:
                from datetime import UTC

                parsed_dt = parsed_dt.replace(tzinfo=UTC)

            return parsed_dt
        except ValueError:
            logger.warning(f"無効な日付形式です: {date_str}。無視されます。")
            return None

    def _prepare_like_pattern(self, term: str) -> tuple[str, bool]:
        """検索語からLIKEパターンと完全一致フラグを準備します。"""
        is_exact = False
        pattern = term.strip()  # 前後の空白を除去

        if pattern.startswith('"') and pattern.endswith('"') and len(pattern) > 1:
            # ダブルクォートで囲まれている場合は完全一致
            is_exact = True
            pattern = pattern[1:-1]  # クォートを除去
            # クォート内のワイルドカードはリテラルとして扱う
            pattern = pattern.replace("%", "\\%").replace("_", "\\_").replace("*", "*")
        elif "*" in pattern:
            # アスタリスクがあれば LIKE 検索 (部分一致)
            # アスタリスクを SQL の % に置換
            pattern = pattern.replace("%", "\\%").replace("_", "\\_").replace("*", "%")
            is_exact = False
        else:
            # デフォルトは部分一致 (LIKE)
            is_exact = False
            # 前後に % を追加
            pattern = f"%{pattern.replace('%', '\\%').replace('_', '\\_')}%"

        # logger.debug(f"Prepared pattern: '{pattern}', is_exact: {is_exact} for term: '{term}'")
        return pattern, is_exact

    @staticmethod
    def _to_sqlite_utc_text(value: datetime.datetime) -> str:
        """日時を :meth:`_created_at_key` と同じ正規形 (naive UTC、マイクロ秒 6 桁) のテキストにする。

        aware は UTC へ変換してから tzinfo を外す (SQLite の datetime は naive UTC で保存される)。
        """
        if value.tzinfo is not None:
            value = value.astimezone(datetime.UTC).replace(tzinfo=None)
        return value.isoformat(sep=" ", timespec="microseconds")

    @staticmethod
    def _created_at_key() -> ColumnElement[str]:
        """Image.created_at を比較用の正規形テキスト ``YYYY-MM-DD HH:MM:SS.ffffff`` にする SQL 式。

        保存形式は秒精度 (``CURRENT_TIMESTAMP``)・マイクロ秒付き (SQLAlchemy)・ミリ秒・'T' 区切りが
        混在しうる。日付と時刻の区切りを空白にそろえ、小数部を 6 桁へ 0 埋めして、境界と同じ形の
        文字列として比較する。``julianday()`` はミリ秒へ丸めるため、``.999999`` が翌日に
        入ってしまう (#1457)。正規形の文字列は辞書順 = 時刻順で、精度を落とさない。
        """
        raw = Image.created_at
        seconds_part = func.replace(func.substr(raw, 1, 19), "T", " ")
        fraction = case(
            (func.substr(raw, 20, 1) == ".", func.substr(func.substr(raw, 21) + "000000", 1, 6)),
            else_="000000",
        )
        return seconds_part + "." + fraction

    @classmethod
    def _created_at_conditions(
        cls,
        start_dt: datetime.datetime | None,
        end_dt: datetime.datetime | None,
        end_exclusive_dt: datetime.datetime | None = None,
    ) -> list[ColumnElement[bool]]:
        """登録日 (Image.created_at) の範囲条件を作る (#1457)。

        保存値と境界の両方を同じ正規形テキスト (naive UTC、マイクロ秒 6 桁) にして比較するため、
        保存形式の精度の違いに依存しない (:meth:`_created_at_key`)。

        Args:
            start_dt: 開始 (含む)。
            end_dt: 終了 (含む)。CLI の公開契約 (inclusive end) 用。
            end_exclusive_dt: 終了 (含まない)。GUI の暦日フィルタ用 (翌日 00:00 未満)。

        Returns:
            WHERE 句に AND で渡す条件のリスト。
        """
        stored = cls._created_at_key()
        conditions: list[ColumnElement[bool]] = []
        if start_dt:
            conditions.append(stored >= cls._to_sqlite_utc_text(start_dt))
        if end_dt:
            conditions.append(stored <= cls._to_sqlite_utc_text(end_dt))
        if end_exclusive_dt:
            conditions.append(stored < cls._to_sqlite_utc_text(end_exclusive_dt))
        return conditions

    def _apply_date_filter(
        self,
        query: Select[Any],
        start_dt: datetime.datetime | None,
        end_dt: datetime.datetime | None,
        end_exclusive_dt: datetime.datetime | None = None,
    ) -> Select[Any]:
        """クエリに登録日 (Image.created_at) フィルタを適用する。

        境界の意味は :meth:`_created_at_conditions` を参照。
        """
        conditions = self._created_at_conditions(start_dt, end_dt, end_exclusive_dt)
        if not conditions:
            return query
        return query.where(and_(*conditions))

    def _build_tag_match_condition(
        self, tags: list[str] | None, use_and: bool
    ) -> ColumnElement[bool] | None:
        """タグ一致条件を EXISTS ベースの真偽式として構築する。

        複数タグは ``use_and`` に従い AND (タグごとの EXISTS を結合) / OR
        (単一 EXISTS 内で OR) で合成する。該当タグが無ければ ``None`` を返す。
        query を変更せず式のみ返すことで、tags OR caption 結合 (#1093) に利用できる。

        Args:
            tags: 検索タグリスト。
            use_and: 複数タグの AND/OR 指定。

        Returns:
            EXISTS ベースの真偽式。タグが無ければ ``None``。
        """
        if not tags:
            return None
        if len(tags) > self.MAX_TAG_FILTER_TERMS:
            logger.warning(
                f"タグ検索条件数が上限を超えたため切り詰めます: {len(tags)} -> {self.MAX_TAG_FILTER_TERMS}"
            )
            tags = tags[: self.MAX_TAG_FILTER_TERMS]
        if use_and:
            conditions: list[ColumnElement[bool]] = []
            for tag_term in tags:
                pattern, is_exact = self._prepare_like_pattern(tag_term)
                subquery_condition = (Tag.tag == pattern) if is_exact else Tag.tag.like(pattern)
                conditions.append(
                    select(Tag.id)
                    .where(Tag.image_id == Image.id, Tag.rejected_at.is_(None), subquery_condition)
                    .correlate(Image)
                    .exists()
                )
            return and_(*conditions)

        tag_criteria: list[ColumnElement[bool]] = []
        for tag_term in tags:
            pattern, is_exact = self._prepare_like_pattern(tag_term)
            tag_criteria.append((Tag.tag == pattern) if is_exact else Tag.tag.like(pattern))
        return (
            select(Tag.id)
            .where(Tag.image_id == Image.id, Tag.rejected_at.is_(None), or_(*tag_criteria))
            .correlate(Image)
            .exists()
        )

    def _build_caption_match_condition(
        self, captions: list[str] | None, use_and: bool
    ) -> ColumnElement[bool] | None:
        """キャプション一致条件を EXISTS ベースの真偽式として構築する (#1093)。

        カンマ区切り複数キーワードは全語を対象とし (``keywords[0]`` 限定を撤廃)、
        ``use_and`` に従い AND / OR で合成する。該当キーワードが無ければ ``None`` を返す。

        Args:
            captions: 検索キャプションキーワードのリスト。
            use_and: 複数キーワードの AND/OR 指定。

        Returns:
            EXISTS ベースの真偽式。キーワードが無ければ ``None``。
        """
        if not captions:
            return None
        exists_conditions: list[ColumnElement[bool]] = []
        for caption_term in captions:
            pattern, is_exact = self._prepare_like_pattern(caption_term)
            caption_filter = (Caption.caption == pattern) if is_exact else Caption.caption.like(pattern)
            exists_conditions.append(
                select(Caption.id)
                .where(Caption.image_id == Image.id, Caption.rejected_at.is_(None), caption_filter)
                .correlate(Image)
                .exists()
            )
        if len(exists_conditions) == 1:
            return exists_conditions[0]
        return and_(*exists_conditions) if use_and else or_(*exists_conditions)

    def _build_excluded_tag_conditions(self, excluded_tags: list[str] | None) -> list[ColumnElement[bool]]:
        """除外タグごとの EXISTS 式リストを返す (呼び出し側で ``not_()`` を適用する)。"""
        conditions: list[ColumnElement[bool]] = []
        if not excluded_tags:
            return conditions
        for excluded_tag in excluded_tags:
            pattern, is_exact = self._prepare_like_pattern(excluded_tag)
            excluded_condition = (Tag.tag == pattern) if is_exact else Tag.tag.like(pattern)
            conditions.append(
                select(Tag.id)
                .where(Tag.image_id == Image.id, Tag.rejected_at.is_(None), excluded_condition)
                .correlate(Image)
                .exists()
            )
        return conditions

    def _build_keyword_group_condition(
        self, keyword_groups: list[KeywordSearchGroup], use_and: bool
    ) -> ColumnElement[bool] | None:
        """per-keyword の検索対象語群を真偽式に組み立てる (#1093/#1094)。

        各キーワードは ``(タグエイリアス群のいずれか OR キャプション語のいずれか)`` で
        マッチする (ターゲット横断 OR)。翻訳エイリアスはキーワード内 OR に閉じるため、
        AND 検索でも「元語 AND 翻訳語」を要求しない (#1122 Codex P1)。キーワード間は
        ``use_and`` に従い AND / OR で結合する (#1122 Codex #5)。

        Args:
            keyword_groups: 入力キーワードごとの検索対象語群。
            use_and: キーワード間の AND/OR 指定。

        Returns:
            結合済みの真偽式。マッチ対象語が無ければ ``None``。
        """
        match_conditions: list[ColumnElement[bool]] = []
        for group in keyword_groups:
            target_conditions: list[ColumnElement[bool]] = []
            # タグエイリアス群 / キャプション語群はいずれもキーワード内 OR
            tag_condition = self._build_tag_match_condition(group.tag_terms, use_and=False)
            if tag_condition is not None:
                target_conditions.append(tag_condition)
            caption_condition = self._build_caption_match_condition(group.caption_terms, use_and=False)
            if caption_condition is not None:
                target_conditions.append(caption_condition)
            if not target_conditions:
                continue
            match_conditions.append(
                target_conditions[0] if len(target_conditions) == 1 else or_(*target_conditions)
            )

        if not match_conditions:
            return None
        if len(match_conditions) == 1:
            return match_conditions[0]
        return and_(*match_conditions) if use_and else or_(*match_conditions)

    @staticmethod
    def _collect_caption_terms(
        caption: list[str] | None, keyword_groups: list[KeywordSearchGroup] | None
    ) -> list[str] | None:
        """フラット caption / keyword_groups からキャプション検索語を集約する。"""
        if keyword_groups is not None:
            terms = [term for group in keyword_groups for term in group.caption_terms]
            return terms or None
        return caption

    def _apply_search_term_filters(
        self,
        query: Select[Any],
        tags: list[str] | None,
        caption: list[str] | None,
        excluded_tags: list[str] | None,
        use_and: bool,
        include_untagged: bool,
        keyword_groups: list[KeywordSearchGroup] | None = None,
    ) -> Select[Any]:
        """タグ / キャプション検索語句フィルタをまとめて適用する (#1093)。

        ``keyword_groups`` 指定時は per-keyword の (タグ OR キャプション) を ``use_and`` で
        結合する (GUI 検索フロー)。未指定時はフラットな tags / caption を扱い、両方指定時は
        OR 結合する (export / CLI)。除外タグは検索対象に関わらず常に AND (NOT EXISTS) で適用する。
        include_untagged 指定時はタグ無し画像フィルタ (outerjoin) にフォールバックし、
        キャプション検索が併用されていれば untagged 絞り込み後に caption EXISTS を適用する
        (#1122 Codex P2)。
        """
        if include_untagged:
            query = self._apply_tag_filter(query, tags, excluded_tags, use_and, include_untagged)
            # untagged と caption 検索は併用可能。untagged 絞り込み後に caption 条件を適用する
            caption_terms = self._collect_caption_terms(caption, keyword_groups)
            caption_condition = self._build_caption_match_condition(caption_terms, use_and)
            if caption_condition is not None:
                query = query.where(caption_condition)
            return query

        if keyword_groups is not None:
            positive = self._build_keyword_group_condition(keyword_groups, use_and)
            if positive is not None:
                query = query.where(positive)
        else:
            tag_condition = self._build_tag_match_condition(tags, use_and)
            caption_condition = self._build_caption_match_condition(caption, use_and)
            positive_conditions = [c for c in (tag_condition, caption_condition) if c is not None]
            if len(positive_conditions) == 2:
                logger.debug("タグ + キャプション条件を OR 結合で適用 (#1093)")
                query = query.where(or_(*positive_conditions))
            elif positive_conditions:
                query = query.where(positive_conditions[0])

        for excluded_condition in self._build_excluded_tag_conditions(excluded_tags):
            query = query.where(not_(excluded_condition))
        return query

    def _apply_tag_filter(
        self,
        query: Select[Any],
        tags: list[str] | None,
        excluded_tags: list[str] | None,
        use_and: bool,
        include_untagged: bool,
    ) -> Select[Any]:
        """クエリにタグフィルタを適用します。"""
        if include_untagged:
            # タグが存在しない画像 (outerjoinしてTag.idがNULL)
            # 注: この条件は他のタグ/キャプション条件と併用されない前提 (Manager側で制御想定)
            query = query.outerjoin(
                Tag,
                and_(Image.id == Tag.image_id, Tag.rejected_at.is_(None)),
            ).where(Tag.id.is_(None))
        else:
            tag_condition = self._build_tag_match_condition(tags, use_and)
            if tag_condition is not None:
                logger.debug(f"Applying tag filter (EXISTS, use_and={use_and}) for tags: {tags}")
                query = query.where(tag_condition)

        if excluded_tags and not include_untagged:
            logger.debug(f"Applying excluded tag filter (NOT EXISTS) for tags: {excluded_tags}")
            for excluded_condition in self._build_excluded_tag_conditions(excluded_tags):
                query = query.where(not_(excluded_condition))

        return query

    @staticmethod
    def _normalize_rating_filter(rating_filter: str | list[str] | None) -> list[str]:
        """レーティングフィルタ値を非空文字列のリストへ正規化する。

        単一値 (str) / 複数値 (list[str]) / None を共通の list[str] に揃える
        (Issue #811 マルチセレクト chip)。空文字・None 要素は除去する。

        Args:
            rating_filter: 単一値、複数値、または None。

        Returns:
            正規化された選択値リスト。フィルタ無指定時は空リスト。
        """
        if rating_filter is None:
            return []
        values = [rating_filter] if isinstance(rating_filter, str) else list(rating_filter)
        return [v for v in values if v]

    @classmethod
    def _rating_filter_has_nsfw(cls, rating_filter: str | list[str] | None) -> bool:
        """選択されたレーティングフィルタに NSFW (r/x/xxx) 値が含まれるか判定する。"""
        nsfw_values = {"r", "x", "xxx"}
        return any(v.lower() in nsfw_values for v in cls._normalize_rating_filter(rating_filter))

    def _build_ai_rating_condition(
        self, ai_rating_filter: str | list[str] | None
    ) -> ColumnElement[bool] | None:
        """AI評価レーティングフィルタの WHERE 条件式を構築する (多数決ロジック)。

        単一値・複数値どちらも受け付け、複数値は選択集合の OR として扱う。
        番兵 "UNRATED" (AI評価なし) / "RATED" (AI評価あり) は有無判定として、
        通常のレーティング値 (PG 等) は多数決判定として条件を生成し、選択された
        全条件を OR で合成する。1つの画像に複数のAIモデルによる異なる評価がある
        場合、選択集合のいずれかに一致する評価が 50% 以上を占める画像が多数決
        条件を満たす。

        Args:
            ai_rating_filter: フィルタリングするレーティング値 (PG, PG-13, R, X, XXX,
                UNRATED, RATED) の単一値または複数値。

        Returns:
            WHERE 条件式。フィルタ無指定時は None。
        """
        values = self._normalize_rating_filter(ai_rating_filter)
        if not values:
            return None

        logger.debug(f"Building AI rating condition (majority vote) for ratings: {values}")

        # MANUAL_EDIT は AI フィルタから除外（AI 判定行のみを対象とする）
        ai_only = Rating.model_id.in_(select(Model.id).where(Model.name != "MANUAL_EDIT"))
        has_any_ai_rating = exists(select(Rating.id).where(Rating.image_id == Image.id, ai_only)).correlate(
            Image
        )

        conditions: list[ColumnElement[bool]] = []
        # 番兵を有無判定に、通常値を多数決判定にそれぞれ振り分ける
        sentinels = {v for v in values if v in ("UNRATED", "RATED")}
        concrete = [v for v in values if v not in ("UNRATED", "RATED")]

        if "UNRATED" in sentinels:
            conditions.append(not_(has_any_ai_rating))
        if "RATED" in sentinels:
            conditions.append(has_any_ai_rating)

        if concrete:
            # 多数決ロジック: 画像ごとに総AI評価数とマッチング数を計算し、
            # マッチング数 >= 総評価数 / 2.0 の画像のみを対象にする。
            # マッチング = normalized_rating が選択集合 (concrete) のいずれかに一致。
            concrete_lower = [v.lower() for v in concrete]

            # サブクエリ1: 画像ごとの総AI評価数（MANUAL_EDIT 除外）
            total_ratings_subquery = (
                select(Rating.image_id, func.count(Rating.id).label("total_count"))
                .where(ai_only)
                .group_by(Rating.image_id)
                .subquery()
            )

            # サブクエリ2: 画像ごとのマッチング評価数（MANUAL_EDIT 除外、選択集合 IN）
            matching_ratings_subquery = (
                select(Rating.image_id, func.count(Rating.id).label("matching_count"))
                .where(func.lower(Rating.normalized_rating).in_(concrete_lower), ai_only)
                .group_by(Rating.image_id)
                .subquery()
            )

            # EXISTS条件: マッチング数 >= 総評価数 / 2.0
            # COALESCE(matching_count, 0) で、マッチが0件の画像も処理
            majority_vote_condition = exists(
                select(1)
                .select_from(total_ratings_subquery)
                .outerjoin(
                    matching_ratings_subquery,
                    total_ratings_subquery.c.image_id == matching_ratings_subquery.c.image_id,
                )
                .where(
                    total_ratings_subquery.c.image_id == Image.id,
                    func.coalesce(matching_ratings_subquery.c.matching_count, 0)
                    >= (total_ratings_subquery.c.total_count / 2.0),
                ),
            ).correlate(Image)
            conditions.append(majority_vote_condition)

        return or_(*conditions) if len(conditions) > 1 else conditions[0]

    def _apply_ai_rating_filter(
        self, query: Select[Any], ai_rating_filter: str | list[str] | None
    ) -> Select[Any]:
        """クエリにAI評価レーティングフィルタを適用します (多数決ロジック)。

        Args:
            query (Select): 適用対象のクエリ
            ai_rating_filter: フィルタリングするレーティング値 (単一値または複数値)

        Returns:
            Select: AIレーティングフィルタが適用されたクエリ
        """
        condition = self._build_ai_rating_condition(ai_rating_filter)
        if condition is not None:
            query = query.where(condition)
            logger.debug("AI rating filter applied")
        return query

    def _apply_unrated_filter(
        self,
        query: Select[Any],
        include_unrated: bool,
        only_unrated: bool = False,
    ) -> Select[Any]:
        """クエリに未評価画像フィルタを適用します (Either-based ロジック)。

        only_unrated=True の場合、Rating テーブルに行が無い画像のみを返します。
        include_unrated=False の場合、手動評価またはAI評価のいずれか1つ以上を持つ画像のみを返します。
        include_unrated=True の場合、フィルタリングを行いません。

        Args:
            query (Select): 適用対象のクエリ
            include_unrated (bool): 未評価画像を含めるかどうか
            only_unrated (bool): 未評価画像のみに絞るかどうか

        Returns:
            Select: 未評価フィルタが適用されたクエリ

        """
        has_any_rating = exists().where(Rating.image_id == Image.id).correlate(Image)
        if only_unrated:
            query = query.where(~has_any_rating)
            logger.debug("Unrated filter applied: images must have no ratings")
            return query

        if not include_unrated:
            # MANUAL_EDIT も含む Rating テーブルに行が存在する画像のみを返す
            # (manual rating も Rating テーブルに統一されたため OR は不要)
            query = query.where(has_any_rating)
            logger.debug("Unrated filter applied: images must have at least one rating")

        return query

    @staticmethod
    def _has_model_annotation(litellm_model_id: str) -> ColumnElement[bool]:
        """画像に指定モデルの annotation (tag/caption/score/score_label/rating) があるかの条件。"""
        model_id_subquery = select(Model.id).where(Model.litellm_model_id == litellm_model_id)
        has_tag = (
            exists()
            .where(
                Tag.image_id == Image.id,
                Tag.model_id.in_(model_id_subquery),
                Tag.rejected_at.is_(None),
            )
            .correlate(Image)
        )
        has_caption = (
            exists()
            .where(
                Caption.image_id == Image.id,
                Caption.model_id.in_(model_id_subquery),
                Caption.rejected_at.is_(None),
            )
            .correlate(Image)
        )
        has_score = (
            exists()
            .where(
                Score.image_id == Image.id,
                Score.model_id.in_(model_id_subquery),
            )
            .correlate(Image)
        )
        has_score_label = (
            exists()
            .where(
                ScoreLabel.image_id == Image.id,
                ScoreLabel.model_id.in_(model_id_subquery),
            )
            .correlate(Image)
        )
        has_rating = (
            exists()
            .where(
                Rating.image_id == Image.id,
                Rating.model_id.in_(model_id_subquery),
            )
            .correlate(Image)
        )
        return or_(has_tag, has_caption, has_score, has_score_label, has_rating)

    def _apply_missing_model_filter(
        self,
        query: Select[Any],
        missing_model_litellm_id: str | None,
    ) -> Select[Any]:
        """指定モデルの annotation が無い画像のみを返すフィルタを適用する。"""
        if not missing_model_litellm_id:
            return query

        query = query.where(not_(self._has_model_annotation(missing_model_litellm_id)))
        logger.debug(f"Missing model filter applied: litellm_model_id={missing_model_litellm_id}")
        return query

    def get_image_ids_with_model_annotations(self, image_ids: list[int], litellm_model_id: str) -> set[int]:
        """指定画像のうち、指定モデルの annotation が既にある画像 ID を返す。

        CLI --missing-model と同じ判定 (tag/caption は未 reject のもの、score/score_label/
        rating は存在) を使う。GUI 再実行で完了済みの (画像, モデル) を飛ばすために使う (ADR 0109)。

        Args:
            image_ids: 検査対象の画像 ID。
            litellm_model_id: モデルの litellm_model_id。

        Returns:
            annotation がある画像 ID の集合。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。
        """
        if not image_ids:
            return set()
        with self.session_factory() as session:
            try:
                found: set[int] = set()
                for i in range(0, len(image_ids), self.BATCH_CHUNK_SIZE):
                    chunk = image_ids[i : i + self.BATCH_CHUNK_SIZE]
                    stmt = (
                        select(Image.id)
                        .where(Image.id.in_(chunk))
                        .where(self._has_model_annotation(litellm_model_id))
                    )
                    found.update(session.execute(stmt).scalars().all())
                logger.debug(
                    f"モデル別アノテーション存在チェック: model={litellm_model_id}, "
                    f"{len(found)}/{len(image_ids)}件にあり"
                )
                return found
            except SQLAlchemyError as e:
                logger.opt(exception=True).error(f"モデル別アノテーション存在チェック中にエラー: {e}")
                raise

    def _apply_nsfw_filter(self, query: Select[Any], include_nsfw: bool, session: Session) -> Select[Any]:
        """クエリにNSFWフィルタを適用します。"""
        if not include_nsfw:
            # NSFWとみなすレーティング値 (小文字にして比較)
            nsfw_ratings = ["r", "x", "xxx"]

            # AIによるレーティングに基づく除外条件
            # Rating テーブルを LEFT JOIN する (なければ Rating.id is NULL)
            # query = query.outerjoin(Rating, Image.id == Rating.image_id)
            # 条件: Rating が存在し、かつ normalized_rating が NSFW リストに含まれる
            ai_nsfw_condition = (
                exists()
                .where(Rating.image_id == Image.id, func.lower(Rating.normalized_rating).in_(nsfw_ratings))
                .correlate(Image)
            )

            # 手動レーティングに基づく除外条件（ratingsテーブルから最新のMANUAL_EDIT ratingを参照）
            # 読み取りフィルタではモデルを作らず、未登録なら一致なしとなる scalar SELECT を使う。
            manual_edit_model_id = (
                select(Model.id).where(Model.litellm_model_id == MANUAL_EDIT_LITELLM_ID).scalar_subquery()
            )
            manual_nsfw_condition = (
                exists()
                .where(
                    Rating.image_id == Image.id,
                    Rating.model_id == manual_edit_model_id,
                    func.lower(Rating.normalized_rating).in_(nsfw_ratings),
                )
                .correlate(Image)
            )

            # タグベースのNSFW判定（"nsfw" / "explicit" タグが付いている画像を除外）
            tag_nsfw_condition = (
                exists()
                .where(
                    Tag.image_id == Image.id,
                    Tag.rejected_at.is_(None),
                    func.lower(Tag.tag).in_(["nsfw", "explicit"]),
                )
                .correlate(Image)
            )

            # AIレーティング、手動レーティング、またはタグがNSFWである画像を除外
            query = query.where(not_(or_(ai_nsfw_condition, manual_nsfw_condition, tag_nsfw_condition)))
            # レーティング情報がない (NULL) 画像は除外しない
        return query

    def _resolve_score_filtered_ids(
        self,
        session: Session,
        query: Select[Any],
        score_min: float | None,
        score_max: float | None,
    ) -> list[int] | None:
        """スコア範囲フィルタを詳細パネル表示と同じ集約スコアで解決する (Issue #1026)。

        詳細パネルが表示する代表スコアは ``_derive_manual_score`` (手動優先) →
        無ければ ``_derive_ai_score`` (複数 AI モデルを ``calibrate_to_display`` +
        ``display_weight_for`` で重み付き平均した集約値) で導出される。一方、従来の
        スコアフィルタは Score 行単位の ``display_score`` 列に対する SQL ``exists()``
        で「どれか 1 行が範囲内」を判定していたため、両者の基準がずれ「フィルタに
        ヒットしたのに詳細パネルの表示スコアは範囲外」という不整合が生じていた。

        本メソッドは他フィルタ (+ 解像度フィルタ) 適用済みの候補 image_id を
        ``BATCH_CHUNK_SIZE`` チャンクで一括 load し、表示側と同一の導出関数で
        代表スコアを求め、範囲内の image_id を昇順で返す。呼び出し側は件数を
        ``len()`` で、ページングを id リストのスライスで Python 完結させることで、
        単一 SQL への巨大な ``IN`` 展開 (SQLite bind 変数上限超過) を避けつつ
        フィルタと表示が同じ集約値を通ることを保証する (Codex PR #1043 P2 対応)。

        Args:
            session: SQLAlchemy セッション。
            query: スコア以外のフィルタ (解像度フィルタ含む) を適用済みの
                ``select(Image.id)`` クエリ。
            score_min: 最小スコア値 (0.0-10.0)。None は下限なし。
            score_max: 最大スコア値 (0.0-10.0)。None は上限なし。

        Returns:
            スコア未指定時は ``None`` (呼び出し側は従来の SQL 完結経路を使う)。
            指定時は代表スコアが範囲内の image_id を Image.id 昇順に並べた list。
        """
        if score_min is None and score_max is None:
            return None

        # 0.0-10.0 表示尺度で比較 (Issue #626: display_score と同じ尺度)。
        db_min = score_min if score_min is not None else 0.0
        db_max = score_max if score_max is not None else 10.0

        # 他フィルタ・解像度フィルタを通過した候補 image_id を取得する。
        candidate_ids: list[int] = list(session.execute(query).scalars().all())

        matched_ids: list[int] = []
        # N+1 を避けるため scores (と calibrate に必要な model) をチャンク一括 load する。
        # チャンクサイズで bind 変数を有界に保つ (SQLite の上限超過を回避)。
        for start in range(0, len(candidate_ids), self.BATCH_CHUNK_SIZE):
            chunk = candidate_ids[start : start + self.BATCH_CHUNK_SIZE]
            images = (
                session.execute(
                    select(Image)
                    .where(Image.id.in_(chunk))
                    .options(selectinload(Image.scores).selectinload(Score.model))
                )
                .scalars()
                .all()
            )
            for image in images:
                representative = self._representative_display_score(image)
                # スコアが無い画像は従来の exists() と同じくフィルタ対象外 (除外) にする。
                if representative is None:
                    continue
                if db_min <= representative <= db_max:
                    matched_ids.append(image.id)

        matched_ids.sort()
        logger.debug(
            f"Score filter applied (aggregate display_score): {db_min:.2f}-{db_max:.2f}, "
            f"候補 {len(candidate_ids)}件 → 一致 {len(matched_ids)}件"
        )
        return matched_ids

    def _page_score_filtered_ids(
        self,
        session: Session,
        matched_ids: list[int],
        sort_field: str,
        sort_direction: str,
        offset: int,
        limit: int | None,
    ) -> list[int]:
        """スコアフィルタ済み id 集合を sort/offset/limit でページングし対象ページの id を返す。

        既存 SQL 経路の ``order_by(sort_col).offset().limit()`` と同じページ確定を
        Python 側で行う。``file_path`` ソート時のみ id→filename を ``BATCH_CHUNK_SIZE``
        チャンクで bounded に取得してソートキーとし、それ以外は Image.id でソートする。
        これにより count/page が単一 SQL の巨大 ``IN`` を実行しない (Codex PR #1043 P2)。

        Args:
            session: SQLAlchemy セッション。
            matched_ids: スコア範囲を満たす image_id (Image.id 昇順)。
            sort_field: ソートキー。"file_path" は filename、それ以外は Image.id。
            sort_direction: "desc" で降順、それ以外は昇順。
            offset: ページ開始位置。
            limit: 取得件数上限。None は offset 以降すべて。

        Returns:
            当該ページの image_id リスト (ソート順)。
        """
        if sort_field == "file_path":
            # filename でソートするため id→filename を chunk 取得 (bind を有界に保つ)。
            filename_by_id: dict[int, str] = {}
            for start in range(0, len(matched_ids), self.BATCH_CHUNK_SIZE):
                chunk = matched_ids[start : start + self.BATCH_CHUNK_SIZE]
                for row in session.execute(
                    select(Image.id, Image.filename).where(Image.id.in_(chunk))
                ).all():
                    filename_by_id[row.id] = row.filename or ""
            ordered = sorted(matched_ids, key=lambda i: (filename_by_id.get(i, ""), i))
        else:
            ordered = sorted(matched_ids)

        if sort_direction == "desc":
            ordered.reverse()

        start_at = offset or 0
        if limit is not None:
            return ordered[start_at : start_at + limit]
        return ordered[start_at:]

    @staticmethod
    def _representative_display_score(image: Image) -> float | None:
        """スコアフィルタ判定用の代表スコアを返す (Issue #1026)。

        ``_derive_display_score`` と同じ「手動優先 → 無ければ AI 集約」の合成だが、
        スコアが 1 件も無い画像は ``0.0`` ではなく ``None`` を返す点だけが異なる。
        フィルタでは「スコア未設定の画像を範囲 0.0-x にヒットさせない」ため、
        表示 (未設定は 0.0 表示) と区別してスコアの有無を明示する必要がある。

        Args:
            image: scores リレーションを load 済みの Image。

        Returns:
            代表スコア (0.0-10.0)。スコア行が 1 件も無ければ None。
        """
        manual = ImageRepository._derive_manual_score(image)
        if manual is not None:
            return manual
        return ImageRepository._derive_ai_score(image)

    def _fetch_scored_metadata_page(
        self,
        session: Session,
        score_filtered_ids: list[int],
        filter_criteria: ImageFilterCriteria,
    ) -> tuple[list[dict[str, Any]], int]:
        """スコアフィルタ済み id 集合からページの metadata と総件数を返す (Issue #1026)。

        ``get_images_by_filter`` のスコア指定経路。総件数は ``len()``、ページングは
        id リストのスライスで Python 完結させ、metadata 取得のみ bounded IN で行う。

        Args:
            session: SQLAlchemy セッション。
            score_filtered_ids: スコア範囲を満たす image_id (Image.id 昇順)。
            filter_criteria: 検索条件 (sort / offset / limit / resolution 等)。

        Returns:
            (ページの metadata リスト, 総件数)。
        """
        total_count = len(score_filtered_ids)
        if total_count == 0:
            logger.info("指定された条件に一致する画像が見つかりませんでした。")
            return [], 0

        page_ids = self._page_score_filtered_ids(
            session,
            score_filtered_ids,
            filter_criteria.sort_field,
            filter_criteria.sort_direction,
            filter_criteria.offset,
            filter_criteria.limit,
        )
        final_metadata_list = self._fetch_filtered_metadata(
            session,
            page_ids,
            filter_criteria.resolution,
            include_annotations=filter_criteria.include_annotations,
        )
        logger.info(f"最終的な検索結果: {len(final_metadata_list)} 件 / 総件数: {total_count} 件")
        return final_metadata_list, total_count

    def _build_manual_rating_condition(
        self,
        manual_rating_filter: str | list[str] | None,
        session: Session,
    ) -> ColumnElement[bool] | None:
        """手動評価レーティングフィルタの WHERE 条件式を構築する。

        単一値・複数値どちらも受け付け、複数値は選択集合の OR として扱う
        (Issue #811 マルチセレクト chip)。番兵 "UNRATED" (手動レーティングなし) /
        "RATED" (手動レーティングあり) は有無判定として、通常のレーティング値は
        値一致 (IN) として条件を生成し、選択された全条件を OR で合成する。

        Args:
            manual_rating_filter: フィルタリングするレーティング値の単一値または複数値。
            session: MANUAL_EDIT モデル ID 解決用の SQLAlchemy セッション。

        Returns:
            WHERE 条件式。フィルタ無指定時は None。
        """
        values = self._normalize_rating_filter(manual_rating_filter)
        if not values:
            return None

        # 読み取りフィルタではモデルを作らず、未登録なら一致なしとなる scalar SELECT を使う。
        manual_edit_model_id = (
            select(Model.id).where(Model.litellm_model_id == MANUAL_EDIT_LITELLM_ID).scalar_subquery()
        )
        has_manual_rating_subq = (
            select(Rating.image_id).where(Rating.model_id == manual_edit_model_id).distinct()
        )

        conditions: list[ColumnElement[bool]] = []
        sentinels = {v for v in values if v in ("UNRATED", "RATED")}
        concrete = [v for v in values if v not in ("UNRATED", "RATED")]

        if "UNRATED" in sentinels:
            conditions.append(Image.id.notin_(has_manual_rating_subq))
        if "RATED" in sentinels:
            conditions.append(Image.id.in_(has_manual_rating_subq))

        if concrete:
            # 特定の手動レーティング (選択集合のいずれか) を持つ画像をフィルタ
            manual_rating_subq = (
                select(Rating.image_id)
                .where(Rating.normalized_rating.in_(concrete))
                .where(Rating.model_id == manual_edit_model_id)
                .distinct()
            )
            conditions.append(Image.id.in_(manual_rating_subq))

        return or_(*conditions) if len(conditions) > 1 else conditions[0]

    def _apply_manual_filters(
        self,
        query: Select[Any],
        manual_rating_filter: str | list[str] | None,
        manual_edit_filter: bool | None,
        session: Session,
    ) -> Select[Any]:
        """クエリに手動評価と手動編集フラグのフィルタを適用します。"""
        manual_rating_condition = self._build_manual_rating_condition(manual_rating_filter, session)
        if manual_rating_condition is not None:
            query = query.where(manual_rating_condition)

        return self._apply_manual_edit_filter(query, manual_edit_filter)

    def _apply_manual_edit_filter(
        self,
        query: Select[Any],
        manual_edit_filter: bool | None,
    ) -> Select[Any]:
        """クエリに手動編集フラグフィルタを適用します (レーティングとは独立して常に AND)。"""
        if manual_edit_filter is not None:
            has_manual_edit = or_(
                exists()
                .where(
                    Tag.image_id == Image.id,
                    Tag.rejected_at.is_(None),
                    Tag.is_edited_manually.is_(True),
                )
                .correlate(Image),
                exists()
                .where(
                    Caption.image_id == Image.id,
                    Caption.rejected_at.is_(None),
                    Caption.is_edited_manually.is_(True),
                )
                .correlate(Image),
                exists().where(Score.image_id == Image.id, Score.is_edited_manually).correlate(Image),
            )

            if manual_edit_filter:
                query = query.where(has_manual_edit)
            else:
                query = query.where(not_(has_manual_edit))

        return query

    def _apply_reviewed_at_filter(self, query: Select[Any], reviewed_at_filter: str | None) -> Select[Any]:
        """クエリにレビュー状態フィルタを適用する。

        Args:
            query: 元のSelectクエリ。
            reviewed_at_filter: フィルタ値。"unreviewed" | "reviewed" | None=全て。

        Returns:
            フィルタ適用後のクエリ。
        """
        if reviewed_at_filter == "unreviewed":
            query = query.where(Image.reviewed_at.is_(None))
        elif reviewed_at_filter == "reviewed":
            query = query.where(Image.reviewed_at.is_not(None))
        return query

    def _apply_error_state_filter(self, query: Select[Any], error_state_filter: str | None) -> Select[Any]:
        """クエリにエラー状態フィルタを適用する。未解決エラー（resolved_at IS NULL）を基準にする。

        Args:
            query: 元のSelectクエリ。
            error_state_filter: フィルタ値。"has_error" | "no_error" | None=全て。

        Returns:
            フィルタ適用後のクエリ。
        """
        if error_state_filter not in ("has_error", "no_error"):
            return query
        has_unresolved = (
            exists()
            .where(ErrorRecord.image_id == Image.id, ErrorRecord.resolved_at.is_(None))
            .correlate(Image)
        )
        if error_state_filter == "has_error":
            return query.where(has_unresolved)
        return query.where(~has_unresolved)

    def _apply_model_filter(self, query: Select[Any], model_filter: list[str] | None) -> Select[Any]:
        """クエリにモデルフィルタを適用する。指定 litellm_model_id のアノテーションを持つ画像のみ。

        Args:
            query: 元のSelectクエリ。
            model_filter: litellm_model_id のリスト。None または空リストの場合はフィルタなし。

        Returns:
            フィルタ適用後のクエリ。
        """
        if not model_filter:
            return query
        model_id_subq = select(Model.id).where(Model.litellm_model_id.in_(model_filter)).scalar_subquery()
        has_annotation = or_(
            exists().where(Tag.image_id == Image.id, Tag.model_id.in_(model_id_subq)).correlate(Image),
            exists()
            .where(Caption.image_id == Image.id, Caption.model_id.in_(model_id_subq))
            .correlate(Image),
            exists().where(Score.image_id == Image.id, Score.model_id.in_(model_id_subq)).correlate(Image),
        )
        return query.where(has_annotation)

    # --- Annotation Format for Metadata (batch read helpers) ---

    @staticmethod
    def _is_annotation_adopted(annotation: Any) -> bool:
        """Return False only for concrete soft-rejected Tag/Caption rows."""
        return not isinstance(getattr(annotation, "rejected_at", None), datetime.datetime)

    def _format_tags(self, image: Image, annotations: dict[str, Any]) -> None:
        """タグアノテーション情報をフォーマットする。

        Args:
            image: 画像オブジェクト。
            annotations: フォーマット結果を格納する辞書（直接更新される）。

        """
        adopted_tags = [tag for tag in image.tags if self._is_annotation_adopted(tag)] if image.tags else []
        if adopted_tags:
            annotations["tags"] = [
                {
                    "id": tag.id,
                    "tag": tag.tag,
                    "tag_id": tag.tag_id,
                    "model_id": tag.model_id,
                    "model_name": tag.model.name if tag.model else "Unknown",
                    "source": self._tag_source(tag),
                    "existing": tag.existing,
                    "is_edited_manually": tag.is_edited_manually,
                    "confidence_score": tag.confidence_score,
                    "created_at": tag.created_at,
                    "updated_at": tag.updated_at,
                }
                for tag in adopted_tags
            ]
            annotations["tags_text"] = ", ".join([tag.tag for tag in adopted_tags])
        else:
            annotations["tags"] = []
            annotations["tags_text"] = ""

    @staticmethod
    def _tag_source(tag: Tag) -> str:
        """タグ 1 行の出所区分 (表示用) を返す (ADR 0111)。

        擬似モデルの行は model_id で出所が決まる: 関連ファイル取り込み (SIDECAR_IMPORT) は
        ``"Import"``、画像処理の自動タグ (IMAGE_PROCESSING) は ``"Processing"``、学習データセット
        から写したタグ (KOHYA_DATASET、ADR 0104) は ``"Dataset"``、手動編集 (MANUAL_EDIT) は
        ``"Manual"``。それ以外は従来どおりフラグで判定する。
        """
        litellm_model_id = tag.model.litellm_model_id if tag.model else None
        return tag_source_label(litellm_model_id, tag.is_edited_manually, tag.existing)

    def _format_captions(self, image: Image, annotations: dict[str, Any]) -> None:
        """キャプションアノテーション情報をフォーマットする。

        Args:
            image: 画像オブジェクト。
            annotations: フォーマット結果を格納する辞書（直接更新される）。

        """
        adopted_captions = (
            [caption for caption in image.captions if self._is_annotation_adopted(caption)]
            if image.captions
            else []
        )
        if adopted_captions:
            annotations["captions"] = [
                {
                    "id": caption.id,
                    "caption": caption.caption,
                    "model_id": caption.model_id,
                    "model_name": caption.model.name if caption.model else "Unknown",
                    "existing": caption.existing,
                    "is_edited_manually": caption.is_edited_manually,
                    "created_at": caption.created_at,
                    "updated_at": caption.updated_at,
                }
                for caption in adopted_captions
            ]
            from datetime import datetime

            latest_caption = max(
                adopted_captions,
                key=lambda c: c.created_at or datetime.min,
            )
            annotations["caption_text"] = latest_caption.caption
        else:
            annotations["captions"] = []
            annotations["caption_text"] = ""

    def _format_scores(self, image: Image, annotations: dict[str, Any]) -> None:
        """スコアアノテーション情報をフォーマットする。

        Args:
            image: 画像オブジェクト。
            annotations: フォーマット結果を格納する辞書（直接更新される）。

        """
        if image.scores:
            annotations["scores"] = [
                {
                    "id": score.id,
                    "score": score.score,
                    "model_id": score.model_id,
                    "model_name": score.model.name if score.model else "Unknown",
                    "is_edited_manually": score.is_edited_manually,
                    "created_at": score.created_at,
                    "updated_at": score.updated_at,
                }
                for score in image.scores
            ]
            annotations["score_value"] = self._derive_display_score(image)
            # AI / 手動を分離した値も公開する (Issue #825: スコアカードの AI セクションは
            # 純粋 AI 値、人間セクションは手動値のみを表示する)。
            annotations["ai_score_value"] = self._derive_ai_score(image)
            annotations["manual_score_value"] = self._derive_manual_score(image)
        else:
            annotations["scores"] = []
            annotations["score_value"] = 0.0
            annotations["ai_score_value"] = None
            annotations["manual_score_value"] = None

    @staticmethod
    def _derive_display_score(image: Image) -> float:
        """Score 行から 0.0-10.0 の表示スコア (``score_value``) を導出する (Issue #626)。

        導出規約:

        - 手動行 (``is_edited_manually=True``) があれば、その最新の生値 (既に 0-10) を
          最優先で採用する。
        - 手動行が無ければ AI Score 行を model 単位で 1 値にまとめ、各 model の生値を
          ``calibrate_to_display`` で 0-10 化した平均を採用する。
        - Score 行が空 (呼び出し側で別途処理) の場合の保険として 0.0 を返す。

        新データは scorer 1 行/model だが、旧データ (Issue #626 以前) では同一 model に
        positive/complement 2 行が残り得る。その場合は best-effort で最新行を採用する。
        legacy 2 行データは近似値となり得るため、正確化には再アノテーションが必要。

        Args:
            image: scores リレーションを load 済みの Image。

        Returns:
            0.0-10.0 の表示スコア。
        """
        manual = ImageRepository._derive_manual_score(image)
        if manual is not None:
            return manual
        ai = ImageRepository._derive_ai_score(image)
        return ai if ai is not None else 0.0

    @staticmethod
    def _derive_manual_score(image: Image) -> float | None:
        """手動編集行 (``is_edited_manually=True``) の最新生値 (0-10) を返す (Issue #825)。

        手動スコアが無ければ ``None`` を返す (スコアカード人間セクションは未設定表示)。
        """
        manual_scores = [s for s in image.scores if s.is_edited_manually]
        if not manual_scores:
            return None
        latest_manual = max(manual_scores, key=lambda s: s.created_at)
        return float(latest_manual.score)

    @staticmethod
    def _derive_ai_score(image: Image) -> float | None:
        """AI Score 行のみから 0.0-10.0 の表示スコアを導出する (Issue #825)。

        手動編集行は無視し、model 単位の最新行を ``calibrate_to_display`` で 0-10 化した
        加重平均を返す。AI Score 行が無ければ ``None`` を返す
        (スコアカード AI セクションは未設定表示)。
        """
        ai_scores = [s for s in image.scores if not s.is_edited_manually]
        if not ai_scores:
            return None

        # model 単位で最新行を 1 つに絞る (legacy 複数行データは近似)。
        # model_id は SET NULL で None になり得る (model 削除済み orphan 行)。
        latest_by_model: dict[int | None, Score] = {}
        for score_row in ai_scores:
            existing = latest_by_model.get(score_row.model_id)
            if existing is None or score_row.created_at > existing.created_at:
                latest_by_model[score_row.model_id] = score_row

        weighted_sum: float = 0.0
        total_weight: float = 0.0
        for score_row in latest_by_model.values():
            model_name = score_row.model.name if score_row.model else ""
            value = calibrate_to_display(model_name, float(score_row.score))
            weight = display_weight_for(model_name)
            weighted_sum += value * weight
            total_weight += weight

        if total_weight == 0.0:
            return None
        return weighted_sum / total_weight

    def _format_score_labels(self, image: Image, annotations: dict[str, Any]) -> None:
        """スコアラベル (canonical scorer の categorical 分類) をフォーマットする。

        ADR 0028 に基づき、各 entry は {model, label} ペアで保持し、scalar shorthand
        は持たない (multi-scorer の集約 / 多数決方式の前提)。

        Args:
            image: 画像オブジェクト。
            annotations: フォーマット結果を格納する辞書（直接更新される）。

        """
        if image.score_labels:
            annotations["score_labels"] = [
                self._format_score_label_annotation(sl) for sl in image.score_labels
            ]
        else:
            annotations["score_labels"] = []

    def _format_ratings(self, image: Image, annotations: dict[str, Any]) -> None:
        """レーティングアノテーション情報をフォーマットする。

        Args:
            image: 画像オブジェクト。
            annotations: フォーマット結果を格納する辞書（直接更新される）。

        """
        if image.ratings:
            annotations["ratings"] = [self._format_rating_annotation(rating) for rating in image.ratings]
            latest_rating = max(image.ratings, key=lambda r: r.created_at)
            annotations["rating_value"] = latest_rating.normalized_rating
            # AI / 手動を分離した値も公開する (Issue #825)。
            annotations["ai_rating_value"] = self._derive_ai_rating(image)
            annotations["manual_rating_value"] = self._derive_manual_rating(image)
        else:
            annotations["ratings"] = []
            annotations["rating_value"] = ""
            annotations["ai_rating_value"] = ""
            annotations["manual_rating_value"] = ""

    @staticmethod
    def _derive_ai_rating(image: Image) -> str:
        """AI 判定 (非 MANUAL_EDIT) の最新 normalized_rating を返す (Issue #825)。

        AI rating が無ければ空文字を返す (スコアカード AI セクションは未設定表示)。
        """
        ai_ratings = [r for r in image.ratings if not (r.model and r.model.name == MANUAL_EDIT_NAME)]
        if not ai_ratings:
            return ""
        latest = max(ai_ratings, key=lambda r: r.created_at)
        return latest.normalized_rating or ""

    @staticmethod
    def _derive_manual_rating(image: Image) -> str:
        """手動編集 (MANUAL_EDIT) の最新 normalized_rating を返す (Issue #825)。

        手動 rating が無ければ空文字を返す (スコアカード人間セクションは未設定表示)。
        """
        manual_ratings = [r for r in image.ratings if r.model and r.model.name == MANUAL_EDIT_NAME]
        if not manual_ratings:
            return ""
        latest = max(manual_ratings, key=lambda r: r.created_at)
        return latest.normalized_rating or ""

    def _format_annotations_for_metadata(self, image: Image) -> dict[str, Any]:
        """画像のアノテーション情報を辞書形式にフォーマット。

        Args:
            image: 画像オブジェクト。

        Returns:
            フォーマット済みアノテーション情報辞書。

        """
        annotations: dict[str, Any] = {}

        self._format_tags(image, annotations)
        self._format_captions(image, annotations)
        self._format_scores(image, annotations)
        self._format_score_labels(image, annotations)
        self._format_ratings(image, annotations)

        # ADR 0029: derived view。GUI のメタデータ経路 (SelectedImageDetailsWidget) も
        # quality_summary を受け取れるよう、get_image_annotations と同じく派生計算する。
        annotations["quality_summary"] = compute_quality_summary(
            annotations.get("score_labels", []), annotations.get("scores", [])
        )

        # per-image 整形詳細は firehose のため TRACE (通常デバッグでは抑制、ADR 0047)
        logger.trace(
            f"Formatted annotations: tags={len(annotations.get('tags', []))}, "
            f"captions={len(annotations.get('captions', []))}, "
            f"scores={len(annotations.get('scores', []))}, "
            f"score_labels={len(annotations.get('score_labels', []))}, "
            f"ratings={len(annotations.get('ratings', []))}",
        )

        return annotations

    # --- Metadata Fetchers (used by get_images_by_filter / get_images_metadata_batch) ---

    def _fetch_original_image_metadata(
        self,
        session: Session,
        image_ids: list[int],
        include_annotations: bool = True,
    ) -> list[dict[str, Any]]:
        """オリジナル画像のメタデータをアノテーション付きで取得する。

        Args:
            session: SQLAlchemyセッション。
            image_ids: 画像IDリスト。

        Returns:
            メタデータ辞書のリスト。

        """
        # Issue #965: include_annotations=False のとき (検索フェーズ) は
        # アノテーション 5 リレーションの selectinload と Python 整形を省き、
        # id + Image カラムのみを取得してサムネイル/プレビュー表示を高速化する。
        orig_stmt = select(Image).where(Image.id.in_(image_ids))
        if include_annotations:
            orig_stmt = orig_stmt.options(
                selectinload(Image.tags).selectinload(Tag.model),
                selectinload(Image.captions).selectinload(Caption.model),
                selectinload(Image.scores).selectinload(Score.model),
                selectinload(Image.score_labels).selectinload(ScoreLabel.model),
                selectinload(Image.ratings).selectinload(Rating.model),
            )
        orig_results: list[Image] = list(session.execute(orig_stmt).scalars().all())

        result = []
        for img in orig_results:
            metadata = {c.name: getattr(img, c.name) for c in img.__table__.columns}
            if include_annotations:
                metadata.update(self._format_annotations_for_metadata(img))
            result.append(metadata)
        return result

    def _fetch_processed_image_metadata(
        self,
        session: Session,
        image_ids: list[int],
        resolution: int,
        include_annotations: bool = True,
    ) -> list[dict[str, Any]]:
        """処理済み画像のメタデータをアノテーション付きで取得する。

        Args:
            session: SQLAlchemyセッション。
            image_ids: 画像IDリスト。
            resolution: 対象解像度。

        Returns:
            メタデータ辞書のリスト。

        """
        proc_stmt = select(ProcessedImage).where(ProcessedImage.image_id.in_(image_ids))
        all_proc_images = session.execute(proc_stmt).scalars().all()

        # Issue #965: 検索フェーズ (include_annotations=False) ではアノテーション先読みを省く。
        annotations_by_image_id: dict[int, dict[str, Any]] = {}
        if include_annotations:
            # Original Imageのアノテーション情報を一括取得
            orig_annotations_stmt = (
                select(Image)
                .where(Image.id.in_(image_ids))
                .options(
                    selectinload(Image.tags).selectinload(Tag.model),
                    selectinload(Image.captions).selectinload(Caption.model),
                    selectinload(Image.scores).selectinload(Score.model),
                    selectinload(Image.score_labels).selectinload(ScoreLabel.model),
                    selectinload(Image.ratings).selectinload(Rating.model),
                )
            )
            orig_images = session.execute(orig_annotations_stmt).scalars().all()
            annotations_by_image_id = {
                img.id: self._format_annotations_for_metadata(img) for img in orig_images
            }

        # image_id ごとにグループ化
        proc_images_by_id: dict[int, list[dict[str, Any]]] = {}
        for img in all_proc_images:
            if img.image_id not in proc_images_by_id:
                proc_images_by_id[img.image_id] = []
            proc_metadata = {c.name: getattr(img, c.name) for c in img.__table__.columns}
            # idをimages.idに統一（GUI全体で「画像ID」として使われるため）
            # processed_images.idはprocessed_image_idとして保持
            proc_metadata["processed_image_id"] = proc_metadata["id"]
            proc_metadata["id"] = img.image_id
            if img.image_id in annotations_by_image_id:
                proc_metadata.update(annotations_by_image_id[img.image_id])
            proc_images_by_id[img.image_id].append(proc_metadata)

        result = []
        for image_id in image_ids:
            metadata_list = proc_images_by_id.get(image_id, [])
            if metadata_list:
                selected = self._filter_by_resolution(metadata_list, resolution)
                if selected:
                    result.append(selected)
        return result

    def _fetch_filtered_metadata(
        self,
        session: Session,
        image_ids: list[int],
        resolution: int,
        include_annotations: bool = True,
    ) -> list[dict[str, Any]]:
        """フィルタリングされたIDリストに基づき、指定解像度のメタデータを取得する。

        ``image_ids`` は ``BATCH_CHUNK_SIZE`` チャンクに分割して取得し連結する。
        original/processed fetcher とその selectinload は ``...in_(image_ids)`` を
        組むため、limit 無しで大量 id が渡る経路 (スコアフィルタ全件等) でも単一 SQL
        の bind 変数が SQLite の上限を超えないようにする (Codex PR #1043 P2)。入力順は
        チャンク境界をまたいでも保持される。

        Args:
            session: SQLAlchemyセッション。
            image_ids: 画像IDリスト。
            resolution: 対象解像度(0はオリジナル)。
            include_annotations: アノテーション (tags/captions/scores/score_labels/
                ratings) を含めるか。False の場合は id + テーブルカラムのみ取得する
                (Issue #965: 検索フェーズの高速化)。

        Returns:
            メタデータ辞書のリスト。

        """
        if not image_ids:
            return []

        if len(image_ids) <= self.BATCH_CHUNK_SIZE:
            return self._fetch_metadata_chunk(session, image_ids, resolution, include_annotations)

        result: list[dict[str, Any]] = []
        for start in range(0, len(image_ids), self.BATCH_CHUNK_SIZE):
            chunk = image_ids[start : start + self.BATCH_CHUNK_SIZE]
            result.extend(self._fetch_metadata_chunk(session, chunk, resolution, include_annotations))
        return result

    def _fetch_metadata_chunk(
        self,
        session: Session,
        image_ids: list[int],
        resolution: int,
        include_annotations: bool = True,
    ) -> list[dict[str, Any]]:
        """``_fetch_filtered_metadata`` の 1 チャンク分を取得する (resolution で分岐)。

        ``image_ids`` は呼び出し側で ``BATCH_CHUNK_SIZE`` 以下に分割済み。

        Args:
            session: SQLAlchemyセッション。
            image_ids: 画像IDリスト (BATCH_CHUNK_SIZE 以下)。
            resolution: 対象解像度(0はオリジナル)。
            include_annotations: アノテーションを含めるか。

        Returns:
            メタデータ辞書のリスト。
        """
        if resolution == 0:
            return self._fetch_original_image_metadata(
                session, image_ids, include_annotations=include_annotations
            )
        return self._fetch_processed_image_metadata(
            session, image_ids, resolution, include_annotations=include_annotations
        )

    def _apply_processed_resolution_filter(
        self,
        query: Select[Any],
        resolution: int,
    ) -> Select[Any]:
        """処理済み画像の解像度候補が存在する画像だけに絞り込む。"""
        if resolution == 0:
            return query

        target_area = resolution * resolution
        exact_long_side = or_(
            and_(ProcessedImage.width >= ProcessedImage.height, ProcessedImage.width == resolution),
            and_(ProcessedImage.height > ProcessedImage.width, ProcessedImage.height == resolution),
        )
        within_area_tolerance = (
            func.abs(target_area - (ProcessedImage.width * ProcessedImage.height)) <= target_area * 0.2
        )

        return query.where(
            exists().where(
                ProcessedImage.image_id == Image.id,
                or_(exact_long_side, within_area_tolerance),
            )
        )

    def _apply_project_filter(
        self,
        query: Select[Any],
        project_name: str | None,
        project_id: int | None,
    ) -> Select[Any]:
        """プロジェクトフィルタを適用する。

        Args:
            query: 適用対象の SQLAlchemy Select クエリ。
            project_name: フィルタ対象プロジェクト名。
            project_id: フィルタ対象プロジェクトID（project_name より優先）。

        Returns:
            フィルタ適用済みクエリ。
        """
        if project_id is not None:
            query = query.where(Image.project_id == project_id)
            logger.debug(f"Project filter applied: project_id={project_id}")
        elif project_name is not None:
            project_id_subq = select(Project.id).where(Project.name == project_name).scalar_subquery()
            query = query.where(Image.project_id == project_id_subq)
            logger.debug(f"Project filter applied: project_name='{project_name}'")
        return query

    # --- Main Filter Method ---

    def _build_image_filter_query(
        self,
        session: Session,
        tags: list[str] | None,
        excluded_tags: list[str] | None,
        caption: list[str] | None,
        use_and: bool,
        start_date: str | None,
        end_date: str | None,
        include_untagged: bool,
        include_nsfw: bool,
        include_unrated: bool,
        only_unrated: bool,
        missing_model_litellm_id: str | None,
        manual_rating_filter: str | list[str] | None,
        ai_rating_filter: str | list[str] | None,
        manual_edit_filter: bool | None,
        project_name: str | None = None,
        project_id: int | None = None,
        reviewed_at_filter: str | None = None,
        error_state_filter: str | None = None,
        model_filter: list[str] | None = None,
        rating_combine: str = "and",
        keyword_groups: list[KeywordSearchGroup] | None = None,
        end_date_exclusive: str | None = None,
    ) -> Select[Any]:
        """画像フィルタ条件を適用したクエリを構築する。

        Args:
            session: SQLAlchemyセッション。
            tags: 検索タグリスト。
            excluded_tags: 除外検索タグリスト。
            caption: 検索キャプションキーワードのリスト (全語を対象、#1093)。
            use_and: 複数タグのAND/OR指定。
            start_date: 検索開始日時(ISO 8601)。
            end_date: 検索終了日時(ISO 8601、含む)。
            end_date_exclusive: 検索終了日時(ISO 8601、含まない)。暦日フィルタ用。
            include_untagged: タグなし画像のみ対象とするか。
            include_nsfw: NSFWコンテンツを含むか。
            include_unrated: 未評価画像を含むか。
            only_unrated: 未評価画像のみを対象とするか。
            missing_model_litellm_id: 指定モデルの annotation が無い画像のみを対象とするか。
            manual_rating_filter: 手動レーティングフィルタ。
            ai_rating_filter: AI評価フィルタ。
            manual_edit_filter: 手動編集フラグフィルタ。
            project_name: プロジェクト名フィルタ（Phase C完了後に有効化）。
            project_id: プロジェクトIDフィルタ（Phase C完了後に有効化）。
            reviewed_at_filter: レビュー状態フィルタ。"unreviewed" | "reviewed" | None=全て。
            error_state_filter: エラー状態フィルタ。"has_error" | "no_error" | None=全て。
            model_filter: モデルフィルタ。litellm_model_id のリスト。None=全モデル。
            rating_combine: manual / AI レーティングフィルタの組合せ方 ("and" | "or")。
                両方指定時のみ意味を持つ (Issue #811)。

        Returns:
            フィルタ適用済みのSelectクエリ。

        """
        query = select(Image.id)

        start_dt = self._parse_datetime_str(start_date)
        end_dt = self._parse_datetime_str(end_date)
        end_exclusive_dt = self._parse_datetime_str(end_date_exclusive)
        query = self._apply_date_filter(query, start_dt, end_dt, end_exclusive_dt)

        has_tag_terms = bool(tags) or (
            keyword_groups is not None and any(group.tag_terms for group in keyword_groups)
        )
        if include_untagged and has_tag_terms:
            logger.warning(
                "タグ検索語と include_untagged が同時に指定されたため、タグ検索語は無視されます "
                "(キャプション検索は適用)。"
            )

        query = self._apply_search_term_filters(
            query, tags, caption, excluded_tags, use_and, include_untagged, keyword_groups
        )

        # Rating Filters (Issue #604 / #811):
        # - 既定 (rating_combine="and"): manual / AI を独立に AND 適用する。
        #   manual_rating_filter=None のとき _apply_manual_filters は manual_edit_filter
        #   のみ適用するため、無条件呼び出しで全組み合わせを網羅できる。
        # - rating_combine="or" かつ manual / AI 両方指定時: 2 条件を OR で合成する。
        #   manual_edit_filter は rating とは独立して常に AND 適用する。
        manual_values = self._normalize_rating_filter(manual_rating_filter)
        ai_values = self._normalize_rating_filter(ai_rating_filter)
        if rating_combine == "or" and manual_values and ai_values:
            manual_cond = self._build_manual_rating_condition(manual_rating_filter, session)
            ai_cond = self._build_ai_rating_condition(ai_rating_filter)
            if manual_cond is not None and ai_cond is not None:
                query = query.where(or_(manual_cond, ai_cond))
                logger.debug("Rating filters combined with OR (manual OR AI)")
            query = self._apply_manual_edit_filter(query, manual_edit_filter)
        else:
            query = self._apply_manual_filters(query, manual_rating_filter, manual_edit_filter, session)
            if ai_values:
                logger.debug("Applying AI rating filter")
                query = self._apply_ai_rating_filter(query, ai_rating_filter)

        # Unrated Filter
        query = self._apply_unrated_filter(query, include_unrated, only_unrated)

        # Missing Model Filter
        query = self._apply_missing_model_filter(query, missing_model_litellm_id)

        # NSFW Filter
        # 選択された manual / AI レーティングのいずれかが NSFW (r/x/xxx) を含む場合、
        # NSFW 除外を無効化する (ユーザーが明示的に NSFW を選んでいるため)。
        apply_nsfw_exclusion = not include_nsfw and not (
            self._rating_filter_has_nsfw(manual_rating_filter)
            or self._rating_filter_has_nsfw(ai_rating_filter)
        )
        if apply_nsfw_exclusion:
            query = self._apply_nsfw_filter(query, include_nsfw=False, session=session)
        elif include_nsfw:
            query = self._apply_nsfw_filter(query, include_nsfw=True, session=session)

        # Score Filter は SQL では適用しない。詳細パネル表示と同じ集約スコアで
        # 絞り込むため、呼び出し側が解像度フィルタ適用後に
        # _apply_display_score_filter() で Python post-filter する (Issue #1026)。

        # Project Filter (Phase C完了後に有効化)
        query = self._apply_project_filter(query, project_name, project_id)

        # Phase 4: Search サイドバー強化 facets
        query = self._apply_reviewed_at_filter(query, reviewed_at_filter)
        query = self._apply_error_state_filter(query, error_state_filter)
        query = self._apply_model_filter(query, model_filter)

        return query.distinct()

    def _fetch_images_by_exact_ids(
        self, image_ids: list[int], resolution: int, offset: int = 0, limit: int | None = None
    ) -> tuple[list[dict[str, Any]], int]:
        """明示的な image_id リストをそのまま取得する exact-set selector (ADR 0055)。

        他のフィルタ次元 (tags / caption / include_nsfw / rating / score 等) を一切
        適用せず、DB に存在する指定 ID の metadata を返す。GUI がステージング集合を
        criteria 経由でエクスポートする際に、明示選択した NSFW 画像等がフィルタで
        黙って落ちるのを防ぐ。`offset` / `limit` は通常パスと同じくページングに用いる
        (総件数はページング前の存在件数を返す, Codex #623)。

        Args:
            image_ids: 取得対象の画像 ID リスト。
            resolution: metadata 取得時の解像度 (0 はオリジナル)。
            offset: ページング開始位置。
            limit: 取得件数上限。None は無制限。

        Returns:
            (metadata リスト, 総件数)。総件数は DB に存在する指定 ID 数 (ページング前)。
            DB に存在しない ID は除外される。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。
        """
        # 呼び出し元の順序 (ステージング順など) を保持して dedup する (Codex #623)
        requested = list(dict.fromkeys(i for i in image_ids if i is not None))
        if not requested:
            return [], 0
        # exact-set はエクスポート集合 (ステージング由来) であり EXACT_SET_MAX_IDS で有界。
        # 上限超は曖昧な SQLite 例外ではなく契約違反として早期に弾く (ADR 0056)。
        if len(requested) > self.EXACT_SET_MAX_IDS:
            raise ValueError(
                f"image_ids exact-set は {self.EXACT_SET_MAX_IDS}件まで "
                f"(指定 {len(requested)}件)。ステージング上限と同値 (ADR 0056)。"
            )
        with self.session_factory() as session:
            try:
                # EXACT_SET_MAX_IDS (< BATCH_CHUNK_SIZE) で有界なため単一 IN で bind 安全 (ADR 0056)
                existing: set[int] = set(
                    session.execute(select(Image.id).where(Image.id.in_(requested))).scalars().all()
                )
                # 入力順を保持したまま存在する ID に絞る
                existing_ids = [i for i in requested if i in existing]

                # 解像度フィルタはページングより前に適用する。_fetch_filtered_metadata は
                # 指定解像度の処理済み版を持たない ID を落とすため、先に metadata を取得して
                # 解像度で絞り、入力順で並べ直してからページングする (Codex #623)。
                meta_by_id = {
                    m["id"]: m for m in self._fetch_filtered_metadata(session, existing_ids, resolution)
                }
                ordered = [meta_by_id[i] for i in existing_ids if i in meta_by_id]
                total_count = len(ordered)
                paged = ordered[offset:]
                if limit is not None:
                    paged = paged[:limit]
                logger.info(
                    f"image_ids exact-set: 指定 {len(requested)}件 → 存在 {len(existing_ids)}件 "
                    f"→ 解像度{resolution}該当 {total_count}件 → 取得 {len(paged)}件 (ADR 0055)"
                )
                return paged, total_count
            except SQLAlchemyError as e:
                logger.opt(exception=True).error(f"image_ids exact-set 取得エラー: {e}")
                raise

    def _apply_image_metadata_filter(
        self, query: Select[Any], criteria: ImageFilterCriteria
    ) -> Select[Any]:
        """オリジナル画像メタデータ条件 (width/height/filename/format) を適用する (Issue #1216)。

        ``Image`` テーブルの基本カラムに対する単純な範囲/パターン/完全一致条件。
        解像度タグ監査等で image DB を直読せず CLI 検索で不適合画像を抽出するために使う。
        いずれも None は無指定 (フィルタなし)。filename / format は大小無視で照合する。

        Args:
            query: ``select(Image.id)`` ベースのクエリ。
            criteria: フィルタ条件。

        Returns:
            メタデータ条件を AND 追加したクエリ。
        """
        query = self._apply_min_side_filter(query, criteria)
        query = self._apply_dataset_filter(query, criteria)
        if criteria.width_min is not None:
            query = query.where(Image.width >= criteria.width_min)
        if criteria.width_max is not None:
            query = query.where(Image.width <= criteria.width_max)
        if criteria.height_min is not None:
            query = query.where(Image.height >= criteria.height_min)
        if criteria.height_max is not None:
            query = query.where(Image.height <= criteria.height_max)
        if criteria.filename_pattern:
            # COLLATE NOCASE で大小無視。呼び出し元が '%'/'_' ワイルドカードを含められる。
            query = query.where(Image.filename.ilike(criteria.filename_pattern))
        if criteria.format_name:
            query = query.where(func.lower(Image.format) == criteria.format_name.strip().lower())
        if criteria.phash is not None and criteria.phash.strip():
            normalized_phash = self._normalize_phash_filter(criteria.phash)
            if len(normalized_phash) < 16:
                escaped = normalized_phash.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                query = query.where(Image.phash.ilike(f"{escaped}%", escape="\\"))
            else:
                query = query.where(func.lower(Image.phash) == normalized_phash)
        if criteria.phash_prefix is not None and criteria.phash_prefix.strip():
            normalized_prefix = self._normalize_phash_filter(criteria.phash_prefix)
            escaped = normalized_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            query = query.where(Image.phash.ilike(f"{escaped}%", escape="\\"))
        return self._apply_generation_metadata_filter(query, criteria)

    @staticmethod
    def _apply_min_side_filter(query: Select[Any], criteria: ImageFilterCriteria) -> Select[Any]:
        """元画像の最低解像度 (短辺 / 長辺 N px 以上) を適用する (Issue #1681)。

        短辺 N 以上は「幅と高さの両方が N 以上」、長辺 N 以上は「幅と高さのどちらかが N 以上」と
        同値なので、``Image.width`` / ``Image.height`` の比較だけで表せる。

        Args:
            query: ``select(Image.id)`` ベースのクエリ。
            criteria: フィルタ条件。

        Returns:
            条件を AND 追加したクエリ。
        """
        if criteria.min_short_side is not None:
            query = query.where(
                Image.width >= criteria.min_short_side, Image.height >= criteria.min_short_side
            )
        if criteria.min_long_side is not None:
            query = query.where(
                or_(Image.width >= criteria.min_long_side, Image.height >= criteria.min_long_side)
            )
        return query

    @staticmethod
    def _apply_dataset_filter(query: Select[Any], criteria: ImageFilterCriteria) -> Select[Any]:
        """取り込んだデータセット / 版に含まれる画像に絞る (Issue #1681)。

        版の所属は ``dataset_folder_images`` → ``dataset_folders`` → ``dataset_versions`` で辿る。
        作業中の版 (``is_working=True``) は対象にしない。版名の指定はデータセット名と組で使う。

        Args:
            query: ``select(Image.id)`` ベースのクエリ。
            criteria: フィルタ条件。

        Returns:
            条件を AND 追加したクエリ。データセット名が未指定ならそのまま返す。
        """
        if not criteria.dataset_name:
            return query
        membership = (
            select(DatasetFolderImage.id)
            .join(DatasetFolder, DatasetFolder.id == DatasetFolderImage.folder_id)
            .join(DatasetVersion, DatasetVersion.id == DatasetFolder.version_id)
            .join(Dataset, Dataset.id == DatasetVersion.dataset_id)
            .where(
                DatasetFolderImage.image_id == Image.id,
                Dataset.name == criteria.dataset_name,
                DatasetVersion.is_working.is_(False),
            )
        )
        if criteria.dataset_version_name:
            membership = membership.where(DatasetVersion.name == criteria.dataset_version_name)
        return query.where(membership.exists())

    @staticmethod
    def _normalize_phash_filter(value: str) -> str:
        """pHash フィルタ入力を正規化する (空白除去・小文字化・先頭 'pH:' 除去)。"""
        raw = value.strip().lower()
        if raw.startswith("ph:"):
            raw = raw[3:].strip()
        return raw

    @staticmethod
    def _escape_like_substring(value: str) -> str:
        """LIKE 部分一致パターン用にワイルドカード文字をエスケープする。"""
        escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"

    def _apply_generation_metadata_filter(
        self, query: Select[Any], criteria: ImageFilterCriteria
    ) -> Select[Any]:
        """生成メタデータ条件 (status/tool/model/lora/prompt) を適用する (Issue #1483)。

        Args:
            query: ``select(Image.id)`` ベースのクエリ。
            criteria: フィルタ条件。

        Returns:
            生成メタデータ条件を AND 追加したクエリ。
        """
        if criteria.generation_status is not None and criteria.generation_status.strip():
            status_val = criteria.generation_status.strip().lower()
            if status_val in ("none", "no_metadata"):
                no_row = ~exists().where(GenerationMetadata.image_id == Image.id)
                none_row = exists().where(
                    and_(
                        GenerationMetadata.image_id == Image.id,
                        func.lower(GenerationMetadata.status).in_(("none", "no_metadata")),
                    )
                )
                query = query.where(or_(no_row, none_row))
            else:
                query = query.where(
                    exists().where(
                        and_(
                            GenerationMetadata.image_id == Image.id,
                            func.lower(GenerationMetadata.status) == status_val,
                        )
                    )
                )

        if criteria.generation_tool is not None and criteria.generation_tool.strip():
            tool_val = criteria.generation_tool.strip().lower()
            tool_cond: Any
            if tool_val in ("a1111", "sd_webui"):
                tool_cond = func.lower(GenerationMetadata.tool).in_(("a1111", "sd_webui"))
            elif tool_val == "unknown":
                tool_cond = or_(
                    func.lower(GenerationMetadata.tool) == "unknown",
                    and_(
                        GenerationMetadata.tool.is_(None),
                        func.lower(GenerationMetadata.status).not_in(("none", "no_metadata")),
                    ),
                )
            else:
                tool_cond = func.lower(GenerationMetadata.tool) == tool_val
            query = query.where(
                exists().where(
                    and_(
                        GenerationMetadata.image_id == Image.id,
                        tool_cond,
                    )
                )
            )

        if criteria.generation_model is not None and criteria.generation_model.strip():
            pattern = self._escape_like_substring(criteria.generation_model.strip())
            query = query.where(
                exists().where(
                    and_(
                        GenerationMetadata.image_id == Image.id,
                        GenerationMetadata.model_name.ilike(pattern, escape="\\"),
                    )
                )
            )

        if criteria.generation_lora is not None and criteria.generation_lora.strip():
            pattern = self._escape_like_substring(criteria.generation_lora.strip())
            query = query.where(
                exists().where(
                    and_(
                        GenerationMetadata.image_id == Image.id,
                        GenerationMetadata.loras_json.is_not(None),
                        text(
                            "json_valid(generation_metadata.loras_json) AND EXISTS ("
                            "SELECT 1 FROM json_each(generation_metadata.loras_json) AS j "
                            "WHERE COALESCE("
                            "CASE WHEN json_type(j.value) = 'object' "
                            "THEN json_extract(j.value, '$.name') "
                            "ELSE CAST(j.value AS TEXT) END, ''"
                            ") LIKE :gen_lora_pattern ESCAPE '\\'"
                            ")"
                        ).bindparams(gen_lora_pattern=pattern),
                    )
                )
            )

        if criteria.generation_prompt is not None and criteria.generation_prompt.strip():
            pattern = self._escape_like_substring(criteria.generation_prompt.strip())
            query = query.where(
                exists().where(
                    and_(
                        GenerationMetadata.image_id == Image.id,
                        or_(
                            GenerationMetadata.positive_prompt.ilike(pattern, escape="\\"),
                            GenerationMetadata.negative_prompt.ilike(pattern, escape="\\"),
                        ),
                    )
                )
            )

        return query

    def _build_filtered_id_query(self, session: Session, criteria: ImageFilterCriteria) -> Select[Any]:
        """Share the existing non-score filter construction across ID and metadata searches."""
        query = self._build_image_filter_query(
            session=session,
            tags=criteria.tags,
            excluded_tags=criteria.excluded_tags,
            caption=criteria.caption,
            use_and=criteria.use_and,
            start_date=criteria.start_date,
            end_date=criteria.end_date,
            end_date_exclusive=criteria.end_date_exclusive,
            include_untagged=criteria.include_untagged,
            include_nsfw=criteria.include_nsfw,
            include_unrated=criteria.include_unrated,
            only_unrated=criteria.only_unrated,
            missing_model_litellm_id=criteria.missing_model_litellm_id,
            manual_rating_filter=criteria.manual_rating_filter,
            ai_rating_filter=criteria.ai_rating_filter,
            manual_edit_filter=criteria.manual_edit_filter,
            project_name=criteria.project_name,
            project_id=criteria.project_id,
            reviewed_at_filter=criteria.reviewed_at_filter,
            error_state_filter=criteria.error_state_filter,
            model_filter=criteria.model_filter,
            rating_combine=criteria.rating_combine,
            keyword_groups=criteria.keyword_groups,
        )
        query = self._apply_image_metadata_filter(query, criteria)
        query = self._apply_processed_resolution_filter(query, criteria.resolution)
        return query

    @contextmanager
    def image_id_pages(
        self, criteria: ImageFilterCriteria, *, page_size: int = 500, max_ids: int = 100_000
    ) -> Iterator[tuple[int, Iterator[list[int]]]]:
        """Count once and stream IDs without materializing image/annotation output.

        Bulk emit ignores criteria offset/limit, as its existing CLI contract does.
        A single SELECT cursor serves ordinary pages; total is sampled just before
        opening that cursor. Concurrent writes between those statements may change
        the emitted count. No database-wide snapshot or persistent cache is promised.
        Exact sets preserve input order and bypass other filters. Score filtering
        retains the existing O(candidate IDs) post-filter, executed once per operation.
        """
        if not 1 <= page_size <= 500 or not 0 <= max_ids <= 100_000:
            raise ValueError("ID pages require page_size 1..500 and max_ids 0..100000")
        with self.session_factory() as session:
            ordered_ids: list[int] | None = None
            if criteria.image_ids is not None:
                requested = list(dict.fromkeys(criteria.image_ids))
                if len(requested) > self.EXACT_SET_MAX_IDS:
                    raise ValueError(f"image_ids exact-set is limited to {self.EXACT_SET_MAX_IDS}")
                query = self._apply_processed_resolution_filter(
                    select(Image.id).where(Image.id.in_(requested)), criteria.resolution
                )
                existing = set(session.execute(query).scalars())
                ordered_ids = [image_id for image_id in requested if image_id in existing]
            else:
                query = self._build_filtered_id_query(session, criteria)
                scored = self._resolve_score_filtered_ids(
                    session, query, criteria.score_min, criteria.score_max
                )
                if scored is not None:
                    ordered_ids = self._page_score_filtered_ids(
                        session, scored, criteria.sort_field, criteria.sort_direction, 0, None
                    )
            if ordered_ids is not None:
                total = len(ordered_ids)
                yield (
                    total,
                    (
                        ordered_ids[start : min(start + page_size, max_ids)]
                        for start in range(0, min(total, max_ids), page_size)
                    ),
                )
                return

            total = session.execute(select(func.count()).select_from(query.subquery())).scalar_one()
            sort_column = Image.filename if criteria.sort_field == "file_path" else Image.id
            ordering = sort_column.desc() if criteria.sort_direction == "desc" else sort_column.asc()
            result = session.execute(query.order_by(ordering).limit(max_ids)).scalars().yield_per(page_size)
            try:
                yield total, (list(partition) for partition in result.partitions(page_size))
            finally:
                result.close()

    def get_images_by_filter(
        self,
        criteria: ImageFilterCriteria | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """指定された条件に基づいて画像をフィルタリングし、メタデータと件数を返す。

        Args:
            criteria: ImageFilterCriteria形式のフィルター条件。None の場合は
                デフォルト条件 (全件) として扱う。

        Returns:
            条件にマッチした画像メタデータのリストとその総数。
        """
        filter_criteria = criteria or ImageFilterCriteria()

        # 型安全性チェック: resolution が文字列の場合は int に変換
        if isinstance(filter_criteria.resolution, str):
            try:
                filter_criteria.resolution = int(filter_criteria.resolution)
                logger.warning(
                    f"解像度パラメータが文字列として渡されました: '{filter_criteria.resolution}' -> "
                    f"{filter_criteria.resolution}",
                )
            except ValueError:
                logger.error(f"解像度パラメータの変換に失敗しました: '{filter_criteria.resolution}'")
                return [], 0

        # ADR 0055: image_ids 指定時は exact-set selector として他フィルタを bypass する。
        if filter_criteria.image_ids is not None:
            return self._fetch_images_by_exact_ids(
                filter_criteria.image_ids,
                filter_criteria.resolution,
                offset=filter_criteria.offset,
                limit=filter_criteria.limit,
            )

        with self.session_factory() as session:
            try:
                query = self._build_filtered_id_query(session, filter_criteria)

                # Score Filter は表示側と同じ集約スコアで Python post-filter する (Issue #1026)。
                # count / ページングは Python で完結させ、単一 SQL への巨大 IN を避ける
                # (Codex PR #1043 P2 対応)。
                score_filtered_ids = self._resolve_score_filtered_ids(
                    session, query, filter_criteria.score_min, filter_criteria.score_max
                )
                if score_filtered_ids is not None:
                    return self._fetch_scored_metadata_page(session, score_filtered_ids, filter_criteria)

                count_query = select(func.count()).select_from(query.subquery())
                total_count = session.execute(count_query).scalar_one()
                if total_count == 0:
                    logger.info("指定された条件に一致する画像が見つかりませんでした。")
                    return [], 0

                # sort_field / sort_direction に従って ORDER BY を動的に決定
                _sort_col = Image.filename if filter_criteria.sort_field == "file_path" else Image.id
                if filter_criteria.sort_direction == "desc":
                    paged_query = query.order_by(_sort_col.desc())
                else:
                    paged_query = query.order_by(_sort_col.asc())
                if filter_criteria.offset:
                    paged_query = paged_query.offset(filter_criteria.offset)
                if filter_criteria.limit is not None:
                    paged_query = paged_query.limit(filter_criteria.limit)

                filtered_image_ids = list(session.execute(paged_query).scalars().all())
                logger.debug(f"フィルタリングで {len(filtered_image_ids)} 件の候補画像IDを取得しました。")

                final_metadata_list = self._fetch_filtered_metadata(
                    session,
                    filtered_image_ids,
                    filter_criteria.resolution,
                    include_annotations=filter_criteria.include_annotations,
                )
                list_count = len(final_metadata_list)
                logger.info(f"最終的な検索結果: {list_count} 件 / 総件数: {total_count} 件")

                return final_metadata_list, total_count

            except SQLAlchemyError as e:
                logger.opt(exception=True).error(f"画像フィルタリング検索中にエラーが発生しました: {e}")
                raise

    def get_images_count_only(
        self,
        criteria: ImageFilterCriteria | None = None,
    ) -> int:
        """指定された条件に基づいて画像件数のみを取得する。

        フィルター式は ``get_images_by_filter`` と同一ロジックを使用し、
        メタデータ取得を行わない軽量な件数集計を実行する。

        Args:
            criteria: ImageFilterCriteria形式のフィルター条件。None の場合は
                デフォルト条件 (全件) として扱う。

        Returns:
            条件に一致した画像件数。

        """
        filter_criteria = criteria or ImageFilterCriteria()

        # ADR 0055: image_ids 指定時は exact-set として他フィルタを bypass する。
        # get_images_by_filter と総件数を一致させるため同一 helper の総件数を返す
        # (resolution 指定時は解像度該当のみ数える, Codex #623)。
        if filter_criteria.image_ids is not None:
            _, total_count = self._fetch_images_by_exact_ids(
                filter_criteria.image_ids, filter_criteria.resolution
            )
            return total_count

        with self.session_factory() as session:
            try:
                filtered_query = self._build_filtered_id_query(session, filter_criteria)
                # get_images_by_filter と同一の集約スコア絞り込みを通し件数を一致させる (Issue #1026)。
                # スコア指定時は Python 側で len() 集計し、巨大 IN の count クエリを避ける
                # (Codex PR #1043 P2 対応)。
                score_filtered_ids = self._resolve_score_filtered_ids(
                    session, filtered_query, filter_criteria.score_min, filter_criteria.score_max
                )
                if score_filtered_ids is not None:
                    count = len(score_filtered_ids)
                    logger.debug(f"フィルター件数のみ取得 (集約スコア): {count} 件")
                    return count

                count_query = select(func.count()).select_from(filtered_query.subquery())
                count = session.execute(count_query).scalar_one()
                logger.debug(f"フィルター件数のみ取得: {count} 件")
                return count

            except SQLAlchemyError as e:
                logger.opt(exception=True).error(f"画像件数取得中にエラーが発生しました: {e}")
                raise

    def get_image_list_page(
        self,
        criteria: ImageFilterCriteria | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """画像一覧用の軽量 projection と総件数を取得する。

        ``images list --fetch`` 用に ``image_id`` と ``file_path`` だけを返す。
        フィルタ、stable ``Image.id`` 昇順、``limit``/``offset`` は DB クエリへ
        pushdown し、タグ・キャプション等の重い annotation metadata は読み込まない。

        Args:
            criteria: ImageFilterCriteria形式のフィルター条件。None の場合は
                デフォルト条件 (全件) として扱う。

        Returns:
            (一覧行, フィルタ総件数)。一覧行は ``image_id`` / ``file_path`` のみ。
        """
        filter_criteria = criteria or ImageFilterCriteria()

        with self.session_factory() as session:
            try:
                filtered_query = self._build_image_filter_query(
                    session=session,
                    tags=filter_criteria.tags,
                    excluded_tags=filter_criteria.excluded_tags,
                    caption=filter_criteria.caption,
                    use_and=filter_criteria.use_and,
                    start_date=filter_criteria.start_date,
                    end_date=filter_criteria.end_date,
                    end_date_exclusive=filter_criteria.end_date_exclusive,
                    include_untagged=filter_criteria.include_untagged,
                    include_nsfw=filter_criteria.include_nsfw,
                    include_unrated=filter_criteria.include_unrated,
                    only_unrated=filter_criteria.only_unrated,
                    missing_model_litellm_id=filter_criteria.missing_model_litellm_id,
                    manual_rating_filter=filter_criteria.manual_rating_filter,
                    ai_rating_filter=filter_criteria.ai_rating_filter,
                    manual_edit_filter=filter_criteria.manual_edit_filter,
                    project_name=filter_criteria.project_name,
                    project_id=filter_criteria.project_id,
                    reviewed_at_filter=filter_criteria.reviewed_at_filter,
                    error_state_filter=filter_criteria.error_state_filter,
                    model_filter=filter_criteria.model_filter,
                    rating_combine=filter_criteria.rating_combine,
                    keyword_groups=filter_criteria.keyword_groups,
                )
                filtered_query = self._apply_image_metadata_filter(filtered_query, filter_criteria)
                filtered_query = self._apply_processed_resolution_filter(
                    filtered_query, filter_criteria.resolution
                )

                # Score Filter は表示側と同じ集約スコアで Python post-filter する (Issue #1026)。
                # count / ページングを Python 完結させ、巨大 IN の count クエリを避ける
                # (Codex PR #1043 P2 対応)。ページ id 取得の IN は limit で有界。
                score_filtered_ids = self._resolve_score_filtered_ids(
                    session, filtered_query, filter_criteria.score_min, filter_criteria.score_max
                )
                if score_filtered_ids is not None:
                    total_count = len(score_filtered_ids)
                    if total_count == 0:
                        return [], 0
                    # get_image_list_page は Image.id 昇順で並べる (_resolve_score_filtered_ids
                    # は既に昇順)。offset/limit をスライスで適用する。
                    start_at = filter_criteria.offset or 0
                    if filter_criteria.limit is not None:
                        image_ids = score_filtered_ids[start_at : start_at + filter_criteria.limit]
                    else:
                        image_ids = score_filtered_ids[start_at:]
                else:
                    count_query = select(func.count()).select_from(filtered_query.subquery())
                    total_count = session.execute(count_query).scalar_one()
                    if total_count == 0:
                        return [], 0

                    ids_subquery = filtered_query.order_by(Image.id)
                    if filter_criteria.offset:
                        ids_subquery = ids_subquery.offset(filter_criteria.offset)
                    if filter_criteria.limit is not None:
                        ids_subquery = ids_subquery.limit(filter_criteria.limit)

                    image_ids = list(session.execute(ids_subquery).scalars().all())
                if not image_ids:
                    return [], total_count

                rows = session.execute(
                    select(Image.id, Image.stored_image_path, Image.filename)
                    .where(Image.id.in_(image_ids))
                    .order_by(Image.id)
                ).all()
                page = [
                    {
                        "image_id": row.id,
                        "file_path": str(row.stored_image_path or row.filename or ""),
                    }
                    for row in rows
                ]
                return page, total_count

            except SQLAlchemyError as e:
                logger.opt(exception=True).error(f"画像一覧ページ取得中にエラーが発生しました: {e}")
                raise

    # --- Count ---

    def get_total_image_count(self) -> int:
        """データベース内のオリジナル画像の総数を取得します。"""
        with self.session_factory() as session:
            try:
                stmt = select(func.count(Image.id))
                count = session.execute(stmt).scalar_one()
                return count
            except SQLAlchemyError as e:
                logger.opt(exception=True).error(f"総画像数の取得中にエラーが発生しました: {e}")
                raise  # または、目的のエラー処理に応じて0を返します

    # --- By IDs (alternative entry, used by error workflow) ---

    def get_candidate_image_ids(
        self, image_ids: list[int], criteria: ImageFilterCriteria | None = None
    ) -> list[int]:
        """Select only supplied IDs, optionally intersecting filters; max500 per query.

        Unlike the legacy exact-set selector, criteria are applied as an intersection.
        No image metadata/annotations are loaded. Pagination is applied by the caller
        after combining eligible IDs in deterministic ID order.
        """
        if len(image_ids) > 500:
            raise ValueError("Candidate selection accepts at most500 image IDs per call")
        if not image_ids:
            return []
        with self.session_factory() as session:
            if criteria is None:
                return list(session.execute(select(Image.id).where(Image.id.in_(image_ids))).scalars())
            query = self._build_image_filter_query(
                session=session,
                tags=criteria.tags,
                excluded_tags=criteria.excluded_tags,
                caption=criteria.caption,
                use_and=criteria.use_and,
                start_date=criteria.start_date,
                end_date=criteria.end_date,
                end_date_exclusive=criteria.end_date_exclusive,
                include_untagged=criteria.include_untagged,
                include_nsfw=criteria.include_nsfw,
                include_unrated=criteria.include_unrated,
                only_unrated=criteria.only_unrated,
                missing_model_litellm_id=criteria.missing_model_litellm_id,
                manual_rating_filter=criteria.manual_rating_filter,
                ai_rating_filter=criteria.ai_rating_filter,
                manual_edit_filter=criteria.manual_edit_filter,
                project_name=criteria.project_name,
                project_id=criteria.project_id,
                reviewed_at_filter=criteria.reviewed_at_filter,
                error_state_filter=criteria.error_state_filter,
                model_filter=criteria.model_filter,
                rating_combine=criteria.rating_combine,
                keyword_groups=criteria.keyword_groups,
            )
            query = self._apply_image_metadata_filter(query, criteria)
            query = self._apply_processed_resolution_filter(query, criteria.resolution)
            query = query.where(Image.id.in_(image_ids))
            scored = self._resolve_score_filtered_ids(
                session, query, criteria.score_min, criteria.score_max
            )
            if scored is not None:
                return sorted(scored)
            return list(session.execute(query.order_by(Image.id)).scalars())

    def get_images_by_ids(self, image_ids: list[int]) -> list[dict[str, Any]]:
        """画像IDリストから画像メタデータを取得

        Args:
            image_ids: 画像IDリスト

        Returns:
            list[dict]: 画像メタデータリスト（既存フォーマット互換）

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合

        """
        if not image_ids:
            return []

        with self.session_factory() as session:
            try:
                # error workflow の未解決エラー全件など大量 ID で呼ばれ得る。exact-set (有界 500)
                # と異なり error 復旧集合は非有界なので、reject せず BATCH_CHUNK_SIZE で分割して
                # bind 上限超を回避する (ADR 0056 改訂 / Codex #625)。
                metadata_list = []
                for i in range(0, len(image_ids), self.BATCH_CHUNK_SIZE):
                    chunk = image_ids[i : i + self.BATCH_CHUNK_SIZE]
                    # アノテーション情報を含めて取得
                    stmt = (
                        select(Image)
                        .where(Image.id.in_(chunk))
                        .options(
                            joinedload(Image.tags).joinedload(Tag.model),
                            joinedload(Image.captions).joinedload(Caption.model),
                            joinedload(Image.scores).joinedload(Score.model),
                            joinedload(Image.ratings).joinedload(Rating.model),
                        )
                    )
                    images = session.execute(stmt).unique().scalars().all()

                    # 既存の get_images_by_filter と同じフォーマットで返す
                    for img in images:
                        metadata = {c.name: getattr(img, c.name) for c in img.__table__.columns}
                        # アノテーション情報を追加
                        metadata.update(self._format_annotations_for_metadata(img))
                        metadata_list.append(metadata)

                logger.debug(f"画像メタデータを取得: {len(metadata_list)}件")
                return metadata_list
            except SQLAlchemyError as e:
                logger.opt(exception=True).error(f"画像メタデータの取得中にエラーが発生しました: {e}")
                raise

    # --- File Path Resolution ---

    def get_image_id_by_filepath(self, filepath: str) -> int | None:
        """ファイルパスから画像IDを取得

        Args:
            filepath: 画像ファイルの絶対パスまたは相対パス

        Returns:
            int | None: 画像ID（見つからない場合は None）

        """
        with self.session_factory() as session:
            try:
                from ..db_core import resolve_stored_path

                input_path = Path(filepath).resolve()
                filename = input_path.name

                # filenameで候補を検索
                stmt = select(Image).where(Image.filename == filename)
                results = session.execute(stmt).scalars().all()

                # 候補が見つかった場合、stored_image_pathを正規化して比較
                for image in results:
                    resolved_stored_path = resolve_stored_path(image.stored_image_path)
                    if resolved_stored_path.resolve() == input_path:
                        return image.id

                return None

            except Exception as e:
                logger.error(f"ファイルパスからの画像ID取得エラー: {filepath}, {e}")
                return None

    @staticmethod
    def _normalize_input_paths(filepaths: list[str]) -> tuple[dict[str, Path], set[str]]:
        """入力 path リストを resolve した dict と filename set に変換する helper。

        Args:
            filepaths: 解決対象の path リスト。

        Returns:
            (input_path -> resolved Path の dict, filename set)。
            resolve できなかった path は元 Path object のまま dict に入れ、
            filename set には含めない (DB 検索対象から除外)。
        """
        path_resolved: dict[str, Path] = {}
        filenames: set[str] = set()
        for raw in filepaths:
            try:
                resolved = Path(raw).resolve()
            except (OSError, RuntimeError, ValueError):
                path_resolved[raw] = Path(raw)
                continue
            path_resolved[raw] = resolved
            filenames.add(resolved.name)
        return path_resolved, filenames

    def _build_candidates_by_filename(
        self, candidates: list[Image]
    ) -> dict[str, list[tuple[Path, int, str]]]:
        """candidates を filename をキーとする dict に集約する helper。

        ADR 0023 Phase 1.5 (Codex P2 r3209511028): row-level resolve guard 経由で
        corrupted 行は skip し、健全な行のみ集約する。

        Args:
            candidates: filename IN 句で取得した Image ORM 行のリスト。

        Returns:
            filename -> [(resolved_abs Path, image_id, phash), ...] の dict。
            同じ filename で複数 image (別ディレクトリ) があり得るため list 値。
        """
        by_filename: dict[str, list[tuple[Path, int, str]]] = {}
        for img in candidates:
            if img.filename is None:
                continue
            resolved_abs = self._safe_resolve_stored_path(img.id, img.stored_image_path)
            if resolved_abs is None:
                continue
            by_filename.setdefault(img.filename, []).append((resolved_abs, img.id, img.phash))
        return by_filename

    @staticmethod
    def _safe_resolve_stored_path(image_id: int, stored_image_path: str) -> Path | None:
        """`stored_image_path` を絶対 Path に解決する row-level guard 付き helper。

        ADR 0023 Phase 1.5 (Codex P2 r3209511028): 1 行の corrupted path
        (シンボリックループ / 解決不能 path 等) で batch 全体を落とさないため、
        row-level で例外を吸収する。失敗時は warning + None を返す。

        Args:
            image_id: 対象画像 ID (logging 用)。
            stored_image_path: DB に保存された生 path。

        Returns:
            解決済みの絶対 Path、または resolve 失敗時 None。
        """
        from ..db_core import resolve_stored_path

        try:
            resolved_stored = resolve_stored_path(stored_image_path)
            return resolved_stored.resolve()
        except (OSError, ValueError, RuntimeError) as exc:
            logger.warning(
                f"バッチ画像 ID 解決: stored_image_path resolve 失敗を skip: "
                f"image_id={image_id}, path={stored_image_path!r}, error={exc}"
            )
            return None

    def get_image_ids_by_filepaths(self, filepaths: list[str]) -> dict[str, int | None]:
        """複数のファイルパスから画像 ID をバッチ解決する。

        ADR 0023 Phase 1.5 (Issue #42, Codex P2 r3209342204): N+1 クエリ回避。
        `get_image_id_by_filepath()` を N 回呼ぶ代わりに、filename を IN 句で
        一括取得して input path と stored_image_path の resolve 比較を Python 側
        で行う。GUI スレッドや Worker 内のループ内で大量パスを引く場合に使用。

        Args:
            filepaths: 解決対象の画像 path リスト (絶対 / 相対パス混在可)。

        Returns:
            dict[str, int | None]: 入力 path をキーに、対応する image_id (見つから
                なければ None) を値とする辞書。入力 path はそのまま辞書キーとして
                使われる (caller が input list との対応を辿りやすくするため)。
        """
        if not filepaths:
            return {}

        path_resolved, filenames = self._normalize_input_paths(filepaths)
        result: dict[str, int | None] = dict.fromkeys(filepaths)

        if not filenames:
            return result

        with self.session_factory() as session:
            try:
                # filename IN (...) で 1 クエリ取得 (重複 filename もまとめて)
                stmt = select(Image).where(Image.filename.in_(filenames))
                candidates = list(session.execute(stmt).scalars().all())
                by_filename = self._build_candidates_by_filename(candidates)

                # input path ごとに対応する image_id を resolve 比較で確定
                for raw, resolved_input in path_resolved.items():
                    matches = by_filename.get(resolved_input.name, [])
                    for stored_resolved, image_id, _phash in matches:
                        if stored_resolved == resolved_input:
                            result[raw] = image_id
                            break

                logger.debug(
                    f"バッチ画像 ID 解決: 入力 {len(filepaths)}件 → "
                    f"解決 {sum(1 for v in result.values() if v is not None)}件"
                )
                return result
            except Exception as e:
                logger.opt(exception=True).error(f"バッチ画像 ID 解決エラー: {e}")
                return result

    def get_latest_normalized_ratings_by_image_ids(self, image_ids: list[int]) -> dict[int, str | None]:
        """画像 ID 一覧から最新 `normalized_rating` を 1 件ずつ取得する。

        `ratings` は複数モデル経由で複数行持つ前提を許容し、`created_at` が
        新しいものを採用する。`UNRATED` / `None` も値として保持し、
        prefilter 側で「送信可」として扱う。

        Args:
            image_ids: 対象画像 ID 一覧。

        Returns:
            `{image_id: normalized_rating}` の辞書。rating 未登録の image_id は辞書に含まれない。
        """
        if not image_ids:
            return {}

        requested_ids = list({image_id for image_id in image_ids if image_id is not None})
        if not requested_ids:
            return {}

        with self.session_factory() as session:
            try:
                stmt = (
                    select(Rating.image_id, Rating.normalized_rating)
                    .where(Rating.image_id.in_(requested_ids))
                    .order_by(Rating.image_id.asc(), Rating.created_at.desc(), Rating.id.desc())
                )
                results = session.execute(stmt).all()
                latest_ratings: dict[int, str | None] = {}
                for image_id, normalized_rating in results:
                    if image_id not in latest_ratings:
                        latest_ratings[image_id] = normalized_rating.upper() if normalized_rating else None

                logger.debug(
                    f"最新 rating 取得: 対象 {len(requested_ids)}件 → 解決 {len(latest_ratings)}件"
                )
                return latest_ratings
            except Exception as e:
                logger.opt(exception=True).error(f"最新 normalized_rating 取得エラー: {e}")
                return {}

    def filter_image_ids_with_tag_changes_since(
        self, image_ids: list[int], since: datetime.datetime
    ) -> list[int]:
        """指定日時以降にタグ変更があった image_id に絞り込む (#614)。

        「変更」は以下のいずれか:
        - AI 実行: 擬似モデル以外の `model_id` 付きのタグ行で `updated_at > since`
          (MANUAL_EDIT・関連ファイル取り込み・画像処理などの擬似モデルの行は AI 実行ではない、ADR 0111)
        - 手動編集: `is_edited_manually = True` のタグ行で `updated_at > since`

        AI 再実行は既存タグ行を update する (created_at は据え置き・updated_at が更新される)
        ため、AI 側も `updated_at` を見ることで再実行を取りこぼさない (Codex #621)。
        元ファイル由来 (`existing = True`) のタグは AI でも手動編集でもないため
        自然に除外される。対象はタグのみ (caption/rating/score は対象外)。

        Args:
            image_ids: 絞り込み元の image_id 一覧。
            since: この日時より後の変更を「変更あり」とみなす閾値。

        Returns:
            since 以降にタグ変更があった image_id の一覧 (requested_ids の順序を保持)。

        Raises:
            SQLAlchemyError: データベース操作でエラーが発生した場合。
        """
        if not image_ids:
            return []
        requested_ids = list({image_id for image_id in image_ids if image_id is not None})
        if not requested_ids:
            return []

        with self.session_factory() as session:
            try:
                stmt = (
                    select(Tag.image_id)
                    .where(
                        Tag.image_id.in_(requested_ids),
                        or_(
                            and_(
                                Tag.model_id.is_not(None),
                                Tag.model_id.not_in(self._pseudo_model_ids_subquery()),
                                Tag.updated_at > since,
                            ),
                            and_(Tag.is_edited_manually.is_(True), Tag.updated_at > since),
                        ),
                    )
                    .distinct()
                )
                changed_ids = {row[0] for row in session.execute(stmt).all()}
                logger.debug(
                    f"changed-since 絞り込み: 対象 {len(requested_ids)}件 → "
                    f"{len(changed_ids)}件 (since={since})"
                )
                return [image_id for image_id in requested_ids if image_id in changed_ids]
            except SQLAlchemyError as e:
                logger.opt(exception=True).error(f"changed-since 絞り込みエラー: {e}")
                raise

    def get_phashes_by_filepaths(self, filepaths: list[str]) -> dict[str, str | None]:
        """複数のファイルパスから pHash をバッチ解決する。

        `get_image_ids_by_filepaths()` と同じ path resolve 規則で、登録済み画像の
        pHash を input path 順に引けるようにする。未登録または resolve 不能な path
        は None を返す。
        """
        if not filepaths:
            return {}

        path_resolved, filenames = self._normalize_input_paths(filepaths)
        result: dict[str, str | None] = dict.fromkeys(filepaths)

        if not filenames:
            return result

        with self.session_factory() as session:
            try:
                stmt = select(Image).where(Image.filename.in_(filenames))
                candidates = list(session.execute(stmt).scalars().all())
                by_filename = self._build_candidates_by_filename(candidates)

                for raw, resolved_input in path_resolved.items():
                    matches = by_filename.get(resolved_input.name, [])
                    for stored_resolved, _image_id, phash in matches:
                        if stored_resolved == resolved_input:
                            result[raw] = phash
                            break

                logger.debug(
                    f"バッチ pHash 解決: 入力 {len(filepaths)}件 → "
                    f"解決 {sum(1 for v in result.values() if v is not None)}件"
                )
                return result
            except Exception as e:
                logger.opt(exception=True).error(f"バッチ pHash 解決エラー: {e}")
                return result

    def get_created_at_histogram(
        self, bins: int = 20, tz: datetime.tzinfo | None = None
    ) -> list[tuple[datetime.date, datetime.date, int]]:
        """Image.created_at の分布ヒストグラムを、ローカル時刻の暦日単位のビンで返す。

        ビンの境界と包含規則は検索と同じ (:mod:`lorairo.domain.registration_date_range`
        の暦日範囲を :meth:`_created_at_conditions` で数える) ので、ビンを選んで検索した
        件数とビンの件数は常に一致する (#1457)。

        Args:
            bins: 最大ビン数（デフォルト 20）。
            tz: ローカル時刻のタイムゾーン。None はシステムのローカル時刻。

        Returns:
            list of (開始日, 終了日 (含む), count)。空データの場合は空リスト。
        """
        # 検索と同じ正規形テキストで最小・最大を取る (保存形式の違いに依存しない)
        key = self._created_at_key()
        with self.session_factory() as session:
            min_text, max_text = session.execute(
                select(func.min(key), func.max(key)).where(Image.created_at.is_not(None))
            ).one()
            if min_text is None or max_text is None:
                return []
            first_day = utc_to_local_date(datetime.datetime.fromisoformat(min_text), tz)
            last_day = utc_to_local_date(datetime.datetime.fromisoformat(max_text), tz)
            day_bins = build_histogram_day_bins(first_day, last_day, bins)

            counters = []
            for day_range in day_bins:
                start_utc, end_utc = to_utc_bounds(day_range, tz)
                conditions = self._created_at_conditions(start_utc, None, end_utc)
                counters.append(func.coalesce(func.sum(case((and_(*conditions), 1), else_=0)), 0))
            counts = session.execute(select(*counters)).one()

        return [
            (day_range.start, day_range.end, int(count))
            for day_range, count in zip(day_bins, counts, strict=True)
        ]

    @staticmethod
    def _pseudo_model_ids_subquery() -> Select[int]:
        """擬似モデル (AI の推論ではない出所) の model.id を返すサブクエリ (ADR 0111)。"""
        return select(Model.id).where(Model.litellm_model_id.in_(PSEUDO_MODEL_LITELLM_IDS))

    def get_recently_used_model_ids(self, limit: int = 10) -> list[str]:
        """アノテーション実績があるモデルの litellm_model_id を返す。

        Tag / Caption / Score のいずれかにアノテーション実績があるモデルを
        model.id 降順（最近登録順）で返す。擬似モデル (MANUAL_EDIT・関連ファイル取り込み等)
        は AI モデルではないため含めない (ADR 0111)。

        Args:
            limit: 最大件数（デフォルト 10）。

        Returns:
            litellm_model_id のリスト。
        """
        with self.session_factory() as session:
            annotated_model_ids = (
                select(Model.litellm_model_id)
                .where(
                    or_(
                        Model.id.in_(select(Tag.model_id).distinct()),
                        Model.id.in_(select(Caption.model_id).distinct()),
                        Model.id.in_(select(Score.model_id).distinct()),
                    ),
                    Model.litellm_model_id.not_in(PSEUDO_MODEL_LITELLM_IDS),
                )
                .order_by(Model.id.desc())
                .limit(limit)
            )
            return list(session.execute(annotated_model_ids).scalars().all())

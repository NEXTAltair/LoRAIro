"""データベース登録専用ワーカー"""

import traceback
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from sqlalchemy.exc import SQLAlchemyError

from ...annotation.sidecar_reader import SidecarAnnotationReader
from ...database.db_errors import is_sqlite_interrupt_error, propagate_sqlite_interrupts
from ...database.db_manager import RegistrationOutcome
from ...services.folder_common_tags import FolderCommonTags
from ...utils.log import logger
from .base import CancellationError, LoRAIroWorkerBase
from .progress_helper import ProgressHelper

if TYPE_CHECKING:
    from ...database.db_manager import ImageDatabaseManager
    from ...filesystem import FileSystemManager


@dataclass(frozen=True)
class RegistrationDetailItem:
    """登録結果の1ファイル分の内訳。

    Wireframes v11 Frame 1「登録完了サマリ」の詳細行・「既存#N を表示」リンク用。

    Attributes:
        filename: 登録対象ファイル名 (``Path.name``)。
        outcome: pHash 分類結果 (新規 / 別版 / 重複 / 失敗)。
        image_id: 関連付けられた画像 ID。DUPLICATE は既存 ID、VARIANT / REGISTERED は
            新規 ID。失敗時は ``None``。
    """

    filename: str
    outcome: RegistrationOutcome
    image_id: int | None


@dataclass
class DatabaseRegistrationResult:
    """データベース登録結果。

    ADR 0061 §4 (#633): pHash 分類結果を全経路統一の統計値に対応させる。
    ``variant_count`` は同一 pHash でも属性差で別版として新規登録された件数。
    ``directory`` / ``detail`` は Wireframes v11 Frame 1「登録完了サマリ」用。

    #1621: キャンセルで止めた場合も結果を返す。``cancelled`` が True のとき、件数と
    ``detail`` は確定済み (完了済み) の画像だけを表す。``interrupted_file`` は処理の途中で
    止めた画像 (元画像・画像行は確定済みのことがあり、関連タグはロールバック済み)。
    それ以降の画像は未着手。どちらも同じフォルダの再登録で補える (docs/registration-cancel.md)。
    """

    registered_count: int
    skipped_count: int
    error_count: int
    processed_paths: list[Path]
    total_processing_time: float
    variant_count: int = 0
    directory: Path | None = None
    detail: list[RegistrationDetailItem] = field(default_factory=list)
    folder_tag_added_count: int = 0
    all_image_tag_added_count: int = 0
    cancelled: bool = False
    total_count: int = 0
    interrupted_file: str | None = None


class DatabaseRegistrationWorker(LoRAIroWorkerBase[DatabaseRegistrationResult]):
    """データベース登録専用ワーカー"""

    _OPERATION_TYPE = "registration"

    # #633: 登録 outcome → 統計キーの対応。重複は skipped、別版は variant に集計する。
    _OUTCOME_TO_STAT_KEY: ClassVar[dict[RegistrationOutcome, str]] = {
        RegistrationOutcome.REGISTERED: "registered",
        RegistrationOutcome.VARIANT: "variant",
        RegistrationOutcome.DUPLICATE: "skipped",
        RegistrationOutcome.FAILED: "errors",
    }

    def __init__(
        self,
        directory: Path,
        db_manager: "ImageDatabaseManager",
        fsm: "FileSystemManager",
        folder_tags: FolderCommonTags | None = None,
        all_image_tags: Sequence[str] = (),
    ) -> None:
        super().__init__(db_manager=db_manager)
        self.directory = directory
        self.db_manager = db_manager
        self.fsm = fsm
        self.file_reader = SidecarAnnotationReader()
        # Issue #1409: サブフォルダ (directory からの相対パス) → 共通タグ
        self.folder_tags: dict[Path, tuple[str, ...]] = {
            folder: tuple(tags) for folder, tags in (folder_tags or {}).items() if tags
        }
        # 全画像に付けるタグ (#1680)。空白だけの要素を除き、順序を保って重複を落とす
        self.all_image_tags: tuple[str, ...] = tuple(
            dict.fromkeys(tag.strip() for tag in all_image_tags if tag.strip())
        )

    def execute(self) -> DatabaseRegistrationResult:
        """データベース登録処理を実行する。

        タグ DB 境界の縮退処理がキャンセル由来の SQL 中断を伝播するのは、この登録の
        文脈の中だけにする (#1621)。他の処理 (アノテーション保存等) は従来どおり縮退する。

        Returns:
            DatabaseRegistrationResult: 登録結果。
        """
        with propagate_sqlite_interrupts():
            return self._execute_registration()

    def _execute_registration(self) -> DatabaseRegistrationResult:
        """データベース登録処理の本体

        指定ディレクトリ内の画像ファイルを検索し、重複チェックを行った後に
        データベースへの登録を実行する。進捗状況は定期的に報告される。

        キャンセルは関連ファイルの先読み中・画像と画像の間・タグ DB の検索中 (progress
        handler による SQL 中断) で受け付け、例外にせず中断状態の結果を返す (#1621)。
        画像ごとに確定するため、完了済みの件数を呼び出し元へ届ける必要がある。

        Returns:
            DatabaseRegistrationResult: 登録結果（成功数、スキップ数、エラー数、処理時間、中断状態）
        """
        import time

        start_time = time.time()

        # 画像ファイル一覧取得
        self._report_progress(5, "画像ファイルを検索中...")
        image_files = list(self.fsm.get_image_files(self.directory))
        total_count = len(image_files)

        if total_count == 0:
            logger.warning(f"画像ファイルが見つかりません: {self.directory}")
            return DatabaseRegistrationResult(
                0, 0, 0, [], 0.0, variant_count=0, directory=self.directory, detail=[]
            )

        logger.info(f"登録対象画像: {total_count}件")

        # 統計情報初期化 (#633: variant を追加し全経路統一)
        stats = {"registered": 0, "variant": 0, "skipped": 0, "errors": 0}
        processed_paths: list[Path] = []
        detail: list[RegistrationDetailItem] = []
        # Issue #1409: 共通タグ対象サブフォルダ → 画像 ID (重複画像は既存 ID)
        folder_image_ids: dict[Path, list[int]] = {}
        # #1680: 全画像タグの対象 (直下・サブフォルダを問わず登録または重複で既存の画像 ID)
        all_image_ids: list[int] = []
        current_path: Path | None = None

        try:
            # 関連ファイル(.txt/.caption)を事前読み込みし、タグIDを一括解決（N+1回避）
            self._report_progress(8, "関連アノテーションを解析中...")
            annotations_by_path = self._preload_associated_annotations(image_files)
            tag_id_cache = self._build_tag_id_cache(annotations_by_path)

            # バッチ処理開始
            self._report_progress(10, f"バッチ登録開始: {total_count}件")

            for i, image_path in enumerate(image_files):
                # 画像と画像の間のキャンセルチェック
                self._check_cancellation()

                # 単一画像の登録と統計更新
                current_path = image_path
                image_id = self._process_single_image_in_batch(
                    image_path,
                    i,
                    total_count,
                    stats,
                    processed_paths,
                    detail,
                    annotations=annotations_by_path.get(image_path),
                    tag_id_cache=tag_id_cache,
                )
                current_path = None
                if image_id is not None and self.all_image_tags:
                    all_image_ids.append(image_id)
                folder = self._folder_tag_key(image_path)
                if image_id is not None and folder is not None:
                    folder_image_ids.setdefault(folder, []).append(image_id)
        except (CancellationError, SQLAlchemyError, ValueError) as e:
            # タグ DB の SQL 中断は SQLAlchemy の OperationalError、tag-db が包むと ValueError で届く
            if not self._is_cancel_stop(e):
                raise
            result = DatabaseRegistrationResult(
                registered_count=stats["registered"],
                skipped_count=stats["skipped"],
                error_count=stats["errors"],
                processed_paths=processed_paths,
                total_processing_time=time.time() - start_time,
                variant_count=stats["variant"],
                directory=self.directory,
                detail=detail,
                cancelled=True,
                total_count=total_count,
                interrupted_file=current_path.name if current_path is not None else None,
            )
            # 全画像タグとサブフォルダ共通タグは全画像の登録後にまとめて付けるため、中断時は付けない。
            # 同じフォルダの再登録で付く (既に同じタグを持つ画像は skip される)。
            logger.info(
                f"データベース登録を中断: 処理済み={len(detail)}/{total_count}件, "
                f"中断対象={result.interrupted_file or 'なし'}"
            )
            return result

        # 全画像タグを先に、サブフォルダの共通タグを後に付ける (同じタグは DB 側で skip される)
        all_image_tag_added_count = self._apply_all_image_tags(all_image_ids)
        folder_tag_added_count = self._apply_folder_common_tags(folder_image_ids)

        # 完了処理
        self._report_progress(100, "データベース登録完了")
        result = self._build_registration_result(stats, processed_paths, detail, start_time)
        result.folder_tag_added_count = folder_tag_added_count
        result.all_image_tag_added_count = all_image_tag_added_count
        result.total_count = total_count
        return result

    def _is_cancel_stop(self, error: BaseException) -> bool:
        """キャンセル要求による停止 (チェックポイント or タグ DB の SQL 中断) かを判定する。"""
        if isinstance(error, CancellationError):
            return True
        return self.cancellation.is_canceled() and is_sqlite_interrupt_error(error)

    def _should_cancel_completed_result(self) -> bool:
        """登録は画像ごとに確定するため、遅れて届いたキャンセルでも結果を捨てない (#1621)。"""
        return False

    def _folder_tag_key(self, image_path: Path) -> Path | None:
        """画像が共通タグ対象のサブフォルダ直下にあれば、そのサブフォルダの相対パスを返す。

        Args:
            image_path: 登録対象の画像パス。

        Returns:
            共通タグが入力されたサブフォルダの相対パス。対象外なら None。
        """
        if not self.folder_tags:
            return None
        try:
            relative = image_path.parent.relative_to(self.directory)
        except ValueError:
            return None
        return relative if relative in self.folder_tags else None

    def _apply_folder_common_tags(self, folder_image_ids: dict[Path, list[int]]) -> int:
        """サブフォルダ共通タグを手動タグとして付ける (Issue #1409)。

        入力した表記のまま保存し、タグ DB への登録は行わない。既に同じタグを持つ画像は
        skip する。1 フォルダの保存に失敗しても登録結果は残し、他のフォルダは続ける。

        Args:
            folder_image_ids: サブフォルダの相対パス → 登録 (または重複で既存) の画像 ID。

        Returns:
            実際に追加したタグの件数。
        """
        if not folder_image_ids:
            return 0
        self._report_progress(96, "サブフォルダ共通タグを付与中...")
        added_total = 0
        failed_folders = 0
        for folder, image_ids in folder_image_ids.items():
            unique_ids = list(dict.fromkeys(image_ids))
            try:
                for tag in self.folder_tags[folder]:
                    added_total += self.db_manager.add_verbatim_manual_tag_batch(unique_ids, tag)
            except SQLAlchemyError as e:
                failed_folders += 1
                logger.opt(exception=True).error(f"サブフォルダ共通タグの保存に失敗: {folder}")
                self._save_folder_tag_error(folder, e)
        logger.info(
            f"サブフォルダ共通タグ付与完了: フォルダ={len(folder_image_ids)}, "
            f"追加={added_total}件, 失敗フォルダ={failed_folders}"
        )
        return added_total

    def _apply_all_image_tags(self, image_ids: list[int]) -> int:
        """全画像に付けるタグを手動タグとして付ける (#1680)。

        サブフォルダ共通タグと同じく、入力した表記のまま保存し、既に同じタグを持つ画像は
        skip する。保存に失敗しても登録結果は残し、エラーレコードを残す。

        Args:
            image_ids: 登録 (または重複で既存) の画像 ID。登録順。

        Returns:
            実際に追加したタグの件数。
        """
        if not self.all_image_tags or not image_ids:
            return 0
        self._report_progress(95, "全画像に付けるタグを付与中...")
        unique_ids = list(dict.fromkeys(image_ids))
        added_total = 0
        try:
            for tag in self.all_image_tags:
                added_total += self.db_manager.add_verbatim_manual_tag_batch(unique_ids, tag)
        except SQLAlchemyError as e:
            logger.opt(exception=True).error("全画像に付けるタグの保存に失敗")
            self._save_folder_tag_error(Path("."), e, label="全画像に付けるタグ")
        logger.info(
            f"全画像タグ付与完了: 画像={len(unique_ids)}, タグ={len(self.all_image_tags)}, "
            f"追加={added_total}件"
        )
        return added_total

    def _save_folder_tag_error(
        self, folder: Path, error: SQLAlchemyError, label: str = "サブフォルダ共通タグ"
    ) -> None:
        """共通タグ保存失敗をエラーレコードへ残す (二次エラーはログのみ)。"""
        try:
            self.db_manager.save_error_record(
                operation_type="registration",
                error_type=type(error).__name__,
                error_message=f"{label}の保存に失敗: {error}",
                image_id=None,
                stack_trace=traceback.format_exc(),
                file_path=str(self.directory / folder),
                model_name=None,
            )
        except SQLAlchemyError as save_error:
            logger.error(f"エラーレコード保存失敗（二次エラー）: {save_error}")

    def _process_single_image_in_batch(
        self,
        image_path: Path,
        i: int,
        total_count: int,
        stats: dict[str, int],
        processed_paths: list[Path],
        detail: list[RegistrationDetailItem],
        *,
        annotations: dict[str, object] | None = None,
        tag_id_cache: dict[str, int | None] | None = None,
    ) -> int | None:
        """バッチ処理内で単一画像を処理し、統計情報を更新する。

        Args:
            image_path: 処理対象の画像パス。
            i: 現在の処理インデックス（0始まり）。
            total_count: 処理対象の総画像数。
            stats: 処理統計情報を格納する辞書（in-place更新）。
            processed_paths: 登録成功した画像パスを格納するリスト（in-place更新）。
            detail: 1ファイル分の内訳を格納するリスト（in-place更新、登録完了サマリ用）。
            annotations: 事前読み込み済みのアノテーション。Noneの場合はその場で読み込む。
            tag_id_cache: 正規化済みタグ→tag_idのキャッシュ。

        Returns:
            関連付けられた画像 ID (DUPLICATE は既存 ID)。失敗時は None。
        """
        try:
            # 単一画像の登録処理 (統一エントリ経由で副作用は db_manager 側で適用)
            outcome, image_id = self._register_single_image(
                image_path, i, total_count, annotations=annotations, tag_id_cache=tag_id_cache
            )

            # 統計情報更新 (#633: outcome → 統計キーの対応を全経路で揃える)
            stat_key = self._OUTCOME_TO_STAT_KEY[outcome]
            stats[stat_key] += 1
            # 新規 / 別版はどちらも新規行を作るので processed として記録する
            if outcome in (RegistrationOutcome.REGISTERED, RegistrationOutcome.VARIANT):
                processed_paths.append(image_path)
            # 登録完了サマリ用に内訳を記録 (DUPLICATE=既存ID, VARIANT/REGISTERED=新規ID)
            resolved_id = image_id if image_id is not None and image_id >= 0 else None
            detail.append(RegistrationDetailItem(image_path.name, outcome, resolved_id))
            return resolved_id

        except Exception as e:
            if self._is_cancel_stop(e):
                # キャンセルによる停止は画像エラーとして記録せず、ループごと止める (#1621)
                raise
            stats["errors"] += 1
            detail.append(RegistrationDetailItem(image_path.name, RegistrationOutcome.FAILED, None))
            logger.error(f"画像登録エラー: {image_path}, {e}")

            # エラーレコード保存（二次エラー対策付き）
            try:
                self.db_manager.save_error_record(
                    operation_type="registration",
                    error_type=type(e).__name__,
                    error_message=str(e),
                    image_id=None,
                    stack_trace=traceback.format_exc(),
                    file_path=str(image_path),
                    model_name=None,
                )
            except Exception as save_error:
                logger.error(f"エラーレコード保存失敗（二次エラー）: {save_error}")
            return None

    def _register_single_image(
        self,
        image_path: Path,
        i: int,
        total_count: int,
        *,
        annotations: dict[str, object] | None = None,
        tag_id_cache: dict[str, int | None] | None = None,
    ) -> tuple[RegistrationOutcome, int]:
        """単一画像を統一登録エントリ経由で登録する (ADR 0061 §4, #633)。

        分類 (重複 / 別版 / 新規)・保存・関連ファイル取り込み・filename alias 登録は
        ``db_manager.register_image_with_side_effects`` が分類結果駆動で一元的に行う。
        ワーカーは進捗報告と outcome の返却のみを担当する。

        Args:
            image_path: 登録対象の画像ファイルパス
            i: 現在の処理インデックス（0始まり）
            total_count: 処理対象の総画像数
            annotations: 事前読み込み済みのアノテーション。
            tag_id_cache: 正規化済みタグ→tag_idのキャッシュ。

        Returns:
            tuple[RegistrationOutcome, int]: (outcome, image_id)。
                失敗時の image_id は -1。
        """
        force_progress_emit = i == 0 or i + 1 == total_count

        # バッチ進捗報告
        self._report_batch_progress_throttled(
            i + 1, total_count, image_path.name, force_emit=force_progress_emit
        )

        # 統一登録エントリ: 分類・保存・関連ファイル・alias を一元適用
        side_effect_result = self.db_manager.register_image_with_side_effects(
            image_path,
            self.fsm,
            associated_annotations=annotations,
            tag_id_cache=tag_id_cache,
        )
        outcome = side_effect_result.outcome
        image_id = side_effect_result.image_id if side_effect_result.image_id is not None else -1
        logger.debug(f"登録 outcome={outcome.value}: {image_path}")

        # 進捗報告（ProgressHelper使用）
        percentage = ProgressHelper.calculate_percentage(i + 1, total_count, 10, 85)  # 10-95%
        self._report_progress_throttled(
            percentage,
            f"登録中: {image_path.name}",
            current_item=str(image_path),
            processed_count=i + 1,
            total_count=total_count,
            force_emit=force_progress_emit,
        )

        return outcome, image_id

    def _build_registration_result(
        self,
        stats: dict[str, int],
        processed_paths: list[Path],
        detail: list[RegistrationDetailItem],
        start_time: float,
    ) -> DatabaseRegistrationResult:
        """登録結果オブジェクトを構築

        処理統計情報と経過時間から最終的な登録結果を構築し、
        サマリーログを出力する。

        Args:
            stats: 処理統計情報（registered, skipped, errors）
            processed_paths: 登録成功した画像パスのリスト
            detail: 1ファイル分の内訳のリスト（登録完了サマリ用）
            start_time: 処理開始時刻（time.time()）

        Returns:
            DatabaseRegistrationResult: 登録結果オブジェクト
        """
        import time

        processing_time = time.time() - start_time

        registration_result = DatabaseRegistrationResult(
            registered_count=stats["registered"],
            skipped_count=stats["skipped"],
            error_count=stats["errors"],
            processed_paths=processed_paths,
            total_processing_time=processing_time,
            variant_count=stats["variant"],
            directory=self.directory,
            detail=detail,
        )

        # バッチサマリーログ（INFOレベル）
        logger.info(
            f"データベース登録完了: 登録={stats['registered']}, 別版={stats['variant']}, "
            f"スキップ={stats['skipped']}, エラー={stats['errors']}, 処理時間={processing_time:.2f}秒"
        )

        return registration_result

    def _preload_associated_annotations(self, image_files: list[Path]) -> dict[Path, dict[str, object]]:
        """関連アノテーション(.txt/.caption)を事前に一括読み込みする。

        Args:
            image_files: 画像ファイルパスのリスト。

        Returns:
            画像パス→アノテーション辞書のマッピング（アノテーションがある画像のみ）。
        """
        annotations_by_path: dict[Path, dict[str, object]] = {}
        for image_path in image_files:
            self._check_cancellation()
            annotations = self.file_reader.get_existing_annotations(image_path)
            if annotations:
                annotations_by_path[image_path] = annotations
        return annotations_by_path

    def _build_tag_id_cache(
        self, annotations_by_path: dict[Path, dict[str, object]]
    ) -> dict[str, int | None]:
        """事前読み込み済みアノテーションからタグを収集し、tag_idを一括解決する。

        Args:
            annotations_by_path: _preload_associated_annotations() の結果。

        Returns:
            正規化済みタグ文字列→tag_idのキャッシュ。解決失敗時は空辞書。
        """
        from genai_tag_db_tools.utils.cleanup_str import TagCleaner

        all_tags: set[str] = set()
        for annotations in annotations_by_path.values():
            raw_tags = annotations.get("tags", [])
            if not isinstance(raw_tags, list):
                continue
            for raw_tag in raw_tags:
                if not isinstance(raw_tag, str):
                    continue
                normalized = TagCleaner.clean_format(raw_tag).strip()
                if normalized:
                    all_tags.add(normalized)

        if not all_tags:
            return {}

        try:
            cache = self.db_manager.annotation_repo.batch_resolve_tag_ids(all_tags)
            logger.info(
                f"タグID一括解決完了: {sum(1 for v in cache.values() if v is not None)}/"
                f"{len(all_tags)}件解決"
            )
            return cache
        except Exception as e:
            if self._is_cancel_stop(e):
                raise  # キャンセルによる SQL 中断で個別解決へフォールバックしない (#1621)
            logger.warning(f"タグID一括解決に失敗、個別解決へフォールバック: {e}")
            return {}

"""Annotation Worker - 層分離リファクタリング版

GUI Layer: 非同期処理とQt進捗管理のみ担当
ビジネスロジックはAnnotationRunnerに委譲
"""

import traceback
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, ClassVar

from image_annotator_lib import PHashAnnotationResults
from PySide6.QtCore import Signal
from sqlalchemy.exc import SQLAlchemyError

from lorairo.annotation.annotation_runner import AnnotationRunner
from lorairo.services.annotation_execution_policy import (
    AdmissionDecision,
    AnnotationExecutionPolicy,
    AnnotationExecutionSettings,
    is_memory_error_code,
)
from lorairo.services.annotation_progress import (
    AnnotationPhase,
    AnnotationProgress,
    ModelRunState,
    ModelRunStatus,
)
from lorairo.services.annotation_save_service import (
    AnnotationSaveResult,
    AnnotationSaveService,
)
from lorairo.services.configuration_service import ConfigurationService
from lorairo.services.job_ledger_service import (
    StageModelInput,
    StageProgress,
    build_stage_progress,
)
from lorairo.services.model_registry_protocol import (
    ModelInfo,
    ModelRegistryServiceProtocol,
    selection_includes_webapi_model,
)
from lorairo.services.moderation_preflight_service import (
    MODERATION_LITELLM_MODEL_ID,
    ModerationPreflightService,
    build_annotation_runner_runner,
)
from lorairo.utils.log import logger

from .base import CancellationError, LoRAIroWorkerBase, WorkerProgress, WorkerStatus

if TYPE_CHECKING:
    from lorairo.database.db_manager import ImageDatabaseManager
    from lorairo.gui.widgets.run_settings_dialog import RunOptions

# ADR 0109: 空きメモリ不足でアプリが実行を見送ったモデルの error_type。lib が推論前の見積もりで
# 推論しなかった場合 (lib ADR 0013) と同じ分類にし、エラータブで「メモリ不足」として並べる。
MEMORY_SKIP_ERROR_TYPE = "INSUFFICIENT_MEMORY"


@dataclass
class ModelErrorDetail:
    """モデルエラー詳細情報"""

    model_name: str
    image_path: str
    error_message: str
    error_type: str = "model_error"
    stage: str | None = None
    image_id: int | None = None
    raw_image_path: str | None = None
    # lib の UnifiedAnnotationResult.error_code (例: "OUT_OF_MEMORY")。ADR 0109 でメモリ不足の区別に使う。
    error_code: str | None = None


@dataclass
class ImageResultSummary:
    """画像ごとのアノテーション結果概要"""

    file_name: str
    tag_count: int = 0
    has_caption: bool = False
    score: float | None = None
    rating: str | None = None


@dataclass
class ModelStatistics:
    """モデル別統計情報"""

    model_name: str
    provider_name: str | None
    capabilities: list[str]
    success_count: int
    error_count: int
    total_tags: int = 0
    total_captions: int = 0
    avg_confidence: float | None = None
    processing_time_sec: float | None = None


@dataclass
class AnnotationExecutionResult:
    """アノテーション実行結果（サマリー付き）

    Workerの実行結果と処理統計を保持する。
    MainWindowでサマリーダイアログ表示に使用する。
    """

    results: PHashAnnotationResults
    total_images: int
    models_used: list[str]
    db_save_success: int = 0
    db_save_skip: int = 0
    model_errors: list[ModelErrorDetail] = field(default_factory=list)
    image_summaries: list[ImageResultSummary] = field(default_factory=list)
    model_statistics: dict[str, ModelStatistics] = field(default_factory=dict)
    phash_to_filename: dict[str, str] = field(default_factory=dict)
    total_processing_time_sec: float = 0.0
    is_dry_run: bool = False
    excluded_count: int = 0
    failed_save_paths: list[str] = field(default_factory=list)
    # ADR 0109: CPU 実行・メモリ不足による見送り・完了済みの省略など、実行状況の説明 (ユーザー向け)。
    execution_notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _ModelTargets:
    """1 モデルに渡す画像と、その結果の保存先を限定する image_id 集合 (ADR 0109)。

    ``save_scope`` は完了済みの画像を推論から外した場合だけ設定する。同じ pHash の
    完了済み画像へ結果が fan-out して既存の結果を上書きしないよう、保存先をこの集合に限る。
    """

    paths: list[str]
    phashes: list[str] | None
    save_scope: set[int] | None = None


@dataclass
class _ModelLoopState:
    """モデル単位ループ (ADR 0109) の 1 回の実行中だけ使う可変状態。"""

    phash_list: list[str] | None
    local_model_ids: set[str]
    merged_results: PHashAnnotationResults = field(default_factory=PHashAnnotationResults)
    model_errors: list[ModelErrorDetail] = field(default_factory=list)
    completed_keys: set[str] = field(default_factory=set)
    errored_keys: set[str] = field(default_factory=set)
    # メモリ不足の後、空きが回復しなかった。残りのローカル ML モデルは待たずに見送る。
    memory_exhausted: bool = False


class AnnotationWorker(LoRAIroWorkerBase["AnnotationExecutionResult"]):
    """アノテーションワーカー

    GUI Layer: Qt非同期処理と進捗管理
    ビジネスロジックはAnnotationRunnerに委譲

    主要機能:
    - QObject + QThreadベースの非同期実行
    - 進捗レポート（Signal経由）
    - キャンセル対応
    - AnnotationRunner呼び出し
    """

    # Issue #805: DS JobsScreen のステージ別 progress 用。list[StageProgress] を運ぶ。
    stage_progress_updated = Signal(object)
    # Issue #1555: 逐次保存・キャンセル時リカバリ保存で確定した pHash 集合を通知する。
    partial_results_persisted = Signal(object)
    _unconsumed_persisted_phashes: ClassVar[set[str]] = set()

    @classmethod
    def consume_canceled_persisted_phashes(cls) -> set[str]:
        """キャンセルされたワーカーが逐次保存・リカバリ保存した pHash 集合を取り出してクリアする (#1555)。"""
        phashes = set(cls._unconsumed_persisted_phashes)
        cls._unconsumed_persisted_phashes.clear()
        return phashes

    _OPERATION_TYPE = "annotation"
    _ERROR_TYPE_L2 = "lib_call_exception"
    _ERROR_TYPE_L3 = "fatal"
    _ERROR_TYPE_INTEGRITY = "integrity_violation"

    def __init__(
        self,
        annotation_runner: AnnotationRunner,
        image_paths: list[str],
        litellm_model_ids: list[str],
        db_manager: "ImageDatabaseManager",
        model_registry: ModelRegistryServiceProtocol,
        run_options: "RunOptions | None" = None,
        execution_policy: AnnotationExecutionPolicy | None = None,
    ):
        """AnnotationWorker初期化

        Issue #245 / ADR 0023 Phase 1.11: 使用モデルは `Model.litellm_model_id`
        (registry key SSoT) で受け取る。同 `Model.name` 異 `provider` 行の混在
        (migration 経由 OpenRouter vs 新規 sync 直接版) に対しても確実に
        registry lookup hit するように設計されている。

        Args:
            annotation_runner: アノテーション業務ロジック
            image_paths: 画像パスリスト
            litellm_model_ids: 使用モデルの `litellm_model_id` リスト
            db_manager: データベースマネージャ（必須: DB保存・エラー記録用）
            model_registry: モデルレジストリ (provider/capabilities 取得用、Issue #225)
            run_options: 実行詳細設定 (Issue #803)。``dry_run`` 時は推論・送信・DB保存を
                行わず件数のみ算出する。``rating_gate=False`` 時は X/XXX rating +
                moderation preflight をスキップする (過去 refusal の再送を防ぐ refusal
                filter は rating ゲートと独立して維持)。``None`` の場合は従来挙動
                (dry_run=False / rating_gate=True)。
            execution_policy: ローカル ML モデル実行前の受付判定 (ADR 0109)。省略時は
                ``db_manager.config_service`` の ``[annotation_execution]`` 設定から作る。
        """
        super().__init__(db_manager=db_manager)

        self.annotation_runner = annotation_runner
        self.image_paths = image_paths
        self.litellm_model_ids = list(litellm_model_ids)
        self.db_manager = db_manager
        self.model_registry = model_registry
        # Issue #803: run_options 未指定時は従来挙動 (dry_run=False / rating_gate=True)。
        self._dry_run = run_options.dry_run if run_options is not None else False
        self._rating_gate = run_options.rating_gate if run_options is not None else True
        self._path_to_phash: dict[str, str | None] = {}
        self._phash_to_input_path: dict[str, str] = {}
        self._phash_to_input_filename: dict[str, str] = {}
        self._path_to_image_id: dict[str, int] = {}
        self._annotation_started_at: float | None = None
        self._annotation_phase: AnnotationPhase | None = None
        self._annotation_result_summary = ""
        self._results_saved = False
        self._persisted_keys: set[tuple[str, str]] = set()
        self._persisted_phashes: set[str] = set()
        self._failed_keys: set[tuple[str, str]] = set()
        self._partial_results: PHashAnnotationResults = PHashAnnotationResults()
        self._incremental_save_call_count = 0
        self._last_save_counts: tuple[int, int] = (0, 0)
        self._phash_save_status: dict[str, str] = {}
        self._failed_image_ids: set[int] = set()
        self._excluded_count = 0
        if execution_policy is None:
            config_service = getattr(db_manager, "config_service", None)
            execution_policy = AnnotationExecutionPolicy(
                AnnotationExecutionSettings.from_config(
                    config_service if isinstance(config_service, ConfigurationService) else None
                )
            )
        self._execution_policy = execution_policy
        self._execution_notes: list[str] = []
        self._completed_model_count = 0
        # 推論して結果を保存しようとしたモデル (中止時に保存できたかを確認するため)
        self._inferred_model_ids: set[str] = set()
        # 完了済みを外したモデルの保存先 image_id 集合 (最終保存の再試行でも同じ範囲に限る)
        self._model_save_scopes: dict[str, set[int]] = {}
        # #1682: 今回の実行のモデル別状態 (選択順)。ステータスバーと「内訳」パネルへ渡す。
        self._model_run_states: dict[str, ModelRunState] = {}

        logger.info(
            f"AnnotationWorker初期化 - Images: {len(self.image_paths)}, "
            f"Models: {len(self.litellm_model_ids)}"
        )
        logger.debug(f"  選択モデル (litellm_model_ids): {self.litellm_model_ids}")
        logger.debug(f"  対象画像パス: {self.image_paths[:5]}{'...' if len(self.image_paths) > 5 else ''}")

    def _report_annotation_phase(self, phase: AnnotationPhase, note: str = "") -> None:
        if self._annotation_started_at is None:
            self._annotation_started_at = monotonic()
        # A cancellation request remains pending until the worker confirms its terminal.
        if self.cancellation.is_canceled() and not phase.is_terminal:
            phase = AnnotationPhase.CANCELING
        self._annotation_phase = phase
        snapshot = AnnotationProgress(
            phase,
            len(self.image_paths),
            len(self.litellm_model_ids),
            self._annotation_started_at,
            monotonic() if phase.is_terminal else None,
            self._annotation_result_summary,
            note,
            tuple(self._model_run_states.values()),
        )
        # cancel() may be called by the GUI while execute() blocks the worker thread.
        # Emit directly so a GUI-originated snapshot is never queued behind that API call
        # through ProgressReporter's separate QObject affinity.
        self.progress_updated.emit(
            WorkerProgress(
                100 if phase is AnnotationPhase.COMPLETED else 0,
                phase.value,
                total_count=len(self.image_paths),
                annotation_progress=snapshot,
            )
        )

    def _set_status(self, status: WorkerStatus) -> None:
        super()._set_status(status)
        terminal_phases = {
            WorkerStatus.COMPLETED: AnnotationPhase.COMPLETED,
            WorkerStatus.FAILED: AnnotationPhase.FAILED,
            WorkerStatus.CANCELED: AnnotationPhase.CANCELED,
            WorkerStatus.CANCELING: AnnotationPhase.CANCELING,
        }
        phase = terminal_phases.get(status)
        if phase is not None and self._annotation_phase is not phase:
            self._report_annotation_phase(phase)

    def _should_cancel_completed_result(self) -> bool:
        # Saved annotations must reach the caller so caches and the result summary
        # reflect the committed work, even if cancellation arrived during saving.
        return not self._results_saved and super()._should_cancel_completed_result()

    def _save_error_records(
        self,
        error: Exception,
        image_paths: list[str],
        model_name: str | None = None,
        error_type: str | None = None,
    ) -> None:
        """エラーレコードを各画像パスに対して保存する。

        image_idが取得できない場合もNoneのまま保存する(file_pathでトレース可能)。
        二次エラーが発生した場合はログのみで継続する。

        Args:
            error: 発生した例外。
            image_paths: エラー対象の画像パスリスト。
            model_name: エラー発生モデル名(全体エラーの場合はNone)。
            error_type: ADR 0033 予約分類。省略時は例外型名を使う。
        """
        # 例外オブジェクトから直接トレースバックを取得(except外でも確実に動作)
        stack_trace = "".join(traceback.format_exception(error))

        for image_path in image_paths:
            try:
                image_id = self._path_to_image_id.get(image_path)
                if image_id is None:
                    logger.warning(f"image_id取得失敗(file_pathで記録): {image_path}")
                self.db_manager.save_error_record(
                    operation_type="annotation",
                    error_type=error_type or type(error).__name__,
                    error_message=str(error),
                    image_id=image_id,
                    stack_trace=stack_trace,
                    file_path=image_path,
                    model_name=model_name,
                )
            except Exception as save_error:
                logger.error(f"エラーレコード保存失敗: {image_path}, {save_error}")

    def _refresh_input_phash_cache(self) -> None:
        """現在の `image_paths` に対応する DB 登録済み pHash を一括取得する。"""
        try:
            path_to_phash = self.db_manager.image_repo.get_phashes_by_filepaths(self.image_paths)
        except Exception as exc:
            logger.opt(exception=True).warning(
                f"pHash 一括取得に失敗しました。lib 側自動計算に委任します: {exc}"
            )
            path_to_phash = {}
        self._path_to_phash = path_to_phash if isinstance(path_to_phash, dict) else {}

        self._phash_to_input_path = {
            phash: image_path for image_path, phash in self._path_to_phash.items() if phash is not None
        }
        self._phash_to_input_filename = {
            phash: Path(image_path).name for phash, image_path in self._phash_to_input_path.items()
        }

        phashes = {p for p in self._path_to_phash.values() if p is not None}
        phash_to_id = self.db_manager.image_repo.find_image_ids_by_phashes(phashes) if phashes else {}
        self._path_to_image_id = {
            path: phash_to_id[phash]
            for path, phash in self._path_to_phash.items()
            if phash is not None and phash in phash_to_id
        }

    def _build_phash_list_for_current_paths(self) -> list[str] | None:
        """lib に渡す pHash list を input path 順に構築する。

        未登録画像が混ざる場合は alignment を壊さないため None を返し、lib 側計算へ
        フォールバックする。
        """
        if not self.image_paths:
            return []
        if not self._path_to_phash:
            return None
        phash_list = [self._path_to_phash.get(image_path) for image_path in self.image_paths]
        if any(phash is None for phash in phash_list):
            return None
        return [str(phash) for phash in phash_list]

    def _collect_valid_model_results(
        self,
        model_results: PHashAnnotationResults,
        expected_model_ids: set[str],
        model_errors: list[ModelErrorDetail],
    ) -> PHashAnnotationResults:
        """選択外 model_id を integrity violation として除外した結果を返す。"""
        valid_results: PHashAnnotationResults = PHashAnnotationResults()
        for phash, annotations in model_results.items():
            valid_annotations: dict[str, Any] = {}
            for model_name, unified_result in annotations.items():
                if model_name not in expected_model_ids:
                    self._record_integrity_violation(phash, model_name, unified_result, model_errors)
                    continue
                valid_annotations[model_name] = unified_result
            if valid_annotations:
                valid_results[phash] = valid_annotations
        return valid_results

    def _record_integrity_violation(
        self,
        phash: str,
        model_name: str,
        unified_result: Any,
        model_errors: list[ModelErrorDetail],
    ) -> None:
        """選択外 model_id が結果に混入したことを error_records と summary に記録する。"""
        message = f"Annotation result contains unexpected model_id: {model_name}"
        image_path = self._phash_to_input_path.get(phash)
        image_label = Path(image_path).name if image_path else phash[:12] + "..."
        model_errors.append(
            ModelErrorDetail(
                model_name=model_name,
                image_path=image_label,
                error_message=message,
                error_type=self._ERROR_TYPE_INTEGRITY,
                raw_image_path=str(image_path) if image_path else None,
            )
        )

        try:
            image_id = None
            if image_path is not None:
                image_id = self.db_manager.get_image_id_by_filepath(image_path)
            self.db_manager.save_error_record(
                operation_type="annotation",
                error_type=self._ERROR_TYPE_INTEGRITY,
                error_message=message,
                image_id=image_id,
                stack_trace=f"phash={phash}, result={unified_result!r}",
                file_path=image_path or image_label,
                model_name=model_name,
            )
        except Exception as save_error:
            logger.error(f"integrity_violation 保存失敗: phash={phash}, model={model_name}, {save_error}")

    def _collect_l1_model_errors(
        self,
        model_results: PHashAnnotationResults,
        model_errors: list[ModelErrorDetail],
        phash_to_path: dict[str, str] | None = None,
    ) -> None:
        """lib `result.error` を DB 保存せず summary 用 model_errors に集約する。

        Args:
            model_results: phash → model → result。
            model_errors: 追記先。
            phash_to_path: このモデルに渡した画像の pHash → パス (ADR 0109)。指定時はバッチ全体の
                対応より優先し、同じ pHash の完了済み画像へエラーを付け違えない。
        """
        for phash, annotations in model_results.items():
            scoped_path = phash_to_path.get(phash) if phash_to_path is not None else None
            image_raw_path = scoped_path or self._phash_to_input_path.get(phash)
            image_label = (
                Path(scoped_path).name
                if scoped_path
                else self._phash_to_input_filename.get(phash, phash[:12] + "...")
            )
            for model_name, unified_result in annotations.items():
                error = self._extract_field(unified_result, "error")
                if not error:
                    continue
                raw_code = self._extract_field(unified_result, "error_code")
                code = getattr(raw_code, "value", raw_code)
                model_errors.append(
                    ModelErrorDetail(
                        model_name=model_name,
                        image_path=image_label,
                        error_message=str(error),
                        error_type="result_error",
                        raw_image_path=str(image_raw_path) if image_raw_path else None,
                        error_code=code if isinstance(code, str) and code else None,
                    )
                )

    def _merge_annotation_results(
        self,
        destination: PHashAnnotationResults,
        source: PHashAnnotationResults,
    ) -> None:
        """pHash -> model result の辞書を destination にマージする。"""
        for phash, annotations in source.items():
            if phash not in destination:
                destination[phash] = {}
            destination[phash].update(annotations)

    def _filter_unpersisted_results(
        self,
        results_chunk: PHashAnnotationResults,
    ) -> PHashAnnotationResults:
        """未保存の (image/phash, model_name) エントリのみを抽出する (#1555)。"""
        unpersisted: PHashAnnotationResults = PHashAnnotationResults()
        for phash, annotations in results_chunk.items():
            image_path = self._phash_to_input_path.get(phash, phash)
            pending_models: dict[str, Any] = {}
            for model_name, unified_result in annotations.items():
                if (phash, model_name) in self._persisted_keys or (
                    image_path,
                    model_name,
                ) in self._persisted_keys:
                    continue
                pending_models[model_name] = unified_result
            if pending_models:
                unpersisted[phash] = pending_models
        return unpersisted

    def _mark_results_persisted(self, persisted_chunk: PHashAnnotationResults) -> None:
        """保存済みエントリの (phash, model_name) および (image_path, model_name) を記録する (#1555)。"""
        for phash, annotations in persisted_chunk.items():
            image_path = self._phash_to_input_path.get(phash, phash)
            for model_name in annotations:
                self._persisted_keys.add((phash, model_name))
                self._persisted_keys.add((image_path, model_name))

    @staticmethod
    def _fallback_phash_status(save_result: AnnotationSaveResult) -> str:
        """統計値のみから pHash ステータスを推定するフォールバック (#1555)。"""
        success = getattr(save_result, "success_count", 0)
        error = getattr(save_result, "error_count", 0)
        success_int = success if isinstance(success, int) else 0
        error_int = error if isinstance(error, int) else 0
        if success_int > 0 and error_int == 0:
            return "success"
        if error_int > 0 and success_int == 0:
            return "failed"
        if success_int > 0:
            return "success"
        return "skip"

    def _resolve_from_image_outcomes(
        self,
        unpersisted: PHashAnnotationResults,
        image_outcomes: dict[int, str],
    ) -> dict[str, str] | None:
        """image_outcomes と pHash 突合から各 pHash のステータスを解決する (#1559)。"""
        if self.db_manager is None:
            return None
        try:
            phash_to_ids = self.db_manager.image_repo.find_image_ids_by_phashes_multi(
                set(unpersisted.keys())
            )
            if not isinstance(phash_to_ids, dict):
                return None
            resolved: dict[str, str] = {}
            for phash in unpersisted:
                ids = phash_to_ids.get(phash)
                if isinstance(ids, list) and ids:
                    outcomes = [image_outcomes[iid] for iid in ids if iid in image_outcomes]
                    if any(o == "failed" for o in outcomes):
                        resolved[phash] = "failed"
                    elif any(o == "success" for o in outcomes):
                        resolved[phash] = "success"
                    else:
                        resolved[phash] = "skip"
            return resolved if resolved else None
        except Exception as e:
            logger.opt(exception=True).warning(f"pHash to image_id lookup failed: {e}")
            return None

    def _apply_chunk_phash_outcomes(
        self,
        chunk_outcomes: dict[str, str],
        unpersisted: PHashAnnotationResults | None = None,
    ) -> None:
        """チャンク単位の保存結果を累積ステータスへマージする（未解消の失敗のみ保持、再試行成功で解除）。"""
        for phash, status in chunk_outcomes.items():
            if unpersisted is not None and phash in unpersisted:
                for model_name in unpersisted[phash]:
                    if status == "failed":
                        self._failed_keys.add((phash, model_name))
                    else:
                        self._failed_keys.discard((phash, model_name))
            elif status == "failed":
                self._failed_keys.add((phash, "*"))

            has_outstanding_failure = any(p == phash for p, _ in self._failed_keys)
            prev = self._phash_save_status.get(phash)
            if status == "failed" or has_outstanding_failure:
                self._phash_save_status[phash] = "failed"
                continue
            if prev == "success" and status == "skip":
                continue
            self._phash_save_status[phash] = status

    def _record_failed_image_ids_from_outcomes(self, image_outcomes: object) -> None:
        """image_outcomes から失敗・再試行成功した image_id を記録する (#1559)。"""
        if not isinstance(image_outcomes, dict):
            return
        for raw_id, outcome in image_outcomes.items():
            if not isinstance(raw_id, int):
                continue
            if outcome == "failed":
                self._failed_image_ids.add(raw_id)
            elif outcome == "success":
                self._failed_image_ids.discard(raw_id)

    def _record_phash_save_outcomes(
        self,
        unpersisted: PHashAnnotationResults,
        save_result: AnnotationSaveResult,
    ) -> dict[str, str]:
        """保存結果に基づき各 pHash のステータスを記録し、今回チャンクの判定辞書を返す (#1555, #1559)。"""
        image_outcomes = getattr(save_result, "image_outcomes", None)
        self._record_failed_image_ids_from_outcomes(image_outcomes)

        chunk_outcomes: dict[str, str] = {}
        phash_outcomes = getattr(save_result, "phash_outcomes", None)
        if isinstance(phash_outcomes, dict) and phash_outcomes:
            for phash in unpersisted:
                if phash in phash_outcomes:
                    chunk_outcomes[phash] = phash_outcomes[phash]
            if chunk_outcomes:
                self._apply_chunk_phash_outcomes(chunk_outcomes, unpersisted)
                return chunk_outcomes

        if isinstance(image_outcomes, dict) and image_outcomes:
            resolved = self._resolve_from_image_outcomes(unpersisted, image_outcomes)
            if resolved:
                self._apply_chunk_phash_outcomes(resolved, unpersisted)
                return resolved

        fallback_status = self._fallback_phash_status(save_result)
        for phash in unpersisted:
            chunk_outcomes[phash] = fallback_status
        self._apply_chunk_phash_outcomes(chunk_outcomes, unpersisted)
        return chunk_outcomes

    def _persist_incremental_results(
        self,
        results_chunk: PHashAnnotationResults,
        *,
        allowed_image_ids: set[int] | None = None,
        resolved_allowed_ids: bool = False,
    ) -> tuple[int, int]:
        """完了分のアノテーション結果を逐次DB保存し、二重保存を防ぐ (#1555)。"""
        if self._dry_run or self.db_manager is None:
            return (0, 0)
        self._merge_annotation_results(self._partial_results, results_chunk)
        unpersisted = self._filter_unpersisted_results(results_chunk)
        if not unpersisted:
            return (0, 0)

        batch_image_ids = allowed_image_ids if resolved_allowed_ids else self._resolve_batch_image_ids()
        save_result = AnnotationSaveService(
            annotation_repo=self.db_manager.annotation_repo,
            image_repo=self.db_manager.image_repo,
            model_repo=self.db_manager.model_repo,
            error_record_repo=self.db_manager.error_record_repo,
        ).save_annotation_results(unpersisted, allowed_image_ids=batch_image_ids)

        chunk_outcomes = self._record_phash_save_outcomes(unpersisted, save_result)
        persisted_subset: PHashAnnotationResults = PHashAnnotationResults(
            {
                phash: models
                for phash, models in unpersisted.items()
                if chunk_outcomes.get(phash) != "failed"
            }
        )
        self._mark_results_persisted(persisted_subset)
        newly_saved = {phash for phash in persisted_subset if chunk_outcomes.get(phash) == "success"}
        if not newly_saved and save_result.success_count > 0:
            newly_saved = set(persisted_subset.keys())
        if newly_saved:
            self._persisted_phashes.update(newly_saved)
            AnnotationWorker._unconsumed_persisted_phashes.update(newly_saved)
            self.partial_results_persisted.emit(set(newly_saved))
        self._incremental_save_call_count += 1
        self._last_save_counts = (save_result.success_count, save_result.skip_count)
        if save_result.success_count > 0:
            self._results_saved = True
        return save_result.success_count, save_result.skip_count

    def _build_stage_model_inputs(self) -> list[StageModelInput]:
        """選択モデルを registry 解決して StageModelInput 列に変換する (Issue #805)。

        registry に無い litellm_model_id は capability 不明扱い (ANNOTATE ステージ) に
        縮退する。registry 取得失敗時は空リストを返し、ステージ表示を諦める
        (進捗本体は別途報告されるため annotation は継続)。

        Returns:
            選択順の StageModelInput リスト。
        """
        try:
            model_info_list = self.model_registry.get_available_models()
        except Exception as exc:
            logger.warning(f"ステージ進捗用モデル情報の取得に失敗: {exc}")
            return []
        info_map = {(info.litellm_model_id or info.name): info for info in model_info_list}
        inputs: list[StageModelInput] = []
        for model_id in self.litellm_model_ids:
            info = info_map.get(model_id)
            # key は一意な litellm_model_id を使う (同一 info.name へ解決する別ルートを
            # 取り違えないため、Codex P2)。表示名 model_name は重複し得る。
            if info is None:
                inputs.append(StageModelInput(model_id, model_id, "", [], False))
            else:
                inputs.append(
                    StageModelInput(
                        model_id, info.name, info.provider, list(info.capabilities), info.requires_api_key
                    )
                )
        return inputs

    def _emit_stage_progress(
        self,
        stage_inputs: list[StageModelInput],
        *,
        processed_count: int,
        finished: bool = False,
        completed_keys: set[str] | None = None,
        errored_keys: set[str] | None = None,
        progress_unknown: bool = False,
    ) -> None:
        """ステージ別進捗を構築して signal で通知する (Issue #805)。"""
        if not stage_inputs:
            return
        stages: list[StageProgress] = build_stage_progress(
            stage_inputs,
            processed_count=processed_count,
            total_count=len(self.image_paths),
            finished=finished,
            completed_keys=completed_keys,
            errored_keys=errored_keys,
            progress_unknown=progress_unknown,
        )
        self.stage_progress_updated.emit(stages)

    @staticmethod
    def _stage_errored_model_keys(results: PHashAnnotationResults) -> set[str]:
        """result.error を持つモデルキー集合を返す (Issue #805 / Codex P2)。

        例外を投げない L1 エラー (provider/model の result_error) を持つモデルを
        ステージ表示で失敗扱いにするために使う。結果のモデルキーは registry key
        SSoT (= litellm_model_id) であり ``StageModelInput.key`` と一致する。

        Args:
            results: phash → model_key → UnifiedResult のマッピング。

        Returns:
            error フィールドが立っているモデルキーの集合。
        """
        errored: set[str] = set()
        for annotations in results.values():
            for model_key, unified_result in annotations.items():
                if AnnotationWorker._extract_field(unified_result, "error"):
                    errored.add(model_key)
        return errored

    def _resolve_local_model_ids(self) -> set[str]:
        """選択モデルのうち受付判定の対象 (ローカル ML) とするモデル ID を返す (ADR 0109)。

        API キーを要するモデル (WebAPI) は RAM / VRAM をほぼ消費しないため対象外。
        registry に無いモデルや registry 取得失敗時は、保守的にローカル扱いにする。
        """
        try:
            model_info_list = self.model_registry.get_available_models()
            info_map = {(info.litellm_model_id or info.name): info for info in model_info_list}
        except Exception as exc:
            logger.warning(f"受付判定用のモデル種別を取得できないため全モデルをローカル扱いにします: {exc}")
            return set(self.litellm_model_ids)
        local_ids: set[str] = set()
        for model_id in self.litellm_model_ids:
            info = info_map.get(model_id)
            if info is None or info.requires_api_key is not True:
                local_ids.add(model_id)
        return local_ids

    def _select_targets_for_model(
        self,
        litellm_model_id: str,
        phash_list: list[str] | None,
    ) -> _ModelTargets:
        """モデルに渡す画像パスと pHash、保存先の限定を返す。

        ``skip_completed_on_rerun`` が有効なら、同じモデルの結果が既にある画像を外す
        (ADR 0109)。無効時や判定できない場合は全画像を返す。
        """
        everything = _ModelTargets(self.image_paths, phash_list)
        if not self._execution_policy.settings.skip_completed_on_rerun:
            return everything
        # pHash 経由の対応 (_path_to_image_id) は同じ pHash の別画像を区別できないため、
        # パスから image_id を直接引く。
        try:
            path_to_id = self.db_manager.image_repo.get_image_ids_by_filepaths(self.image_paths)
        except SQLAlchemyError as exc:
            logger.warning(f"完了済み判定に失敗したため全画像を対象にします: {litellm_model_id}: {exc}")
            return everything
        if not isinstance(path_to_id, dict):
            return everything
        path_ids = [
            (path, image_id if isinstance(image_id := path_to_id.get(path), int) else None)
            for path in self.image_paths
        ]
        known_ids = [image_id for _path, image_id in path_ids if image_id is not None]
        if not known_ids:
            return everything
        try:
            completed_ids = self.db_manager.image_repo.get_image_ids_with_model_annotations(
                known_ids, litellm_model_id
            )
        except SQLAlchemyError as exc:
            logger.warning(f"完了済み判定に失敗したため全画像を対象にします: {litellm_model_id}: {exc}")
            return everything
        if not isinstance(completed_ids, set) or not completed_ids:
            return everything
        keep = [index for index, (_path, image_id) in enumerate(path_ids) if image_id not in completed_ids]
        paths = [self.image_paths[index] for index in keep]
        phashes = [phash_list[index] for index in keep] if phash_list is not None else None
        save_scope = {image_id for index in keep if (image_id := path_ids[index][1]) is not None}
        logger.info(
            f"完了済みの画像を推論から除外: model={litellm_model_id}, "
            f"除外={len(self.image_paths) - len(paths)}件, 対象={len(paths)}件"
        )
        return _ModelTargets(paths, phashes, save_scope)

    def _wait_for_memory(self, litellm_model_id: str) -> AdmissionDecision:
        """空きメモリが安全余裕を超えるまで待ち、受付または見送りの判定を返す (ADR 0109)。"""
        waiting_logged = False

        def on_wait(decision: AdmissionDecision, remaining_sec: float) -> None:
            nonlocal waiting_logged
            if not waiting_logged:
                logger.info(
                    f"空きメモリ不足のため実行を待機: model={litellm_model_id}, {decision.shortage_text()}"
                )
                waiting_logged = True
            self._report_annotation_phase(
                AnnotationPhase.WAITING_FOR_MEMORY,
                note=(
                    f"{litellm_model_id}: {decision.shortage_text()}。"
                    f"空きの回復を待っています (残り {int(remaining_sec)}秒)"
                ),
            )

        return self._execution_policy.wait_for_admission(
            check_cancel=self._check_cancellation,
            on_wait=on_wait,
        )

    def _record_memory_skip(
        self,
        litellm_model_id: str,
        message: str,
        model_errors: list[ModelErrorDetail],
        target_paths: list[str],
    ) -> None:
        """メモリ不足で実行を見送ったモデルを error_records と summary に記録する (ADR 0109)。

        記録は推論するはずだった画像だけに付ける (完了済みとして外した画像は失敗扱いにしない)。
        """
        logger.warning(f"モデルの実行を見送りました: model={litellm_model_id}, {message}")
        self._execution_notes.append(f"{litellm_model_id}: {message}")
        # pHash 経由の対応は同じ pHash の別画像を区別できないため、パスから image_id を直接引く。
        try:
            resolved = self.db_manager.image_repo.get_image_ids_by_filepaths(target_paths)
        except SQLAlchemyError as exc:
            logger.warning(f"見送り記録の image_id 解決に失敗 (file_path で記録): {exc}")
            resolved = {}
        path_to_id = resolved if isinstance(resolved, dict) else {}
        for image_path in target_paths:
            model_errors.append(
                ModelErrorDetail(
                    model_name=litellm_model_id,
                    image_path=Path(image_path).name,
                    error_message=message,
                    error_type=MEMORY_SKIP_ERROR_TYPE,
                    raw_image_path=str(image_path),
                    error_code=MEMORY_SKIP_ERROR_TYPE,
                )
            )
            try:
                self.db_manager.save_error_record(
                    operation_type=self._OPERATION_TYPE,
                    error_type=MEMORY_SKIP_ERROR_TYPE,
                    error_message=message,
                    image_id=image_id if isinstance(image_id := path_to_id.get(image_path), int) else None,
                    file_path=image_path,
                    model_name=litellm_model_id,
                )
            except Exception as save_error:
                logger.error(f"エラーレコード保存失敗: {image_path}, {save_error}")

    def _note_execution_device(self, litellm_model_id: str, results: PHashAnnotationResults) -> None:
        """実際の実行先が CPU と分かったモデルを進捗とサマリーに出す (ADR 0109)。

        実行先は lib が記録するモデル (現状 TensorFlow 系) でだけ取れる。取れないモデルは何も出さない。
        """
        device: str | None = None
        for annotations in results.values():
            candidate = self._extract_field(annotations.get(litellm_model_id), "execution_device")
            if isinstance(candidate, str) and candidate:
                device = candidate
                break
        if device is None:
            runner_device = self.annotation_runner.get_execution_device(litellm_model_id)
            device = runner_device if isinstance(runner_device, str) and runner_device else None
        if device != "cpu":
            return
        note = f"{litellm_model_id}: CPU で実行しました"
        self._execution_notes.append(note)
        self._report_annotation_phase(AnnotationPhase.RUNNING, note=note)

    @staticmethod
    def _has_memory_error(results: PHashAnnotationResults, litellm_model_id: str) -> bool:
        """結果に lib のメモリ不足 (OUT_OF_MEMORY / INSUFFICIENT_MEMORY) があるか。"""
        return any(
            is_memory_error_code(
                AnnotationWorker._extract_field(annotations.get(litellm_model_id), "error_code")
            )
            for annotations in results.values()
        )

    def _persist_model_results(
        self,
        model_results: PHashAnnotationResults,
        model_errors: list[ModelErrorDetail],
        targets: _ModelTargets,
    ) -> None:
        """1 モデル分の結果を即時保存する。保存失敗は再推論せず summary に記録する (#1551)。"""
        try:
            if targets.save_scope is None:
                self._persist_incremental_results(model_results)
            else:
                self._persist_incremental_results(
                    model_results, allowed_image_ids=targets.save_scope, resolved_allowed_ids=True
                )
        except Exception as persist_error:
            logger.opt(exception=True).error(
                f"アノテーション結果のDB保存に失敗しました (推論成功後のため再推論はスキップ): {persist_error}"
            )
            for path in targets.paths:
                model_errors.append(
                    ModelErrorDetail(
                        model_name="db_persistence",
                        stage="db_persistence",
                        error_type=type(persist_error).__name__,
                        error_message=f"DB保存失敗: {persist_error}",
                        image_path=Path(path).name,
                        raw_image_path=str(path),
                    )
                )

    def _record_model_call_exception(
        self,
        litellm_model_id: str,
        error: Exception,
        target_paths: list[str],
        model_errors: list[ModelErrorDetail],
    ) -> None:
        """lib 呼び出しが例外で抜けたモデルを L2 として記録する (ADR 0033 Decision 2/4)。"""
        logger.opt(exception=True).error(f"モデル {litellm_model_id} でエラー: {error}")
        self._save_error_records(
            error,
            target_paths,
            model_name=litellm_model_id,
            error_type=self._ERROR_TYPE_L2,
        )
        # NOTE: ModelErrorDetail.model_name はサマリー表示用ラベルとして litellm_model_id 値を
        # そのまま入れる (登録 ID と一致するためユーザーが models list の結果と照合可能)。
        for image_path in target_paths:
            model_errors.append(
                ModelErrorDetail(
                    model_name=litellm_model_id,
                    image_path=Path(image_path).name,
                    error_message=str(error),
                    error_type=self._ERROR_TYPE_L2,
                    raw_image_path=str(image_path),
                )
            )

    def _run_annotation(self) -> tuple[PHashAnnotationResults, list[ModelErrorDetail]]:
        """選択順にモデルを 1 つずつ実行し、モデルごとに結果を保存する (ADR 0109)。

        各モデルについて (1) ローカル ML なら受付判定と待機、(2) そのモデルだけで lib を呼ぶ、
        (3) 結果を即時保存、(4) メモリ不足が返ったら残りを続けるかを同じ判定で決める、の順に進む。
        中止はモデルの境目と待機中に効き、完了済みモデルの結果は保存済みのまま残る。

        Returns:
            (マージされたアノテーション結果, モデルエラー詳細リスト) のタプル。
        """
        total_models = len(self.litellm_model_ids)
        if total_models == 0:
            logger.debug("選択モデルなし: アノテーション実行をスキップ")
            return PHashAnnotationResults(), []

        state = _ModelLoopState(
            phash_list=self._build_phash_list_for_current_paths(),
            local_model_ids=self._resolve_local_model_ids(),
        )
        logger.debug(
            f"モデル単位実行開始: {total_models}モデル = {self.litellm_model_ids}, "
            f"受付判定対象={sorted(state.local_model_ids)}"
        )

        # Issue #805: per-model 完了/失敗を一意キー (litellm_model_id) で追跡する。
        # 未起動モデルを 100% と誤表示しないよう processed_count=0 で出し、完了は
        # completed_keys 経由で 100% にする (Codex P2)。
        stage_inputs = self._build_stage_model_inputs()
        self._init_model_run_states(stage_inputs)
        self._emit_stage_progress(stage_inputs, processed_count=0, progress_unknown=True)

        for model_idx, litellm_model_id in enumerate(self.litellm_model_ids):
            self._check_cancellation()
            # #1682: モデルの境目ごとに「何番目のモデルを実行中か」を確定進捗として通知する。
            # 最後のモデルの完了は直後の SAVING 通知が運ぶため、ここでは開始時だけ通知する。
            self._set_model_run_status(litellm_model_id, ModelRunStatus.RUNNING)
            self._report_annotation_phase(AnnotationPhase.RUNNING)
            self._run_single_model(model_idx, litellm_model_id, state)
            self._finish_model_run_state(litellm_model_id, state)
            self._emit_model_stage_progress(stage_inputs, state.completed_keys, state.errored_keys)

        self._check_cancellation()
        logger.debug(f"モデル単位実行完了: 最終結果={len(state.merged_results)}件")
        return state.merged_results, state.model_errors

    def _init_model_run_states(self, stage_inputs: list[StageModelInput]) -> None:
        """選択順に全モデルを「待機中」で登録する (#1682)。"""
        names = {model.key: model.model_name or model.key for model in stage_inputs}
        self._model_run_states = {
            model_id: ModelRunState(model_id, names.get(model_id, model_id))
            for model_id in self.litellm_model_ids
        }

    def _set_model_run_status(
        self, litellm_model_id: str, status: ModelRunStatus, failed_images: int = 0
    ) -> None:
        """1 モデルの状態を更新する (#1682)。未登録のモデルは表示名を ID で補う。"""
        current = self._model_run_states.get(litellm_model_id)
        name = current.display_name if current is not None else litellm_model_id
        self._model_run_states[litellm_model_id] = ModelRunState(
            litellm_model_id, name, status, failed_images
        )

    def _finish_model_run_state(self, litellm_model_id: str, state: _ModelLoopState) -> None:
        """1 モデルの終了を完了 / 失敗として確定する (#1682)。

        lib が例外を投げた・メモリ不足で見送った・結果にエラーを含んだモデルを失敗とし、
        失敗した画像数 (重複除去) を併せて記録する。
        """
        if litellm_model_id in state.errored_keys:
            failed_images = {
                error.raw_image_path or error.image_path
                for error in state.model_errors
                if error.model_name == litellm_model_id
            }
            self._set_model_run_status(litellm_model_id, ModelRunStatus.FAILED, len(failed_images))
        else:
            self._set_model_run_status(litellm_model_id, ModelRunStatus.COMPLETED)

    def _settle_running_model_states(self, status: ModelRunStatus) -> None:
        """中止・失敗の終端で「実行中」のまま残ったモデルを確定状態へ寄せる (#1682)。"""
        for model_id, run_state in list(self._model_run_states.items()):
            if run_state.status is ModelRunStatus.RUNNING:
                self._set_model_run_status(model_id, status)

    def _admit_model(self, litellm_model_id: str, target_paths: list[str], state: _ModelLoopState) -> bool:
        """ローカル ML モデルの受付判定。見送る場合は理由を記録して False を返す。"""
        if litellm_model_id not in state.local_model_ids:
            return True
        if state.memory_exhausted:
            self._record_memory_skip(
                litellm_model_id,
                "前のモデルでメモリ不足が発生し、空きが回復しなかったため実行を見送りました",
                state.model_errors,
                target_paths,
            )
            return False
        decision = self._wait_for_memory(litellm_model_id)
        self._resume_running_after_wait()
        if not decision.admitted:
            self._record_memory_skip(
                litellm_model_id,
                f"空きメモリが回復しなかったため実行を見送りました ({decision.shortage_text()}、"
                f"{int(decision.waited_sec)}秒待機)",
                state.model_errors,
                target_paths,
            )
            return False
        return True

    def _resume_running_after_wait(self) -> None:
        """待機表示から実行中表示へ戻す。待機しなかった場合は進捗を重ねて出さない。"""
        if self._annotation_phase is AnnotationPhase.WAITING_FOR_MEMORY:
            self._report_annotation_phase(AnnotationPhase.RUNNING)

    def _run_single_model(self, model_idx: int, litellm_model_id: str, state: _ModelLoopState) -> None:
        """1 モデルを対象選択 → 受付判定 → 推論 → 即時保存 → メモリ不足後の継続判定まで進める。"""
        # 完了済みの判定を受付判定より先に行い、推論不要のモデルで待機・見送りを起こさない。
        targets = self._select_targets_for_model(litellm_model_id, state.phash_list)
        target_paths = targets.paths
        if not target_paths:
            self._execution_notes.append(f"{litellm_model_id}: 全画像に結果があるため実行を省略しました")
            state.completed_keys.add(litellm_model_id)
            self._completed_model_count += 1
            return

        if not self._admit_model(litellm_model_id, target_paths, state):
            state.errored_keys.add(litellm_model_id)
            return

        logger.debug(
            f"モデル実行開始: {litellm_model_id} ({model_idx + 1}/{len(self.litellm_model_ids)}), "
            f"対象画像数={len(target_paths)}"
        )
        try:
            model_results = self.annotation_runner.execute_annotation(
                image_paths=target_paths,
                litellm_model_ids=[litellm_model_id],
                phash_list=targets.phashes,
            )
            valid_model_results = self._collect_valid_model_results(
                model_results,
                {litellm_model_id},
                state.model_errors,
            )
            target_phash_to_path = (
                dict(zip(targets.phashes, targets.paths, strict=True))
                if targets.phashes is not None
                else None
            )
            self._collect_l1_model_errors(valid_model_results, state.model_errors, target_phash_to_path)
            self._merge_annotation_results(state.merged_results, valid_model_results)
        except CancellationError:
            logger.info(f"モデル {litellm_model_id} のアノテーション処理がキャンセルされました")
            raise
        except Exception as e:
            state.errored_keys.add(litellm_model_id)
            # エラーでも次のモデルに進む (部分的成功を許容)
            self._record_model_call_exception(litellm_model_id, e, target_paths, state.model_errors)
            return

        # モデルごとに即時保存し、後続モデルの中止・メモリ不足・プロセス終了でも残す。
        if targets.save_scope is not None:
            self._model_save_scopes[litellm_model_id] = targets.save_scope
        self._persist_model_results(valid_model_results, state.model_errors, targets)
        self._completed_model_count += 1
        if any(litellm_model_id in annotations for annotations in valid_model_results.values()):
            self._inferred_model_ids.add(litellm_model_id)
        state.errored_keys.update(self._stage_errored_model_keys(valid_model_results))
        if any(litellm_model_id in annotations for annotations in valid_model_results.values()):
            state.completed_keys.add(litellm_model_id)
        self._note_execution_device(litellm_model_id, valid_model_results)
        self._decide_after_memory_error(model_idx, litellm_model_id, valid_model_results, state)
        logger.debug(f"モデル実行完了: {litellm_model_id}, 結果={len(model_results)}件")

    def _decide_after_memory_error(
        self,
        model_idx: int,
        litellm_model_id: str,
        model_results: PHashAnnotationResults,
        state: _ModelLoopState,
    ) -> None:
        """メモリ不足が返ったら、残りのローカル ML モデルを続けるかを受付判定で決める (ADR 0109)。"""
        if litellm_model_id not in state.local_model_ids:
            return
        if not self._has_memory_error(model_results, litellm_model_id):
            return
        remaining = self.litellm_model_ids[model_idx + 1 :]
        if not any(model_id in state.local_model_ids for model_id in remaining):
            return
        logger.warning(
            f"メモリ不足の結果を受信: model={litellm_model_id}。残りのモデルの実行可否を判定します"
        )
        decision = self._wait_for_memory(litellm_model_id)
        self._resume_running_after_wait()
        if not decision.admitted:
            state.memory_exhausted = True
            self._execution_notes.append(
                f"{litellm_model_id} の後: メモリ不足から空きが回復しなかったため、"
                "残りのローカルモデルを見送りました"
            )

    def _emit_model_stage_progress(
        self,
        stage_inputs: list[StageModelInput],
        completed_keys: set[str],
        errored_keys: set[str],
    ) -> None:
        """モデル 1 つの完了・失敗・見送りを反映したステージ別進捗を通知する。

        未起動モデルは completed_keys に無いため 0% のまま (false 100% を出さない)。
        """
        self._emit_stage_progress(
            stage_inputs,
            processed_count=0,
            completed_keys=completed_keys,
            errored_keys=errored_keys,
            progress_unknown=True,
        )

    def execute(self) -> AnnotationExecutionResult:
        """アノテーション処理実行

        AnnotationRunner経由でビジネスロジックを実行し、
        進捗管理とキャンセル処理を担当する。

        Returns:
            AnnotationExecutionResult: サマリー付きアノテーション結果

        Raises:
            Exception: アノテーション実行エラー
        """
        logger.info(
            f"アノテーション処理開始 - {len(self.image_paths)}画像, {len(self.litellm_model_ids)}モデル"
        )

        self._report_annotation_phase(AnnotationPhase.PREPARING)
        self._results_saved = False
        self._persisted_keys.clear()
        self._persisted_phashes.clear()
        self._failed_keys.clear()
        self._partial_results = PHashAnnotationResults()
        self._incremental_save_call_count = 0
        self._last_save_counts = (0, 0)
        self._phash_save_status.clear()
        self._failed_image_ids.clear()
        self._excluded_count = 0
        self._execution_notes = []
        self._completed_model_count = 0
        self._inferred_model_ids = set()
        self._model_save_scopes = {}
        self._model_run_states = {}

        # Issue #803 (Codex P1): dry-run は実推論・送信・DB保存を一切行わず件数のみ算出する。
        # RunSettings 契約は「実際に推論せずジョブ件数・推定コストだけを検証する」であり、
        # 有料 WebAPI 呼び出しや preflight 副作用を発生させてはならない。最終保存だけの
        # スキップでは不十分なため、推論前にここで短絡する。
        if self._dry_run:
            logger.info(
                "dry-run: 推論・送信・DB保存をスキップし件数のみ算出 "
                f"({len(self.image_paths)}画像 × {len(self.litellm_model_ids)}モデル)"
            )
            self._annotation_result_summary = "ドライラン: 推論・結果保存は実行していません"
            self._report_annotation_phase(AnnotationPhase.COMPLETED)
            return AnnotationExecutionResult(
                results=PHashAnnotationResults(),
                total_images=len(self.image_paths),
                models_used=list(self.litellm_model_ids),
                is_dry_run=True,
                excluded_count=self._excluded_count,
            )

        try:
            # Phase 0: refusal 送信前 filter (5%)
            # ADR 0023 Phase 1.5 (Issue #42, Codex P2 r3209342204): refusal filter
            # は WebAPI モデル選択時のみ適用、Worker 内で async 実行 (GUI freeze
            # 回避)。バッチ resolve で N+1 クエリも解消。filter 後の件数を以後の
            # progress total_count として使う。
            self._refresh_input_phash_cache()

            self._check_cancellation()
            preflight_errors = self._apply_refusal_prefilter()

            # Phase 1: アノテーション実行(5-90%)
            self._check_cancellation()

            merged_results, model_errors = self._run_annotation()
            model_errors = preflight_errors + model_errors

            # Phase 2: DB保存(90-95%)
            self._report_annotation_phase(AnnotationPhase.SAVING)
            self._check_cancellation()

            db_save_success, db_save_skip, image_summaries, phash_to_filename = (
                self._save_results_to_database(merged_results)
            )
            self._results_saved = True

            model_statistics = self._build_model_statistics(merged_results)
            self._annotation_result_summary = (
                f"保存 {db_save_success}件 / 保存スキップ {db_save_skip}件 / エラー {len(model_errors)}件"
            )
            self._report_annotation_phase(AnnotationPhase.COMPLETED)
            AnnotationWorker._unconsumed_persisted_phashes.difference_update(self._persisted_phashes)

            failed_save_paths = self._build_failed_save_paths(phash_to_filename)
            logger.info(f"アノテーション処理完了: {len(merged_results)}件の結果")
            return AnnotationExecutionResult(
                results=merged_results,
                total_images=len(self.image_paths),
                models_used=list(self.litellm_model_ids),
                db_save_success=db_save_success,
                db_save_skip=db_save_skip,
                model_errors=model_errors,
                image_summaries=image_summaries,
                model_statistics=model_statistics,
                phash_to_filename=phash_to_filename,
                total_processing_time_sec=0.0,
                is_dry_run=False,
                excluded_count=self._excluded_count,
                failed_save_paths=failed_save_paths,
                execution_notes=list(self._execution_notes),
            )

        except CancellationError:
            if self._partial_results and not self._dry_run:
                try:
                    self._persist_respecting_save_scopes(
                        self._partial_results, self._resolve_batch_image_ids()
                    )
                except Exception as save_error:
                    logger.warning(f"キャンセル時の部分結果保存に失敗: {save_error}")
            if self._persisted_phashes:
                AnnotationWorker._unconsumed_persisted_phashes.update(self._persisted_phashes)
                self.partial_results_persisted.emit(set(self._persisted_phashes))
            # ADR 0109: 中止はモデルの境目で効き、完了したモデルの結果は保存済みで残る。
            self._annotation_result_summary = self._canceled_summary()
            self._settle_running_model_states(ModelRunStatus.WAITING)
            self._report_annotation_phase(AnnotationPhase.CANCELED)
            logger.info("アノテーション処理がキャンセルされました")
            raise

        except Exception as e:
            self._settle_running_model_states(ModelRunStatus.FAILED)
            self._report_annotation_phase(AnnotationPhase.FAILED)
            logger.opt(exception=True).error(f"アノテーション処理エラー: {e}")
            self._save_error_records(e, self.image_paths, model_name=None, error_type=self._ERROR_TYPE_L3)
            self._error_already_recorded = True
            raise

    def _canceled_summary(self) -> str:
        """中止時の終端表示。保存を確認できたモデルだけを「保存済み」と表示する (ADR 0109)。"""
        persisted_models = {model for _key, model in self._persisted_keys}
        unsaved = sorted(self._inferred_model_ids - persisted_models)
        if not unsaved:
            return f"中止しました。完了した {self._completed_model_count}モデルの結果は保存済みです"
        return (
            f"中止しました。完了した {self._completed_model_count}モデルのうち "
            f"{len(unsaved)}モデル ({', '.join(unsaved)}) の結果を保存できませんでした"
        )

    def _apply_refusal_prefilter(self) -> list[ModelErrorDetail]:
        """refusal を持つ画像を `self.image_paths` から除外する (Worker 内実行版)。

        ADR 0023 Phase 1.5 (Issue #42, Codex P2 r3209342204): GUI スレッド上で
        N+1 クエリを発行しないよう、Worker 内で実行する設計に変更。filter は
        WebAPI モデル選択時のみ適用し、registry lookup 失敗時は filter skip して
        annotation を続行する (graceful degradation)。
        WebAPI モデル選択時は refusal + rating prefilter を順次適用する。

        副作用: `self.image_paths` を filter 結果で in-place 置換する。
        """
        try:
            should_filter = selection_includes_webapi_model(self.litellm_model_ids, self.model_registry)
        except Exception as exc:
            logger.opt(exception=True).warning(
                f"Model registry lookup failed; refusal prefilter を skip して annotation 続行: {exc}"
            )
            should_filter = False

        if not should_filter:
            logger.debug(
                "refusal filter スキップ (WebAPI 不在 or registry lookup 失敗): "
                f"litellm_model_ids={self.litellm_model_ids}"
            )
            return []

        save_service = AnnotationSaveService(
            annotation_repo=self.db_manager.annotation_repo,
            image_repo=self.db_manager.image_repo,
            model_repo=self.db_manager.model_repo,
            error_record_repo=self.db_manager.error_record_repo,
        )
        original_count = len(self.image_paths)
        try:
            # refusal filter は rating ゲートと独立 (Issue #803 Codex P2)。過去に provider が
            # 拒否した画像 (SAFETY_REFUSAL / EMPTY_ANNOTATION) の再送・API 浪費を防ぐため、
            # rating ゲートの ON/OFF に関わらず常に適用する。
            filtered_image_paths = save_service.filter_refused_image_paths(self.image_paths)

            # Issue #803: rating ゲート無効時は X/XXX rating + moderation preflight のみスキップ。
            if not self._rating_gate:
                self.image_paths = filtered_image_paths
                excluded = original_count - len(self.image_paths)
                self._excluded_count = excluded
                if excluded > 0:
                    logger.info(
                        f"prefilter 適用 (rating ゲート無効): {original_count}件 → "
                        f"{len(self.image_paths)}件 (refusal 除外のみ: {excluded}件)"
                    )
                else:
                    logger.debug(
                        "rating ゲート無効 (run_options.rating_gate=False): "
                        "rating/moderation preflight をスキップ"
                    )
                return []

            rating_filtered_paths = save_service.filter_excluded_by_rating(filtered_image_paths)
            preflight_service = ModerationPreflightService(
                image_repo=self.db_manager.image_repo,
                model_repo=self.db_manager.model_repo,
                error_record_repo=self.db_manager.error_record_repo,
                annotation_save_service=save_service,
                config_service=self.db_manager.config_service,
                moderation_runner=build_annotation_runner_runner(self.annotation_runner.execute_annotation),
            )
            preflight_result = preflight_service.apply(rating_filtered_paths)
            self.image_paths = preflight_result.allowed_paths
        except Exception as exc:
            logger.opt(exception=True).warning(
                f"refusal filter 実行失敗; filter skip して annotation 続行: {exc}"
            )
            return []

        excluded = original_count - len(self.image_paths)
        self._excluded_count = excluded
        if excluded > 0:
            logger.info(
                f"prefilter 適用: {original_count}件 → {len(self.image_paths)}件 "
                f"(refusal + rating 除外: {excluded}件)"
            )
        return [
            ModelErrorDetail(
                model_name=MODERATION_LITELLM_MODEL_ID,
                image_path=Path(skip.image_path).name,
                error_message=skip.message,
                error_type=skip.reason,
                raw_image_path=str(skip.image_path),
            )
            for skip in preflight_result.skipped
        ]

    def _save_results_to_database(
        self, results: PHashAnnotationResults
    ) -> tuple[int, int, list[ImageResultSummary], dict[str, str]]:
        """アノテーション結果をDBに保存

        Args:
            results: PHashAnnotationResults (phash → model_name → UnifiedResult)

        Returns:
            (DB保存成功件数, スキップ件数, 画像ごとの結果概要リスト, phash→ファイル名マップ) のタプル。
        """
        # #633: 保存対象をこのバッチで実際に処理した image_id 集合に限定する
        # (同一 pHash の未選択別版へ結果を書き込み汚染しないため)。
        unpersisted = self._filter_unpersisted_results(results)
        if unpersisted:
            self._persist_respecting_save_scopes(unpersisted, self._resolve_batch_image_ids())
        elif self._incremental_save_call_count == 0:
            allowed_image_ids = self._resolve_batch_image_ids()
            save_result = AnnotationSaveService(
                annotation_repo=self.db_manager.annotation_repo,
                image_repo=self.db_manager.image_repo,
                model_repo=self.db_manager.model_repo,
                error_record_repo=self.db_manager.error_record_repo,
            ).save_annotation_results(results, allowed_image_ids=allowed_image_ids)
            self._last_save_counts = (save_result.success_count, save_result.skip_count)
            self._record_phash_save_outcomes(results, save_result)

        if self._incremental_save_call_count <= 1:
            success_count, skip_count = self._last_save_counts
        else:
            success_count = sum(1 for status in self._phash_save_status.values() if status == "success")
            skip_count = sum(1 for status in self._phash_save_status.values() if status == "skip")

        # GUIサマリー用: phash→ファイル名マップを構築 (#633: 別版で複数 image_id になり得る)
        phash_to_image_ids = self.db_manager.image_repo.find_image_ids_by_phashes_multi(set(results.keys()))
        phash_to_filename = self._build_phash_to_filename_map(phash_to_image_ids)

        # 画像ごとの結果概要（DB登録済みのもののみ）。サマリーは pHash 単位 1 行のため、
        # 別版で複数 image_id があっても代表ファイル名 1 件を表示する。
        image_summaries: list[ImageResultSummary] = [
            self._build_image_summary(phash, phash_to_filename, annotations)
            for phash, annotations in results.items()
            if phash_to_image_ids.get(phash)
        ]

        total_count = success_count + skip_count
        logger.info(f"DB保存完了: {success_count}/{total_count}件成功")
        return success_count, skip_count, image_summaries, phash_to_filename

    def _persist_respecting_save_scopes(
        self, results: PHashAnnotationResults, batch_image_ids: set[int] | None
    ) -> None:
        """保存の再試行 (最終保存・中止時) で、完了済みを外したモデルは推論した画像だけに保存する (ADR 0109)。"""
        unscoped, scoped = self._split_by_save_scope(results)
        if unscoped:
            self._persist_incremental_results(
                unscoped,
                allowed_image_ids=batch_image_ids,
                resolved_allowed_ids=True,
            )
        for model_name, chunk in scoped.items():
            self._persist_incremental_results(
                chunk,
                allowed_image_ids=self._model_save_scopes[model_name],
                resolved_allowed_ids=True,
            )

    def _split_by_save_scope(
        self, results: PHashAnnotationResults
    ) -> tuple[PHashAnnotationResults, dict[str, PHashAnnotationResults]]:
        """保存先を限定するモデル (ADR 0109) の結果を、モデルごとの塊に分けて返す。"""
        unscoped: PHashAnnotationResults = PHashAnnotationResults()
        scoped: dict[str, PHashAnnotationResults] = {}
        for phash, annotations in results.items():
            for model_name, unified_result in annotations.items():
                if model_name in self._model_save_scopes:
                    chunk = scoped.setdefault(model_name, PHashAnnotationResults())
                    chunk.setdefault(phash, {})[model_name] = unified_result
                else:
                    unscoped.setdefault(phash, {})[model_name] = unified_result
        return unscoped, scoped

    def _build_image_id_to_path_map(self) -> dict[int, str]:
        """現在の image_paths から image_id → パスの逆引き辞書を構築する。"""
        path_to_image_id: dict[str, int] = dict(self._path_to_image_id)
        try:
            resolved_ids = self.db_manager.image_repo.get_image_ids_by_filepaths(self.image_paths)
            if isinstance(resolved_ids, dict):
                for p, iid in resolved_ids.items():
                    if isinstance(iid, int):
                        path_to_image_id[p] = iid
        except Exception as exc:
            logger.debug(f"get_image_ids_by_filepaths failed during failed_save_paths build: {exc}")
        return {iid: path for path, iid in path_to_image_id.items()}

    def _resolve_covered_failed_phashes(self, covered_phashes: set[str]) -> set[str]:
        """_failed_image_ids でカバー済みの失敗 pHash 集合を補完する。"""
        if covered_phashes or not self._failed_image_ids or self.db_manager is None:
            return covered_phashes
        try:
            phash_to_ids = self.db_manager.image_repo.find_image_ids_by_phashes_multi(
                {p for p, s in self._phash_save_status.items() if s == "failed"}
            )
            if isinstance(phash_to_ids, dict):
                for ph, ids in phash_to_ids.items():
                    if isinstance(ids, list) and any(iid in self._failed_image_ids for iid in ids):
                        covered_phashes.add(ph)
        except Exception as exc:
            logger.debug(f"find_image_ids_by_phashes_multi failed during failed_save_paths: {exc}")
        return covered_phashes

    def _build_failed_save_paths(self, phash_to_filename: dict[str, str]) -> list[str]:
        """保存失敗した画像を再ステージング用のパスまたはID一覧へ変換する (#1559, Codex P2 #4533605305)。"""
        id_to_path = self._build_image_id_to_path_map()
        failed_paths: list[str] = []
        covered_phashes: set[str] = set()

        for iid in sorted(self._failed_image_ids):
            path_or_id = str(id_to_path.get(iid, iid))
            if path_or_id not in failed_paths:
                failed_paths.append(path_or_id)
            mapped_path = id_to_path.get(iid)
            ph = self._path_to_phash.get(mapped_path) if mapped_path else None
            if ph is not None:
                covered_phashes.add(ph)

        covered_phashes = self._resolve_covered_failed_phashes(covered_phashes)
        for phash, status in self._phash_save_status.items():
            if status == "failed" and phash not in covered_phashes:
                candidate = str(self._phash_to_input_path.get(phash) or phash_to_filename.get(phash, phash))
                if candidate not in failed_paths:
                    failed_paths.append(candidate)

        return failed_paths

    def _resolve_batch_image_ids(self) -> set[int] | None:
        """このバッチの image_paths を DB 上の image_id 集合に解決する (#633)。

        annotation 保存の fan-out をバッチ内画像へ限定するために使う。解決に失敗した
        場合は None を返し、save 側は pHash ごと先頭 1 件のみ保存する安全側挙動になる。

        Returns:
            バッチに対応する image_id 集合。解決不能時は None。
        """
        try:
            path_to_image_id = self.db_manager.image_repo.get_image_ids_by_filepaths(self.image_paths)
        except Exception as exc:
            logger.warning(f"バッチ image_id 解決に失敗、fan-out を先頭 1 件に縮退: {exc}")
            return None
        if not isinstance(path_to_image_id, dict):
            return None
        image_ids = {image_id for image_id in path_to_image_id.values() if image_id is not None}
        return image_ids or None

    def _build_phash_to_filename_map(self, phash_to_image_ids: dict[str, list[int]]) -> dict[str, str]:
        """pHashからファイル名へのマッピングを構築する。

        image_pathsリストとDB上のimage_idマッピングから、
        phash → ファイル名の逆引きマップを作る。サマリーは pHash 単位 1 行のため、
        別版で複数 image_id がある場合は最初に一致した image_id のファイル名を代表に採る (#633)。

        Args:
            phash_to_image_ids: pHash → image_id 昇順リスト のマッピング。

        Returns:
            pHash → ファイル名のマッピング。
        """
        # image_id → file_path マッピングを構築
        path_to_image_id = self.db_manager.image_repo.get_image_ids_by_filepaths(self.image_paths)
        if not isinstance(path_to_image_id, dict):
            path_to_image_id = {}
        image_id_to_path: dict[int, str] = {
            image_id: image_path
            for image_path, image_id in path_to_image_id.items()
            if image_id is not None
        }

        # phash → filename マッピング
        result: dict[str, str] = {}
        for phash, image_ids in phash_to_image_ids.items():
            # この pHash に紐づく image_id のうち、対象 image_paths に含まれる代表を採用
            matched_name: str | None = None
            for image_id in image_ids:
                if image_id in image_id_to_path:
                    matched_name = Path(image_id_to_path[image_id]).name
                    break
            result[phash] = matched_name if matched_name is not None else phash[:12] + "..."
        return result

    @staticmethod
    def _build_image_summary(
        phash: str,
        phash_to_filename: dict[str, str],
        raw_annotations: dict[str, Any],
    ) -> ImageResultSummary:
        """raw annotations から画像結果概要を構築する。

        Args:
            phash: 画像のpHash。
            phash_to_filename: pHash → ファイル名のマッピング。
            raw_annotations: model_name → UnifiedAnnotationResult のマッピング。

        Returns:
            画像ごとの結果概要。
        """
        file_name = phash_to_filename.get(phash, phash[:12] + "...")
        tag_count = 0
        has_caption = False
        score: float | None = None
        rating: str | None = None
        for unified_result in raw_annotations.values():
            error = (
                unified_result.get("error")
                if isinstance(unified_result, dict)
                else getattr(unified_result, "error", None)
            )
            if error:
                continue
            tags = (
                unified_result.get("tags")
                if isinstance(unified_result, dict)
                else getattr(unified_result, "tags", None)
            )
            if tags:
                tag_count += len(tags)
            captions = (
                unified_result.get("captions")
                if isinstance(unified_result, dict)
                else getattr(unified_result, "captions", None)
            )
            if captions:
                has_caption = True
            if score is None:
                raw_scores = (
                    unified_result.get("scores")
                    if isinstance(unified_result, dict)
                    else getattr(unified_result, "scores", None)
                )
                if isinstance(raw_scores, dict) and raw_scores:
                    score = float(next(iter(raw_scores.values())))
            if rating is None:
                raw_ratings = (
                    unified_result.get("ratings")
                    if isinstance(unified_result, dict)
                    else getattr(unified_result, "ratings", None)
                )
                rating = AnnotationWorker._format_rating_summary(raw_ratings)
        return ImageResultSummary(
            file_name=file_name,
            tag_count=tag_count,
            has_caption=has_caption,
            score=score,
            rating=rating,
        )

    @staticmethod
    def _format_rating_summary(ratings: Any) -> str | None:
        """ratings から完了ダイアログ用の代表表示を作る。"""
        prediction = AnnotationWorker._select_rating_prediction(ratings)
        if prediction is None:
            return None
        if isinstance(prediction, str):
            return prediction

        raw_label = AnnotationWorker._extract_rating_attr(prediction, "raw_label")
        if not raw_label:
            return None

        source_scheme = AnnotationWorker._extract_rating_attr(prediction, "source_scheme")
        confidence = AnnotationWorker._extract_rating_attr(prediction, "confidence_score")
        if source_scheme and confidence is not None:
            return f"{raw_label} ({source_scheme}, {float(confidence):.2f})"
        if source_scheme:
            return f"{raw_label} ({source_scheme})"
        if confidence is not None:
            return f"{raw_label} ({float(confidence):.2f})"
        return str(raw_label)

    @staticmethod
    def _select_rating_prediction(ratings: Any) -> Any | None:
        """str / list / structured rating から代表表示対象を取り出す。

        structured rating は保存処理と同じく confidence 最大を代表にする。
        confidence 欠損は最下位扱いで、同値の場合は先頭を維持する。
        """
        if not ratings:
            return None
        if isinstance(ratings, str):
            return ratings
        candidates = ratings if isinstance(ratings, list) else [ratings]
        if candidates and all(isinstance(candidate, str) for candidate in candidates):
            return candidates[0]
        predictions = [
            candidate
            for candidate in candidates
            if isinstance(candidate, dict) or hasattr(candidate, "raw_label")
        ]
        if not predictions:
            return None
        return max(predictions, key=AnnotationWorker._rating_confidence_sort_key)

    @staticmethod
    def _rating_confidence_sort_key(prediction: Any) -> float:
        """confidence_score の sort key。None は最下位扱い。"""
        score = AnnotationWorker._extract_rating_attr(prediction, "confidence_score")
        return -1.0 if score is None else float(score)

    @staticmethod
    def _extract_rating_attr(prediction: Any, name: str) -> Any:
        """RatingPrediction / dict の両方から属性を読む。"""
        if isinstance(prediction, dict):
            return prediction.get(name)
        return getattr(prediction, name, None)

    @staticmethod
    def _extract_field(result: Any, field_name: str) -> Any:
        """unified_resultから辞書/Pydanticモデル両対応でフィールドを取得する。

        Args:
            result: 辞書またはPydanticモデルオブジェクト。
            field_name: 取得するフィールド名。

        Returns:
            フィールドの値、またはNone。
        """
        if isinstance(result, dict):
            return result.get(field_name)
        return getattr(result, field_name, None)

    def _build_model_statistics(self, results: PHashAnnotationResults) -> dict[str, ModelStatistics]:
        """モデル別統計情報を構築する。

        resultsからモデル別の成功/エラー件数、タグ数、キャプション数を集計し、
        ModelRegistry からprovider情報とcapabilitiesを取得する (Issue #225)。

        Issue #245 / ADR 0023 Phase 1.11: `results` のモデルキーは
        `AnnotatorInfo.name` (= `litellm_model_id` for WebAPI / bare 名 for ローカル ML)
        となるため、`info_map` のキーも `litellm_model_id` (fallback: `info.name`) に
        揃え、registry key SSoT に統一する。

        Args:
            results: PHashAnnotationResults (phash → litellm_model_id → UnifiedResult)

        Returns:
            litellm_model_id → ModelStatistics のマッピング。

        Note:
            - メタデータは ModelRegistryServiceProtocol.get_available_models() から取得
            - プロバイダーと capabilities は ModelInfo の属性
            - 取得失敗時は provider=None, capabilities=[] にフォールバック
        """
        try:
            model_info_list = self.model_registry.get_available_models()
            # registry key (= litellm_model_id with bare-name fallback) でマップ
            info_map: dict[str, ModelInfo] = {
                (info.litellm_model_id or info.name): info for info in model_info_list
            }
        except Exception as e:
            logger.warning(f"モデルメタデータ取得エラー: {e}")
            info_map = {}

        # モデル別統計を集計
        model_stats: dict[str, ModelStatistics] = {}

        for annotations in results.values():
            for model_name, unified_result in annotations.items():
                if model_name not in model_stats:
                    info = info_map.get(model_name)
                    provider_name = info.provider if info else None
                    capabilities = list(info.capabilities) if info else []

                    model_stats[model_name] = ModelStatistics(
                        model_name=model_name,
                        provider_name=provider_name,
                        capabilities=capabilities,
                        success_count=0,
                        error_count=0,
                        total_tags=0,
                        total_captions=0,
                        avg_confidence=None,
                        processing_time_sec=None,
                    )

                # エラーチェック
                error = self._extract_field(unified_result, "error")
                if error:
                    model_stats[model_name].error_count += 1
                    continue

                model_stats[model_name].success_count += 1

                # タグ数を集計
                tags = self._extract_field(unified_result, "tags")
                if tags:
                    model_stats[model_name].total_tags += len(tags)

                # キャプション数を集計
                captions = self._extract_field(unified_result, "captions")
                if captions:
                    model_stats[model_name].total_captions += len(captions)

        logger.debug(f"モデル統計構築完了: {len(model_stats)}モデル")
        return model_stats

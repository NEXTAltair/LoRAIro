"""Confirmed annotation boundaries and elapsed time, without inference API estimates."""

from dataclasses import dataclass
from enum import Enum
from time import monotonic


class AnnotationPhase(Enum):
    PREPARING = "準備中"
    RUNNING = "アノテーション実行中"
    # ADR 0109: ローカル ML モデルの実行前に空きメモリの回復を待っている
    WAITING_FOR_MEMORY = "空きメモリの回復待ち"
    SAVING = "結果保存中"
    CANCELING = "キャンセル要求済み・停止待ち"
    COMPLETED = "完了"
    FAILED = "失敗"
    CANCELED = "キャンセル完了"

    @property
    def is_terminal(self) -> bool:
        return self in {self.COMPLETED, self.FAILED, self.CANCELED}


class ModelRunStatus(Enum):
    """今回の実行における 1 モデルの状態 (#1682)。

    lib は 1 モデルぶんの全画像をまとめて処理するため、確定できるのはモデルの境目だけ。
    """

    WAITING = "待機中"
    RUNNING = "実行中"
    COMPLETED = "完了"
    FAILED = "失敗"


@dataclass(frozen=True)
class ModelRunState:
    """1 モデルぶんの実行状態 (#1682)。

    Attributes:
        model_id: モデルの一意キー (litellm_model_id)。
        display_name: 表示名。
        status: 現在の状態。
        failed_images: このモデルで失敗した画像数 (確定分のみ)。
    """

    model_id: str
    display_name: str
    status: ModelRunStatus = ModelRunStatus.WAITING
    failed_images: int = 0

    def status_text(self) -> str:
        """内訳パネル向けの状態表示を返す。"""
        if self.status is ModelRunStatus.FAILED and self.failed_images > 0:
            return f"失敗 ({self.failed_images} 枚)"
        return self.status.value


@dataclass(frozen=True)
class AnnotationProgress:
    """Session-local snapshot; totals are targets, never processed counts."""

    phase: AnnotationPhase
    total_images: int
    total_models: int
    started_at: float
    stopped_at: float | None = None
    result_summary: str = ""
    # ADR 0109: 実行中の状況説明 (待機理由と残り秒、CPU 実行、見送り理由など)。空なら既定の説明を出す。
    note: str = ""
    # #1682: モデル単位の状態 (選択順)。モデル単位ループ開始前は空。
    model_states: tuple[ModelRunState, ...] = ()

    def elapsed_text(self) -> str:
        end = self.stopped_at if self.stopped_at is not None else monotonic()
        seconds = max(0, int(end - self.started_at))
        minutes, seconds = divmod(seconds, 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f"{hours}時間{minutes:02d}分{seconds:02d}秒"
        return f"{minutes}分{seconds:02d}秒"

    def context_text(self) -> str:
        return f"対象 {self.total_images}枚 / {self.total_models}モデル    経過 {self.elapsed_text()}"

    def detail_text(self) -> str:
        if self.phase in {
            AnnotationPhase.RUNNING,
            AnnotationPhase.CANCELING,
            AnnotationPhase.WAITING_FOR_MEMORY,
        }:
            return self.note or "処理済み件数・残り時間は取得できません"
        return self.result_summary

    @property
    def completed_models(self) -> int:
        """完了 (成功) したモデル数。"""
        return sum(1 for state in self.model_states if state.status is ModelRunStatus.COMPLETED)

    @property
    def failed_models(self) -> int:
        """失敗したモデル数。"""
        return sum(1 for state in self.model_states if state.status is ModelRunStatus.FAILED)

    @property
    def finished_models(self) -> int:
        """終わった (完了または失敗) モデル数。進捗バーの値に使う。"""
        return self.completed_models + self.failed_models

    def running_model(self) -> ModelRunState | None:
        """実行中のモデルを返す。無ければ None。"""
        return next((s for s in self.model_states if s.status is ModelRunStatus.RUNNING), None)

    def status_line(self) -> str:
        """ステータスバー 1 行の表示文言を返す (#1682)。

        実行中は ``アノテーション実行中: モデル 3 / 5 (name)``、完了時は
        ``完了: 5 / 5 モデル`` または ``完了: 4 / 5 成功・1 失敗`` の形にする。
        """
        total = self.total_models
        if self.phase is AnnotationPhase.COMPLETED:
            if not self.model_states:
                return f"完了: {self.result_summary}" if self.result_summary else "完了"
            if self.failed_models:
                return f"完了: {self.completed_models} / {total} 成功・{self.failed_models} 失敗"
            return f"完了: {self.completed_models} / {total} モデル"
        if self.phase is AnnotationPhase.CANCELED:
            return f"アノテーションを中止しました ({self.completed_models} / {total} モデル完了)"
        if self.phase is AnnotationPhase.FAILED:
            return f"アノテーションが失敗しました ({self.completed_models} / {total} モデル完了)"
        current = min(self.finished_models + 1, total) if total > 0 else 0
        running = self.running_model()
        name = f" ({running.display_name})" if running is not None else ""
        return f"{self.phase.value}: モデル {current} / {total}{name}"

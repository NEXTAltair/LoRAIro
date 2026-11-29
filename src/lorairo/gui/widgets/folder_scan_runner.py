"""フォルダ走査を背景スレッドで実行する部品 (#1680)。

取り込みダイアログの 2 つのページ (画像とテキスト / 学習に使ったデータセット) が、
フォルダを入れ替えるたびに走査をやり直す。走査は専用の ``QThread`` で 1 本ずつ実行し、
最後に始めた走査の結果だけを GUI スレッドへ渡す。

worker の結果は ``QObject`` の slot で受け取る (``lambda`` で中継しない)。worker と
``QThread`` の参照は GUI スレッドで外す (worker スレッドで破棄すると GIL と Qt の
mutex でデッドロックする)。
"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Signal, Slot

from ...utils.log import logger
from ..workers.base import LoRAIroWorkerBase

ScanFunction = Callable[[Path, Callable[[], None]], object]
"""(走査するフォルダ, キャンセルされていたら例外を出す関数) -> 走査結果。"""

_DEFAULT_SHUTDOWN_WAIT_MS = 5000


@dataclass(frozen=True)
class _ScanOutcome:
    """1 回の走査の結果。

    Attributes:
        generation: 走査を始めたときの世代番号。
        directory: 走査したフォルダ。
        result: 走査結果。失敗時は None。
        error_text: 読み取りに失敗したときの表示文。成功時は空文字。
    """

    generation: int
    directory: Path
    result: object
    error_text: str = ""


class _FolderScanWorker(LoRAIroWorkerBase[_ScanOutcome]):
    """走査関数を 1 回実行する worker。世代番号は worker 自身が持つ。"""

    def __init__(self, scan: ScanFunction, directory: Path, generation: int, operation_type: str) -> None:
        super().__init__()
        self._scan = scan
        self.directory = directory
        self.generation = generation
        self._operation_type = operation_type

    def execute(self) -> _ScanOutcome:
        """走査関数を実行する。読み取りの失敗 (OSError) は結果の表示文にして返す。"""
        self._check_cancellation()
        try:
            result = self._scan(self.directory, self._check_cancellation)
        except OSError as e:
            logger.opt(exception=True).warning(
                f"フォルダの走査に失敗 ({self._operation_type}): {self.directory}"
            )
            return _ScanOutcome(
                self.generation, self.directory, None, f"フォルダを読めませんでした: {type(e).__name__}"
            )
        self._check_cancellation()
        return _ScanOutcome(self.generation, self.directory, result)


_ScanRunnerEntry = tuple[QThread, _FolderScanWorker]

# 実行中の (QThread, worker) を GC から守るモジュールレベル保持
_ACTIVE_SCAN_THREADS: set[_ScanRunnerEntry] = set()


class FolderScanRunner(QObject):
    """フォルダ走査を背景スレッドで 1 本ずつ実行し、最新の結果だけを GUI スレッドに渡す。

    Signals:
        scan_finished (object, object): (走査したフォルダ, 走査結果)。最新の走査だけが出す。
        scan_failed (object, str): (走査したフォルダ, 表示文)。最新の走査だけが出す。
    """

    scan_finished = Signal(object, object)
    scan_failed = Signal(object, str)

    def __init__(self, scan: ScanFunction, operation_type: str, parent: QObject | None = None) -> None:
        """初期化する。

        Args:
            scan: 走査関数。
            operation_type: ログに出す走査の種類。
            parent: 親 QObject。
        """
        super().__init__(parent)
        self._scan = scan
        self._operation_type = operation_type
        self._generation = 0
        self._scanning_directory: Path | None = None
        self._runners: dict[int, _ScanRunnerEntry] = {}
        self._shut_down = False

    @property
    def is_scanning(self) -> bool:
        """最新の走査が進行中か。"""
        return self._scanning_directory is not None

    @property
    def scanning_directory(self) -> Path | None:
        """進行中の走査の対象フォルダ。走査していなければ None。"""
        return self._scanning_directory

    def start(self, directory: Path) -> None:
        """進行中の走査を捨てて、新しく走査を始める。

        Args:
            directory: 走査するフォルダ。
        """
        if self._shut_down:
            return
        self.invalidate()
        generation = self._generation
        self._scanning_directory = directory

        thread = QThread()
        worker = _FolderScanWorker(self._scan, directory, generation, self._operation_type)
        worker.moveToThread(thread)
        entry = (thread, worker)
        _ACTIVE_SCAN_THREADS.add(entry)
        self._runners[generation] = entry

        thread.started.connect(worker.run)
        worker.finished.connect(self._on_worker_finished)
        worker.error_occurred.connect(self._on_worker_error)
        worker.finished.connect(thread.quit)
        worker.error_occurred.connect(thread.quit)
        worker.canceled.connect(thread.quit)
        thread.finished.connect(self._on_thread_finished)
        thread.finished.connect(thread.deleteLater)
        thread.start()

    def invalidate(self) -> None:
        """進行中の走査の結果を捨てる (新しくは始めない)。"""
        self._generation += 1
        self._scanning_directory = None
        for _thread, worker in self._runners.values():
            worker.cancel()

    def shutdown(self, wait_ms: int = _DEFAULT_SHUTDOWN_WAIT_MS) -> None:
        """全スレッドを止めて待つ。以後 signal を出さない。

        Args:
            wait_ms: 全スレッドで共通の待機上限 (ミリ秒)。
        """
        self.invalidate()
        self._shut_down = True
        runners = list(self._runners.items())
        for _generation, (thread, _worker) in runners:
            thread.quit()
        deadline = time.monotonic() + wait_ms / 1000.0
        for generation, entry in runners:
            thread = entry[0]
            remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
            if thread.wait(remaining_ms):
                self._runners.pop(generation, None)
                _ACTIVE_SCAN_THREADS.discard(entry)
            else:
                logger.warning(
                    f"フォルダ走査 ({self._operation_type}) が時間内に停止しませんでした (gen={generation})"
                )

    def _generation_of(self, sender: QObject | None) -> int | None:
        """signal を出した worker / thread の世代番号を返す。管理外なら None。"""
        for generation, (thread, worker) in self._runners.items():
            if sender is worker or sender is thread:
                return generation
        return None

    @Slot(object)
    def _on_worker_finished(self, outcome: object) -> None:
        """走査の完了を GUI スレッドで受け取り、最新の走査なら外へ出す。"""
        if self._shut_down or not isinstance(outcome, _ScanOutcome):
            return
        if outcome.generation != self._generation:
            return
        self._scanning_directory = None
        if outcome.error_text:
            self.scan_failed.emit(outcome.directory, outcome.error_text)
            return
        self.scan_finished.emit(outcome.directory, outcome.result)

    @Slot(str)
    def _on_worker_error(self, message: str) -> None:
        """走査の予期しない失敗を GUI スレッドで受け取り、最新の走査なら外へ出す。"""
        generation = self._generation_of(self.sender())
        if self._shut_down or generation is None or generation != self._generation:
            return
        directory = self._runners[generation][1].directory
        self._scanning_directory = None
        self.scan_failed.emit(directory, f"フォルダを読めませんでした: {message}")

    @Slot()
    def _on_thread_finished(self) -> None:
        """終了したスレッドの参照を GUI スレッドで外す。"""
        generation = self._generation_of(self.sender())
        if generation is None:
            return
        entry = self._runners.pop(generation)
        _ACTIVE_SCAN_THREADS.discard(entry)

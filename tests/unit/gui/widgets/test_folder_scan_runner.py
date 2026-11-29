"""FolderScanRunner のユニットテスト (#1680)。"""

import threading

from lorairo.gui.widgets.folder_scan_runner import FolderScanRunner


def test_emits_result_for_started_directory(qtbot, tmp_path):
    runner = FolderScanRunner(lambda directory, check: ["x"], "test_scan")
    with qtbot.waitSignal(runner.scan_finished, timeout=5000) as blocker:
        runner.start(tmp_path)
    assert blocker.args == [tmp_path, ["x"]]
    assert runner.is_scanning is False
    runner.shutdown()


def test_reports_scanning_directory_while_running(qtbot, tmp_path):
    gate = threading.Event()

    def scan(directory, check):
        gate.wait(5)
        return []

    runner = FolderScanRunner(scan, "test_scan")
    runner.start(tmp_path)
    assert runner.is_scanning is True
    assert runner.scanning_directory == tmp_path
    with qtbot.waitSignal(runner.scan_finished, timeout=5000):
        gate.set()
    assert runner.scanning_directory is None
    runner.shutdown()


def test_only_latest_scan_reports(qtbot, tmp_path):
    gate = threading.Event()

    def scan(directory, check):
        if directory.name == "old":
            gate.wait(5)
        return directory.name

    runner = FolderScanRunner(scan, "test_scan")
    results = []
    runner.scan_finished.connect(lambda directory, result: results.append(result))
    runner.start(tmp_path / "old")
    with qtbot.waitSignal(runner.scan_finished, timeout=5000):
        runner.start(tmp_path / "new")
    gate.set()
    runner.shutdown()
    assert results == ["new"]


def test_os_error_is_reported_as_failure(qtbot, tmp_path):
    def scan(directory, check):
        raise PermissionError("denied")

    runner = FolderScanRunner(scan, "test_scan")
    with qtbot.waitSignal(runner.scan_failed, timeout=5000) as blocker:
        runner.start(tmp_path)
    assert blocker.args[0] == tmp_path
    assert "PermissionError" in blocker.args[1]
    assert runner.is_scanning is False
    runner.shutdown()


def test_unexpected_error_is_reported_as_failure(qtbot, tmp_path):
    def scan(directory, check):
        raise RuntimeError("boom")

    runner = FolderScanRunner(scan, "test_scan")
    with qtbot.waitSignal(runner.scan_failed, timeout=5000) as blocker:
        runner.start(tmp_path)
    assert blocker.args[0] == tmp_path
    assert "boom" in blocker.args[1]
    runner.shutdown()


def test_invalidate_drops_running_result(qtbot, tmp_path):
    gate = threading.Event()

    def scan(directory, check):
        gate.wait(5)
        return "late"

    runner = FolderScanRunner(scan, "test_scan")
    results = []
    runner.scan_finished.connect(lambda directory, result: results.append(result))
    runner.start(tmp_path)
    runner.invalidate()
    assert runner.is_scanning is False
    gate.set()
    runner.shutdown()
    assert results == []


def test_shutdown_stops_threads_and_silences_signals(qtbot, tmp_path):
    gate = threading.Event()

    def scan(directory, check):
        gate.wait(5)
        check()
        return "late"

    runner = FolderScanRunner(scan, "test_scan")
    results = []
    runner.scan_finished.connect(lambda directory, result: results.append(result))
    runner.start(tmp_path)
    gate.set()
    runner.shutdown()
    assert results == []
    assert runner.is_scanning is False
    assert runner._runners == {}


def test_thread_references_are_released_after_finish(qtbot, tmp_path):
    runner = FolderScanRunner(lambda directory, check: [], "test_scan")
    with qtbot.waitSignal(runner.scan_finished, timeout=5000):
        runner.start(tmp_path)
    qtbot.waitUntil(lambda: runner._runners == {}, timeout=5000)
    runner.shutdown()

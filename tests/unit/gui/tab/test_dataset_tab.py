"""`DatasetTabWidget` のテスト (Issue #1683)。

版の一覧・操作そのものは `KohyaVersionPanel` のテスト (tests/unit/gui/widgets/test_kohya_version_panel.py)
が一時 DB で検証する。ここではタブの配置・入口・配線だけを、パネルを差し替えて確かめる。
"""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from PySide6.QtCore import Signal
from PySide6.QtWidgets import QWidget
from pytestqt.qtbot import QtBot

from lorairo.gui.tab import dataset_tab as dataset_tab_module
from lorairo.gui.tab.dataset_tab import DatasetTabWidget

pytestmark = [pytest.mark.unit, pytest.mark.gui]


class _FakePanel(QWidget):
    """`KohyaVersionPanel` の代わり (worker を起動しない)。"""

    tags_mutated = Signal()
    busy_changed = Signal(bool)

    def __init__(self, repository: object, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.repository = repository
        self.is_busy = False
        self.load_versions = Mock()
        self.shutdown = Mock()


@pytest.fixture
def fake_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dataset_tab_module, "KohyaVersionPanel", _FakePanel)


@pytest.fixture
def tab(qtbot: QtBot, fake_panel: None) -> DatasetTabWidget:
    db_manager = Mock()
    widget = DatasetTabWidget(db_manager=db_manager)
    qtbot.addWidget(widget)
    return widget


def test_panel_uses_db_session_factory(qtbot: QtBot, fake_panel: None) -> None:
    """パネルは db_manager の session_factory を使う Repository で作る。"""
    db_manager = Mock()
    widget = DatasetTabWidget(db_manager=db_manager)
    qtbot.addWidget(widget)

    panel = widget.version_panel
    assert isinstance(panel, _FakePanel)
    assert panel.repository.session_factory is db_manager.image_repo.session_factory
    assert widget.objectName() == "tabDataset"


def test_build_button_requests_version_build(qtbot: QtBot, tab: DatasetTabWidget) -> None:
    """「+ 新しい版を作成…」は version_build_requested を出す (ダイアログは MainWindow が開く)。"""
    assert tab.build_version_button.isEnabled()
    assert tab.build_version_button.toolTip() != ""
    with qtbot.waitSignal(tab.version_build_requested, timeout=1000):
        tab.build_version_button.click()


def test_refresh_and_reload_button_reload_versions(tab: DatasetTabWidget) -> None:
    """refresh と「再読み込み」は版の一覧を読み直す。"""
    panel = tab.version_panel
    assert isinstance(panel, _FakePanel)

    tab.refresh()
    tab.reload_button.click()

    assert panel.load_versions.call_count == 2


def test_busy_disables_build_and_reload(tab: DatasetTabWidget) -> None:
    """版操作・書き出しの実行中は、版の作成と読み直しを止める。"""
    panel = tab.version_panel
    assert isinstance(panel, _FakePanel)

    panel.busy_changed.emit(True)
    assert not tab.build_version_button.isEnabled()
    assert not tab.reload_button.isEnabled()

    panel.busy_changed.emit(False)
    assert tab.build_version_button.isEnabled()
    assert tab.reload_button.isEnabled()


def test_is_busy_follows_panel(tab: DatasetTabWidget) -> None:
    """is_busy はパネルの実行中状態を返す (メインウィンドウの終了確認で数える, #1693)。"""
    panel = tab.version_panel
    assert isinstance(panel, _FakePanel)

    panel.is_busy = False
    assert tab.is_busy is False
    panel.is_busy = True
    assert tab.is_busy is True


def test_tags_mutated_is_forwarded(qtbot: QtBot, tab: DatasetTabWidget) -> None:
    """パネルのタグ反映・取り消しはタブの tags_mutated として MainWindow へ伝わる。"""
    panel = tab.version_panel
    assert isinstance(panel, _FakePanel)

    with qtbot.waitSignal(tab.tags_mutated, timeout=1000):
        panel.tags_mutated.emit()


def test_shutdown_stops_panel_workers(tab: DatasetTabWidget) -> None:
    """shutdown はパネルの worker を止める。"""
    panel = tab.version_panel
    assert isinstance(panel, _FakePanel)

    tab.shutdown()

    panel.shutdown.assert_called_once_with()


def test_without_db_manager_entry_is_disabled(qtbot: QtBot) -> None:
    """DB が無いときはパネルを作らず、入口を押せない。"""
    widget = DatasetTabWidget(db_manager=None)
    qtbot.addWidget(widget)

    assert widget.version_panel is None
    assert widget.is_busy is False
    assert not widget.build_version_button.isEnabled()
    assert not widget.reload_button.isEnabled()
    widget.refresh()
    widget.shutdown()

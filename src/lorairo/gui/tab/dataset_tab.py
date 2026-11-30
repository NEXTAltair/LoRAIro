"""データセットタブ (DatasetTabWidget, Issue #1683)。

データセットのバージョン管理をメインタブとして提供する。版の一覧・詳細・作業版の確定/破棄・
学習テキストのタグ反映/取り消し・Kohya-ss 形式での書き出しは `KohyaVersionPanel`
(旧 `KohyaVersionExportDialog`) が担い、このタブは「+ 新しい版を作成…」の入口と
パネルの配置、タブ表示時の読み直しを受け持つ。

版の作成は検索タブで選んだ画像から行う (`DatasetVersionBuildDialog`)。選択中の画像は
検索タブが持っているため、このタブは ``version_build_requested`` を発行するだけで、
ダイアログを開くのは MainWindow (検索タブへ委譲) が行う。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Signal, Slot
from PySide6.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget

from ...database.repository.dataset import DatasetRepository
from ...services.tag_id_resolution_service import TagIdResolutionService
from ...utils.log import logger
from ..widgets.ds_button import DsButton
from ..widgets.kohya_version_panel import KohyaVersionPanel

if TYPE_CHECKING:
    from ...database.db_manager import ImageDatabaseManager


class DatasetTabWidget(QWidget):
    """データセットの版の管理 (一覧・詳細・作成・確定・破棄・タグ反映/取消・書き出し)。

    Signals:
        version_build_requested: 「+ 新しい版を作成…」が押された (選択中の画像から版を作る)。
        tags_mutated: 版の学習テキストのタグ反映・取り消しで DB のタグ行が変化した。
    """

    version_build_requested = Signal()
    tags_mutated = Signal()

    def __init__(
        self,
        db_manager: ImageDatabaseManager | None = None,
        parent: QWidget | None = None,
    ) -> None:
        """タブを初期化する。

        Args:
            db_manager: 画像 DB マネージャー。None のとき版の管理は使えない (案内だけ出す)。
            parent: 親ウィジェット。
        """
        super().__init__(parent)
        self.setObjectName("tabDataset")
        self._db_manager = db_manager
        self._version_panel: KohyaVersionPanel | None = None
        self._build_ui()
        logger.info("✅ データセットタブ (DatasetTabWidget) 初期化完了")

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 4, 6, 4)

        header = QHBoxLayout()
        header.addWidget(QLabel("データセットと版の一覧", self))
        header.addStretch(1)
        self.build_version_button = DsButton("+ 新しい版を作成…", kind="primary", parent=self)
        self.build_version_button.setObjectName("datasetBuildVersionButton")
        self.build_version_button.setToolTip(
            "検索タブで選択中の画像から、データセットの版 (1 フォルダ) を作ります"
        )
        self.build_version_button.clicked.connect(self.version_build_requested)
        header.addWidget(self.build_version_button)
        self.reload_button = DsButton("再読み込み", kind="secondary", parent=self)
        self.reload_button.setObjectName("datasetReloadButton")
        self.reload_button.setToolTip("版の一覧を読み直す")
        self.reload_button.clicked.connect(self.refresh)
        header.addWidget(self.reload_button)
        root.addLayout(header)

        if self._db_manager is None:
            self.build_version_button.setEnabled(False)
            self.reload_button.setEnabled(False)
            root.addWidget(QLabel("データベースが開かれていないため、版を管理できません", self))
            root.addStretch(1)
            return

        repository = DatasetRepository(
            session_factory=self._db_manager.image_repo.session_factory,
            tag_id_resolver=TagIdResolutionService(self._db_manager.annotation_repo),
        )
        panel = KohyaVersionPanel(repository, self)
        panel.tags_mutated.connect(self.tags_mutated)
        panel.busy_changed.connect(self._on_busy_changed)
        root.addWidget(panel, 1)
        self._version_panel = panel

    @property
    def version_panel(self) -> KohyaVersionPanel | None:
        """版の一覧・操作パネル (DB 未接続なら None)。"""
        return self._version_panel

    @property
    def is_busy(self) -> bool:
        """版操作・書き出しの実行中か (メインウィンドウの終了確認で実行中ジョブに数える)。"""
        return self._version_panel is not None and self._version_panel.is_busy

    @Slot(bool)
    def _on_busy_changed(self, busy: bool) -> None:
        # 版操作・書き出しの実行中は、版の一覧を入れ替える操作を止める
        self.build_version_button.setEnabled(not busy)
        self.reload_button.setEnabled(not busy)

    @Slot()
    def refresh(self) -> None:
        """版の一覧を読み直す (タブ表示時・版の作成後に呼ぶ)。"""
        if self._version_panel is not None:
            self._version_panel.load_versions()

    def shutdown(self) -> None:
        """実行中の worker を止める (メインウィンドウを閉じるときに呼ぶ)。"""
        if self._version_panel is not None:
            self._version_panel.shutdown()

"""
Batch Tag Add Widget - バッチタグ追加ウィジェット

複数画像に対して1つのタグを一括追加するための専用ウィジェット。
MainWindow 右パネルのタブとして配置され、バッチ操作を担当。

主要機能:
- StagingWidget によるステージングリスト管理（最大500枚）
- タグの正規化とバリデーション
- バッチタグ追加操作

アーキテクチャ:
- QTabWidget のタブ3（バッチタグ追加）に配置
- DatasetStateManager から選択画像 ID を取得
- 保存時に tag_add_requested シグナルを発行
- MainWindow が ImageDBWriteService 経由で一括保存処理を実行
- ステージング責務は StagingWidget に委譲（ADR 0041）
"""

from collections import OrderedDict
from collections.abc import Callable
from typing import TYPE_CHECKING, cast

from genai_tag_db_tools.utils.cleanup_str import TagCleaner
from PySide6.QtCore import Signal, Slot
from PySide6.QtWidgets import QVBoxLayout, QWidget

from ...gui.designer.BatchTagAddWidget_ui import Ui_BatchTagAddWidget
from ...utils.log import logger
from ..message_box import show_warning
from .staging_widget import StagingWidget
from .tag_suggestion import TagSuggestionWidget

if TYPE_CHECKING:
    from ...services.tag_suggestion_service import TagSuggestionService
    from ..state.dataset_state import DatasetStateManager
    from ..state.staging_state import StagingStateManager


def split_tag_input(text: str) -> list[str]:
    """入力欄の文字列をカンマで分割し、正規化済みタグのリストにする (#1646)。

    各要素に normalize_tag() を適用する。空要素・正規化後に空になる要素は捨てる。
    保存時の重複判定 (Repository 層) は小文字化キーなので、同じ基準で入力内の重複も
    最初の要素だけ残す。

    Args:
        text: 入力欄の文字列 (例: ``"landscape, sky"``)

    Returns:
        正規化済みタグのリスト (入力順)。有効な要素がなければ空リスト。
    """
    tags: list[str] = []
    seen: set[str] = set()
    for part in text.split(","):
        tag = normalize_tag(part)
        key = tag.lower()
        if not tag or key in seen:
            continue
        seen.add(key)
        tags.append(tag)
    return tags


def normalize_tag(tag: str) -> str:
    """タグを正規化する（TagCleaner.clean_format() + strip）。

    大文字小文字は保持する。外部 tag_db の翻訳は case-sensitive に照合されるため
    (genai-tag-db-tools#139)、ここで小文字化すると `Uの字口` のような大文字混じり
    翻訳へ到達できず、既存タグが「未登録」と誤判定される (#1288)。
    保存時の重複判定は Repository 層が小文字化キーで行う。

    Args:
        tag: 入力タグ文字列

    Returns:
        正規化されたタグ。TagCleaner.clean_format() が None を返す場合は空文字列。
    """
    cleaned: str | None = TagCleaner.clean_format(tag)
    if cleaned is None:
        return ""
    return cleaned.strip()


class BatchTagAddWidget(QWidget):
    """
    バッチタグ追加ウィジェット

    複数画像に対して1つのタグを一括追加。
    ステージング管理は内部 StagingWidget に委譲し、タグ正規化を担当。

    データフロー:
    1. "選択中の画像を追加" -> StagingWidget.add_selected_images() 経由でステージングに追加
    2. ステージングリストに追加（最大500枚、重複なし）
    3. タグ入力 -> 正規化（clean_format + strip、大小は保持）
    4. "追加" -> カンマ区切りで分割・正規化・重複除去し tag_add_requested シグナル発行 (#1646)
    5. 受け側が ImageDBWriteService.add_tag_batch() をタグごとに呼んで DB 更新

    後方互換性:
    - _on_clear_staging_clicked(): 本番コードからの呼び出し元は無い (「クリア」ボタンは StagingWidget 側のハンドラに接続される)
    - _refresh_staging_list_ui(): 本番コードからの呼び出し元は無い (StagingWidget へ委譲する互換ラッパー)
    - add_selected_images_to_staging(): 本番コードからの呼び出し元は無い (テストから呼ばれる公開 API)
    - add_image_ids_to_staging(): AnnotateTab から呼ばれる公開 API (MainWindow からは AnnotateTab 経由)
    - set_dataset_state_manager(): AnnotateTab から呼ばれる公開 API

    UI 構成:
    - stagingWidget: ステージング（StagingWidget プロモーション）
    - lineEditTag: タグ入力フィールド
    - pushButtonAddTag: タグを追加

    ステージングリスト仕様:
    - 最大500枚まで
    - 重複なし（set 管理）
    - 追加順を保持（OrderedDict）
    """

    # シグナル
    staged_images_changed = Signal(list)  # list[int] - ステージング画像IDリスト（StagingWidget から再公開）
    tag_add_requested = Signal(list, list)  # (image_ids, tags) - タグ追加要求 (tags: list[str], 正規化済み)
    staging_cleared = Signal()  # ステージングリストクリア（StagingWidget から再公開）
    compare_requested = Signal(list)  # list[int] - 比較要求（StagingWidget から再公開, #1399）

    # 定数（StagingWidget と同値を公開, テストが参照する）
    MAX_STAGING_IMAGES = StagingWidget.MAX_STAGING_IMAGES

    def __init__(self, parent: QWidget | None = None):
        """
        BatchTagAddWidget 初期化

        UIコンポーネントの初期化、内部 StagingWidget との接続、シグナル再公開を実行。

        Args:
            parent: 親ウィジェット
        """
        super().__init__(parent)
        logger.debug("BatchTagAddWidget.__init__() called")

        # DatasetStateManager への参照（後で set_dataset_state_manager() で設定）
        self._dataset_state_manager: DatasetStateManager | None = None
        # バッチタグ書き込み中の busy 状態 (#1544)
        self._is_busy: bool = False

        # UI 設定
        self.ui = Ui_BatchTagAddWidget()
        setup_ui = cast(Callable[[QWidget], None], self.ui.setupUi)
        setup_ui(self)

        # StagingWidget は BatchTagAddWidget_ui.py のプロモーションで生成済み
        # self.ui.stagingWidget が StagingWidget インスタンス
        self._staging_widget: StagingWidget = self.ui.stagingWidget

        # StagingWidget シグナルを BatchTagAddWidget シグナルとして再公開
        self._staging_widget.staged_images_changed.connect(self.staged_images_changed)
        self._staging_widget.staging_cleared.connect(self.staging_cleared)
        self._staging_widget.compare_requested.connect(self.compare_requested)

        # タグ補完 (共通部品、Issue #1439)。候補ソースは set_tag_suggestion_service() で注入する。
        # カンマ区切りで複数タグを入力できるため、最後の要素を補完する複数タグモードにする (#1646)。
        self._tag_suggestion = TagSuggestionWidget(self)
        self._tag_suggestion.attach_line_edit(self.ui.lineEditTag, multi_tag=True, connect_text_edited=True)

        logger.info("BatchTagAddWidget initialized")

    # ------------------------------------------------------------------
    # 公開 API（AnnotateTab / 外部から呼ばれる）
    # ------------------------------------------------------------------

    def set_dataset_state_manager(self, dataset_state_manager: "DatasetStateManager") -> None:
        """DatasetStateManager への参照を設定する。

        Args:
            dataset_state_manager: DatasetStateManager インスタンス
        """
        self._dataset_state_manager = dataset_state_manager
        self._staging_widget.set_dataset_state_manager(dataset_state_manager)
        logger.debug("DatasetStateManager reference set in BatchTagAddWidget")

    def set_tag_suggestion_service(self, service: "TagSuggestionService | None") -> None:
        """タグ入力欄の補完候補ソースを設定する (Issue #1439)。

        Args:
            service: タグ候補を返す TagSuggestionService。None で補完を無効化する。
        """
        self._tag_suggestion.set_tag_suggestion_service(service)

    def set_staging_state_manager(self, manager: "StagingStateManager") -> None:
        """共有 StagingStateManager を内部 StagingWidget へ注入する (ADR 0074)。

        Args:
            manager: 共有する StagingStateManager。
        """
        self._staging_widget.set_staging_state_manager(manager)

    def add_selected_images_to_staging(self) -> None:
        """外部から選択画像をステージングに追加するための公開 API。"""
        self._staging_widget.add_selected_images()

    def add_image_ids_to_staging(self, image_ids: list[int]) -> None:
        """外部から指定画像 ID をステージングに追加する公開 API。

        Args:
            image_ids: 追加する画像 ID リスト
        """
        if not image_ids:
            logger.info("No visible image ids provided for staging")
            return
        self._staging_widget.add_image_ids(image_ids)

    def get_staged_items(self) -> "OrderedDict[int, tuple[str, str]]":
        """ステージング中の画像メタデータを返す公開 API。

        ADR 0041 (#550 D): 外部 (AnnotateTab 経由) はこの公開アクセサでステージング画像の
        path 等を取得する (旧来の _staged_images private 参照から移行)。

        Returns:
            {image_id: (filename, stored_path)} の OrderedDict（追加順）。
        """
        return self._staging_widget.get_staged_items()

    def get_staging_widget(self) -> StagingWidget:
        """内部 StagingWidget を返す。

        Provider Batch タブと通常アノテーションタブが同じステージング状態を
        共有するための公開アクセサ。
        """
        return self._staging_widget

    # ------------------------------------------------------------------
    # 内部スロット・互換ラッパー（本番コードからの外部呼び出し元は無い）
    # ------------------------------------------------------------------

    @Slot()
    def _on_add_selected_clicked(self) -> None:
        """「選択中の画像を追加」ボタンクリックハンドラ。

        DatasetStateManager.selected_image_ids から ID を取得しステージングに追加。
        本番コードからの呼び出し元は無い (テストのみ)。StagingWidget へ委譲する。
        """
        self._staging_widget.add_selected_images()

    @Slot()
    def _on_clear_staging_clicked(self) -> None:
        """「クリア」ボタンクリックハンドラ。

        ステージングリストを全削除。
        本番コードからの呼び出し元は無い (テストのみ)。「クリア」ボタンは
        StagingWidget.ui 上で StagingWidget._on_clear_staging_clicked に接続されている。
        """
        self._staging_widget.clear()

    def _refresh_staging_list_ui(self) -> None:
        """ステージングリスト UI を再描画する。

        本番コードからの呼び出し元は無い (表示更新は StagingWidget 内部で完結している)。
        StagingWidget へ委譲する互換ラッパー。
        """
        self._staging_widget._refresh_staging_list_ui()

    # ------------------------------------------------------------------
    # タグ操作
    # ------------------------------------------------------------------

    def _normalize_tag(self, tag: str) -> str:
        """タグを正規化する（モジュールレベル normalize_tag() に委譲）。

        Args:
            tag: 入力タグ文字列

        Returns:
            正規化されたタグ（TagCleaner.clean_format() + strip、大小は保持）
        """
        return normalize_tag(tag)

    def _update_ui_state(self) -> None:
        """タグ入力・追加ボタンの有効/無効状態を更新する (#1544)。"""
        enabled = not self._is_busy
        self.ui.pushButtonAddTag.setEnabled(enabled)
        self.ui.lineEditTag.setEnabled(enabled)

    def set_busy(self, busy: bool) -> None:
        """バッチタグ書き込み中の busy 状態を切り替える (#1544)。

        Args:
            busy: 書き込み中なら True、完了時は False。
        """
        self._is_busy = busy
        self.ui.pushButtonAddTag.setText("追加中…" if busy else "追加")
        if busy:
            self.ui.pushButtonAddTag.setEnabled(False)
            self.ui.lineEditTag.setEnabled(False)
        else:
            self._update_ui_state()

    @Slot()
    def _on_add_tag_clicked(self) -> None:
        """「追加」ボタンクリックハンドラ。

        カンマ区切りの入力を各タグに分割・正規化し、tag_add_requested シグナルを
        1 回だけ発行する (#1646)。

        バリデーション:
        - busy 状態チェック
        - ステージング画像数チェック
        - 空タグチェック
        - 分割・正規化後に有効なタグが残るかのチェック
        """
        if self._is_busy:
            logger.debug("Tag add ignored while batch tag write is busy")
            return

        # ステージング画像チェック
        staged = self._staging_widget.get_staged_items()
        if not staged:
            logger.warning("No images in staging list")
            show_warning(
                self,
                "タグ追加エラー",
                "ステージングリストに画像がありません。\n画像を選択してからタグを追加してください。",
            )
            return

        # タグ入力取得
        tag_input = self.ui.lineEditTag.text()

        # 空タグチェック
        if not tag_input.strip():
            logger.warning("Empty tag input")
            show_warning(self, "タグ追加エラー", "タグを入力してください。")
            return

        # カンマ分割 + 正規化 (空要素は無視)
        tags = split_tag_input(tag_input)

        if not tags:
            logger.warning("Tag normalization resulted in no valid tags")
            show_warning(
                self,
                "タグ追加エラー",
                f"タグ '{tag_input.strip()}' の正規化に失敗しました。",
            )
            return

        # シグナル発行
        image_ids = list(staged.keys())
        logger.info(f"Tag add requested: {tags} for {len(image_ids)} images")
        self.tag_add_requested.emit(image_ids, tags)

        # 成功後: タグ入力フィールドをクリア
        self.ui.lineEditTag.clear()

    def attach_tag_input_to(self, container: QWidget) -> None:
        """タグ入力 UI を外部コンテナへ移動してステージング一覧と分離する。

        Args:
            container: タグ入力 UI の移動先コンテナ
        """
        tag_input = self.ui.groupBoxTagInput
        if tag_input.parent() is not container:
            tag_input.setParent(container)
            if container.layout() is None:
                layout = QVBoxLayout(container)
                layout.setContentsMargins(0, 0, 0, 0)
            container_layout = container.layout()
            assert container_layout is not None
            container_layout.addWidget(tag_input)

        splitter = getattr(self.ui, "splitterBatchTagStaging", None)
        if splitter:
            idx = splitter.indexOf(tag_input)
            if idx != -1:
                splitter.widget(idx).hide()
            splitter.setStretchFactor(0, 1)
            splitter.setStretchFactor(1, 0)

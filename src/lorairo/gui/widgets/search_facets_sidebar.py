from __future__ import annotations

import datetime

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from lorairo.domain.registration_date_range import LocalDayRange
from lorairo.gui import theme
from lorairo.gui.widgets.date_histogram_widget import DateHistogramWidget


def _group_title_qss() -> str:
    """DS Group ヘッダ (uppercase ラベル) 用の QLabel QSS。"""
    return (
        f"font-size: {theme.FONT_SIZE_SMALL}px; font-weight: {theme.FONT_WEIGHT_BOLD};"
        f" color: {theme.INK}; letter-spacing: {theme.LETTER_CAPS};"
    )


def _group_sub_qss() -> str:
    """DS Group ヘッダの mono サブコード用 QLabel QSS。"""
    return (
        f"font-family: {theme.FONT_MONO_CSS}; font-size: {theme.FONT_SIZE_META}px;"
        f" color: {theme.INK_MUTED};"
    )


def _facet_radio_qss() -> str:
    """DS Facet 行 (radio) 用の QRadioButton QSS。borders-not-shadows・accent 塗り。"""
    return (
        f"QRadioButton {{ font-size: {theme.FONT_SIZE_SMALL}px; color: {theme.INK};"
        f" spacing: 7px; padding: 2px 4px; }}"
        f" QRadioButton::indicator {{ width: 13px; height: 13px; }}"
        f" QRadioButton::indicator:unchecked {{ border: 1px solid {theme.LINE_STRONG};"
        f" border-radius: 7px; background: {theme.CARD}; }}"
        f" QRadioButton::indicator:checked {{ border: 1px solid {theme.ACCENT};"
        f" border-radius: 7px; background: {theme.ACCENT}; }}"
    )


def _model_list_qss() -> str:
    """モデルフィルタリスト用の DS QListWidget QSS。"""
    return (
        f"QListWidget {{ border: 1px solid {theme.LINE}; border-radius: {theme.RADIUS}px;"
        f" background: {theme.CARD}; font-size: {theme.FONT_SIZE_SMALL}px; }}"
        f" QListWidget::item {{ padding: 3px 5px; }}"
        f" QListWidget::item:selected {{ background: {theme.ACCENT_SOFT};"
        f" color: {theme.ACCENT_HOVER}; }}"
    )


class SearchFacetsSidebar(QWidget):
    """検索ファセットサイドバーウィジェット。

    手動編集・レビュー状態・エラー状態・モデル・登録日のファセットフィルタを提供する。
    ファセット値が変化したとき facets_changed シグナルを発火する。

    ビジュアルは Wireframes v12 / Design System の Group + Facet 文法に整合
    (token・borders-not-shadows、uppercase Group ヘッダ + mono サブコード)。
    """

    facets_changed = Signal(dict)
    # ヒストグラムのバー選択 (開始日, 終了日 (含む))。登録日スライダーへ書き込むために転送する。
    # 選択範囲はファセット値として持たない (スライダーが唯一の状態, ADR 0100)。
    date_range_selected = Signal(object, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._setup_ui()

    def _setup_ui(self) -> None:
        """UIコンポーネントを初期化・配置する。

        ファセットは 3 つの区画 (:attr:`status_section` / :attr:`model_section` /
        :attr:`date_section`) にまとめる。検索パネル (Issue #1681) は各区画を別々の折りたたみの
        まとまりへ置くため、区画ごとに取り出せるようにしている。単体で使う場合は縦に並べて表示する。
        """
        self.setStyleSheet(f"background: {theme.PAPER};")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(0)

        # 画像の状態の区画: 手動編集 / レビュー / アノテーション状態 / エラー状態
        self.status_section = QWidget()
        status_layout = QVBoxLayout(self.status_section)
        status_layout.setContentsMargins(0, 0, 0, 0)
        status_layout.setSpacing(0)

        manual_box, self._manual_edit_group, self._manual_edit_buttons = self._make_radio_group(
            "手動編集", None, ["全て", "あり", "なし"]
        )
        status_layout.addWidget(manual_box)

        reviewed_box, self._reviewed_group, self._reviewed_buttons = self._make_radio_group(
            "レビュー", None, ["全て", "未レビュー", "済み"]
        )
        status_layout.addWidget(reviewed_box)

        review_warnings_box, self._review_warnings_group, self._review_warnings_buttons = (
            self._make_radio_group("アノテーション状態", None, ["全て", "要確認あり"])
        )
        self._review_warnings_buttons[1].setToolTip(
            "現在の画像・タグ・キャプション・設定に対する保存済みの警告がある画像"
        )
        status_layout.addWidget(review_warnings_box)

        error_box, self._error_group, self._error_buttons = self._make_radio_group(
            "エラー状態", None, ["全て", "あり", "なし"]
        )
        status_layout.addWidget(error_box)
        layout.addWidget(self.status_section)
        layout.addWidget(self._make_separator())

        # 使用モデルの区画 (検索 input + 複数選択リスト)
        self.model_section = QWidget()
        model_layout = QVBoxLayout(self.model_section)
        model_layout.setContentsMargins(0, 0, 0, 0)
        model_layout.setSpacing(6)
        self._model_search = QLineEdit()
        self._model_search.setPlaceholderText("モデル名で検索…")
        self._model_search.setClearButtonEnabled(True)
        self._model_search.textChanged.connect(self._filter_model_list)
        model_layout.addWidget(self._model_search)
        self._model_list = QListWidget()
        self._model_list.setSelectionMode(QListWidget.SelectionMode.MultiSelection)
        self._model_list.setMaximumHeight(140)
        self._model_list.setStyleSheet(_model_list_qss())
        model_layout.addWidget(self._model_list)
        layout.addWidget(self.model_section)
        layout.addWidget(self._make_separator())

        # 登録日の区画 (ヒストグラム。状態は登録日スライダーだけが持つ, ADR 0100)
        self.date_section = QWidget()
        date_layout = QVBoxLayout(self.date_section)
        date_layout.setContentsMargins(0, 0, 0, 0)
        self._histogram = DateHistogramWidget()
        date_layout.addWidget(self._histogram)
        layout.addWidget(self.date_section)

        layout.addStretch()

        # シグナル接続
        self._manual_edit_group.buttonClicked.connect(lambda _: self._emit_facets_changed())
        self._reviewed_group.buttonClicked.connect(lambda _: self._emit_facets_changed())
        self._review_warnings_group.buttonClicked.connect(lambda _: self._emit_facets_changed())
        self._error_group.buttonClicked.connect(lambda _: self._emit_facets_changed())
        self._model_list.itemSelectionChanged.connect(self._emit_facets_changed)
        self._histogram.range_selected.connect(self.date_range_selected)

    def _make_group(self, title: str, sub: str | None = None) -> tuple[QWidget, QVBoxLayout]:
        """DS Group コンテナ (uppercase ラベル + mono サブコード) を生成する。

        Args:
            title: グループ見出し。
            sub: 見出し右の mono サブコード (対応 DB カラム名など)。None なら省略。

        Returns:
            (グループ QWidget, 本体を積む QVBoxLayout) のタプル。
        """
        group = QWidget()
        outer = QVBoxLayout(group)
        outer.setContentsMargins(0, 8, 0, 8)
        outer.setSpacing(6)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)
        title_label = QLabel(title)
        title_label.setStyleSheet(_group_title_qss())
        header.addWidget(title_label)
        if sub:
            sub_label = QLabel(sub)
            sub_label.setStyleSheet(_group_sub_qss())
            header.addWidget(sub_label)
        header.addStretch()
        outer.addLayout(header)

        return group, outer

    def _make_radio_group(
        self, title: str, sub: str | None, labels: list[str]
    ) -> tuple[QWidget, QButtonGroup, list[QRadioButton]]:
        """DS Group 内に排他ラジオ行を配置したセクションを生成する。

        Args:
            title: グループ見出し。
            sub: 見出し右の mono サブコード。
            labels: ラジオボタンのラベルリスト。先頭ボタンがデフォルト選択。

        Returns:
            (グループ QWidget, QButtonGroup, ラジオボタンリスト) のタプル。
        """
        group, layout = self._make_group(title, sub)
        radio_row = QHBoxLayout()
        radio_row.setContentsMargins(0, 0, 0, 0)
        radio_row.setSpacing(10)
        btn_group = QButtonGroup(self)
        btn_group.setExclusive(True)
        buttons: list[QRadioButton] = []
        for i, label in enumerate(labels):
            rb = QRadioButton(label)
            rb.setStyleSheet(_facet_radio_qss())
            rb.setCursor(Qt.CursorShape.PointingHandCursor)
            if i == 0:
                rb.setChecked(True)
            radio_row.addWidget(rb)
            btn_group.addButton(rb, i)
            buttons.append(rb)
        radio_row.addStretch()
        layout.addLayout(radio_row)
        return group, btn_group, buttons

    @staticmethod
    def _make_separator() -> QFrame:
        """DS Group 間の 1px 区切り線 (borders-not-shadows)。"""
        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        line.setFrameShadow(QFrame.Shadow.Plain)
        line.setStyleSheet(f"color: {theme.LINE}; background: {theme.LINE}; max-height: 1px;")
        return line

    def _filter_model_list(self, text: str) -> None:
        """モデル名検索入力でリスト項目の表示/非表示を切り替える。"""
        needle = text.strip().lower()
        for i in range(self._model_list.count()):
            item = self._model_list.item(i)
            item.setHidden(bool(needle) and needle not in item.text().lower())

    def _get_radio_value(self, btn_group: QButtonGroup, values: list[object]) -> object:
        """選択中ラジオボタンに対応する値を返す。

        Args:
            btn_group: 対象の QButtonGroup。
            values: ボタンインデックスに対応する値リスト。

        Returns:
            選択中インデックスに対応する値。インデックス範囲外なら values[0]。
        """
        idx = btn_group.checkedId()
        if idx < 0 or idx >= len(values):
            return values[0]
        return values[idx]

    def _emit_facets_changed(self) -> None:
        """現在のファセット値を facets_changed シグナルで emit する。"""
        self.facets_changed.emit(self.get_facet_values())

    def get_facet_values(self) -> dict[str, object]:
        """現在のすべての facet 値を返す。

        Returns:
            以下のキーを持つ辞書:
                manual_edit_filter: True/False/None
                reviewed_at_filter: "unreviewed"/"reviewed"/None
                error_state_filter: "has_error"/"no_error"/None
                model_filter: litellm_model_id のリスト / None
        """
        manual_edit_filter = self._get_radio_value(self._manual_edit_group, [None, True, False])
        reviewed_at_filter = self._get_radio_value(self._reviewed_group, [None, "unreviewed", "reviewed"])
        error_state_filter = self._get_radio_value(self._error_group, [None, "has_error", "no_error"])

        selected_items = self._model_list.selectedItems()
        model_filter: list[str] | None = (
            [item.text() for item in selected_items] if selected_items else None
        )

        return {
            "manual_edit_filter": manual_edit_filter,
            "reviewed_at_filter": reviewed_at_filter,
            "annotation_review_warnings_only": self._get_radio_value(
                self._review_warnings_group, [None, True]
            ),
            "error_state_filter": error_state_filter,
            "model_filter": model_filter,
        }

    def set_review_warnings_only(self, enabled: bool) -> None:
        """Restore the saved review facet without executing a search."""
        self._review_warnings_buttons[int(enabled)].setChecked(True)

    def update_models(self, model_ids: list[str]) -> None:
        """モデルフィルタ用リストに model_ids を設定する。選択中のモデルは選んだまま保つ。

        Args:
            model_ids: litellm_model_id のリスト。
        """
        # 読み直しても選択中のモデル条件は保つ (取り込み後の再読込などで黙って外れないように)。
        # 新しい一覧に無い選択中のモデルも、条件として残すため項目に加える。
        selected = [item.text() for item in self._model_list.selectedItems()]
        items = list(model_ids) + [model_id for model_id in selected if model_id not in model_ids]
        self._model_list.blockSignals(True)
        try:
            self._model_list.clear()
            self._model_list.addItems(items)
            for i in range(self._model_list.count()):
                item = self._model_list.item(i)
                if item.text() in selected:
                    item.setSelected(True)
        finally:
            self._model_list.blockSignals(False)
        self._filter_model_list(self._model_search.text())

    def update_histogram(self, bins: list[tuple[datetime.date, datetime.date, int]]) -> None:
        """DATE ヒストグラムにデータを渡す。

        Args:
            bins: (開始日, 終了日 (含む), count) のリスト (ローカル暦日)。
        """
        self._histogram.update_histogram(bins)

    def set_histogram_selection(self, day_range: LocalDayRange | None) -> None:
        """登録日スライダーの範囲をヒストグラムの強調表示へ反映する。

        Args:
            day_range: 登録日フィルタの暦日範囲。フィルタ無効時は None。
        """
        self._histogram.set_selected_range(day_range)

    def reset_facet(self, key: str) -> None:
        """指定したファセット 1 つを初期値 (全て) へ戻し、facets_changed を emit する (Issue #1681)。

        Args:
            key: :meth:`get_facet_values` のキー。未知のキーは無視する。
        """
        radio_buttons = {
            "manual_edit_filter": self._manual_edit_buttons,
            "reviewed_at_filter": self._reviewed_buttons,
            "annotation_review_warnings_only": self._review_warnings_buttons,
            "error_state_filter": self._error_buttons,
        }
        if key in radio_buttons:
            radio_buttons[key][0].setChecked(True)
        elif key == "model_filter":
            self._model_list.clearSelection()
        else:
            return
        self._emit_facets_changed()

    def clear_all(self) -> None:
        """すべての facet を初期値（全て）にリセットする。"""
        # ラジオボタンを先頭（全て）に戻す
        for buttons in (
            self._manual_edit_buttons,
            self._reviewed_buttons,
            self._error_buttons,
            self._review_warnings_buttons,
        ):
            buttons[0].setChecked(True)
        self._model_search.clear()
        self._model_list.clearSelection()
        self._histogram.set_selected_range(None)

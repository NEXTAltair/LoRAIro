"""RegistrationSummaryWidget 単体テスト。

Wireframes v11 Frame 1「登録完了サマリ」。worker の
``DatabaseRegistrationResult`` を渡して View の描画・詳細行・シグナル発火・
✕ dismiss を検証する。QT_QPA_PLATFORM=offscreen ヘッドレス。
"""

from pathlib import Path

import pytest
from PySide6.QtWidgets import QLabel, QPushButton, QWidget

from lorairo.database.db_manager import RegistrationOutcome
from lorairo.gui.widgets.registration_summary_widget import RegistrationSummaryWidget
from lorairo.gui.workers.registration_worker import (
    DatabaseRegistrationResult,
    RegistrationDetailItem,
)


@pytest.fixture
def result() -> DatabaseRegistrationResult:
    """新規4 / 別版1 / 重複2 / エラー0 の登録結果。"""
    return DatabaseRegistrationResult(
        registered_count=4,
        skipped_count=2,
        error_count=0,
        processed_paths=[],
        total_processing_time=18.2,
        variant_count=1,
        directory=Path("/data/uploads/shiba_batch_07"),
        detail=[
            RegistrationDetailItem("shiba_a.jpg", RegistrationOutcome.REGISTERED, 12480),
            RegistrationDetailItem("shiba_close_v2.jpg", RegistrationOutcome.VARIANT, 12481),
            RegistrationDetailItem("shiba_007_copy.jpg", RegistrationOutcome.DUPLICATE, 4412),
            RegistrationDetailItem("shiba_012.png", RegistrationOutcome.DUPLICATE, 2871),
        ],
    )


def test_show_result_displays_directory_and_counts(qtbot, result):
    """show_result でヘッダにディレクトリ名と件数を表示し、パネルが可視になる。"""
    widget = RegistrationSummaryWidget()
    qtbot.addWidget(widget)

    widget.show_result(result)

    assert not widget.isHidden()
    header = widget.findChild(QLabel, "registrationSummaryHeader")
    counts = widget.findChild(QLabel, "registrationSummaryCounts")
    assert "shiba_batch_07" in header.text()
    counts_text = counts.text()
    assert "4" in counts_text  # 新規
    assert "1" in counts_text  # 別版
    assert "2" in counts_text  # skip


def test_dismiss_hides_widget(qtbot, result):
    """✕ クリックでパネルが非表示になる。"""
    widget = RegistrationSummaryWidget()
    qtbot.addWidget(widget)
    widget.show_result(result)
    assert not widget.isHidden()

    dismiss = widget.findChild(QPushButton, "registrationSummaryDismiss")
    dismiss.click()

    assert widget.isHidden()


def test_detail_rows_only_for_duplicate_and_variant(qtbot, result):
    """詳細リンクは DUPLICATE / VARIANT のみ生成される（REGISTERED は出さない）。"""
    widget = RegistrationSummaryWidget()
    qtbot.addWidget(widget)

    widget.show_result(result)

    links = [
        b
        for b in widget.findChildren(QPushButton)
        if b.objectName().startswith("registrationSummaryImageLink_")
    ]
    linked_ids = {b.objectName().rsplit("_", 1)[1] for b in links}
    # VARIANT 12481, DUPLICATE 4412 / 2871 の3件。REGISTERED 12480 は含めない。
    assert linked_ids == {"12481", "4412", "2871"}


def test_link_click_emits_view_image_requested(qtbot, result):
    """詳細行リンクのクリックで view_image_requested(image_id) が発火する。"""
    widget = RegistrationSummaryWidget()
    qtbot.addWidget(widget)
    widget.show_result(result)

    link = widget.findChild(QPushButton, "registrationSummaryImageLink_4412")
    with qtbot.waitSignal(widget.view_image_requested, timeout=1000) as blocker:
        link.click()

    assert blocker.args == [4412]


def test_toggle_shows_and_hides_detail(qtbot, result):
    """詳細は既定で折りたたまれ、トグルで開閉する。"""
    widget = RegistrationSummaryWidget()
    qtbot.addWidget(widget)
    widget.show_result(result)

    toggle = widget.findChild(QPushButton, "registrationSummaryToggle")
    container = widget.findChild(QWidget, "registrationSummaryDetail")

    assert container.isHidden()
    toggle.click()
    assert not container.isHidden()
    toggle.click()
    assert container.isHidden()


def test_detail_rows_capped_with_overflow_label(qtbot):
    """大量の重複/別版でも行数を上限で打ち切り、残数を「他 N件」で示す。

    非スクロールのパネルに数百〜数千行を一度に積んで GUI を固めないため
    (PR #762 Codex P2)。
    """
    detail = [
        RegistrationDetailItem(f"dup_{i}.jpg", RegistrationOutcome.DUPLICATE, 1000 + i)
        for i in range(RegistrationSummaryWidget.MAX_DETAIL_ROWS + 7)
    ]
    result = DatabaseRegistrationResult(
        registered_count=0,
        skipped_count=len(detail),
        error_count=0,
        processed_paths=[],
        total_processing_time=5.0,
        variant_count=0,
        directory=Path("/data/big_batch"),
        detail=detail,
    )

    widget = RegistrationSummaryWidget()
    qtbot.addWidget(widget)
    widget.show_result(result)

    links = [
        b
        for b in widget.findChildren(QPushButton)
        if b.objectName().startswith("registrationSummaryImageLink_")
    ]
    assert len(links) == RegistrationSummaryWidget.MAX_DETAIL_ROWS

    overflow = widget.findChild(QLabel, "registrationSummaryOverflow")
    assert overflow is not None
    assert "7" in overflow.text()  # 残り7件


def test_buttons_have_tooltips(qtbot):
    """Issue #1571: トグルボタンと閉じるボタンにツールチップが設定されている。"""
    widget = RegistrationSummaryWidget()
    qtbot.addWidget(widget)
    assert widget._dismiss_button.toolTip() == "サマリーを閉じる"
    assert widget._toggle_button.toolTip() != ""


def test_cancelled_result_shows_interrupted_state(qtbot, result):
    """中断した登録は「登録中断」と処理済み件数・中断対象・再登録の案内を示す (#1621)。"""
    from dataclasses import replace

    widget = RegistrationSummaryWidget()
    qtbot.addWidget(widget)

    widget.show_result(replace(result, cancelled=True, total_count=12, interrupted_file="shiba_013.png"))

    header = widget.findChild(QLabel, "registrationSummaryHeader").text()
    assert header.startswith("■ 登録中断 — shiba_batch_07 · 7/12枚処理済み")
    assert "登録完了" not in header
    status = widget.findChild(QLabel, "registrationSummaryCancelNote")
    assert status is not None and not status.isHidden()
    assert "shiba_013.png" in status.text()
    assert "同じフォルダを再登録" in status.text()


def test_completed_result_hides_cancel_note(qtbot, result):
    """完了した登録ではキャンセル注記を出さない (前回の中断表示を引きずらない)。"""
    from dataclasses import replace

    widget = RegistrationSummaryWidget()
    qtbot.addWidget(widget)
    widget.show_result(replace(result, cancelled=True, total_count=12))

    widget.show_result(result)

    assert widget.findChild(QLabel, "registrationSummaryHeader").text().startswith("✓ 登録完了")
    assert widget.findChild(QLabel, "registrationSummaryCancelNote").isHidden()


def test_counts_label_shows_common_tag_total(qtbot):
    """全画像タグとサブフォルダ共通タグの合計を件数欄に出す (#1680)。"""
    widget = RegistrationSummaryWidget()
    qtbot.addWidget(widget)
    result = DatabaseRegistrationResult(3, 0, 0, [], 1.0, directory=Path("d"))
    result.folder_tag_added_count = 2
    result.all_image_tag_added_count = 6
    widget.show_result(result)
    assert widget._counts_label.text().endswith(" · 共通タグ +8")


def test_counts_label_omits_common_tags_when_zero(qtbot):
    widget = RegistrationSummaryWidget()
    qtbot.addWidget(widget)
    widget.show_result(DatabaseRegistrationResult(3, 0, 0, [], 1.0, directory=Path("d")))
    assert "共通タグ" not in widget._counts_label.text()


def test_shows_dataset_import_result(qtbot):
    """学習データセットの取り込み結果も同じサマリー欄に出す (#1680)。"""
    from lorairo.services.dataset_import_service import DatasetImportResult

    widget = RegistrationSummaryWidget()
    qtbot.addWidget(widget)
    widget.show()
    result = DatasetImportResult(
        dataset_id=1,
        version_id=3,
        folder_count=3,
        image_count=132,
        skipped_images=1,
        training_config_ids=[9],
        images_without_text=14,
    )
    widget.show_dataset_import_result(result, "mychar")
    assert widget.isVisible()
    assert widget._header_label.text() == "✓ 取り込み完了 — mychar · 132枚"
    assert widget._counts_label.text() == "フォルダ 3 · skip 1 · テキスト無し 14 · 学習設定 1"
    assert not widget._detail_container.isVisibleTo(widget)
    assert not widget._toggle_button.isVisibleTo(widget)
    assert not widget._cancel_note_label.isVisibleTo(widget)

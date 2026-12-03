"""`KohyaVersionPanel` の GUI テスト (Issue #1456, #1683, #1676)。

データセットタブに置く版の一覧・操作パネル (旧 `KohyaVersionPanel`)。
一時 DB に版を作り、版の一覧 → 選択 → 詳細表示 → 書き出しを worker 経由で通す。
QMessageBox / message_box は tests/unit/gui/conftest.py の autouse で抑止される。
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import QThread
from PySide6.QtWidgets import QApplication, QMessageBox
from pytestqt.qtbot import QtBot
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from lorairo.database.db_core import create_db_engine
from lorairo.database.repository.dataset import (
    DatasetRepository,
    FolderImageSpec,
    FolderSnapshot,
    FolderSpec,
    LearningTextSpec,
    TrainingConfigSpec,
)
from lorairo.database.schema import (
    KOHYA_DATASET_LITELLM_ID,
    MANUAL_EDIT_LITELLM_ID,
    Base,
    Image,
    Model,
    Tag,
)
from lorairo.gui.widgets import kohya_version_panel as dialog_module
from lorairo.gui.widgets.kohya_version_panel import KohyaVersionPanel
from lorairo.gui.workers.kohya_version_workers import FolderSettingsChange

pytestmark = [pytest.mark.unit, pytest.mark.gui]

_TIMEOUT_MS = 10000


@pytest.fixture(scope="module")
def schema_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """スキーマ作成済みの空 DB ファイル (モジュール内で 1 回だけ作る)。

    ``create_all`` は DDL ごとに fsync が走り 1 回 0.5 秒ほどかかるため、作成済みの
    ファイルをテストごとに複製する。各テストは複製を受け取るので、DB を書き換えても
    他のテストに影響しない。
    """
    path = tmp_path_factory.mktemp("kohya_template") / "template.db"
    eng = create_db_engine(f"sqlite:///{path}")
    Base.metadata.create_all(eng)
    eng.dispose()
    # 複製元に未反映のジャーナルが残っていないこと (複製が不完全にならない)
    leftovers = [p.name for p in path.parent.iterdir() if p != path]
    assert leftovers == [], f"テンプレート DB にジャーナルが残っている: {leftovers}"
    return path


@pytest.fixture
def engine(tmp_path: Path, schema_template: Path) -> Iterator[Engine]:
    db_path = tmp_path / "dialog.db"
    shutil.copyfile(schema_template, db_path)
    eng = create_db_engine(f"sqlite:///{db_path}")
    yield eng
    eng.dispose()


@pytest.fixture
def session_factory(engine: Engine) -> Callable[[], Session]:
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture
def repo(session_factory: Callable[[], Session]) -> DatasetRepository:
    return DatasetRepository(session_factory=session_factory)


def _make_image(session_factory: Callable[[], Session], tmp_path: Path, uuid: str) -> int:
    path = tmp_path / "stored" / f"{uuid}.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"png-" + uuid.encode())
    with session_factory() as session:
        image = Image(
            uuid=uuid,
            phash=f"phash-{uuid}",
            original_image_path=str(path),
            stored_image_path=str(path),
            width=64,
            height=64,
            format="PNG",
            extension=".png",
            filename=path.name,
        )
        session.add(image)
        session.commit()
        image_id: int = image.id
    return image_id


def _config(unmapped: dict[str, object]) -> TrainingConfigSpec:
    return TrainingConfigSpec(
        source_kind="kohya_gui_json",
        source_file_name="config.json",
        raw_content="{}",
        normalized_json=json.dumps({"learning_rate": 0.0001}),
        unmapped_json=json.dumps(unmapped),
    )


@pytest.fixture
def version_id(repo: DatasetRepository, session_factory: Callable[[], Session], tmp_path: Path) -> int:
    image_id = _make_image(session_factory, tmp_path, "img-a")
    dataset_id = repo.ensure_dataset("kariginu")
    vid = repo.create_version(dataset_id, "v01")
    repo.add_folder(
        vid,
        FolderSpec(
            dir_name="10_kariginu", name="kariginu", num_repeats=10, trigger_word="Kari", position=0
        ),
        [
            FolderImageSpec(
                image_id=image_id,
                file_stem="a",
                texts=[
                    LearningTextSpec(extension=".txt", raw_text="Kari, smile", elements=["Kari", "smile"])
                ],
            )
        ],
    )
    repo.add_training_config(dataset_id, vid, _config({"LoRA_type": "LyCORIS/BOFT"}))
    return vid


def _open(qtbot: QtBot, repo: DatasetRepository) -> KohyaVersionPanel:
    dialog = KohyaVersionPanel(repo)
    qtbot.addWidget(dialog)
    qtbot.waitUntil(lambda: dialog.version_table.rowCount() > 0, timeout=_TIMEOUT_MS)
    return dialog


def _select_first_version(qtbot: QtBot, dialog: KohyaVersionPanel) -> None:
    dialog.version_table.selectRow(0)
    qtbot.waitUntil(lambda: dialog.folder_table.rowCount() > 0, timeout=_TIMEOUT_MS)


def test_lists_versions_and_shows_folders(qtbot: QtBot, repo: DatasetRepository, version_id: int) -> None:
    dialog = _open(qtbot, repo)

    row = [dialog.version_table.item(0, column).text() for column in range(5)]
    assert row == ["kariginu", "v01", str(version_id), "-", "1"]
    assert dialog.version_table.item(0, 5).text() == "1"

    _select_first_version(qtbot, dialog)

    folder_row = [dialog.folder_table.item(0, column).text() for column in range(4)]
    assert folder_row == ["10_kariginu", "10", "1", "Kari"]
    # 「書き出さない」+ 学習設定 1 件
    assert dialog.config_combo.count() == 2
    assert dialog.export_button.isEnabled() is False


def test_unmapped_keys_are_shown_for_selected_config(
    qtbot: QtBot, repo: DatasetRepository, version_id: int
) -> None:
    dialog = _open(qtbot, repo)
    _select_first_version(qtbot, dialog)

    assert dialog.unmapped_label.isHidden()
    dialog.config_combo.setCurrentIndex(1)

    assert not dialog.unmapped_label.isHidden()
    assert "LoRA_type" in dialog.unmapped_label.text()


def test_export_writes_kohya_layout_and_reports(
    qtbot: QtBot,
    repo: DatasetRepository,
    version_id: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    infos: list[str] = []
    monkeypatch.setattr(dialog_module, "show_information", lambda _p, _t, text, *a: infos.append(text))
    dialog = _open(qtbot, repo)
    _select_first_version(qtbot, dialog)
    out_dir = tmp_path / "out"
    dialog.output_dir_edit.setText(str(out_dir))
    assert dialog.export_button.isEnabled()

    dialog.export_button.click()
    qtbot.waitUntil(lambda: bool(infos), timeout=_TIMEOUT_MS)

    assert (out_dir / "10_kariginu" / "a.txt").read_text(encoding="utf-8") == "Kari, smile"
    assert (out_dir / "10_kariginu" / "a.png").is_file()
    assert (out_dir / "dataset_config.toml").is_file()
    assert not (out_dir / "training_config.toml").exists()
    assert "画像数: 1" in infos[0]
    assert not dialog.is_busy


def test_export_with_unmapped_config_asks_and_can_be_declined(
    qtbot: QtBot,
    repo: DatasetRepository,
    version_id: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []

    def decline(*args: object, **kwargs: object) -> QMessageBox.StandardButton:
        asked.append(str(args[2]))
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", decline)
    dialog = _open(qtbot, repo)
    _select_first_version(qtbot, dialog)
    dialog.config_combo.setCurrentIndex(1)
    out_dir = tmp_path / "out"
    dialog.output_dir_edit.setText(str(out_dir))

    dialog.export_button.click()

    assert asked and "未変換" in asked[0]
    assert not out_dir.exists()


def test_export_with_config_writes_training_toml(
    qtbot: QtBot,
    repo: DatasetRepository,
    version_id: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    infos: list[str] = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(dialog_module, "show_information", lambda _p, _t, text, *a: infos.append(text))
    dialog = _open(qtbot, repo)
    _select_first_version(qtbot, dialog)
    dialog.config_combo.setCurrentIndex(1)
    out_dir = tmp_path / "out"
    dialog.output_dir_edit.setText(str(out_dir))

    dialog.export_button.click()
    qtbot.waitUntil(lambda: bool(infos), timeout=_TIMEOUT_MS)

    assert (out_dir / "training_config.toml").is_file()


def test_export_to_non_empty_dir_is_rejected_before_worker(
    qtbot: QtBot,
    repo: DatasetRepository,
    version_id: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(dialog_module, "show_warning", lambda _p, _t, text, *a: warnings.append(text))
    dialog = _open(qtbot, repo)
    _select_first_version(qtbot, dialog)
    out_dir = tmp_path / "busy"
    out_dir.mkdir()
    (out_dir / "keep.txt").write_text("x", encoding="utf-8")
    dialog.output_dir_edit.setText(str(out_dir))

    dialog.export_button.click()

    assert warnings and "空のディレクトリではありません" in warnings[0]
    assert sorted(p.name for p in out_dir.iterdir()) == ["keep.txt"]


def test_export_error_is_reported(
    qtbot: QtBot,
    repo: DatasetRepository,
    version_id: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """保存済み画像が無いなど service が失敗したら、警告を出して再び操作できる。"""
    warnings: list[str] = []
    monkeypatch.setattr(dialog_module, "show_warning", lambda _p, _t, text, *a: warnings.append(text))
    for stored in (tmp_path / "stored").iterdir():
        stored.unlink()
    dialog = _open(qtbot, repo)
    _select_first_version(qtbot, dialog)
    dialog.output_dir_edit.setText(str(tmp_path / "out"))

    dialog.export_button.click()
    qtbot.waitUntil(lambda: bool(warnings), timeout=_TIMEOUT_MS)

    assert dialog.export_button.isEnabled()
    assert not dialog.is_busy


def test_empty_database_shows_message(qtbot: QtBot, repo: DatasetRepository) -> None:
    dialog = KohyaVersionPanel(repo)
    qtbot.addWidget(dialog)

    qtbot.waitUntil(lambda: "ありません" in dialog.status_label.text(), timeout=_TIMEOUT_MS)
    assert dialog.version_table.rowCount() == 0


def test_copy_tags_dry_run_cancel_writes_nothing(
    qtbot: QtBot,
    repo: DatasetRepository,
    session_factory: Callable[[], Session],
    version_id: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """タグ反映で dry-run 確認をキャンセルしたら、DB には 1 件も書き込まない (#1490)。"""
    asked: list[str] = []

    def decline(*args: object, **_kwargs: object) -> QMessageBox.StandardButton:
        asked.append(str(args[2]))
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", decline)
    dialog = _open(qtbot, repo)
    _select_first_version(qtbot, dialog)
    assert dialog.copy_tags_button.isEnabled()

    dialog.copy_tags_button.click()
    qtbot.waitUntil(lambda: bool(asked), timeout=_TIMEOUT_MS)

    assert "追加予定タグ数: 2" in asked[0]
    # 手動タグ・却下済みの語で飛ばす件数も確認できる (ADR 0104 §7、Issue #1736)
    assert "手動タグがあるため追加しない数: 0" in asked[0]
    assert "却下済みのため追加しない数: 0" in asked[0]
    with session_factory() as session:
        assert session.query(Tag).count() == 0


def test_copy_tags_confirm_writes_tags_and_reports_summary(
    qtbot: QtBot,
    repo: DatasetRepository,
    session_factory: Callable[[], Session],
    version_id: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """タグ反映で dry-run 確認を承認したら worker で書き込み、結果サマリを表示する (#1490)。"""
    asked: list[str] = []
    infos: list[str] = []

    def confirm(*args: object, **_kwargs: object) -> QMessageBox.StandardButton:
        asked.append(str(args[2]))
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", confirm)
    monkeypatch.setattr(dialog_module, "show_information", lambda _p, _t, text, *a: infos.append(text))
    dialog = _open(qtbot, repo)
    _select_first_version(qtbot, dialog)
    # 特定フォルダ "10_kariginu" を選ぶ
    assert dialog.tag_folder_combo.count() == 2
    dialog.tag_folder_combo.setCurrentIndex(1)

    dialog.copy_tags_button.click()
    qtbot.waitUntil(lambda: bool(infos), timeout=_TIMEOUT_MS)

    assert asked and "10_kariginu" in asked[0]
    assert "追加タグ数: 2" in infos[0]
    with session_factory() as session:
        tags = (
            session.query(Tag.tag, Model.litellm_model_id)
            .join(Model, Tag.model_id == Model.id)
            .order_by(Tag.tag)
            .all()
        )
    assert tags == [("Kari", KOHYA_DATASET_LITELLM_ID), ("smile", KOHYA_DATASET_LITELLM_ID)]


def test_revoke_tags_dry_run_cancel_and_confirm_preserves_other_models(
    qtbot: QtBot,
    repo: DatasetRepository,
    session_factory: Callable[[], Session],
    version_id: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """タグ取り消しは dry-run キャンセルで何も消さず、承認時は KOHYA_DATASET のみ削除し他モデルを残す (#1490)。"""
    repo.copy_learning_texts_to_tags(version_id)
    with session_factory() as session:
        image_id = session.query(Image.id).first()[0]
        manual = Model(name="MANUAL_EDIT", provider="user", litellm_model_id=MANUAL_EDIT_LITELLM_ID)
        session.add(manual)
        session.flush()
        session.add(
            Tag(
                image_id=image_id,
                model_id=manual.id,
                tag="manual_keep",
                existing=False,
                is_edited_manually=True,
            )
        )
        session.commit()

    asked: list[str] = []
    infos: list[str] = []
    decision = QMessageBox.StandardButton.No

    def answer(*args: object, **_kwargs: object) -> QMessageBox.StandardButton:
        asked.append(str(args[2]))
        return decision

    monkeypatch.setattr(QMessageBox, "question", answer)
    monkeypatch.setattr(dialog_module, "show_information", lambda _p, _t, text, *a: infos.append(text))
    dialog = _open(qtbot, repo)
    _select_first_version(qtbot, dialog)

    # 1. キャンセル時は削除しない
    dialog.revoke_tags_button.click()
    qtbot.waitUntil(lambda: len(asked) == 1, timeout=_TIMEOUT_MS)
    assert "削除予定タグ数: 2" in asked[0]
    with session_factory() as session:
        assert session.query(Tag).count() == 3

    # 2. 承認時は KOHYA_DATASET の 2 件だけ削除し、MANUAL_EDIT の 1 件は残す
    decision = QMessageBox.StandardButton.Yes
    dialog.revoke_tags_button.click()
    qtbot.waitUntil(lambda: bool(infos), timeout=_TIMEOUT_MS)

    assert "削除タグ数: 2" in infos[0]
    with session_factory() as session:
        remaining = (
            session.query(Tag.tag, Model.litellm_model_id).join(Model, Tag.model_id == Model.id).all()
        )
    assert remaining == [("manual_keep", MANUAL_EDIT_LITELLM_ID)]


def test_working_version_status_and_commit_discard_buttons(
    qtbot: QtBot,
    repo: DatasetRepository,
    version_id: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1564: 作業版の状態 (編集中/確定済) 表示と確定・破棄ボタンの動作を検証する。"""
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    dataset_id = repo.ensure_dataset("kariginu")
    working = repo.create_working_version(dataset_id, base_version_id=version_id, version_name="v02-work")

    dialog = _open(qtbot, repo)
    qtbot.waitUntil(lambda: dialog.version_table.rowCount() == 2, timeout=_TIMEOUT_MS)

    assert "KOHYA_DATASET" not in dialog.revoke_tags_button.toolTip()
    assert "Kohya データセット" in dialog.revoke_tags_button.toolTip()

    assert dialog.version_table.item(0, 7).text() == "確定済"
    assert dialog.version_table.item(1, 7).text() == "編集中"

    # 確定済みの版を選択したときは作業版ボタンは無効
    _select_first_version(qtbot, dialog)
    assert not dialog.commit_working_button.isEnabled()
    assert not dialog.discard_working_button.isEnabled()

    # 作業版を選択すると確定・破棄ボタンが有効になり、確定で「確定済」へ変わる
    dialog.version_table.selectRow(1)
    qtbot.waitUntil(
        lambda: dialog._detail is not None and dialog._detail.version_id == working.id, timeout=_TIMEOUT_MS
    )
    assert dialog.commit_working_button.isEnabled()
    assert dialog.discard_working_button.isEnabled()
    assert "編集中" in dialog.status_label.text()

    dialog.commit_working_button.click()
    qtbot.waitUntil(
        lambda: dialog.version_table.item(1, 7).text() == "確定済",
        timeout=_TIMEOUT_MS,
    )
    assert not dialog.commit_working_button.isEnabled()

    # 新たに作業版を作成して破棄ボタンを検証
    working2 = repo.create_working_version(dataset_id, base_version_id=version_id, version_name="v03-work")
    dialog.load_versions()
    qtbot.waitUntil(lambda: dialog.version_table.rowCount() == 3, timeout=_TIMEOUT_MS)
    dialog.version_table.selectRow(2)
    qtbot.waitUntil(
        lambda: dialog._detail is not None and dialog._detail.version_id == working2.id, timeout=_TIMEOUT_MS
    )
    dialog.discard_working_button.click()
    qtbot.waitUntil(lambda: dialog.version_table.rowCount() == 2, timeout=_TIMEOUT_MS)
    # 破棄で選択が移ると詳細の読み直しが始まる。終わってから破棄する (teardown 中に結果が届かない)
    qtbot.waitUntil(lambda: dialog._worker_manager.get_active_worker_count() == 0, timeout=_TIMEOUT_MS)


def test_create_working_edit_folder_settings_and_export(
    qtbot: QtBot,
    repo: DatasetRepository,
    version_id: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1699: 取り込んだ版から作業版を作り、トリガーワード・繰り返し回数を直して確定すると書き出しに出る。"""
    infos: list[str] = []
    monkeypatch.setattr(dialog_module, "show_information", lambda _p, _t, text, *a: infos.append(text))
    dialog = _open(qtbot, repo)
    _select_first_version(qtbot, dialog)
    # 確定済みの版は直接編集できず、作業版を作る操作だけが有効
    assert dialog.create_working_button.isEnabled()
    assert not dialog.edit_folders_button.isEnabled()

    dialog.create_working_button.click()
    # 作った作業版が選ばれ、編集できるようになる
    qtbot.waitUntil(
        lambda: (
            dialog.version_table.rowCount() == 2
            and dialog._detail is not None
            and dialog._detail.version_id != version_id
        ),
        timeout=_TIMEOUT_MS,
    )
    qtbot.waitUntil(lambda: dialog.edit_folders_button.isEnabled(), timeout=_TIMEOUT_MS)
    assert "作業版を作りました" in dialog.status_label.text()
    # 1 データセットに作業版は 1 つまでなので、続けて作る操作は無効
    assert not dialog.create_working_button.isEnabled()
    working_id = dialog._detail.version_id
    folder = dialog._detail.snapshot.folders[0]

    asked: list[list[str]] = []

    def fake_ask(folders: list[FolderSnapshot]) -> list[FolderSettingsChange]:
        asked.append([f.dir_name for f in folders])
        return [FolderSettingsChange(folder.id, 3, "Kariginu")]

    monkeypatch.setattr(dialog, "_ask_folder_changes", fake_ask)
    dialog.edit_folders_button.click()
    qtbot.waitUntil(
        lambda: (
            dialog.folder_table.rowCount() == 1 and dialog.folder_table.item(0, 0).text() == "3_kariginu"
        ),
        timeout=_TIMEOUT_MS,
    )
    assert asked == [["10_kariginu"]]
    assert dialog.folder_table.item(0, 1).text() == "3"
    assert dialog.folder_table.item(0, 3).text() == "Kariginu"
    assert "設定を保存しました" in dialog.status_label.text()

    dialog.commit_working_button.click()
    qtbot.waitUntil(lambda: dialog.version_table.item(1, 7).text() == "確定済", timeout=_TIMEOUT_MS)
    out_dir = tmp_path / "out"
    dialog.output_dir_edit.setText(str(out_dir))
    dialog.export_button.click()
    qtbot.waitUntil(lambda: bool(infos), timeout=_TIMEOUT_MS)

    # 旧トリガーワード Kari を Kariginu に付け替え、フォルダ名と繰り返し回数も変わる
    assert (out_dir / "3_kariginu" / "a.txt").read_text(encoding="utf-8") == "Kariginu, smile"
    assert "num_repeats = 3" in (out_dir / "dataset_config.toml").read_text(encoding="utf-8")
    # 取り込んだ版はそのまま
    original = repo.get_version_snapshot(version_id).folders[0]
    assert (original.dir_name, original.trigger_word) == ("10_kariginu", "Kari")
    assert repo.get_version_snapshot(working_id).is_working is False


def test_edit_folders_without_changes_saves_nothing(
    qtbot: QtBot, repo: DatasetRepository, version_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1699: 値を変えずに保存したら worker を起こさない。キャンセルなら何もしない。"""
    dataset_id = repo.ensure_dataset("kariginu")
    repo.create_working_version(dataset_id, base_version_id=version_id)
    dialog = _open(qtbot, repo)
    qtbot.waitUntil(lambda: dialog.version_table.rowCount() == 2, timeout=_TIMEOUT_MS)
    dialog.version_table.selectRow(1)
    qtbot.waitUntil(lambda: dialog.edit_folders_button.isEnabled(), timeout=_TIMEOUT_MS)
    started: list[str] = []
    monkeypatch.setattr(dialog, "_start_worker", lambda worker_id, *a: started.append(worker_id))

    monkeypatch.setattr(dialog, "_ask_folder_changes", lambda folders: None)
    dialog.edit_folders_button.click()
    monkeypatch.setattr(dialog, "_ask_folder_changes", lambda folders: [])
    dialog.edit_folders_button.click()

    assert started == []
    assert dialog.status_label.text() == "フォルダの設定は変わっていません"
    assert not dialog.is_busy


def test_dialog_buttons_have_tooltips(qtbot: QtBot, repo: DatasetRepository) -> None:
    """Issue #1571: 主要アクションボタンにツールチップが設定されている。"""
    dialog = KohyaVersionPanel(repo)
    qtbot.addWidget(dialog)
    assert dialog.browse_button.toolTip() != ""
    assert dialog.copy_tags_button.toolTip() != ""
    assert dialog.export_button.toolTip() != ""
    assert dialog.revoke_tags_button.toolTip() != ""
    assert dialog.commit_working_button.toolTip() != ""
    assert dialog.discard_working_button.toolTip() != ""
    assert dialog.create_working_button.toolTip() != ""
    assert dialog.edit_folders_button.toolTip() != ""
    # 起動時の一覧読み込みが終わる前に破棄すると QThread が実行中のまま消えて落ちるので待つ
    qtbot.waitUntil(lambda: dialog._worker_manager.get_active_worker_count() == 0, timeout=_TIMEOUT_MS)


def _is_gui_thread() -> bool:
    app = QApplication.instance()
    return app is not None and QThread.currentThread() is app.thread()


def test_worker_results_are_handled_on_gui_thread(
    qtbot: QtBot,
    repo: DatasetRepository,
    version_id: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1676: worker の結果 (成功・失敗) を受ける処理は GUI スレッドで実行される。"""
    warnings: list[str] = []
    monkeypatch.setattr(dialog_module, "show_warning", lambda _p, _t, text, *a: warnings.append(text))
    dialog = _open(qtbot, repo)
    threads: dict[str, bool] = {}

    original_detail = dialog._on_detail_loaded
    original_failed = dialog._on_task_failed

    def _record_detail(generation: int, detail: object) -> None:
        threads["detail"] = _is_gui_thread()
        original_detail(generation, detail)

    def _record_failed(task: str, message: str) -> None:
        threads[f"failed:{task}"] = _is_gui_thread()
        original_failed(task, message)

    monkeypatch.setattr(dialog, "_on_detail_loaded", _record_detail)
    monkeypatch.setattr(dialog, "_on_task_failed", _record_failed)

    _select_first_version(qtbot, dialog)
    assert threads["detail"] is True

    # 保存済み画像を消して書き出しを失敗させ、失敗の受け口も GUI スレッドで走ることを見る
    for stored in (tmp_path / "stored").iterdir():
        stored.unlink()
    dialog.output_dir_edit.setText(str(tmp_path / "out"))
    dialog.export_button.click()
    qtbot.waitUntil(lambda: bool(warnings), timeout=_TIMEOUT_MS)
    assert threads["failed:export"] is True


def test_reload_keeps_selected_version(qtbot: QtBot, repo: DatasetRepository, version_id: int) -> None:
    """#1683: タブ表示時の読み直しでも、選択中の版が残っていれば選択を保つ。"""
    dialog = _open(qtbot, repo)
    _select_first_version(qtbot, dialog)
    dataset_id = repo.ensure_dataset("other")
    repo.create_version(dataset_id, "v02")

    dialog.load_versions()
    qtbot.waitUntil(lambda: dialog.version_table.rowCount() == 2, timeout=_TIMEOUT_MS)

    selected = dialog.selected_version()
    assert selected is not None and selected.version_id == version_id
    qtbot.waitUntil(lambda: dialog.folder_table.rowCount() == 1, timeout=_TIMEOUT_MS)


def test_shutdown_cancels_running_workers(qtbot: QtBot, repo: DatasetRepository) -> None:
    """メインウィンドウを閉じるときの shutdown で、実行中の worker の受け口を捨てる。"""
    dialog = KohyaVersionPanel(repo)
    qtbot.addWidget(dialog)

    dialog.shutdown()

    assert dialog._worker_routes == {}
    assert dialog._worker_manager.get_active_worker_count() == 0


def test_close_cancels_running_workers(qtbot: QtBot, repo: DatasetRepository) -> None:
    """単独で閉じたときも worker を止め、破棄後に結果が届かないようにする。"""
    dialog = KohyaVersionPanel(repo)
    qtbot.addWidget(dialog)
    dialog.show()

    dialog.close()

    assert dialog._worker_routes == {}
    assert dialog._worker_manager.get_active_worker_count() == 0


def test_reload_keeps_config_and_folder_choice(
    qtbot: QtBot, repo: DatasetRepository, version_id: int, tmp_path: Path
) -> None:
    """#1693 Codex P2: 同じ版を選び直す読み直しで、学習設定・対象フォルダ・書き出し先を保つ。

    学習設定が「書き出さない」へ戻ると training_config.toml が書き出しから漏れ、対象フォルダが
    「全フォルダ」へ戻るとタグ反映・取消の対象が広がるため。
    """
    dialog = _open(qtbot, repo)
    _select_first_version(qtbot, dialog)
    dialog.config_combo.setCurrentIndex(1)
    dialog.tag_folder_combo.setCurrentIndex(1)
    config_id = dialog.config_combo.currentData()
    out_dir = str(tmp_path / "out")
    dialog.output_dir_edit.setText(out_dir)
    assert config_id is not None
    assert dialog.tag_folder_combo.currentData() == "10_kariginu"
    generation = dialog._detail_generation

    dialog.load_versions()
    qtbot.waitUntil(
        lambda: dialog._detail_generation > generation and dialog._detail is not None,
        timeout=_TIMEOUT_MS,
    )

    assert dialog.config_combo.currentData() == config_id
    assert dialog.tag_folder_combo.currentData() == "10_kariginu"
    assert dialog.output_dir_edit.text() == out_dir
    assert not dialog.unmapped_label.isHidden()
    qtbot.waitUntil(lambda: dialog._worker_manager.get_active_worker_count() == 0, timeout=_TIMEOUT_MS)


def test_selecting_other_version_does_not_restore_previous_choice(
    qtbot: QtBot, repo: DatasetRepository, version_id: int
) -> None:
    """読み直しの途中で利用者が別の版を選んだら、前の版の学習設定は戻さない。"""
    dataset_id = repo.ensure_dataset("other")
    repo.create_version(dataset_id, "v02")
    dialog = _open(qtbot, repo)
    qtbot.waitUntil(lambda: dialog.version_table.rowCount() == 2, timeout=_TIMEOUT_MS)
    first_row = next(r for r in range(2) if dialog.version_table.item(r, 2).text() == str(version_id))
    other_row = 1 - first_row
    dialog.version_table.selectRow(first_row)
    qtbot.waitUntil(lambda: dialog.folder_table.rowCount() > 0, timeout=_TIMEOUT_MS)
    dialog.config_combo.setCurrentIndex(1)

    dialog.load_versions()
    dialog.version_table.selectRow(other_row)
    qtbot.waitUntil(
        lambda: dialog._detail is not None and dialog._detail.version_id != version_id,
        timeout=_TIMEOUT_MS,
    )

    assert dialog._pending_detail_restore is None
    assert dialog.config_combo.currentData() is None
    qtbot.waitUntil(lambda: dialog._worker_manager.get_active_worker_count() == 0, timeout=_TIMEOUT_MS)

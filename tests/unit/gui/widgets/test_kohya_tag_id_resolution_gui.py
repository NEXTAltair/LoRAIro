"""Kohya データセット タグの tag_id 再照会の GUI 導線のテスト (Issue #1705)。

`KohyaVersionPanel` の「タグ ID を再照会」で、既存タグは紐付け、未登録タグは
`UnregisteredTagsDialog` で選んだものだけ登録されることを確かめる。tag_db は fake に置き換える。
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from pytestqt.qtbot import QtBot
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from lorairo.database.db_core import create_db_engine
from lorairo.database.repository.annotation_record import TagIdResolution
from lorairo.database.repository.dataset import (
    DatasetRepository,
    FolderImageSpec,
    FolderSpec,
    LearningTextSpec,
    TagIdBackfillResult,
)
from lorairo.database.schema import Base, Image, Tag
from lorairo.gui.widgets import kohya_version_panel as panel_module
from lorairo.gui.widgets.kohya_version_panel import KohyaVersionPanel
from lorairo.gui.widgets.unregistered_tags_dialog import UnregisteredTagsDialog
from lorairo.services.tag_id_resolution_service import TagIdResolutionService

pytestmark = [pytest.mark.unit, pytest.mark.gui]

_TIMEOUT_MS = 10000


class _FakeBackend:
    def __init__(self, known: dict[str, int]) -> None:
        self.known = dict(known)

    def resolve_tag_ids(
        self, normalized_tags: set[str], *, register: Collection[str] | None = None
    ) -> TagIdResolution:
        found = {tag: self.known[tag] for tag in normalized_tags if tag in self.known}
        missing = normalized_tags - set(found)
        registered: dict[str, int] = {}
        for tag in sorted(missing & set(register or ())):
            registered[tag] = self.known[tag] = 1000 + len(self.known)
        return TagIdResolution(
            tag_ids={**found, **registered},
            unregistered=frozenset(missing - set(registered)),
            registered=frozenset(registered),
            available=True,
        )


@pytest.fixture
def session_factory(tmp_path: Path) -> Iterator[Callable[[], Session]]:
    engine: Engine = create_db_engine(f"sqlite:///{tmp_path / 'panel_tag_id.db'}")
    Base.metadata.create_all(engine)
    yield sessionmaker(autocommit=False, autoflush=False, bind=engine)
    engine.dispose()


def _seed_untagged_rows(session_factory: Callable[[], Session]) -> None:
    """照会なしで写した (tag_id 空の) KOHYA_DATASET 行を作る。"""
    plain = DatasetRepository(session_factory=session_factory)
    with session_factory() as session:
        image = Image(
            uuid="img-a",
            phash="phash-a",
            original_image_path="/tmp/a.png",
            stored_image_path="/tmp/a.png",
            width=64,
            height=64,
            format="PNG",
            extension=".png",
            filename="a.png",
        )
        session.add(image)
        session.commit()
        image_id = image.id
    dataset_id = plain.ensure_dataset("kariginu")
    version_id = plain.create_version(dataset_id, "v01")
    elements = ["Kari", "smile", "my trigger"]
    plain.add_folder(
        version_id,
        FolderSpec(dir_name="10_kari", name="kari", num_repeats=10, trigger_word="Kari", position=0),
        [
            FolderImageSpec(
                image_id=image_id,
                file_stem="a",
                texts=[LearningTextSpec(extension=".txt", raw_text=", ".join(elements), elements=elements)],
            )
        ],
    )
    plain.copy_learning_texts_to_tags(version_id)


def _tag_ids(session_factory: Callable[[], Session]) -> dict[str, int | None]:
    with session_factory() as session:
        return {row.tag: row.tag_id for row in session.execute(select(Tag.tag, Tag.tag_id)).all()}


def test_resolve_tag_ids_registers_only_selected_tags(
    qtbot: QtBot, session_factory: Callable[[], Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_untagged_rows(session_factory)
    repo = DatasetRepository(
        session_factory=session_factory,
        tag_id_resolver=TagIdResolutionService(_FakeBackend({"smile": 5})),
    )
    previews: list[TagIdBackfillResult] = []
    infos: list[str] = []

    def choose(_self: KohyaVersionPanel, preview: TagIdBackfillResult) -> list[str]:
        previews.append(preview)
        return ["Kari"]

    monkeypatch.setattr(KohyaVersionPanel, "_choose_tags_to_register", choose)
    monkeypatch.setattr(panel_module, "show_information", lambda _p, _t, text, *a: infos.append(text))
    panel = KohyaVersionPanel(repo)
    qtbot.addWidget(panel)
    qtbot.waitUntil(lambda: panel.version_table.rowCount() > 0, timeout=_TIMEOUT_MS)
    mutated: list[bool] = []
    panel.tags_mutated.connect(lambda: mutated.append(True))

    panel.resolve_tag_ids_button.click()
    qtbot.waitUntil(lambda: bool(infos), timeout=_TIMEOUT_MS)

    # 見込みの照会では登録せず、未登録タグを一覧に出す
    assert previews[0].dry_run is True
    assert previews[0].unregistered_tags == ("Kari", "my trigger")
    tag_ids = _tag_ids(session_factory)
    assert tag_ids["smile"] == 5
    assert tag_ids["Kari"] is not None
    # 選ばなかったタグは tag_id 無しのまま
    assert tag_ids["my trigger"] is None
    assert "tag_id を紐付けた行: 2" in infos[0]
    assert mutated == [True]


def test_resolve_tag_ids_cancel_changes_nothing(
    qtbot: QtBot, session_factory: Callable[[], Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_untagged_rows(session_factory)
    repo = DatasetRepository(
        session_factory=session_factory,
        tag_id_resolver=TagIdResolutionService(_FakeBackend({"smile": 5})),
    )
    monkeypatch.setattr(KohyaVersionPanel, "_choose_tags_to_register", lambda _self, _preview: None)
    panel = KohyaVersionPanel(repo)
    qtbot.addWidget(panel)
    qtbot.waitUntil(lambda: panel.version_table.rowCount() > 0, timeout=_TIMEOUT_MS)

    panel.resolve_tag_ids_button.click()
    qtbot.waitUntil(lambda: "キャンセル" in panel.status_label.text(), timeout=_TIMEOUT_MS)

    assert set(_tag_ids(session_factory).values()) == {None}


def test_resolve_tag_ids_without_tag_db_warns(
    qtbot: QtBot, session_factory: Callable[[], Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_untagged_rows(session_factory)
    warnings: list[str] = []
    monkeypatch.setattr(panel_module, "show_warning", lambda _p, _t, text, *a: warnings.append(text))
    panel = KohyaVersionPanel(DatasetRepository(session_factory=session_factory))
    qtbot.addWidget(panel)
    qtbot.waitUntil(lambda: panel.version_table.rowCount() > 0, timeout=_TIMEOUT_MS)

    panel.resolve_tag_ids_button.click()
    qtbot.waitUntil(lambda: bool(warnings), timeout=_TIMEOUT_MS)

    assert "タグ DB を利用できない" in warnings[0]


def test_unregistered_tags_dialog_returns_checked_tags(qtbot: QtBot) -> None:
    preview = TagIdBackfillResult(
        rows=3,
        tags=3,
        rows_filled=1,
        registered_tags=(),
        unregistered_tags=("Kari", "my trigger"),
        available=True,
        dry_run=True,
    )
    dialog = UnregisteredTagsDialog(preview)
    qtbot.addWidget(dialog)

    assert dialog.selected_tags() == []
    dialog.tag_list.item(1).setCheckState(Qt.CheckState.Checked)
    assert dialog.selected_tags() == ["my trigger"]
    dialog._set_all(Qt.CheckState.Checked)
    assert dialog.selected_tags() == ["Kari", "my trigger"]


def test_resolve_tag_ids_apply_unavailable_warns_instead_of_success(
    qtbot: QtBot, session_factory: Callable[[], Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """見込みの照会後にタグ DB を使えなくなったら、完了ではなく警告を出す (Codex P2)。"""
    _seed_untagged_rows(session_factory)
    repo = DatasetRepository(
        session_factory=session_factory,
        tag_id_resolver=TagIdResolutionService(_FakeBackend({"smile": 5})),
    )
    original = DatasetRepository.backfill_kohya_tag_ids

    def flaky(self: DatasetRepository, **kwargs: object) -> TagIdBackfillResult:
        result = original(self, **kwargs)
        if kwargs.get("dry_run"):
            return result
        return TagIdBackfillResult(
            rows=result.rows,
            tags=result.tags,
            rows_filled=0,
            registered_tags=(),
            unregistered_tags=(),
            available=False,
            dry_run=False,
        )

    monkeypatch.setattr(DatasetRepository, "backfill_kohya_tag_ids", flaky)
    monkeypatch.setattr(KohyaVersionPanel, "_choose_tags_to_register", lambda _self, _preview: ["Kari"])
    warnings: list[str] = []
    infos: list[str] = []
    monkeypatch.setattr(panel_module, "show_warning", lambda _p, _t, text, *a: warnings.append(text))
    monkeypatch.setattr(panel_module, "show_information", lambda _p, _t, text, *a: infos.append(text))
    panel = KohyaVersionPanel(repo)
    qtbot.addWidget(panel)
    qtbot.waitUntil(lambda: panel.version_table.rowCount() > 0, timeout=_TIMEOUT_MS)

    panel.resolve_tag_ids_button.click()
    qtbot.waitUntil(lambda: bool(warnings), timeout=_TIMEOUT_MS)

    assert "タグ DB を利用できない" in warnings[0]
    assert infos == []

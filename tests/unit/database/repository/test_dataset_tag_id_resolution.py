"""`KOHYA_DATASET` タグの tag_id 照会・再照会 (backfill) のテスト (Issue #1705)。

tag_db は照会キー → tag_id の fake で置き換え、表記を保ったまま tag_id が紐付くこと、
未登録タグは選んだものだけ登録されることを確かめる。
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from lorairo.database.db_core import create_db_engine
from lorairo.database.repository.annotation_record import TagIdResolution
from lorairo.database.repository.dataset import (
    DatasetRepository,
    FolderImageSpec,
    FolderSpec,
    LearningTextSpec,
)
from lorairo.database.schema import Base, Image, Tag
from lorairo.services.tag_id_resolution_service import TagIdResolutionService

pytestmark = pytest.mark.unit


class _FakeBackend:
    """照会キー → tag_id の fake tag_db。登録したキーには 1000 番台を振る。"""

    def __init__(self, known: dict[str, int]) -> None:
        self.known = dict(known)
        self.register_calls: list[set[str] | None] = []

    def resolve_tag_ids(
        self, normalized_tags: set[str], *, register: Collection[str] | None = None
    ) -> TagIdResolution:
        self.register_calls.append(set(register) if register is not None else None)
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
    engine: Engine = create_db_engine(f"sqlite:///{tmp_path / 'dataset_tag_id.db'}")
    Base.metadata.create_all(engine)
    yield sessionmaker(autocommit=False, autoflush=False, bind=engine)
    engine.dispose()


@pytest.fixture
def backend() -> _FakeBackend:
    return _FakeBackend({"1girl": 1, "long sleeves": 2})


@pytest.fixture
def repo(session_factory: Callable[[], Session], backend: _FakeBackend) -> DatasetRepository:
    return DatasetRepository(
        session_factory=session_factory, tag_id_resolver=TagIdResolutionService(backend)
    )


def _insert_image(session_factory: Callable[[], Session], uuid: str) -> int:
    with session_factory() as session:
        image = Image(
            uuid=uuid,
            phash=f"phash-{uuid}",
            original_image_path=f"/tmp/{uuid}.png",
            stored_image_path=f"/tmp/{uuid}.png",
            width=512,
            height=512,
            format="PNG",
            extension=".png",
            filename=f"{uuid}.png",
        )
        session.add(image)
        session.commit()
        image_id: int = image.id
    return image_id


def _version(repo: DatasetRepository, session_factory: Callable[[], Session], raw: str) -> tuple[int, int]:
    image_id = _insert_image(session_factory, "img-a")
    dataset_id = repo.ensure_dataset("kariginu")
    version_id = repo.create_version(dataset_id, "v01")
    repo.add_folder(
        version_id,
        FolderSpec(
            dir_name="10_kariginu", name="kariginu", num_repeats=10, trigger_word="Kariginu", position=0
        ),
        [
            FolderImageSpec(
                image_id=image_id,
                file_stem="a",
                texts=[LearningTextSpec(extension=".txt", raw_text=raw, elements=raw.split(", "))],
            )
        ],
    )
    return dataset_id, version_id


def _tag_ids(session_factory: Callable[[], Session]) -> dict[str, int | None]:
    with session_factory() as session:
        return {row.tag: row.tag_id for row in session.execute(select(Tag.tag, Tag.tag_id)).all()}


def test_copy_fills_tag_id_for_known_tags_and_keeps_verbatim(
    repo: DatasetRepository, session_factory: Callable[[], Session], backend: _FakeBackend
) -> None:
    _, version_id = _version(repo, session_factory, "Kariginu, 1girl, long_sleeves")

    result = repo.copy_learning_texts_to_tags(version_id)

    # 表記は学習テキストのまま。既存タグだけ tag_id が付き、未登録は登録せず空のまま
    assert _tag_ids(session_factory) == {"Kariginu": None, "1girl": 1, "long_sleeves": 2}
    assert result.tags_with_tag_id == 2
    assert result.unregistered_tags == ("Kariginu",)
    assert backend.register_calls == [None]


def test_copy_dry_run_reports_unregistered_without_writing(
    repo: DatasetRepository, session_factory: Callable[[], Session]
) -> None:
    _, version_id = _version(repo, session_factory, "Kariginu, 1girl")

    result = repo.copy_learning_texts_to_tags(version_id, dry_run=True)

    assert (result.tags_added, result.tags_with_tag_id, result.unregistered_tags) == (2, 1, ("Kariginu",))
    assert _tag_ids(session_factory) == {}


def test_import_add_fills_tag_id_for_known_tags(
    repo: DatasetRepository, session_factory: Callable[[], Session], backend: _FakeBackend
) -> None:
    _, version_id = _version(repo, session_factory, "Kariginu, 1girl")

    result = repo.add_kohya_tags_for_version(version_id)

    assert _tag_ids(session_factory) == {"Kariginu": None, "1girl": 1}
    assert (result.tags_with_tag_id, result.unregistered_tags) == (1, ("Kariginu",))
    assert backend.register_calls == [None]


def test_repository_without_resolver_keeps_tag_id_empty(session_factory: Callable[[], Session]) -> None:
    repo = DatasetRepository(session_factory=session_factory)
    _, version_id = _version(repo, session_factory, "Kariginu, 1girl")

    result = repo.copy_learning_texts_to_tags(version_id)

    assert _tag_ids(session_factory) == {"Kariginu": None, "1girl": None}
    assert (result.tags_with_tag_id, result.unregistered_tags) == (0, ())
    assert repo.backfill_kohya_tag_ids().available is False


def _copied_without_resolver(session_factory: Callable[[], Session]) -> None:
    """解決なしで写した (既存 DB 相当の tag_id 空の) 行を作る。"""
    plain = DatasetRepository(session_factory=session_factory)
    _, version_id = _version(plain, session_factory, "Kariginu, 1girl, my trigger")
    plain.copy_learning_texts_to_tags(version_id)


def test_backfill_lookup_only_fills_known_tags(
    repo: DatasetRepository, session_factory: Callable[[], Session], backend: _FakeBackend
) -> None:
    _copied_without_resolver(session_factory)

    result = repo.backfill_kohya_tag_ids()

    assert _tag_ids(session_factory) == {"Kariginu": None, "1girl": 1, "my trigger": None}
    assert (result.rows, result.tags, result.rows_filled) == (3, 3, 1)
    assert result.unregistered_tags == ("Kariginu", "my trigger")
    assert result.registered_tags == ()
    assert backend.register_calls == [None]


def test_backfill_registers_only_selected_tags(
    repo: DatasetRepository, session_factory: Callable[[], Session], backend: _FakeBackend
) -> None:
    _copied_without_resolver(session_factory)

    result = repo.backfill_kohya_tag_ids(register_tags=["Kariginu"])

    tag_ids = _tag_ids(session_factory)
    assert tag_ids["1girl"] == 1
    assert tag_ids["Kariginu"] is not None
    # 選ばれなかったタグは tag_id 空のまま
    assert tag_ids["my trigger"] is None
    assert result.registered_tags == ("Kariginu",)
    assert result.unregistered_tags == ("my trigger",)
    assert result.rows_filled == 2
    assert backend.register_calls == [{"Kariginu"}]


def test_backfill_dry_run_does_not_register_or_write(
    repo: DatasetRepository, session_factory: Callable[[], Session], backend: _FakeBackend
) -> None:
    _copied_without_resolver(session_factory)

    result = repo.backfill_kohya_tag_ids(register_tags=["Kariginu"], dry_run=True)

    assert _tag_ids(session_factory) == {"Kariginu": None, "1girl": None, "my trigger": None}
    assert result.registered_tags == ("Kariginu",)
    assert result.unregistered_tags == ("my trigger",)
    assert result.rows_filled == 2
    assert backend.register_calls == [None]
    assert "Kariginu" not in backend.known


def test_backfill_dry_run_matches_apply_for_same_lookup_key(
    session_factory: Callable[[], Session],
) -> None:
    """表記違いで照会キーが同じタグは、dry-run の見込みと実行結果が一致する (Codex P2)。"""
    plain = DatasetRepository(session_factory=session_factory)
    _, version_id = _version(plain, session_factory, "my_trigger, my trigger, 1girl")
    plain.copy_learning_texts_to_tags(version_id)
    repo = DatasetRepository(
        session_factory=session_factory,
        tag_id_resolver=TagIdResolutionService(_FakeBackend({"1girl": 1})),
    )

    preview = repo.backfill_kohya_tag_ids(register_tags=["my_trigger"], dry_run=True)
    applied = repo.backfill_kohya_tag_ids(register_tags=["my_trigger"])

    assert preview.registered_tags == ("my trigger", "my_trigger")
    assert preview.unregistered_tags == ()
    assert (preview.rows_filled, applied.rows_filled) == (3, 3)
    assert applied.registered_tags == preview.registered_tags
    assert applied.unregistered_tags == ()


def test_copy_register_unknown_tags_only_touches_copied_rows(
    session_factory: Callable[[], Session],
) -> None:
    """copy の登録は写す要素だけが対象で、既存の tag_id 空の行は変えない (Codex P2)。"""
    plain = DatasetRepository(session_factory=session_factory)
    _, old_version = _version(plain, session_factory, "1girl, old tag")
    plain.copy_learning_texts_to_tags(old_version)
    backend = _FakeBackend({"1girl": 1})
    repo = DatasetRepository(
        session_factory=session_factory, tag_id_resolver=TagIdResolutionService(backend)
    )
    image_b = _insert_image(session_factory, "img-b")
    dataset_id = repo.ensure_dataset("other")
    version_id = repo.create_version(dataset_id, "v01")
    repo.add_folder(
        version_id,
        FolderSpec(dir_name="5_other", name="other", num_repeats=5, trigger_word=None, position=0),
        [
            FolderImageSpec(
                image_id=image_b,
                file_stem="b",
                texts=[
                    LearningTextSpec(
                        extension=".txt", raw_text="1girl, new tag", elements=["1girl", "new tag"]
                    )
                ],
            )
        ],
    )

    dry = repo.copy_learning_texts_to_tags(version_id, dry_run=True, register_unknown_tags=True)
    assert (dry.registered_tags, dry.unregistered_tags) == (("new tag",), ())
    # 登録予定のタグも紐付く行として数える (実行結果と一致)
    assert dry.tags_with_tag_id == 2
    assert "new tag" not in backend.known

    result = repo.copy_learning_texts_to_tags(version_id, register_unknown_tags=True)

    assert result.registered_tags == ("new tag",)
    assert result.tags_with_tag_id == dry.tags_with_tag_id
    assert backend.register_calls[-1] == {"1girl", "new tag"}
    with session_factory() as session:
        rows = session.execute(select(Tag.image_id, Tag.tag, Tag.tag_id)).all()
    by_key = {(row.image_id, row.tag): row.tag_id for row in rows}
    assert by_key[(image_b, "new tag")] is not None
    assert by_key[(image_b, "1girl")] == 1
    # 既存の版の行 (tag_id 空) は copy では変えない
    old_rows = {tag: tag_id for (image_id, tag), tag_id in by_key.items() if image_id != image_b}
    assert old_rows == {"1girl": None, "old tag": None}

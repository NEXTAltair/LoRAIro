"""Kohya データセットの取り込み → 書き出し往復の結合テスト (Issue #1420)。

実 DB と実 `ImageDatabaseManager` で取り込み、編集なしの書き出しが元の .txt と文字列として
一致すること、`Tag` には `.txt` の要素が `KOHYA_DATASET` の行としてだけ入ることを確認する (#1647)。
"""

from __future__ import annotations

import random
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from PIL import Image as PILImage
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from lorairo.database.db_manager import ImageDatabaseManager
from lorairo.database.repository.dataset import DatasetRepository
from lorairo.database.schema import KOHYA_DATASET_LITELLM_ID, Base
from lorairo.filesystem import FileSystemManager
from lorairo.services.configuration_service import ConfigurationService
from lorairo.services.dataset_import_service import DatasetImportService
from lorairo.services.kohya_dataset_export_service import KohyaDatasetExportService

pytestmark = pytest.mark.integration

_TEXTS: dict[str, bytes] = {
    "crlf": b"a_tag, b_tag\r\nc_tag\r\n",
    "weight": b"(tag:1.2), (tag2:0.8), \\(escaped\\)",
    "upper": b"Kariginu, LONG_SLEEVES, Red_Hair",
    "underscore": b"long_sleeves, hair_over_one_eye, 1girl",
    "multiline": b"first line,\nsecond line,\n\nthird, trailing\n",
}


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = create_engine(f"sqlite:///{tmp_path / 'roundtrip.db'}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def session_factory(engine: Engine) -> Callable[[], Session]:
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture
def repository(session_factory: Callable[[], Session]) -> DatasetRepository:
    return DatasetRepository(session_factory=session_factory)


@pytest.fixture
def import_service(
    session_factory: Callable[[], Session],
    repository: DatasetRepository,
    fs_manager: FileSystemManager,
) -> DatasetImportService:
    db_manager = ImageDatabaseManager(
        config_service=ConfigurationService(), session_factory=session_factory
    )
    return DatasetImportService(db_manager, repository, fs_manager)


@pytest.fixture
def kohya_root(tmp_path: Path) -> Path:
    root = tmp_path / "kohya"
    folder = root / "10_mix"
    folder.mkdir(parents=True)
    for seed, (stem, payload) in enumerate(_TEXTS.items(), start=1):
        rng = random.Random(seed)
        image = PILImage.new("RGB", (64, 64))
        image.putdata(
            [(rng.randrange(256), rng.randrange(256), rng.randrange(256)) for _ in range(64 * 64)]
        )
        image.save(folder / f"{stem}.png")
        (folder / f"{stem}.txt").write_bytes(payload)
    return root


def test_unedited_roundtrip_preserves_texts_and_writes_only_kohya_tags(
    import_service: DatasetImportService,
    repository: DatasetRepository,
    session_factory: Callable[[], Session],
    kohya_root: Path,
    tmp_path: Path,
) -> None:
    """CRLF・(tag:1.2)・大文字・アンダースコア・複数行が往復で一致し、Tag は KOHYA_DATASET の行だけ。"""
    plan = import_service.propose_plan(kohya_root, "ds", "v1")
    result = import_service.import_directory(kohya_root, plan)
    assert result.image_count == len(_TEXTS)

    out_dir = tmp_path / "out"
    KohyaDatasetExportService(repository).export_version(result.version_id, out_dir)

    for stem, payload in _TEXTS.items():
        exported = (out_dir / "10_mix" / f"{stem}.txt").read_bytes()
        assert exported == payload, stem
        assert (out_dir / "10_mix" / f"{stem}.png").is_file()

    snapshot = repository.get_version_snapshot(result.version_id)
    expected = sorted(
        (image.image_id, element, KOHYA_DATASET_LITELLM_ID)
        for folder in snapshot.folders
        for image in folder.images
        for text_snapshot in image.texts
        for element in text_snapshot.elements
    )
    with session_factory() as session:
        rows = session.execute(
            text(
                "SELECT t.image_id, t.tag, m.litellm_model_id FROM tags t "
                "JOIN models m ON m.id = t.model_id"
            )
        ).all()
    assert sorted((row[0], row[1], row[2]) for row in rows) == expected


# --- 外部で編集したテキスト一式を新しい版として取り込み直す (Issue #1759、ADR 0117) ---


def _image_count(session_factory: Callable[[], Session]) -> int:
    with session_factory() as session:
        return int(session.execute(text("SELECT COUNT(*) FROM images")).scalar_one())


def _kohya_tags(session_factory: Callable[[], Session]) -> set[tuple[int, str]]:
    with session_factory() as session:
        rows = session.execute(
            text(
                "SELECT t.image_id, t.tag FROM tags t JOIN models m ON m.id = t.model_id "
                "WHERE m.litellm_model_id = :model_id"
            ),
            {"model_id": KOHYA_DATASET_LITELLM_ID},
        ).all()
    return {(row[0], row[1]) for row in rows}


def _texts_by_stem(repository: DatasetRepository, version_id: int) -> dict[str, dict[str, str]]:
    snapshot = repository.get_version_snapshot(version_id)
    return {
        image.file_stem: {t.extension: t.raw_text for t in image.texts}
        for folder in snapshot.folders
        for image in folder.images
    }


def _image_ids_by_stem(repository: DatasetRepository, version_id: int) -> dict[str, int]:
    snapshot = repository.get_version_snapshot(version_id)
    return {image.file_stem: image.image_id for folder in snapshot.folders for image in folder.images}


# 外部での編集: タグの削除 (crlf / underscore)・全削除 (upper)・追加 (weight)
_EDITED: dict[str, bytes] = {
    "crlf": b"a_tag\r\n",
    "weight": b"(tag:1.2), (tag2:0.8), \\(escaped\\), new_tag",
    "upper": b"",
    "underscore": b"hair_over_one_eye, 1girl",
    "multiline": _TEXTS["multiline"],
}


def test_reimport_of_edited_export_matches_files_without_duplicate_images(
    import_service: DatasetImportService,
    repository: DatasetRepository,
    session_factory: Callable[[], Session],
    kohya_root: Path,
    tmp_path: Path,
) -> None:
    """書き出し → 外部で .txt を編集 → 取り込みで、版のテキストはファイルどおり・画像は再利用・タグは追加だけ。"""
    v1 = import_service.import_directory(kohya_root, import_service.propose_plan(kohya_root, "ds", "v1"))
    out_dir = tmp_path / "edited"
    KohyaDatasetExportService(repository).export_version(v1.version_id, out_dir)
    for stem, payload in _EDITED.items():
        (out_dir / "10_mix" / f"{stem}.txt").write_bytes(payload)
    images_before = _image_count(session_factory)
    kohya_before = _kohya_tags(session_factory)

    plan = import_service.propose_plan(out_dir, "ds", "v2")
    plan = replace(plan, parent_version_id=v1.version_id)
    v2 = import_service.import_directory(out_dir, plan)

    assert v2.image_count == len(_EDITED)
    assert _image_count(session_factory) == images_before
    assert _image_ids_by_stem(repository, v2.version_id) == _image_ids_by_stem(repository, v1.version_id)
    expected = {stem: {".txt": payload.decode()} for stem, payload in _EDITED.items()}
    assert _texts_by_stem(repository, v2.version_id) == expected
    # 版 1 のテキストは変わらない
    assert _texts_by_stem(repository, v1.version_id) == {
        stem: {".txt": payload.decode()} for stem, payload in _TEXTS.items()
    }
    # ライブラリのタグは追加だけ: 外部で消したタグも残り、足した要素も既存の画像には足さない
    assert _kohya_tags(session_factory) == kohya_before
    assert v2.tags_removed == 0


def test_text_only_folder_is_linked_to_parent_images_by_file_name(
    import_service: DatasetImportService,
    repository: DatasetRepository,
    session_factory: Callable[[], Session],
    kohya_root: Path,
    tmp_path: Path,
) -> None:
    """画像の無い .txt 一式は、親の版の同じ名前の画像に紐付き、ファイルの内容どおりの版になる。"""
    v1 = import_service.import_directory(kohya_root, import_service.propose_plan(kohya_root, "ds", "v1"))
    # 繰り返し回数を変えたフォルダ名でも、名前が版の中で一意なら紐付く
    edited = tmp_path / "texts_only"
    folder = edited / "3_mix"
    folder.mkdir(parents=True)
    for stem, payload in _EDITED.items():
        if stem == "multiline":
            continue  # このテキストを外した画像は新しい版に入らない
        (folder / f"{stem}.txt").write_bytes(payload)
    (folder / "unknown.txt").write_bytes(b"stray")
    images_before = _image_count(session_factory)
    kohya_before = _kohya_tags(session_factory)

    plan = import_service.propose_plan(edited, "ds", "v2")
    assert plan.folders[0].scan is not None
    assert plan.folders[0].scan.image_count == 0
    assert plan.folders[0].scan.texts_without_image == len(_EDITED)
    v2 = import_service.import_directory(edited, replace(plan, parent_version_id=v1.version_id))

    assert v2.texts_linked_by_name == len(_EDITED) - 1
    assert v2.unmatched_texts == 1
    assert v2.image_count == len(_EDITED) - 1
    assert _image_count(session_factory) == images_before
    v1_ids = _image_ids_by_stem(repository, v1.version_id)
    v2_ids = _image_ids_by_stem(repository, v2.version_id)
    assert v2_ids == {stem: v1_ids[stem] for stem in v2_ids}
    assert _texts_by_stem(repository, v2.version_id) == {
        stem: {".txt": payload.decode()} for stem, payload in _EDITED.items() if stem != "multiline"
    }
    assert _kohya_tags(session_factory) == kohya_before

    # 書き出すと、画像付きでファイルの内容どおりに戻る
    out_dir = tmp_path / "out_v2"
    KohyaDatasetExportService(repository).export_version(v2.version_id, out_dir)
    assert (out_dir / "3_mix" / "crlf.txt").read_bytes() == _EDITED["crlf"]
    assert (out_dir / "3_mix" / "crlf.png").is_file()

    # 揃える操作を明示したときだけ、削除がライブラリのタグにも反映される (ADR 0104 §4)
    repository.copy_learning_texts_to_tags(v2.version_id, align=True)
    crlf_id = v1_ids["crlf"]
    assert {tag for image_id, tag in _kohya_tags(session_factory) if image_id == crlf_id} == {"a_tag"}


def test_text_only_folder_without_parent_version_is_rejected_and_writes_nothing(
    import_service: DatasetImportService,
    repository: DatasetRepository,
    kohya_root: Path,
    tmp_path: Path,
) -> None:
    import_service.import_directory(kohya_root, import_service.propose_plan(kohya_root, "ds", "v1"))
    edited = tmp_path / "texts_only"
    (edited / "10_mix").mkdir(parents=True)
    (edited / "10_mix" / "crlf.txt").write_bytes(b"a_tag")

    with pytest.raises(ValueError, match="親の版"):
        import_service.import_directory(edited, import_service.propose_plan(edited, "ds", "v2"))

    assert [summary.version_name for summary in repository.list_versions()] == ["v1"]


def test_texts_without_image_beside_images_are_not_linked(
    import_service: DatasetImportService,
    repository: DatasetRepository,
    kohya_root: Path,
    tmp_path: Path,
) -> None:
    """画像を含むフォルダの、画像の無い .txt は従来どおり取り込まない (Kohya も読まない)。"""
    v1 = import_service.import_directory(kohya_root, import_service.propose_plan(kohya_root, "ds", "v1"))
    out_dir = tmp_path / "edited"
    KohyaDatasetExportService(repository).export_version(v1.version_id, out_dir)
    (out_dir / "10_mix" / "crlf.png").unlink()

    plan = replace(import_service.propose_plan(out_dir, "ds", "v2"), parent_version_id=v1.version_id)
    v2 = import_service.import_directory(out_dir, plan)

    assert "crlf" not in _texts_by_stem(repository, v2.version_id)
    assert v2.texts_linked_by_name == 0
    assert v2.unmatched_texts == 0

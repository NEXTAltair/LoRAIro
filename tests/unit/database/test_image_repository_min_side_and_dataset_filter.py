"""最低解像度 (短辺 / 長辺) とデータセット / 版の絞り込みの repository テスト (Issue #1681)。

一時ファイルの SQLite に画像と版を実際に登録し、``get_images_by_filter`` が返す画像 ID で確かめる。
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy.orm import sessionmaker

from lorairo.database.db_core import create_db_engine
from lorairo.database.filter_criteria import ImageFilterCriteria
from lorairo.database.repository.dataset import DatasetRepository, FolderImageSpec, FolderSpec
from lorairo.database.repository.image import ImageRepository
from lorairo.database.schema import Base

pytestmark = pytest.mark.unit


@pytest.fixture
def session_factory(tmp_path):
    engine = create_db_engine(f"sqlite:///{tmp_path / 'filter.db'}")
    Base.metadata.create_all(engine)
    yield sessionmaker(autocommit=False, autoflush=False, bind=engine)
    engine.dispose()


@pytest.fixture
def image_repo(session_factory) -> ImageRepository:
    return ImageRepository(session_factory=session_factory)


@pytest.fixture
def dataset_repo(session_factory) -> DatasetRepository:
    return DatasetRepository(session_factory=session_factory)


def _add_image(repo: ImageRepository, width: int, height: int) -> int:
    name = uuid.uuid4().hex
    image_id, _ = repo.add_original_image(
        {
            "uuid": name,
            "phash": f"ph-{name}",
            "original_image_path": f"/tmp/{name}.png",
            "stored_image_path": f"/tmp/{name}.png",
            "width": width,
            "height": height,
            "format": "PNG",
            "extension": ".png",
            "filename": f"{name}.png",
            "has_alpha": False,
            "is_grayscale_like": False,
        }
    )
    return int(image_id)


def _search_ids(repo: ImageRepository, **criteria_kwargs: Any) -> set[int]:
    criteria = ImageFilterCriteria(include_nsfw=True, **criteria_kwargs)
    images, _count = repo.get_images_by_filter(criteria)
    return {int(img["id"]) for img in images}


def _add_version(
    repo: DatasetRepository, dataset: str, version: str, image_ids: list[int], *, working: bool = False
) -> int:
    dataset_id = repo.ensure_dataset(dataset)
    version_id = repo.create_version(dataset_id, version)
    repo.add_folder(
        version_id,
        FolderSpec(dir_name="1_a", name="a", num_repeats=1, trigger_word=None, position=0),
        [FolderImageSpec(image_id=i, file_stem=f"s{i}", texts=[]) for i in image_ids],
    )
    if working:
        from lorairo.database.schema import DatasetVersion

        with repo.session_factory() as session:
            row = session.get(DatasetVersion, version_id)
            assert row is not None
            row.is_working = True
            session.commit()
    return version_id


class TestMinSideFilter:
    def test_min_short_side_requires_both_sides(self, image_repo: ImageRepository) -> None:
        square = _add_image(image_repo, 1024, 1024)
        wide = _add_image(image_repo, 2048, 512)
        small = _add_image(image_repo, 512, 512)

        assert _search_ids(image_repo, min_short_side=1024) == {square}
        assert {wide, small}.isdisjoint(_search_ids(image_repo, min_short_side=1024))

    def test_min_long_side_requires_either_side(self, image_repo: ImageRepository) -> None:
        square = _add_image(image_repo, 1024, 1024)
        tall = _add_image(image_repo, 512, 2048)
        small = _add_image(image_repo, 768, 512)

        assert _search_ids(image_repo, min_long_side=1024) == {square, tall}
        assert small not in _search_ids(image_repo, min_long_side=1024)

    def test_no_min_side_returns_all(self, image_repo: ImageRepository) -> None:
        ids = {_add_image(image_repo, 64, 64), _add_image(image_repo, 4096, 4096)}
        assert _search_ids(image_repo) == ids


class TestDatasetFilter:
    def test_dataset_without_version_matches_any_finalized_version(
        self, image_repo: ImageRepository, dataset_repo: DatasetRepository
    ) -> None:
        a, b, other = (_add_image(image_repo, 512, 512) for _ in range(3))
        _add_version(dataset_repo, "char_a", "v1", [a])
        _add_version(dataset_repo, "char_a", "v2", [b])
        _add_version(dataset_repo, "style_b", "v1", [other])

        assert _search_ids(image_repo, dataset_name="char_a") == {a, b}

    def test_dataset_with_version_matches_only_that_version(
        self, image_repo: ImageRepository, dataset_repo: DatasetRepository
    ) -> None:
        a, b = (_add_image(image_repo, 512, 512) for _ in range(2))
        _add_version(dataset_repo, "char_a", "v1", [a])
        _add_version(dataset_repo, "char_a", "v2", [b])
        _add_version(dataset_repo, "style_b", "v2", [a])

        assert _search_ids(image_repo, dataset_name="char_a", dataset_version_name="v2") == {b}

    def test_working_version_is_excluded(
        self, image_repo: ImageRepository, dataset_repo: DatasetRepository
    ) -> None:
        finalized, working = (_add_image(image_repo, 512, 512) for _ in range(2))
        _add_version(dataset_repo, "char_a", "v1", [finalized])
        _add_version(dataset_repo, "char_a", "draft", [working], working=True)

        assert _search_ids(image_repo, dataset_name="char_a") == {finalized}
        assert _search_ids(image_repo, dataset_name="char_a", dataset_version_name="draft") == set()

    def test_unknown_dataset_matches_nothing(self, image_repo: ImageRepository) -> None:
        _add_image(image_repo, 512, 512)
        assert _search_ids(image_repo, dataset_name="missing") == set()


class TestSearchConditionsToRepository:
    """GUI の SearchConditions から作った条件が、実 DB で同じ画像を返す。"""

    def test_dataset_version_and_min_resolution_from_search_conditions(
        self, image_repo: ImageRepository, dataset_repo: DatasetRepository
    ) -> None:
        from lorairo.services.search_models import SearchConditions

        large_v2 = _add_image(image_repo, 1024, 1536)
        small_v2 = _add_image(image_repo, 512, 512)
        large_v1 = _add_image(image_repo, 2048, 2048)
        _add_version(dataset_repo, "char_a", "v1", [large_v1])
        _add_version(dataset_repo, "char_a", "v2", [large_v2, small_v2])

        conditions = SearchConditions(
            dataset_name="char_a",
            dataset_version_name="v2",
            min_resolution=1024,
            min_resolution_side="short",
        )
        images, total = image_repo.get_images_by_filter(conditions.to_filter_criteria())

        assert {int(img["id"]) for img in images} == {large_v2}
        assert total == 1

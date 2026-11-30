"""GUI 検索と CLI ``images search`` の既定条件で件数が一致することのテスト (Issue #1702)。

#1681 で GUI 検索はレーティング未指定時に R / X / XXX を含めるようになった
(``include_nsfw=True`` / ``include_unrated=True``)。CLI の ``images search`` の既定も
同じ条件に揃え、実 SQLite で同じ件数が返ることを確かめる。
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.orm import sessionmaker

from lorairo.cli.commands.images import ImageSearchQuery, _search_query_to_criteria
from lorairo.cli.introspection import iter_tool_specs
from lorairo.database.db_core import create_db_engine
from lorairo.database.repository.image import ImageRepository
from lorairo.database.schema import Base, Model, Rating
from lorairo.services.search_models import SearchConditions

pytestmark = pytest.mark.unit


@pytest.fixture
def image_repo(tmp_path):
    engine = create_db_engine(f"sqlite:///{tmp_path / 'parity.db'}")
    Base.metadata.create_all(engine)
    yield ImageRepository(session_factory=sessionmaker(autocommit=False, autoflush=False, bind=engine))
    engine.dispose()


def _add_image(repo: ImageRepository) -> int:
    name = uuid.uuid4().hex
    image_id, _ = repo.add_original_image(
        {
            "uuid": name,
            "phash": f"ph-{name}",
            "original_image_path": f"/tmp/{name}.png",
            "stored_image_path": f"/tmp/{name}.png",
            "width": 512,
            "height": 512,
            "format": "PNG",
            "extension": ".png",
            "filename": f"{name}.png",
            "has_alpha": False,
            "is_grayscale_like": False,
        }
    )
    return int(image_id)


def _seed_rated_images(repo: ImageRepository) -> set[int]:
    """PG / R / X / XXX の AI 評価付き画像と未評価画像を 1 枚ずつ登録する。"""
    image_ids = {_add_image(repo) for _ in range(5)}
    ordered = sorted(image_ids)
    with repo.session_factory() as session:
        model = Model(name="rating-model", provider="local", litellm_model_id="rating-model")
        session.add(model)
        session.flush()
        for image_id, rating in zip(ordered[:4], ["PG", "R", "X", "XXX"], strict=True):
            session.add(
                Rating(
                    image_id=image_id, model_id=model.id, raw_rating_value=rating, normalized_rating=rating
                )
            )
        session.commit()
    return image_ids


def test_cli_default_matches_gui_default_count(image_repo: ImageRepository) -> None:
    """条件なしの GUI 検索と CLI images search は、R / X / XXX と未評価を含めて同じ件数を返す。"""
    expected_ids = _seed_rated_images(image_repo)

    gui_images, gui_count = image_repo.get_images_by_filter(SearchConditions().to_filter_criteria())
    cli_images, cli_count = image_repo.get_images_by_filter(_search_query_to_criteria(ImageSearchQuery()))

    assert gui_count == cli_count == len(expected_ids)
    assert {int(img["id"]) for img in gui_images} == {int(img["id"]) for img in cli_images} == expected_ids


def test_cli_default_criteria_flags_match_gui() -> None:
    """CLI の既定 criteria は GUI と同じく NSFW / 未評価を除外しない。"""
    gui = SearchConditions().to_filter_criteria()
    cli = _search_query_to_criteria(ImageSearchQuery())

    assert (
        (cli.include_nsfw, cli.include_unrated) == (gui.include_nsfw, gui.include_unrated) == (True, True)
    )


def test_cli_explicit_false_keeps_previous_exclusion(image_repo: ImageRepository) -> None:
    """従来の挙動は ``"include_nsfw": false`` を明示すれば得られる (R / X / XXX を除外)。"""
    _seed_rated_images(image_repo)

    _images, count = image_repo.get_images_by_filter(
        _search_query_to_criteria(ImageSearchQuery(include_nsfw=False))
    )

    assert count == 2  # PG と未評価のみ


def test_introspection_spec_documents_new_default() -> None:
    """CLI リファレンス (introspection / docs/cli.md / CliReferenceWidget) の既定値も True。"""
    spec = next(s for s in iter_tool_specs() if s.name == "images search")
    query_model = next(m for m in spec.inputs if m.name == "ImageSearchQuery")
    field = next(f for f in query_model.fields if f.name == "include_nsfw")

    assert field.default is True


def test_cli_reference_overview_mentions_nsfw_default() -> None:
    """CliReferenceWidget のコマンド総覧にも、既定で R / X / XXX を含むことが出る。"""
    from lorairo.gui.widgets.cli_reference_widget import build_command_overview_html

    html = build_command_overview_html()

    assert "R/X/XXX images are included by default" in html

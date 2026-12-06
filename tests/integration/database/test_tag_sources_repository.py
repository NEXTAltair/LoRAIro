"""ImageRepository.get_tag_sources の統合テスト (ADR 0118, #1760)。

実 SQLite (db_session_factory) に出所の異なるタグを入れ、出所ごとの件数集計と
soft-reject・出所不明の扱いを検証する。
"""

from __future__ import annotations

import datetime

import pytest

from lorairo.database.repository.image import ImageRepository
from lorairo.database.schema import Image, Model, Tag

pytestmark = pytest.mark.integration


def _image(index: int) -> Image:
    return Image(
        uuid=f"uuid-{index}",
        phash=f"phash-{index}",
        original_image_path=f"/orig/{index}.png",
        stored_image_path=f"/stored/{index}.png",
        width=512,
        height=512,
        format="PNG",
        extension=".png",
    )


@pytest.fixture
def repository(db_session_factory) -> ImageRepository:
    return ImageRepository(session_factory=db_session_factory)


@pytest.fixture
def seeded(db_session_factory) -> dict[str, int]:
    """KOHYA 2 枚 3 タグ・MANUAL 1 枚 1 タグ・タガー 1 枚 1 タグ + reject 済み 1 件 + 出所不明 1 件。"""
    with db_session_factory() as session:
        kohya = Model(name="KOHYA_DATASET", provider="user", litellm_model_id="__kohya_dataset__")
        manual = Model(name="MANUAL_EDIT", provider="user", litellm_model_id="__manual_edit__")
        tagger = Model(name="wd-vit-tagger", provider="local", litellm_model_id="local/wd-vit-tagger")
        images = [_image(i) for i in range(1, 4)]
        session.add_all([kohya, manual, tagger, *images])
        session.flush()
        img1, img2, img3 = images
        session.add_all(
            [
                Tag(image_id=img1.id, model_id=kohya.id, tag="a"),
                Tag(image_id=img1.id, model_id=kohya.id, tag="b"),
                Tag(image_id=img2.id, model_id=kohya.id, tag="a"),
                Tag(image_id=img1.id, model_id=manual.id, tag="stamp"),
                Tag(image_id=img3.id, model_id=tagger.id, tag="a"),
                # soft-reject 済みは数えない
                Tag(
                    image_id=img3.id,
                    model_id=tagger.id,
                    tag="rejected",
                    rejected_at=datetime.datetime.now(datetime.UTC),
                ),
                # 出所不明は選択肢にしない
                Tag(image_id=img3.id, model_id=None, tag="orphan"),
            ]
        )
        session.commit()
        return {
            "kohya": kohya.id,
            "manual": manual.id,
            "tagger": tagger.id,
            "img1": img1.id,
            "img2": img2.id,
            "img3": img3.id,
        }


def test_counts_tags_and_images_per_source(repository: ImageRepository, seeded: dict[str, int]) -> None:
    """出所ごとに採用中のタグ行数と画像枚数を数え、タグ行数の多い順に返す。"""
    sources = repository.get_tag_sources([seeded["img1"], seeded["img2"], seeded["img3"]])

    assert [(s.model_id, s.name, s.tag_count, s.image_count) for s in sources] == [
        (seeded["kohya"], "KOHYA_DATASET", 3, 2),
        (seeded["manual"], "MANUAL_EDIT", 1, 1),
        (seeded["tagger"], "wd-vit-tagger", 1, 1),
    ]


def test_limits_to_requested_images(repository: ImageRepository, seeded: dict[str, int]) -> None:
    """対象画像に無い出所は含めない。"""
    sources = repository.get_tag_sources([seeded["img2"]])

    assert [s.name for s in sources] == ["KOHYA_DATASET"]


def test_chunks_large_requests(repository: ImageRepository, seeded: dict[str, int]) -> None:
    """BATCH_CHUNK_SIZE を超える対象でも、チャンクをまたいで件数を合算する。"""
    repository.BATCH_CHUNK_SIZE = 1

    sources = repository.get_tag_sources([seeded["img1"], seeded["img2"]])

    kohya = next(s for s in sources if s.name == "KOHYA_DATASET")
    assert (kohya.tag_count, kohya.image_count) == (3, 2)


def test_empty_request_returns_empty_list(repository: ImageRepository) -> None:
    """対象が空なら DB を引かず空リストを返す。"""
    assert repository.get_tag_sources([]) == []

"""ImageRepository.get_score_label_sources の統合テスト (ADR 0119, #1765)。

実 SQLite (db_session_factory) に score_labels を入れ、モデルごとの画像数集計と
チャンク処理・ソート順を検証する。
"""

from __future__ import annotations

import pytest

from lorairo.database.repository.image import ImageRepository
from lorairo.database.schema import Image, Model, ScoreLabel
from lorairo.domain.quality_tag import ScoreLabelSource

pytestmark = pytest.mark.integration


def _image(index: int) -> Image:
    return Image(
        uuid=f"uuid-sl-{index}",
        phash=f"phash-sl-{index}",
        original_image_path=f"/orig/sl-{index}.png",
        stored_image_path=f"/stored/sl-{index}.png",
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
    """画像 1・2 に pony_v7_aesthetic、画像 1 に aesthetic_shadow_v1、画像 3 はラベル無し。"""
    with db_session_factory() as session:
        pony = Model(
            name="pony_v7_aesthetic",
            provider="local",
            litellm_model_id="local/pony_v7_aesthetic",
        )
        shadow = Model(
            name="aesthetic_shadow_v1",
            provider="local",
            litellm_model_id="local/aesthetic_shadow_v1",
        )
        images = [_image(i) for i in range(1, 4)]
        session.add_all([pony, shadow, *images])
        session.flush()
        img1, img2, img3 = images
        session.add_all(
            [
                ScoreLabel(image_id=img1.id, model_id=pony.id, label="score_8"),
                ScoreLabel(image_id=img2.id, model_id=pony.id, label="score_7"),
                ScoreLabel(image_id=img1.id, model_id=shadow.id, label="very aesthetic"),
            ]
        )
        session.commit()
        return {
            "img1": img1.id,
            "img2": img2.id,
            "img3": img3.id,
        }


def test_returns_sources_ordered_by_image_count_desc(
    repository: ImageRepository, seeded: dict[str, int]
) -> None:
    """score_labels を持つモデルを画像数の多い順で返す。"""
    sources = repository.get_score_label_sources([seeded["img1"], seeded["img2"], seeded["img3"]])

    assert sources == [
        ScoreLabelSource("pony_v7_aesthetic", 2),
        ScoreLabelSource("aesthetic_shadow_v1", 1),
    ]


def test_returns_empty_for_empty_ids_and_unlabeled_images(
    repository: ImageRepository, seeded: dict[str, int]
) -> None:
    """空リストやラベル無し画像のみなら空リストを返す。"""
    assert repository.get_score_label_sources([]) == []
    assert repository.get_score_label_sources([seeded["img3"]]) == []


def test_chunks_and_sorts_ties_by_model_name(repository: ImageRepository, seeded: dict[str, int]) -> None:
    """BATCH_CHUNK_SIZE をまたいで集計し、同数はモデル名昇順で返す。"""
    repository.BATCH_CHUNK_SIZE = 1

    # img1 だけだと両モデルとも image_count=1 なのでモデル名昇順になる
    sources_img1 = repository.get_score_label_sources([seeded["img1"]])
    assert sources_img1 == [
        ScoreLabelSource("aesthetic_shadow_v1", 1),
        ScoreLabelSource("pony_v7_aesthetic", 1),
    ]

    # img1 + img2 はチャンク分割後も正しく 2 枚・1 枚と合算される
    sources_both = repository.get_score_label_sources([seeded["img1"], seeded["img2"]])
    assert sources_both == [
        ScoreLabelSource("pony_v7_aesthetic", 2),
        ScoreLabelSource("aesthetic_shadow_v1", 1),
    ]

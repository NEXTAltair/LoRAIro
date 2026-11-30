"""tag_id の一括照会と選択式の登録の共通処理のテスト (Issue #1705)。"""

from __future__ import annotations

from collections.abc import Collection
from unittest.mock import Mock

import pytest

from lorairo.database.repository.annotation_record import AnnotationRepository, TagIdResolution
from lorairo.services.tag_id_resolution_service import TagIdResolutionService, tag_lookup_key

pytestmark = pytest.mark.unit


class _FakeBackend:
    """tag_db の代わり。`known` は照会キー → tag_id。登録すると 1000 番台を振る。"""

    def __init__(self, known: dict[str, int], *, available: bool = True) -> None:
        self.known = dict(known)
        self.available = available
        self.calls: list[tuple[set[str], set[str] | None]] = []

    def resolve_tag_ids(
        self, normalized_tags: set[str], *, register: Collection[str] | None = None
    ) -> TagIdResolution:
        self.calls.append((set(normalized_tags), set(register) if register is not None else None))
        if not self.available:
            return TagIdResolution({}, frozenset(), frozenset(), available=False)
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


def test_tag_lookup_key_uses_clean_format() -> None:
    assert tag_lookup_key("long_sleeves") == "long sleeves"
    assert tag_lookup_key("  1girl ") == "1girl"


def test_lookup_maps_verbatim_tags_and_lists_unregistered_without_registering() -> None:
    backend = _FakeBackend({"1girl": 1, "long sleeves": 2})
    service = TagIdResolutionService(backend)

    lookup = service.lookup(["1girl", "long_sleeves", "Kariginu", "my trigger"])

    # 照会は 1 回 (N+1 にしない)、登録はしない
    assert backend.calls == [({"1girl", "long sleeves", "Kariginu", "my trigger"}, None)]
    # 表記のままのタグに tag_id を紐付ける
    assert lookup.tag_ids == {"1girl": 1, "long_sleeves": 2}
    assert lookup.unregistered == ("Kariginu", "my trigger")
    assert lookup.registered == ()
    assert lookup.available is True


def test_resolve_registers_only_selected_unregistered_tags() -> None:
    backend = _FakeBackend({"1girl": 1})
    service = TagIdResolutionService(backend)

    lookup = service.resolve(["1girl", "Kariginu", "my trigger"], register=["Kariginu"])

    assert backend.calls == [({"1girl", "Kariginu", "my trigger"}, {"Kariginu"})]
    assert lookup.registered == ("Kariginu",)
    assert lookup.unregistered == ("my trigger",)
    assert set(lookup.tag_ids) == {"1girl", "Kariginu"}


def test_lookup_reports_unavailable_tag_db() -> None:
    service = TagIdResolutionService(_FakeBackend({}, available=False))

    lookup = service.lookup(["1girl"])

    assert (lookup.tag_ids, lookup.unregistered, lookup.available) == ({}, (), False)


class TestAnnotationRepositoryResolveTagIds:
    """`AnnotationRepository.resolve_tag_ids` の照会のみ / 選択登録 (Issue #1705)。"""

    @staticmethod
    def _repo(bulk: dict[str, dict[str, object]]) -> tuple[AnnotationRepository, Mock]:
        repo = AnnotationRepository(session_factory=Mock())
        reader = Mock()
        reader.search_tags_bulk.return_value = bulk
        repo.merged_reader = reader
        repo._merged_reader_initialized = True
        return repo, reader

    def test_lookup_only_does_not_register(self) -> None:
        repo, reader = self._repo(
            {"1girl": {"tag_id": 1, "deprecated": False}, "old": {"tag_id": 9, "deprecated": True}}
        )
        repo._register_missing_tags = Mock()

        resolution = repo.resolve_tag_ids({"1girl", "old", "new"})

        reader.search_tags_bulk.assert_called_once()
        repo._register_missing_tags.assert_not_called()
        assert resolution.tag_ids == {"1girl": 1}
        # deprecated は見つからなかったものとして扱う (batch_resolve_tag_ids と同じ)
        assert resolution.unregistered == frozenset({"old", "new"})
        assert resolution.registered == frozenset()

    def test_registers_only_requested_missing_tags(self) -> None:
        repo, _ = self._repo({"1girl": {"tag_id": 1, "deprecated": False}})

        def fake_register(missing: set[str], result: dict[str, int | None]) -> None:
            for tag in missing:
                result[tag] = 50

        repo._register_missing_tags = Mock(side_effect=fake_register)

        resolution = repo.resolve_tag_ids({"1girl", "a", "b"}, register={"a", "1girl"})

        repo._register_missing_tags.assert_called_once()
        assert repo._register_missing_tags.call_args[0][0] == {"a"}
        assert resolution.tag_ids == {"1girl": 1, "a": 50}
        assert resolution.registered == frozenset({"a"})
        assert resolution.unregistered == frozenset({"b"})

    def test_failed_registration_stays_unregistered(self) -> None:
        repo, _ = self._repo({})

        def fake_register(missing: set[str], result: dict[str, int | None]) -> None:
            for tag in missing:
                result[tag] = None

        repo._register_missing_tags = Mock(side_effect=fake_register)

        resolution = repo.resolve_tag_ids({"a"}, register={"a"})

        assert resolution.tag_ids == {}
        assert resolution.unregistered == frozenset({"a"})

    def test_batch_resolve_still_registers_all_missing(self) -> None:
        """既存の `batch_resolve_tag_ids` は未登録タグを無条件に登録する挙動のまま。"""
        repo, _ = self._repo({"1girl": {"tag_id": 1, "deprecated": False}})

        def fake_register(missing: set[str], result: dict[str, int | None]) -> None:
            for tag in missing:
                result[tag] = 77

        repo._register_missing_tags = Mock(side_effect=fake_register)

        assert repo.batch_resolve_tag_ids({"1girl", "new"}) == {"1girl": 1, "new": 77}
        assert repo._register_missing_tags.call_args[0][0] == {"new"}

    def test_bulk_failure_is_unavailable(self) -> None:
        repo, reader = self._repo({})
        reader.search_tags_bulk.side_effect = RuntimeError("boom")

        resolution = repo.resolve_tag_ids({"a"}, register={"a"})

        assert resolution.available is False
        assert repo.batch_resolve_tag_ids({"a"}) == {"a": None}

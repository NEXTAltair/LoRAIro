"""tags コマンド群のユニットテスト。"""

import json
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from lorairo.cli.main import app
from lorairo.database.repository.annotation_record import ManualTagClassification

runner = CliRunner()


def _exact_classification(tag: str) -> ManualTagClassification:
    return ManualTagClassification(tag, tag, "exact", tag, 10, [])


def _make_container(*, image_exists: bool = True) -> MagicMock:
    container = MagicMock()
    mock_records = [{"id": 1}, {"id": 2}] if image_exists else []
    container.db_manager.image_repo.get_images_by_filter.return_value = (mock_records, len(mock_records))
    # classify は実 dataclass を返す (分類結果が JSON 出力に載るため MagicMock 不可、Issue #1174)
    container.db_manager.annotation_repo.classify_manual_tag.side_effect = _exact_classification
    container.db_manager.annotation_repo.register_user_tag.return_value = 111
    container.db_manager.annotation_repo.add_tag_to_images_batch.return_value = (True, 2)
    container.db_manager.annotation_repo.remove_tag_from_images_batch.return_value = (
        True,
        [(1, "changed"), (2, "changed")],
    )
    container.db_manager.annotation_repo.restore_tag_for_images_batch.return_value = (
        True,
        [(1, "changed"), (2, "skipped")],
    )
    container.db_manager.annotation_repo.replace_tag_for_images_batch.return_value = (
        True,
        [(1, "changed"), (2, "skipped")],
    )
    # dry-run 見積り用の読み取り専用 preview (Issue #1217 / #1764)
    container.db_manager.annotation_repo.preview_add_tag_to_images_batch.return_value = 2
    container.db_manager.annotation_repo.preview_remove_tag_from_images_batch.return_value = [
        (1, "changed"),
        (2, "skipped"),
    ]
    container.db_manager.annotation_repo.preview_restore_tag_for_images_batch.return_value = [
        (1, "changed"),
        (2, "skipped"),
    ]
    return container


@pytest.fixture
def mock_project_and_container(monkeypatch):
    container = _make_container()
    monkeypatch.setattr("lorairo.cli.commands.tags.api_get_project", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr(
        "lorairo.cli.commands.tags.get_service_container", MagicMock(return_value=container)
    )
    return container


@pytest.mark.unit
class TestTagsAdd:
    def test_add_dry_run_default_does_not_write(self, mock_project_and_container):
        result = runner.invoke(
            app,
            ["tags", "add", "--project", "proj", "--image-ids", "1,2", "--tags", "cat"],
        )
        assert result.exit_code == 0
        mock_project_and_container.db_manager.annotation_repo.add_tag_to_images_batch.assert_not_called()

    def test_add_apply_writes_to_db(self, mock_project_and_container):
        result = runner.invoke(
            app,
            ["tags", "add", "--project", "proj", "--image-ids", "1,2", "--tags", "cat", "--apply"],
        )
        assert result.exit_code == 0
        mock_project_and_container.db_manager.annotation_repo.add_tag_to_images_batch.assert_called()

    def test_add_dry_run_result_has_would_add(self, mock_project_and_container):
        """dry-run 出力に追加見込み件数 (既存重複スキップ込み) が載る (Issue #1217)。"""
        repo = mock_project_and_container.db_manager.annotation_repo
        result = runner.invoke(
            app,
            ["--json", "tags", "add", "--project", "proj", "--image-ids", "1,2", "--tags", "cat"],
        )
        assert result.exit_code == 0
        row = _json_result_row(result.stdout)
        assert row["dry_run"] is True
        assert row["would_add"] == 2
        repo.preview_add_tag_to_images_batch.assert_called_once_with([1, 2], "cat")
        repo.add_tag_to_images_batch.assert_not_called()

    def test_add_dry_run_dedupes_same_store_tag_in_one_invocation(self, mock_project_and_container):
        """同一起動内で同じ保存タグへ解決される入力は would_add に重複計上しない (Codex P2)。

        apply では 1 回目の commit 後に 2 回目が dedup スキップされるため、
        preview も 2 回目以降を見積りから除外する。
        """
        repo = mock_project_and_container.db_manager.annotation_repo
        result = runner.invoke(
            app,
            ["--json", "tags", "add", "--project", "proj", "--image-ids", "1,2", "--tags", "cat,Cat"],
        )
        assert result.exit_code == 0
        row = _json_result_row(result.stdout)
        assert row["would_add"] == 2  # preview は 1 回のみ (2 回目は planned 済みでスキップ)
        repo.preview_add_tag_to_images_batch.assert_called_once()

    def test_add_apply_result_has_no_would_add(self, mock_project_and_container):
        """would_add は dry-run 専用フィールド (Issue #1217)。"""
        result = runner.invoke(
            app,
            [
                "--json",
                "tags",
                "add",
                "--project",
                "proj",
                "--image-ids",
                "1,2",
                "--tags",
                "cat",
                "--apply",
            ],
        )
        assert result.exit_code == 0
        row = _json_result_row(result.stdout)
        assert row["dry_run"] is False
        assert "would_add" not in row
        assert row["added"] == 2

    def test_add_json_output_has_result_row(self, mock_project_and_container):
        result = runner.invoke(
            app,
            [
                "--json",
                "tags",
                "add",
                "--project",
                "proj",
                "--image-ids",
                "1,2",
                "--tags",
                "cat",
                "--apply",
            ],
        )
        assert result.exit_code == 0
        lines = [json.loads(line) for line in result.stdout.strip().splitlines() if line.strip()]
        result_row = next(r for r in lines if r.get("kind") == "result")
        assert result_row["ok"] is True
        assert result_row["dry_run"] is False


def _json_result_row(output: str) -> dict:
    lines = [json.loads(line) for line in output.strip().splitlines() if line.strip().startswith("{")]
    return next(r for r in lines if r.get("kind") == "result")


@pytest.mark.unit
class TestTagsAddClassification:
    """tags add の refinement 分類 surface (Issue #1174)。"""

    def test_dry_run_emits_tag_resolutions_without_registration(self, mock_project_and_container):
        repo = mock_project_and_container.db_manager.annotation_repo
        result = runner.invoke(
            app,
            ["--json", "tags", "add", "--project", "proj", "--image-ids", "1,2", "--tags", "cat"],
        )
        assert result.exit_code == 0
        row = _json_result_row(result.stdout)
        assert row["tag_resolutions"] == [
            {
                "tag": "cat",
                "classification": "exact",
                "canonical_tag": "cat",
                "tag_id": 10,
                "candidates": [],
            }
        ]
        repo.register_user_tag.assert_not_called()
        repo.add_tag_to_images_batch.assert_not_called()

    def test_apply_registers_unregistered_tag_to_user_db(self, mock_project_and_container):
        repo = mock_project_and_container.db_manager.annotation_repo
        repo.classify_manual_tag.side_effect = lambda tag: ManualTagClassification(
            tag, tag, "unregistered", tag, None, []
        )
        result = runner.invoke(
            app,
            [
                "--json",
                "tags",
                "add",
                "--project",
                "proj",
                "--image-ids",
                "1,2",
                "--tags",
                "brand_new_tag",
                "--apply",
            ],
        )
        assert result.exit_code == 0
        repo.register_user_tag.assert_called_once_with("brand_new_tag")
        repo.add_tag_to_images_batch.assert_called_once_with(
            [1, 2], "brand_new_tag", None, resolved=("brand_new_tag", 111)
        )
        row = _json_result_row(result.stdout)
        assert row["tag_resolutions"][0]["tag_id"] == 111
        assert row["unresolved_tag_count"] == 0

    def test_apply_surfaces_typo_candidates_without_auto_alias(self, mock_project_and_container):
        repo = mock_project_and_container.db_manager.annotation_repo
        repo.classify_manual_tag.side_effect = lambda tag: ManualTagClassification(
            tag, tag, "typo_candidate", tag, None, ["european architecture"]
        )
        result = runner.invoke(
            app,
            [
                "--json",
                "tags",
                "add",
                "--project",
                "proj",
                "--image-ids",
                "1,2",
                "--tags",
                "europian architecture",
                "--apply",
            ],
        )
        assert result.exit_code == 0
        # typo 候補は user DB 登録しない (自動 alias 化しない)
        repo.register_user_tag.assert_not_called()
        repo.add_tag_to_images_batch.assert_called_once_with(
            [1, 2], "europian architecture", None, resolved=("europian architecture", None)
        )
        row = _json_result_row(result.stdout)
        resolution = row["tag_resolutions"][0]
        assert resolution["classification"] == "typo_candidate"
        assert resolution["candidates"] == ["european architecture"]
        assert resolution["tag_id"] is None
        assert row["unresolved_tag_count"] == 1

    def test_alias_resolved_uses_canonical_for_storage(self, mock_project_and_container):
        repo = mock_project_and_container.db_manager.annotation_repo
        repo.classify_manual_tag.side_effect = lambda tag: ManualTagClassification(
            tag, tag, "alias_resolved", "preferred_tag", 42, []
        )
        result = runner.invoke(
            app,
            [
                "--json",
                "tags",
                "add",
                "--project",
                "proj",
                "--image-ids",
                "1,2",
                "--tags",
                "old_alias",
                "--apply",
            ],
        )
        assert result.exit_code == 0
        repo.register_user_tag.assert_not_called()
        repo.add_tag_to_images_batch.assert_called_once_with(
            [1, 2], "old_alias", None, resolved=("preferred_tag", 42)
        )

    def test_all_invalid_tags_rejected_as_input_error(self, mock_project_and_container):
        repo = mock_project_and_container.db_manager.annotation_repo
        repo.classify_manual_tag.side_effect = lambda tag: ManualTagClassification(
            tag, "", "invalid", tag, None, []
        )
        result = runner.invoke(
            app,
            ["--json", "tags", "add", "--project", "proj", "--image-ids", "1,2", "--tags", "###"],
        )
        assert result.exit_code == 2


@pytest.mark.unit
class TestTagsRemove:
    def test_remove_dry_run_does_not_write(self, mock_project_and_container):
        result = runner.invoke(
            app,
            ["tags", "remove", "--project", "proj", "--image-ids", "1,2", "--tags", "bad_tag"],
        )
        assert result.exit_code == 0
        mock_project_and_container.db_manager.annotation_repo.remove_tag_from_images_batch.assert_not_called()

    def test_remove_apply_writes(self, mock_project_and_container):
        result = runner.invoke(
            app,
            ["tags", "remove", "--project", "proj", "--image-ids", "1,2", "--tags", "bad_tag", "--apply"],
        )
        assert result.exit_code == 0
        mock_project_and_container.db_manager.annotation_repo.remove_tag_from_images_batch.assert_called()

    def test_remove_dry_run_result_has_would_remove_and_mode(self, mock_project_and_container):
        """dry-run 出力に予定件数と soft-reject である旨が載る (Issue #1217)。"""
        result = runner.invoke(
            app,
            ["--json", "tags", "remove", "--project", "proj", "--image-ids", "1,2", "--tags", "bad_tag"],
        )
        assert result.exit_code == 0
        row = _json_result_row(result.stdout)
        assert row["dry_run"] is True
        assert row["would_remove"] == 1  # preview で changed=1 (image 2 は skipped)
        assert row["mode"] == "soft_reject"
        assert row["removed"] == 0
        mock_project_and_container.db_manager.annotation_repo.remove_tag_from_images_batch.assert_not_called()

    def test_remove_dry_run_dedupes_normalized_duplicate_tags(self, mock_project_and_container):
        """正規化後に同一となる重複入力は would_remove に重複計上しない (Codex P2)。

        apply では 1 回目の soft-reject 後に 2 回目がスキップされるため、
        preview も正規化タグ単位で 1 回だけ見積もる。
        """
        repo = mock_project_and_container.db_manager.annotation_repo
        result = runner.invoke(
            app,
            [
                "--json",
                "tags",
                "remove",
                "--project",
                "proj",
                "--image-ids",
                "1,2",
                "--tags",
                "bad_tag,BAD_TAG",
            ],
        )
        assert result.exit_code == 0
        row = _json_result_row(result.stdout)
        assert row["would_remove"] == 1  # preview 1 回分のみ (changed=1)
        repo.preview_remove_tag_from_images_batch.assert_called_once()

    def test_remove_apply_result_has_mode_without_would_remove(self, mock_project_and_container):
        """apply 出力にも mode は載るが、would_remove は dry-run 専用 (Issue #1217)。"""
        result = runner.invoke(
            app,
            [
                "--json",
                "tags",
                "remove",
                "--project",
                "proj",
                "--image-ids",
                "1,2",
                "--tags",
                "bad_tag",
                "--apply",
            ],
        )
        assert result.exit_code == 0
        row = _json_result_row(result.stdout)
        assert row["dry_run"] is False
        assert row["mode"] == "soft_reject"
        assert row["removed"] == 2
        assert "would_remove" not in row


@pytest.mark.unit
class TestTagsRestore:
    def test_restore_dry_run_does_not_write(self, mock_project_and_container):
        result = runner.invoke(
            app,
            ["tags", "restore", "--project", "proj", "--image-ids", "1,2", "--tags", "bad_tag"],
        )
        assert result.exit_code == 0
        mock_project_and_container.db_manager.annotation_repo.restore_tag_for_images_batch.assert_not_called()

    def test_restore_apply_writes(self, mock_project_and_container):
        result = runner.invoke(
            app,
            ["tags", "restore", "--project", "proj", "--image-ids", "1,2", "--tags", "bad_tag", "--apply"],
        )
        assert result.exit_code == 0
        mock_project_and_container.db_manager.annotation_repo.restore_tag_for_images_batch.assert_called_once_with(
            [1, 2], "bad_tag"
        )

    def test_restore_dry_run_result_has_would_restore(self, mock_project_and_container):
        """dry-run 出力に見込み件数 (would_restore) が載り DB 書き込みしない (#1764)。"""
        repo = mock_project_and_container.db_manager.annotation_repo
        result = runner.invoke(
            app,
            ["--json", "tags", "restore", "--project", "proj", "--image-ids", "1,2", "--tags", "bad_tag"],
        )
        assert result.exit_code == 0
        row = _json_result_row(result.stdout)
        assert row["dry_run"] is True
        assert row["would_restore"] == 1
        assert row["restored"] == 0
        repo.preview_restore_tag_for_images_batch.assert_called_once_with([1, 2], "bad_tag")
        repo.restore_tag_for_images_batch.assert_not_called()

    def test_restore_dry_run_dedupes_normalized_duplicate_tags(self, mock_project_and_container):
        """正規化後に同一となる重複入力は would_restore に重複計上しない。"""
        repo = mock_project_and_container.db_manager.annotation_repo
        result = runner.invoke(
            app,
            [
                "--json",
                "tags",
                "restore",
                "--project",
                "proj",
                "--image-ids",
                "1,2",
                "--tags",
                "bad_tag,BAD_TAG",
            ],
        )
        assert result.exit_code == 0
        row = _json_result_row(result.stdout)
        assert row["would_restore"] == 1
        repo.preview_restore_tag_for_images_batch.assert_called_once()

    def test_restore_apply_result_has_items_without_would_restore(self, mock_project_and_container):
        """apply 出力は per-image item と restored 件数を返し would_restore を持たない。"""
        result = runner.invoke(
            app,
            [
                "--json",
                "tags",
                "restore",
                "--project",
                "proj",
                "--image-ids",
                "1,2",
                "--tags",
                "bad_tag",
                "--apply",
            ],
        )
        assert result.exit_code == 0
        lines = [json.loads(line) for line in result.stdout.strip().splitlines() if line.strip()]
        items = [r for r in lines if r.get("kind") == "item"]
        row = next(r for r in lines if r.get("kind") == "result")
        assert items == [
            {"kind": "item", "image_id": 1, "action": "restore", "tags": ["bad_tag"], "status": "changed"},
            {"kind": "item", "image_id": 2, "action": "restore", "tags": ["bad_tag"], "status": "skipped"},
        ]
        assert row["dry_run"] is False
        assert row["restored"] == 1
        assert "would_restore" not in row

    def test_restore_empty_tags_rejected(self, mock_project_and_container):
        result = runner.invoke(
            app,
            ["--json", "tags", "restore", "--project", "proj", "--image-ids", "1,2", "--tags", " , "],
        )
        assert result.exit_code == 2


@pytest.mark.unit
class TestTagsReplace:
    def test_replace_dry_run_does_not_write(self, mock_project_and_container):
        result = runner.invoke(
            app,
            [
                "tags",
                "replace",
                "--project",
                "proj",
                "--image-ids",
                "1,2",
                "--from",
                "bad",
                "--to",
                "good",
            ],
        )
        assert result.exit_code == 0
        mock_project_and_container.db_manager.annotation_repo.replace_tag_for_images_batch.assert_not_called()

    def test_replace_apply_writes(self, mock_project_and_container):
        result = runner.invoke(
            app,
            [
                "tags",
                "replace",
                "--project",
                "proj",
                "--image-ids",
                "1,2",
                "--from",
                "bad",
                "--to",
                "good",
                "--apply",
            ],
        )
        assert result.exit_code == 0
        mock_project_and_container.db_manager.annotation_repo.replace_tag_for_images_batch.assert_called()

    def test_replace_json_item_rows(self, mock_project_and_container):
        result = runner.invoke(
            app,
            [
                "--json",
                "tags",
                "replace",
                "--project",
                "proj",
                "--image-ids",
                "1,2",
                "--from",
                "bad",
                "--to",
                "good",
                "--apply",
            ],
        )
        assert result.exit_code == 0
        lines = [json.loads(line) for line in result.stdout.strip().splitlines() if line.strip()]
        items = [r for r in lines if r.get("kind") == "item"]
        result_row = next(r for r in lines if r.get("kind") == "result")
        assert len(items) == 2
        assert result_row["ok"] is True
        assert result_row["dry_run"] is False


@pytest.mark.unit
class TestBulkImageIdsFile:
    """--image-ids-file による大量 ID のチャンク処理 (Issue #1216)。"""

    @pytest.fixture
    def bulk_container(self, monkeypatch):
        container = _make_container()
        # 存在検証はどの ID も存在扱いにする (チャンクごとに呼ばれる)
        container.db_manager.image_repo.get_images_by_filter.side_effect = lambda criteria: (
            [{"id": i} for i in (criteria.image_ids or [])],
            len(criteria.image_ids or []),
        )
        # remove/restore/replace はチャンク内全件 changed 扱い
        container.db_manager.annotation_repo.remove_tag_from_images_batch.side_effect = lambda ids, tag: (
            True,
            [(i, "changed") for i in ids],
        )
        container.db_manager.annotation_repo.restore_tag_for_images_batch.side_effect = lambda ids, tag: (
            True,
            [(i, "changed") for i in ids],
        )
        container.db_manager.annotation_repo.preview_restore_tag_for_images_batch.side_effect = (
            lambda ids, tag: [(i, "changed") for i in ids]
        )
        container.db_manager.annotation_repo.add_tag_to_images_batch.side_effect = (
            lambda ids, tag, model, resolved=None: (True, len(ids))
        )
        monkeypatch.setattr(
            "lorairo.cli.commands.tags.api_get_project", MagicMock(return_value=MagicMock())
        )
        monkeypatch.setattr(
            "lorairo.cli.commands.tags.get_service_container", MagicMock(return_value=container)
        )
        return container

    def _ids_file(self, tmp_path, count: int):
        f = tmp_path / "ids.txt"
        f.write_text("\n".join(str(i) for i in range(1, count + 1)))
        return str(f)

    def test_bulk_prevalidates_before_any_write(self, bulk_container, tmp_path):
        """後半チャンクに欠落 ID があれば書き込み前にエラー、partial-apply しない (Codex P2)。"""

        # 存在しない ID (501〜) を含む: 2 番目のチャンクに欠落を仕込む
        def validate(criteria):
            ids = criteria.image_ids or []
            # 501 以降を欠落扱い (get_images_by_filter が返さない)
            existing = [{"id": i} for i in ids if i <= 500]
            return (existing, len(existing))

        bulk_container.db_manager.image_repo.get_images_by_filter.side_effect = validate
        repo = bulk_container.db_manager.annotation_repo
        ids_file = self._ids_file(tmp_path, 600)  # 1..600 (501..600 が欠落)
        result = runner.invoke(
            app,
            [
                "--json",
                "tags",
                "remove",
                "--project",
                "proj",
                "--image-ids-file",
                ids_file,
                "--tags",
                "bad",
                "--apply",
            ],
        )
        assert result.exit_code != 0
        # 事前検証で弾かれ、1 件も soft-reject されていない (partial-apply なし)
        repo.remove_tag_from_images_batch.assert_not_called()

    def test_remove_file_chunks_and_aggregates(self, bulk_container, tmp_path):
        """600 ID を BULK_CHUNK_SIZE (500) 単位でチャンク処理し集約 result を返す。"""
        ids_file = self._ids_file(tmp_path, 600)
        result = runner.invoke(
            app,
            [
                "--json",
                "tags",
                "remove",
                "--project",
                "proj",
                "--image-ids-file",
                ids_file,
                "--tags",
                "bad",
                "--apply",
            ],
        )
        assert result.exit_code == 0
        lines = [
            json.loads(line) for line in result.stdout.strip().splitlines() if line.strip().startswith("{")
        ]
        chunks = [r for r in lines if r.get("kind") == "item"]
        row = next(r for r in lines if r.get("kind") == "result")
        assert len(chunks) == 2  # 500 + 100
        assert row["target_images"] == 600
        assert row["removed"] == 600  # 全件 changed
        assert row["mode"] == "soft_reject"
        # チャンク進捗行は per-image でなく集約
        assert chunks[0]["processed"] == 500
        assert chunks[1]["processed"] == 600

    def test_remove_file_and_csv_mutually_exclusive(self, bulk_container, tmp_path):
        ids_file = self._ids_file(tmp_path, 3)
        result = runner.invoke(
            app,
            [
                "tags",
                "remove",
                "--project",
                "proj",
                "--image-ids",
                "1,2",
                "--image-ids-file",
                ids_file,
                "--tags",
                "bad",
            ],
        )
        assert result.exit_code == 2

    def test_add_file_dry_run_reports_would_add(self, bulk_container, tmp_path):
        ids_file = self._ids_file(tmp_path, 600)
        result = runner.invoke(
            app,
            ["--json", "tags", "add", "--project", "proj", "--image-ids-file", ids_file, "--tags", "cat"],
        )
        assert result.exit_code == 0
        lines = [
            json.loads(line) for line in result.stdout.strip().splitlines() if line.strip().startswith("{")
        ]
        row = next(r for r in lines if r.get("kind") == "result")
        assert row["dry_run"] is True
        assert "would_add" in row
        # apply しない
        bulk_container.db_manager.annotation_repo.add_tag_to_images_batch.assert_not_called()

    def test_replace_file_apply_aggregates(self, bulk_container, tmp_path):
        bulk_container.db_manager.annotation_repo.replace_tag_for_images_batch.side_effect = (
            lambda ids, f, t: (True, [(i, "changed") for i in ids])
        )
        ids_file = self._ids_file(tmp_path, 600)
        result = runner.invoke(
            app,
            [
                "--json",
                "tags",
                "replace",
                "--project",
                "proj",
                "--image-ids-file",
                ids_file,
                "--from",
                "a",
                "--to",
                "b",
                "--apply",
            ],
        )
        assert result.exit_code == 0
        lines = [
            json.loads(line) for line in result.stdout.strip().splitlines() if line.strip().startswith("{")
        ]
        row = next(r for r in lines if r.get("kind") == "result")
        assert row["changed"] == 600
        assert row["target_images"] == 600

    def test_restore_file_chunks_and_aggregates(self, bulk_container, tmp_path):
        """600 ID を BULK_CHUNK_SIZE (500) 単位でチャンク処理し集約 result を返す (#1764)。"""
        ids_file = self._ids_file(tmp_path, 600)
        dry_result = runner.invoke(
            app,
            [
                "--json",
                "tags",
                "restore",
                "--project",
                "proj",
                "--image-ids-file",
                ids_file,
                "--tags",
                "bad",
            ],
        )
        assert dry_result.exit_code == 0
        dry_lines = [
            json.loads(line)
            for line in dry_result.stdout.strip().splitlines()
            if line.strip().startswith("{")
        ]
        dry_chunks = [r for r in dry_lines if r.get("kind") == "item"]
        dry_row = next(r for r in dry_lines if r.get("kind") == "result")
        assert len(dry_chunks) == 2
        assert dry_chunks[0]["would_restore"] == 500
        assert dry_chunks[1]["would_restore"] == 100
        assert dry_row["dry_run"] is True
        assert dry_row["would_restore"] == 600
        bulk_container.db_manager.annotation_repo.restore_tag_for_images_batch.assert_not_called()

        apply_result = runner.invoke(
            app,
            [
                "--json",
                "tags",
                "restore",
                "--project",
                "proj",
                "--image-ids-file",
                ids_file,
                "--tags",
                "bad",
                "--apply",
            ],
        )
        assert apply_result.exit_code == 0
        apply_lines = [
            json.loads(line)
            for line in apply_result.stdout.strip().splitlines()
            if line.strip().startswith("{")
        ]
        apply_chunks = [r for r in apply_lines if r.get("kind") == "item"]
        apply_row = next(r for r in apply_lines if r.get("kind") == "result")
        assert len(apply_chunks) == 2
        assert apply_chunks[0]["processed"] == 500
        assert apply_chunks[1]["processed"] == 600
        assert apply_row["target_images"] == 600
        assert apply_row["restored"] == 600
        assert "would_restore" not in apply_row

"""Export API テスト。"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from lorairo.database.filter_criteria import ImageFilterCriteria
from lorairo.public_api.export import export_dataset
from lorairo.public_api.types import ExportCriteria, ExportResult
from lorairo.services.service_container import ServiceContainer


@pytest.fixture
def mock_export_service(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> MagicMock:
    """DatasetExportService + ProjectManagementService をモック。

    Args:
        monkeypatch: pytest monkeypatch フィクスチャ
        tmp_path: 一時ディレクトリ

    Returns:
        MagicMock: モック化された DatasetExportService
    """
    mock_service = MagicMock()

    # エクスポート結果として出力ディレクトリを返す
    def mock_export(image_ids: list[int], output_path: Path, **kwargs: object) -> Path:
        output_path.mkdir(parents=True, exist_ok=True)
        # ダミーファイルを作成
        (output_path / "export_1.txt").write_text("test content")
        (output_path / "export_2.txt").write_text("test content 2")
        return output_path

    def mock_export_with_criteria(
        output_path: Path,
        format_type: str = "txt",
        resolution: int = 512,
        criteria: object = None,
        **kwargs: object,
    ) -> Path:
        output_path.mkdir(parents=True, exist_ok=True)
        (output_path / "export_1.txt").write_text("test content")
        (output_path / "export_2.txt").write_text("test content 2")
        return output_path

    mock_service.export_dataset_txt_format.side_effect = mock_export
    mock_service.export_dataset_json_format.side_effect = mock_export
    mock_service.export_with_criteria.side_effect = mock_export_with_criteria

    # ProjectManagementService モック（_resolve_project_image_ids用）
    mock_project_service = MagicMock()
    project_images_dir = tmp_path / "project" / "image_dataset" / "original_images"
    project_images_dir.mkdir(parents=True, exist_ok=True)
    # ダミー画像ファイル作成
    (project_images_dir / "img_001.jpg").write_bytes(b"\xff\xd8\xff")
    (project_images_dir / "img_002.png").write_bytes(b"\x89PNG")

    project_root = tmp_path / "project"
    mock_project_info = MagicMock()
    mock_project_info.path = project_root
    mock_project_service.get_project.return_value = mock_project_info

    # DB接続先も同プロジェクトを指していると見なす（alignment check をパスさせる）
    monkeypatch.setattr("lorairo.public_api.export.get_current_project_root", lambda: project_root)

    # ImageRepository モック（フィルタ条件を適用して画像IDを返す）
    mock_repository = MagicMock()
    mock_repository.get_images_by_filter.return_value = (
        [{"id": 1}, {"id": 2}],
        2,
    )

    container = ServiceContainer()
    monkeypatch.setattr(container, "_dataset_export_service", mock_service)
    monkeypatch.setattr(container, "_project_management_service", mock_project_service)
    monkeypatch.setattr(container, "_image_repository", mock_repository)

    return mock_service


@pytest.mark.unit
class TestExportDataset:
    """export_dataset API テスト。"""

    def test_txt_format(self, mock_export_service: MagicMock, tmp_path: Path) -> None:
        """TXTフォーマットでエクスポート。"""
        output = tmp_path / "output"
        criteria = ExportCriteria(format_type="txt", resolution=512, tag_filter=["cat"])

        result = export_dataset("test-project", output, criteria)

        assert isinstance(result, ExportResult)
        assert result.format_type == "txt"
        assert result.resolution == 512
        assert result.file_count > 0
        mock_export_service.export_with_criteria.assert_called_once()

    def test_json_format(self, mock_export_service: MagicMock, tmp_path: Path) -> None:
        """JSONフォーマットでエクスポート。"""
        output = tmp_path / "output"
        criteria = ExportCriteria(format_type="json", resolution=1024, tag_filter=["cat"])

        result = export_dataset("test-project", output, criteria)

        assert result.format_type == "json"
        assert result.resolution == 1024
        mock_export_service.export_with_criteria.assert_called_once()

    def test_default_criteria_no_filter_raises(
        self, mock_export_service: MagicMock, tmp_path: Path
    ) -> None:
        """criteria未指定（フィルタなし）は InvalidInputError。"""
        from lorairo.public_api.exceptions import InvalidInputError

        output = tmp_path / "output"

        with pytest.raises(InvalidInputError):
            export_dataset("test-project", output)

    def test_string_path(self, mock_export_service: MagicMock, tmp_path: Path) -> None:
        """文字列パスでも動作。"""
        output = tmp_path / "output"
        criteria = ExportCriteria(tag_filter=["cat"])

        result = export_dataset("test-project", str(output), criteria)

        assert isinstance(result, ExportResult)

    def test_invalid_format(self, mock_export_service: MagicMock, tmp_path: Path) -> None:
        """無効なフォーマットでPydanticバリデーションエラー。"""
        from pydantic import ValidationError

        with pytest.raises(ValidationError) as exc_info:
            ExportCriteria(format_type="xml")

        assert "format_type" in str(exc_info.value)

    def test_empty_filter_result_returns_zero_count(
        self, mock_export_service: MagicMock, tmp_path: Path
    ) -> None:
        """export_with_criteria が空ディレクトリを返した場合は file_count=0 で返る。

        フィルタ結果 0 件の処理は export_with_criteria → export_filtered_dataset に委譲され、
        Service 層で正常系として扱われる。API 層は結果ファイル数で判断する。
        """
        # export_with_criteria が空ディレクトリを返すよう設定（0 件相当）
        empty_dir = tmp_path / "empty_output"
        empty_dir.mkdir(parents=True, exist_ok=True)
        mock_export_service.export_with_criteria.side_effect = None
        mock_export_service.export_with_criteria.return_value = empty_dir

        criteria = ExportCriteria(tag_filter=["nonexistent_tag"])
        result = export_dataset("test-project", tmp_path / "output", criteria)

        assert result.file_count == 0
        assert result.total_size == 0
        assert result.format_type == "txt"
        mock_export_service.export_with_criteria.assert_called_once()

    def test_db_project_mismatch_raises(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """DB接続先と project_name が指すプロジェクトが異なる場合、
        DatabaseConnectionError を発生させる。"""
        from lorairo.public_api.exceptions import DatabaseConnectionError

        # ProjectManagementService モック（プロジェクトは存在するが path は別）
        mock_project_service = MagicMock()
        mock_project_info = MagicMock()
        mock_project_info.path = tmp_path / "project_requested"
        mock_project_service.get_project.return_value = mock_project_info

        # DB接続先は別のプロジェクトを指している
        other_project = tmp_path / "project_connected"
        monkeypatch.setattr("lorairo.public_api.export.get_current_project_root", lambda: other_project)

        container = ServiceContainer()
        monkeypatch.setattr(container, "_project_management_service", mock_project_service)

        criteria = ExportCriteria(tag_filter=["cat"])
        with pytest.raises(DatabaseConnectionError) as exc_info:
            export_dataset("test-project", tmp_path / "output", criteria)

        # エラーメッセージに要求パスと接続中パスが含まれる
        assert "project_requested" in str(exc_info.value)
        assert "project_connected" in str(exc_info.value)

    def test_rating_normalized_for_db_query(self, mock_export_service: MagicMock, tmp_path: Path) -> None:
        """小文字 rating が API 層で大文字化されてから export_with_criteria に渡される。

        _apply_manual_filters は exact match、_apply_ai_rating_filter は
        UNRATED 分岐で大文字完全一致を使うため、正規化がないと 0 件ヒットになる。
        """
        captured: dict[str, object] = {}

        def capture_export(
            output_path: Path,
            format_type: str = "txt",
            resolution: int = 512,
            criteria: ImageFilterCriteria | None = None,
            **kwargs: object,
        ) -> Path:
            captured["manual"] = criteria.manual_rating_filter if criteria else None
            captured["ai"] = criteria.ai_rating_filter if criteria else None
            output_path.mkdir(parents=True, exist_ok=True)
            return output_path

        mock_export_service.export_with_criteria.side_effect = capture_export

        export_criteria = ExportCriteria(manual_rating="pg", ai_rating="unrated", tag_filter=["cat"])
        export_dataset("test-project", tmp_path / "output", export_criteria)

        assert captured["manual"] == "PG"
        assert captured["ai"] == "UNRATED"

    def test_excluded_tags_blank_stripped_before_db_query(
        self, mock_export_service: MagicMock, tmp_path: Path
    ) -> None:
        """空白要素を含む excluded_tags が API 層で除外されてから export_with_criteria に渡る。

        _apply_tag_filter で空文字列が NOT-EXISTS 内 LIKE '%%' に化けると
        タグを持つ画像を全て除外してしまうため、事前に除去する。
        """
        captured: dict[str, object] = {}

        def capture_export(
            output_path: Path,
            format_type: str = "txt",
            resolution: int = 512,
            criteria: ImageFilterCriteria | None = None,
            **kwargs: object,
        ) -> Path:
            captured["excluded"] = criteria.excluded_tags if criteria else None
            output_path.mkdir(parents=True, exist_ok=True)
            return output_path

        mock_export_service.export_with_criteria.side_effect = capture_export

        export_criteria = ExportCriteria(excluded_tags=["nsfw", "", "  "])
        export_dataset("test-project", tmp_path / "output", export_criteria)

        assert captured["excluded"] == ["nsfw"]

    def test_project_name_passed_to_filter_criteria(
        self, mock_export_service: MagicMock, tmp_path: Path
    ) -> None:
        """export_dataset に渡した project_name が ImageFilterCriteria.project_name として
        export_with_criteria に渡され、プロジェクトスコープのフィルタが適用される。

        _apply_project_filter は project_name を受け取って Image.project_id の
        サブクエリに変換するため、この値が None だとプロジェクト単位の絞り込みが
        機能しない。
        """
        captured: dict[str, object] = {}

        def capture_export(
            output_path: Path,
            format_type: str = "txt",
            resolution: int = 512,
            criteria: ImageFilterCriteria | None = None,
            **kwargs: object,
        ) -> Path:
            captured["project_name"] = criteria.project_name if criteria else None
            output_path.mkdir(parents=True, exist_ok=True)
            return output_path

        mock_export_service.export_with_criteria.side_effect = capture_export

        export_criteria = ExportCriteria(tag_filter=["cat"])
        export_dataset("my_project", tmp_path / "output", export_criteria)

        assert captured["project_name"] == "my_project"

    def test_tag_languages_passed_to_export_service(
        self, mock_export_service: MagicMock, tmp_path: Path
    ) -> None:
        """ExportCriteria.tag_languages が DatasetExportService へ渡される。"""
        captured: dict[str, object] = {}

        def capture_export(
            output_path: Path,
            format_type: str = "txt",
            resolution: int = 512,
            criteria: ImageFilterCriteria | None = None,
            **kwargs: object,
        ) -> Path:
            captured["tag_languages"] = kwargs.get("tag_languages")
            output_path.mkdir(parents=True, exist_ok=True)
            return output_path

        mock_export_service.export_with_criteria.side_effect = capture_export

        export_criteria = ExportCriteria(tag_filter=["cat"], tag_languages=["canonical", "ja"])
        export_dataset("my_project", tmp_path / "output", export_criteria)

        assert captured["tag_languages"] == ["canonical", "ja"]

    def test_file_count_counts_files_under_language_dirs(
        self, mock_export_service: MagicMock, tmp_path: Path
    ) -> None:
        """複数 tag_languages の言語別ディレクトリ配下にある実ファイル数を返す。"""

        def export_language_dirs(
            output_path: Path,
            format_type: str = "txt",
            resolution: int = 512,
            criteria: ImageFilterCriteria | None = None,
            **kwargs: object,
        ) -> Path:
            for language in ("canonical", "ja"):
                language_dir = output_path / language
                language_dir.mkdir(parents=True, exist_ok=True)
                (language_dir / "image.webp").write_bytes(b"fake")
                (language_dir / "image.txt").write_text("tag", encoding="utf-8")
            return output_path

        mock_export_service.export_with_criteria.side_effect = export_language_dirs

        result = export_dataset(
            "my_project",
            tmp_path / "output",
            ExportCriteria(tag_filter=["cat"], tag_languages=["canonical", "ja"]),
        )

        assert result.file_count == 4

    def test_export_images_all_formats_passes_quality_tag_model(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """export_images_all_formats が quality_tag_model を DatasetExportService へ渡す (#1765)。"""
        from lorairo.public_api.export import export_images_all_formats

        mock_service = MagicMock()
        mock_container = MagicMock()
        mock_container.dataset_export_service = mock_service
        monkeypatch.setattr("lorairo.public_api.export.ServiceContainer", lambda: mock_container)

        export_images_all_formats(
            "my_project",
            [1, 2],
            tmp_path / "out",
            quality_tag_model="pony_v7_aesthetic",
        )

        mock_service.export_dataset_all_formats.assert_called_once_with(
            [1, 2],
            tmp_path / "out",
            512,
            tag_languages=None,
            quality_tag_model="pony_v7_aesthetic",
        )


@pytest.mark.unit
class TestExportCriteria:
    """ExportCriteria バリデーションテスト。"""

    def test_defaults(self) -> None:
        """デフォルト値が正しい。"""
        criteria = ExportCriteria()
        assert criteria.format_type == "txt"
        assert criteria.resolution == 512

    def test_custom_values(self) -> None:
        """カスタム値を設定可能。"""
        criteria = ExportCriteria(format_type="json", resolution=1024)
        assert criteria.format_type == "json"
        assert criteria.resolution == 1024

    def test_tag_languages_blank_stripped(self) -> None:
        """tag_languages の空白要素は除外される。"""
        criteria = ExportCriteria(tag_languages=["canonical", "", "  ", "ja"])
        assert criteria.tag_languages == ["canonical", "ja"]

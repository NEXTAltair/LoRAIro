"""データセットエクスポートAPI。

DatasetExportService をラップし、エクスポート機能を提供。
"""

from pathlib import Path
from typing import TYPE_CHECKING

from lorairo.database.db_core import get_current_project_root
from lorairo.database.filter_criteria import ImageFilterCriteria
from lorairo.public_api.exceptions import (
    DatabaseConnectionError,
    ExportFailedError,
    InvalidFormatError,
    InvalidInputError,
)
from lorairo.public_api.types import ExportCriteria, ExportResult
from lorairo.services.service_container import ServiceContainer

if TYPE_CHECKING:
    from lorairo.services.dataset_export_service import ExportPreview
    from lorairo.services.dataset_export_service import ExportResult as ExportOperationResult


def preview_images_all_formats(
    project_name: str,
    image_ids: list[int],
    output_path: str | Path,
    resolution: int = 512,
    *,
    tag_languages: list[str] | None = None,
) -> "ExportPreview":
    """Preview exact-ID export using existing compatible DBs and no output writes."""
    from lorairo.database.access_policy import read_only_scope
    from lorairo.services.dataset_export_service import DatasetExportService
    from lorairo.services.service_container import service_container_scope
    from lorairo.utils.config import (
        DEFAULT_CONFIG_PATH,
        RuntimeConfiguration,
        get_config,
        get_runtime_configuration,
        runtime_configuration_scope,
    )

    DatasetExportService.validate_tag_languages(tag_languages)
    if not image_ids:
        raise ValueError("image_ids list cannot be empty")
    configuration = get_runtime_configuration() or RuntimeConfiguration(
        Path.cwd(), DEFAULT_CONFIG_PATH, get_config()
    )
    with (
        runtime_configuration_scope(configuration),
        read_only_scope(),
        service_container_scope() as container,
    ):
        container.set_active_project(project_name)
        return container.dataset_export_service.preview_dataset_all_formats(
            image_ids, Path(output_path), resolution, tag_languages=tag_languages
        )


def export_images_all_formats(
    project_name: str,
    image_ids: list[int],
    output_path: str | Path,
    resolution: int = 512,
    *,
    tag_languages: list[str] | None = None,
    quality_tag_model: str | None = None,
) -> "ExportOperationResult":
    """Export exact IDs as TXT/caption/JSON in one pass, returning per-ID evidence.

    Existing filtered and single-format APIs remain available through export_dataset.
    """
    from lorairo.services.dataset_export_service import DatasetExportService

    DatasetExportService.validate_tag_languages(tag_languages)
    container = ServiceContainer()
    container.set_active_project(project_name)
    return container.dataset_export_service.export_dataset_all_formats(
        image_ids,
        Path(output_path),
        resolution,
        tag_languages=tag_languages,
        quality_tag_model=quality_tag_model,
    )


# NOTE: LoRAIro は db_core.py でデータベースをグローバルに初期化する。
# project_name は存在確認に使うだけでは、config/lorairo.toml が別プロジェクトを
# 指している場合に全く別プロジェクトの画像を取り出してしまう。
# そのため get_current_project_root() と project_info.path を比較し、
# ミスマッチ時は明示的にエラーにする。


def export_dataset(
    project_name: str,
    output_path: str | Path,
    criteria: ExportCriteria | None = None,
) -> ExportResult:
    """プロジェクトのデータセットをエクスポート。

    Args:
        project_name: プロジェクト名。
        output_path: 出力ディレクトリパス。
        criteria: エクスポート条件。フィルタ条件（tag_filter, caption,
                 manual_rating, ai_rating, score_min, score_max のいずれか）を
                 必ず1つ以上指定すること。

    Returns:
        ExportResult: エクスポート結果。

    Raises:
        InvalidInputError: フィルタ条件が指定されていない場合。
        InvalidFormatError: サポートされていない形式が指定。
        DatabaseConnectionError: 現在接続中のDBと project_name が指すプロジェクトが異なる場合。
        ExportFailedError: エクスポート実行に失敗。

    使用例:
        >>> from lorairo.public_api import export_dataset
        >>> from lorairo.public_api.types import ExportCriteria
        >>>
        >>> criteria = ExportCriteria(
        ...     format_type="txt",
        ...     resolution=512,
        ...     tag_filter=["cat"],
        ... )
        >>> result = export_dataset("my_project", "/tmp/export", criteria)
        >>> print(f"エクスポート完了: {result.file_count}ファイル")
    """
    # プロジェクト存在確認
    container = ServiceContainer()
    project_info = container.project_management_service.get_project(project_name)

    # DB接続先とプロジェクト整合性チェック
    # LoRAIro は db_core.py でDBをグローバル初期化するため、project_name だけでは
    # クエリがスコープされない。config/lorairo.toml が別プロジェクトを指していると
    # 別プロジェクトの画像が返る事故になるので、明示的にミスマッチを検知する。
    current_db_root = get_current_project_root().resolve()
    requested_root = project_info.path.resolve()
    if current_db_root != requested_root:
        raise DatabaseConnectionError(
            project_name,
            f"DB接続先が要求プロジェクトと異なります "
            f"(要求: {requested_root}, 接続中: {current_db_root})。"
            f" config/lorairo.toml の database_dir を確認してください",
        )

    # クライテリア初期化
    if criteria is None:
        criteria = ExportCriteria()

    # フィルタ条件バリデーション
    if not criteria.has_any_filter():
        raise InvalidInputError(
            "criteria",
            "エクスポートには最低1つのフィルタ条件が必要です"
            " (tag_filter, caption, manual_rating, ai_rating, score_min, score_max のいずれか)",
        )

    # フォーマット検証
    supported_formats = ["txt", "json"]
    if criteria.format_type not in supported_formats:
        raise InvalidFormatError(criteria.format_type, supported_formats)

    output_dir = Path(output_path) if isinstance(output_path, str) else output_path

    service = container.dataset_export_service

    try:
        # フィルタ条件を ImageFilterCriteria に変換して export_with_criteria に委譲
        filter_criteria = ImageFilterCriteria(
            project_name=project_name,
            tags=criteria.tag_filter,
            excluded_tags=criteria.excluded_tags,
            # ImageFilterCriteria.caption はキーワードリスト (#1093)。単一キャプション文字列を包む
            caption=[criteria.caption] if criteria.caption else None,
            manual_rating_filter=criteria.manual_rating,
            ai_rating_filter=criteria.ai_rating,
            include_nsfw=criteria.include_nsfw,
            score_min=criteria.score_min,
            score_max=criteria.score_max,
        )

        result_path = service.export_with_criteria(
            output_path=output_dir,
            format_type=criteria.format_type,
            resolution=criteria.resolution,
            criteria=filter_criteria,
            tag_languages=criteria.tag_languages,
        )

        # 零件マッチ時はサービス側でディレクトリを作成しない場合があるため確保する
        result_path.mkdir(parents=True, exist_ok=True)

        # エクスポート結果の集計
        file_count = sum(1 for f in result_path.rglob("*") if f.is_file())
        total_size = sum(f.stat().st_size for f in result_path.rglob("*") if f.is_file())

        return ExportResult(
            output_path=result_path,
            file_count=file_count,
            total_size=total_size,
            format_type=criteria.format_type,
            resolution=criteria.resolution,
        )

    except Exception as e:
        raise ExportFailedError(criteria.format_type, str(e)) from e

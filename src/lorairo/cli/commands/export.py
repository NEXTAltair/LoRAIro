"""Dataset export commands.

データセット エクスポート コマンド。
image_ids を受け取り、タグ txt / キャプション txt / JSON の全形式を出力する。
検索責務は ``lorairo-cli images search`` に委譲する (Issue #698)。
"""

from contextlib import ExitStack
from pathlib import Path
from typing import Any

import typer
from rich.table import Table

from lorairo.cli._boundary import command_boundary
from lorairo.cli._console import make_console
from lorairo.cli._emit import emit_item, emit_result
from lorairo.cli._errors import result_exit_code
from lorairo.cli._help import PROJECT_OPTION_HELP
from lorairo.cli._image_ids import resolve_image_ids_input
from lorairo.cli._output_mode import is_json_mode
from lorairo.database.access_policy import read_only_scope
from lorairo.public_api.project import get_project as api_get_project
from lorairo.services.dataset_export_service import DatasetExportService
from lorairo.services.service_container import get_service_container, service_container_scope

# サブコマンドアプリ定義
app = typer.Typer(help="Dataset export commands")

# Rich console (Issue #254: Windows では safe_box=True で ASCII 罫線)
console = make_console()


def _render_export_summary_table(
    *,
    requested_count: int,
    summary: dict[str, Any],
    resolution: int,
    tag_languages: list[str] | None,
    quality_tag_model: str | None,
    output_path: Path,
    dry_run: bool,
    message: str,
) -> None:
    """Render human-readable export or dry-run summary table."""
    table = Table()
    table.add_column("Metric", style="cyan")
    table.add_column("Value", style="green")
    table.add_row("Requested Images", str(requested_count))
    for metric in (("would_export" if dry_run else "exported"), "skipped", "failed"):
        table.add_row(metric.title(), str(summary[metric]))
    table.add_row("Resolution", f"{resolution}px")
    table.add_row("Tag Languages", ", ".join(tag_languages or ["canonical"]))
    if not dry_run and quality_tag_model:
        table.add_row(
            "Quality Tag Missing",
            str(len(summary.get("quality_tag_missing_ids", []))),
        )
    table.add_row("Output Path", str(output_path))
    console.print(table)
    console.print(message)
    if not summary["ok"]:
        console.print(f"Retry image IDs: {summary['failed_ids']}")
        console.print(summary["error_details"])


@app.command("create")
def create(
    project: str = typer.Option(
        ...,
        "--project",
        "-p",
        help=PROJECT_OPTION_HELP,
    ),
    image_ids_csv: str | None = typer.Option(
        None,
        "--image-ids",
        help="Comma-separated image IDs to export (max 500)",
    ),
    image_ids_file: str | None = typer.Option(
        None,
        "--image-ids-file",
        help="Path to a newline/comma-separated image ID list (bulk export, Issue #1216).",
    ),
    output: str = typer.Option(
        ...,
        "--output",
        "-o",
        help="Output directory for exported dataset",
    ),
    resolution: int = typer.Option(
        512,
        "--resolution",
        "-r",
        help="Target resolution for processed images",
    ),
    tag_languages: list[str] | None = typer.Option(
        None,
        "--tag-language",
        help=(
            "Tag language to export. Use 'canonical' for existing tag output; repeat for multiple "
            "language-specific dataset directories."
        ),
    ),
    quality_tag_model: str | None = typer.Option(
        None,
        "--quality-tag-model",
        help=(
            "Scorer model name (models.name) whose score_label is prepended to TXT tags "
            "(before triggers). Ignored by --dry-run preview and metadata.json."
        ),
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview image count and manifest without writing dataset outputs or database records.",
    ),
) -> None:
    """Create a dataset export from a list of image IDs.

    指定した image_ids からデータセットをエクスポートします。
    タグ txt、キャプション txt、JSON の全形式を出力します。

    画像の検索には ``lorairo-cli images search`` を使用してください。

    Example:
        # まず検索で image_ids を取得

        lorairo-cli images search --project proj --json \\
          | jq -r 'select(.kind=="item")|.image_id' | paste -sd, > ids.txt

        # 取得した ids でエクスポート
        lorairo-cli export create --project proj --image-ids $(cat ids.txt) --output /tmp/out
    """
    with command_boundary(), ExitStack() as stack:
        if dry_run:
            # Do this before project lookup so even plain --dry-run cannot prepare DBs.
            from lorairo.utils.config import (
                DEFAULT_CONFIG_PATH,
                RuntimeConfiguration,
                get_config,
                get_runtime_configuration,
                runtime_configuration_scope,
            )

            configuration = get_runtime_configuration() or RuntimeConfiguration(
                Path.cwd(), DEFAULT_CONFIG_PATH, get_config()
            )
            stack.enter_context(runtime_configuration_scope(configuration))
            stack.enter_context(read_only_scope())
            stack.enter_context(service_container_scope())
        DatasetExportService.validate_tag_languages(tag_languages)
        # API層経由でプロジェクト確認 (未存在は ProjectNotFoundError → NOT_FOUND で伝播)
        api_get_project(project)

        # image_ids パース・検証 (--image-ids / --image-ids-file 排他、Issue #1216)。
        # typer.BadParameter → 境界が INVALID_INPUT exit 2
        image_ids, _is_file = resolve_image_ids_input(image_ids_csv, image_ids_file)
        total_images = len(image_ids)
        image_ids = list(dict.fromkeys(image_ids))

        # ServiceContainer を取得してプロジェクト DB に切り替え
        container = get_service_container()
        container.set_active_project(project)

        export_service = container.dataset_export_service
        output_path = Path(output)

        if not is_json_mode():
            action = "Previewing" if dry_run else "Exporting"
            console.print(f"{action} {len(image_ids)} image(s) to {output}")

        if dry_run:
            preview = export_service.preview_dataset_all_formats(
                image_ids, output_path, resolution, tag_languages=tag_languages
            )
            summary = preview.summary()
            message = "Export preview complete; no dataset outputs or database records were written."
            for item in preview.manifest:
                if is_json_mode():
                    emit_item(item)
                else:
                    console.print(item)
        else:
            export_kwargs: dict[str, Any] = {"tag_languages": tag_languages}
            if quality_tag_model is not None:
                export_kwargs["quality_tag_model"] = quality_tag_model
            report = export_service.export_dataset_all_formats(
                image_ids,
                output_path,
                resolution,
                **export_kwargs,
            )
            summary = report.summary()
            message = (
                "Export completed successfully."
                if summary["ok"]
                else "Export incomplete. Retry failed_ids after correcting error_details."
            )

        if is_json_mode():
            emit_result(
                message,
                **summary,
                output_path=str(output_path),
                total_images=total_images,
                resolution=resolution,
                tag_languages=tag_languages or ["canonical"],
            )
        else:
            _render_export_summary_table(
                requested_count=len(image_ids),
                summary=summary,
                resolution=resolution,
                tag_languages=tag_languages,
                quality_tag_model=quality_tag_model,
                output_path=output_path,
                dry_run=dry_run,
                message=message,
            )
        if not summary["ok"]:
            raise typer.Exit(code=result_exit_code(summary["status"]))

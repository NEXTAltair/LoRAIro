"""Image management commands.

画像の登録、メタデータ更新などの画像管理コマンド。
API層（lorairo.public_api）を経由してService層を利用する。

出力は ADR 0057/0058 に従う: ``--json`` 時は stdout に JSONL (item/result)、
それ以外は rich 人間向け。エラー整形は :func:`lorairo.cli._boundary.command_boundary`
に集約する。
"""

import json
import sys
from collections.abc import Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import Literal, get_args

import typer
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from rich.table import Table
from sqlalchemy.exc import SQLAlchemyError

from lorairo.cli._boundary import command_boundary
from lorairo.cli._console import make_console
from lorairo.cli._emit import emit_item, emit_result
from lorairo.cli._errors import result_exit_code
from lorairo.cli._glyphs import OK
from lorairo.cli._help import PROJECT_OPTION_HELP, images_register_no_version_note
from lorairo.cli._image_ids import (
    MAX_IMAGE_IDS,
    parse_image_ids,
    resolve_image_ids_input,
    validate_image_ids_exist,
)
from lorairo.cli._output_mode import is_json_mode
from lorairo.cli.commands.cross_project import copy_images as copy_images_command
from lorairo.cli.commands.cross_project import search_projects as search_projects_command
from lorairo.cli.commands.cross_project import show_image_origins as show_image_origins_command
from lorairo.cli.commands.duplicates import report as report_duplicates_command
from lorairo.cli.commands.processing import process as process_images_command
from lorairo.database.access_policy import read_only_scope
from lorairo.database.filter_criteria import ImageFilterCriteria
from lorairo.database.repository.annotation_record import AnnotationRepository
from lorairo.domain.crop_request import DEFAULT_CROP_ORIGIN, CropCreateRequest, CropRect
from lorairo.domain.generation_metadata import (
    AiGeneratedTagBatchResult,
    GenerationMetadataAnalysisItem,
)
from lorairo.public_api.exceptions import ImageNotFoundError, ResultSetTooLargeError
from lorairo.public_api.images import register_images as api_register_images
from lorairo.public_api.project import get_project as api_get_project
from lorairo.public_api.types import RegistrationResult
from lorairo.services.crop_batch_service import CropBatchOutcome, run_crop_batch
from lorairo.services.crop_detect_provider import (
    DEFAULT_EXISTING_IOU,
    DEFAULT_MIN_LONG_EDGE,
    DEFAULT_NMS_IOU,
    DEFAULT_PADDING,
    DETECTOR_CLASSES,
    UNSUPPORTED_DETECTOR_CLASSES,
    DetectionSettings,
    DetectorCropRectProvider,
    LibObjectDetector,
)
from lorairo.services.crop_rect_jsonl_provider import CropRectLineError, JsonlCropRectProvider
from lorairo.services.crop_service import create_crop_image, get_crop_source_info, normalize_crop_tags
from lorairo.services.service_container import get_service_container, service_container_scope

# サブコマンドアプリ定義
app = typer.Typer(help="Image management commands")

# Rich console (Issue #254: Windows では safe_box=True で ASCII 罫線)
console = make_console()
# 診断/警告用 stderr console。emit_ids の非 JSON 出力は stdout を機械可読 (ID のみ) に
# 保つため、警告は stderr へ回す (Issue #1216 / Codex P2)。
err_console = make_console(stderr=True)

MAX_IMAGE_LIST_FETCH = 500


class _SortSpec(BaseModel):
    """images search JSON スキーマのソート指定。"""

    field: Literal["image_id", "file_path"] = "image_id"
    direction: Literal["asc", "desc"] = "asc"


class ImageSearchQuery(BaseModel):
    """images search コマンドが受け付ける JSON 検索スキーマ。"""

    image_ids: list[int] | None = None
    tags: list[str] | None = None
    excluded_tags: list[str] | None = None
    caption: str | None = None
    manual_rating: str | None = None
    ai_rating: str | None = None
    score_min: float | None = None
    score_max: float | None = None
    only_unrated: bool = False
    missing_model: str | None = None
    # GUI 検索と同じく既定で R / X / XXX を含める (#1702)。従来の除外は "include_nsfw": false で得る。
    include_nsfw: bool = True
    # Issue #1216: オリジナル画像メタデータ条件 (解像度タグ監査等の DB 直読回避)
    width_min: int | None = Field(default=None, ge=1)
    width_max: int | None = Field(default=None, ge=1)
    height_min: int | None = Field(default=None, ge=1)
    height_max: int | None = Field(default=None, ge=1)
    filename_pattern: str | None = None
    format_name: str | None = Field(default=None, alias="format")
    phash: str | None = Field(
        default=None,
        description="Perceptual hash (16-char hex for exact match, or shorter prefix; case-insensitive, Issue #1506).",
    )
    phash_prefix: str | None = Field(
        default=None,
        description="Case-insensitive prefix match on perceptual hash (Issue #1506).",
    )
    limit: int = Field(default=500, ge=1, le=500)
    offset: int = Field(default=0, ge=0)
    # Issue #1216: bulk workflow 用に全マッチ ID を出力する opt-in。count-first の
    # ResultSetTooLargeError ガード (ADR 0060) を明示的にバイパスし、500 超も内部
    # ページングで image_id 行を全件出す (tags --image-ids-file へ pipe する用途)。
    emit_ids: bool = False
    sort: list[_SortSpec] = Field(default_factory=lambda: [_SortSpec()])

    model_config = ConfigDict(populate_by_name=True)


class ImagesCropItem(BaseModel):
    """JSONL item payload emitted by ``images crop --json`` (ADR 0092)."""

    kind: Literal["item"] = "item"
    parent_image_id: int
    child_image_id: int
    x: int
    y: int
    width: int
    height: int
    origin: str
    rating: str | None = None

    model_config = ConfigDict(title="ImagesCropItem")


class ImagesCropResult(BaseModel):
    """JSONL result payload emitted by ``images crop --json``."""

    kind: Literal["result"] = "result"
    ok: Literal[True] = True
    message: str
    parent_image_id: int
    child_image_id: int

    model_config = ConfigDict(title="ImagesCropResult")


CropBatchItemStatus = Literal["created", "would_create", "skipped", "failed"]
CropBatchItemReason = Literal[
    "already_exists",
    "duplicate_image",
    "invalid_rect",
    "parent_not_found",
    "io_error",
    "registration_failed",
    "invalid_row",
]


class ImagesCropBatchItem(BaseModel):
    """JSONL item payload emitted per rectangle by ``images crop-batch --json`` (ADR 0103)."""

    kind: Literal["item"] = "item"
    line: int | None = None
    status: CropBatchItemStatus
    parent_image_id: int | None = None
    child_image_id: int | None = None
    x: int | None = None
    y: int | None = None
    width: int | None = None
    height: int | None = None
    origin: str | None = None
    score: float | None = None
    reason: CropBatchItemReason | None = None
    message: str | None = None

    model_config = ConfigDict(title="ImagesCropBatchItem")


CropDetectItemReason = Literal[
    "already_exists",
    "duplicate_image",
    "invalid_rect",
    "parent_not_found",
    "io_error",
    "registration_failed",
    "no_detection",
    "below_min_score",
    "below_min_long_edge",
    "overlaps_existing_crop",
    "detector_unavailable",
    "detection_failed",
]


class ImagesCropDetectItem(BaseModel):
    """JSONL item payload emitted by ``images crop-detect --json`` (ADR 0110).

    ``images crop-batch`` の item と同じ項目。検出器由来なので ``line`` は常に null。
    矩形を伴わない親画像単位の結果 (``no_detection`` 等) は座標が null。
    """

    kind: Literal["item"] = "item"
    line: int | None = None
    status: CropBatchItemStatus
    parent_image_id: int | None = None
    child_image_id: int | None = None
    x: int | None = None
    y: int | None = None
    width: int | None = None
    height: int | None = None
    origin: str | None = None
    score: float | None = None
    reason: CropDetectItemReason | None = None
    message: str | None = None

    model_config = ConfigDict(title="ImagesCropDetectItem")


class ImagesCropBatchResult(BaseModel):
    """JSONL result payload emitted by ``images crop-batch --json``."""

    kind: Literal["result"] = "result"
    ok: bool
    status: Literal["success", "partial_success", "failed"]
    message: str
    project: str
    dry_run: bool
    total: int
    created: int
    would_create: int
    skipped: int
    failed: int
    created_ids: list[int]
    failed_lines: list[int]

    model_config = ConfigDict(title="ImagesCropBatchResult")


def _print_registration_summary(result: RegistrationResult, project: str) -> None:
    """画像登録結果のサマリーを表示する。

    Args:
        result: 登録結果
        project: プロジェクト名
    """
    console.print("\n[bold]Registration Summary[/bold]")
    table = Table(show_header=False)
    table.add_row("Total", f"{result.total}")
    table.add_row("Registered", f"[green]{result.successful}[/green]")
    table.add_row("Skipped (duplicates)", f"[yellow]{result.skipped}[/yellow]")
    table.add_row("Errors", f"[red]{result.failed}[/red]")
    console.print(table)

    if result.error_details:
        console.print("\n[yellow]Error details:[/yellow]")
        for err in result.error_details:
            console.print(f"  - {err}")

    if result.successful > 0:
        console.print(f"\n[green]{OK}[/green] Images registered to project: {project}")


def _apply_tags_to_images(
    repository: AnnotationRepository,
    image_ids: list[int],
    tag_list: list[str],
) -> tuple[int, list[str]]:
    """画像リストにタグを追加し、(追加数, 失敗タグリスト)を返す。

    Args:
        repository: 画像リポジトリ
        image_ids: 対象画像IDのリスト
        tag_list: 追加するタグのリスト

    Returns:
        (追加されたタグ件数, 失敗したタグのリスト)
    """
    total_added = 0
    failed_tags: list[str] = []
    for tag in tag_list:
        try:
            success, added = repository.add_tag_to_images_batch(image_ids, tag, None)
        except SQLAlchemyError:
            # Each repository call owns its transaction. Preserve earlier committed
            # tag results and report the failed operation in the existing payload.
            failed_tags.append(tag)
            continue
        if success:
            total_added += added
        else:
            failed_tags.append(tag)
    return total_added, failed_tags


def _print_update_summary(
    project: str,
    target_count: int,
    tag_list: list[str],
    total_added: int,
    failed_tags: list[str],
) -> None:
    """画像更新結果のサマリーを表示する。

    Args:
        project: プロジェクト名
        target_count: 対象画像数
        tag_list: 追加リクエストしたタグのリスト
        total_added: 実際に追加されたタグ件数
        failed_tags: 追加に失敗したタグのリスト
    """
    console.print("\n[bold]Update Summary[/bold]")
    table = Table(show_header=False)
    table.add_row("Project", project)
    table.add_row("Target images", str(target_count))
    table.add_row("Tags requested", ", ".join(tag_list))
    table.add_row("Tag assignments added", f"[green]{total_added}[/green]")
    if failed_tags:
        table.add_row("Failed tags", f"[red]{', '.join(failed_tags)}[/red]")
    console.print(table)

    if not failed_tags:
        console.print(f"\n[green]{OK}[/green] Updated {target_count} image(s) in project: {project}")


@app.command("register")
def register(
    path: str = typer.Argument(
        ...,
        help="Image file or directory path",
    ),
    project: str = typer.Option(
        ...,
        "--project",
        "-p",
        help=PROJECT_OPTION_HELP,
    ),
    skip_duplicates: bool = typer.Option(
        True,
        "--skip-duplicates/--include-duplicates",
        help="Exclude duplicate IDs from downstream selection; --include-duplicates selects existing IDs once.",
    ),
) -> None:
    """Register images from file or directory to project.

    画像ファイルまたはディレクトリからプロジェクトへ画像を登録します。
    pHashを計算して重複検出を行います。

    This only adds images to the project library; it does not create a dataset version.
    To keep a training dataset as a version, run `lorairo-cli dataset import <dir> -p PROJECT
    --dataset NAME` on the existing project instead (do not create a new project per version).

    JSON item rows carry input_path/outcome/image_id/project/selected. Registered and variant IDs
    are selected once; --include-duplicates also selects existing duplicate IDs. Check terminal
    result target_count and success before creating an ID file for the same project.
    Partial success exits 3 and complete failure exits 1; successful/empty/normal skip results exit 0.
    """
    with command_boundary():
        input_path = Path(path).resolve()

        # パス存在確認 (FileNotFoundError → IO_ERROR exit 1)
        if not input_path.exists():
            raise FileNotFoundError(f"Path not found: {path}")
        if not input_path.is_file() and not input_path.is_dir():
            raise FileNotFoundError(f"Not a file or directory: {path}")

        # プロジェクト存在確認 (未存在は ProjectNotFoundError → NOT_FOUND で伝播)
        api_get_project(project)
        get_service_container().set_active_project(project)

        # API層経由で画像登録（プロジェクトコンテキスト付き）
        result = api_register_images(
            input_path,
            skip_duplicates,
            project_name=project,
            on_item=emit_item if is_json_mode() else None,
            collect_items=False,
        )

        failed = bool(result.failed or result.interrupted)
        status = (
            "success"
            if not failed
            else ("partial_success" if result.successful + result.variant + result.skipped else "failed")
        )
        if is_json_mode():
            emit_result(
                f"Registered {result.successful} image(s) to project: {project}. "
                f"{images_register_no_version_note(project)}",
                ok=not failed,
                status=status,
                project=project,
                total=result.total,
                registered=result.successful,
                variant=result.variant,
                skipped=result.skipped,
                errors=result.failed,
                target_count=result.target_count,
                interrupted=result.interrupted,
                unprocessed=result.unprocessed,
                error_details=list(result.error_details) if result.error_details else [],
                error_details_truncated=result.error_details_truncated,
            )
        else:
            if result.total == 0:
                console.print(f"[yellow]Warning:[/yellow] No image files found in {path}")
            _print_registration_summary(result, project)
            console.print(f"[dim]{images_register_no_version_note(project)}[/dim]", soft_wrap=True)
        if failed:
            raise typer.Exit(result_exit_code(status))


@app.command("list")
def list_images(
    project: str = typer.Option(
        ...,
        "--project",
        "-p",
        help=PROJECT_OPTION_HELP,
    ),
    fetch: bool = typer.Option(
        False,
        "--fetch",
        help="Fetch image_id and file_path rows. Without this flag only the matching count is shown.",
    ),
    limit: int = typer.Option(
        MAX_IMAGE_LIST_FETCH,
        "--limit",
        "-l",
        max=MAX_IMAGE_LIST_FETCH,
        min=1,
        help=f"Maximum number of image rows to fetch (1-{MAX_IMAGE_LIST_FETCH})",
    ),
    offset: int = typer.Option(
        0,
        "--offset",
        min=0,
        help="Number of matching images to skip before fetching rows.",
    ),
    unrated: bool = typer.Option(
        False,
        "--unrated",
        help="Show only images without any saved rating rows.",
    ),
) -> None:
    """List images in a project.

    プロジェクトに登録されている画像の一覧を表示します (``--json`` で JSONL)。
    """
    with command_boundary():
        api_get_project(project)

        container = get_service_container()
        container.set_active_project(project)

        repository = container.db_manager.image_repo
        count_criteria = ImageFilterCriteria(include_nsfw=True, only_unrated=unrated)
        total_count = repository.get_images_count_only(count_criteria)

        if not fetch:
            suffix = " without ratings" if unrated else ""
            message = f"{total_count} image(s){suffix} found in project: {project}"
            if is_json_mode():
                # count = この応答の item 行数、total = 総ヒット数 に語義を統一する (#664)。
                # count-first は item を出さないため count=0、件数は total に載せる。
                emit_result(message, count=0, total=total_count)
            else:
                console.print(message)
            return

        if total_count > MAX_IMAGE_LIST_FETCH:
            raise ResultSetTooLargeError(matched=total_count, limit=MAX_IMAGE_LIST_FETCH)

        fetch_criteria = ImageFilterCriteria(
            include_nsfw=True,
            only_unrated=unrated,
            limit=limit,
            offset=offset,
        )
        image_records, total_count = repository.get_image_list_page(fetch_criteria)
        count = len(image_records)
        has_more = offset + count < total_count

        if is_json_mode():
            for record in image_records:
                emit_item(
                    {
                        "image_id": record.get("image_id"),
                        "file_path": record.get("file_path"),
                    }
                )
            emit_result(
                f"{count} image(s)",
                count=count,
                total=total_count,
                limit=limit,
                offset=offset,
                has_more=has_more,
            )
            return

        for record in image_records:
            print(f"{record.get('image_id')}\t{record.get('file_path')}")


@app.command("update")
def update(
    project: str = typer.Option(
        ...,
        "--project",
        "-p",
        help=PROJECT_OPTION_HELP,
    ),
    tags: str | None = typer.Option(
        None,
        "--tags",
        help="Tags to add (comma-separated)",
    ),
    image_id: int | None = typer.Option(
        None,
        "--image-id",
        help="Target specific image by ID",
    ),
) -> None:
    """Add tags to images in a project.

    プロジェクト内の画像にタグを追加します。
    --image-id を指定すると特定の1枚のみ更新します。
    指定しない場合はプロジェクト全画像が対象です。

    Example:
        lorairo-cli images update --project myproject --tags "cat,dog"
    """
    with command_boundary():
        if not tags:
            raise typer.BadParameter(
                'At least one update operation is required. Example: --tags "tag1,tag2"'
            )

        api_get_project(project)

        container = get_service_container()
        container.set_active_project(project)
        image_repo = container.db_manager.image_repo
        annotation_repo = container.db_manager.annotation_repo

        if image_id is not None:
            metadata = image_repo.get_image_metadata(image_id)
            if metadata is None:
                raise ImageNotFoundError(image_id)
            image_ids: list[int] = [image_id]
        else:
            criteria = ImageFilterCriteria(include_nsfw=True)
            image_records, _total = image_repo.get_images_by_filter(criteria)
            if not image_records:
                if is_json_mode():
                    emit_result(f"No images found in project: {project}", count=0)
                else:
                    console.print(f"[yellow]Warning:[/yellow] No images found in project: {project}")
                return
            image_ids = [int(r["id"]) for r in image_records]

        tag_list = [t.strip() for t in tags.split(",") if t.strip()]
        if not tag_list:
            raise typer.BadParameter("No valid tags specified.")

        total_added, failed_tags = _apply_tags_to_images(annotation_repo, image_ids, tag_list)

        if is_json_mode():
            emit_result(
                f"Updated {len(image_ids)} image(s) in project: {project}",
                project=project,
                target_images=len(image_ids),
                tags=tag_list,
                added=total_added,
                failed_tags=failed_tags,
            )
        else:
            _print_update_summary(
                project=project,
                target_count=len(image_ids),
                tag_list=tag_list,
                total_added=total_added,
                failed_tags=failed_tags,
            )

        # Preserve the existing result payload; distinguish successful tag operations from total failure.
        if failed_tags:
            status = "partial_success" if len(failed_tags) < len(tag_list) else "failed"
            raise typer.Exit(code=result_exit_code(status))


def _load_search_query(query_file: str | None, query: str | None) -> ImageSearchQuery:
    """--query-file / --query (or stdin) を読み込み ImageSearchQuery へ検証する。"""
    if query_file is None and query is None:
        raise typer.BadParameter("--query-file または --query - のいずれかを指定してください。")
    if query_file is not None and query is not None:
        raise typer.BadParameter("--query-file と --query は同時に指定できません。")
    try:
        if query_file is not None:
            raw = Path(query_file).read_text(encoding="utf-8")
        else:
            raw = sys.stdin.read() if query == "-" else (query or "")
        parsed = json.loads(raw)
    except (OSError, json.JSONDecodeError) as e:
        raise typer.BadParameter(f"JSON 読み込みエラー: {e}") from e
    try:
        return ImageSearchQuery.model_validate(parsed)
    except ValidationError as e:
        raise typer.BadParameter(f"検索スキーマが無効です: {e}") from e


def _emit_search_page(records: list[dict[str, object]], total: int, q: ImageSearchQuery) -> None:
    """通常検索 (count-first ページ) の結果を出力する。"""
    count = len(records)
    if is_json_mode():
        for record in records:
            emit_item(
                {
                    "image_id": record.get("id") or record.get("image_id"),
                    "file_path": record.get("file_path"),
                }
            )
        emit_result(
            f"{count} image(s)",
            count=count,
            total=total,
            limit=q.limit,
            offset=q.offset,
            has_more=q.offset + count < total,
        )
    else:
        for record in records:
            print(f"{record.get('id') or record.get('image_id')}\t{record.get('file_path')}")


def _search_query_to_criteria(q: ImageSearchQuery) -> ImageFilterCriteria:
    """ImageSearchQuery を ImageFilterCriteria へ変換する (search コマンドの下請け)。"""
    sort_spec = q.sort[0] if q.sort else _SortSpec()
    return ImageFilterCriteria(
        image_ids=q.image_ids,
        tags=q.tags,
        excluded_tags=q.excluded_tags,
        # ImageFilterCriteria.caption はキーワードリスト (#1093)。単一キャプション文字列を包む
        caption=[q.caption] if q.caption else None,
        manual_rating_filter=q.manual_rating,
        ai_rating_filter=q.ai_rating,
        score_min=q.score_min,
        score_max=q.score_max,
        only_unrated=q.only_unrated,
        missing_model_litellm_id=q.missing_model,
        include_nsfw=q.include_nsfw,
        # Issue #1216: 画像メタデータ条件 (width/height/filename/format)
        width_min=q.width_min,
        width_max=q.width_max,
        height_min=q.height_min,
        height_max=q.height_max,
        filename_pattern=q.filename_pattern,
        format_name=q.format_name,
        phash=q.phash,
        phash_prefix=q.phash_prefix,
        limit=q.limit,
        offset=q.offset,
        sort_field=sort_spec.field,
        sort_direction=sort_spec.direction,
    )


# emit_ids 全件出力のページサイズ。DB 側チャンクサイズと揃える。
_EMIT_IDS_PAGE_SIZE = 500
# emit_ids の総出力上限。tags --image-ids-file の上限 (MAX_IMAGE_IDS_FILE) と揃える。
_EMIT_IDS_MAX = 100_000


def _emit_all_matching_ids(container: object, criteria: ImageFilterCriteria) -> None:
    """全マッチ image_id をページングで出力する (Issue #1216 emit_ids opt-in)。

    count-first の ResultSetTooLargeError ガードを明示バイパスして呼ばれる。500 件
    ずつ単一 ID カーソルから取得し、image_id のみの item 行を全件出力する。tags
    --image-ids-file へ pipe する用途。_EMIT_IDS_MAX を超える場合は上限で打ち切り、
    result に truncated=true を明示する (silent 打ち切りを避ける)。
    """
    repo = container.db_manager.image_repo  # type: ignore[attr-defined]
    emitted = 0
    with repo.image_id_pages(criteria, page_size=_EMIT_IDS_PAGE_SIZE, max_ids=_EMIT_IDS_MAX) as (
        total,
        pages,
    ):
        for image_ids in pages:
            for image_id in image_ids:
                if is_json_mode():
                    emit_item({"image_id": image_id})
                else:
                    print(image_id)
                emitted += 1
    truncated = emitted < total
    if is_json_mode():
        emit_result(
            f"{emitted} image id(s)",
            count=emitted,
            total=total,
            emit_ids=True,
            truncated=truncated,
        )
    elif truncated:
        # stdout は ID のみ (--image-ids-file へ pipe 可能) に保ち、警告は stderr へ (Codex P2)。
        err_console.print(
            f"[yellow]警告:[/yellow] {total} 件中 {emitted} 件で打ち切り (上限 {_EMIT_IDS_MAX})"
        )


@app.command("search")
def search_images(
    project: str = typer.Option(..., "--project", "-p", help=PROJECT_OPTION_HELP),
    query_file: str | None = typer.Option(None, "--query-file", help="Path to JSON search schema file"),
    query: str | None = typer.Option(None, "--query", help="JSON search schema string or '-' for stdin"),
) -> None:
    """Search images using a JSON search schema (read-only).

    JSON 検索スキーマを受け取り、条件に合う画像を返します（副作用なし）。

    Examples:

        lorairo-cli images search --project proj --query-file search.json --json

        echo '{"tags":["cat"]}' | lorairo-cli images search --project proj --query - --json
    """
    with command_boundary():
        q = _load_search_query(query_file, query)

        api_get_project(project)
        container = get_service_container()
        container.set_active_project(project)

        criteria = _search_query_to_criteria(q)

        if q.emit_ids:
            # bulk workflow 用の全件 ID 出力 (Issue #1216)。count-first ガードを明示バイパスし、
            # 内部ページングで全マッチ image_id を出す (tags --image-ids-file へ pipe する用途)。
            _emit_all_matching_ids(container, criteria)
            return

        total_count = container.db_manager.image_repo.get_images_count_only(criteria)
        if total_count > MAX_IMAGE_LIST_FETCH and criteria.image_ids is None:
            raise ResultSetTooLargeError(matched=total_count, limit=MAX_IMAGE_LIST_FETCH)

        records, total = container.db_manager.image_repo.get_images_by_filter(criteria)
        _emit_search_page(records, total, q)


def _image_metadata_payload(metadata_row: dict[str, object] | None) -> dict[str, object] | None:
    """images show の item 出力に載せる画像基本メタデータを組み立てる (Issue #1215)。

    「アノテーションと画像実物の突き合わせ」に必要な最小集合 (パス・寸法・形式・
    識別子) に絞る。パスは DB 保存値 (project root 相対) をスラッシュ区切りへ正規化
    して返し、エージェントがそのまま Read で開ける形にする。

    Args:
        metadata_row: `get_images_metadata_batch` の 1 行。見つからない場合は None。

    Returns:
        メタデータ辞書。row が None の場合は None。
    """
    if metadata_row is None:
        return None
    return {
        "stored_image_path": str(metadata_row.get("stored_image_path", "")).replace("\\", "/"),
        "original_image_path": str(metadata_row.get("original_image_path", "")).replace("\\", "/"),
        "width": metadata_row.get("width"),
        "height": metadata_row.get("height"),
        "format": metadata_row.get("format"),
        "filename": metadata_row.get("filename"),
        "extension": metadata_row.get("extension"),
        "phash": metadata_row.get("phash"),
        "uuid": metadata_row.get("uuid"),
    }


@app.command("show")
def show(
    image_ids_positional: list[str] | None = typer.Argument(
        None,
        metavar="[IMAGE_IDS]...",
        help="Image IDs (space or comma separated). Alternative to --image-ids.",
    ),
    project: str = typer.Option(..., "--project", "-p", help=PROJECT_OPTION_HELP),
    image_ids_csv: str | None = typer.Option(None, "--image-ids", help="Comma-separated image IDs"),
    include_rejected: bool = typer.Option(
        False,
        "--include-rejected",
        help="Include soft-rejected tags/captions in the output.",
    ),
) -> None:
    """Show current annotations and image metadata for images (read-only).

    指定した image_ids の現行アノテーション（タグ/キャプション/スコア/レーティング）と
    画像基本メタデータ (パス/寸法/形式、Issue #1215) を表示します。タグ修正や画像実物
    との突き合わせの判断材料として使うためのコマンドで、書き込みは行いません。
    画像 ID は位置引数 (`images show 42 57`) と `--image-ids 42,57` のどちらでも指定できます。

    Example:
        lorairo-cli images show --project proj --image-ids 42,57 --json
        lorairo-cli images show 42 57 --project proj --json
    """
    with command_boundary():
        # 入力検証 (INVALID_INPUT) を project 解決より先に行う (Codex P2):
        # ID 欠落時に NOT_FOUND / IO_ERROR で誤報告しない
        id_sources = list(image_ids_positional or [])
        if image_ids_csv:
            id_sources.append(image_ids_csv)
        if not id_sources:
            raise typer.BadParameter(
                "画像 ID を指定してください: `images show 42 57` または `--image-ids 42,57`。"
            )
        image_ids = parse_image_ids(",".join(id_sources))
        if not image_ids:
            raise typer.BadParameter("画像 ID に有効な値がありません。")
        if len(image_ids) > MAX_IMAGE_IDS:
            raise typer.BadParameter(f"画像 ID は最大 {MAX_IMAGE_IDS} 件まで。")
        api_get_project(project)

        container = get_service_container()
        container.set_active_project(project)
        validate_image_ids_exist(container, image_ids)

        image_repo = container.db_manager.image_repo
        annotations_by_id = image_repo.get_image_annotations_batch(
            image_ids, include_rejected=include_rejected
        )
        # 画像実物との突き合わせ用メタデータ (パス・寸法等) を一括取得する (Issue #1215)。
        # アノテーションは上で取得済みなので include_annotations=False で二重フェッチを避ける。
        metadata_rows = image_repo.get_images_metadata_batch(image_ids, include_annotations=False)
        metadata_by_id = {row.get("id", row.get("image_id")): row for row in metadata_rows}

        if is_json_mode():
            for image_id in image_ids:
                annotations = annotations_by_id[image_id]
                metadata = _image_metadata_payload(metadata_by_id.get(image_id))
                emit_item(
                    {
                        "image_id": image_id,
                        "phash": metadata["phash"] if metadata is not None else None,
                        "stored_image_path": (
                            metadata["stored_image_path"] if metadata is not None else None
                        ),
                        "metadata": metadata,
                        "tags": annotations["tags"],
                        "captions": annotations["captions"],
                        "scores": annotations["scores"],
                        "score_labels": annotations["score_labels"],
                        "ratings": annotations["ratings"],
                        "quality_summary": annotations["quality_summary"],
                    }
                )
            emit_result(f"{len(image_ids)} image(s)", target_images=len(image_ids))
        else:
            for image_id in image_ids:
                annotations = annotations_by_id[image_id]
                tag_names = [t["tag"] for t in annotations["tags"]]
                caption_texts = [c["caption"] for c in annotations["captions"]]
                metadata = _image_metadata_payload(metadata_by_id.get(image_id))
                console.print(f"\n[bold]Image {image_id}[/bold]")
                if metadata is not None:
                    console.print(
                        f"  path: {metadata['stored_image_path']}"
                        f" ({metadata['width']}x{metadata['height']}, {metadata['format']})"
                    )
                    if metadata.get("phash"):
                        console.print(f"  phash: {metadata['phash']}")
                console.print(f"  tags: {', '.join(tag_names) if tag_names else '(none)'}")
                console.print(f"  captions: {' | '.join(caption_texts) if caption_texts else '(none)'}")


@app.command("analyze-metadata")
def analyze_metadata(
    image_ids_positional: list[str] | None = typer.Argument(
        None,
        metavar="[IMAGE_IDS]...",
        help="Image IDs (space or comma separated). Omit to analyze images that have no result yet.",
    ),
    project: str = typer.Option(..., "--project", "-p", help=PROJECT_OPTION_HELP),
    image_ids_csv: str | None = typer.Option(None, "--image-ids", help="Comma-separated image IDs"),
    force: bool = typer.Option(
        False,
        "--force",
        help="Replace existing analysis results of the given image IDs (requires image IDs).",
    ),
    limit: int = typer.Option(
        MAX_IMAGE_IDS,
        "--limit",
        min=1,
        max=MAX_IMAGE_IDS,
        help="Maximum number of unanalyzed images to process when no image IDs are given.",
    ),
    after_id: int = typer.Option(
        0,
        "--after-id",
        min=0,
        help="Only consider unanalyzed images with an ID greater than this (use next_after_id to continue).",
    ),
) -> None:
    """Read generation metadata from stored image files and save the analysis (ADR 0106).

    保存済みの画像ファイルから生成メタデータ (PNG の parameters 等) を読み直して保存します。
    画像 ID を省くと、解析結果の無い画像を ID 順に最大 --limit 件処理します。ファイル欠落などで
    解析できなかった画像は未解析のまま残るため、結果の next_after_id を --after-id に渡して先へ進めます。
    既存の原データは書き換えません。--force は指定した画像の解析結果を置き換えます。
    タグとキャプションには触れません。JSON item rows carry image_id/action/status/tool;
    the result row carries counts and remaining_unanalyzed.
    """
    with command_boundary():
        image_ids = _parse_analyze_image_ids(image_ids_positional, image_ids_csv, force)
        api_get_project(project)

        container = get_service_container()
        container.set_active_project(project)
        db_manager = container.db_manager
        if image_ids:
            validate_image_ids_exist(container, image_ids)
        else:
            image_ids = db_manager.get_unanalyzed_generation_image_ids(limit, after_id)

        items = db_manager.analyze_generation_metadata(image_ids, force=force)
        next_after_id = max(image_ids) if image_ids else None
        counts = _report_generation_analysis(
            items, db_manager.count_unanalyzed_generation_images(), next_after_id
        )
        if counts.get("file_missing", 0) + counts.get("save_failed", 0):
            raise typer.Exit(result_exit_code("partial_success" if counts.get("analyzed") else "failed"))


def _parse_optional_image_ids(positional: list[str] | None, csv: str | None) -> list[int]:
    """任意の画像 ID 指定を検証して返す。省略時は空リスト。"""
    id_sources = list(positional or [])
    if csv is not None:
        id_sources.append(csv)
    image_ids = parse_image_ids(",".join(id_sources)) if id_sources else []
    if id_sources and not image_ids:
        raise typer.BadParameter("画像 ID に有効な値がありません。")
    if len(image_ids) > MAX_IMAGE_IDS:
        raise typer.BadParameter(f"画像 ID は最大 {MAX_IMAGE_IDS} 件まで。")
    return image_ids


def _parse_analyze_image_ids(positional: list[str] | None, csv: str | None, force: bool) -> list[int]:
    """analyze-metadata の画像 ID 指定を検証して返す。省略時は空リスト。"""
    image_ids = _parse_optional_image_ids(positional, csv)
    if force and not image_ids:
        raise typer.BadParameter("--force は画像 ID と一緒に指定してください。")
    return image_ids


def _report_generation_analysis(
    items: list[GenerationMetadataAnalysisItem], remaining: int, next_after_id: int | None
) -> dict[str, int]:
    """再解析の結果を出力し、action ごとの件数を返す。"""
    counts: dict[str, int] = {}
    for item in items:
        counts[item.action] = counts.get(item.action, 0) + 1
    summary = {
        "analyzed": counts.get("analyzed", 0),
        "skipped_analyzed": counts.get("skipped_analyzed", 0),
        "file_missing": counts.get("file_missing", 0),
        "save_failed": counts.get("save_failed", 0),
    }
    if is_json_mode():
        for item in items:
            emit_item(
                {
                    "image_id": item.image_id,
                    "action": item.action,
                    "status": item.status.value if item.status else None,
                    "tool": item.tool,
                }
            )
        emit_result(
            f"Analyzed generation metadata of {summary['analyzed']} image(s)",
            ok=summary["file_missing"] + summary["save_failed"] == 0,
            target_images=len(items),
            remaining_unanalyzed=remaining,
            next_after_id=next_after_id,
            **summary,
        )
    else:
        for item in items:
            status = f" {item.status.value}" if item.status else ""
            tool = f" ({item.tool})" if item.tool else ""
            console.print(f"  {item.image_id}: {item.action}{status}{tool}")
        console.print(
            ", ".join(f"{key}={value}" for key, value in summary.items())
            + f", remaining_unanalyzed={remaining}, next_after_id={next_after_id}"
        )
    return counts


@app.command("tag-ai-generated")
def tag_ai_generated(
    image_ids_positional: list[str] | None = typer.Argument(
        None,
        metavar="[IMAGE_IDS]...",
        help="Image IDs (space or comma separated). Omit to target all images in the project.",
    ),
    project: str = typer.Option(..., "--project", "-p", help=PROJECT_OPTION_HELP),
    image_ids_csv: str | None = typer.Option(None, "--image-ids", help="Comma-separated image IDs"),
    revoke: bool = typer.Option(
        False,
        "--revoke",
        help="Delete ai generated tag rows added by GENERATION_METADATA instead of adding.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Count tags that would be added or revoked without writing.",
    ),
) -> None:
    """Apply or revoke the ai generated tag in bulk from saved generation metadata (ADR 0107).

    保存済みの生成メタデータを根拠 (`is_ai_generation_evidence`) に、既存の画像へ擬似モデル
    GENERATION_METADATA の `ai generated` タグを一括で付けます。他のモデルや手入力・関連ファイルの
    同じタグ (大小・アンダースコア違いや soft-reject 済みを含む) が既にある画像は飛ばします。
    --revoke は GENERATION_METADATA のタグ行だけを一括で削除します。--dry-run は書き込まずに件数を返します。
    """
    with command_boundary():
        image_ids = _parse_optional_image_ids(image_ids_positional, image_ids_csv)
        api_get_project(project)

        container = get_service_container()
        container.set_active_project(project)
        if image_ids:
            validate_image_ids_exist(container, image_ids)
        target_ids = image_ids or None
        db_manager = container.db_manager
        result = (
            db_manager.revoke_ai_generated_tags_batch(target_ids, dry_run=dry_run)
            if revoke
            else db_manager.apply_ai_generated_tags_batch(target_ids, dry_run=dry_run)
        )
        _report_ai_generated_tag_batch(result)


def _report_ai_generated_tag_batch(result: AiGeneratedTagBatchResult) -> None:
    """tag-ai-generated の結果を出力する。"""
    if result.revoked:
        verb = "Would revoke" if result.dry_run else "Revoked"
        message = f"{verb} {result.tags_revoked} GENERATION_METADATA tag(s)"
    else:
        verb = "Would add" if result.dry_run else "Added"
        message = f"{verb} ai generated tag to {result.tags_added} image(s)"
    if is_json_mode():
        emit_result(
            message,
            dry_run=result.dry_run,
            revoked=result.revoked,
            target_images=result.target_images,
            evidence_images=result.evidence_images,
            tags_added=result.tags_added,
            tags_skipped=result.tags_skipped,
            tags_revoked=result.tags_revoked,
        )
        return
    console.print(message)
    console.print(
        f"target_images={result.target_images}, evidence_images={result.evidence_images}, "
        f"tags_added={result.tags_added}, tags_skipped={result.tags_skipped}, "
        f"tags_revoked={result.tags_revoked}, dry_run={result.dry_run}, revoked={result.revoked}"
    )


@app.command("crop")
def crop(
    image_id: int = typer.Argument(
        ...,
        metavar="IMAGE_ID",
        help="Parent image ID to crop from.",
    ),
    project: str = typer.Option(..., "--project", "-p", help=PROJECT_OPTION_HELP),
    x: int = typer.Option(..., "--x", help="Crop rectangle left edge in parent pixels."),
    y: int = typer.Option(..., "--y", help="Crop rectangle top edge in parent pixels."),
    width: int = typer.Option(..., "--width", help="Crop rectangle width in parent pixels."),
    height: int = typer.Option(..., "--height", help="Crop rectangle height in parent pixels."),
    tag: list[str] | None = typer.Option(
        None,
        "--tag",
        help="Tag to copy onto the crop; repeatable. Omit to copy every candidate tag of the parent.",
    ),
    rating: str | None = typer.Option(
        None,
        "--rating",
        help="Rating for the crop (PG, PG-13, R, X, XXX). Omit to inherit the parent manual rating.",
    ),
    origin: str = typer.Option(
        DEFAULT_CROP_ORIGIN,
        "--origin",
        help="Provenance stored on the parent-child relation, e.g. manual or a detector name.",
    ),
) -> None:
    """Create a crop image from an explicit rectangle and return the new child image ID.

    親画像の矩形を切り出し、独立した画像 ID で登録します (ADR 0092)。タグと
    レーティングは既定で親からコピーし、``--tag`` / ``--rating`` で上書きできます。
    元画像のファイル・タグ・レーティングは変更しません。

    Example:
        lorairo-cli images crop 42 --project proj --x 10 --y 20 --width 512 --height 512 --json
    """
    with command_boundary():
        api_get_project(project)
        container = get_service_container()
        container.set_active_project(project)

        db_manager = container.db_manager
        source = get_crop_source_info(image_id, db_manager=db_manager)
        tags = normalize_crop_tags(tag) if tag else source.candidate_tags
        request = CropCreateRequest(
            parent_image_id=image_id,
            rect=CropRect(x=x, y=y, width=width, height=height),
            tags=tags,
            rating=rating if rating is not None else source.rating,
            origin=origin,
        )
        child_id = create_crop_image(
            request,
            db_manager=db_manager,
            fsm=container.file_system_manager,
        )
        if is_json_mode():
            emit_item(
                ImagesCropItem(
                    parent_image_id=request.parent_image_id,
                    child_image_id=child_id,
                    x=request.rect.x,
                    y=request.rect.y,
                    width=request.rect.width,
                    height=request.rect.height,
                    origin=request.origin,
                    rating=request.rating,
                )
            )
            emit_result(
                "Crop image created",
                parent_image_id=request.parent_image_id,
                child_image_id=child_id,
            )
        else:
            console.print(f"[green]{OK}[/green] child_image_id={child_id}")


def _crop_batch_item_from_line_error(error: CropRectLineError) -> ImagesCropBatchItem:
    return ImagesCropBatchItem(
        line=error.line,
        status="failed",
        parent_image_id=error.image_id,
        reason="invalid_row",
        message=error.message,
    )


def _crop_batch_item_from_outcome[ItemT: (ImagesCropBatchItem, ImagesCropDetectItem)](
    outcome: CropBatchOutcome, model: type[ItemT]
) -> ItemT:
    """一括処理の結果を item payload にする (理由コードは item モデルの Literal で検証する)。"""
    candidate = outcome.candidate
    rect = candidate.rect if candidate is not None else None
    return model.model_validate(
        {
            "line": outcome.line,
            "status": outcome.status,
            "parent_image_id": outcome.parent_image_id,
            "child_image_id": outcome.child_image_id,
            "x": rect.x if rect is not None else None,
            "y": rect.y if rect is not None else None,
            "width": rect.width if rect is not None else None,
            "height": rect.height if rect is not None else None,
            "origin": outcome.origin,
            "score": candidate.score if candidate is not None else None,
            "reason": outcome.reason,
            "message": outcome.message,
        }
    )


def _print_crop_batch_item(item: ImagesCropBatchItem | ImagesCropDetectItem) -> None:
    """人間向けに skipped / failed の行だけを表示する (作成成功は件数サマリーに集約)。"""
    if item.status not in ("skipped", "failed"):
        return
    color = "yellow" if item.status == "skipped" else "red"
    location = f"line={item.line} " if isinstance(item, ImagesCropBatchItem) else ""
    rect = (
        f" rect=({item.x},{item.y},{item.width},{item.height})"
        if isinstance(item, ImagesCropDetectItem) and item.x is not None
        else ""
    )
    console.print(
        f"[{color}]{item.status}[/{color}] {location}image_id={item.parent_image_id}{rect}"
        f" {item.reason}: {item.message}",
        markup=True,
        highlight=False,
    )


def _enter_dry_run_scope(stack: ExitStack) -> None:
    """dry-run 用に runtime 設定を固定し、read-only かつ分離した service container へ入る。"""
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


def _load_crop_rect_provider(rects: str, origin: str) -> JsonlCropRectProvider:
    """--rects / --origin を検証して JSONL provider を読み込む (入力不正は UsageError)。"""
    if not origin.strip():
        raise typer.BadParameter("--origin must not be empty.")
    rects_path = Path(rects)
    if not rects_path.is_file():
        raise typer.BadParameter(f"--rects file not found: {rects}")
    try:
        return JsonlCropRectProvider.from_path(rects_path, default_origin=origin, max_rows=MAX_IMAGE_IDS)
    except UnicodeDecodeError as exc:
        raise typer.BadParameter(f"--rects must be UTF-8 JSONL: {exc.reason}") from exc


def _report_crop_batch_summary(
    items: Sequence[ImagesCropBatchItem | ImagesCropDetectItem],
    *,
    project: str,
    dry_run: bool,
    json_mode: bool,
    unit: str = "row",
) -> Literal["success", "partial_success", "failed"]:
    """件数サマリーを出力し、終了コード判定用の status を返す (skipped は成功扱い)。"""
    counts = {
        status: sum(item.status == status for item in items)
        for status in ("created", "would_create", "skipped", "failed")
    }
    succeeded = counts["created"] + counts["would_create"] + counts["skipped"]
    status: Literal["success", "partial_success", "failed"]
    if counts["failed"] == 0:
        status = "success"
    else:
        status = "partial_success" if succeeded else "failed"
    message = (
        f"{'Would create' if dry_run else 'Created'} "
        f"{counts['would_create'] if dry_run else counts['created']} crop(s) from {len(items)} {unit}(s)"
    )
    if not json_mode:
        prefix = "[dry-run] " if dry_run else ""
        console.print(
            f"{prefix}{message}: skipped={counts['skipped']}, failed={counts['failed']}",
            highlight=False,
        )
        return status
    summary = ImagesCropBatchResult(
        ok=status == "success",
        status=status,
        message=message,
        project=project,
        dry_run=dry_run,
        total=len(items),
        created=counts["created"],
        would_create=counts["would_create"],
        skipped=counts["skipped"],
        failed=counts["failed"],
        created_ids=[
            item.child_image_id
            for item in items
            if item.status == "created" and item.child_image_id is not None
        ],
        failed_lines=sorted(
            item.line for item in items if item.status == "failed" and item.line is not None
        ),
    )
    emit_result(**summary.model_dump(mode="json", exclude={"kind"}))
    return status


@app.command("crop-batch")
def crop_batch(
    project: str = typer.Option(..., "--project", "-p", help=PROJECT_OPTION_HELP),
    rects: str = typer.Option(
        ...,
        "--rects",
        help=(
            "JSONL file, one rectangle per line: "
            '{"image_id", "x", "y", "width", "height", "origin"?, "score"?}. Max 500 rows.'
        ),
    ),
    origin: str = typer.Option(
        DEFAULT_CROP_ORIGIN,
        "--origin",
        help="Provenance used for rows that omit origin, e.g. manual or an external detector name.",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Validate rectangles and report would_create without writing."
    ),
) -> None:
    """Create crop images in bulk from externally prepared rectangles (JSONL).

    外部で用意した矩形 (1 行 = image_id と矩形) から ``images crop`` と同じ処理で
    クロップ画像を一括作成します (ADR 0103)。座標は EXIF 適用後の表示向き (ADR 0092)。
    1 矩形 = 1 item 行で、不正な行・範囲外・未登録の image_id は行番号付きで failed に
    なり残りは続行します。同じ親・矩形・由来が既にあれば skipped (再実行は冪等)。
    部分成功は exit 3、全件失敗は exit 1。

    Example:
        lorairo-cli --json images crop-batch --project proj --rects rects.jsonl --dry-run
    """
    with command_boundary(), ExitStack() as stack:
        if dry_run:
            # export create --dry-run と同じく、プロジェクト解決より前に read-only へ入り、
            # 出力ディレクトリの初期化 (FileSystemManager.initialize) も DB 準備もさせない。
            _enter_dry_run_scope(stack)
        provider = _load_crop_rect_provider(rects, origin)

        api_get_project(project)
        container = get_service_container()
        container.set_active_project(project)

        json_mode = is_json_mode()
        items: list[ImagesCropBatchItem] = []

        def report(item: ImagesCropBatchItem) -> None:
            items.append(item)
            if json_mode:
                emit_item(item)
            else:
                _print_crop_batch_item(item)

        for error in provider.line_errors:
            report(_crop_batch_item_from_line_error(error))
        run_crop_batch(
            provider,
            provider.parent_image_ids,
            db_manager=container.db_manager,
            fsm=container.file_system_manager,
            dry_run=dry_run,
            on_outcome=lambda outcome: report(_crop_batch_item_from_outcome(outcome, ImagesCropBatchItem)),
        )

        status = _report_crop_batch_summary(items, project=project, dry_run=dry_run, json_mode=json_mode)
        if status != "success":
            raise typer.Exit(result_exit_code(status))


CropDetectClass = Literal["person", "face", "head", "halfbody"]
CROP_DETECT_CLASS_CHOICES: tuple[str, ...] = get_args(CropDetectClass)
"""``--class`` の選択肢。未対応クラスも選択肢に出し、指定時に理由付きで拒否する。"""


def _crop_detect_class_help() -> str:
    defaults = ", ".join(
        f"{spec.class_name}={spec.detector} (min-score {spec.default_min_score})"
        for spec in DETECTOR_CLASSES.values()
    )
    return f"Target class. {defaults}. halfbody is rejected (license not reviewed)."


def _resolve_crop_detect_targets(
    class_name: str, image_ids_csv: str | None, image_ids_file: str | None
) -> list[int]:
    """--class と親画像 ID を検証する (未対応クラス・入力不正は UsageError、500 超は拒否)。"""
    if class_name in UNSUPPORTED_DETECTOR_CLASSES:
        raise typer.BadParameter(UNSUPPORTED_DETECTOR_CLASSES[class_name])
    image_ids, _is_file = resolve_image_ids_input(image_ids_csv, image_ids_file)
    unique_ids = list(dict.fromkeys(image_ids))
    if len(unique_ids) > MAX_IMAGE_IDS:
        raise ResultSetTooLargeError(len(unique_ids), MAX_IMAGE_IDS)
    return unique_ids


def _validate_positive_iou(value: float) -> float:
    """IoU の排他的な下限を検証し、NaN も入力エラーにする。"""
    if not 0.0 < value <= 1.0:
        raise typer.BadParameter("IoU must be greater than 0 and at most 1.")
    return value


@app.command("crop-detect")
def crop_detect(
    project: str = typer.Option(..., "--project", "-p", help=PROJECT_OPTION_HELP),
    class_name: CropDetectClass = typer.Option(
        ...,
        "--class",
        help=_crop_detect_class_help(),
    ),
    image_ids_csv: str | None = typer.Option(
        None, "--image-ids", help="Comma-separated parent image IDs, max 500 (or use --image-ids-file)."
    ),
    image_ids_file: str | None = typer.Option(
        None, "--image-ids-file", help="Path to a newline/comma-separated parent image ID list (max 500)."
    ),
    min_score: float | None = typer.Option(
        None,
        "--min-score",
        min=0.0,
        max=1.0,
        help="Minimum detection score to crop. Omit to use the detector default for --class.",
    ),
    padding: float = typer.Option(
        DEFAULT_PADDING,
        "--padding",
        min=0.0,
        max=1.0,
        help="Margin added on each side as a ratio of the box width/height; clamped to the image.",
    ),
    nms_iou: float = typer.Option(
        DEFAULT_NMS_IOU,
        "--nms-iou",
        min=0.0,
        max=1.0,
        callback=_validate_positive_iou,
        help="IoU threshold for non-maximum suppression within one image.",
    ),
    min_long_edge: int = typer.Option(
        DEFAULT_MIN_LONG_EDGE,
        "--min-long-edge",
        min=1,
        help="Skip crops whose long edge (after padding) is smaller than this (px).",
    ),
    existing_iou: float = typer.Option(
        DEFAULT_EXISTING_IOU,
        "--existing-iou",
        min=0.0,
        max=1.0,
        callback=_validate_positive_iou,
        help="Skip a detection whose IoU with an existing crop of the same parent is at least this.",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Detect and report would_create without writing."
    ),
) -> None:
    """Detect persons, faces or heads and create crop images from the boxes.

    親画像を EXIF 適用後の表示向きで開き、image-annotator-lib の検出器で矩形を求めて
    ``images crop-batch`` と同じ一括処理でクロップ画像を作成します (ADR 0110)。
    ``crop_relations.origin`` には検出器名を保存し、score は出力にだけ載せます。
    検出 0 件・閾値未満・小さすぎる矩形・既存クロップとの重複は理由コード付きの skipped。
    初回は Hugging Face Hub から検出モデルを取得します。部分成功は exit 3、全件失敗は exit 1。

    Example:
        lorairo-cli --json images crop-detect --project proj --class face --image-ids 1,2 --dry-run
    """
    with command_boundary(), ExitStack() as stack:
        if dry_run:
            _enter_dry_run_scope(stack)
        parent_ids = _resolve_crop_detect_targets(class_name, image_ids_csv, image_ids_file)
        spec = DETECTOR_CLASSES[class_name]
        settings = DetectionSettings(
            min_score=spec.default_min_score if min_score is None else min_score,
            padding=padding,
            nms_iou=nms_iou,
            min_long_edge=min_long_edge,
            existing_iou=existing_iou,
        )

        api_get_project(project)
        container = get_service_container()
        container.set_active_project(project)

        json_mode = is_json_mode()
        items: list[ImagesCropDetectItem] = []

        def report(item: ImagesCropDetectItem) -> None:
            items.append(item)
            if json_mode:
                emit_item(item)
            else:
                _print_crop_batch_item(item)

        detector = LibObjectDetector()
        stack.callback(detector.release)
        provider = DetectorCropRectProvider(
            spec, settings, db_manager=container.db_manager, detector=detector
        )
        run_crop_batch(
            provider,
            parent_ids,
            db_manager=container.db_manager,
            fsm=container.file_system_manager,
            dry_run=dry_run,
            on_outcome=lambda outcome: report(_crop_batch_item_from_outcome(outcome, ImagesCropDetectItem)),
        )

        status = _report_crop_batch_summary(
            items, project=project, dry_run=dry_run, json_mode=json_mode, unit="result"
        )
        if status != "success":
            raise typer.Exit(result_exit_code(status))


CANONICAL_MANUAL_RATINGS: tuple[str, ...] = ("PG", "PG-13", "R", "X", "XXX")
BULK_RATE_CHUNK_SIZE = 500


class ImagesRateInput(BaseModel):
    """Implemented options surface accepted by ``images rate`` (Issue #1504)."""

    project: str
    rating: str = Field(
        description="Manual rating value: PG, PG-13, R, X, XXX, or none to clear (case-insensitive)."
    )
    image_ids: str | None = Field(
        default=None,
        description="Comma-separated image IDs, max 500 (or use image_ids_file).",
    )
    image_ids_file: str | None = Field(
        default=None,
        description=(
            "Path to a newline/comma-separated image ID list for bulk operations "
            "(chunked in 500s, max 100,000; mutually exclusive with image_ids)."
        ),
    )
    apply: bool = Field(default=False, description="Write to DB. Default is dry-run.")

    model_config = ConfigDict(title="ImagesRateInput")


class ImagesRateItem(BaseModel):
    """JSONL item payload emitted per image or chunk by ``images rate --json`` (Issue #1504)."""

    kind: Literal["item"] = "item"
    image_id: int | None = None
    chunk_images: int | None = None
    processed: int | None = None
    rating: str | None = None
    updated_count: int | None = None
    unchanged_count: int | None = None
    cleared_count: int | None = None
    status: Literal["dry_run", "updated", "cleared", "unchanged", "changed", "failed"]
    error: str | None = None

    model_config = ConfigDict(title="ImagesRateItem")


class ImagesRateResult(BaseModel):
    """JSONL terminal result payload emitted by ``images rate --json`` (Issue #1504)."""

    kind: Literal["result"] = "result"
    ok: bool = True
    status: Literal["success", "partial_success", "failed"] = "success"
    message: str
    project: str
    rating: str | None = None
    dry_run: bool
    target_count: int
    target_images: int
    updated_count: int
    unchanged_count: int
    cleared_count: int = 0
    failed_chunks: int = 0

    model_config = ConfigDict(title="ImagesRateResult")


def _normalize_manual_rating_arg(rating: str) -> str | None:
    """Validate and canonicalize ``--rating`` CLI input (Issue #1504)."""
    cleaned = rating.strip().upper()
    if cleaned == "NONE":
        return None
    if cleaned in CANONICAL_MANUAL_RATINGS:
        return cleaned
    raise typer.BadParameter(
        f"Invalid --rating value: {rating!r}. Must be one of: PG, PG-13, R, X, XXX, or none."
    )


def _iter_rate_chunks(image_ids: list[int]) -> list[list[int]]:
    """Split ``image_ids`` into ``BULK_RATE_CHUNK_SIZE`` chunks."""
    return [image_ids[i : i + BULK_RATE_CHUNK_SIZE] for i in range(0, len(image_ids), BULK_RATE_CHUNK_SIZE)]


def _unpack_manual_rating_batch_result(
    batch_res: object,
    chunk_size: int,
    canonical_rating: str | None,
) -> tuple[int, int, int, dict[int, str]]:
    """Extract counts and per-image statuses from ``update_manual_rating_batch`` return value."""
    if isinstance(batch_res, tuple):
        chunk_updated = int(batch_res[1])
        chunk_unchanged = max(0, chunk_size - chunk_updated)
        chunk_cleared = chunk_updated if canonical_rating is None else 0
        return chunk_updated, chunk_unchanged, chunk_cleared, {}
    if isinstance(batch_res, dict):
        chunk_updated = int(batch_res.get("updated_count", chunk_size))
        chunk_unchanged = int(batch_res.get("unchanged_count", 0))
        chunk_cleared = int(
            batch_res.get("cleared_count", chunk_updated if canonical_rating is None else 0)
        )
        return chunk_updated, chunk_unchanged, chunk_cleared, dict(batch_res.get("per_image_status") or {})
    chunk_updated = int(getattr(batch_res, "updated_count", chunk_size))
    chunk_unchanged = int(getattr(batch_res, "unchanged_count", 0))
    chunk_cleared = int(getattr(batch_res, "cleared_count", 0))
    per_image = dict(getattr(batch_res, "per_image_status", {}) or {})
    return chunk_updated, chunk_unchanged, chunk_cleared, per_image


def _emit_rate_chunk_success(
    chunk: list[int],
    *,
    is_file: bool,
    dry_run: bool,
    canonical_rating: str | None,
    processed: int,
    total_target: int,
    chunk_updated: int,
    chunk_unchanged: int,
    chunk_cleared: int,
    per_image: dict[int, str],
) -> None:
    """Emit JSONL item(s) or human progress for one completed chunk of ``images rate``."""
    default_status = "cleared" if canonical_rating is None else "updated"
    if is_json_mode():
        if is_file:
            emit_item(
                {
                    "chunk_images": len(chunk),
                    "processed": processed,
                    "rating": canonical_rating,
                    "updated_count": chunk_updated,
                    "unchanged_count": chunk_unchanged,
                    "cleared_count": chunk_cleared,
                    "status": "dry_run" if dry_run else default_status,
                }
            )
            return
        for img_id in chunk:
            item_status = "dry_run" if dry_run else per_image.get(img_id, default_status)
            emit_item(
                {
                    "image_id": img_id,
                    "rating": canonical_rating,
                    "status": item_status,
                }
            )
    elif is_file:
        action_label = "解除" if canonical_rating is None else f"設定({canonical_rating})"
        console.print(
            f"[{processed}/{total_target}] {action_label}: 更新={chunk_updated}, 変更なし={chunk_unchanged}"
        )


def _emit_rate_chunk_failure(
    chunk_len: int,
    processed: int,
    canonical_rating: str | None,
    exc: Exception,
) -> None:
    """Emit JSONL item or stderr diagnostic when a bulk rate chunk fails."""
    if is_json_mode():
        emit_item(
            {
                "chunk_images": chunk_len,
                "processed": processed,
                "rating": canonical_rating,
                "status": "failed",
                "error": str(exc),
            }
        )
    else:
        err_console.print(f"[red]Chunk failed ({chunk_len} images): {exc}[/red]")


def _execute_rate_chunks(
    annotation_repo: AnnotationRepository,
    chunks: list[list[int]],
    canonical_rating: str | None,
    *,
    dry_run: bool,
    is_file: bool,
    total_target: int,
) -> tuple[int, int, int, int]:
    """Run ``update_manual_rating_batch`` across chunks and return aggregated counts."""
    total_updated = 0
    total_unchanged = 0
    total_cleared = 0
    succeeded_chunks = 0
    failed_chunks = 0
    processed = 0
    first_error: Exception | None = None

    for chunk in chunks:
        try:
            batch_res = annotation_repo.update_manual_rating_batch(
                chunk,
                canonical_rating,
                dry_run=dry_run,
            )
        except Exception as exc:
            if first_error is None:
                first_error = exc
            failed_chunks += 1
            processed += len(chunk)
            if succeeded_chunks == 0 and len(chunks) == 1:
                raise
            _emit_rate_chunk_failure(len(chunk), processed, canonical_rating, exc)
            continue

        succeeded_chunks += 1
        processed += len(chunk)
        chunk_updated, chunk_unchanged, chunk_cleared, per_image = _unpack_manual_rating_batch_result(
            batch_res, len(chunk), canonical_rating
        )
        total_updated += chunk_updated
        total_unchanged += chunk_unchanged
        total_cleared += chunk_cleared
        _emit_rate_chunk_success(
            chunk,
            is_file=is_file,
            dry_run=dry_run,
            canonical_rating=canonical_rating,
            processed=processed,
            total_target=total_target,
            chunk_updated=chunk_updated,
            chunk_unchanged=chunk_unchanged,
            chunk_cleared=chunk_cleared,
            per_image=per_image,
        )

    if succeeded_chunks == 0 and first_error is not None:
        raise first_error
    return total_updated, total_unchanged, total_cleared, failed_chunks


@app.command("rate")
def rate(
    project: str = typer.Option(..., "--project", "-p", help=PROJECT_OPTION_HELP),
    rating: str = typer.Option(
        ...,
        "--rating",
        "-r",
        help="Manual rating value: PG, PG-13, R, X, XXX, or none to clear (case-insensitive).",
    ),
    image_ids_csv: str | None = typer.Option(
        None,
        "--image-ids",
        help="Comma-separated image IDs, max 500 (or use --image-ids-file).",
    ),
    image_ids_file: str | None = typer.Option(
        None,
        "--image-ids-file",
        help="Path to a newline/comma-separated image ID list (bulk; chunked in 500s, max 100,000).",
    ),
    apply: bool = typer.Option(False, "--apply", help="Write to DB (default: dry-run)."),
) -> None:
    """Set or clear manual rating (MANUAL_EDIT) for images in bulk (Issue #1504).

    指定した image_ids の手動レーティング (MANUAL_EDIT) を設定または解除します。
    AI モデルが付与した rating 行は上書き・削除しません (ADR 0015)。
    デフォルトは dry-run です。--apply を付けると DB に書き込みます。

    Example:
        lorairo-cli images rate --project proj --rating PG --image-ids 1,2,3 --apply
        lorairo-cli images rate --project proj --rating none --image-ids 1,2,3 --apply
        lorairo-cli images rate --project proj --rating R --image-ids-file ids.txt --apply
    """
    with command_boundary():
        canonical_rating = _normalize_manual_rating_arg(rating)
        image_ids, is_file = resolve_image_ids_input(image_ids_csv, image_ids_file)

        api_get_project(project)
        container = get_service_container()
        container.set_active_project(project)

        chunks = _iter_rate_chunks(image_ids)
        for chunk in chunks:
            validate_image_ids_exist(container, chunk)

        dry_run = not apply
        total_updated, total_unchanged, total_cleared, failed_chunks = _execute_rate_chunks(
            container.db_manager.annotation_repo,
            chunks,
            canonical_rating,
            dry_run=dry_run,
            is_file=is_file,
            total_target=len(image_ids),
        )

        outcome_status: Literal["success", "partial_success", "failed"] = (
            "partial_success" if failed_chunks > 0 else "success"
        )
        outcome_ok = outcome_status == "success"
        rating_display = canonical_rating if canonical_rating is not None else "none"
        prefix = "[dry-run] " if dry_run else ""
        summary_msg = (
            f"{prefix}Manual rating ({rating_display}) for {len(image_ids)} image(s): "
            f"updated={total_updated}, unchanged={total_unchanged}"
        )

        if is_json_mode():
            emit_result(
                summary_msg,
                ok=outcome_ok,
                status=outcome_status,
                project=project,
                rating=canonical_rating,
                dry_run=dry_run,
                target_count=len(image_ids),
                target_images=len(image_ids),
                updated_count=total_updated,
                unchanged_count=total_unchanged,
                cleared_count=total_cleared,
                failed_chunks=failed_chunks,
            )
        else:
            console.print(f"{prefix}{OK} {summary_msg}")

        if outcome_status != "success":
            raise typer.Exit(result_exit_code(outcome_status))


# Registration stays in this module; offline processing lives in its own command module.

app.command("process")(process_images_command)
app.command("duplicates")(report_duplicates_command)
# プロジェクト横断の検索・コピー・由来 (Issue #1661) は専用モジュールに置く
app.command("search-projects")(search_projects_command)
app.command("copy")(copy_images_command)
app.command("origins")(show_image_origins_command)

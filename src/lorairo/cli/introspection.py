"""CLI command introspection registry and emitters (ADR 0059).

The wire format intentionally reuses ADR 0057 ``item`` / ``result`` rows.
Payload ``type`` differentiates tools, compact models, and JSON Schema rows.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from lorairo.cli._emit import emit_item, emit_result
from lorairo.cli.commands.images import (
    ImagesCropBatchItem,
    ImagesCropBatchResult,
    ImagesCropDetectItem,
    ImagesCropItem,
    ImagesCropResult,
    ImageSearchQuery,
    ImagesRateInput,
    ImagesRateItem,
    ImagesRateResult,
)
from lorairo.domain.crop_request import DEFAULT_CROP_ORIGIN
from lorairo.public_api.types import ProjectCreateRequest, RegistrationItem
from lorairo.services.crop_detect_provider import (
    BELOW_SCORE_REPORT_RATIO,
    DEFAULT_EXISTING_IOU,
    DEFAULT_MIN_LONG_EDGE,
    DEFAULT_NMS_IOU,
    DEFAULT_PADDING,
    DETECTOR_CLASSES,
)

SideEffect = Literal["db_read", "db_write", "file_read", "file_write", "network"]
SchemaMode = Literal["compact", "json_schema"]

# --image-ids-file (bulk) 入力の共通説明 (tags add/remove/restore/replace + export create、Issue #1216)。
_IMAGE_IDS_FILE_DESC = (
    "Path to a newline/comma-separated image ID list for bulk operations "
    "(chunked internally, max 100,000; mutually exclusive with image_ids, Issue #1216). "
    "For tags commands, bulk mode emits TagsBulkProgressItem chunk-progress rows "
    "instead of per-image TagsEditItem."
)


class CliErrorResponse(BaseModel):
    """Public JSONL error contract emitted by the CLI boundary."""

    kind: Literal["error"] = "error"
    ok: Literal[False] = False
    code: str
    message: str
    retryable: bool
    user_action_required: bool
    hint: str | None = None
    details: dict[str, Any] | None = None

    model_config = ConfigDict(title="CliErrorResponse")


class ImagesListItem(BaseModel):
    """JSONL item payload emitted by ``images list --json --fetch``.

    Rows are only emitted when ``--fetch`` is set. The default count-first path
    (#655 bounded pagination) emits no items, only an ``ImagesListResult`` row.
    """

    image_id: int | None = None
    file_path: str | None = None

    model_config = ConfigDict(title="ImagesListItem")


class ImagesListResult(BaseModel):
    """JSONL result payload emitted by ``images list --json``.

    ``count`` / ``total`` の語義は両モードで一貫する (#664): ``count`` は **この応答で
    出力した item 行数**、``total`` は **総ヒット数**。count-first 既定は item を
    出さないため ``count=0`` + ``total=N``。``--fetch`` は ``count=len(page)`` +
    ``total=N`` + ページングメタ (``limit`` / ``offset`` / ``has_more``)。
    """

    kind: Literal["result"] = "result"
    ok: Literal[True] = True
    message: str
    count: int = Field(description="Number of item rows emitted in this response (0 in count-first mode).")
    total: int | None = Field(default=None, description="Total number of matching images.")
    limit: int | None = None
    offset: int | None = None
    has_more: bool | None = None
    emit_ids: bool | None = None
    truncated: bool | None = None

    model_config = ConfigDict(title="ImagesListResult")


class ModelsListItem(BaseModel):
    """JSONL item payload emitted by ``models list --json``."""

    provider: str
    route: str
    litellm_id: str
    type: Literal["webapi", "local"]
    category: str
    available: bool
    deprecated: bool

    model_config = ConfigDict(title="ModelsListItem")


class ProjectListItem(BaseModel):
    """JSONL item payload emitted by ``project list --json``."""

    name: str
    created: str
    path: str

    model_config = ConfigDict(title="ProjectListItem")


class ProjectCreateResult(BaseModel):
    """JSONL result payload emitted by ``project create --json``."""

    kind: Literal["result"] = "result"
    ok: Literal[True] = True
    message: str
    name: str
    path: str

    model_config = ConfigDict(title="ProjectCreateResult")


class ProjectDeleteResult(BaseModel):
    """JSONL result payload emitted by ``project delete --json``.

    JSON mode は ``--force`` 必須 (Issue #659) のため対話キャンセル経路を持たず、
    成功時は常に ``name`` を伴う result 行を 1 つだけ emit する。
    """

    kind: Literal["result"] = "result"
    ok: Literal[True] = True
    message: str
    name: str | None = None

    model_config = ConfigDict(title="ProjectDeleteResult")


class VersionResult(BaseModel):
    """JSONL result payload emitted by ``version --json`` (Issue #662)."""

    kind: Literal["result"] = "result"
    ok: Literal[True] = True
    message: str
    name: str
    version: str
    description: str

    model_config = ConfigDict(title="VersionResult")


class StatusResult(BaseModel):
    """JSONL result payload emitted by ``status --json`` (Issue #662).

    CLI 経路は ``api_keys``、GUI 経路は ``initialized_services`` を伴う
    (実行環境によりどちらか一方のみが存在する)。
    """

    kind: Literal["result"] = "result"
    ok: Literal[True] = True
    message: str
    environment: str
    phase: str
    config_found: bool
    workspace: str | None = None
    config_path: str | None = None
    user_config_path: str | None = None
    project_config_path: str | None = None
    user_config_found: bool | None = None
    project_config_found: bool | None = None
    projects_base_dir: str | None = None
    tag_database_dir: str | None = None
    api_keys: dict[str, bool] | None = None
    initialized_services: dict[str, bool] | None = None

    model_config = ConfigDict(title="StatusResult")


class ImagesRegisterItem(RegistrationItem):
    """One authoritative DB registration outcome; selected IDs are unique."""

    kind: Literal["item"] = "item"


class ImagesProcessInput(BaseModel):
    """Offline generation command options."""

    project: str
    image_ids: str | None = None
    image_ids_file: str | None = None
    resolution: int = Field(default=512, ge=32, le=8192, multiple_of=32)
    rebuild: bool = False


class ImagesProcessItem(BaseModel):
    """Per-original-ID processing result."""

    kind: Literal["item"] = "item"
    image_id: int
    status: Literal["success", "skipped", "failed"]
    resolution: int
    output_path: str | None = None
    processed_image_id: int | None = None
    reason: str | None = None


class ImagesProcessResult(BaseModel):
    """Terminal processing counts; normal existing-output skips are successful."""

    kind: Literal["result"] = "result"
    ok: bool
    status: Literal["success", "partial_success", "failed"]
    message: str
    project: str
    resolution: int
    total: int
    processed: int
    skipped: int
    failed: int
    processed_ids: list[int]
    skipped_ids: list[int]
    failed_ids: list[int]


class ImagesRegisterResult(BaseModel):
    """JSONL result payload emitted by ``images register --json``."""

    kind: Literal["result"] = "result"
    ok: bool = True
    message: str
    status: Literal["success", "partial_success", "failed"] = "success"
    variant: int = 0
    project: str | None = None
    target_count: int = 0
    interrupted: bool = False
    unprocessed: int = 0
    total: int
    registered: int
    skipped: int
    errors: int
    error_details: list[str] = Field(
        default_factory=list,
        max_length=100,
        description="At most 100 sampled errors; full errors remain in item rows.",
    )
    error_details_truncated: bool = False

    model_config = ConfigDict(title="ImagesRegisterResult")


class ImagesUpdateResult(BaseModel):
    """JSONL result payload emitted by ``images update --json``.

    A project with no images returns a success row containing only ``count=0``
    (no-target path); a normal update populates the remaining fields instead.
    """

    kind: Literal["result"] = "result"
    ok: Literal[True] = True
    message: str
    project: str | None = None
    target_images: int | None = None
    tags: list[str] | None = None
    added: int | None = None
    failed_tags: list[str] | None = None
    count: int | None = None

    model_config = ConfigDict(title="ImagesUpdateResult")


class ImagesAnalyzeMetadataInputSchema(BaseModel):
    """Implemented options surface accepted by ``images analyze-metadata`` (ADR 0106)."""

    project: str
    image_ids: str | None = Field(
        default=None,
        description=(
            "Comma-separated image IDs, max 500. Positional form also works. "
            "Omit to process images without an analysis result."
        ),
    )
    force: bool = Field(default=False, description="Replace existing results of the given image IDs.")
    limit: int = Field(default=500, ge=1, le=500, description="Max unanalyzed images when IDs are omitted.")
    after_id: int = Field(
        default=0,
        ge=0,
        description="Only unanalyzed images with a larger ID (pass next_after_id to continue).",
    )

    model_config = ConfigDict(title="ImagesAnalyzeMetadataInput")


class ImagesAnalyzeMetadataItem(BaseModel):
    """JSONL item payload emitted per image by ``images analyze-metadata --json``."""

    image_id: int
    action: Literal["analyzed", "skipped_analyzed", "not_found", "file_missing", "save_failed"]
    status: Literal["parsed", "partial", "unsupported", "no_metadata", "failed"] | None = None
    tool: str | None = None

    model_config = ConfigDict(title="ImagesAnalyzeMetadataItem")


class ImagesAnalyzeMetadataResult(BaseModel):
    """JSONL result payload emitted by ``images analyze-metadata --json``."""

    kind: Literal["result"] = "result"
    ok: bool
    message: str
    target_images: int
    analyzed: int
    skipped_analyzed: int
    file_missing: int
    save_failed: int
    remaining_unanalyzed: int
    next_after_id: int | None = Field(
        default=None,
        description="Largest processed image ID; pass to --after-id to continue. Null if none.",
    )

    model_config = ConfigDict(title="ImagesAnalyzeMetadataResult")


class ImagesTagAiGeneratedInputSchema(BaseModel):
    """Implemented options surface accepted by ``images tag-ai-generated`` (ADR 0107)."""

    project: str
    image_ids: str | None = Field(
        default=None,
        description=(
            "Comma-separated image IDs, max 500. Positional form also works. "
            "Omit to target all images in the project."
        ),
    )
    revoke: bool = Field(
        default=False,
        description="Delete ai generated tag rows added by GENERATION_METADATA instead of adding.",
    )
    dry_run: bool = Field(
        default=False,
        description="Count tags that would be added or revoked without writing.",
    )

    model_config = ConfigDict(title="ImagesTagAiGeneratedInput")


class ImagesTagAiGeneratedResult(BaseModel):
    """JSONL result payload emitted by ``images tag-ai-generated --json``."""

    kind: Literal["result"] = "result"
    ok: Literal[True] = True
    message: str
    dry_run: bool
    revoked: bool
    target_images: int
    evidence_images: int
    tags_added: int
    tags_skipped: int
    tags_revoked: int

    model_config = ConfigDict(title="ImagesTagAiGeneratedResult")


class ImagesShowInputSchema(BaseModel):
    """Implemented options surface accepted by ``images show``."""

    project: str
    image_ids: str = Field(
        description="Comma-separated image IDs, max 500. Positional form `images show 42 57` also works."
    )
    include_rejected: bool = False

    model_config = ConfigDict(title="ImagesShowInput")


class ImagesShowItem(BaseModel):
    """JSONL item payload emitted per image by ``images show --json``."""

    image_id: int
    phash: str | None = Field(
        default=None,
        description="Perceptual hash (16-char hex) for cross-checking error logs and duplicates (Issue #1506).",
    )
    stored_image_path: str | None = Field(
        default=None,
        description="Project-relative stored image path (Issue #1506).",
    )
    metadata: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Image file metadata for cross-checking annotations against the actual file "
            "(Issue #1215): stored_image_path / original_image_path / width / height / "
            "format / filename / extension / phash / uuid. Null when the metadata row "
            "is unavailable."
        ),
    )
    tags: list[dict[str, Any]]
    captions: list[dict[str, Any]]
    scores: list[dict[str, Any]]
    score_labels: list[dict[str, Any]]
    ratings: list[dict[str, Any]]
    quality_summary: dict[str, Any]

    model_config = ConfigDict(title="ImagesShowItem")


class ImagesShowResult(BaseModel):
    """JSONL result payload emitted by ``images show --json``."""

    kind: Literal["result"] = "result"
    ok: Literal[True] = True
    message: str
    target_images: int

    model_config = ConfigDict(title="ImagesShowResult")


class ExportCreateInputSchema(BaseModel):
    """Implemented options surface accepted by ``export create``.

    export create takes one of --image-ids / --image-ids-file (mutually exclusive).
    Use ``images search`` to resolve IDs, then pass them here.
    """

    project: str
    image_ids: str | None = Field(
        default=None, description="Comma-separated image IDs to export, e.g. '1,2,3' (max 500)."
    )
    image_ids_file: str | None = Field(default=None, description=_IMAGE_IDS_FILE_DESC)
    output: str
    resolution: int = 512
    tag_languages: list[str] | None = Field(
        default=None,
        description=(
            "Tag languages to export. Omit or use ['canonical'] for existing tag output; "
            "multiple values create language-specific dataset directories."
        ),
    )
    quality_tag_model: str | None = Field(
        default=None,
        description=(
            "Scorer model name (models.name) whose score_label is prepended to TXT tags "
            "(before triggers). Ignored by --dry-run preview and metadata.json."
        ),
    )

    model_config = ConfigDict(title="ExportCreateInput")


class ExportCreateResult(BaseModel):
    """JSONL result payload emitted by ``export create --json``."""

    kind: Literal["result"] = "result"
    ok: bool = True
    status: Literal["success", "partial_success", "failed"]
    requested: int
    exported: int
    skipped: int
    failed: int
    exported_ids: list[int]
    failed_ids: list[int]
    error_details: list[dict[str, Any]]
    message: str
    output_path: str | None = None
    total_images: int | None = None
    resolution: int | None = None
    tag_languages: list[str] | None = None
    quality_tag_model: str | None = None
    quality_tag_missing_ids: list[int] | None = None
    count: int | None = None

    model_config = ConfigDict(title="ExportCreateResult")


class ExportPreviewDestination(BaseModel):
    language: str
    image_path: str
    tags_path: str
    caption_path: str | None
    metadata_path: str


class ExportPreviewItem(BaseModel):
    kind: Literal["item"] = "item"
    image_id: int
    source_path: str
    destinations: list[ExportPreviewDestination]


class ExportPreviewResult(BaseModel):
    kind: Literal["result"] = "result"
    ok: bool
    message: str
    status: Literal["success", "partial_success", "failed"]
    dry_run: Literal[True]
    requested: int
    would_export: int
    skipped: int
    failed: int
    ready_ids: list[int]
    failed_ids: list[int]
    metadata_files: list[str]
    error_details: list[dict[str, Any]]
    output_path: str
    total_images: int
    resolution: int
    tag_languages: list[str]


class DuplicateMember(BaseModel):
    image_id: int
    stored_image_path: str
    original_image_path: str
    phash: str


class DuplicateClusterItem(BaseModel):
    kind: Literal["item"] = "item"
    cluster_id: int
    member_count: int
    members: list[DuplicateMember]
    members_truncated: bool


class DuplicateReportResult(BaseModel):
    kind: Literal["result"] = "result"
    ok: Literal[True] = True
    message: str
    project: str
    read_only: Literal[True]
    status: Literal["success"]
    candidate_only: Literal[True]
    total_images: int
    valid_phash_images: int
    missing_phash_images: int
    invalid_phash_images: int
    unique_phashes: int
    cluster_count: int
    clustered_images: int
    unclustered_images: int
    returned_clusters: int
    clusters_truncated: bool
    max_distance: int
    hash_bits: Literal[64]
    distance_metric: Literal["hamming"]
    clustering: Literal["connected_components"]
    compared_hash_pairs: int
    limit: int
    max_images: Literal[10000]
    max_pair_comparisons: Literal[49995000]


class DuplicateRepresentativeItem(BaseModel):
    """`--representatives` の 1 行。画素数最大 (同点は最小 image_id) の代表。参考表示のみ。"""

    kind: Literal["item"] = "item"
    image_id: int
    cluster_id: int
    member_count: int
    width: int | None
    height: int | None
    pixel_count: int | None


class DuplicateRepresentativeResult(BaseModel):
    """`--representatives` の終端行。代表は全クラスタ分を出力し、--limit は適用しない。

    クラスタ報告の出力上限に関する値 (limit / returned_clusters / clusters_truncated) は
    代表の件数と無関係なので持たない。
    """

    kind: Literal["result"] = "result"
    ok: Literal[True] = True
    message: str
    project: str
    read_only: Literal[True]
    status: Literal["success"]
    candidate_only: Literal[True]
    total_images: int
    valid_phash_images: int
    missing_phash_images: int
    invalid_phash_images: int
    unique_phashes: int
    cluster_count: int
    clustered_images: int
    unclustered_images: int
    max_distance: int
    hash_bits: Literal[64]
    distance_metric: Literal["hamming"]
    clustering: Literal["connected_components"]
    compared_hash_pairs: int
    max_images: Literal[10000]
    max_pair_comparisons: Literal[49995000]
    representatives_only: Literal[True]
    representative_count: int
    review_max_images: int
    exceeds_review_max_images: bool
    reference_only: Literal[True]


class MaintenanceCheckItem(BaseModel):
    kind: Literal["item"] = "item"
    check: Literal[
        "batch_unknown_status",
        "batch_import_marker_mismatch",
        "batch_active_past_expiry",
        "batch_unlinked_items",
        "image_file_missing",
        "processed_file_missing",
        "provider_status_mismatch",
        "provider_job_missing",
        "provider_counts_mismatch",
    ]
    scope: Literal["batch", "files", "provider"]
    id_type: Literal["job_id", "image_id"]
    count: int
    ids: list[int]
    ids_truncated: bool
    description: str


class MaintenanceCheckResult(BaseModel):
    kind: Literal["result"] = "result"
    ok: bool = True
    message: str
    project: str
    read_only: Literal[True]
    status: Literal["success", "partial_success"] = "success"
    scopes: list[Literal["batch", "files", "provider"]]
    limit: int
    checked_batch_jobs: int | None
    checked_images: int | None
    checked_processed_images: int | None
    provider_queried: bool
    repaired: Literal[False]
    checks_run: int
    issue_count: int
    issues_found: bool
    failing_checks: list[str]


class TagHealthFrequencyItem(BaseModel):
    kind: Literal["item"] = "item"
    section: Literal["frequency"]
    tag: str
    image_count: int


class TagHealthVariantItem(BaseModel):
    kind: Literal["item"] = "item"
    section: Literal["variant"]
    tag: str
    candidate: str
    reason: Literal["normalization", "spelling"]
    similarity: float | None


class TagHealthMissingItem(BaseModel):
    kind: Literal["item"] = "item"
    section: Literal["missing_expected"]
    expected_tag: str
    normalized_tag: str
    missing_count: int
    image_ids: list[int]
    image_ids_truncated: bool


class TagHealthResult(BaseModel):
    kind: Literal["result"] = "result"
    ok: bool = True
    message: str
    project: str
    read_only: Literal[True]
    total_images: int
    tagged_images: int
    untagged_images: int
    unique_tags: int
    expected_tag_count: int
    frequency_count: int
    variant_count: int
    missing_expected_count: int
    frequencies_truncated: bool
    variants_truncated: bool
    missing_expected_truncated: bool
    spelling_vocabulary_limit: int
    spelling_max_tag_length: int
    spelling_similarity_threshold: float
    spelling_candidates_truncated: bool
    limit: int


class TagsEditItem(BaseModel):
    """JSONL item payload emitted per image by ``tags add/remove/restore/replace --json``."""

    image_id: int
    action: Literal["add", "remove", "replace", "restore"]
    tags: list[str] | None = Field(
        default=None, description="Tags operated on (add/remove/restore commands)."
    )
    from_tag: str | None = Field(
        default=None,
        alias="from",
        description="Source tag (replace command only). Wire key is 'from'.",
    )
    to_tag: str | None = Field(
        default=None,
        alias="to",
        description="Destination tag (replace command only). Wire key is 'to'.",
    )
    status: str
    reason: str | None = None

    model_config = ConfigDict(title="TagsEditItem", populate_by_name=True)


class TagsBulkProgressItem(BaseModel):
    """JSONL item emitted per chunk by ``tags add/remove/restore/replace --image-ids-file --json``.

    ``--image-ids-file`` (bulk) 経路は per-image の ``TagsEditItem`` ではなく、チャンク
    単位の進捗行を出す (数千画像で per-image 行が過大になるため、Issue #1216)。
    フィールドはアクションにより異なる (add: ``added``/``would_add`` / remove:
    ``removed``/``would_remove`` / restore: ``restored``/``would_restore`` /
    replace: ``changed``/``skipped``)。
    """

    action: Literal["add", "remove", "replace", "restore"]
    chunk_images: int = Field(description="Number of image IDs processed in this chunk.")
    processed: int = Field(description="Cumulative image IDs processed so far.")
    status: Literal["dry_run", "changed"]
    added: int | None = None
    would_add: int | None = None
    removed: int | None = None
    would_remove: int | None = None
    restored: int | None = None
    would_restore: int | None = None
    changed: int | None = None
    skipped: int | None = None
    from_tag: str | None = Field(default=None, alias="from")
    to_tag: str | None = Field(default=None, alias="to")

    model_config = ConfigDict(title="TagsBulkProgressItem", populate_by_name=True)


class TagResolutionEntry(BaseModel):
    """Per-tag classification entry surfaced by ``tags add --json`` (Issue #1174)."""

    tag: str
    classification: Literal["exact", "alias_resolved", "typo_candidate", "ambiguous", "unregistered"]
    canonical_tag: str
    tag_id: int | None
    candidates: list[str]

    model_config = ConfigDict(title="TagResolutionEntry")


class TagsAddResult(BaseModel):
    """JSONL result payload emitted by ``tags add --json``."""

    kind: Literal["result"] = "result"
    ok: Literal[True] = True
    message: str
    target_images: int
    tags: list[str]
    added: int
    dry_run: bool
    tag_resolutions: list[TagResolutionEntry]
    skipped_invalid_tags: list[str]
    unresolved_tag_count: int | None
    would_add: int | None = Field(
        default=None,
        description=(
            "Estimated additions if --apply were run (dry-run only, Issue #1217). "
            "Accounts for existing-duplicate skips. Absent on apply runs."
        ),
    )

    model_config = ConfigDict(title="TagsAddResult")


class TagsRemoveResult(BaseModel):
    """JSONL result payload emitted by ``tags remove --json``."""

    kind: Literal["result"] = "result"
    ok: Literal[True] = True
    message: str
    target_images: int
    tags: list[str]
    removed: int
    dry_run: bool
    mode: Literal["soft_reject"] = Field(
        default="soft_reject",
        description=(
            "Removal mode (Issue #1217). soft_reject marks rejected_at and is reversible "
            "across all layers via tags restore."
        ),
    )
    would_remove: int | None = Field(
        default=None,
        description=(
            "Estimated soft-reject count if --apply were run (dry-run only, Issue #1217). "
            "Absent on apply runs."
        ),
    )

    model_config = ConfigDict(title="TagsRemoveResult")


class TagsRestoreResult(BaseModel):
    """JSONL result payload emitted by ``tags restore --json``."""

    kind: Literal["result"] = "result"
    ok: Literal[True] = True
    message: str
    target_images: int
    tags: list[str]
    restored: int
    dry_run: bool
    would_restore: int | None = Field(
        default=None,
        description=(
            "Estimated restore count if --apply were run (dry-run only, Issue #1764). Absent on apply runs."
        ),
    )

    model_config = ConfigDict(title="TagsRestoreResult")


class TagsReplaceResult(BaseModel):
    """JSONL result payload emitted by ``tags replace --json``."""

    kind: Literal["result"] = "result"
    ok: Literal[True] = True
    message: str
    target_images: int
    changed: int
    skipped: int
    errors: int
    dry_run: bool

    model_config = ConfigDict(title="TagsReplaceResult")


class TagsAddInputSchema(BaseModel):
    """Implemented options surface accepted by ``tags add``."""

    project: str
    image_ids: str | None = Field(default=None, description="Comma-separated image IDs, max 500.")
    image_ids_file: str | None = Field(default=None, description=_IMAGE_IDS_FILE_DESC)
    tags: str = Field(description="Comma-separated tags to add.")
    apply: bool = False

    model_config = ConfigDict(title="TagsAddInput")


class TagsRemoveInputSchema(BaseModel):
    """Implemented options surface accepted by ``tags remove``."""

    project: str
    image_ids: str | None = Field(default=None, description="Comma-separated image IDs, max 500.")
    image_ids_file: str | None = Field(default=None, description=_IMAGE_IDS_FILE_DESC)
    tags: str = Field(description="Comma-separated tags to remove.")
    apply: bool = False

    model_config = ConfigDict(title="TagsRemoveInput")


class TagsRestoreInputSchema(BaseModel):
    """Implemented options surface accepted by ``tags restore``."""

    project: str
    image_ids: str | None = Field(default=None, description="Comma-separated image IDs, max 500.")
    image_ids_file: str | None = Field(default=None, description=_IMAGE_IDS_FILE_DESC)
    tags: str = Field(description="Comma-separated tags to restore.")
    apply: bool = False

    model_config = ConfigDict(title="TagsRestoreInput")


class TagsReplaceInputSchema(BaseModel):
    """Implemented options surface accepted by ``tags replace``."""

    project: str
    image_ids: str | None = Field(default=None, description="Comma-separated image IDs, max 500.")
    image_ids_file: str | None = Field(default=None, description=_IMAGE_IDS_FILE_DESC)
    from_tag: str = Field(description="Tag to replace.")
    to_tag: str = Field(description="Replacement tag.")
    apply: bool = False

    model_config = ConfigDict(title="TagsReplaceInput")


class ModelsRefreshResult(BaseModel):
    """JSONL result payload emitted by ``models refresh --json``."""

    kind: Literal["result"] = "result"
    ok: Literal[True] = True
    message: str
    discovered: int
    summary: str

    model_config = ConfigDict(title="ModelsRefreshResult")


class BatchJobResult(BaseModel):
    """JSONL result payload for batch commands returning a job."""

    kind: Literal["result"] = "result"
    ok: bool = True
    message: str
    status: Literal["success", "partial_success", "failed"] | None = None
    project: str | None = None
    total: int | None = None
    submitted: int | None = None
    failed: int | None = None
    unsubmitted: int | None = None
    interrupted: bool = False
    job_ids: list[int] = Field(default_factory=list)
    job_id: int | None = None
    job: dict[str, Any] | None = None

    model_config = ConfigDict(title="BatchJobResult")


class BatchFetchResult(BaseModel):
    """JSONL result payload emitted by ``batch fetch --json``."""

    kind: Literal["result"] = "result"
    ok: Literal[True] = True
    message: str
    job_id: int
    provider_status: str | None = None
    items: int
    succeeded: int
    failed: int
    artifacts: list[dict[str, Any]]

    model_config = ConfigDict(title="BatchFetchResult")


class BatchImportResult(BaseModel):
    """JSONL result payload emitted by ``batch import --json``."""

    kind: Literal["result"] = "result"
    ok: bool = True
    message: str
    status: Literal["success", "partial_success", "failed"] = "success"
    incomplete: bool = False
    already_imported: int = 0
    non_importable: int = 0
    save_skipped: int = 0
    missing_custom_ids: list[str] = Field(default_factory=list)
    failed_custom_ids: list[str] = Field(default_factory=list)
    # #1337: failed_custom_ids を image_id (ADR 0062 dedupe fan-out 込み) へ変換した集合。
    failed_image_ids: list[int] = Field(default_factory=list)
    error_details: list[str] = Field(default_factory=list)
    hint: str | None = None
    ratings_saved: int | None = None
    rating_breakdown: dict[str, int] | None = None
    job_id: int | None = None
    imported: int
    skipped: int
    errors: int
    total: int
    job_imported: bool

    model_config = ConfigDict(title="BatchImportResult")


class ProviderBatchJob(BaseModel):
    """JSONL payload describing a persisted provider batch job (``_job_dict``).

    Emitted as an item row by ``batch list --json`` and embedded as the ``job``
    field of the ``batch status`` result. Timestamp fields are ISO-8601 strings
    (the CLI emitter serializes ``datetime`` via ``default=str``).
    """

    id: int
    provider: str
    provider_job_id: str | None = None
    status: str
    provider_status: str | None = None
    endpoint: str | None = None
    model_id: int | None = None
    request_count: int
    succeeded_count: int
    failed_count: int
    canceled_count: int
    expired_count: int
    submitted_at: str | None = None
    completed_at: str | None = None
    canceled_at: str | None = None
    expires_at: str | None = None
    imported_at: str | None = None

    model_config = ConfigDict(title="ProviderBatchJob")


class ProviderBatchItemRecord(BaseModel):
    """JSONL item payload for a provider batch item (``batch status --items --json``).

    ``--items`` を付けた ``batch status --json`` で、job 配下の per-image item ごとに
    1 行ずつ emit される。rating_preflight の重複 submit 確認・audit に使用できる。
    """

    id: int
    job_id: int
    custom_id: str
    image_id: int | None = None
    model_id: int | None = None
    task_type: str | None = None
    status: str
    error_type: str | None = None
    error_message: str | None = None

    model_config = ConfigDict(title="ProviderBatchItemRecord")


class BatchStatusResult(BaseModel):
    """JSONL result payload emitted by ``batch status --json``.

    ``--items`` が指定された場合、result 行の前に ``ProviderBatchItemRecord`` item 行が
    emit される。``items_count`` / ``items_limit`` / ``items_offset`` / ``items_has_more``
    はいずれも ``--items`` 指定時のみ非 null になる。
    """

    kind: Literal["result"] = "result"
    ok: Literal[True] = True
    message: str
    job: ProviderBatchJob | None = None
    items_count: int | None = Field(
        default=None,
        description="Number of item rows emitted (only when --items is set).",
    )
    items_limit: int | None = Field(default=None, description="Page size used for items query.")
    items_offset: int | None = Field(default=None, description="Rows skipped in items query.")
    items_has_more: bool | None = Field(
        default=None,
        description="True when len(items) >= limit, indicating further pages may exist.",
    )

    model_config = ConfigDict(title="BatchStatusResult")


class AnnotateRunInput(BaseModel):
    """Accepted inputs for DB annotation; legacy output paths are rejected (#1310)."""

    project: str
    model: list[str]
    output: None = Field(
        default=None,
        description="Unsupported/deprecated CLI option: any --output/-o value fails with INVALID_INPUT "
        "(exit 2) before annotation. Omit it and use export create for files.",
        deprecated=True,
    )
    limit: int | None = Field(default=None, ge=1)
    offset: int = Field(default=0, ge=0)
    image_id: list[int] = Field(default_factory=list)
    image_ids_file: str | None = Field(
        default=None,
        description="UTF-8 newline/comma IDs, max 100,000; exclusive with image_id. Sorted IDs after filter intersection, then offset/limit.",
    )
    batch_size: int = Field(default=10, ge=1)
    unrated: bool = False
    missing_model: str | None = None
    resolution: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Use processed images at this resolution (long side in pixels, e.g. 512) to satisfy "
            "the original-image guard; omitted requires processed registered records. "
            "Images without a matching processed image are skipped."
        ),
    )

    model_config = ConfigDict(title="AnnotateRunInput")


class AnnotateRunModelResult(BaseModel):
    """Per-model annotation entry inside an ``annotate run`` item row."""

    model: str
    tags: list[str]
    score: float | int | None = None
    error: str | None = None

    model_config = ConfigDict(title="AnnotateRunModelResult")


class AnnotateRunItem(BaseModel):
    """JSONL item payload emitted per annotated image by ``annotate run --json``."""

    type: Literal["annotation"] = "annotation"
    image_id: int | None = None
    phash: str
    file_path: str | None = None
    models: list[AnnotateRunModelResult]

    model_config = ConfigDict(title="AnnotateRunItem")


class AnnotateRunOutcome(BaseModel):
    kind: Literal["item"] = "item"
    type: Literal["annotation_outcome"] = "annotation_outcome"
    image_id: int
    status: Literal["completed", "failed", "skipped", "unexecuted", "pending", "in_flight"]
    reason: str | None = None
    saved: bool = False


class BatchSubmitInput(BaseModel):
    project: str
    model: str
    image_ids: str | None = Field(
        default=None, description="CSV IDs; exactly one of image_ids/image_ids_file is required."
    )
    image_ids_file: str | None = Field(
        default=None, description="UTF-8 newline/comma IDs, max 100,000; exclusive with image_ids."
    )
    provider: Literal["openai", "anthropic"] | None = None
    endpoint: str | None = None
    prompt_profile: str = "default"
    description: str | None = None
    task_type: Literal["annotation", "rating_preflight"] = "annotation"
    resolution: int | None = Field(
        default=None,
        description="Closest processed size; 0 selects smallest, omitted requires processed registered records.",
    )


class BatchSubmissionItem(BaseModel):
    kind: Literal["item"] = "item"
    type: Literal["batch_submission"] = "batch_submission"
    status: Literal["submitted", "failed", "unsubmitted"]
    image_ids: list[int]
    job_id: int | None = None
    reason: str | None = None


class AnnotateRunResult(BaseModel):
    """JSONL terminal result payload emitted by ``annotate run --json``."""

    kind: Literal["result"] = "result"
    ok: bool = True
    message: str
    status: Literal["success", "partial_success", "failed"] | None = None
    project: str | None = None
    total: int | None = None
    completed: int | None = None
    unexecuted: int | None = None
    interrupted: bool = False
    reason: str | None = None
    run_id: str | None = None
    resumed: bool | None = None
    state_path: str | None = None
    pending: int | None = None
    in_flight: int | None = None
    resolution_skipped: int = 0
    annotated: int
    skipped: int
    errors: int
    loaded: int
    results: int
    models: list[str]

    model_config = ConfigDict(title="AnnotateRunResult")


class AnnotateImportBatchResult(BaseModel):
    """JSONL result payload emitted by ``annotate import-batch --json``."""

    kind: Literal["result"] = "result"
    ok: bool = True
    message: str
    status: Literal["success", "partial_success", "failed"] = "success"
    unmatched_ids: list[str] = Field(default_factory=list)
    error_details: list[str] = Field(default_factory=list)
    total_records: int
    parsed_ok: int
    parse_errors: int
    matched: int
    unmatched: int
    saved: int
    save_errors: int
    model_name: str | None = None
    dry_run: bool

    model_config = ConfigDict(title="AnnotateImportBatchResult")


class ErrorsListInput(BaseModel):
    """Bounded error-record pagination, including the existing zero-row request."""

    project: str
    operation: str | None = None
    error_type: str | None = None
    message_contains: str | None = None
    all: bool = False
    limit: int = Field(default=50, ge=0, le=500, description="0 returns no records.")
    offset: int = Field(default=0, ge=0)


class ErrorRecordItem(BaseModel):
    """JSONL item payload emitted by ``errors list --json``."""

    kind: Literal["item"] = "item"
    id: int
    operation_type: str
    error_type: str
    error_message: str
    model_name: str | None = None
    resolved_at: str | None = None
    created_at: str | None = None

    model_config = ConfigDict(title="ErrorRecordItem")


class ErrorListResult(BaseModel):
    """JSONL result payload emitted by ``errors list --json``."""

    kind: Literal["result"] = "result"
    ok: Literal[True] = True
    message: str
    count: int

    model_config = ConfigDict(title="ErrorListResult")


class ErrorsResolveResult(BaseModel):
    """JSONL result payload emitted by ``errors resolve --json``."""

    kind: Literal["result"] = "result"
    ok: bool
    message: str
    status: Literal["success", "partial_success", "failed"] = "success"
    requested: int | None = None
    resolved: int
    dry_run: bool

    model_config = ConfigDict(title="ErrorsResolveResult")


@dataclass(frozen=True)
class FieldSpec:
    name: str
    type: str
    required: bool = False
    default: Any = None
    description: str = ""
    schema: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "name": self.name,
            "type": self.type,
            "required": self.required,
        }
        if (self.schema is not None and "default" in self.schema) or (
            self.schema is None and self.default is not None
        ):
            data["default"] = self.default
        if self.schema is not None:
            data["schema"] = self.schema
        if self.description:
            data["description"] = self.description
        return data


@dataclass(frozen=True)
class ModelSpec:
    name: str
    role: Literal["input", "output", "error"]
    fields: tuple[FieldSpec, ...] = ()
    description: str = ""
    schema_model: type[BaseModel] | None = None

    def compact_payload(self, command: str) -> dict[str, Any]:
        return {
            "type": "model",
            "command": command,
            "name": self.name,
            "role": self.role,
            "description": self.description,
            "fields": [field.to_dict() for field in self.resolved_fields()],
        }

    def resolved_fields(self) -> tuple[FieldSpec, ...]:
        """Derive compact required/default/type data from the same published schema."""
        from lorairo.cli.introspection_schema import compact_type

        if self.schema_model is None:
            raise ValueError(f"Missing schema model: {self.name}")
        schema = self.schema_model.model_json_schema()
        descriptions = {item.name: item.description for item in self.fields}
        required = set(schema.get("required", []))
        return tuple(
            FieldSpec(
                name=name,
                type=compact_type(prop),
                required=name in required,
                default=prop.get("default"),
                description=descriptions.get(name) or prop.get("description", ""),
                schema=prop,
            )
            for name, prop in schema.get("properties", {}).items()
        )

    def schema_payload(self, command: str) -> dict[str, Any] | None:
        if self.schema_model is None:
            return None
        return {
            "type": "schema",
            "command": command,
            "name": self.name,
            "role": self.role,
            "schema": self.schema_model.model_json_schema(),
        }


@dataclass(frozen=True)
class ToolSpec:
    name: str
    path: str
    summary: str
    read_only: bool
    side_effects: tuple[SideEffect, ...]
    inputs: tuple[ModelSpec, ...]
    outputs: tuple[ModelSpec, ...]
    errors: tuple[ModelSpec, ...] = field(default_factory=tuple)
    search_schema: type[BaseModel] | None = None

    def tool_payload(self) -> dict[str, Any]:
        return {
            "type": "tool",
            "name": self.name,
            "path": self.path,
            "summary": self.summary,
            "read_only": self.read_only,
            "side_effects": list(self.side_effects),
            "global_options": [field.to_dict() for field in get_global_options().resolved_fields()],
            "strict_read_only_supported": self.read_only,
            "conditional_side_effects": (
                ["model_config_create"]
                if self.path == "models list"
                else ["network_download", "tag_cache_create", "db_create", "directory_create"]
                if self.path == "tags translations show"
                else ["db_write", "schema_migration", "directory_create"]
                if self.path == "review run"
                else ["db_create", "schema_migration", "model_seed", "directory_create"]
                if "db_read" in self.side_effects
                and self.path not in {"models list", "project list", "review run"}
                else []
            ),
            "read_only_contract": "steady_state; use root --read-only to prohibit logical writes and implicit preparation",
        }


def _f(
    name: str,
    type_: str,
    *,
    required: bool = False,
    default: Any = None,
    description: str = "",
) -> FieldSpec:
    return FieldSpec(name=name, type=type_, required=required, default=default, description=description)


class ProjectPrepareInput(BaseModel):
    project: str
    tags: bool = False


class ProjectPrepareResult(BaseModel):
    kind: Literal["result"] = "result"
    ok: Literal[True] = True
    message: str
    project: str
    tags: bool


class GlobalOptionsSchema(BaseModel):
    read_only: bool = Field(
        default=False,
        description="Root --read-only: only read_only=true commands; existing compatible DBs via mode=ro, no implicit preparation. PRECONDITION_FAILED gives preparation guidance. SQLite WAL/SHM coordination may occur.",
    )
    workspace: str | None = Field(
        default=None,
        description="Root --workspace: anchor relative configured directories. Workspace/config/lorairo.toml is optional when --config is absent.",
    )
    config: str | None = Field(
        default=None,
        description="Root --config: existing TOML; anchors directories at its parent unless --workspace is specified. CLI paths resolve against CWD; absolute configured directories stay absolute. No flags retain legacy CWD behavior.",
    )


GLOBAL_OPTIONS = ModelSpec(
    name="GlobalOptions",
    role="input",
    fields=(
        _f(
            "workspace",
            "path?",
            description=GlobalOptionsSchema.model_fields["workspace"].description or "",
        ),
        _f("config", "path?", description=GlobalOptionsSchema.model_fields["config"].description or ""),
        _f(
            "read_only",
            "bool",
            default=False,
            description=GlobalOptionsSchema.model_fields["read_only"].description or "",
        ),
    ),
    description="Options precede the command name. See docs/cli-workspace-config.md for precedence.",
    schema_model=GlobalOptionsSchema,
)


ERROR_MODEL = ModelSpec(
    name="CliErrorResponse",
    role="error",
    description="Structured error payload emitted as kind=error by the CLI boundary.",
    fields=(
        _f("kind", "error", required=True),
        _f("ok", "false", required=True),
        _f("code", "str", required=True),
        _f("message", "str", required=True),
        _f("retryable", "bool", required=True),
        _f("user_action_required", "bool", required=True),
        _f("hint", "str?"),
        _f("details", "dict?"),
    ),
    schema_model=CliErrorResponse,
)


def _input(
    name: str,
    fields: tuple[FieldSpec, ...],
    description: str = "",
    schema: type[BaseModel] | None = None,
) -> ModelSpec:
    return ModelSpec(name=name, role="input", fields=fields, description=description, schema_model=schema)


def _output(
    name: str, fields: tuple[FieldSpec, ...], description: str = "", schema: type[BaseModel] | None = None
) -> ModelSpec:
    return ModelSpec(name=name, role="output", fields=fields, description=description, schema_model=schema)


TOOL_SPECS: dict[str, ToolSpec] = {
    "project prepare": ToolSpec(
        name="project prepare",
        path="project prepare",
        summary="Explicitly prepare image schema/model seeds; --tags also prepares/downloads tag databases.",
        read_only=False,
        side_effects=("db_read", "db_write", "file_write", "network"),
        inputs=(
            _input(
                "ProjectPrepareInput",
                (_f("project", "str", required=True), _f("tags", "bool", default=False)),
                schema=ProjectPrepareInput,
            ),
        ),
        outputs=(
            _output(
                "ProjectPrepareResult",
                (_f("project", "str"), _f("tags", "bool")),
                schema=ProjectPrepareResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "version": ToolSpec(
        name="version",
        path="version",
        summary="Show version information.",
        read_only=True,
        side_effects=(),
        inputs=(),
        outputs=(
            _output(
                "VersionResult",
                (_f("name", "str"), _f("version", "str"), _f("description", "str")),
                schema=VersionResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "status": ToolSpec(
        name="status",
        path="status",
        summary="Show system status (config file and API key availability).",
        read_only=True,
        side_effects=("file_read",),
        inputs=(),
        outputs=(
            _output(
                "StatusResult",
                (
                    _f("environment", "str"),
                    _f("phase", "str"),
                    _f("config_found", "bool"),
                    _f("workspace", "path"),
                    _f("config_path", "path"),
                    _f("user_config_path", "path?"),
                    _f("project_config_path", "path?"),
                    _f("user_config_found", "bool?"),
                    _f("project_config_found", "bool?"),
                    _f("projects_base_dir", "path"),
                    _f("tag_database_dir", "path"),
                    _f("api_keys", "dict[str,bool]?"),
                    _f("initialized_services", "dict[str,bool]?"),
                ),
                schema=StatusResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "project create": ToolSpec(
        name="project create",
        path="project create",
        summary="Create a project.",
        read_only=False,
        side_effects=("file_write", "db_write"),
        inputs=(
            _input(
                "ProjectCreateInput",
                (_f("name", "str", required=True), _f("description", "str?")),
                schema=ProjectCreateRequest,
            ),
        ),
        outputs=(
            _output(
                "ProjectCreateResult",
                (_f("name", "str"), _f("path", "path")),
                schema=ProjectCreateResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "project list": ToolSpec(
        name="project list",
        path="project list",
        summary="List projects.",
        read_only=True,
        side_effects=("file_read", "db_read"),
        inputs=(
            _input(
                "ProjectListInput",
                (
                    # `--format table` は人間向け既定 (ADR 0058)。機械可読出力は
                    # グローバル --json (JSONL)。legacy `--format json` は非推奨。
                    _f("format", "table", default="table"),
                ),
            ),
        ),
        outputs=(
            _output(
                "ProjectListItem",
                (_f("name", "str"), _f("created", "str"), _f("path", "path")),
                schema=ProjectListItem,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "project delete": ToolSpec(
        name="project delete",
        path="project delete",
        summary="Delete a project.",
        read_only=False,
        side_effects=("file_write", "db_write"),
        inputs=(
            _input(
                "ProjectDeleteInput",
                (
                    _f("name", "str", required=True),
                    # JSON mode は対話 confirm を stdout に書けないため --force 必須
                    # (Issue #659)。introspection 契約上も agent に必須要件を明示する。
                    _f(
                        "force",
                        "bool",
                        default=False,
                        description="Required in JSON mode (--json): omitting it yields INVALID_INPUT "
                        "since interactive confirmation cannot be driven over stdout.",
                    ),
                ),
            ),
        ),
        outputs=(_output("ProjectDeleteResult", (_f("name", "str"),), schema=ProjectDeleteResult),),
        errors=(ERROR_MODEL,),
    ),
    "images register": ToolSpec(
        name="images register",
        path="images register",
        summary="Register images and stream authoritative DB outcomes with unique selected IDs. See docs/cli-registration-workflow.md for same-project ID handoff and partial failures.",
        read_only=False,
        side_effects=("file_read", "file_write", "db_read", "db_write"),
        inputs=(
            _input(
                "ImagesRegisterInput",
                (
                    _f("path", "path", required=True),
                    _f("project", "str", required=True),
                    _f("skip_duplicates", "bool", default=True),
                ),
            ),
        ),
        outputs=(
            _output(
                "ImagesRegisterItem",
                (
                    _f("input_path", "str"),
                    _f("outcome", "registered|variant|duplicate|failed"),
                    _f("image_id", "int?"),
                    _f("project", "str?"),
                    _f(
                        "selected",
                        "bool",
                        description="True once per unique eligible ID; duplicates require include-duplicates.",
                    ),
                    _f("error", "str?"),
                ),
                schema=ImagesRegisterItem,
            ),
            _output(
                "ImagesRegisterResult",
                (
                    _f("ok", "bool"),
                    _f(
                        "status",
                        "Literal[success, partial_success, failed]",
                        default="success",
                        description="Partial success returns ok=false and exit 3; total failure exits 1; normal skip/empty exits 0.",
                    ),
                    _f("variant", "int", default=0),
                    _f(
                        "error_details",
                        "list[str]",
                        description="At most 100 samples; complete error details are in item rows.",
                    ),
                    _f("error_details_truncated", "bool", default=False),
                    _f("project", "str"),
                    _f("target_count", "int"),
                    _f("interrupted", "bool"),
                    _f("unprocessed", "int"),
                    _f("total", "int"),
                    _f("registered", "int"),
                    _f("skipped", "int"),
                    _f("errors", "int"),
                ),
                schema=ImagesRegisterResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "images process": ToolSpec(
        name="images process",
        path="images process",
        summary="Generate processed images offline from exact registered IDs; preserve originals.",
        read_only=False,
        side_effects=("db_read", "db_write", "file_read", "file_write"),
        inputs=(
            _input(
                "ImagesProcessInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "image_ids",
                        "csv[int]?",
                        description="Exact original IDs, max 500; exclusive with image_ids_file.",
                    ),
                    _f(
                        "image_ids_file",
                        "path?",
                        description="ID list file, max 100,000; exclusive with image_ids.",
                    ),
                    _f(
                        "resolution",
                        "int",
                        default=512,
                        description="Long side, multiple of 32 from 32 to 8192; offline CPU resize.",
                    ),
                    _f(
                        "rebuild",
                        "bool",
                        default=False,
                        description="Regenerate valid exact-resolution outputs too.",
                    ),
                ),
                schema=ImagesProcessInput,
            ),
        ),
        outputs=(
            _output(
                "ImagesProcessItem",
                (
                    _f("image_id", "int", required=True),
                    _f("status", "success|skipped|failed", required=True),
                    _f("resolution", "int", required=True),
                    _f("output_path", "path?"),
                    _f("processed_image_id", "int?"),
                    _f("reason", "str?"),
                ),
                schema=ImagesProcessItem,
            ),
            _output(
                "ImagesProcessResult",
                (
                    _f("ok", "bool", required=True),
                    _f("status", "success|partial_success|failed", required=True),
                    _f("project", "str", required=True),
                    _f("resolution", "int", required=True),
                    _f("total", "int", required=True),
                    _f("processed", "int", required=True),
                    _f("skipped", "int", required=True),
                    _f("failed", "int", required=True),
                    _f("processed_ids", "list[int]", required=True),
                    _f("skipped_ids", "list[int]", required=True),
                    _f("failed_ids", "list[int]", required=True),
                ),
                description="Partial success returns ok=false and exit 3; total failure exits 1. See [offline processing](cli-image-processing.md).",
                schema=ImagesProcessResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "images crop": ToolSpec(
        name="images crop",
        path="images crop",
        summary=(
            "Crop one rectangle out of a parent image and register it as an independent image. "
            "Tags and rating are copied from the parent at creation time and then managed separately."
        ),
        read_only=False,
        side_effects=("db_read", "db_write", "file_read", "file_write"),
        inputs=(
            _input(
                "ImagesCropInput",
                (
                    _f("image_id", "int", required=True, description="Parent image ID to crop from."),
                    _f("project", "str", required=True),
                    _f("x", "int", required=True, description="Left edge in parent pixels."),
                    _f("y", "int", required=True, description="Top edge in parent pixels."),
                    _f("width", "int", required=True, description="Width in parent pixels; must be >= 1."),
                    _f(
                        "height",
                        "int",
                        required=True,
                        description="Height in parent pixels; must be >= 1.",
                    ),
                    _f(
                        "tag",
                        "list[str]?",
                        description="Tags copied onto the crop; repeat the flag. Omit to copy every candidate tag of the parent.",
                    ),
                    _f(
                        "rating",
                        "str?",
                        description="PG, PG-13, R, X or XXX. Omit to inherit the parent manual rating.",
                    ),
                    _f(
                        "origin",
                        "str",
                        default=DEFAULT_CROP_ORIGIN,
                        description="Provenance stored on the relation row, e.g. manual or a detector name.",
                    ),
                ),
            ),
        ),
        outputs=(
            _output(
                "ImagesCropItem",
                (
                    _f("parent_image_id", "int", required=True),
                    _f("child_image_id", "int", required=True),
                    _f("x", "int", required=True),
                    _f("y", "int", required=True),
                    _f("width", "int", required=True),
                    _f("height", "int", required=True),
                    _f("origin", "str", required=True),
                    _f("rating", "str?", description="Rating stored on the crop; null when unset."),
                ),
                schema=ImagesCropItem,
            ),
            _output(
                "ImagesCropResult",
                (
                    _f("parent_image_id", "int", required=True),
                    _f("child_image_id", "int", required=True),
                ),
                description="An invalid rectangle or missing parent exits 2 with INVALID_INPUT and leaves no rows or files behind.",
                schema=ImagesCropResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "images crop-batch": ToolSpec(
        name="images crop-batch",
        path="images crop-batch",
        summary=(
            "Create crop images in bulk from an externally prepared JSONL of rectangles (one row = "
            "image_id + rectangle). Reuses images crop per rectangle; tags and rating are copied from "
            "the parent. Coordinates are EXIF-oriented display pixels (ADR 0092). See ADR 0103."
        ),
        read_only=False,
        side_effects=("db_read", "db_write", "file_read", "file_write"),
        inputs=(
            _input(
                "ImagesCropBatchInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "rects",
                        "path",
                        required=True,
                        description=(
                            'JSONL, one object per line: {"image_id": int, "x": int, "y": int, '
                            '"width": int, "height": int, "origin"?: str, "score"?: float}. '
                            "Unknown keys are rejected; max 500 non-blank rows (RESULT_SET_TOO_LARGE, exit 2)."
                        ),
                    ),
                    _f(
                        "origin",
                        "str",
                        default=DEFAULT_CROP_ORIGIN,
                        description="Provenance for rows that omit origin.",
                    ),
                    _f(
                        "dry_run",
                        "bool",
                        default=False,
                        description="Validate rectangles and report would_create without writing.",
                    ),
                ),
            ),
        ),
        outputs=(
            _output(
                "ImagesCropBatchItem",
                (
                    _f("line", "int?", description="1-based JSONL line number."),
                    _f("status", "created|would_create|skipped|failed", required=True),
                    _f("parent_image_id", "int?"),
                    _f(
                        "child_image_id",
                        "int?",
                        description="Created child, or the existing image when skipped.",
                    ),
                    _f("x", "int?"),
                    _f("y", "int?"),
                    _f("width", "int?"),
                    _f("height", "int?"),
                    _f("origin", "str?"),
                    _f("score", "float?", description="Echoed from the row; not stored."),
                    _f(
                        "reason",
                        "already_exists|duplicate_image|invalid_rect|parent_not_found|io_error|registration_failed|invalid_row?",
                    ),
                    _f("message", "str?"),
                ),
                schema=ImagesCropBatchItem,
            ),
            _output(
                "ImagesCropBatchResult",
                (
                    _f("ok", "bool", required=True),
                    _f(
                        "status",
                        "success|partial_success|failed",
                        required=True,
                        description="Skipped rows count as success; partial success exits 3; total failure exits 1.",
                    ),
                    _f("project", "str", required=True),
                    _f("dry_run", "bool", required=True),
                    _f("total", "int", required=True),
                    _f("created", "int", required=True),
                    _f("would_create", "int", required=True),
                    _f("skipped", "int", required=True),
                    _f("failed", "int", required=True),
                    _f("created_ids", "list[int]", required=True),
                    _f("failed_lines", "list[int]", required=True),
                ),
                description="Re-running the same file is idempotent: existing parent+rectangle+origin rows are skipped.",
                schema=ImagesCropBatchResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "images crop-detect": ToolSpec(
        name="images crop-detect",
        path="images crop-detect",
        summary=(
            "Detect persons, faces or heads with a bundled ONNX detector and create crop images "
            "from the padded boxes through the same bulk path as images crop-batch (one box = one "
            "item). origin stores the detector name; score is output only. Detection runs on "
            "EXIF-oriented pixels (ADR 0092). The model is downloaded from Hugging Face Hub on "
            "first use. See ADR 0110."
        ),
        read_only=False,
        side_effects=("db_read", "db_write", "file_read", "file_write", "network"),
        inputs=(
            _input(
                "ImagesCropDetectInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "class",
                        "person|face|head|halfbody",
                        required=True,
                        description=(
                            "Target class -> detector (origin) and default min_score: "
                            + ", ".join(
                                f"{spec.class_name} -> {spec.detector} ({spec.default_min_score})"
                                for spec in DETECTOR_CLASSES.values()
                            )
                            + ". halfbody is rejected with INVALID_INPUT (exit 2): its license "
                            "terms are not reviewed."
                        ),
                    ),
                    _f(
                        "image_ids",
                        "csv[int]?",
                        description="Comma-separated parent image IDs, max 500 (or use --image-ids-file).",
                    ),
                    _f(
                        "image_ids_file",
                        "path?",
                        description=(
                            "Newline/comma-separated parent image ID list. More than 500 distinct IDs "
                            "is rejected with RESULT_SET_TOO_LARGE (exit 2)."
                        ),
                    ),
                    _f(
                        "min_score",
                        "float[0,1]?",
                        description=(
                            "Minimum score to crop; omit for the per-class default above. Detections "
                            f"scoring at least {BELOW_SCORE_REPORT_RATIO} x min_score but below it are "
                            "reported as skipped (below_min_score)."
                        ),
                    ),
                    _f(
                        "padding",
                        "float[0,1]",
                        default=DEFAULT_PADDING,
                        description=(
                            "Margin added on each side as a ratio of the box width/height, clamped "
                            "to the image."
                        ),
                    ),
                    _f(
                        "nms_iou",
                        "float(0,1]",
                        default=DEFAULT_NMS_IOU,
                        description="IoU threshold for non-maximum suppression within one image.",
                    ),
                    _f(
                        "min_long_edge",
                        "int>=1",
                        default=DEFAULT_MIN_LONG_EDGE,
                        description="Padded boxes with a shorter long edge (px) are skipped (below_min_long_edge).",
                    ),
                    _f(
                        "existing_iou",
                        "float(0,1]",
                        default=DEFAULT_EXISTING_IOU,
                        description=(
                            "Boxes whose IoU with an existing crop of the same parent is at least this "
                            "are skipped (overlaps_existing_crop). The same rectangle and origin is "
                            "reported as already_exists instead."
                        ),
                    ),
                    _f(
                        "dry_run",
                        "bool",
                        default=False,
                        description="Detect and report would_create without writing.",
                    ),
                ),
            ),
        ),
        outputs=(
            _output(
                "ImagesCropDetectItem",
                (
                    _f("line", "int?", description="Always null (detector-derived)."),
                    _f("status", "created|would_create|skipped|failed", required=True),
                    _f("parent_image_id", "int?"),
                    _f(
                        "child_image_id",
                        "int?",
                        description="Created child, or the existing image when skipped as a duplicate.",
                    ),
                    _f("x", "int?", description="Null for per-image results (no_detection, failures)."),
                    _f("y", "int?"),
                    _f("width", "int?"),
                    _f("height", "int?"),
                    _f("origin", "str?", description="Detector name."),
                    _f("score", "float?", description="Detection score; not stored."),
                    _f(
                        "reason",
                        "already_exists|duplicate_image|invalid_rect|parent_not_found|io_error|"
                        "registration_failed|no_detection|below_min_score|below_min_long_edge|"
                        "overlaps_existing_crop|detector_unavailable|detection_failed?",
                        description=(
                            "Skipped: already_exists, duplicate_image, no_detection, below_min_score, "
                            "below_min_long_edge, overlaps_existing_crop. Failed: invalid_rect, "
                            "parent_not_found, io_error, registration_failed, detector_unavailable "
                            "(model download/load failed; not retried for later images), detection_failed."
                        ),
                    ),
                    _f("message", "str?"),
                ),
                schema=ImagesCropDetectItem,
            ),
            _output(
                "ImagesCropBatchResult",
                (
                    _f("ok", "bool", required=True),
                    _f(
                        "status",
                        "success|partial_success|failed",
                        required=True,
                        description="Skipped results count as success; partial success exits 3; total failure exits 1.",
                    ),
                    _f("project", "str", required=True),
                    _f("dry_run", "bool", required=True),
                    _f("total", "int", required=True),
                    _f("created", "int", required=True),
                    _f("would_create", "int", required=True),
                    _f("skipped", "int", required=True),
                    _f("failed", "int", required=True),
                    _f("created_ids", "list[int]", required=True),
                    _f("failed_lines", "list[int]", required=True, description="Always empty."),
                ),
                description="Same result contract as images crop-batch. Re-running is idempotent.",
                schema=ImagesCropBatchResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "images list": ToolSpec(
        name="images list",
        path="images list",
        summary=(
            "List images in a project. Count-first (ADR 0060): default returns only the matching "
            "count; --fetch returns id+path rows but only when the total is <= 500."
        ),
        read_only=True,
        side_effects=("db_read", "file_read"),
        inputs=(
            _input(
                "ImagesListInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "fetch",
                        "bool",
                        default=False,
                        description="Fetch id+path rows instead of only the count. Succeeds only when "
                        "total matches are <= 500; a larger result yields RESULT_SET_TOO_LARGE "
                        "(narrow the filter). Omitted (default) returns the count only.",
                    ),
                    _f(
                        "limit",
                        "int[1,500]",
                        default=500,
                        description="Page size within a <= 500 match set (ADR 0060). Does NOT bypass the "
                        "count-first gate: a total over 500 is rejected regardless of limit.",
                    ),
                    _f(
                        "offset",
                        "int>=0",
                        default=0,
                        description="Rows to skip within a <= 500 match set. Pagination is bounded to the "
                        "working set; it is not a way to page through a result larger than 500.",
                    ),
                    _f("unrated", "bool", default=False),
                ),
            ),
        ),
        outputs=(
            _output(
                "ImagesListItem",
                (_f("image_id", "int?"), _f("file_path", "str?")),
                schema=ImagesListItem,
            ),
            _output(
                "ImagesListResult",
                (
                    _f(
                        "count",
                        "int",
                        description="Item rows emitted in this response (0 in count-first mode). "
                        "Use total for the match count.",
                    ),
                    _f("total", "int?", description="Total number of matching images."),
                    _f("limit", "int?"),
                    _f("offset", "int?"),
                    _f("has_more", "bool?"),
                ),
                schema=ImagesListResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "images update": ToolSpec(
        name="images update",
        path="images update",
        summary="Add tags to images in a project.",
        read_only=False,
        side_effects=("db_read", "db_write"),
        inputs=(
            _input(
                "ImagesUpdateInput",
                (
                    _f("project", "str", required=True),
                    _f("tags", "csv[str]", required=True),
                    _f("image_id", "int?"),
                ),
            ),
        ),
        outputs=(
            _output(
                "ImagesUpdateResult",
                (
                    _f("project", "str?"),
                    _f("target_images", "int?"),
                    _f("tags", "list[str]?"),
                    _f("added", "int?"),
                    _f("failed_tags", "list[str]?"),
                    _f("count", "int?", description="Set to 0 on the no-image (no-target) success path."),
                ),
                schema=ImagesUpdateResult,
                description="Legacy payload retains ok=true; inspect failed_tags and exit code: partial success 3, total failure 1, success 0.",
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "review run": ToolSpec(
        name="review run",
        path="review run",
        summary=(
            "Evaluate existing tags/captions with local Clef; explicit IDs or crop children required. "
            "No DB changes unless --save-results stores per-image results (db_write; not with --read-only)."
        ),
        read_only=True,
        side_effects=("db_read", "file_read", "network"),
        inputs=(
            _input(
                "ReviewRunInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "image_ids",
                        "str?",
                        description="Explicit positive image IDs in CSV; exactly one of image_ids/image_ids_file/crop_children_of/crop_children is required. Review max 500 unique images per run; larger selections fail with RESULT_SET_TOO_LARGE before opening the project or sending requests. CSV reader accepts up to 100,000 IDs; duplicates evaluated once. No implicit all-image review.",
                    ),
                    _f(
                        "image_ids_file",
                        "path?",
                        description="UTF-8 newline/comma IDs, exclusive with image_ids. Review max 500 unique images per run; larger selections fail with RESULT_SET_TOO_LARGE before opening the project or sending requests. File reader accepts up to 100,000 IDs; duplicates evaluated once.",
                    ),
                    _f(
                        "crop_children_of",
                        "int?",
                        description="Parent image ID; review only its crop children from crop_relations (parent excluded). Exclusive with other selections. Unknown parent fails with NOT_FOUND; zero children succeeds with image_count=0 (対象 0 件). Over 500 children fails with RESULT_SET_TOO_LARGE. Crop children are resolved inside the opened project, so the 500 cap is checked after opening it but before any Clef request or result save. With save_results the project is opened for writing even when 0 or over 500 children match: an old DB is migrated and missing standard project directories are created, but no review results are saved.",
                    ),
                    _f(
                        "crop_children",
                        "bool",
                        default=False,
                        description="Review every crop child image in crop_relations. Exclusive with other selections. Zero children succeeds with image_count=0; over 500 fails with RESULT_SET_TOO_LARGE. Crop children are resolved inside the opened project, so the 500 cap is checked after opening it but before any Clef request or result save. With save_results the project is opened for writing even when 0 or over 500 children match: an old DB is migrated and missing standard project directories are created, but no review results are saved.",
                    ),
                    _f(
                        "save_results",
                        "bool",
                        default=False,
                        description="Save each image result to annotation_review_results like the GUI (fingerprint, newer result kept). Default false: no DB writes. When true, the project is opened like other write commands (old DB migrated, missing standard directories created), including crop-child resolution. Rejected with root --read-only (INVALID_INPUT). A per-image save failure continues the run and returns exit 3 (or 1 if nothing was saved).",
                    ),
                ),
            ),
        ),
        outputs=(
            _output("ReviewRunItem", ()),
            _output("ReviewRunOutcome", ()),
            _output("ReviewRunResult", ()),
        ),
        errors=(ERROR_MODEL,),
    ),
    "annotate run": ToolSpec(
        name="annotate run",
        path="annotate run",
        summary="Run annotation and save to DB. Use --run-id to persist a run and --resume to process pending items only. See [resume contract](cli-annotation-resume.md).",
        read_only=False,
        side_effects=("db_read", "db_write", "file_read", "file_write", "network"),
        inputs=(
            _input(
                "AnnotateRunInput",
                (
                    _f("project", "str", required=True),
                    _f("model", "list[str]", required=True),
                    _f(
                        "output",
                        "None",
                        description="Unsupported/deprecated: any --output/-o value returns INVALID_INPUT (exit 2) before annotation. Omit it and use export create for files.",
                    ),
                    _f(
                        "resolution",
                        "int>=1?",
                        description=(
                            "Use processed images at this resolution (long side in pixels, e.g. 512) to satisfy "
                            "the original-image guard; omitted requires processed registered records. "
                            "Images without a matching processed image are skipped."
                        ),
                    ),
                    _f("limit", "int>=1?"),
                    _f("offset", "int>=0", default=0),
                    _f("image_id", "list[int]?"),
                    _f(
                        "image_ids_file",
                        "path?",
                        description="UTF-8 newline/comma IDs, max 100,000; exclusive with image_id. Filter intersection, ascending ID order, offset, limit; per-image outcomes streamed.",
                    ),
                    _f("batch_size", "int>=1", default=10),
                    _f("unrated", "bool", default=False),
                    _f("missing_model", "str?"),
                    _f("run_id", "str?", description="New durable run identity; exclusive with resume."),
                    _f(
                        "resume",
                        "str?",
                        description="Resume pending items from this run; same project/models/config required; no selection or resolution overrides.",
                    ),
                ),
                schema=AnnotateRunInput,
            ),
        ),
        outputs=(
            _output(
                "AnnotateRunOutcome",
                (
                    _f("type", "annotation_outcome"),
                    _f("image_id", "int"),
                    _f("status", "completed|failed|skipped|unexecuted|pending|in_flight"),
                    _f("saved", "bool"),
                    _f("reason", "str?"),
                ),
                schema=AnnotateRunOutcome,
            ),
            _output(
                "AnnotateRunItem",
                (
                    _f("type", "annotation"),
                    _f("image_id", "int?"),
                    _f("phash", "str"),
                    _f("file_path", "str?"),
                    _f("models", "list[AnnotateRunModelResult]"),
                ),
                schema=AnnotateRunItem,
            ),
            _output(
                "AnnotateRunResult",
                (
                    _f("status", "success|partial_success|failed?"),
                    _f("completed", "int?"),
                    _f("unexecuted", "int?"),
                    _f("annotated", "int"),
                    _f("skipped", "int"),
                    _f("errors", "int"),
                    _f("loaded", "int"),
                    _f("results", "int"),
                    _f("models", "list[str]"),
                ),
                schema=AnnotateRunResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "annotate import-batch": ToolSpec(
        name="annotate import-batch",
        path="annotate import-batch",
        summary="Import provider batch annotation JSONL results.",
        read_only=False,
        side_effects=("file_read", "db_read", "db_write"),
        inputs=(
            _input(
                "AnnotateImportBatchInput",
                (
                    _f("project", "str", required=True),
                    _f("jsonl_dir", "path", required=True),
                    _f("dry_run", "bool", default=False),
                    _f("model_name", "str?"),
                ),
            ),
        ),
        outputs=(
            _output(
                "AnnotateImportBatchResult",
                (
                    _f("ok", "bool"),
                    _f(
                        "status",
                        "Literal[success, partial_success, failed]",
                        default="success",
                        description="Partial success returns ok=false and exit 3; total failure exits 1; normal skip/empty exits 0.",
                    ),
                    _f("unmatched_ids", "list[str]"),
                    _f("error_details", "list[str]"),
                    _f("total_records", "int"),
                    _f("parsed_ok", "int"),
                    _f("parse_errors", "int"),
                    _f("matched", "int"),
                    _f("unmatched", "int"),
                    _f("saved", "int"),
                    _f("save_errors", "int"),
                    _f("model_name", "str?"),
                    _f("dry_run", "bool"),
                ),
                schema=AnnotateImportBatchResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "export create": ToolSpec(
        name="export create",
        path="export create",
        summary="Export selected IDs; --dry-run previews count and manifest without writes and supports root --read-only. See [export contract](cli-export-results.md).",
        read_only=False,
        side_effects=("db_read", "file_read", "file_write"),
        inputs=(
            _input(
                "ExportCreateInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "image_ids",
                        "csv[int]?",
                        description=(
                            "Comma-separated image IDs, max 500 (or use image_ids_file). "
                            "Use images search to resolve IDs."
                        ),
                    ),
                    _f("image_ids_file", "path?", description=_IMAGE_IDS_FILE_DESC),
                    _f("output", "path", required=True),
                    _f("resolution", "int", default=512),
                    _f(
                        "tag_languages",
                        "list[str]?",
                        description=(
                            "Tag languages to export. 'canonical' keeps existing tag output; "
                            "multiple values create language-specific dataset directories."
                        ),
                    ),
                    _f(
                        "quality_tag_model",
                        "str?",
                        description=(
                            "Scorer model name (models.name) whose score_label is prepended to TXT tags "
                            "(before triggers). Ignored by --dry-run preview and metadata.json."
                        ),
                    ),
                ),
                schema=ExportCreateInputSchema,
            ),
        ),
        outputs=(
            _output(
                "ExportCreateResult",
                (
                    _f("ok", "bool", required=True),
                    _f("status", "success|partial_success|failed", required=True),
                    _f("requested", "int", required=True),
                    _f("exported", "int", required=True),
                    _f("skipped", "int", required=True),
                    _f("failed", "int", required=True),
                    _f("exported_ids", "list[int]", required=True),
                    _f("failed_ids", "list[int]", required=True),
                    _f("error_details", "list[dict]", required=True),
                    _f("output_path", "path?"),
                    _f("total_images", "int?"),
                    _f("resolution", "int?"),
                    _f("tag_languages", "list[str]?"),
                    _f("quality_tag_model", "str?"),
                    _f("quality_tag_missing_ids", "list[int]?"),
                    _f("count", "int?"),
                ),
                description=(
                    "Partial success exits 3; total failure exits 1; both return ok=false; total_images remains the requested "
                    "count. See [export result and retry contract](cli-export-results.md)."
                ),
                schema=ExportCreateResult,
            ),
            _output("ExportPreviewItem", (), schema=ExportPreviewItem),
            _output("ExportPreviewResult", (), schema=ExportPreviewResult),
        ),
        errors=(ERROR_MODEL,),
    ),
    "images search": ToolSpec(
        name="images search",
        path="images search",
        summary=(
            "Search images by JSON query. Returns image_ids for use with export create or tags commands. "
            "R/X/XXX images are included by default like the GUI search; "
            'pass "include_nsfw": false to exclude them.'
        ),
        read_only=True,
        side_effects=("db_read",),
        inputs=(
            _input(
                "ImagesSearchInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "query",
                        "json|'-'",
                        description="JSON search schema string, or '-' to read from stdin.",
                    ),
                    _f(
                        "query_file",
                        "path?",
                        description="Path to a JSON file containing the search schema.",
                    ),
                ),
                description="Pass exactly one of --query or --query-file.",
            ),
            ModelSpec(
                name="ImageSearchQuery",
                role="input",
                description="JSON body schema passed via --query or --query-file.",
                fields=(
                    _f("image_ids", "list[int]?"),
                    _f("tags", "list[str]?"),
                    _f("excluded_tags", "list[str]?"),
                    _f("caption", "str?"),
                    _f("manual_rating", "str?"),
                    _f("ai_rating", "str?"),
                    _f("score_min", "float?"),
                    _f("score_max", "float?"),
                    _f("only_unrated", "bool", default=False),
                    _f("missing_model", "str?"),
                    _f(
                        "include_nsfw",
                        "bool",
                        default=True,
                        description=(
                            "Include R/X/XXX rated and nsfw/explicit tagged images (default true, "
                            "same as the GUI search, #1702). Pass false to exclude them."
                        ),
                    ),
                    _f(
                        "width_min",
                        "int?",
                        description="Minimum original image width in px (Issue #1216).",
                    ),
                    _f("width_max", "int?", description="Maximum original image width in px."),
                    _f("height_min", "int?", description="Minimum original image height in px."),
                    _f("height_max", "int?", description="Maximum original image height in px."),
                    _f(
                        "filename_pattern",
                        "str?",
                        description="Case-insensitive SQL LIKE pattern on filename ('%'/'_' wildcards).",
                    ),
                    _f(
                        "format",
                        "str?",
                        description="Case-insensitive exact match on image format (e.g. 'jpeg', 'png').",
                    ),
                    _f(
                        "phash",
                        "str?",
                        description=(
                            "Perceptual hash (16-char hex for exact match, or shorter prefix; "
                            "case-insensitive, Issue #1506)."
                        ),
                    ),
                    _f(
                        "phash_prefix",
                        "str?",
                        description="Case-insensitive prefix match on perceptual hash (Issue #1506).",
                    ),
                    _f("limit", "int[1,500]", default=500),
                    _f("offset", "int>=0", default=0),
                    _f(
                        "emit_ids",
                        "bool",
                        default=False,
                        description=(
                            "Emit ALL matching image_ids (paged internally), bypassing the "
                            "count-first ResultSetTooLargeError guard, for piping into "
                            "tags --image-ids-file (Issue #1216). Capped at 100,000."
                        ),
                    ),
                ),
                schema_model=ImageSearchQuery,
            ),
        ),
        outputs=(
            _output(
                "ImagesListItem",
                (_f("image_id", "int?"), _f("file_path", "str?")),
                schema=ImagesListItem,
            ),
            _output(
                "ImagesListResult",
                (
                    _f("count", "int"),
                    _f("total", "int?"),
                    _f("limit", "int?"),
                    _f("offset", "int?"),
                    _f("has_more", "bool?"),
                ),
                schema=ImagesListResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "images analyze-metadata": ToolSpec(
        name="images analyze-metadata",
        path="images analyze-metadata",
        summary=(
            "Read generation metadata (PNG parameters / ComfyUI prompt / EXIF UserComment) from stored "
            "image files and save the analysis. Keeps saved raw data; never edits tags or captions."
        ),
        read_only=False,
        side_effects=("db_read", "db_write", "file_read"),
        inputs=(
            _input(
                "ImagesAnalyzeMetadataInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "image_ids",
                        "csv[int]?",
                        description=(
                            "Comma-separated image IDs, max 500. Omit to process images "
                            "without an analysis result."
                        ),
                    ),
                    _f("force", "bool", default=False, description="Replace existing results (needs IDs)."),
                    _f(
                        "limit",
                        "int",
                        default=500,
                        description="Max unanalyzed images when IDs are omitted.",
                    ),
                    _f(
                        "after_id",
                        "int",
                        default=0,
                        description="Only unanalyzed images with a larger ID (pass next_after_id to continue).",
                    ),
                ),
                schema=ImagesAnalyzeMetadataInputSchema,
            ),
        ),
        outputs=(
            _output(
                "ImagesAnalyzeMetadataItem",
                (
                    _f("image_id", "int"),
                    _f(
                        "action",
                        "str",
                        description="analyzed/skipped_analyzed/not_found/file_missing/save_failed",
                    ),
                    _f("status", "str?", description="parsed/partial/unsupported/no_metadata/failed"),
                    _f("tool", "str?"),
                ),
                schema=ImagesAnalyzeMetadataItem,
            ),
            _output(
                "ImagesAnalyzeMetadataResult",
                (
                    _f("target_images", "int"),
                    _f("analyzed", "int"),
                    _f("skipped_analyzed", "int"),
                    _f("file_missing", "int"),
                    _f("save_failed", "int"),
                    _f("remaining_unanalyzed", "int"),
                    _f("next_after_id", "int?", description="Pass to --after-id to continue."),
                ),
                schema=ImagesAnalyzeMetadataResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "images tag-ai-generated": ToolSpec(
        name="images tag-ai-generated",
        path="images tag-ai-generated",
        summary=(
            "Apply or revoke the ai generated tag in bulk from saved generation metadata "
            "(pseudo model GENERATION_METADATA, ADR 0107). Use --dry-run to preview counts."
        ),
        read_only=False,
        side_effects=("db_read", "db_write"),
        inputs=(
            _input(
                "ImagesTagAiGeneratedInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "image_ids",
                        "csv[int]?",
                        description=(
                            "Comma-separated image IDs, max 500. Omit to target all images in the project."
                        ),
                    ),
                    _f(
                        "revoke",
                        "bool",
                        default=False,
                        description="Delete ai generated tag rows added by GENERATION_METADATA instead of adding.",
                    ),
                    _f(
                        "dry_run",
                        "bool",
                        default=False,
                        description="Count tags that would be added or revoked without writing.",
                    ),
                ),
                schema=ImagesTagAiGeneratedInputSchema,
            ),
        ),
        outputs=(
            _output(
                "ImagesTagAiGeneratedResult",
                (
                    _f("dry_run", "bool"),
                    _f("revoked", "bool"),
                    _f("target_images", "int"),
                    _f("evidence_images", "int"),
                    _f("tags_added", "int"),
                    _f("tags_skipped", "int"),
                    _f("tags_revoked", "int"),
                ),
                schema=ImagesTagAiGeneratedResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "images show": ToolSpec(
        name="images show",
        path="images show",
        summary=(
            "Show current tags, captions, scores, and ratings for images (read-only). "
            "Use as judgment material before tags add/remove/replace."
        ),
        read_only=True,
        side_effects=("db_read",),
        inputs=(
            _input(
                "ImagesShowInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "image_ids",
                        "csv[int]",
                        required=True,
                        description=(
                            "Comma-separated image IDs, max 500. "
                            "Positional form `images show 42 57` also works."
                        ),
                    ),
                    _f(
                        "include_rejected",
                        "bool",
                        default=False,
                        description="Include soft-rejected tags/captions in the output.",
                    ),
                ),
                schema=ImagesShowInputSchema,
            ),
        ),
        outputs=(
            _output(
                "ImagesShowItem",
                (
                    _f("image_id", "int"),
                    _f(
                        "phash",
                        "str?",
                        description="Perceptual hash (16-char hex) for cross-checking error logs and duplicates (Issue #1506).",
                    ),
                    _f(
                        "stored_image_path",
                        "str?",
                        description="Project-relative stored image path (Issue #1506).",
                    ),
                    _f(
                        "metadata",
                        "dict | None",
                        description=(
                            "Image file metadata (stored_image_path/original_image_path/width/"
                            "height/format/filename/extension/phash/uuid). Null when unavailable."
                        ),
                    ),
                    _f("tags", "list[dict]"),
                    _f("captions", "list[dict]"),
                    _f("scores", "list[dict]"),
                    _f("score_labels", "list[dict]"),
                    _f("ratings", "list[dict]"),
                    _f("quality_summary", "dict"),
                ),
                schema=ImagesShowItem,
            ),
            _output(
                "ImagesShowResult",
                (_f("target_images", "int"),),
                schema=ImagesShowResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "images rate": ToolSpec(
        name="images rate",
        path="images rate",
        summary=(
            "Set or clear manual rating (MANUAL_EDIT) for images in bulk (Issue #1504). "
            "Default dry-run; use --apply to write. Never overwrites AI model rating rows."
        ),
        read_only=False,
        side_effects=("db_read", "db_write", "file_read"),
        inputs=(
            _input(
                "ImagesRateInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "rating",
                        "str",
                        required=True,
                        description=(
                            "Manual rating value: PG, PG-13, R, X, XXX, or none to clear "
                            "(case-insensitive)."
                        ),
                    ),
                    _f(
                        "image_ids",
                        "csv[int]?",
                        description="Comma-separated image IDs, max 500 (or use --image-ids-file).",
                    ),
                    _f("image_ids_file", "path?", description=_IMAGE_IDS_FILE_DESC),
                    _f("apply", "bool", default=False, description="Write to DB (default: dry-run)."),
                ),
                schema=ImagesRateInput,
            ),
        ),
        outputs=(
            _output(
                "ImagesRateItem",
                (
                    _f("image_id", "int?"),
                    _f("chunk_images", "int?"),
                    _f("processed", "int?"),
                    _f("rating", "str?"),
                    _f("updated_count", "int?"),
                    _f("unchanged_count", "int?"),
                    _f("cleared_count", "int?"),
                    _f("status", "dry_run|updated|cleared|unchanged|changed|failed"),
                    _f("error", "str?"),
                ),
                schema=ImagesRateItem,
            ),
            _output(
                "ImagesRateResult",
                (
                    _f("ok", "bool"),
                    _f(
                        "status",
                        "Literal[success, partial_success, failed]",
                        default="success",
                        description="Partial success returns ok=false and exit 3; total failure exits 1; normal skip/empty exits 0.",
                    ),
                    _f("project", "str"),
                    _f("rating", "str?"),
                    _f("dry_run", "bool"),
                    _f("target_count", "int"),
                    _f("target_images", "int"),
                    _f("updated_count", "int"),
                    _f("unchanged_count", "int"),
                    _f("cleared_count", "int", default=0),
                    _f("failed_chunks", "int", default=0),
                ),
                schema=ImagesRateResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "tags add": ToolSpec(
        name="tags add",
        path="tags add",
        summary="Add tags to images. Default dry-run; use --apply to write.",
        read_only=False,
        side_effects=("db_read", "db_write"),
        inputs=(
            _input(
                "TagsAddInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "image_ids",
                        "csv[int]?",
                        description="Comma-separated image IDs, max 500 (or use image_ids_file).",
                    ),
                    _f("image_ids_file", "path?", description=_IMAGE_IDS_FILE_DESC),
                    _f("tags", "csv[str]", required=True, description="Comma-separated tags to add."),
                    _f("apply", "bool", default=False, description="Write to DB. Default is dry-run."),
                ),
                schema=TagsAddInputSchema,
            ),
        ),
        outputs=(
            _output(
                "TagsEditItem",
                (
                    _f("image_id", "int"),
                    _f("action", "add"),
                    _f("tags", "list[str]"),
                    _f("status", "str"),
                ),
                schema=TagsEditItem,
            ),
            _output(
                "TagsBulkProgressItem",
                (
                    _f("action", "str"),
                    _f("chunk_images", "int"),
                    _f("processed", "int"),
                    _f("status", "str"),
                ),
                description=(
                    "Chunk-progress row emitted by --image-ids-file (bulk) instead of per-image "
                    "TagsEditItem (Issue #1216). Count fields vary by action."
                ),
                schema=TagsBulkProgressItem,
            ),
            _output(
                "TagsAddResult",
                (
                    _f("target_images", "int"),
                    _f("tags", "list[str]"),
                    _f("added", "int"),
                    _f("dry_run", "bool"),
                    _f(
                        "tag_resolutions",
                        "list[dict]",
                        description=(
                            "Per-tag classification (Issue #1174): `tag` / `classification` "
                            "(`exact` | `alias_resolved` | `typo_candidate` | `ambiguous` | "
                            "`unregistered`) / `canonical_tag` / `tag_id` (null = unresolved) / "
                            "`candidates` (typo/ambiguous suggestions, never auto-applied)."
                        ),
                    ),
                    _f(
                        "skipped_invalid_tags",
                        "list[str]",
                        description="Tags that normalized to empty (not added, not registered).",
                    ),
                    _f(
                        "unresolved_tag_count",
                        "int?",
                        description="Count of applied tags left with `tag_id=null` (apply mode only).",
                    ),
                    _f(
                        "would_add",
                        "int?",
                        description=(
                            "Estimated additions if --apply were run (dry-run only, Issue #1217). "
                            "Accounts for existing-duplicate skips."
                        ),
                    ),
                ),
                schema=TagsAddResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "tags remove": ToolSpec(
        name="tags remove",
        path="tags remove",
        summary="Remove tags from images. Default dry-run; use --apply to write.",
        read_only=False,
        side_effects=("db_read", "db_write"),
        inputs=(
            _input(
                "TagsRemoveInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "image_ids",
                        "csv[int]?",
                        description="Comma-separated image IDs, max 500 (or use image_ids_file).",
                    ),
                    _f("image_ids_file", "path?", description=_IMAGE_IDS_FILE_DESC),
                    _f("tags", "csv[str]", required=True, description="Comma-separated tags to remove."),
                    _f("apply", "bool", default=False, description="Write to DB. Default is dry-run."),
                ),
                schema=TagsRemoveInputSchema,
            ),
        ),
        outputs=(
            _output(
                "TagsEditItem",
                (
                    _f("image_id", "int"),
                    _f("action", "remove"),
                    _f("tags", "list[str]"),
                    _f("status", "str"),
                ),
                schema=TagsEditItem,
            ),
            _output(
                "TagsBulkProgressItem",
                (
                    _f("action", "str"),
                    _f("chunk_images", "int"),
                    _f("processed", "int"),
                    _f("status", "str"),
                ),
                description=(
                    "Chunk-progress row emitted by --image-ids-file (bulk) instead of per-image "
                    "TagsEditItem (Issue #1216). Count fields vary by action."
                ),
                schema=TagsBulkProgressItem,
            ),
            _output(
                "TagsRemoveResult",
                (
                    _f("target_images", "int"),
                    _f("tags", "list[str]"),
                    _f("removed", "int"),
                    _f("dry_run", "bool"),
                    _f(
                        "mode",
                        "str",
                        description=(
                            "Removal mode (Issue #1217): `soft_reject` marks rejected_at and is "
                            "reversible across all layers via `tags restore`."
                        ),
                    ),
                    _f(
                        "would_remove",
                        "int?",
                        description=(
                            "Estimated soft-reject count if --apply were run (dry-run only, Issue #1217)."
                        ),
                    ),
                ),
                schema=TagsRemoveResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "tags restore": ToolSpec(
        name="tags restore",
        path="tags restore",
        summary=(
            "Restore soft-rejected tags across all layers on images. Default dry-run; use --apply to write."
        ),
        read_only=False,
        side_effects=("db_read", "db_write"),
        inputs=(
            _input(
                "TagsRestoreInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "image_ids",
                        "csv[int]?",
                        description="Comma-separated image IDs, max 500 (or use image_ids_file).",
                    ),
                    _f("image_ids_file", "path?", description=_IMAGE_IDS_FILE_DESC),
                    _f("tags", "csv[str]", required=True, description="Comma-separated tags to restore."),
                    _f("apply", "bool", default=False, description="Write to DB. Default is dry-run."),
                ),
                schema=TagsRestoreInputSchema,
            ),
        ),
        outputs=(
            _output(
                "TagsEditItem",
                (
                    _f("image_id", "int"),
                    _f("action", "restore"),
                    _f("tags", "list[str]"),
                    _f("status", "str"),
                ),
                schema=TagsEditItem,
            ),
            _output(
                "TagsBulkProgressItem",
                (
                    _f("action", "str"),
                    _f("chunk_images", "int"),
                    _f("processed", "int"),
                    _f("status", "str"),
                ),
                description=(
                    "Chunk-progress row emitted by --image-ids-file (bulk) instead of per-image "
                    "TagsEditItem (Issue #1216). Count fields vary by action."
                ),
                schema=TagsBulkProgressItem,
            ),
            _output(
                "TagsRestoreResult",
                (
                    _f("target_images", "int"),
                    _f("tags", "list[str]"),
                    _f("restored", "int"),
                    _f("dry_run", "bool"),
                    _f(
                        "would_restore",
                        "int?",
                        description=(
                            "Estimated restore count if --apply were run (dry-run only, Issue #1764)."
                        ),
                    ),
                ),
                schema=TagsRestoreResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "tags replace": ToolSpec(
        name="tags replace",
        path="tags replace",
        summary="Replace a tag with another across images. Default dry-run; use --apply to write.",
        read_only=False,
        side_effects=("db_read", "db_write"),
        inputs=(
            _input(
                "TagsReplaceInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "image_ids",
                        "csv[int]?",
                        description="Comma-separated image IDs, max 500 (or use image_ids_file).",
                    ),
                    _f("image_ids_file", "path?", description=_IMAGE_IDS_FILE_DESC),
                    _f("from_tag", "str", required=True, description="Tag to replace."),
                    _f("to_tag", "str", required=True, description="Replacement tag."),
                    _f("apply", "bool", default=False, description="Write to DB. Default is dry-run."),
                ),
                schema=TagsReplaceInputSchema,
            ),
        ),
        outputs=(
            _output(
                "TagsEditItem",
                (
                    _f("image_id", "int"),
                    _f("action", "replace"),
                    _f("from", "str"),
                    _f("to", "str"),
                    _f("status", "str"),
                ),
                schema=TagsEditItem,
            ),
            _output(
                "TagsBulkProgressItem",
                (
                    _f("action", "str"),
                    _f("chunk_images", "int"),
                    _f("processed", "int"),
                    _f("status", "str"),
                ),
                description=(
                    "Chunk-progress row emitted by --image-ids-file (bulk) instead of per-image "
                    "TagsEditItem (Issue #1216). Count fields vary by action."
                ),
                schema=TagsBulkProgressItem,
            ),
            _output(
                "TagsReplaceResult",
                (
                    _f("target_images", "int"),
                    _f("changed", "int"),
                    _f("skipped", "int"),
                    _f("errors", "int"),
                    _f("dry_run", "bool"),
                ),
                schema=TagsReplaceResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "tags translations show": ToolSpec(
        name="tags translations show",
        path="tags translations show",
        summary="Show ja/en translation status for tags (read-only). Issue #1173 / ADR 0085.",
        read_only=True,
        side_effects=("db_read",),
        inputs=(
            _input(
                "TagsTranslationsShowInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "image_ids",
                        "csv[int]",
                        description=(
                            "Show translation status of these images' tags. Mutually exclusive with --tags."
                        ),
                    ),
                    _f(
                        "tags",
                        "csv[str]",
                        description="Tags to inspect, max 100. Mutually exclusive with --image-ids.",
                    ),
                    _f(
                        "missing_only",
                        "bool",
                        default=False,
                        description=(
                            "未翻訳 (tag, lang) ペアだけを 1 行 1 件で出力する (Issue #1211)。"
                            "出力行は text を埋めるだけで `translations add --file` に渡せる。"
                        ),
                    ),
                ),
            ),
        ),
        outputs=(
            _output(
                "MissingTranslationPairItem",
                (
                    _f("tag", "str"),
                    _f("tag_id", "int?"),
                    _f("lang", "ja | en"),
                    _f("text", "str", description="常に空文字。翻訳を埋めて add --file へ渡す。"),
                    _f("image_id", "int?", description="--image-ids 指定時のみ。"),
                ),
                description="--missing-only 指定時の item 行 (未翻訳ペア単位、Issue #1211)。",
            ),
            _output(
                "TagTranslationStatusItem",
                (
                    _f("tag", "str"),
                    _f("tag_id", "int?", description="null = 未解決 (tag DB 未登録)。"),
                    _f(
                        "translations",
                        "dict",
                        description=(
                            "`{ja,en: {candidates, preferred}}`。読みは ja/japanese・en/english を集約。"
                        ),
                    ),
                    _f("missing", "list[str]", description="訳が無い言語。"),
                ),
                description="--tags 指定時の item 行 (tag 単位)。",
            ),
            _output(
                "ImageTagTranslationStatusItem",
                (
                    _f("image_id", "int"),
                    _f(
                        "tags",
                        "list[dict]",
                        description="その画像のタグごとの TagTranslationStatusItem と同形式の配列。",
                    ),
                ),
                description="--image-ids 指定時の item 行 (画像単位のラッパー)。",
            ),
            _output(
                "TagsTranslationsShowResult",
                (
                    _f("target_tags", "int", description="対象タグ数。"),
                    _f("target_images", "int?", description="--image-ids 指定時のみ: 対象画像数。"),
                    _f(
                        "missing_pairs",
                        "int?",
                        description="--missing-only 指定時のみ: 未翻訳 (tag, lang) ペア数。",
                    ),
                ),
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "tags translations add": ToolSpec(
        name="tags translations add",
        path="tags translations add",
        summary="Add translations to tags (user DB overlay). Dry-run by default; --apply to write.",
        read_only=False,
        side_effects=("db_read", "db_write", "file_read"),
        inputs=(
            _input(
                "TagsTranslationsAddInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "tag",
                        "str",
                        description=(
                            "Target tag (--file と排他、単発時は --lang/--text と3点セット必須)。"
                            "tag_id 解決は tags add (Issue #1174) と同経路: "
                            "exact/alias は解決、真の新タグは --apply 時に user DB 登録、"
                            "typo/曖昧候補は候補提示でエラー (先に tags alias で確定)。"
                        ),
                    ),
                    _f("lang", "ja | en", description="書き込みは ja/en の一貫形。"),
                    _f("text", "str"),
                    _f(
                        "file",
                        "path",
                        description=(
                            "JSONL バッチ入力 (Issue #1211): 1 行 = "
                            '{"tag", "lang", "text"[, "preferred"]}。最大 100 行。'
                            "`translations show --missing-only` の出力行に text を埋めた形を受ける。"
                            "typo/曖昧・既存訳・登録失敗は per-item status で報告して続行する。"
                        ),
                    ),
                    _f("preferred", "bool", default=False, description="その言語の主訳にする。"),
                    _f("apply", "bool", default=False, description="Write to DB. Default is dry-run."),
                ),
            ),
        ),
        outputs=(
            _output(
                "TagsTranslationsAddItem",
                (
                    _f("tag", "str"),
                    _f("canonical_tag", "str?"),
                    _f("classification", "str"),
                    _f("tag_id", "int?"),
                    _f("language", "str"),
                    _f("translation", "str"),
                    _f("preferred", "bool"),
                    _f("registered_new_tag", "bool"),
                    _f(
                        "status",
                        "dry_run | changed | skipped_existing | skipped_candidates | skipped_invalid | error",
                        description=(
                            "skipped_* / error は --file バッチのみ (Issue #1211)。"
                            "skipped_existing = 同一訳が既に存在 (再実行が冪等)。"
                        ),
                    ),
                    _f("candidates", "list[str]?", description="skipped_candidates 時のみ: 類似候補。"),
                    _f("error", "str?", description="error 時のみ: 失敗理由。"),
                ),
                description="書き込みは user DB overlay のみ (base DB は不変)。タグ登録失敗 (tagdb #124 edge) は単発は DB_ERROR、バッチは per-item error で明示。",
            ),
            _output(
                "TagsTranslationsAddResult",
                (
                    _f("dry_run", "bool"),
                    _f("tag_id", "int?", description="単発 --tag 時のみ。"),
                    _f("language", "str?", description="単発 --tag 時のみ。"),
                    _f("total", "int?", description="--file バッチ時のみ: 入力行数。"),
                    _f("changed", "int?", description="--file バッチ時のみ: 書き込み件数。"),
                    _f(
                        "would_add",
                        "int?",
                        description="--file バッチ dry-run 時のみ: 書き込み見込み件数。",
                    ),
                    _f("skipped_existing", "int?", description="--file バッチ時のみ。"),
                    _f("skipped_candidates", "int?", description="--file バッチ時のみ。"),
                    _f("errors", "int?", description="--file バッチ時のみ。"),
                ),
                description="終端 result 行。既定は dry-run (dry_run=true) で書き込みなし。--file は既存 ok=true を維持するため errors と終了コードを確認: 部分成功3、全件失敗1、成功0。",
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "tags translations delete": ToolSpec(
        name="tags translations delete",
        path="tags translations delete",
        summary=(
            "Delete a user DB overlay translation (dry-run by default). Issue #1237. "
            "Only removes translations added via `translations add`; base-DB rows return not_found."
        ),
        read_only=False,
        side_effects=("db_read", "db_write"),
        inputs=(
            _input(
                "TagsTranslationsDeleteInput",
                (
                    _f("tag", "str", required=True, description="Target canonical tag (positional)."),
                    _f("lang", "ja | en", required=True, description="Positional."),
                    _f(
                        "text",
                        "str",
                        required=True,
                        description="Exact translation text to delete (positional).",
                    ),
                    _f("project", "str", required=True),
                    _f("apply", "bool", default=False, description="Write to DB. Default is dry-run."),
                ),
            ),
        ),
        outputs=(
            _output(
                "TagsTranslationsDeleteItem",
                (
                    _f("tag", "str"),
                    _f("tag_id", "int"),
                    _f("language", "str"),
                    _f("translation", "str"),
                    _f(
                        "status",
                        "dry_run | changed | not_found",
                        description=(
                            "not_found = user overlay に該当行が無かった (base DB 由来、または"
                            "既に無い)。base DB 由来の訳は削除できない (`translations suppress` を使う)。"
                        ),
                    ),
                ),
            ),
            _output(
                "TagsTranslationsDeleteResult",
                (
                    _f("dry_run", "bool"),
                    _f("tag_id", "int"),
                    _f("language", "str"),
                    _f("deleted", "bool", description="実際に削除できたか (dry-run 時は常に false)。"),
                ),
                description="既定は dry-run (dry_run=true) で書き込みなし。",
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "tags translations suppress": ToolSpec(
        name="tags translations suppress",
        path="tags translations suppress",
        summary=(
            "Hide a translation from merged display via tombstone (dry-run by default). Issue #1237. "
            "Base DB is not modified; use for base-DB-origin mistranslations that cannot be deleted."
        ),
        read_only=False,
        side_effects=("db_read", "db_write"),
        inputs=(
            _input(
                "TagsTranslationsSuppressInput",
                (
                    _f("tag", "str", required=True, description="Target canonical tag (positional)."),
                    _f("lang", "ja | en", required=True, description="Positional."),
                    _f(
                        "text",
                        "str",
                        required=True,
                        description="Exact translation text to suppress (positional).",
                    ),
                    _f("project", "str", required=True),
                    _f("apply", "bool", default=False, description="Write to DB. Default is dry-run."),
                ),
            ),
        ),
        outputs=(
            _output(
                "TagsTranslationsSuppressItem",
                (
                    _f("tag", "str"),
                    _f("tag_id", "int"),
                    _f("language", "str"),
                    _f("translation", "str"),
                    _f("status", "dry_run | changed"),
                ),
            ),
            _output(
                "TagsTranslationsSuppressResult",
                (
                    _f("dry_run", "bool"),
                    _f("tag_id", "int"),
                    _f("language", "str"),
                ),
                description="既定は dry-run (dry_run=true) で書き込みなし。重複 suppress は冪等。",
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "tags translations unsuppress": ToolSpec(
        name="tags translations unsuppress",
        path="tags translations unsuppress",
        summary="Remove a suppress tombstone (dry-run by default). Issue #1237.",
        read_only=False,
        side_effects=("db_read", "db_write"),
        inputs=(
            _input(
                "TagsTranslationsUnsuppressInput",
                (
                    _f("tag", "str", required=True, description="Target canonical tag (positional)."),
                    _f("lang", "ja | en", required=True, description="Positional."),
                    _f(
                        "text",
                        "str",
                        required=True,
                        description="Exact translation text to unsuppress (positional).",
                    ),
                    _f("project", "str", required=True),
                    _f("apply", "bool", default=False, description="Write to DB. Default is dry-run."),
                ),
            ),
        ),
        outputs=(
            _output(
                "TagsTranslationsUnsuppressItem",
                (
                    _f("tag", "str"),
                    _f("tag_id", "int"),
                    _f("language", "str"),
                    _f("translation", "str"),
                    _f(
                        "status",
                        "dry_run | changed | not_found",
                        description="not_found = tombstone が元々無かった。",
                    ),
                ),
            ),
            _output(
                "TagsTranslationsUnsuppressResult",
                (
                    _f("dry_run", "bool"),
                    _f("tag_id", "int"),
                    _f("language", "str"),
                    _f("removed", "bool", description="実際に tombstone を削除できたか。"),
                ),
                description="既定は dry-run (dry_run=true) で書き込みなし。",
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "tags alias": ToolSpec(
        name="tags alias",
        path="tags alias",
        summary="Record a typo → preferred-tag alias in the user DB. Dry-run by default.",
        read_only=False,
        side_effects=("db_read", "db_write"),
        inputs=(
            _input(
                "TagsAliasInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "from",
                        "str",
                        required=True,
                        description=(
                            "Alias source (typo 等)。既存タグの付け替えは拒否。"
                            "既に同じ preferred へ解決される場合は no-op。"
                        ),
                    ),
                    _f(
                        "to",
                        "str",
                        required=True,
                        description="解決先 preferred タグ (tag DB に存在必須)。",
                    ),
                    _f("apply", "bool", default=False, description="Write to DB. Default is dry-run."),
                ),
            ),
        ),
        outputs=(
            _output(
                "TagsAliasResult",
                (
                    _f("dry_run", "bool", description="既定は dry-run (true) で書き込みなし。"),
                    _f("from_tag", "str"),
                    _f("to_tag", "str"),
                    _f("alias_tag_id", "int?"),
                    _f("status", "dry_run | changed | noop"),
                ),
                description="書き込みは user DB overlay のみ。no-op 経路 (既に同じ preferred へ解決) も同形。",
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "models refresh": ToolSpec(
        name="models refresh",
        path="models refresh",
        summary="Refresh available WebAPI model metadata and sync it into the DB.",
        read_only=False,
        side_effects=("network", "db_write", "db_read"),
        inputs=(_input("ModelsRefreshInput", (_f("project", "str?"),)),),
        outputs=(
            _output(
                "ModelsRefreshResult",
                (_f("discovered", "int"), _f("summary", "str")),
                schema=ModelsRefreshResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "models list": ToolSpec(
        name="models list",
        path="models list",
        summary="List available annotator models.",
        read_only=True,
        side_effects=("db_read", "file_read"),
        inputs=(
            _input(
                "ModelsListInput",
                (
                    _f("include_deprecated", "bool", default=False),
                    _f("type", "all|webapi|local", default="all"),
                    _f("category", "all|tagger|scorer|captioner|vision|rating", default="all"),
                    _f("route", "auto|direct|openrouter|all?"),
                    _f("show_unavailable", "bool", default=False),
                ),
            ),
        ),
        outputs=(
            _output(
                "ModelsListItem",
                (
                    _f("provider", "str"),
                    _f("route", "str"),
                    _f("litellm_id", "str"),
                    _f("type", "webapi|local"),
                    _f("category", "str"),
                    _f("available", "bool"),
                    _f("deprecated", "bool"),
                ),
                schema=ModelsListItem,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "batch submit": ToolSpec(
        name="batch submit",
        path="batch submit",
        summary="Submit registered images to a provider batch job.",
        read_only=False,
        side_effects=("db_read", "db_write", "network"),
        inputs=(
            _input(
                "BatchSubmitInput",
                (
                    _f("project", "str", required=True),
                    _f("model", "str", required=True),
                    _f(
                        "image_ids",
                        "csv[int]",
                        description="Comma-separated image IDs, exclusive with image_ids_file.",
                    ),
                    _f(
                        "image_ids_file",
                        "path?",
                        description="UTF-8 newline/comma IDs; max 100,000; exclusive with image_ids. Entire input validated before sending; jobs split at provider limit 500.",
                    ),
                    _f("resolution", "int?"),
                    _f("provider", "openai|anthropic?"),
                    _f("endpoint", "str?"),
                    _f("prompt_profile", "str", default="default"),
                    _f("description", "str?"),
                    _f("task_type", "annotation|rating_preflight", default="annotation"),
                ),
                schema=BatchSubmitInput,
            ),
        ),
        outputs=(
            _output(
                "BatchSubmissionItem",
                (
                    _f("type", "batch_submission"),
                    _f("status", "submitted|failed|unsubmitted"),
                    _f(
                        "image_ids",
                        "list[int]",
                        description="At most 500 IDs assigned to this job/attempt.",
                    ),
                    _f("job_id", "int?"),
                    _f("reason", "str?"),
                ),
                schema=BatchSubmissionItem,
            ),
            _output(
                "BatchJobResult",
                (
                    _f("status", "success|partial_success|failed"),
                    _f("job_ids", "list[int]"),
                    _f("submitted", "int"),
                    _f("failed", "int"),
                    _f("unsubmitted", "int"),
                    _f("job_id", "int?"),
                    _f("job", "dict?"),
                ),
                schema=BatchJobResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "batch list": ToolSpec(
        name="batch list",
        path="batch list",
        summary="List persisted provider batch jobs.",
        read_only=True,
        side_effects=("db_read",),
        inputs=(
            _input(
                "BatchListInput",
                (
                    _f("project", "str", required=True),
                    _f("provider", "str?"),
                    _f("status", "str?"),
                    _f("limit", "int[1,1000]", default=100),
                    _f("offset", "int>=0", default=0),
                ),
            ),
        ),
        outputs=(
            _output(
                "ProviderBatchJob",
                (
                    _f("id", "int"),
                    _f("provider", "str"),
                    _f("provider_job_id", "str?"),
                    _f("status", "str"),
                    _f("provider_status", "str?"),
                    _f("endpoint", "str?"),
                    _f("model_id", "int?"),
                    _f("request_count", "int"),
                    _f("succeeded_count", "int"),
                    _f("failed_count", "int"),
                    _f("canceled_count", "int"),
                    _f("expired_count", "int"),
                    _f("submitted_at", "str?"),
                    _f("completed_at", "str?"),
                    _f("canceled_at", "str?"),
                    _f("expires_at", "str?"),
                    _f("imported_at", "str?"),
                ),
                schema=ProviderBatchJob,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "batch status": ToolSpec(
        name="batch status",
        path="batch status",
        summary=(
            "Show provider batch job status. Pass --items to list per-image items "
            "(custom_id, image_id, model_id, task_type, status, error_type); "
            "useful for auditing duplicate rating_preflight submissions."
        ),
        read_only=False,
        side_effects=("db_read", "db_write", "network"),
        inputs=(
            _input(
                "BatchStatusInput",
                (
                    _f("job_id", "int", required=True),
                    _f("project", "str", required=True),
                    _f("refresh", "bool", default=True),
                    _f(
                        "items",
                        "bool",
                        default=False,
                        description=(
                            "Emit ProviderBatchItemRecord item rows before the result. "
                            "Use to inspect per-image item state or detect duplicate submissions."
                        ),
                    ),
                    _f(
                        "limit",
                        "int[1,500]",
                        default=500,
                        description="Page size for items query (only when --items is set).",
                    ),
                    _f(
                        "offset",
                        "int>=0",
                        default=0,
                        description="Rows to skip in items query (only when --items is set).",
                    ),
                    _f(
                        "item_status",
                        "str?",
                        description="Filter items by status when --items is set (e.g. succeeded, failed).",
                    ),
                ),
            ),
        ),
        outputs=(
            _output(
                "ProviderBatchItemRecord",
                (
                    _f("id", "int"),
                    _f("job_id", "int"),
                    _f("custom_id", "str"),
                    _f("image_id", "int?"),
                    _f("model_id", "int?"),
                    _f("task_type", "str?"),
                    _f("status", "str"),
                    _f("error_type", "str?"),
                    _f("error_message", "str?"),
                ),
                description="Emitted per item when --items is set. Precedes the BatchStatusResult row.",
                schema=ProviderBatchItemRecord,
            ),
            _output(
                "BatchStatusResult",
                (
                    _f("job", "ProviderBatchJob"),
                    _f(
                        "items_count",
                        "int?",
                        description="Number of item rows emitted (null when --items is not set).",
                    ),
                    _f("items_limit", "int?"),
                    _f("items_offset", "int?"),
                    _f("items_has_more", "bool?"),
                ),
                schema=BatchStatusResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "batch cancel": ToolSpec(
        name="batch cancel",
        path="batch cancel",
        summary="Cancel a provider batch job.",
        read_only=False,
        side_effects=("db_read", "db_write", "network"),
        inputs=(
            _input(
                "BatchCancelInput",
                (_f("job_id", "int", required=True), _f("project", "str", required=True)),
            ),
        ),
        outputs=(
            _output("BatchJobResult", (_f("job_id", "int"), _f("job", "dict?")), schema=BatchJobResult),
        ),
        errors=(ERROR_MODEL,),
    ),
    "batch fetch": ToolSpec(
        name="batch fetch",
        path="batch fetch",
        summary="Fetch normalized provider batch results and artifacts.",
        read_only=False,
        side_effects=("db_read", "db_write", "file_write", "network"),
        inputs=(
            _input(
                "BatchFetchInput",
                (
                    _f("job_id", "int", required=True),
                    _f("project", "str", required=True),
                    _f("output_dir", "path?"),
                ),
            ),
        ),
        outputs=(
            _output(
                "BatchFetchResult",
                (
                    _f("job_id", "int"),
                    _f("provider_status", "str?"),
                    _f("items", "int"),
                    _f("succeeded", "int"),
                    _f("failed", "int"),
                    _f("artifacts", "list[dict]"),
                ),
                schema=BatchFetchResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "batch import": ToolSpec(
        name="batch import",
        path="batch import",
        summary="Fetch and import provider batch results into annotations.",
        read_only=False,
        side_effects=("db_read", "db_write", "file_write", "network"),
        inputs=(
            _input(
                "BatchImportInput",
                (
                    _f("job_id", "int", required=True),
                    _f("project", "str", required=True),
                    _f("output_dir", "path?"),
                ),
            ),
        ),
        outputs=(
            _output(
                "BatchImportResult",
                (
                    _f("ok", "bool"),
                    _f(
                        "status",
                        "Literal[success, partial_success, failed]",
                        default="success",
                        description="Partial success returns ok=false and exit 3; total failure exits 1; normal skip/empty exits 0.",
                    ),
                    _f("incomplete", "bool", default=False),
                    _f("already_imported", "int", default=0),
                    _f("non_importable", "int", default=0),
                    _f("save_skipped", "int", default=0),
                    _f("missing_custom_ids", "list[str]"),
                    _f("failed_custom_ids", "list[str]"),
                    _f("error_details", "list[str]"),
                    _f("hint", "str?"),
                    _f("ratings_saved", "int?"),
                    _f("rating_breakdown", "dict[str, int]?"),
                    _f("job_id", "int?"),
                    _f("imported", "int"),
                    _f("skipped", "int"),
                    _f("errors", "int"),
                    _f("total", "int"),
                    _f("job_imported", "bool"),
                ),
                schema=BatchImportResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "images duplicates": ToolSpec(
        name="images duplicates",
        path="images duplicates",
        summary="Read-only duplicate candidates from saved 64-bit pHashes, capped at 10,000 project images. See [duplicate report](cli-duplicate-report.md).",
        read_only=True,
        side_effects=("db_read",),
        inputs=(
            _input(
                "DuplicateReportInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "max_distance",
                        "int[0,64]",
                        default=4,
                        description="Maximum Hamming distance of connecting pairs; cluster endpoints may exceed this threshold.",
                    ),
                    _f(
                        "limit",
                        "int[1,500]?",
                        default=None,
                        description="Output cap for clusters and members; omitted means 100, and any explicit value is rejected with --representatives. Detection and counts cover the complete bounded project.",
                    ),
                    _f(
                        "representatives",
                        "bool",
                        default=False,
                        description=(
                            "Output only one representative for every cluster (largest width*height, ties by smallest image_id; "
                            "singletons excluded). Plain mode prints one image ID per line for `review run --image-ids-file`; "
                            "JSONL items use DuplicateRepresentativeItem. Reference only; not evidence for other images."
                        ),
                    ),
                ),
            ),
        ),
        outputs=(
            _output("DuplicateClusterItem", (), schema=DuplicateClusterItem),
            _output("DuplicateRepresentativeItem", (), schema=DuplicateRepresentativeItem),
            _output("DuplicateReportResult", (), schema=DuplicateReportResult),
            _output("DuplicateRepresentativeResult", (), schema=DuplicateRepresentativeResult),
        ),
        errors=(ERROR_MODEL,),
    ),
    "tags health": ToolSpec(
        name="tags health",
        path="tags health",
        summary="Read-only tag frequencies, variant suggestions and explicitly expected missing tags. See [tag health](cli-tag-health.md).",
        read_only=True,
        side_effects=("db_read",),
        inputs=(
            _input(
                "TagHealthInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "expected_tag",
                        "list[str]?",
                        description="Explicit tags expected on every image; repeat the option. No implicit expectations.",
                    ),
                    _f(
                        "limit",
                        "int[1,500]",
                        default=100,
                        description="Maximum rows per section and IDs per missing-tag sample; counts cover all images.",
                    ),
                ),
            ),
        ),
        outputs=(
            _output("TagHealthFrequencyItem", (), schema=TagHealthFrequencyItem),
            _output("TagHealthVariantItem", (), schema=TagHealthVariantItem),
            _output("TagHealthMissingItem", (), schema=TagHealthMissingItem),
            _output("TagHealthResult", (), schema=TagHealthResult),
        ),
        errors=(ERROR_MODEL,),
    ),
    "maintenance check": ToolSpec(
        name="maintenance check",
        path="maintenance check",
        summary=(
            "Read-only provider batch DB consistency, missing image file, and optional remote "
            "provider status checks (`--scope provider`); no repair. See [DB maintenance check](cli-maintenance-check.md)."
        ),
        read_only=True,
        side_effects=("db_read", "network"),
        inputs=(
            _input(
                "MaintenanceCheckInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "scope",
                        "list[str]?",
                        description="Repeat for several scopes: batch, files, provider. Default runs batch and files.",
                    ),
                    _f(
                        "limit",
                        "int[1,500]",
                        default=100,
                        description="Maximum IDs per check; counts cover the whole project.",
                    ),
                ),
            ),
        ),
        outputs=(
            _output("MaintenanceCheckItem", (), schema=MaintenanceCheckItem),
            _output("MaintenanceCheckResult", (), schema=MaintenanceCheckResult),
        ),
        errors=(ERROR_MODEL,),
    ),
    "errors list": ToolSpec(
        name="errors list",
        path="errors list",
        summary="List error records. Default: unresolved only.",
        read_only=True,
        side_effects=("db_read",),
        inputs=(
            _input(
                "ErrorsListInput",
                (
                    _f("project", "str", required=True),
                    _f(
                        "operation",
                        "str?",
                        description="Filter by operation_type (search/registration/annotation)",
                    ),
                    _f("error_type", "str?", description="Filter by error_type"),
                    _f("message_contains", "str?", description="Partial match on error_message"),
                    _f("all", "bool", default=False, description="Include resolved records"),
                    _f("limit", "int[0,500]", default=50, description="Max records; 0 returns no records"),
                    _f("offset", "int>=0", default=0),
                ),
                schema=ErrorsListInput,
            ),
        ),
        outputs=(
            _output(
                "ErrorRecordItem",
                (
                    _f("id", "int"),
                    _f("operation_type", "str"),
                    _f("error_type", "str"),
                    _f("error_message", "str"),
                    _f("model_name", "str?"),
                    _f("resolved_at", "str?"),
                    _f("created_at", "str?"),
                ),
                schema=ErrorRecordItem,
            ),
            _output(
                "ErrorListResult",
                (_f("count", "int"),),
                schema=ErrorListResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "errors get": ToolSpec(
        name="errors get",
        path="errors get",
        summary=(
            "Get a single error record by ID (full detail). "
            "`list` は error_message を切り詰め stack_trace / file_path / image_id を省くため、"
            "1 件の全容を確認するには本コマンドを使う。"
        ),
        read_only=True,
        side_effects=("db_read",),
        inputs=(
            _input(
                "ErrorsGetInput",
                (
                    _f(
                        "error_id",
                        "int",
                        required=True,
                        description="Error record ID to retrieve (positional).",
                    ),
                    _f("project", "str", required=True),
                ),
            ),
        ),
        outputs=(
            _output(
                "ErrorRecordDetailItem",
                (
                    _f("id", "int"),
                    _f("image_id", "int?"),
                    _f("operation_type", "str"),
                    _f("error_type", "str"),
                    _f("error_message", "str"),
                    _f("stack_trace", "str?"),
                    _f("file_path", "str?"),
                    _f("model_name", "str?"),
                    _f("resolved_at", "str?"),
                    _f("created_at", "str?"),
                ),
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
    "errors resolve": ToolSpec(
        name="errors resolve",
        path="errors resolve",
        summary="Mark error records as resolved. Use --dry-run to preview.",
        read_only=False,
        side_effects=("db_read", "db_write"),
        inputs=(
            _input(
                "ErrorsResolveInput",
                (
                    _f("project", "str", required=True),
                    _f("ids", "csv[int]?", description="Comma-separated error record IDs"),
                    _f("operation", "str?", description="Bulk-resolve by operation_type"),
                    _f("error_type", "str?", description="Bulk-resolve by error_type"),
                    _f(
                        "message_contains",
                        "str?",
                        description="Bulk-resolve by partial message match",
                    ),
                    _f("dry_run", "bool", default=False, description="Preview count without writing"),
                ),
            ),
        ),
        outputs=(
            _output(
                "ErrorsResolveResult",
                (
                    _f("ok", "bool"),
                    _f(
                        "status",
                        "Literal[success, partial_success, failed]",
                        default="success",
                        description="Partial success returns ok=false and exit 3; total failure exits 1; normal skip/empty exits 0.",
                    ),
                    _f("requested", "int?"),
                    _f("resolved", "int"),
                    _f("dry_run", "bool"),
                ),
                schema=ErrorsResolveResult,
            ),
        ),
        errors=(ERROR_MODEL,),
    ),
}


def iter_tool_specs() -> tuple[ToolSpec, ...]:
    """Return all command specs in stable path order."""
    return tuple(_resolved_tool_specs()[path] for path in sorted(TOOL_SPECS))


def get_tool_spec(path: str) -> ToolSpec:
    """Resolve a space-separated command path."""
    normalized = " ".join(path.split())
    try:
        return _resolved_tool_specs()[normalized]
    except KeyError as exc:
        known = ", ".join(sorted(TOOL_SPECS))
        raise ValueError(f"Unknown command path: {path!r}. Known commands: {known}") from exc


def emit_list_commands() -> None:
    """Emit one ``item(type=tool)`` row per command and a terminal result row."""
    specs = iter_tool_specs()
    for spec in specs:
        emit_item(spec.tool_payload())
    emit_result(f"{len(specs)} command(s)", count=len(specs), excluded_commands=INTROSPECTION_EXCLUSIONS)


def emit_describe(command: str, schema: SchemaMode = "compact") -> None:
    """Emit command metadata in compact or JSON Schema mode."""
    spec = get_tool_spec(command)
    emit_item(spec.tool_payload())

    item_count = 1
    if schema == "json_schema":
        seen: set[str] = set()
        for model in (get_global_options(), *spec.inputs, *spec.outputs, *spec.errors):
            payload = model.schema_payload(spec.path)
            if payload is None or payload["name"] in seen:
                continue
            seen.add(payload["name"])
            emit_item(payload)
            item_count += 1
    else:
        for model in (get_global_options(), *spec.inputs, *spec.outputs, *spec.errors):
            emit_item(model.compact_payload(spec.path))
            item_count += 1

    emit_result(f"Description for {spec.path}", command=spec.path, count=item_count, schema=schema)


INTROSPECTION_EXCLUSIONS = {
    "describe": "Self-description command; excluded from the operational command catalog.",
    "list-commands": "Catalog discovery command; excluded from its own operational command catalog.",
    "dataset import": "Kohya dataset command; ToolSpec catalog entry pending (Issue #1410).",
    "dataset export": "Kohya dataset command; ToolSpec catalog entry pending (Issue #1410).",
    "dataset show": "Kohya dataset command; ToolSpec catalog entry pending (Issue #1410).",
    "dataset diff": "Kohya dataset command; ToolSpec catalog entry pending (Issue #1410).",
    "dataset copy-tags": "Kohya dataset command; ToolSpec catalog entry pending (Issue #1410).",
    "dataset revoke-tags": "Kohya dataset command; ToolSpec catalog entry pending (Issue #1410).",
    "dataset resolve-tag-ids": "Kohya dataset command; ToolSpec catalog entry pending (Issue #1410).",
    "dataset resync-tags": "Kohya dataset command; ToolSpec catalog entry pending (Issue #1410).",
    "dataset usage": "Kohya dataset command; ToolSpec catalog entry pending (Issue #1410).",
    "dataset build-version": "Cross-project dataset command; ToolSpec catalog entry pending (Issue #1661).",
    "dataset origins": "Cross-project dataset command; ToolSpec catalog entry pending (Issue #1661).",
    "images search-projects": "Cross-project image command; ToolSpec catalog entry pending (Issue #1661).",
    "images copy": "Cross-project image command; ToolSpec catalog entry pending (Issue #1661).",
    "images origins": "Cross-project image command; ToolSpec catalog entry pending (Issue #1661).",
    "project merge": "Project merge command; ToolSpec catalog entry pending (Issue #1660).",
    "project merge-show": "Project merge command; ToolSpec catalog entry pending (Issue #1660).",
}


@lru_cache(maxsize=1)
def get_global_options() -> ModelSpec:
    from lorairo.cli.introspection_schema import command_tree, input_model

    root, _ = command_tree()
    schema = input_model(
        "GlobalOptions",
        root,
        {item.name: item.description for item in GLOBAL_OPTIONS.fields},
        path="",
    )
    return replace(GLOBAL_OPTIONS, schema_model=schema)


@lru_cache(maxsize=1)
def _resolved_tool_specs() -> dict[str, ToolSpec]:
    """Connect all models lazily, after Typer finishes registering the command tree."""
    from lorairo.cli.introspection_outputs import OUTPUT_MODELS
    from lorairo.cli.introspection_schema import command_tree, input_model

    _, leaves = command_tree()
    terminal_models = {
        "project list": "ProjectListResult",
        "batch list": "BatchListResult",
        "models list": "ModelsListResult",
        "errors get": "ErrorsGetResult",
    }
    resolved = {}
    for path, spec in TOOL_SPECS.items():
        inputs = list(spec.inputs)
        if inputs:
            primary = inputs[0]
            schema = input_model(
                primary.name,
                leaves[path],
                {item.name: item.description for item in primary.fields},
                path=path,
            )
            inputs[0] = replace(primary, schema_model=schema)
        elif leaves[path].params:
            raise ValueError(f"Command input model missing: {path}")
        outputs = [
            replace(model, schema_model=model.schema_model or OUTPUT_MODELS.get(model.name))
            for model in spec.outputs
        ]
        if path in terminal_models:
            name = terminal_models[path]
            outputs.append(_output(name, (), schema=OUTPUT_MODELS[name]))
        for model in (*inputs, *outputs, *spec.errors):
            if model.schema_model is None:
                raise ValueError(f"Missing schema for {path}: {model.name}")
        resolved[path] = replace(spec, inputs=tuple(inputs), outputs=tuple(outputs))
    return resolved

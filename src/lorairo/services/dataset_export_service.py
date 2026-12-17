"""Dataset Export Service for LoRA training compatible formats.

Provides functionality to export database information as training datasets
compatible with kohya-ss/sd-scripts requirements.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from genai_tag_db_tools import convert_tags, get_preferred_translations_batch, search_tags_batch
from genai_tag_db_tools.db.schema import USER_TAG_ID_OFFSET
from loguru import logger
from sqlalchemy.exc import SQLAlchemyError

from ..database.access_policy import is_read_only, read_only_scope
from ..database.db_core import resolve_stored_path
from ..database.db_manager import ImageDatabaseManager
from ..database.filter_criteria import ImageFilterCriteria
from ..domain.quality_tag import ScoreLabelSource, prepend_quality_tag, resolve_quality_tag
from ..domain.tag_source import TagSource, filter_tags_by_source
from ..filesystem import FileSystemManager
from ..utils.language_keys import canonical_language_key, translation_for_language
from .caption_batch_edit import resolve_export_caption
from .configuration_service import ConfigurationService
from .export_overlay import ExportOverlayPlan, apply_overlay
from .search_criteria_processor import SearchCriteriaProcessor

if TYPE_CHECKING:
    from genai_tag_db_tools.db.repository import MergedTagReader

# ADR 0068 Phase 3: 学習 export のデフォルト target format
_DEFAULT_EXPORT_TAG_FORMAT = "danbooru"
# 複数候補形式の区切り行。kohya sd-scripts は行頭一致で判定し、`#` 以降をコメントとして扱う。
CAPTION_CANDIDATE_SEPARATOR = "---===---"
_CANONICAL_TAG_LANGUAGE = "canonical"
_EXPORT_TRANSLATION_CACHE_IMAGES = 500


@dataclass
class ExportResult:
    """Track this operation's completed formats, artifacts and per-image failures.

    Existing files are overwritten by the writers; files from previous operations
    are never counted as successes and are not removed on failure.
    """

    image_ids: list[int]
    completed: dict[int, set[str]] = field(default_factory=dict)
    artifacts: dict[int, list[str]] = field(default_factory=dict)
    failures: dict[int, list[dict[str, str]]] = field(default_factory=dict)
    quality_tag_model: str | None = None
    quality_tag_missing_ids: list[int] = field(default_factory=list)
    _destination_owners: dict[Path, int] = field(default_factory=dict, repr=False)
    _colliding_ids: set[int] = field(default_factory=set, repr=False)

    def __post_init__(self) -> None:
        self.image_ids = list(dict.fromkeys(self.image_ids))

    def fail(self, image_id: int, stage: str, reason: str, message: str) -> None:
        """Record an unsuccessful image without losing earlier artifacts."""
        self.failures.setdefault(image_id, []).append(
            {"stage": stage, "reason": reason, "message": message}
        )

    def record_artifact(self, image_id: int, path: Path) -> None:
        """Record a file only after its writer has completed."""
        paths = self.artifacts.setdefault(image_id, [])
        if str(path) not in paths:
            paths.append(str(path))

    def reserve_destinations(self, image_id: int, paths: list[Path], stage: str) -> bool:
        """Reserve one image's filename group before any writes, across format passes."""
        if image_id in self._colliding_ids:
            return False
        destinations = [path.resolve() for path in paths]
        for path in destinations:
            owner = self._destination_owners.get(path)
            if owner is not None and owner != image_id:
                self.fail(
                    image_id,
                    stage,
                    "output_path_collision",
                    f"Output path is already reserved by image {owner}: {path}",
                )
                self._colliding_ids.add(image_id)
                return False
        self._destination_owners.update(dict.fromkeys(destinations, image_id))
        return True

    def summary(self, required_formats: set[str] | None = None) -> dict[str, Any]:
        """Return counts and retry evidence for the operation."""
        expected_formats = required_formats or {"txt", "json"}
        exported_ids = [
            image_id
            for image_id in self.image_ids
            if expected_formats.issubset(self.completed.get(image_id, set()))
            and image_id not in self.failures
        ]
        exported_id_set = set(exported_ids)
        failed_ids = [image_id for image_id in self.image_ids if image_id not in exported_id_set]
        skipped_ids = [
            image_id
            for image_id in failed_ids
            if self.failures.get(image_id)
            and all(
                error["reason"] in {"image_not_found", "processed_image_missing"}
                for error in self.failures[image_id]
            )
        ]
        result: dict[str, Any] = {
            "ok": not failed_ids,
            "status": "success" if not failed_ids else "partial_success" if exported_ids else "failed",
            "requested": len(self.image_ids),
            "exported": len(exported_ids),
            "skipped": len(skipped_ids),
            "failed": len(failed_ids) - len(skipped_ids),
            "exported_ids": exported_ids,
            "failed_ids": failed_ids,
            "error_details": [
                {
                    "image_id": image_id,
                    "errors": self.failures.get(image_id, []),
                    "completed_formats": sorted(self.completed.get(image_id, set())),
                    "output_files": self.artifacts.get(image_id, []),
                }
                for image_id in failed_ids
            ],
        }
        if self.quality_tag_model is not None:
            result["quality_tag_model"] = self.quality_tag_model
            result["quality_tag_missing_ids"] = list(self.quality_tag_missing_ids)
        return result


@dataclass
class ExportPreview:
    """Read-only export plan; ready inputs are not evidence of completed writes."""

    report: ExportResult
    manifest: list[dict[str, Any]]
    metadata_files: list[str]

    def summary(self) -> dict[str, Any]:
        """Expose planning outcomes without claiming that files were exported."""
        summary = self.report.summary()
        summary["dry_run"] = True
        summary["would_export"] = summary.pop("exported")
        summary["ready_ids"] = summary.pop("exported_ids")
        summary["metadata_files"] = self.metadata_files
        summary["error_details"] = [
            {"image_id": item["image_id"], "errors": item["errors"]} for item in summary["error_details"]
        ]
        return summary


class DatasetExportService:
    """Service for exporting training datasets compatible with kohya-ss/sd-scripts.

    Handles the conversion of database information into LoRA training formats:
    - TXT format: Tags and captions as separate text files
    - JSON format: Metadata format for kohya-ss compatibility

    Uses processed images at specified resolutions instead of original images.
    """

    def __init__(
        self,
        config_service: ConfigurationService,
        file_system_manager: FileSystemManager,
        db_manager: ImageDatabaseManager,
        search_processor: SearchCriteriaProcessor,
    ) -> None:
        """Initialize DatasetExportService.

        Args:
            config_service: Configuration service for export settings
            file_system_manager: File system operations manager
            db_manager: Database manager for image data access
            search_processor: Search and filtering processor
        """
        self.config_service = config_service
        self.file_system_manager = file_system_manager
        self.db_manager = db_manager
        self.search_processor = search_processor
        logger.debug("DatasetExportService initialized")

    def export_dataset_all_formats(
        self,
        image_ids: list[int],
        output_path: Path,
        resolution: int = 512,
        *,
        tag_format: str = _DEFAULT_EXPORT_TAG_FORMAT,
        overlay_plan: ExportOverlayPlan | None = None,
        tag_languages: list[str] | None = None,
        quality_tag_model: str | None = None,
    ) -> ExportResult:
        """Export TXT, caption and JSON with one input read and copy per destination.

        Input records are processed one at a time. Translation caches are discarded
        every 500 images; the existing final JSON output document is shared rather
        than fetching and normalizing its records a second time.
        """
        if not image_ids:
            raise ValueError("image_ids list cannot be empty")
        quality_tag_model = quality_tag_model or None
        language_roots = self._resolve_language_output_roots(output_path, tag_languages)
        report = ExportResult(image_ids, quality_tag_model=quality_tag_model)
        metadata_by_language: dict[str, dict[str, dict[str, Any]]] = {
            language: {} for language, _ in language_roots
        }
        staged_ids_by_language: dict[str, set[int]] = {language: set() for language, _ in language_roots}
        try:
            for _, root in language_roots:
                root.mkdir(parents=True, exist_ok=True)
            reader = self._get_export_reader()
        except Exception as exc:
            for image_id in report.image_ids:
                report.fail(image_id, "setup", "export_error", str(exc))
            return report
        for offset in range(0, len(report.image_ids), _EXPORT_TRANSLATION_CACHE_IMAGES):
            translation_cache: dict[str, dict[str, str]] = {language: {} for language, _ in language_roots}
            for image_id in report.image_ids[offset : offset + _EXPORT_TRANSLATION_CACHE_IMAGES]:
                try:
                    planned = self._prepare_all_formats_record(
                        image_id, resolution, language_roots, report, tag_format, reader, overlay_plan
                    )
                    if planned is None:
                        continue
                    source, data, canonical_tags, captions = planned
                    self._export_all_record(
                        image_id,
                        source,
                        data,
                        canonical_tags,
                        captions,
                        language_roots,
                        reader,
                        translation_cache,
                        metadata_by_language,
                        staged_ids_by_language,
                        report,
                        quality_tag_model=quality_tag_model,
                    )
                except Exception as exc:
                    report.fail(image_id, "input", "export_error", str(exc))
        self._write_metadata_files(
            language_roots, "metadata.json", metadata_by_language, staged_ids_by_language, report, True
        )
        return report

    def _prepare_all_formats_record(
        self,
        image_id: int,
        resolution: int,
        language_roots: list[tuple[str, Path]],
        report: ExportResult,
        tag_format: str,
        reader: "MergedTagReader | None",
        overlay_plan: ExportOverlayPlan | None,
    ) -> tuple[Path, dict[str, Any], list[str], str] | None:
        """Share selection, tags, captions and path ownership between preview and writes."""
        export_input = self._get_export_input(image_id, resolution, report, "input", True)
        if export_input is None:
            return None
        source, data = export_input
        canonical_tags = self._build_export_tag_list(
            [tag["tag"] for tag in self._resolve_export_tags(data["tags"])],
            image_id,
            tag_format,
            reader,
            overlay_plan,
        )
        caption = self._resolve_export_caption(data["captions"])
        captions = caption["caption"] if caption else ""
        if not self._reserve_export_destinations(
            image_id, source, language_roots, report, "all", bool(captions)
        ):
            return None
        return source, data, canonical_tags, captions

    def preview_dataset_all_formats(
        self,
        image_ids: list[int],
        output_path: Path,
        resolution: int = 512,
        *,
        tag_format: str = _DEFAULT_EXPORT_TAG_FORMAT,
        overlay_plan: ExportOverlayPlan | None = None,
        tag_languages: list[str] | None = None,
    ) -> ExportPreview:
        """Plan the real all-format export without creating output or preparing databases.

        Permission failures, source changes and races after planning remain possible.
        A ready image means its inputs and destination names are valid now, not that
        any output has been written. Existing destination files are not modified.
        """
        if not image_ids:
            raise ValueError("image_ids list cannot be empty")
        language_roots = self._resolve_language_output_roots(output_path, tag_languages)
        report = ExportResult(image_ids)
        preview = ExportPreview(report, [], [str(root / "metadata.json") for _, root in language_roots])
        with read_only_scope():
            try:
                reader = self._get_export_reader()
            except Exception as exc:
                # Strict preparation failures must remain structured preconditions.
                from lorairo.public_api.exceptions import ReadOnlyPreconditionError

                if isinstance(exc, ReadOnlyPreconditionError):
                    raise
                for image_id in report.image_ids:
                    report.fail(image_id, "setup", "export_error", str(exc))
                return preview
            for offset in range(0, len(report.image_ids), _EXPORT_TRANSLATION_CACHE_IMAGES):
                translation_cache: dict[str, dict[str, str]] = {
                    language: {} for language, _ in language_roots
                }
                for image_id in report.image_ids[offset : offset + _EXPORT_TRANSLATION_CACHE_IMAGES]:
                    try:
                        planned = self._prepare_all_formats_record(
                            image_id, resolution, language_roots, report, tag_format, reader, overlay_plan
                        )
                        if planned is None:
                            continue
                        source, data, canonical_tags, captions = planned
                        destinations = []
                        for language, root in language_roots:
                            tags = ", ".join(
                                self._translate_export_tag_list(
                                    canonical_tags, language, reader, translation_cache[language]
                                )
                            )
                            # Validate the same payload construction without serializing to disk.
                            self._json_export_payload(data, tags, captions)
                            image_path = root / source.name
                            destinations.append(
                                {
                                    "language": language,
                                    "image_path": str(image_path),
                                    "tags_path": str(image_path.with_suffix(".txt")),
                                    "caption_path": str(image_path.with_suffix(".caption"))
                                    if captions
                                    else None,
                                    "metadata_path": str(root / "metadata.json"),
                                }
                            )
                        preview.manifest.append(
                            {
                                "image_id": image_id,
                                "source_path": str(source),
                                "destinations": destinations,
                            }
                        )
                        report.completed[image_id] = {"txt", "json"}
                    except Exception as exc:
                        report.fail(image_id, "input", "export_error", str(exc))
        return preview

    @staticmethod
    def _resolve_image_quality_tag(
        image_id: int,
        data: dict[str, Any],
        quality_tag_model: str | None,
        report: ExportResult,
    ) -> str | None:
        """選択された品質タグモデルの score_label を解決し、未付与なら欠落 ID を記録する。"""
        if quality_tag_model is None:
            return None
        label = resolve_quality_tag(data.get("score_labels", []), quality_tag_model)
        if label is None and image_id not in report.quality_tag_missing_ids:
            report.quality_tag_missing_ids.append(image_id)
        return label

    def _export_all_record(
        self,
        image_id: int,
        source: Path,
        data: dict[str, Any],
        canonical_tags: list[str],
        captions: str,
        language_roots: list[tuple[str, Path]],
        reader: "MergedTagReader | None",
        translation_cache: dict[str, dict[str, str]],
        metadata_by_language: dict[str, dict[str, dict[str, Any]]],
        staged_ids_by_language: dict[str, set[int]],
        report: ExportResult,
        *,
        quality_tag_model: str | None = None,
    ) -> None:
        """Share each language's translated tags and copied image across both writers."""
        txt_complete = True
        json_complete = True
        quality_tag = self._resolve_image_quality_tag(image_id, data, quality_tag_model, report)
        for language, root in language_roots:
            output_image = root / source.name
            try:
                translated_tags = self._translate_export_tag_list(
                    canonical_tags, language, reader, translation_cache[language]
                )
                json_tags = ", ".join(translated_tags)
                txt_tags = (
                    ", ".join(prepend_quality_tag(translated_tags, quality_tag))
                    if quality_tag
                    else json_tags
                )
                self.file_system_manager.copy_file(source, output_image)
                report.record_artifact(image_id, output_image)
            except Exception as exc:
                report.fail(image_id, "copy", "export_error", str(exc))
                txt_complete = json_complete = False
                continue
            try:
                self._write_export_text_files(image_id, output_image, txt_tags, captions, report)
            except Exception as exc:
                report.fail(image_id, "txt", "export_error", str(exc))
                txt_complete = False
            try:
                metadata_by_language[language][str(output_image)] = self._json_export_payload(
                    data, json_tags, captions
                )
                staged_ids_by_language[language].add(image_id)
            except Exception as exc:
                report.fail(image_id, "json", "export_error", str(exc))
                json_complete = False
        if txt_complete:
            report.completed.setdefault(image_id, set()).add("txt")
        if json_complete:
            report.completed.setdefault(image_id, set()).add("json")

    @staticmethod
    def _write_export_text_files(
        image_id: int, output_image: Path, tags: str, captions: str, report: ExportResult
    ) -> None:
        """Write the existing TXT/caption filenames and retain partial-write evidence."""
        txt_path = output_image.with_suffix(".txt")
        with open(txt_path, "w", encoding="utf-8") as stream:
            stream.write(tags)
        report.record_artifact(image_id, txt_path)
        if captions:
            caption_path = output_image.with_suffix(".caption")
            with open(caption_path, "w", encoding="utf-8") as stream:
                stream.write(captions)
            report.record_artifact(image_id, caption_path)

    @staticmethod
    def _json_export_payload(data: dict[str, Any], tags: str, captions: str) -> dict[str, Any]:
        """Build the established kohya-ss JSON payload without additional DB reads."""
        return {
            "tags": tags,
            "caption": captions,
            "score_labels": [
                {
                    "model": label.get("model", "Unknown"),
                    "label": label.get("label", ""),
                    "is_edited_manually": bool(label.get("is_edited_manually")),
                }
                for label in data.get("score_labels", [])
            ],
            "quality_summary": data.get("quality_summary", {}),
        }

    def export_dataset_txt_format(
        self,
        image_ids: list[int],
        output_path: Path,
        resolution: int = 512,
        merge_caption: bool = False,
        tag_format: str = _DEFAULT_EXPORT_TAG_FORMAT,
        overlay_plan: ExportOverlayPlan | None = None,
        tag_languages: list[str] | None = None,
        report: ExportResult | None = None,
        progress_callback: Callable[[int, int, int], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
        caption_candidates: bool = False,
        tag_model_ids: frozenset[int] | None = None,
        quality_tag_model: str | None = None,
    ) -> Path:
        """Export dataset in TXT format compatible with kohya-ss training.

        Creates separate .txt and .caption files alongside processed images
        in the specified output directory.

        Args:
            image_ids: List of database image IDs to export
            output_path: Directory path for exported dataset
            resolution: Target resolution for processed images (default: 512)
            merge_caption: Whether to merge captions into tag files
            tag_format: Target tag format for canonical resolution (default: "danbooru").
                Tags are resolved to this format's canonical form and ``type=meta``
                tags are excluded (ADR 0068 Phase 3).
            overlay_plan: オーバーレイ適用プラン（ADR 0080）。None の場合は従来挙動を完全維持する。
                画像ごとに effective_for(image_id) で実効 overlay を解決して apply_overlay に渡す。
            tag_languages: 出力するタグ言語。None / ["canonical"] は従来の canonical 出力。
                1 言語なら output_path 直下へ、複数言語なら ``output_path/<language>/`` ごとに
                完全な dataset を出力する (ADR 0088)。
            report: Optional operation result collector, shared by both format writers.
                Records completed files and failures without changing the Path return value.
            progress_callback: Optional callback invoked as (completed_count, total_count, image_id).
            should_cancel: Optional predicate checked before each image; True stops processing.
            caption_candidates: True なら .txt を「タグ候補 / ``---===---`` / キャプション候補」の
                複数候補形式で書く (kohya sd-scripts の multiline caption)。``merge_caption`` より優先する。
            tag_model_ids: 含めるタグの出所 (``tags.model_id``) 集合。None は出所で絞らず従来どおり
                全出所を含める (ADR 0118)。
            quality_tag_model: TXT の先頭 (trigger より前) へ挿入する score_labels の
                モデル名 (``models.name``)。None なら挿入せず従来どおり (ADR 0119)。

        Returns:
            Path: Path to the exported dataset directory

        Raises:
            RuntimeError: If export process fails
            ValueError: If invalid parameters provided
        """
        if not image_ids:
            raise ValueError("image_ids list cannot be empty")

        quality_tag_model = quality_tag_model or None
        tracking = report is not None
        report = report or ExportResult(image_ids, quality_tag_model=quality_tag_model)
        if quality_tag_model is not None:
            report.quality_tag_model = quality_tag_model
        language_roots = self._resolve_language_output_roots(output_path, tag_languages)
        for _, language_output_path in language_roots:
            language_output_path.mkdir(parents=True, exist_ok=True)

        logger.info(
            "Starting TXT format dataset export: {} images, resolution={}, tag_languages={}",
            len(image_ids),
            resolution,
            [language for language, _ in language_roots],
        )

        reader = self._get_export_reader()
        translation_cache_by_language: dict[str, dict[str, str]] = {
            language: {} for language, _ in language_roots
        }
        exported_count = 0
        total_images = len(image_ids)
        for index, image_id in enumerate(image_ids, start=1):
            if should_cancel is not None and should_cancel():
                logger.info(
                    "TXT format export cancelled after {}/{} images",
                    exported_count,
                    total_images,
                )
                break
            if self._export_single_txt_image(
                image_id=image_id,
                resolution=resolution,
                merge_caption=merge_caption,
                caption_candidates=caption_candidates,
                tag_model_ids=tag_model_ids,
                quality_tag_model=quality_tag_model,
                tag_format=tag_format,
                overlay_plan=overlay_plan,
                language_roots=language_roots,
                reader=reader,
                translation_cache_by_language=translation_cache_by_language,
                report=report,
                tracking=tracking,
            ):
                exported_count += 1
            if progress_callback is not None:
                progress_callback(index, total_images, image_id)

        logger.info(f"TXT format export completed: {exported_count}/{len(image_ids)} images exported")
        return output_path

    @staticmethod
    def _join_caption_candidates(tags: str, caption: str) -> str:
        """タグ候補とキャプション候補を kohya の複数候補区切りで連結する。

        キャプション内の改行は保持する。片方が空なら区切り行を出さず、もう片方だけを返す
        (空の候補を学習に混ぜない)。

        Args:
            tags: カンマ区切りのタグ候補 (1 行)。
            caption: キャプション候補 (改行を含みうる)。

        Returns:
            ``.txt`` に書き出す文字列。
        """
        if not tags or not caption:
            return tags or caption
        return f"{tags}\n{CAPTION_CANDIDATE_SEPARATOR}\n{caption}"

    def _export_single_txt_image(
        self,
        *,
        image_id: int,
        resolution: int,
        merge_caption: bool,
        caption_candidates: bool,
        tag_model_ids: frozenset[int] | None,
        quality_tag_model: str | None,
        tag_format: str,
        overlay_plan: ExportOverlayPlan | None,
        language_roots: list[tuple[str, Path]],
        reader: "MergedTagReader | None",
        translation_cache_by_language: dict[str, dict[str, str]],
        report: ExportResult,
        tracking: bool,
    ) -> bool:
        """Export one image in TXT format and record artifacts/failures in report."""
        try:
            export_input = self._get_export_input(image_id, resolution, report, "txt", tracking)
            if export_input is None:
                return False
            processed_image_path, image_data = export_input
            base_filename = processed_image_path.stem

            export_tags = self._resolve_export_tags(
                filter_tags_by_source(image_data["tags"], tag_model_ids)
            )
            export_caption = self._resolve_export_caption(image_data["captions"])
            tag_list = [tag_data["tag"] for tag_data in export_tags]
            canonical_tags = self._build_export_tag_list(
                tag_list, image_id, tag_format, reader, overlay_plan
            )
            captions = export_caption["caption"] if export_caption else ""
            if not self._reserve_export_destinations(
                image_id, processed_image_path, language_roots, report, "txt", bool(captions)
            ):
                return False

            quality_tag = self._resolve_image_quality_tag(image_id, image_data, quality_tag_model, report)
            for tag_language, language_output_path in language_roots:
                txt_file = language_output_path / f"{base_filename}.txt"
                caption_file = language_output_path / f"{base_filename}.caption"
                output_image_path = language_output_path / processed_image_path.name

                self.file_system_manager.copy_file(processed_image_path, output_image_path)
                report.record_artifact(image_id, output_image_path)

                translated_tags = self._translate_export_tag_list(
                    canonical_tags,
                    tag_language,
                    reader,
                    translation_cache_by_language[tag_language],
                )
                tags = ", ".join(prepend_quality_tag(translated_tags, quality_tag))
                if caption_candidates:
                    tags = self._join_caption_candidates(tags, captions)
                elif merge_caption and captions:
                    tags = f"{tags}, {captions}" if tags else captions

                with open(txt_file, "w", encoding="utf-8") as f:
                    f.write(tags)
                report.record_artifact(image_id, txt_file)

                if captions:
                    with open(caption_file, "w", encoding="utf-8") as f:
                        f.write(captions)
                    report.record_artifact(image_id, caption_file)

            report.completed.setdefault(image_id, set()).add("txt")
            logger.debug(f"Exported image {image_id}: {base_filename}")
            return True

        except Exception as e:
            logger.error(f"Failed to export image ID {image_id}: {e}")
            report.fail(image_id, "txt", "export_error", str(e))
            return False

    def export_dataset_json_format(
        self,
        image_ids: list[int],
        output_path: Path,
        resolution: int = 512,
        metadata_filename: str = "metadata.json",
        tag_format: str = _DEFAULT_EXPORT_TAG_FORMAT,
        overlay_plan: ExportOverlayPlan | None = None,
        tag_languages: list[str] | None = None,
        report: ExportResult | None = None,
        progress_callback: Callable[[int, int, int], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
        tag_model_ids: frozenset[int] | None = None,
    ) -> Path:
        """Export dataset in JSON metadata format compatible with kohya-ss.

        Creates a single JSON file with metadata for all images and copies
        processed images to the output directory.

        Args:
            image_ids: List of database image IDs to export
            output_path: Directory path for exported dataset
            resolution: Target resolution for processed images (default: 512)
            metadata_filename: Name of the JSON metadata file
            tag_format: Target tag format for canonical resolution (default: "danbooru").
                Tags are resolved to this format's canonical form and ``type=meta``
                tags are excluded (ADR 0068 Phase 3).
            overlay_plan: オーバーレイ適用プラン（ADR 0080）。None の場合は従来挙動を完全維持する。
                画像ごとに effective_for(image_id) で実効 overlay を解決して apply_overlay に渡す。
            tag_languages: 出力するタグ言語。None / ["canonical"] は従来の canonical 出力。
                1 言語なら output_path 直下へ、複数言語なら ``output_path/<language>/`` ごとに
                完全な dataset を出力する (ADR 0088)。
            report: Optional operation result collector, shared by both format writers.
                Records completed files and failures without changing the Path return value.
            progress_callback: Optional callback invoked as (completed_count, total_count, image_id).
            should_cancel: Optional predicate checked before each image; True stops processing.
            tag_model_ids: 含めるタグの出所 (``tags.model_id``) 集合。None は出所で絞らず従来どおり
                全出所を含める (ADR 0118)。

        Returns:
            Path: Path to the exported dataset directory

        Raises:
            RuntimeError: If export process fails
            ValueError: If invalid parameters provided
        """
        if not image_ids:
            raise ValueError("image_ids list cannot be empty")

        tracking = report is not None
        report = report or ExportResult(image_ids)
        language_roots = self._resolve_language_output_roots(output_path, tag_languages)
        for _, language_output_path in language_roots:
            language_output_path.mkdir(parents=True, exist_ok=True)

        logger.info(
            "Starting JSON format dataset export: {} images, resolution={}, tag_languages={}",
            len(image_ids),
            resolution,
            [language for language, _ in language_roots],
        )

        reader = self._get_export_reader()
        translation_cache_by_language: dict[str, dict[str, str]] = {
            language: {} for language, _ in language_roots
        }
        metadata_by_language: dict[str, dict[str, dict[str, Any]]] = {
            language: {} for language, _ in language_roots
        }
        staged_ids_by_language: dict[str, set[int]] = {language: set() for language, _ in language_roots}
        exported_count = 0
        total_images = len(image_ids)

        for index, image_id in enumerate(image_ids, start=1):
            if should_cancel is not None and should_cancel():
                logger.info(
                    "JSON format export cancelled after {}/{} images",
                    exported_count,
                    total_images,
                )
                break
            if self._export_single_json_image(
                image_id=image_id,
                resolution=resolution,
                tag_model_ids=tag_model_ids,
                tag_format=tag_format,
                overlay_plan=overlay_plan,
                language_roots=language_roots,
                reader=reader,
                translation_cache_by_language=translation_cache_by_language,
                metadata_by_language=metadata_by_language,
                staged_ids_by_language=staged_ids_by_language,
                report=report,
                tracking=tracking,
            ):
                exported_count += 1
            if progress_callback is not None:
                progress_callback(index, total_images, image_id)

        if not (should_cancel is not None and should_cancel() and not any(staged_ids_by_language.values())):
            self._write_metadata_files(
                language_roots,
                metadata_filename,
                metadata_by_language,
                staged_ids_by_language,
                report,
                tracking,
            )

        logger.info(f"JSON format export completed: {exported_count}/{len(image_ids)} images exported")
        return output_path

    def _export_single_json_image(
        self,
        *,
        image_id: int,
        resolution: int,
        tag_model_ids: frozenset[int] | None,
        tag_format: str,
        overlay_plan: ExportOverlayPlan | None,
        language_roots: list[tuple[str, Path]],
        reader: "MergedTagReader | None",
        translation_cache_by_language: dict[str, dict[str, str]],
        metadata_by_language: dict[str, dict[str, dict[str, Any]]],
        staged_ids_by_language: dict[str, set[int]],
        report: ExportResult,
        tracking: bool,
    ) -> bool:
        """Export one image in JSON format and stage its metadata payload."""
        try:
            export_input = self._get_export_input(image_id, resolution, report, "json", tracking)
            if export_input is None:
                return False
            processed_image_path, image_data = export_input
            if not self._reserve_export_destinations(
                image_id, processed_image_path, language_roots, report, "json"
            ):
                return False

            export_tags = self._resolve_export_tags(
                filter_tags_by_source(image_data["tags"], tag_model_ids)
            )
            export_caption = self._resolve_export_caption(image_data["captions"])
            tag_list = [tag_data["tag"] for tag_data in export_tags]
            canonical_tags = self._build_export_tag_list(
                tag_list, image_id, tag_format, reader, overlay_plan
            )
            captions = export_caption["caption"] if export_caption else ""
            score_labels = [
                {
                    "model": sl.get("model", "Unknown"),
                    "label": sl.get("label", ""),
                    "is_edited_manually": bool(sl.get("is_edited_manually")),
                }
                for sl in image_data.get("score_labels", [])
            ]

            for tag_language, language_output_path in language_roots:
                output_image_path = language_output_path / processed_image_path.name
                self.file_system_manager.copy_file(processed_image_path, output_image_path)
                report.record_artifact(image_id, output_image_path)
                metadata_by_language[tag_language][str(output_image_path)] = {
                    "tags": ", ".join(
                        self._translate_export_tag_list(
                            canonical_tags,
                            tag_language,
                            reader,
                            translation_cache_by_language[tag_language],
                        )
                    ),
                    "caption": captions,
                    "score_labels": score_labels,
                    "quality_summary": image_data.get("quality_summary", {}),
                }
                staged_ids_by_language[tag_language].add(image_id)

            report.completed.setdefault(image_id, set()).add("json")
            logger.debug(f"Exported image {image_id}: {processed_image_path.name}")
            return True

        except Exception as e:
            logger.error(f"Failed to export image ID {image_id}: {e}")
            report.fail(image_id, "json", "export_error", str(e))
            return False

    @staticmethod
    def _reserve_export_destinations(
        image_id: int,
        source: Path,
        language_roots: list[tuple[str, Path]],
        report: ExportResult,
        stage: str,
        include_caption: bool = False,
    ) -> bool:
        """Keep an image, its tags and caption together under the existing flat names."""
        names = [source.name]
        if stage in {"txt", "all"}:
            names.append(f"{source.stem}.txt")
            if include_caption:
                names.append(f"{source.stem}.caption")
        paths = [root / name for _, root in language_roots for name in names]
        return report.reserve_destinations(image_id, paths, stage)

    def _get_export_input(
        self, image_id: int, resolution: int, report: ExportResult, stage: str, tracking: bool
    ) -> tuple[Path, dict[str, Any]] | None:
        """Resolve export inputs while distinguishing absent images and operational errors."""
        if image_id in report._colliding_ids:
            return None
        metadata = self.db_manager.get_image_metadata(image_id) if tracking else None
        if tracking and not metadata:
            report.fail(image_id, stage, "image_not_found", "Image ID does not exist")
            return None
        path = (
            self._resolve_processed_image_path(image_id, resolution, strict=True)
            if tracking
            else self._resolve_processed_image_path(image_id, resolution)
        )
        if path is None:
            report.fail(
                image_id,
                stage,
                "processed_image_missing",
                "Processed image is not available at the requested resolution",
            )
            return None
        data = (
            self._get_image_export_data(image_id, strict=True, metadata=metadata)
            if tracking
            else self._get_image_export_data(image_id)
        )
        if data is None:
            report.fail(image_id, stage, "image_not_found", "Image metadata disappeared")
            return None
        return path, data

    @staticmethod
    def _write_metadata_files(
        language_roots: list[tuple[str, Path]],
        metadata_filename: str,
        metadata_by_language: dict[str, dict[str, dict[str, Any]]],
        staged_ids_by_language: dict[str, set[int]],
        report: ExportResult,
        tracking: bool,
    ) -> None:
        """Attribute each written document to its staged IDs, independently of overall success."""
        for language, root in language_roots:
            path = root / metadata_filename
            try:
                with open(path, "w", encoding="utf-8") as stream:
                    json.dump(metadata_by_language[language], stream, indent=2, ensure_ascii=False)
                for image_id in staged_ids_by_language[language]:
                    report.record_artifact(image_id, path)
            except Exception as exc:
                if not tracking:
                    raise
                for image_id in staged_ids_by_language[language]:
                    report.completed.setdefault(image_id, set()).discard("json")
                    report.fail(image_id, "json", "metadata_write_error", f"{path}: {exc}")

    def export_filtered_dataset(
        self,
        image_ids: list[int],
        output_path: Path,
        format_type: str = "txt",
        resolution: int = 512,
        **kwargs: Any,
    ) -> Path:
        """Export dataset based on provided image IDs.

        Note: This method now expects pre-filtered image IDs rather than search filters.
        Use SearchCriteriaProcessor separately to get filtered image IDs if needed.

        Args:
            image_ids: List of database image IDs to export
            output_path: Directory path for exported dataset
            format_type: Export format ("txt" or "json")
            resolution: Target resolution for processed images
            **kwargs: Additional export parameters

        Returns:
            Path: Path to the exported dataset directory

        Raises:
            ValueError: If invalid format_type or parameters
        """
        if not image_ids:
            logger.warning("No images provided for export")
            return output_path

        logger.info(f"Exporting filtered dataset: {len(image_ids)} images found")

        if format_type.lower() == "txt":
            return self.export_dataset_txt_format(image_ids, output_path, resolution, **kwargs)
        elif format_type.lower() == "json":
            return self.export_dataset_json_format(image_ids, output_path, resolution, **kwargs)
        else:
            raise ValueError(f"Unsupported format_type: {format_type}. Use 'txt' or 'json'")

    def export_with_criteria(
        self,
        output_path: Path,
        format_type: str = "txt",
        resolution: int = 512,
        criteria: ImageFilterCriteria | None = None,
        **kwargs: Any,
    ) -> Path:
        """フィルタ条件からデータセットをエクスポートする統合メソッド。

        Args:
            output_path: 出力ディレクトリパス。
            format_type: エクスポート形式 ("txt" または "json")。
            resolution: 処理済み画像の解像度。
            criteria: DB フィルタ条件。内部で ID 解決を行う。必須。
                exact-set 選択 (ステージング集合) は
                ``ImageFilterCriteria(image_ids=...)`` として渡す (ADR 0055)。
            **kwargs: export_filtered_dataset に渡す追加パラメータ。

        Returns:
            エクスポート先ディレクトリのパス。

        Raises:
            ValueError: criteria が指定されていない場合。
        """
        if criteria is None:
            raise ValueError("criteria (ImageFilterCriteria) を指定してください")

        all_images, _ = self.db_manager.get_images_by_filter(criteria)
        resolved_ids = [img["id"] for img in all_images] if all_images else []
        report = kwargs.get("report")
        if isinstance(report, ExportResult):
            resolved_set = set(resolved_ids)
            stage = format_type.lower()
            for image_id in report.image_ids:
                if image_id not in resolved_set:
                    report.fail(
                        image_id,
                        stage,
                        "processed_image_missing",
                        "Image did not match export filter criteria or resolution",
                    )

        return self.export_filtered_dataset(
            image_ids=resolved_ids,
            output_path=output_path,
            format_type=format_type,
            resolution=resolution,
            **kwargs,
        )

    def _resolve_processed_image_path(
        self, image_id: int, resolution: int, *, strict: bool = False
    ) -> Path | None:
        """Resolve the file system path for a processed image at specified resolution.

        Args:
            image_id: Database image ID
            resolution: Target resolution (e.g., 512, 768, 1024)
            strict: Propagate operational errors for reporting callers.

        Returns:
            Path to processed image file, None if not found
        """
        try:
            # Check if processed image exists at specified resolution
            processed_metadata = self.db_manager.check_processed_image_exists(image_id, resolution)
            if not processed_metadata:
                logger.debug(f"No processed image found for ID {image_id} at resolution {resolution}")
                return None

            # Resolve the stored path to actual file system path
            stored_path = processed_metadata.get("stored_image_path")
            if not stored_path:
                logger.warning(f"No stored_image_path in metadata for image ID {image_id}")
                return None

            resolved_path = resolve_stored_path(stored_path)
            if not resolved_path.exists():
                logger.warning(f"Processed image file does not exist: {resolved_path}")
                return None

            return resolved_path

        except Exception as e:
            logger.error(f"Error resolving processed image path for ID {image_id}: {e}")
            if strict:
                raise
            return None

    def _build_export_tags_str(
        self,
        tag_list: list[str],
        image_id: int,
        tag_format: str,
        reader: "MergedTagReader | None",
        overlay_plan: ExportOverlayPlan | None,
    ) -> str:
        """タグリストを overlay または従来変換で文字列化する（ADR 0080）。

        overlay_plan が None の場合はレガシーパス（_convert_tags_for_export）を使用する。
        overlay_plan が指定された場合は apply_overlay に委譲する。
        apply_overlay は add/replace が空のとき dedup をスキップするため、
        空 overlay や exclude-only overlay でもレガシー出力と bit 単位一致が保証される。

        Args:
            tag_list: convert 前のタグリスト。
            image_id: 対象画像の DB ID。
            tag_format: 変換先フォーマット名。
            reader: MergedTagReader。None の場合は変換しない。
            overlay_plan: オーバーレイプラン。None の場合は従来挙動。

        Returns:
            カンマ区切りのタグ文字列。
        """
        return ", ".join(self._build_export_tag_list(tag_list, image_id, tag_format, reader, overlay_plan))

    def _build_export_tag_list(
        self,
        tag_list: list[str],
        image_id: int,
        tag_format: str,
        reader: "MergedTagReader | None",
        overlay_plan: ExportOverlayPlan | None,
    ) -> list[str]:
        """タグリストを overlay または従来変換で list 化する（ADR 0080 / ADR 0088）。"""
        if overlay_plan is not None:
            effective_overlay = overlay_plan.effective_for(image_id)
            # apply_overlay 内で add/replace が空のとき dedup をスキップするため
            # is_noop チェックによる分岐は不要（ADR 0080 §2 改訂）
            return apply_overlay(tag_list, effective_overlay, reader, tag_format)
        converted = self._convert_tags_for_export(", ".join(tag_list), tag_format, reader)
        return [tag.strip() for tag in converted.split(",") if tag.strip()]

    def _translate_export_tag_list(
        self,
        tag_list: list[str],
        tag_language: str,
        reader: "MergedTagReader | None",
        translation_cache: dict[str, str] | None = None,
    ) -> list[str]:
        """canonical タグリストを指定言語の主訳で置換する（訳なしは fallback）。"""
        if tag_language == _CANONICAL_TAG_LANGUAGE or not tag_list or reader is None:
            return tag_list

        unique_tags = list(dict.fromkeys(tag_list))
        if translation_cache is not None:
            missing_tags = [tag for tag in unique_tags if tag not in translation_cache]
            if not missing_tags:
                return [translation_cache.get(tag, tag) for tag in tag_list]
        else:
            missing_tags = unique_tags

        try:
            search_results = search_tags_batch(
                reader, missing_tags, format_names=None, resolve_preferred=False
            )
            tag_ids_by_tag = {
                tag: tag_ids
                for tag, result in search_results.items()
                if (tag_ids := self._extract_exact_search_tag_ids(result.items, tag))
            }
            unique_tag_ids = list(
                dict.fromkeys(tag_id for ids in tag_ids_by_tag.values() for tag_id in ids)
            )
            preferred = get_preferred_translations_batch(reader, unique_tag_ids)
        except (SQLAlchemyError, ValueError, RuntimeError) as e:
            logger.warning(
                "Tag translation lookup failed; falling back to canonical tags: language={}, error={}",
                tag_language,
                e,
            )
            if translation_cache is not None:
                translation_cache.update({tag: tag for tag in missing_tags})
            return tag_list

        translations_by_tag = {
            tag: translation
            for tag, tag_ids in tag_ids_by_tag.items()
            if (
                translation := next(
                    (
                        candidate
                        for tag_id in self._prioritize_translation_tag_ids(tag_ids)
                        if (candidate := translation_for_language(preferred.get(tag_id, {}), tag_language))
                    ),
                    None,
                )
            )
        }
        resolved_missing_tags = {tag: translations_by_tag.get(tag, tag) for tag in missing_tags}
        if translation_cache is not None:
            translation_cache.update(resolved_missing_tags)
            return [translation_cache.get(tag, tag) for tag in tag_list]
        return [resolved_missing_tags.get(tag, tag) for tag in tag_list]

    @staticmethod
    def _extract_exact_search_tag_ids(items: list[Any], tag: str) -> list[int]:
        """search_tags_batch の結果から tag/source_tag が完全一致する行の tag_id を順序保持で返す。"""
        normalized_query = tag.casefold()
        tag_ids: list[int] = []
        for item in items:
            tag_id = getattr(item, "tag_id", None)
            if not isinstance(tag_id, int):
                continue
            source_tag = getattr(item, "source_tag", None)
            if item.tag.casefold() == normalized_query or (
                source_tag is not None and source_tag.casefold() == normalized_query
            ):
                if tag_id not in tag_ids:
                    tag_ids.append(tag_id)
        return tag_ids

    @staticmethod
    def _prioritize_translation_tag_ids(tag_ids: list[int]) -> list[int]:
        """user overlay の翻訳を base より優先し、未翻訳なら base へ fallback する。"""
        user_tag_ids = sorted(
            (tag_id for tag_id in tag_ids if tag_id >= USER_TAG_ID_OFFSET),
            reverse=True,
        )
        base_tag_ids = [tag_id for tag_id in tag_ids if tag_id < USER_TAG_ID_OFFSET]
        return user_tag_ids + base_tag_ids

    def _resolve_language_output_roots(
        self, output_path: Path, tag_languages: list[str] | None
    ) -> list[tuple[str, Path]]:
        """出力言語と実際の出力 root を解決する（ADR 0088）。"""
        languages = self._normalize_tag_languages(tag_languages)
        if len(languages) == 1:
            return [(languages[0], output_path)]
        return [(language, output_path / language) for language in languages]

    @staticmethod
    def validate_tag_languages(tag_languages: list[str] | None) -> None:
        """Validate command-wide options before starting image processing or DB access."""
        DatasetExportService._normalize_tag_languages(tag_languages)

    @staticmethod
    def _normalize_tag_languages(tag_languages: list[str] | None) -> list[str]:
        """tag language 指定を正規化・検証する。"""
        if tag_languages is None:
            return [_CANONICAL_TAG_LANGUAGE]

        normalized: list[str] = []
        seen: set[str] = set()
        for raw_language in tag_languages:
            language = canonical_language_key(raw_language.strip().lower())
            if not language:
                continue
            if language in {".", ".."} or any(separator in language for separator in ("/", "\\")):
                raise ValueError(f"Invalid tag language path segment: {raw_language!r}")
            if any(not (char.isalnum() or char in {"-", "_"}) for char in language):
                raise ValueError(f"Invalid tag language: {raw_language!r}")
            if language not in seen:
                seen.add(language)
                normalized.append(language)
        return normalized or [_CANONICAL_TAG_LANGUAGE]

    def _get_export_reader(self) -> "MergedTagReader | None":
        """外部 tag_db reader を取得する。

        Returns:
            MergedTagReader。外部 tag_db が無い場合は None (変換せず素通し)。
        """
        if is_read_only():
            from ..database.db_core import ensure_tag_db_initialized

            # The repository's legacy fallback swallows preparation errors. A
            # preview must expose them instead of silently planning different tags.
            ensure_tag_db_initialized()
        return self.db_manager.annotation_repo.get_merged_reader()

    def _convert_tags_for_export(self, tags: str, tag_format: str, reader: "MergedTagReader | None") -> str:
        """学習 export 向けにタグを target format の canonical へ解決し meta タグを除外する。

        alias->preferred 解決は format 依存のため export 時に target format で都度解決する
        (ADR 0068 Phase 3)。reader が None (外部 tag_db 不在) の場合は整形済み文字列を
        そのまま返す (graceful degradation)。

        Args:
            tags: カンマ区切りの整形済みタグ文字列。
            tag_format: 変換先フォーマット名 (例: "danbooru")。
            reader: タグ解決に用いる MergedTagReader。None の場合は変換しない。

        Returns:
            canonical 化 + ``type=meta`` 除外済みのタグ文字列。
        """
        if not tags or reader is None:
            return tags
        # genai_tag_db_tools は mypy 上 untyped 扱いのため str へ明示変換する
        return str(convert_tags(reader, tags, tag_format, exclude_types=["meta"]))

    def _get_image_export_data(
        self, image_id: int, *, strict: bool = False, metadata: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """Get image data required for export (tags, captions, metadata).

        Args:
            image_id: Database image ID
            strict: Propagate operational errors for reporting callers.
            metadata: Reuse a caller's metadata lookup; None performs the lookup here.

        Returns:
            Dictionary with image export data, None if not found
        """
        try:
            # Get image metadata
            if metadata is None:
                metadata = self.db_manager.get_image_metadata(image_id)
            if not metadata:
                return None

            # Get annotations (tags, captions, scores, ratings)
            annotations = self.db_manager.get_image_annotations(image_id)

            return {
                "metadata": metadata,
                "tags": annotations.get("tags", []),
                "captions": annotations.get("captions", []),
                # ADR 0028: canonical scorer の categorical label を {model, label} ペアで保持
                "score_labels": annotations.get("score_labels", []),
                # ADR 0029: 統一品質 tier (derived view)
                "quality_summary": annotations.get("quality_summary", {}),
            }

        except Exception as e:
            logger.error(f"Error getting export data for image ID {image_id}: {e}")
            if strict:
                raise
            return None

    def get_tag_sources(self, image_ids: list[int]) -> list[TagSource]:
        """対象画像にある採用中タグの出所を件数付きで返す (ADR 0118)。

        エクスポートで含める出所 (``tag_model_ids``) を選ぶ UI の選択肢に使う。

        Args:
            image_ids: エクスポート対象の画像 ID。

        Returns:
            出所ごとの TagSource (タグ行数の多い順)。
        """
        return self.db_manager.get_tag_sources(image_ids)

    def get_score_label_sources(self, image_ids: list[int]) -> list[ScoreLabelSource]:
        """対象画像に ``score_labels`` を持つ scorer モデルを画像数付きで返す (ADR 0119)。

        エクスポートで品質タグ (``quality_tag_model``) を選ぶ UI の選択肢に使う。

        Args:
            image_ids: エクスポート対象の画像 ID。

        Returns:
            モデルごとの ScoreLabelSource (画像数の多い順)。
        """
        return self.db_manager.get_score_label_sources(image_ids)

    def get_available_resolutions(self, image_ids: list[int]) -> dict[int, list[int]]:
        """Get available processed resolutions for given image IDs.

        Args:
            image_ids: List of database image IDs

        Returns:
            Dictionary mapping image_id -> list of available resolutions
        """
        return self.db_manager.get_batch_available_resolutions(image_ids)

    @staticmethod
    def _resolve_export_tags(tags: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Resolve adopted tags to a stable string union for export.

        `rejected_at` is target-independent correctness state. Export target
        vocabulary conversion belongs to export profiles, not this resolver.
        """
        resolved_by_tag: dict[str, dict[str, Any]] = {}
        for tag_data in tags:
            if tag_data.get("rejected_at") is not None:
                continue
            tag = tag_data.get("tag")
            if not isinstance(tag, str) or not tag:
                continue
            current = resolved_by_tag.get(tag)
            if current is None or (
                bool(tag_data.get("is_edited_manually")) and not bool(current.get("is_edited_manually"))
            ):
                resolved_by_tag[tag] = tag_data
        return list(resolved_by_tag.values())

    @staticmethod
    def _resolve_export_caption(captions: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Resolve adopted captions to the single row used by training export."""
        # 選択規則はキャプション直接編集 (#1685) と共有するため 1 箇所に置く。
        return resolve_export_caption(captions)

    def filter_changed_since(self, image_ids: list[int], since: datetime) -> list[int]:
        """指定日時以降にタグ変更があった image_id に絞り込む (#614)。

        AI 実行 (model_id 付きタグの created_at) または手動編集
        (is_edited_manually のタグの updated_at) が since より後のものを残す。
        元ファイル由来 (existing) は自然に除外される。対象はタグのみ。

        Args:
            image_ids: 絞り込み元の画像IDリスト。
            since: 変更ありとみなす閾値日時。

        Returns:
            since 以降にタグ変更があった image_id の一覧。
        """
        return self.db_manager.filter_image_ids_with_tag_changes_since(image_ids, since)

    def validate_export_requirements(self, image_ids: list[int], resolution: int) -> dict[str, Any]:
        """Validate that export requirements can be met.

        Args:
            image_ids: List of database image IDs to validate
            resolution: Required resolution

        Returns:
            Validation report with statistics and issues
        """
        report: dict[str, Any] = {
            "total_images": len(image_ids),
            "valid_images": 0,
            "missing_processed": 0,
            "missing_metadata": 0,
            "issues": [],
        }

        for image_id in image_ids:
            try:
                # Check processed image
                if not self._resolve_processed_image_path(image_id, resolution):
                    report["missing_processed"] = report["missing_processed"] + 1
                    issues_list = report["issues"]
                    if isinstance(issues_list, list):
                        issues_list.append(f"Missing processed image for ID {image_id} at {resolution}px")
                    continue

                # Check export data
                if not self._get_image_export_data(image_id):
                    report["missing_metadata"] = report["missing_metadata"] + 1
                    issues_list = report["issues"]
                    if isinstance(issues_list, list):
                        issues_list.append(f"Missing metadata for ID {image_id}")
                    continue

                report["valid_images"] = report["valid_images"] + 1

            except Exception as e:
                issues_list = report["issues"]
                if isinstance(issues_list, list):
                    issues_list.append(f"Error validating image ID {image_id}: {e}")

        return report

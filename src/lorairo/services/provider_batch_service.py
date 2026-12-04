"""Provider Batch API job service boundary.

ADR 0038 の共通 job lifecycle 層。ここでは provider 実 API は実装せず、
OpenAI / Anthropic / Google adapter を差し替え可能な Protocol と永続 job 更新を扱う。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol, TypeVar

from lorairo.database.repository.provider_batch import ProviderBatchRepository
from lorairo.database.schema import ProviderBatchJob
from lorairo.utils.log import logger

ProviderBatchRawPayload = Mapping[str, Any] | str | None
# ADR 0062: custom_id は ``ph:{phash_hex}:le:{long_edge_px}``。区切りの ``:`` を許可する。
# OpenAI Batch custom_id の許容長 (<=64) と ASCII 制約を満たす範囲で hex / 数字 / ``:_-`` を許可。
_CUSTOM_ID_PATTERN = re.compile(r"^[A-Za-z0-9_:-]{1,64}$")
# ADR 0062: pHash と長辺解像度 (px) を埋め込む正規 custom_id フォーマット。
# pHash は通常 imagehash の 16 桁 hex だが、DB の ``Image.phash`` 値をそのまま使えるよう
# hex 限定にはせず ``:`` 以外の custom_id 許容文字を受け付ける。
_PHASH_CUSTOM_ID_PATTERN = re.compile(r"^ph:(?P<phash>[A-Za-z0-9_-]+):le:(?P<long_edge>[0-9]+)$")


class ProviderBatchError(RuntimeError):
    """Provider Batch service の基底例外。

    Args:
        message: エラーメッセージ。
        details: ADR 0057 の CLI 構造化エラー ``details`` へそのまま転記される
            付加情報 (#1337: 結果ファイル削除済み時の ``affected_image_ids`` 等)。
        hint: ADR 0057 の CLI 構造化エラー ``hint`` へそのまま転記される対処ヒント。
    """

    def __init__(
        self,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.details: dict[str, Any] | None = dict(details) if details is not None else None
        self.hint: str | None = hint


_T = TypeVar("_T")

# #1152: 結果ファイルが provider 側で削除済み (保存期限切れ 404) を示す BatchJobError.code。
_RESULT_FILE_MISSING_CODES = frozenset({"result_file_missing"})
_RESULT_FILE_DOWNLOAD_CODE = "result_file_download_failed"
_NOT_FOUND_HINTS = ("no such file", "not found", "notfound", "404")
_JOB_MISSING_CODES = frozenset({"not_found", "job_not_found", "batch_not_found", "batch_job_not_found"})
_JOB_NOT_FOUND_HINTS = (
    "no such batch",
    "batch not found",
    "job not found",
    "does not exist",
    "not found",
    "notfound",
    "404",
)


class ProviderBatchJobNotFoundError(ProviderBatchError):
    """Provider 側に対象の batch job が存在しない (404 / not found)。"""


def _is_batch_job_error(error: BaseException) -> bool:
    """例外が image-annotator-lib の ``BatchJobError`` か型名で判定する (#1152)。

    image_annotator_lib を import すると torch/tensorflow の重い初期化が走り、テストでは
    モックされるため ``except BatchJobError`` が使えない。型名 + 構造化属性で duck-typing する。
    """
    return type(error).__name__ == "BatchJobError" or (
        hasattr(error, "code") and hasattr(error, "phase") and hasattr(error, "provider")
    )


def _is_result_file_gone(error: BaseException) -> bool:
    """BatchJobError が「結果ファイルが provider 側で削除済み (404/期限切れ)」かを判定する (#1152)。"""
    code = str(getattr(error, "code", "") or "")
    if code in _RESULT_FILE_MISSING_CODES:
        return True
    message = str(getattr(error, "message", "") or error).lower()
    return code == _RESULT_FILE_DOWNLOAD_CODE and any(hint in message for hint in _NOT_FOUND_HINTS)


def _is_batch_job_not_found(error: BaseException) -> bool:
    """BatchJobError が「batch job 自体が provider 側に存在しない (404)」かを判定する (#1476)。"""
    code = str(getattr(error, "code", "") or "")
    if code in _JOB_MISSING_CODES:
        return True
    message = str(getattr(error, "message", "") or error).lower()
    return code == "retrieve_failed" and any(hint in message for hint in _JOB_NOT_FOUND_HINTS)


def _batch_job_error_to_provider_error(error: BaseException) -> ProviderBatchError:
    """lib の ``BatchJobError`` を境界で :class:`ProviderBatchError` へ変換する (#1152)。

    結果ファイル削除済み (保存期限切れ 404) は専用メッセージで回収不能を明示する。
    それ以外は code 付きの一般メッセージにして widget の想定内ハンドリングへ載せる。
    """
    if _is_result_file_gone(error):
        return ProviderBatchError(
            "結果ファイルは provider 側で削除済みです（保存期限切れの可能性）。"
            "このジョブの結果は回収できません。再送は Annotate から行ってください。",
            # #1337: _fetch_from_adapter が job の未 import item から affected_image_ids を
            # 埋め、_errors.py が reason で retryable=True に分類する。
            details={"reason": "result_file_missing"},
            hint=(
                "details.affected_image_ids の image_id を "
                "`lorairo-cli batch submit --image-ids` で再送してください。"
            ),
        )
    if _is_batch_job_not_found(error):
        code = str(getattr(error, "code", "") or "not_found")
        return ProviderBatchJobNotFoundError(
            f"Provider batch job が provider 側に存在しません ({code}): {error}",
            details={"reason": "provider_job_missing"},
        )
    code = str(getattr(error, "code", "") or "error")
    return ProviderBatchError(f"Batch API の結果取得に失敗しました ({code}): {error}")


def _parse_mapped_image_ids(raw_request: str | None) -> list[int]:
    """ADR 0062 の ``raw_request.lorairo_image_ids`` (dedupe fan-out 群) を復元する。"""
    if not raw_request:
        return []
    try:
        payload = json.loads(raw_request)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(payload, Mapping):
        return []
    mapped = payload.get("lorairo_image_ids")
    if not isinstance(mapped, list):
        return []
    result: list[int] = []
    for value in mapped:
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            result.append(value)
    return result


def image_ids_for_batch_item(item: Any) -> list[int]:
    """DB item (``ProviderBatchItem``) から dedupe fan-out 込みの image_id 群を取り出す。

    ADR 0062: dedupe で統合した重複 image_id 群を ``raw_request`` の
    ``lorairo_image_ids`` (LoRAIro local) に保存している。これを読み戻して
    custom_id -> image_id[] の対応として使う。欠落時は代表 ``image_id`` のみを返す
    (旧フォーマット job との後方互換)。``item.image_id`` が ``None`` (未 submit 完了等)
    の場合は空リストを返す。

    Args:
        item: 対象の ``ProviderBatchItem`` (または同じ属性を持つオブジェクト)。

    Returns:
        annotation 反映 / 復旧対象の image_id のリスト。重複は除き、代表 image_id を
        先頭に必ず含む。
    """
    representative = getattr(item, "image_id", None)
    if representative is None:
        return []
    mapped = _parse_mapped_image_ids(getattr(item, "raw_request", None))
    if not mapped:
        return [representative]
    return list(dict.fromkeys([representative, *mapped]))


class ProviderBatchAdapterNotFoundError(ProviderBatchError):
    """指定 provider の adapter が登録されていない。"""


class InvalidProviderBatchStatusTransition(ProviderBatchError):
    """Provider Batch job status transition が許可されていない。"""


class InvalidProviderBatchRequest(ProviderBatchError):
    """Provider Batch submit request が ADR 0038 contract を満たしていない。"""


@dataclass(frozen=True)
class BatchSubmitItem:
    """LoRAIro から library batch API に渡す job item。"""

    custom_id: str
    image_id: int
    image_path: Path
    task_type: str = "annotation"
    model_id: int | None = None
    raw_request: ProviderBatchRawPayload = None


@dataclass(frozen=True)
class BatchSubmitRequest:
    """Provider 非依存の batch submit request。

    Provider 固有 payload 構築、upload、response parse は image-annotator-lib 側に閉じ込める。
    """

    provider: str
    endpoint: str
    litellm_model_id: str
    prompt_profile: str
    api_keys: Mapping[str, str]
    items: tuple[BatchSubmitItem, ...]
    model_id: int | None = None
    description: str | None = None
    request_artifact_path: Path | None = None
    raw_provider_payload: ProviderBatchRawPayload = None


@dataclass(frozen=True)
class BatchJobHandle:
    """Provider batch job の stable handle。"""

    provider: str
    provider_job_id: str
    api_keys: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class BatchSubmitMetadata:
    """Provider batch submit 時に LoRAIro 側から渡す metadata。"""

    provider: str
    endpoint: str | None = None
    model_id: int | None = None
    request_count: int = 0
    input_artifact_path: str | None = None
    raw_provider_payload: ProviderBatchRawPayload = None


@dataclass(frozen=True)
class ProviderBatchSubmission:
    """Provider adapter の submit 結果。"""

    provider_job_id: str
    provider_status: str
    status: str | None = None
    request_count: int | None = None
    submitted_at: datetime | None = None
    expires_at: datetime | None = None
    raw_provider_payload: ProviderBatchRawPayload = None


@dataclass(frozen=True)
class ProviderBatchStatus:
    """Provider adapter の retrieve / cancel 結果。"""

    provider_job_id: str
    provider_status: str
    status: str | None = None
    request_count: int | None = None
    succeeded_count: int | None = None
    failed_count: int | None = None
    canceled_count: int | None = None
    expired_count: int | None = None
    submitted_at: datetime | None = None
    completed_at: datetime | None = None
    canceled_at: datetime | None = None
    expires_at: datetime | None = None
    raw_provider_payload: ProviderBatchRawPayload = None


@dataclass(frozen=True)
class ProviderBatchArtifactRef:
    """Downloaded provider batch artifact metadata."""

    artifact_type: str
    local_path: Path
    provider_file_id: str | None = None
    sha256: str | None = None


@dataclass(frozen=True)
class ProviderBatchArtifacts:
    """Provider adapter の download_results 結果。"""

    provider_job_id: str
    artifacts: tuple[ProviderBatchArtifactRef, ...] = field(default_factory=tuple)
    raw_provider_payload: ProviderBatchRawPayload = None


@dataclass(frozen=True)
class ProviderBatchResultItem:
    """Provider-neutral normalized batch result item."""

    custom_id: str
    status: str
    annotation: Any | None = None
    error_type: str | None = None
    error_message: str | None = None
    raw_response: ProviderBatchRawPayload = None


@dataclass(frozen=True)
class ProviderBatchFetchResult:
    """Provider adapter の normalized fetch/import 結果。"""

    provider_job_id: str
    provider_status: str
    status: str | None = None
    request_count: int | None = None
    succeeded_count: int | None = None
    failed_count: int | None = None
    canceled_count: int | None = None
    expired_count: int | None = None
    completed_at: datetime | None = None
    expires_at: datetime | None = None
    artifacts: tuple[ProviderBatchArtifactRef, ...] = field(default_factory=tuple)
    items: tuple[ProviderBatchResultItem, ...] = field(default_factory=tuple)
    raw_provider_payload: ProviderBatchRawPayload = None


class ProviderBatchAdapter(Protocol):
    """image-annotator-lib batch API client interface."""

    provider: str

    def submit_batch(self, request: BatchSubmitRequest) -> ProviderBatchSubmission:
        """Provider batch job を投入する。"""
        ...

    def retrieve_batch(self, handle: BatchJobHandle) -> ProviderBatchStatus:
        """Provider batch job の最新状態を取得する。"""
        ...

    def cancel_batch(self, handle: BatchJobHandle) -> ProviderBatchStatus:
        """Provider batch job を cancel する。"""
        ...

    def fetch_batch_results(
        self, handle: BatchJobHandle, destination_dir: Path
    ) -> ProviderBatchFetchResult:
        """Provider batch job の normalized result と artifacts を取得する。"""
        ...


_COMMON_STATUSES = {
    "draft",
    "submitted",
    "validating",
    "running",
    "completed",
    "failed",
    "canceling",
    "canceled",
    "expired",
    "imported",
    # #1739: provider 側では completed だが結果ファイルが削除済みで回収できない終端 status。
    "unrecoverable",
}
# #1739: 結果ファイル削除済み (保存期限切れ) で回収不能になったジョブの終端 status。
UNRECOVERABLE_BATCH_STATUS = "unrecoverable"
# provider 側は completed のままでも、LoRAIro 側では completed の先へ進んだ終端 status。
# 状態確認で provider が completed を返しても completed へ戻さない (#1739 unrecoverable / #1743 imported)。
_LORAIRO_TERMINAL_AFTER_COMPLETED: frozenset[str] = frozenset({"imported", UNRECOVERABLE_BATCH_STATUS})
# ADR 0038 共通 status 語彙の公開ビュー (DB 整合点検 ADR 0099 が参照する)。
COMMON_BATCH_STATUSES: frozenset[str] = frozenset(_COMMON_STATUSES)

_PROVIDER_STATUS_MAP: dict[str, dict[str, str]] = {
    "openai": {
        "validating": "validating",
        "in_progress": "running",
        "finalizing": "running",
        "completed": "completed",
        "failed": "failed",
        "expired": "expired",
        "cancelling": "canceling",
        "canceling": "canceling",
        "cancelled": "canceled",
        "canceled": "canceled",
    },
    "anthropic": {
        "in_progress": "running",
        "canceling": "canceling",
        "canceled": "canceled",
        "ended": "completed",
        "completed": "completed",
        "failed": "failed",
        "expired": "expired",
    },
    "google": {
        "JOB_STATE_PENDING": "validating",
        "JOB_STATE_QUEUED": "validating",
        "JOB_STATE_RUNNING": "running",
        "JOB_STATE_SUCCEEDED": "completed",
        "JOB_STATE_PARTIALLY_SUCCEEDED": "completed",
        "JOB_STATE_FAILED": "failed",
        "JOB_STATE_CANCELLING": "canceling",
        "JOB_STATE_CANCELLED": "canceled",
        "JOB_STATE_EXPIRED": "expired",
        "pending": "validating",
        "running": "running",
        "succeeded": "completed",
        "partially_succeeded": "completed",
        "failed": "failed",
        "cancelled": "canceled",
        "canceled": "canceled",
    },
}

_ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "draft": {
        "submitted",
        "validating",
        "running",
        "completed",
        "failed",
        "canceling",
        "canceled",
        "expired",
    },
    "submitted": {"validating", "running", "completed", "failed", "canceling", "canceled", "expired"},
    "validating": {"running", "completed", "failed", "canceling", "canceled", "expired"},
    "running": {"completed", "failed", "canceling", "canceled", "expired"},
    "canceling": {"completed", "canceled", "failed"},
    "completed": {"imported", UNRECOVERABLE_BATCH_STATUS},
    "failed": set(),
    "canceled": set(),
    "expired": set(),
    "imported": set(),
    UNRECOVERABLE_BATCH_STATUS: set(),
}


class ProviderBatchJobService:
    """Provider Batch API job lifecycle service."""

    def __init__(
        self,
        repository: ProviderBatchRepository,
        adapters: Mapping[str, ProviderBatchAdapter] | None = None,
    ) -> None:
        self._repository = repository
        self._adapters = {
            self._normalize_provider_name(name): adapter for name, adapter in (adapters or {}).items()
        }

    def register_adapter(self, adapter: ProviderBatchAdapter) -> None:
        """Provider adapter を追加登録する。"""
        self._adapters[self._normalize_provider_name(adapter.provider)] = adapter

    @staticmethod
    def build_custom_id(phash: str, long_edge: int) -> str:
        """ADR 0062 の custom_id を生成する。

        画像レコード ID ではなく、知覚ハッシュ (pHash) とアノテーション対象素材の
        長辺解像度を組み合わせて素材実体に寄せた突合キーを作る。同一 pHash かつ
        同一長辺の素材は同じ custom_id になり、batch 内 dedupe の単位になる。

        Args:
            phash: 画像の pHash (``imagehash.phash`` の hex 文字列表現)。
            long_edge: アノテーション対象素材の長辺解像度 (ピクセル)。

        Returns:
            ``ph:{phash}:le:{long_edge}`` 形式の custom_id。

        Raises:
            InvalidProviderBatchRequest: pHash が空、長辺が非正、または生成結果が
                custom_id 制約 (ASCII / 長さ <=64) を満たさない場合。
        """
        normalized_phash = phash.strip()
        if not normalized_phash:
            raise InvalidProviderBatchRequest("custom_id 生成には pHash が必要です")
        if long_edge <= 0:
            raise InvalidProviderBatchRequest(f"custom_id 生成には正の長辺解像度が必要です: {long_edge!r}")
        custom_id = f"ph:{normalized_phash}:le:{long_edge}"
        if _CUSTOM_ID_PATTERN.fullmatch(custom_id) is None:
            raise InvalidProviderBatchRequest(f"生成した custom_id が不正です: {custom_id!r}")
        return custom_id

    @staticmethod
    def parse_custom_id(custom_id: str) -> tuple[str, int] | None:
        """ADR 0062 の custom_id から pHash と長辺解像度を取り出す。

        Args:
            custom_id: ``ph:{phash}:le:{long_edge}`` 形式の custom_id。

        Returns:
            ``(phash, long_edge)`` のタプル。フォーマットに合致しない場合は ``None``。
        """
        match = _PHASH_CUSTOM_ID_PATTERN.fullmatch(custom_id.strip())
        if match is None:
            return None
        return match.group("phash"), int(match.group("long_edge"))

    def submit_batch(self, request: BatchSubmitRequest) -> int:
        """Provider batch job を投入し、job/items を DB に保存する。"""
        request = replace(
            request,
            provider=self._normalize_provider_name(request.provider),
            api_keys=self._normalize_api_keys(request.api_keys),
        )
        self._validate_submit_request(request)
        adapter = self._get_adapter(request.provider)
        submission = adapter.submit_batch(request)
        status = self.normalize_status(
            request.provider,
            submission.status or submission.provider_status,
        )
        request_count = (
            submission.request_count if submission.request_count is not None else len(request.items)
        )

        job_id = self._repository.create_provider_batch_job_with_items(
            {
                "provider": request.provider,
                "provider_job_id": submission.provider_job_id,
                "status": status,
                "provider_status": submission.provider_status,
                "endpoint": request.endpoint,
                "model_id": request.model_id,
                "request_count": request_count,
                "submitted_at": submission.submitted_at,
                "expires_at": submission.expires_at,
                "input_artifact_path": str(request.request_artifact_path)
                if request.request_artifact_path is not None
                else None,
                "raw_provider_payload": self._serialize_payload(
                    submission.raw_provider_payload
                    if submission.raw_provider_payload is not None
                    else request.raw_provider_payload
                ),
            },
            [
                {
                    "job_id": 0,
                    "custom_id": item.custom_id,
                    "image_id": item.image_id,
                    "model_id": item.model_id if item.model_id is not None else request.model_id,
                    "task_type": item.task_type,
                    "status": status,
                    "raw_request": self._serialize_payload(item.raw_request),
                }
                for item in request.items
            ],
        )
        logger.info(
            f"Provider batch job submitted: provider={request.provider}, "
            f"provider_job_id={submission.provider_job_id}, job_id={job_id}, status={status}, "
            f"items={len(request.items)}"
        )
        return job_id

    def submit(self, request_file: Path, metadata: BatchSubmitMetadata) -> int:
        """Provider batch job を投入し、DB job を作成する。

        互換 wrapper。新規経路は ADR 0038 の ``submit_batch()`` を使う。
        """
        provider = self._normalize_provider_name(metadata.provider)
        adapter = self._get_adapter(provider)
        if not hasattr(adapter, "submit"):
            raise ProviderBatchError(
                "Legacy submit() requires a legacy adapter with submit(). "
                "Use submit_batch() for ADR 0038 batch clients."
            )
        submission = adapter.submit(request_file, metadata)
        status = self.normalize_status(
            provider,
            submission.status or submission.provider_status,
        )

        job_id = self._repository.create_provider_batch_job(
            {
                "provider": provider,
                "provider_job_id": submission.provider_job_id,
                "status": status,
                "provider_status": submission.provider_status,
                "endpoint": metadata.endpoint,
                "model_id": metadata.model_id,
                "request_count": submission.request_count
                if submission.request_count is not None
                else metadata.request_count,
                "submitted_at": submission.submitted_at,
                "expires_at": submission.expires_at,
                "input_artifact_path": metadata.input_artifact_path or str(request_file),
                "raw_provider_payload": self._serialize_payload(
                    submission.raw_provider_payload
                    if submission.raw_provider_payload is not None
                    else metadata.raw_provider_payload
                ),
            }
        )
        logger.info(
            f"Provider batch job submitted: provider={provider}, "
            f"provider_job_id={submission.provider_job_id}, job_id={job_id}, status={status}"
        )
        return job_id

    def fetch_remote_status_readonly(
        self,
        job: int | ProviderBatchJob | Any,
        api_keys: Mapping[str, str] | None = None,
    ) -> ProviderBatchStatus:
        """Provider から最新 status を read-only で取得する (DB を一切更新しない、#1476)。"""
        target = self._require_job(job) if isinstance(job, int) else job
        job_id = getattr(target, "id", getattr(target, "job_id", None))
        provider_job_id = getattr(target, "provider_job_id", None)
        provider = str(getattr(target, "provider", ""))
        if not provider_job_id:
            raise ProviderBatchError(f"provider_job_id が未設定です: job_id={job_id}")

        adapter = self._get_adapter(provider)
        handle = BatchJobHandle(
            provider=provider,
            provider_job_id=provider_job_id,
            api_keys=self._normalize_api_keys(api_keys or {}),
        )
        if hasattr(adapter, "retrieve_batch"):
            provider_status = self._run_adapter(lambda: adapter.retrieve_batch(handle))
        else:
            provider_status = self._run_adapter(
                lambda: adapter.retrieve(provider_job_id)  # type: ignore[attr-defined]
            )
        if provider_status.provider_job_id != provider_job_id:
            raise ProviderBatchError(
                "Provider batch adapter response job ID mismatch: "
                f"job_id={job_id}, expected={provider_job_id}, actual={provider_status.provider_job_id}"
            )
        return provider_status

    inspect_remote_job = fetch_remote_status_readonly

    def refresh(self, job_id: int, api_keys: Mapping[str, str] | None = None) -> ProviderBatchJob:
        """Provider から最新 status を取得し、DB job を更新する。"""
        job = self._require_job(job_id)
        provider_status = self.fetch_remote_status_readonly(job, api_keys=api_keys)
        return self._apply_status(job, provider_status)

    def cancel(self, job_id: int, api_keys: Mapping[str, str] | None = None) -> ProviderBatchJob:
        """Provider batch job を cancel し、DB job を更新する。"""
        job = self._require_job(job_id)
        if job.provider_job_id is None:
            raise ProviderBatchError(f"provider_job_id が未設定です: job_id={job_id}")
        self.validate_transition(job.status, "canceling")

        adapter = self._get_adapter(job.provider)
        if hasattr(adapter, "cancel_batch"):
            provider_status = self._run_adapter(
                lambda: adapter.cancel_batch(self._build_handle(job, api_keys))
            )
        else:
            provider_status = self._run_adapter(
                lambda: adapter.cancel(job.provider_job_id)  # type: ignore[attr-defined]
            )
        return self._apply_status(job, provider_status)

    def download_results(
        self,
        job_id: int,
        destination_dir: Path,
        api_keys: Mapping[str, str] | None = None,
    ) -> ProviderBatchArtifacts:
        """Provider result artifacts を download し、artifact records を保存する。

        互換 wrapper。正規化済み result item を扱う新規経路は ``fetch_results()`` を使う。
        """
        fetch_result = self.fetch_results(job_id, destination_dir, api_keys=api_keys)
        return ProviderBatchArtifacts(
            provider_job_id=fetch_result.provider_job_id,
            artifacts=fetch_result.artifacts,
            raw_provider_payload=fetch_result.raw_provider_payload,
        )

    def fetch_results(
        self,
        job_id: int,
        destination_dir: Path,
        api_keys: Mapping[str, str] | None = None,
    ) -> ProviderBatchFetchResult:
        """Provider result を取得し、job/artifact metadata を保存する。"""
        job = self._require_job(job_id)
        if job.provider_job_id is None:
            raise ProviderBatchError(f"provider_job_id が未設定です: job_id={job_id}")

        fetch_result = self._fetch_from_adapter(job, destination_dir, api_keys)
        self._validate_provider_job_id(job, fetch_result.provider_job_id)

        updates = self._register_fetch_artifacts(job_id, fetch_result.artifacts)
        updates.update(self._build_fetch_job_updates(job, fetch_result))
        if fetch_result.raw_provider_payload is not None:
            updates["raw_provider_payload"] = self._serialize_payload(fetch_result.raw_provider_payload)
        if updates:
            self._repository.update_provider_batch_job(job_id, updates)

        return fetch_result

    def _run_adapter(self, operation: Callable[[], _T]) -> _T:
        """adapter 呼び出しを実行し、lib の ``BatchJobError`` を ``ProviderBatchError`` へ変換する (#1152)。

        想定内の provider batch エラー (結果ファイル削除済み等) を widget の
        ``except ProviderBatchError`` に載せる。既に ``ProviderBatchError`` なら素通し、
        それ以外の想定外例外はそのまま伝播させる。
        """
        try:
            return operation()
        except ProviderBatchError:
            raise
        except Exception as e:
            if not _is_batch_job_error(e):
                raise
            raise _batch_job_error_to_provider_error(e) from e

    def _fetch_from_adapter(
        self,
        job: ProviderBatchJob,
        destination_dir: Path,
        api_keys: Mapping[str, str] | None,
    ) -> ProviderBatchFetchResult:
        adapter = self._get_adapter(job.provider)
        try:
            if hasattr(adapter, "fetch_batch_results"):
                raw_result = self._run_adapter(
                    lambda: adapter.fetch_batch_results(self._build_handle(job, api_keys), destination_dir)
                )
            else:
                raw_result = self._run_adapter(
                    lambda: adapter.download_results(  # type: ignore[attr-defined]
                        job.provider_job_id,
                        destination_dir,
                    )
                )
        except ProviderBatchError as error:
            self._attach_affected_image_ids(error, job.id)
            self._mark_unrecoverable_if_result_missing(error, job)
            raise
        return self._coerce_fetch_result(raw_result, job.provider_job_id or "")

    def _attach_affected_image_ids(self, error: ProviderBatchError, job_id: int) -> None:
        """結果ファイル削除済みエラーに未 import item の image_id 一覧を付与する (#1337)。

        ``_batch_job_error_to_provider_error`` が ``details.reason`` を
        ``result_file_missing`` にマークしたエラーのみを対象にする。そうでない
        ``ProviderBatchError`` (一過性の取得失敗等) には手を加えない。
        """
        details = error.details
        if not isinstance(details, dict) or details.get("reason") != "result_file_missing":
            return
        items = self._repository.list_provider_batch_items(job_id)
        affected_image_ids = sorted(
            {
                image_id
                for item in items
                if item.status != "imported"
                for image_id in image_ids_for_batch_item(item)
            }
        )
        error.details = {**details, "affected_image_ids": affected_image_ids}

    def _mark_unrecoverable_if_result_missing(
        self, error: ProviderBatchError, job: ProviderBatchJob
    ) -> None:
        """結果ファイル削除済みの completed ジョブを回収不能 (終端) へ移す (#1739)。

        ``completed`` のまま残すと「完了分を一括取込」と未取込バッジの対象に残り続け、
        取込のたびに同じ失敗を繰り返す。判定はメッセージ文字列ではなく、境界変換で付与した
        ``details.reason == "result_file_missing"`` で行う。一過性の取得失敗は再試行できるよう
        status を変えない。
        """
        details = error.details
        if not isinstance(details, dict) or details.get("reason") != "result_file_missing":
            return
        if job.status != "completed":
            return
        self.validate_transition(job.status, UNRECOVERABLE_BATCH_STATUS)
        self._repository.update_provider_batch_job(job.id, {"status": UNRECOVERABLE_BATCH_STATUS})
        logger.debug(f"バッチAPIジョブ {job.id} は結果ファイル削除済みのため回収不能として記録しました")

    def _register_fetch_artifacts(
        self,
        job_id: int,
        artifacts: tuple[ProviderBatchArtifactRef, ...],
    ) -> dict[str, Any]:
        updates: dict[str, Any] = {}
        existing_artifact_keys = {
            (registered.artifact_type, registered.local_path)
            for registered in self._repository.list_provider_batch_artifacts(job_id)
        }
        for artifact in artifacts:
            local_path = str(artifact.local_path)
            artifact_key = (artifact.artifact_type, local_path)
            if artifact_key not in existing_artifact_keys:
                self._repository.create_provider_batch_artifact(
                    {
                        "job_id": job_id,
                        "artifact_type": artifact.artifact_type,
                        "local_path": local_path,
                        "provider_file_id": artifact.provider_file_id,
                        "sha256": artifact.sha256,
                    }
                )
                existing_artifact_keys.add(artifact_key)
            if artifact.artifact_type == "input":
                updates["input_artifact_path"] = local_path
            elif artifact.artifact_type == "output":
                updates["output_artifact_path"] = local_path
            elif artifact.artifact_type == "error":
                updates["error_artifact_path"] = local_path
        return updates

    def _build_fetch_job_updates(
        self,
        job: ProviderBatchJob,
        fetch_result: ProviderBatchFetchResult,
    ) -> dict[str, Any]:
        updates: dict[str, Any] = {}
        provider_status = fetch_result.status or fetch_result.provider_status
        if provider_status:
            next_status = self.normalize_status(job.provider, provider_status)
            if not (job.status == "imported" and next_status == "completed"):
                self.validate_transition(job.status, next_status)
                updates["status"] = next_status
            updates["provider_status"] = fetch_result.provider_status
        optional_fields = {
            "request_count": fetch_result.request_count,
            "succeeded_count": fetch_result.succeeded_count,
            "failed_count": fetch_result.failed_count,
            "canceled_count": fetch_result.canceled_count,
            "expired_count": fetch_result.expired_count,
            "completed_at": fetch_result.completed_at,
            "expires_at": fetch_result.expires_at,
        }
        updates.update({key: value for key, value in optional_fields.items() if value is not None})
        return updates

    @classmethod
    def normalize_status(cls, provider: str, provider_status: str) -> str:
        """provider 固有 status を ADR 0038 共通 status に変換する。"""
        status = provider_status.strip()
        if status in _COMMON_STATUSES:
            return status

        provider_map = _PROVIDER_STATUS_MAP.get(cls._normalize_provider_name(provider), {})
        normalized = provider_map.get(status) or provider_map.get(status.lower())
        if normalized is None:
            raise ProviderBatchError(
                f"未対応の provider status: provider={provider}, status={provider_status}"
            )
        return normalized

    @classmethod
    def validate_transition(cls, current_status: str, next_status: str) -> None:
        """ADR 0038 共通 status transition を検証する。"""
        if current_status == next_status:
            return
        allowed = _ALLOWED_TRANSITIONS.get(current_status)
        if allowed is None:
            raise ProviderBatchError(f"未対応の現在 status: {current_status}")
        if next_status not in allowed:
            raise InvalidProviderBatchStatusTransition(
                f"Provider batch status transition は許可されていません: {current_status} -> {next_status}"
            )

    def _apply_status(
        self, job: ProviderBatchJob, provider_status: ProviderBatchStatus
    ) -> ProviderBatchJob:
        self._validate_provider_job_id(job, provider_status.provider_job_id)
        next_status = self.normalize_status(
            job.provider, provider_status.status or provider_status.provider_status
        )
        if job.status in _LORAIRO_TERMINAL_AFTER_COMPLETED and next_status == "completed":
            # #1739 / #1743: provider 側は completed のままだが、LoRAIro 側では取込済み
            # (imported) または回収不能 (unrecoverable) へ進んでいる。completed へ戻すと遷移
            # エラーや一括取込の対象への復帰になるため、LoRAIro 側の終端 status を保つ。
            next_status = job.status
        self.validate_transition(job.status, next_status)

        updates: dict[str, Any] = {
            "status": next_status,
            "provider_status": provider_status.provider_status,
        }
        if provider_status.raw_provider_payload is not None:
            updates["raw_provider_payload"] = self._serialize_payload(provider_status.raw_provider_payload)
        optional_fields = {
            "request_count": provider_status.request_count,
            "succeeded_count": provider_status.succeeded_count,
            "failed_count": provider_status.failed_count,
            "canceled_count": provider_status.canceled_count,
            "expired_count": provider_status.expired_count,
            "submitted_at": provider_status.submitted_at,
            "completed_at": provider_status.completed_at,
            "canceled_at": provider_status.canceled_at,
            "expires_at": provider_status.expires_at,
        }
        updates.update({key: value for key, value in optional_fields.items() if value is not None})

        self._repository.update_provider_batch_job(job.id, updates)
        refreshed = self._repository.get_provider_batch_job(job.id)
        if refreshed is None:
            raise ProviderBatchError(f"更新後の provider batch job が見つかりません: job_id={job.id}")
        return refreshed

    @classmethod
    def _coerce_fetch_result(
        cls,
        result: ProviderBatchFetchResult | ProviderBatchArtifacts | Mapping[str, Any] | Any,
        fallback_provider_job_id: str,
    ) -> ProviderBatchFetchResult:
        if isinstance(result, ProviderBatchFetchResult):
            return result
        if isinstance(result, ProviderBatchArtifacts):
            return ProviderBatchFetchResult(
                provider_job_id=result.provider_job_id,
                provider_status="",
                artifacts=result.artifacts,
                raw_provider_payload=result.raw_provider_payload,
            )
        if isinstance(result, Mapping):
            provider_job_id = cls._optional_str(result.get("provider_job_id")) or fallback_provider_job_id
            provider_status = cls._optional_str(result.get("provider_status") or result.get("status")) or ""
            return ProviderBatchFetchResult(
                provider_job_id=provider_job_id,
                provider_status=provider_status,
                status=cls._optional_str(result.get("status")),
                request_count=cls._optional_int(result.get("request_count")),
                succeeded_count=cls._optional_int(result.get("succeeded_count")),
                failed_count=cls._optional_int(result.get("failed_count")),
                canceled_count=cls._optional_int(result.get("canceled_count")),
                expired_count=cls._optional_int(result.get("expired_count")),
                completed_at=cls._optional_datetime(result.get("completed_at")),
                expires_at=cls._optional_datetime(result.get("expires_at")),
                artifacts=tuple(
                    cls._coerce_artifact_ref(artifact) for artifact in result.get("artifacts") or ()
                ),
                items=tuple(cls._coerce_result_item(item) for item in result.get("items") or ()),
                raw_provider_payload=result.get("raw_provider_payload"),
            )

        provider_job_id = (
            cls._optional_str(getattr(result, "provider_job_id", None)) or fallback_provider_job_id
        )
        provider_status = (
            cls._optional_str(getattr(result, "provider_status", None) or getattr(result, "status", None))
            or ""
        )
        return ProviderBatchFetchResult(
            provider_job_id=provider_job_id,
            provider_status=provider_status,
            status=cls._optional_str(getattr(result, "status", None)),
            request_count=cls._optional_int(getattr(result, "request_count", None)),
            succeeded_count=cls._optional_int(getattr(result, "succeeded_count", None)),
            failed_count=cls._optional_int(getattr(result, "failed_count", None)),
            canceled_count=cls._optional_int(getattr(result, "canceled_count", None)),
            expired_count=cls._optional_int(getattr(result, "expired_count", None)),
            completed_at=cls._optional_datetime(getattr(result, "completed_at", None)),
            expires_at=cls._optional_datetime(getattr(result, "expires_at", None)),
            artifacts=tuple(
                cls._coerce_artifact_ref(artifact) for artifact in getattr(result, "artifacts", ()) or ()
            ),
            items=tuple(cls._coerce_result_item(item) for item in getattr(result, "items", ()) or ()),
            raw_provider_payload=getattr(result, "raw_provider_payload", None),
        )

    @classmethod
    def _coerce_artifact_ref(
        cls,
        artifact: ProviderBatchArtifactRef | Mapping[str, Any] | Any,
    ) -> ProviderBatchArtifactRef:
        if isinstance(artifact, ProviderBatchArtifactRef):
            return artifact
        if isinstance(artifact, Mapping):
            return ProviderBatchArtifactRef(
                artifact_type=str(artifact["artifact_type"]),
                local_path=Path(artifact["local_path"]),
                provider_file_id=cls._optional_str(artifact.get("provider_file_id")),
                sha256=cls._optional_str(artifact.get("sha256")),
            )
        return ProviderBatchArtifactRef(
            artifact_type=str(artifact.artifact_type),
            local_path=Path(artifact.local_path),
            provider_file_id=cls._optional_str(getattr(artifact, "provider_file_id", None)),
            sha256=cls._optional_str(getattr(artifact, "sha256", None)),
        )

    @classmethod
    def _coerce_result_item(
        cls, item: ProviderBatchResultItem | Mapping[str, Any] | Any
    ) -> ProviderBatchResultItem:
        if isinstance(item, ProviderBatchResultItem):
            return item
        if isinstance(item, Mapping):
            error = item.get("error")
            return ProviderBatchResultItem(
                custom_id=str(item["custom_id"]),
                status=str(item["status"]),
                annotation=item.get("annotation"),
                error_type=cls._optional_str(
                    item.get("error_type") or cls._extract_error_field(error, "type")
                ),
                error_message=cls._optional_str(
                    item.get("error_message")
                    or item.get("message")
                    or cls._extract_error_field(error, "message")
                ),
                raw_response=item.get("raw_response"),
            )
        error = getattr(item, "error", None)
        return ProviderBatchResultItem(
            custom_id=str(item.custom_id),
            status=str(item.status),
            annotation=getattr(item, "annotation", None),
            error_type=cls._optional_str(
                getattr(item, "error_type", None) or cls._extract_error_field(error, "type")
            ),
            error_message=cls._optional_str(
                getattr(item, "error_message", None) or cls._extract_error_field(error, "message")
            ),
            raw_response=getattr(item, "raw_response", None),
        )

    def _require_job(self, job_id: int) -> ProviderBatchJob:
        job = self._repository.get_provider_batch_job(job_id)
        if job is None:
            raise ProviderBatchError(f"Provider batch job が見つかりません: job_id={job_id}")
        return job

    def _get_adapter(self, provider: str) -> ProviderBatchAdapter:
        adapter = self._adapters.get(self._normalize_provider_name(provider))
        if adapter is None:
            raise ProviderBatchAdapterNotFoundError(f"Provider batch adapter 未登録: {provider}")
        return adapter

    def _build_handle(self, job: ProviderBatchJob, api_keys: Mapping[str, str] | None) -> BatchJobHandle:
        if job.provider_job_id is None:
            raise ProviderBatchError(f"provider_job_id が未設定です: job_id={job.id}")
        return BatchJobHandle(
            provider=job.provider,
            provider_job_id=job.provider_job_id,
            api_keys=self._normalize_api_keys(api_keys or {}),
        )

    @classmethod
    def _validate_submit_request(cls, request: BatchSubmitRequest) -> None:
        # ADR 0062: custom_id は pHash + 長辺解像度由来 (image_id 直結ではない)。
        # ここでは frozen フォーマット適合と batch 内一意性 (= 同一素材の重複投入禁止)
        # を検証する。custom_id -> image_id[] の対応は呼び出し側 (workflow) が保持する。
        if not request.items:
            raise InvalidProviderBatchRequest("batch submit item が空です")
        custom_ids: set[str] = set()
        for item in request.items:
            if _CUSTOM_ID_PATTERN.fullmatch(item.custom_id) is None:
                raise InvalidProviderBatchRequest(f"不正な custom_id です: {item.custom_id!r}")
            if cls.parse_custom_id(item.custom_id) is None:
                raise InvalidProviderBatchRequest(
                    f"custom_id は ph:{{phash}}:le:{{long_edge}} 形式である必要があります: {item.custom_id!r}"
                )
            if item.custom_id in custom_ids:
                raise InvalidProviderBatchRequest(
                    f"同一素材 (custom_id) が重複投入されています: {item.custom_id!r}"
                )
            custom_ids.add(item.custom_id)

    @staticmethod
    def _normalize_api_keys(api_keys: Mapping[str, str]) -> dict[str, str]:
        key_aliases = {
            "openai_key": "openai",
            "claude_key": "anthropic",
            "anthropic_key": "anthropic",
            "google_key": "google",
            "openrouter_key": "openrouter",
        }
        normalized: dict[str, str] = {}
        for key, value in api_keys.items():
            if not value or not value.strip():
                continue
            normalized[key_aliases.get(key, key)] = value
        return normalized

    @staticmethod
    def _validate_provider_job_id(job: ProviderBatchJob, provider_job_id: str) -> None:
        if job.provider_job_id != provider_job_id:
            raise ProviderBatchError(
                "Provider batch adapter response job ID mismatch: "
                f"job_id={job.id}, expected={job.provider_job_id}, actual={provider_job_id}"
            )

    @staticmethod
    def _normalize_provider_name(provider: str) -> str:
        return provider.strip().lower()

    @staticmethod
    def _optional_str(value: Any) -> str | None:
        if value is None:
            return None
        return str(value)

    @staticmethod
    def _optional_int(value: Any) -> int | None:
        if value is None:
            return None
        return int(value)

    @staticmethod
    def _optional_datetime(value: Any) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value
        if isinstance(value, str):
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        raise ProviderBatchError(f"datetime に変換できない値です: {value!r}")

    @staticmethod
    def _extract_error_field(error: Any, field_name: str) -> Any:
        if error is None:
            return None
        if isinstance(error, Mapping):
            return error.get(field_name) or error.get(f"error_{field_name}")
        return getattr(error, field_name, None) or getattr(error, f"error_{field_name}", None)

    @staticmethod
    def _serialize_payload(payload: ProviderBatchRawPayload) -> str | None:
        if payload is None:
            return None
        if isinstance(payload, str):
            return payload
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)

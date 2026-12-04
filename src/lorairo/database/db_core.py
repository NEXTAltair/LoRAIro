"""DBコア設定、エンジン、セッション管理

このモジュールは、SQLAlchemy を使用したデータベース接続の初期化とセッション管理を行います。
設定値（データベースパス、タグDB情報など）は `src/lorairo/utils/config.py` を介して
`config/lorairo.toml` から読み込まれます。
"""

import os
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# SQLAlchemy imports
from sqlalchemy import StaticPool, create_engine, event, inspect, select, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from ..utils.config import get_config, get_runtime_configuration
from ..utils.log import logger
from .db_errors import EMPTY_REVISION_GRAPH_ATTRIBUTE

# --- Configuration --- #

# Load configuration using the central config utility
config = get_config()
db_config = config.get("database", {})
dir_config = config.get("directories", {})

# SQLite 書き込みロック競合時の待機時間 (ミリ秒)。GUI/CLI 併用時の一時的な
# `database is locked` を即時失敗させず、この時間まで再試行待機する (Issue #767)。
BUSY_TIMEOUT_MS: int = int(db_config.get("busy_timeout_ms", 30000))
IMG_DB_FILENAME: str = str(db_config.get("image_db_filename", "image_database.db"))


def get_project_dir(
    base_dir_name: str,
    project_name: str,
    *,
    reuse_existing: bool = False,
) -> Path:
    """プロジェクトディレクトリを生成（任意名前_日付_連番形式）

    Args:
        base_dir_name: ベースディレクトリ名 (例: "lorairo_data")
        project_name: プロジェクト名 (例: "main_dataset", "猫画像")
        reuse_existing: True の場合、同名の既存プロジェクトディレクトリがあれば
            最新のものを再利用する (#1547)。

    Returns:
        Path: 生成または再利用されたプロジェクトディレクトリパス
    """
    from datetime import datetime

    base_dir = Path(base_dir_name)
    base_dir.mkdir(exist_ok=True)

    if reuse_existing:
        existing_dir = find_latest_existing_project_dir(base_dir, project_name)
        if existing_dir is not None:
            logger.info(f"既存のプロジェクトディレクトリを再利用します: {existing_dir}")
            return existing_dir

    today = datetime.now().strftime("%Y%m%d")

    # ファイルシステム安全な文字に正規化
    safe_name = sanitize_project_name(project_name)
    pattern = f"{safe_name}_{today}_"

    # 既存プロジェクトから連番を決定
    existing = [d.name for d in base_dir.iterdir() if d.is_dir() and d.name.startswith(pattern)]

    if not existing:
        next_num = 1
    else:
        # 連番部分を抽出（最後のアンダースコア以降）
        numbers = []
        for name in existing:
            parts = name.split("_")
            if len(parts) >= 3 and parts[-1].isdigit():
                numbers.append(int(parts[-1]))
        next_num = max(numbers, default=0) + 1

    project_dir = base_dir / f"{safe_name}_{today}_{next_num:03d}"
    project_dir.mkdir(exist_ok=True)
    logger.info(f"新しいプロジェクトディレクトリを作成しました: {project_dir}")
    return project_dir


def sanitize_project_name(name: str) -> str:
    """プロジェクト名をファイルシステム安全な形式に変換"""
    import re

    # Windows/Linux共通で問題となる文字のみ置換
    invalid_chars = r'[<>:"/\\|?*]'
    return re.sub(invalid_chars, "_", name)


def find_latest_existing_project_dir(
    base_dir: Path,
    project_name: str,
    *,
    require_db: bool = False,
) -> Path | None:
    """既存プロジェクトディレクトリ ({project_name}_YYYYMMDD_NNN) のうち最新のものを返す (#1547)。

    Args:
        base_dir: プロジェクト親ディレクトリ。
        project_name: プロジェクト名。
        require_db: True の場合、image_database.db を含むディレクトリのみ対象とする。

    Returns:
        最新の既存プロジェクトディレクトリ、または存在しない場合は None。
    """
    base_path = Path(base_dir)
    if not base_path.is_dir():
        return None

    safe_name = sanitize_project_name(project_name)
    prefix = f"{safe_name}_"
    candidates: list[tuple[bool, str, int, float, Path]] = []
    for entry in base_path.iterdir():
        if not entry.is_dir() or not entry.name.startswith(prefix):
            continue
        suffix = entry.name[len(prefix) :]
        parts = suffix.split("_")
        if len(parts) != 2 or len(parts[0]) != 8 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        has_db = (entry / IMG_DB_FILENAME).exists()
        if require_db and not has_db:
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            mtime = 0.0
        candidates.append((has_db, parts[0], int(parts[1]), mtime, entry))

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    return candidates[-1][4]


def resolve_project_dir(
    base_dir: Path,
    project_name: str,
    *,
    create_new: bool = False,
    require_db: bool = False,
) -> Path:
    """プロジェクトディレクトリを解決する (#1547)。

    create_new=False のとき、既存のプロジェクトディレクトリがあれば最新のものを再利用し、
    存在しない場合のみ新規作成する。create_new=True のときは常に新規連番ディレクトリを作成する。
    """
    base_path = Path(base_dir)
    if not create_new:
        existing = find_latest_existing_project_dir(base_path, project_name, require_db=require_db)
        if existing is not None:
            logger.info(f"既存のプロジェクトディレクトリを再利用します: {existing}")
            return existing
    return get_project_dir(str(base_path), project_name)


# Get database directory from config, or create new project directory
def _next_project_dir_path(base_dir_name: str, project_name: str) -> Path:
    """Return the next auto project directory path without creating it."""
    from datetime import datetime

    base_dir = Path(base_dir_name)
    today = datetime.now().strftime("%Y%m%d")
    safe_name = sanitize_project_name(project_name)
    pattern = f"{safe_name}_{today}_"

    existing: list[str] = []
    if base_dir.exists():
        existing = [d.name for d in base_dir.iterdir() if d.is_dir() and d.name.startswith(pattern)]

    numbers = []
    for name in existing:
        parts = name.split("_")
        if len(parts) >= 3 and parts[-1].isdigit():
            numbers.append(int(parts[-1]))
    next_num = max(numbers, default=0) + 1
    return base_dir / f"{safe_name}_{today}_{next_num:03d}"


def _resolve_configured_db_dir() -> Path | None:
    """Return configured database_dir, or None when auto project creation is configured."""
    database_dir = dir_config.get("database_dir")
    if database_dir:
        return Path(database_dir).resolve()
    return None


def _resolve_auto_project_dir(create: bool) -> Path:
    """Resolve the default auto project directory, creating it only when requested."""
    base_dir_name = dir_config.get("database_base_dir", "lorairo_data")
    project_name = dir_config.get("database_project_name", "main_dataset")
    existing = find_latest_existing_project_dir(Path(base_dir_name), project_name, require_db=True)
    if existing is not None:
        return existing.resolve()
    if create:
        return resolve_project_dir(
            Path(base_dir_name), project_name, create_new=False, require_db=True
        ).resolve()
    return _next_project_dir_path(base_dir_name, project_name).resolve()


_default_db_dir_materialized: bool = False


def ensure_default_db_dir() -> Path:
    """Ensure and return the default DB directory for explicit default DB use."""
    global _default_db_dir_materialized
    if _default_db_dir_materialized:
        return DB_DIR
    configured_dir = _resolve_configured_db_dir()
    if configured_dir is not None:
        configured_dir.mkdir(parents=True, exist_ok=True)
        return configured_dir
    materialized_dir = _resolve_auto_project_dir(create=True)
    _default_db_dir_materialized = True
    return materialized_dir


DB_DIR = _resolve_configured_db_dir() or _resolve_auto_project_dir(create=False)
# Note: TAG_DB_PACKAGE and TAG_DB_FILENAME were removed (2026-01-02)
# Tag databases are now managed via genai-tag-db-tools public API (initialize_databases)

# 相対パスを絶対パスに解決（stored_image_path のパス二重結合を防止）
DB_DIR = DB_DIR.resolve()

IMG_DB_FILENAME_VAR: str = IMG_DB_FILENAME  # 一時保存（後で使用）

# --- Dynamic Project Root Resolution --- #


def get_current_project_root() -> Path:
    """現在接続中のDBパスからプロジェクトルートを動的に取得

    Returns:
        Path: 現在のプロジェクトルートディレクトリ

    Example:
        DB: /workspaces/LoRAIro/lorairo_data/main_dataset_20250707_001/image_database.db
        Root: /workspaces/LoRAIro/lorairo_data/main_dataset_20250707_001/
    """
    return IMG_DB_PATH.parent


# resolve_stored_path のキャッシュ (Issue #584 / D3)。
# 同一 stored_path はサムネイル/プレビュー/ファイルサイズ/パスリストなど複数経路から
# 繰り返し解決されるため結果を再利用する。project root は init_db_core で実行時に
# 変わりうるので、root 変更を検知したら clear する (別プロジェクトの stale パス返却を防ぐ)。
_resolve_cache: dict[str, Path] = {}
_resolve_cache_root: Path | None = None


def resolve_stored_path(stored_path: str) -> Path:
    """DB内の stored_image_path を実際のファイルパスに解決する。

    Args:
        stored_path: DB内のパス（相対パスまたは絶対パス）

    Returns:
        解決済みの絶対パス
    """
    # バックスラッシュをフォワードスラッシュに正規化（Windows/Linux互換）
    normalized = stored_path.replace("\\", "/")
    path = Path(normalized)

    # 既に絶対パスの場合はそのまま返す（キャッシュ不要）
    if path.is_absolute():
        return path

    # 相対パスの場合、現在のプロジェクトルートと結合
    project_root = get_current_project_root()

    # project root が変わったらキャッシュを破棄（stale-free）
    global _resolve_cache_root
    if _resolve_cache_root != project_root:
        _resolve_cache.clear()
        _resolve_cache_root = project_root

    cached = _resolve_cache.get(stored_path)
    if cached is not None:
        return cached

    resolved = resolve_stored_path_in_root(stored_path, project_root)
    logger.trace(f"パス解決: {stored_path} -> {resolved}")
    _resolve_cache[stored_path] = resolved
    return resolved


def resolve_stored_path_in_root(stored_path: str, project_root: Path) -> Path:
    """DB内の stored_image_path を、指定したプロジェクトルート基準で実際のパスに解決する。

    `resolve_stored_path` と同じ規則を、現在接続中のプロジェクト以外 (プロジェクト横断の
    コピー元など, ADR 0112) にも使えるよう、ルートを引数で受け取る。キャッシュはしない。

    Args:
        stored_path: DB内のパス（相対パスまたは絶対パス）。
        project_root: 相対パスの基準にするプロジェクトディレクトリ。

    Returns:
        解決済みの絶対パス。
    """
    # バックスラッシュをフォワードスラッシュに正規化（Windows/Linux互換）
    path = Path(stored_path.replace("\\", "/"))
    if path.is_absolute():
        return path

    # 二重結合防止: stored_path にプロジェクトディレクトリ名が含まれている場合、
    # それ以降の部分のみをプロジェクトルートからの相対パスとして使用
    # (例: "lorairo_data/main_dataset_20250707_001/image_dataset/..." →
    #  "image_dataset/..." を抽出して project_root と結合)
    project_dir_name = project_root.name
    if project_dir_name in path.parts:
        remainder_parts = path.parts[path.parts.index(project_dir_name) + 1 :]
        if remainder_parts:
            return project_root.joinpath(*remainder_parts)

    return project_root / path  # バックスラッシュ正規化済みの path を使う (Issue #707)


# --- Tag DB Path --- #
# Note: get_tag_db_path() was removed (2026-01-02)
# Tag databases are now managed via genai-tag-db-tools public API:
# - Base DBs: ensure_databases() downloads from HuggingFace
# - User DB: init_user_db() creates user_tags.sqlite in project directory


# --- SQLAlchemy エンジンとセッション設定 ---
# Note: TAG_DB_PATH and TAG_DATABASE_ALIAS were removed (2026-01-02)
# Tag databases no longer use ATTACH DATABASE; managed via genai-tag-db-tools repository pattern

# Construct the database URL from config
IMG_DB_PATH: Path = DB_DIR / IMG_DB_FILENAME

# --- genai-tag-db-tools Database Initialization --- #
# 遅延初期化: モジュール import 時ではなく、最初に DB アクセスが必要になった時点で初期化する。
# CLI --help / version コマンドでは HF Hub に接続しない。
USER_TAG_DB_PATH: Path | None = None
_tag_db_initialized: bool = False
# 起動時のバックグラウンド初期化と GUI スレッドからの呼び出しが重なっても、HF Hub 確認 /
# DB 初期化を二重実行しないための直列化ロック (#1438)。
_TAG_DB_INIT_LOCK = threading.RLock()


@dataclass
class _TagDatabaseScope:
    initialized_directory: Path | None = None


_TAG_DATABASE_SCOPE: ContextVar[_TagDatabaseScope | None] = ContextVar("tag_database_scope", default=None)


def get_tag_database_directory() -> Path:
    """Resolve the explicit stable tag directory without creating files."""
    selected = get_runtime_configuration()
    if selected is None:
        return DB_DIR
    directories = selected.settings["directories"]
    return Path(directories.get("database_dir") or directories["database_base_dir"]).resolve()


@contextmanager
def tag_database_scope() -> Generator[None, None, None]:
    """Isolate a synchronous CLI invocation using the package's public runtime scope."""
    from genai_tag_db_tools import database_runtime_scope

    with database_runtime_scope():
        token = _TAG_DATABASE_SCOPE.set(_TagDatabaseScope())
        try:
            yield
        finally:
            _TAG_DATABASE_SCOPE.reset(token)


def ensure_tag_db_initialized() -> None:
    """タグDBを遅延初期化する。初回呼び出し時のみ HF Hub に接続する。

    起動時はバックグラウンド worker からも呼ばれるため、ロックで直列化する (#1438)。
    初期化中に別スレッドが呼ぶと、初期化完了までそのスレッドが待つ。
    """
    with _TAG_DB_INIT_LOCK:
        _ensure_tag_db_initialized_locked()


def _dispose_previous_tag_user_engine() -> None:
    """タグDB再初期化前に既存の user engine があれば破棄する。"""
    from genai_tag_db_tools.db import runtime as tag_db_runtime

    old_user_engine = getattr(tag_db_runtime, "_user_engine", None)
    if not isinstance(old_user_engine, Engine):
        return
    try:
        old_user_engine.dispose()
    except SQLAlchemyError as e:
        # 破棄失敗は再初期化を妨げないので記録のみ (初期化本体は新しい engine を作る)
        logger.warning(f"既存のユーザータグDB engine の破棄に失敗: {e}")


def _resolve_tag_db_target_directory(
    selected: Any,
    scope: _TagDatabaseScope | None,
) -> Path | None:
    """タグDB初期化先ディレクトリを解決する。初期化済みなら None を返す。"""
    global DB_DIR
    if selected is not None:
        if scope is None:
            raise RuntimeError("Explicit configuration requires a tag database scope")
        target_directory = get_tag_database_directory()
        return None if scope.initialized_directory == target_directory else target_directory
    if not _default_db_dir_materialized:
        DB_DIR = ensure_default_db_dir()
    if _tag_db_initialized and USER_TAG_DB_PATH == DB_DIR / "user_tags.sqlite":
        return None
    return DB_DIR


def _ensure_tag_db_initialized_locked() -> None:
    """``ensure_tag_db_initialized`` の本体 (``_TAG_DB_INIT_LOCK`` 保持下で呼ぶ)。"""
    import os

    global _tag_db_initialized, USER_TAG_DB_PATH
    selected = get_runtime_configuration()
    scope = _TAG_DATABASE_SCOPE.get()
    from .access_policy import is_read_only

    if is_read_only() and (selected is None or scope is None):
        from ..public_api.exceptions import ReadOnlyPreconditionError

        raise ReadOnlyPreconditionError(
            "Read-only tag access requires an isolated configuration scope",
            reason="tag_database_scope_required",
        )
    target_directory = _resolve_tag_db_target_directory(selected, scope)
    if target_directory is None:
        return
    token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGINGFACE_TOKEN")

    from genai_tag_db_tools import ReadOnlyDatabaseError, initialize_databases

    try:
        _dispose_previous_tag_user_engine()
        logger.info("Initializing genai-tag-db-tools databases...")
        results = initialize_databases(
            user_db_dir=target_directory,
            format_name="Lorairo",
            token=token,
            **({"read_only": True} if is_read_only() else {}),
        )
        user_path = target_directory / "user_tags.sqlite"
        if selected is not None and scope is not None:
            scope.initialized_directory = target_directory
        else:
            USER_TAG_DB_PATH = user_path
            _tag_db_initialized = True
        logger.info(f"Tag databases initialized: {len(results)} base DB(s) + user DB at {user_path}")
    except Exception as e:
        if is_read_only():
            # Preparation is a typed package condition, not every initialization failure.
            if _has_sqlite_operational_cause(e) or not isinstance(e, ReadOnlyDatabaseError):
                raise
            from ..public_api.exceptions import ReadOnlyPreconditionError

            error = ReadOnlyPreconditionError(
                f"Tag databases require preparation: {e}",
                reason="tag_database_preparation_required",
                database_path=str(target_directory),
            )
            error.hint = "Use project prepare --project NAME --tags without --read-only, with write permission, then retry."
            raise error from e
        logger.opt(exception=True).error(f"Failed to initialize tag databases: {e}.")
        raise RuntimeError("Tag database initialization failed") from e


def get_user_tag_db_path() -> Path | None:
    """タグDBパスを返す（ensure_tag_db_initialized() 呼び出し後に設定される）。"""
    if get_runtime_configuration() is not None:
        scope = _TAG_DATABASE_SCOPE.get()
        if scope is None or scope.initialized_directory is None:
            return None
        return scope.initialized_directory / "user_tags.sqlite"
    return USER_TAG_DB_PATH


DATABASE_URL = f"sqlite:///{IMG_DB_PATH.resolve()}?check_same_thread=False"


def _has_sqlite_operational_cause(error: BaseException) -> bool:
    """Keep actionable connection failures distinct from missing/incompatible preparation."""
    from .db_errors import is_sqlite_disk_io_error, is_sqlite_lock_error

    return is_sqlite_lock_error(error) or is_sqlite_disk_io_error(error)


def _get_busy_timeout_ms() -> int:
    """Resolve the configured connection wait consistently for writable and strict reads."""
    runtime = get_runtime_configuration()
    return (
        int(runtime.settings.get("database", {}).get("busy_timeout_ms", BUSY_TIMEOUT_MS))
        if runtime is not None
        else BUSY_TIMEOUT_MS
    )


def create_db_engine(database_url: str | None = None) -> Engine:
    """指定された URL で SQLAlchemy エンジンを作成し、イベントリスナーを設定します。"""
    if database_url is None:
        database_url = DATABASE_URL
    busy_timeout_ms = _get_busy_timeout_ms()
    logger.info(f"Creating SQLAlchemy engine for: {database_url}")
    # StaticPool は 1 本の生コネクションを全セッションで共有するため、GUI メインスレッドと
    # RefinementWorker (QThread) が同一エンジンを共有すると sqlite3 の真の同時アクセスで
    # "bad parameter or other API misuse" を招く (Issue #1002)。実ファイル DB では
    # SQLAlchemy 既定の QueuePool (スレッドごとに独立コネクション) に委ね、
    # 接続ごとに別 DB になる :memory: のときだけ単一コネクション保持の StaticPool を使う。
    engine_kwargs: dict[str, Any] = {
        "connect_args": {"check_same_thread": False},  # SQLite に必要
        "echo": False,  # SQL 文のデバッグ用に True に設定
    }
    if ":memory:" in database_url:
        engine_kwargs["poolclass"] = StaticPool
    engine = create_engine(database_url, **engine_kwargs)

    # --- イベントリスナー設定 ---
    # リスナー関数をエンジン作成時に動的に定義・登録する
    # Note: listener クロージャが engine インスタンス自体を捕捉すると参照サイクル
    # (engine -> dispatch -> listener -> engine) が生じ、dispose 忘れ時に GC 回収まで
    # 接続プールと -wal/-shm が解放されないため、backend 判定は事前評価する (#1498)。
    is_sqlite = engine.url.get_backend_name() == "sqlite"

    @event.listens_for(engine, "connect")
    def configure_sqlite_listener(dbapi_connection: Any, connection_record: Any) -> None:
        """SQLite の外部キー制約と低 I/O 向け PRAGMA を設定します。"""
        if not is_sqlite:
            return

        cursor = dbapi_connection.cursor()
        try:
            try:
                cursor.execute("PRAGMA foreign_keys=ON")
                logger.debug("PRAGMA foreign_keys=ON executed.")
            except Exception:
                logger.opt(exception=True).warning("Failed to configure PRAGMA foreign_keys")

            try:
                # busy_timeout は synchronous より先に、かつ単独の try/except で設定する
                # (Issue #767 の待機が他 PRAGMA の失敗で無効化されるのを防ぐ、Issue #1002)。
                cursor.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
                logger.debug(f"PRAGMA busy_timeout={busy_timeout_ms} executed.")
            except Exception:
                logger.opt(exception=True).warning("Failed to configure PRAGMA busy_timeout")

            # Note: journal_mode=WAL は per-connection では設定しない (Issue #1165)。
            # WAL は DB ヘッダに永続化されるため、接続ごとに再設定する必要はない。毎接続で
            # PRAGMA journal_mode=WAL を実行すると、GUI/CLI 併用時 (9p bind mount) にその
            # 一瞬の排他取得が busy_timeout の効かないまま database is locked / disk I/O error
            # になり、接続セットアップ自体がクラッシュしていた。WAL の設定は DB 準備時に
            # 1 回だけ _ensure_wal_journal_mode() で行う。

            try:
                cursor.execute("PRAGMA synchronous=NORMAL")
                logger.debug("PRAGMA synchronous=NORMAL executed.")
            except Exception:
                logger.opt(exception=True).warning("Failed to configure PRAGMA synchronous")
        finally:
            cursor.close()

    # Note: attach_tag_db_listener was removed (2026-01-02)
    # Tag databases no longer use ATTACH DATABASE; managed via genai-tag-db-tools repository pattern
    # Base DBs + User DB are accessed through public API (search_tags, register_tag, MergedTagReader)

    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """指定されたエンジンにバインドされたセッションファクトリを作成します。"""
    logger.info("Creating SQLAlchemy session factory.")
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _ensure_wal_journal_mode(engine: Engine) -> None:
    """file-backed な project DB に WAL journal mode を 1 回だけ永続化する (Issue #1165)。

    journal_mode=WAL は DB ヘッダに永続化されるため、接続ごとに設定する必要はない。
    毎接続で ``PRAGMA journal_mode=WAL`` を実行すると、GUI/CLI 併用時 (9p bind mount) に
    その一瞬の排他取得が busy_timeout の効かないまま ``database is locked`` /
    ``disk I/O error`` になり接続セットアップがクラッシュする。そこで DB 準備時に一度だけ
    設定し、かつ既に WAL の場合は書き換え (ロック取得) を避けて読み取りだけで済ませる。

    Args:
        engine: 対象の SQLAlchemy エンジン。``:memory:`` DB では何もしない。
    """
    if ":memory:" in str(engine.url):
        return
    try:
        with engine.connect() as connection:
            current = connection.exec_driver_sql("PRAGMA journal_mode").scalar()
            if current is not None and str(current).lower() == "wal":
                return
            result = connection.exec_driver_sql("PRAGMA journal_mode=WAL").scalar()
            logger.debug(f"journal_mode set to WAL at DB preparation: {result}")
    except SQLAlchemyError:
        logger.opt(exception=True).warning("Failed to set WAL journal mode at DB preparation")


def _ensure_model_types_seeded(engine: Engine) -> None:
    """Ensure canonical model type rows exist after create_all().

    Alembic migrations seed these rows for migrated databases, but project DBs
    created with ``Base.metadata.create_all()`` need the same baseline data.
    """
    from sqlalchemy import select

    from .schema import ModelType

    canonical_model_types = ("tags", "scores", "caption", "upscaler", "multimodal", "ratings")
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        existing = set(session.execute(select(ModelType.name)).scalars())
        missing = [ModelType(name=name) for name in canonical_model_types if name not in existing]
        if not missing:
            return
        session.add_all(missing)
        session.commit()
        logger.info(f"Seeded model_types rows: {', '.join(model.name for model in missing)}")


_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


class MigrationScriptsUnreadableError(OSError):
    """マイグレーションスクリプトのディレクトリを読み取れなかったことを示す (Issue #1716)。

    alembic は versions ディレクトリの走査で OSError を黙って無視するため、読み取りに
    失敗すると revision map が空になり「Can't locate revision」と誤報告する。その誤報告の
    代わりに、I/O エラーであることが分かる形で送出する。
    """


def _ensure_migration_scripts_readable() -> None:
    """versions ディレクトリを列挙できて、スクリプトが 1 つ以上あることを確かめる。

    alembic の走査 (``os.walk``) と同じ ``os.scandir`` で読むので、alembic が黙って空と
    みなす失敗をここでは例外として拾える。``Path.iterdir`` は Python 3.12 では
    ``os.listdir`` を使い、同じ操作を確かめられないため使わない。

    Raises:
        MigrationScriptsUnreadableError: 列挙が OSError になった、または .py が 1 つも見えない場合。
    """
    versions_dir = _MIGRATIONS_DIR / "versions"
    try:
        with os.scandir(versions_dir) as entries:
            has_script = any(entry.name.endswith(".py") for entry in entries)
    except OSError as exc:
        raise MigrationScriptsUnreadableError(
            exc.errno,
            f"マイグレーションスクリプトのディレクトリを読み取れません ({exc.strerror})",
            str(versions_dir),
        ) from exc
    if not has_script:
        raise MigrationScriptsUnreadableError(
            f"マイグレーションスクリプトが 1 つも見つかりません: {versions_dir}"
        )


def _empty_revision_graph_error() -> MigrationScriptsUnreadableError:
    """alembic が revision を 1 つも読み込めなかったことを示す例外を作る。"""
    return MigrationScriptsUnreadableError(
        f"マイグレーションスクリプトから revision を読み取れません: {_MIGRATIONS_DIR / 'versions'}"
    )


def _make_alembic_config(project_db_path: Path) -> Any:
    """Create an Alembic config pinned to the given project database."""
    from alembic.config import Config

    alembic_config = Config()
    alembic_config.set_main_option(
        "script_location",
        str(_MIGRATIONS_DIR),
    )
    alembic_config.set_main_option(
        "sqlalchemy.url",
        f"sqlite:///{project_db_path.resolve()}?check_same_thread=False",
    )
    return alembic_config


def _user_table_names(engine: Engine) -> set[str]:
    """Return application table names, excluding Alembic's version table."""
    return set(inspect(engine).get_table_names()) - {"alembic_version"}


def _has_alembic_version_table(engine: Engine) -> bool:
    """Return whether this DB is already tracked by Alembic."""
    return inspect(engine).has_table("alembic_version")


def _run_alembic_to_head(run_command: Callable[[Any, str], None], project_db_path: Path) -> None:
    """versions を読めることを確かめてから、alembic の command を head まで実行する。

    Args:
        run_command: ``alembic.command.stamp`` または ``alembic.command.upgrade``。
        project_db_path: 対象のプロジェクト DB。

    Raises:
        MigrationScriptsUnreadableError: versions を読めない場合。
        CommandError: それ以外の理由で alembic の実行に失敗した場合。
    """
    from alembic.util.exc import CommandError

    _ensure_migration_scripts_readable()
    alembic_config = _make_alembic_config(project_db_path)
    try:
        run_command(alembic_config, "head")
    except CommandError as exc:
        # 走査が一時的に失敗して revision を見失った場合は I/O エラーとして報告し直す (Issue #1716)
        _ensure_migration_scripts_readable()
        # 直後に回復していても、env.py が revision を 1 つも読めず中断した場合は同じ (Issue #1742)
        if alembic_config.attributes.get(EMPTY_REVISION_GRAPH_ATTRIBUTE):
            raise _empty_revision_graph_error() from exc
        raise


def _stamp_alembic_head(project_db_path: Path) -> None:
    """Mark a metadata-created DB as current with the migration graph."""
    from alembic import command

    _run_alembic_to_head(command.stamp, project_db_path)


def _upgrade_alembic_head(project_db_path: Path) -> None:
    """Apply pending migrations to an Alembic-managed project database."""
    from alembic import command

    _run_alembic_to_head(command.upgrade, project_db_path)


def _prepare_project_database(project_db_path: Path) -> Engine:
    """Create or migrate a project image DB before repositories use it.

    New DBs are still initialized from SQLAlchemy metadata for compatibility with
    the existing project creation flow, and are stamped to the current Alembic head
    before the tables are created.
    Existing Alembic-managed DBs are upgraded before ``create_all`` can mask
    missing tables, which prevents stale production DBs from failing later during
    search result loading.
    """
    from .schema import Base

    project_db_path.parent.mkdir(parents=True, exist_ok=True)
    db_url = f"sqlite:///{project_db_path.resolve()}?check_same_thread=False"
    engine = create_db_engine(db_url)
    # WAL は接続ごとではなく DB 準備時に 1 回だけ永続化する (Issue #1165)。
    _ensure_wal_journal_mode(engine)

    if not _user_table_names(engine):
        # テーブルより先に stamp する。どこで中断しても、開き直したときは「テーブルが無い」(作り直す) か
        # 「alembic_version がある」(upgrade の後に不足分を作る) になり、管理外の DB が残らない (Issue #1749)
        _stamp_alembic_head(project_db_path)
        Base.metadata.create_all(engine)
        _ensure_model_types_seeded(engine)
        logger.info(f"Initialized new project DB schema and stamped Alembic head: {project_db_path}")
        return engine

    if _has_alembic_version_table(engine):
        _upgrade_alembic_head(project_db_path)
        logger.info(f"Applied pending Alembic migrations for project DB: {project_db_path}")
    else:
        logger.warning(
            "Project DB has existing tables but no alembic_version table; "
            f"leaving migration state unchanged: {project_db_path}"
        )

    Base.metadata.create_all(engine)
    _ensure_model_types_seeded(engine)
    return engine


def _read_migration_heads(project_db_path: Path) -> set[str]:
    """migration graph の head revision を読む。

    alembic は versions の走査の失敗を黙って無視して head を空にするため、そのまま比較すると
    最新の DB も「更新が必要」になる。読めないことは I/O エラーとして送出する (Issue #1732)。

    Raises:
        MigrationScriptsUnreadableError: versions を読めない、または head が 1 つも得られない場合。
    """
    from alembic.script import ScriptDirectory

    _ensure_migration_scripts_readable()
    heads = set(ScriptDirectory.from_config(_make_alembic_config(project_db_path)).get_heads())
    if not heads:
        # 失敗が続いていれば errno 付きで送出する。alembic の走査中だけ失敗して直後に回復した
        # 場合も、空の head を「更新が必要」とは判定しない
        _ensure_migration_scripts_readable()
        raise _empty_revision_graph_error()
    return heads


def _read_only_schema_reason(connection: Connection, path: Path) -> str | None:
    """Return an actionable compatibility category without exposing schema internals.

    Raises:
        MigrationScriptsUnreadableError: migration スクリプトを読み取れない場合。
    """
    from .schema import Base, ModelType

    inspector = inspect(connection)
    tables = set(inspector.get_table_names())
    if "alembic_version" not in tables:
        return "untracked_schema"
    heads = _read_migration_heads(path)
    current = set(connection.execute(text("SELECT version_num FROM alembic_version")).scalars())
    if current != heads:
        return "schema_upgrade_required"
    for table in Base.metadata.sorted_tables:
        if table.name not in tables:
            return "incompatible_schema"
        columns = {column["name"] for column in inspector.get_columns(table.name)}
        if not set(table.columns.keys()).issubset(columns):
            return "incompatible_schema"
    model_types = set(connection.execute(select(ModelType.name)).scalars())
    if not {"tags", "scores", "caption", "upscaler", "multimodal", "ratings"}.issubset(model_types):
        return "model_seed_required"
    return None


def _open_read_only_project_database(project_db_path: Path) -> Engine:
    """Open an existing compatible schema with SQLite-enforced logical read-only access."""
    from sqlalchemy.pool import NullPool

    from ..public_api.exceptions import ReadOnlyPreconditionError

    path = project_db_path.resolve()

    def precondition(reason: str) -> ReadOnlyPreconditionError:
        error = ReadOnlyPreconditionError(
            f"Read-only database is not ready ({reason}): {path}", reason=reason, database_path=str(path)
        )
        if reason in {"untracked_schema", "incompatible_schema", "unreadable_or_incompatible_database"}:
            error.hint = (
                "Preserve a backup and use a supported migration or database recovery procedure; "
                "project prepare may not repair this database. See docs/cli-read-only.md before retrying."
            )
            error.details["recovery_action"] = "supported_migration_or_recovery"
            error.details["documentation"] = "docs/cli-read-only.md"
        return error

    if not path.is_file():
        raise precondition("missing_database")
    if path.stat().st_size == 0:
        raise precondition("empty_database")
    # as_uri escapes spaces, Unicode, '?' and '#' without misinterpreting filename parameters.
    engine = create_engine(
        f"sqlite:///{path.as_uri()}?mode=ro&uri=true",
        connect_args={"check_same_thread": False, "timeout": _get_busy_timeout_ms() / 1000},
        poolclass=NullPool,
    )

    @event.listens_for(engine, "connect")
    def protect_connection(connection: Any, record: Any) -> None:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA temp_store=MEMORY")

    try:
        with engine.connect() as connection:
            reason = _read_only_schema_reason(connection, path)
            if reason is not None:
                raise precondition(reason)
        return engine
    except SQLAlchemyError as exc:
        engine.dispose()
        if _has_sqlite_operational_cause(exc):
            raise
        raise precondition("unreadable_or_incompatible_database") from None
    except BaseException:
        engine.dispose()
        raise


def create_project_session_factory(
    project_db_path: Path, *, read_only: bool = False
) -> sessionmaker[Session]:
    """指定プロジェクト DB 用セッションファクトリを生成。

    新規 DB（touch で空ファイル）の場合はスキーマを初期化する。
    Alembic 管理済みの既存 DB は利用前に head まで migration する。

    Args:
        project_db_path: プロジェクト DB ファイルの絶対パス。

    Returns:
        sessionmaker[Session]: プロジェクト専用セッションファクトリ。
    """
    from .access_policy import is_read_only

    engine = (
        _open_read_only_project_database(project_db_path)
        if read_only or is_read_only()
        else _prepare_project_database(project_db_path)
    )
    return create_session_factory(engine)


# --- デフォルトの Engine と Session Factory --- #
# 通常のアプリケーション実行時に使用される
default_engine: Engine | None = None
_default_session_factory: sessionmaker[Session] | None = None


def _get_default_session_factory() -> sessionmaker[Session]:
    """Prepare the default project DB lazily and return its session factory."""
    global DB_DIR, IMG_DB_PATH, DATABASE_URL, default_engine, _default_session_factory
    from .access_policy import is_read_only

    if is_read_only():
        return create_project_session_factory(IMG_DB_PATH, read_only=True)
    if _default_session_factory is None:
        if IMG_DB_PATH == DB_DIR / IMG_DB_FILENAME:
            DB_DIR = ensure_default_db_dir()
            IMG_DB_PATH = DB_DIR / IMG_DB_FILENAME
        DATABASE_URL = f"sqlite:///{IMG_DB_PATH.resolve()}?check_same_thread=False"
        default_engine = _prepare_project_database(IMG_DB_PATH)
        _default_session_factory = create_session_factory(default_engine)
        # 初期化ログは import 時 (= initialize_logging 前) ではなく、実際に default DB を
        # 準備したこのタイミングで出力する。これにより loguru file sink に確実に乗る (#572)。
        logger.info(
            f"データベースコアが初期化されました。画像DB: {IMG_DB_PATH} (タグDBは公開API経由で管理)"
        )
    return _default_session_factory


def DefaultSessionLocal() -> Session:
    """Return a session for the default project DB, preparing migrations on first use."""
    return _get_default_session_factory()()


# --- セッションコンテキストマネージャ (ファクトリを受け取るように変更) --- #
@contextmanager
def get_db_session(
    session_factory: Callable[[], Session] = DefaultSessionLocal,
) -> Generator[Session, None, None]:
    """
    指定されたセッションファクトリを使用して、一連の操作に対するトランザクションスコープを提供します。
    セッションのコミット、ロールバック、クローズを処理します。

    Args:
        session_factory: 使用するセッションファクトリ。デフォルトは DefaultSessionLocal。

    Yields:
        SQLAlchemy セッションオブジェクト。
    """
    db = session_factory()
    # logger.debug(f"DB session {id(db)} opened from factory {session_factory}.")
    try:
        yield db
        # logger.debug(f"Committing DB session {id(db)}.")
        db.commit()
    except Exception:
        logger.opt(exception=True).error(f"Transaction failed in DB session {id(db)}. Rolling back.")
        db.rollback()
        raise  # 例外を再発生させて上位に伝播
    finally:
        # logger.debug(f"Closing DB session {id(db)}.")
        db.close()

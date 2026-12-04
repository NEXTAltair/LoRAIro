"""マイグレーションスクリプトの読み取り失敗を I/O エラーとして報告するテスト (Issue #1716, #1732, #1742, #1749)。

alembic の `ScriptDirectory._load_revisions` は `Path.walk` (内部は `os.walk`) で versions
ディレクトリを走査し、`os.scandir` の OSError を黙って無視する。読み取りが I/O エラーに
なると revision map が空になり、存在する revision を「Can't locate revision」と誤報告する。
"""

import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from alembic.util.exc import CommandError
from sqlalchemy import Engine, create_engine, inspect, text

from lorairo.cli._errors import ErrorCode, classify_exception
from lorairo.database import db_core
from lorairo.database.db_core import (
    MigrationScriptsUnreadableError,
    _prepare_project_database,
    _read_migration_heads,
    _stamp_alembic_head,
    _upgrade_alembic_head,
    create_project_session_factory,
)
from lorairo.database.schema import Base

_VERSIONS_DIR = Path(db_core.__file__).resolve().parent / "migrations" / "versions"


@pytest.fixture
def break_versions_scandir(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """呼ぶと versions ディレクトリの `os.scandir` だけが ENOMEM で失敗するようになる。"""
    original_scandir = os.scandir

    def failing_scandir(path: str | os.PathLike[str] = ".") -> Iterator[os.DirEntry[str]]:
        if Path(path).resolve() == _VERSIONS_DIR:
            raise OSError(12, "Cannot allocate memory")
        return original_scandir(path)

    def install() -> None:
        monkeypatch.setattr(os, "scandir", failing_scandir)

    return install


def _bypass_script_directory_cache(monkeypatch: pytest.MonkeyPatch, tag: str) -> None:
    """alembic 自身の versions 走査を実際に走らせる。

    tests/unit/conftest.py は ScriptDirectory を設定ごとにキャッシュするので、設定を変えて
    キャッシュ外の ScriptDirectory を作らせる。
    """
    original_make_config = db_core._make_alembic_config

    def make_uncached_config(project_db_path: Path) -> Any:
        config = original_make_config(project_db_path)
        config.set_main_option("uncached_script_directory", tag)
        return config

    monkeypatch.setattr(db_core, "_make_alembic_config", make_uncached_config)


def _fail_only_second_versions_scan(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """versions の 2 回目の `os.scandir` (事前確認の次の alembic の走査) だけを失敗させる。

    戻り値の list には versions を走査するたびに通し番号が追加される。
    """
    original_scandir = os.scandir
    versions_scans: list[int] = []

    def scandir_failing_only_second(path: str | os.PathLike[str] = ".") -> Iterator[os.DirEntry[str]]:
        if Path(path).resolve() == _VERSIONS_DIR:
            versions_scans.append(len(versions_scans) + 1)
            if len(versions_scans) == 2:
                raise OSError(12, "Cannot allocate memory")
        return original_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir_failing_only_second)
    return versions_scans


def _stamped_revisions(db_path: Path) -> list[str]:
    """DB の alembic_version に記録された revision を返す。"""
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as connection:
            return list(connection.execute(text("SELECT version_num FROM alembic_version")).scalars())
    finally:
        engine.dispose()


def test_upgrade_reports_unreadable_versions_dir_as_io_error(
    tmp_path: Path, break_versions_scandir: Callable[[], None]
) -> None:
    """versions の走査が OSError なら revision 不在ではなく I/O エラーとして失敗する。"""
    db_path = tmp_path / "image_database.db"
    _prepare_project_database(db_path)  # 正常な走査で head に stamp 済みの DB を作る
    break_versions_scandir()

    with pytest.raises(MigrationScriptsUnreadableError) as exc_info:
        _upgrade_alembic_head(db_path)

    assert isinstance(exc_info.value, OSError)
    assert isinstance(exc_info.value.__cause__, OSError)
    assert str(_VERSIONS_DIR) in str(exc_info.value)


def test_stamp_reports_unreadable_versions_dir_as_io_error(
    tmp_path: Path, break_versions_scandir: Callable[[], None]
) -> None:
    """stamp も同じく I/O エラーとして失敗する。"""
    break_versions_scandir()

    with pytest.raises(MigrationScriptsUnreadableError):
        _stamp_alembic_head(tmp_path / "image_database.db")


def test_upgrade_succeeds_when_versions_dir_is_readable(tmp_path: Path) -> None:
    """正常に読めるときは従来どおり upgrade が成功する。"""
    db_path = tmp_path / "image_database.db"
    _prepare_project_database(db_path)

    _upgrade_alembic_head(db_path)


def test_upgrade_reports_io_error_when_scan_fails_only_during_alembic_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """事前確認の直後に走査が失敗し始めても、失敗後の再確認で I/O エラーとして報告する。"""
    db_path = tmp_path / "image_database.db"
    _prepare_project_database(db_path)
    original_scandir = os.scandir
    versions_scans = 0

    def scandir_failing_after_first(path: str | os.PathLike[str] = ".") -> Iterator[os.DirEntry[str]]:
        nonlocal versions_scans
        if Path(path).resolve() == _VERSIONS_DIR:
            versions_scans += 1
            if versions_scans > 1:
                raise OSError(12, "Cannot allocate memory")
        return original_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir_failing_after_first)
    _bypass_script_directory_cache(monkeypatch, str(tmp_path))

    with pytest.raises(MigrationScriptsUnreadableError) as exc_info:
        _upgrade_alembic_head(db_path)

    # 事前確認は通り、alembic の走査と再確認で失敗している
    assert versions_scans == 3
    # alembic の command の失敗は原因の連鎖に残る
    assert isinstance(exc_info.value.__cause__, OSError)
    assert isinstance(exc_info.value.__cause__.__context__, CommandError)


def test_read_only_open_reports_unreadable_versions_dir_as_io_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, break_versions_scandir: Callable[[], None]
) -> None:
    """read-only で開くときも、DB の更新が必要ではなく I/O エラーとして失敗する (Issue #1732)。"""
    db_path = tmp_path / "image_database.db"
    _prepare_project_database(db_path).dispose()
    _bypass_script_directory_cache(monkeypatch, str(tmp_path))
    break_versions_scandir()

    with pytest.raises(MigrationScriptsUnreadableError) as exc_info:
        create_project_session_factory(db_path, read_only=True)

    assert str(_VERSIONS_DIR) in str(exc_info.value)
    # CLI の envelope では schema の前提条件ではなく I/O エラーになる
    assert classify_exception(exc_info.value).code is ErrorCode.IO_ERROR


def test_read_only_open_reports_io_error_when_scan_fails_only_during_alembic_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """事前確認の後の alembic の走査だけが一時的に失敗しても、DB の更新が必要と誤判定しない。"""
    db_path = tmp_path / "image_database.db"
    _prepare_project_database(db_path).dispose()
    _bypass_script_directory_cache(monkeypatch, str(tmp_path))
    versions_scans = _fail_only_second_versions_scan(monkeypatch)

    with pytest.raises(MigrationScriptsUnreadableError):
        create_project_session_factory(db_path, read_only=True)

    # 事前確認、alembic の走査 (失敗)、再確認 (回復済み) の 3 回
    assert len(versions_scans) == 3


def test_upgrade_reports_io_error_when_alembic_walk_fails_only_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """alembic の走査だけが一度失敗して直後に回復しても、revision 不在と誤報告しない (Issue #1742)。"""
    db_path = tmp_path / "image_database.db"
    _prepare_project_database(db_path).dispose()
    revisions_before = _stamped_revisions(db_path)
    _bypass_script_directory_cache(monkeypatch, str(tmp_path))
    versions_scans = _fail_only_second_versions_scan(monkeypatch)

    with pytest.raises(MigrationScriptsUnreadableError):
        _upgrade_alembic_head(db_path)

    assert len(versions_scans) == 3
    assert _stamped_revisions(db_path) == revisions_before


def test_stamp_does_not_succeed_without_head_when_alembic_walk_fails_only_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stamp は head を記録できないまま成功扱いにならず、空の alembic_version も残さない (Issue #1742)。"""
    db_path = tmp_path / "image_database.db"
    _bypass_script_directory_cache(monkeypatch, str(tmp_path))
    versions_scans = _fail_only_second_versions_scan(monkeypatch)

    with pytest.raises(MigrationScriptsUnreadableError):
        _stamp_alembic_head(db_path)

    assert len(versions_scans) == 3
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        assert not inspect(engine).has_table("alembic_version")
    finally:
        engine.dispose()


def test_upgrade_does_not_succeed_silently_on_empty_version_table_when_walk_fails_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """alembic_version が空の DB でも、何も適用しないまま upgrade 成功にはしない (Issue #1742)。"""
    db_path = tmp_path / "image_database.db"
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
    engine.dispose()
    _bypass_script_directory_cache(monkeypatch, str(tmp_path))
    _fail_only_second_versions_scan(monkeypatch)

    with pytest.raises(MigrationScriptsUnreadableError):
        _upgrade_alembic_head(db_path)


def test_database_is_stamped_on_reopen_after_stamp_failed_during_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新規作成の stamp が失敗しても、読めるようになってから開き直せば head が記録される (Issue #1749)。"""
    db_path = tmp_path / "image_database.db"
    original_scandir = os.scandir

    def failing_scandir(path: str | os.PathLike[str] = ".") -> Iterator[os.DirEntry[str]]:
        if Path(path).resolve() == _VERSIONS_DIR:
            raise OSError(12, "Cannot allocate memory")
        return original_scandir(path)

    with monkeypatch.context() as unreadable:
        unreadable.setattr(os, "scandir", failing_scandir)
        with pytest.raises(MigrationScriptsUnreadableError):
            _prepare_project_database(db_path)

    _prepare_project_database(db_path).dispose()

    assert set(_stamped_revisions(db_path)) == _read_migration_heads(db_path)
    # schema と model_types も揃っていて、read-only でも開ける
    create_project_session_factory(db_path, read_only=True)


def test_database_is_completed_on_reopen_after_schema_creation_was_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """テーブル作成の途中で失敗した新規 DB も、開き直せば migration の管理下で揃う (Issue #1749)。"""
    db_path = tmp_path / "image_database.db"
    original_create_all = Base.metadata.create_all

    def create_all_interrupted(bind: Engine) -> None:
        original_create_all(bind, tables=Base.metadata.sorted_tables[:3])
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(Base.metadata, "create_all", create_all_interrupted)
        with pytest.raises(OSError, match="No space left"):
            _prepare_project_database(db_path)

    _prepare_project_database(db_path).dispose()

    assert set(_stamped_revisions(db_path)) == _read_migration_heads(db_path)
    create_project_session_factory(db_path, read_only=True)

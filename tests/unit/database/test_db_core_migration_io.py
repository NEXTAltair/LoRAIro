"""マイグレーションスクリプトの読み取り失敗を I/O エラーとして報告するテスト (Issue #1716)。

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

from lorairo.database import db_core
from lorairo.database.db_core import (
    MigrationScriptsUnreadableError,
    _prepare_project_database,
    _stamp_alembic_head,
    _upgrade_alembic_head,
)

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
    # tests/unit/conftest.py は ScriptDirectory を設定ごとにキャッシュする。設定を変えて
    # キャッシュ外の ScriptDirectory を作らせ、alembic 自身の走査を実際に走らせる
    original_make_config = db_core._make_alembic_config

    def make_uncached_config(project_db_path: Path) -> Any:
        config = original_make_config(project_db_path)
        config.set_main_option("issue_1716_uncached", str(tmp_path))
        return config

    monkeypatch.setattr(db_core, "_make_alembic_config", make_uncached_config)

    with pytest.raises(MigrationScriptsUnreadableError) as exc_info:
        _upgrade_alembic_head(db_path)

    # 事前確認は通り、alembic の走査と再確認で失敗している
    assert versions_scans == 3
    # alembic の誤った「revision が無い」は原因の連鎖に残る
    assert isinstance(exc_info.value.__cause__, OSError)
    assert isinstance(exc_info.value.__cause__.__context__, CommandError)

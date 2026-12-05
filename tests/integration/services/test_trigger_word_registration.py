"""タグをトリガーワードとして登録したときの ⚠ 判定と永続化の統合テスト (Issue #1747)。

実ユーザー DB (``user_tags.sqlite``) と danbooru format を持つ base DB を
``database_runtime_scope`` で構成し、``TagManagementService`` 経由で次を確かめる:

- 未登録の造語 (トリガーワード) には ``missing_format_status`` の ⚠ が付く。
- type ``trigger`` に付け替えると ``missing_format_status`` / ``unknown_type`` が付かず、
  訳語を持たない造語なので ``missing_translation`` も付かない (⚠ が出ない)。
- 登録していない造語には従来どおり ⚠ が付く。
- 登録はユーザー DB に残り、プロジェクトを開き直しても有効。
- ``unknown`` に戻すと ⚠ が戻る (登録解除)。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from genai_tag_db_tools import TRIGGER_TAG_TYPE_NAME, create_tag_register_service
from genai_tag_db_tools.db import runtime as tag_runtime
from genai_tag_db_tools.db.schema import Base, TagFormat
from genai_tag_db_tools.models import TagRegisterRequest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from lorairo.gui.widgets.tag_panel_widget import _TRIGGER_TYPE_NAME
from lorairo.services.tag_management_service import TagManagementService

pytestmark = pytest.mark.integration

_EXEMPT_CODES = {"missing_format_status", "unknown_type"}


def _create_base_db(path: Path) -> Path:
    """danbooru format だけを持つ base DB を作る (評価 format が danbooru になる状態)。"""
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as session:
        session.add(TagFormat(format_id=1, format_name="danbooru"))
        session.commit()
    engine.dispose()
    return path


@contextmanager
def _open_project(base_db: Path, user_dir: Path) -> Iterator[TagManagementService]:
    """プロジェクトを開いた状態 (base + そのプロジェクトのユーザー DB) を再現する。"""
    with tag_runtime.database_runtime_scope():
        tag_runtime.init_user_db(user_db_dir=user_dir, format_name="Lorairo")
        tag_runtime.set_base_database_paths([base_db])
        yield TagManagementService()


def _register_unknown(tag: str) -> int:
    """一括追加と同じく、ユーザー DB の Lorairo format に type unknown で登録する。"""
    result = create_tag_register_service().register_tag(
        TagRegisterRequest(
            tag=tag, source_tag=tag, format_name="Lorairo", type_name="unknown", scope="user"
        )
    )
    return result.tag_id


def _codes(service: TagManagementService, tag: str) -> set[str]:
    recommendation = service.recommend_with_translation_quality(tag)
    if not recommendation.needs_refinement:
        return set()
    return {reason.code for reason in recommendation.reasons}


@pytest.fixture
def project_paths(tmp_path: Path) -> tuple[Path, Path]:
    return _create_base_db(tmp_path / "base.sqlite"), tmp_path / "project"


def test_trigger_widget_constant_matches_lib() -> None:
    """DB 非依存の widget が複製している type 名が lib の SSoT と一致する。"""
    assert _TRIGGER_TYPE_NAME == TRIGGER_TAG_TYPE_NAME


def test_trigger_registered_tag_has_no_missing_status_warning_after_reopen(
    project_paths: tuple[Path, Path],
) -> None:
    base_db, user_dir = project_paths
    with _open_project(base_db, user_dir) as service:
        trigger_id = _register_unknown("fsotogi")
        _register_unknown("otogi1")
        assert "missing_format_status" in _codes(service, "fsotogi")

        service.update_single_tag_type(trigger_id, TRIGGER_TAG_TYPE_NAME)

        assert _codes(service, "fsotogi") == set()
        # 登録していない造語は従来どおり ⚠。
        assert "missing_format_status" in _codes(service, "otogi1")

    # プロジェクトを開き直す (runtime を作り直し、同じユーザー DB を読む)。
    with _open_project(base_db, user_dir) as reopened:
        assert _codes(reopened, "fsotogi") == set()
        assert "missing_format_status" in _codes(reopened, "otogi1")


def test_trigger_unregister_restores_warning(project_paths: tuple[Path, Path]) -> None:
    base_db, user_dir = project_paths
    with _open_project(base_db, user_dir) as service:
        trigger_id = _register_unknown("otogi2")
        service.update_single_tag_type(trigger_id, TRIGGER_TAG_TYPE_NAME)
        assert _codes(service, "otogi2").isdisjoint(_EXEMPT_CODES)

        service.update_single_tag_type(trigger_id, "unknown")

        assert "missing_format_status" in _codes(service, "otogi2")

"""scripts/validate_docs.py のサービスカタログ検査のテスト。

``scripts/`` だけを監視する CI では、サービスを追加した PR で ``docs/services.md`` への
掲載漏れに気付けない。そのため実リポジトリに対する検査を ``tests/unit`` に置き、
``src/`` を触る PR の Unit job で落ちるようにする。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT_PATH = _PROJECT_ROOT / "scripts" / "validate_docs.py"
_SPEC = importlib.util.spec_from_file_location("validate_docs", _SCRIPT_PATH)
assert _SPEC is not None
assert _SPEC.loader is not None
validate_docs = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(validate_docs)


def _make_project(root: Path, *, listed: list[str], business: list[str], gui: list[str]) -> None:
    """最小のプロジェクト構造 (サービスモジュールとカタログ) を作る."""
    services = root / "src" / "lorairo" / "services"
    gui_services = root / "src" / "lorairo" / "gui" / "services"
    docs = root / "docs"
    for directory in (services, gui_services, docs):
        directory.mkdir(parents=True)
    (services / "__init__.py").write_text("")
    (gui_services / "__init__.py").write_text("")
    for name in business:
        (services / name).write_text("")
    for name in gui:
        (gui_services / name).write_text("")
    catalog = "\n".join(f"- **パス**: `{path}`" for path in listed)
    (docs / "services.md").write_text(catalog, encoding="utf-8")


@pytest.mark.unit
def test_実リポジトリの全サービスモジュールがカタログに載っている() -> None:
    result = validate_docs.DocValidator(_PROJECT_ROOT).validate_service_counts()

    assert result.passed, f"{result.message}: {result.details}"


@pytest.mark.unit
def test_全モジュールが載っていれば件数付きで成功する(tmp_path: Path) -> None:
    _make_project(
        tmp_path,
        listed=["src/lorairo/services/a.py", "src/lorairo/gui/services/b.py"],
        business=["a.py"],
        gui=["b.py"],
    )

    result = validate_docs.DocValidator(tmp_path).validate_service_counts()

    assert result.passed
    assert "2 service modules" in result.message
    assert "1 business + 1 GUI" in result.message


@pytest.mark.unit
def test_モジュールを足してカタログに載せないと失敗する(tmp_path: Path) -> None:
    _make_project(
        tmp_path,
        listed=["src/lorairo/services/a.py"],
        business=["a.py", "new_service.py"],
        gui=["new_gui.py"],
    )

    result = validate_docs.DocValidator(tmp_path).validate_service_counts()

    assert not result.passed
    assert result.details is not None
    assert sorted(result.details) == [
        "src/lorairo/gui/services/new_gui.py is not listed in docs/services.md",
        "src/lorairo/services/new_service.py is not listed in docs/services.md",
    ]


@pytest.mark.unit
def test_内部モジュールと_init_は検査対象にしない(tmp_path: Path) -> None:
    _make_project(
        tmp_path,
        listed=["src/lorairo/services/a.py"],
        business=["a.py", "_private.py"],
        gui=[],
    )

    result = validate_docs.DocValidator(tmp_path).validate_service_counts()

    assert result.passed


@pytest.mark.unit
def test_カタログが無ければ失敗する(tmp_path: Path) -> None:
    _make_project(tmp_path, listed=[], business=[], gui=[])
    (tmp_path / "docs" / "services.md").unlink()

    result = validate_docs.DocValidator(tmp_path).validate_service_counts()

    assert not result.passed


@pytest.mark.unit
def test_既定の_encoding_が_cp932_でも_UTF8_の文書のパスを検査できる(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "docs").mkdir()
    for relative in ("CLAUDE.md", "docs/services.md", "docs/integrations.md", "docs/testing.md"):
        # "—" の UTF-8 バイト列は CP932 としてデコードできない
        (tmp_path / relative).write_text("検査対象の文書 — 参照なし", encoding="utf-8")
    original_read_text = Path.read_text

    def read_text_on_japanese_windows(
        self: Path, encoding: str | None = None, errors: str | None = None
    ) -> str:
        # 日本語 Windows (UTF-8 mode 無効) では encoding 未指定が CP932 になる
        return original_read_text(self, encoding=encoding or "cp932", errors=errors)

    monkeypatch.setattr(Path, "read_text", read_text_on_japanese_windows)

    result = validate_docs.DocValidator(tmp_path).validate_file_paths()

    assert result.passed, f"{result.message}: {result.details}"

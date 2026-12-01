"""submodule を含む merged worktree は自動削除せず、手動手順付きで skip する (#1724)。一時 git repo で検証する。"""

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
import cleanup_merged_worktrees as cleanup

GIT_BASE = [
    "git",
    "-c",
    "user.name=test",
    "-c",
    "user.email=test@example.com",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "protocol.file.allow=always",
    "-c",
    "init.defaultBranch=main",
]


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run([*GIT_BASE, *args], cwd=cwd, check=True, capture_output=True, text=True)
    return result.stdout


def init_repo(path: Path) -> None:
    path.mkdir(parents=True)
    git(path, "init", "-q")
    (path / "README").write_text("x\n", encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", "init")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """submodule を 1 つ持つ superproject (main) を作る。"""
    sub = tmp_path / "sub-origin"
    init_repo(sub)
    main = tmp_path / "main"
    init_repo(main)
    git(main, "submodule", "add", "-q", str(sub), "libs/sub")
    git(main, "commit", "-q", "-m", "add submodule")
    return main


def add_worktree(repo: Path, name: str, *, with_submodule: bool) -> cleanup.Worktree:
    path = repo / ".agents" / "worktree" / name
    git(repo, "worktree", "add", "-q", str(path), "-b", f"chore/{name}", "main")
    if with_submodule:
        git(path, "submodule", "update", "--init", "-q")
    return cleanup.Worktree(path=path, head=git(path, "rev-parse", "HEAD").strip(), branch=f"chore/{name}")


def assess(repo: Path, worktree: cleanup.Worktree) -> cleanup.Assessment | None:
    roots = tuple(repo / directory for directory in cleanup.WORKTREE_DIRECTORIES)
    return cleanup.assess_worktree(worktree, repo=repo, base="main", roots=roots)


@pytest.fixture(autouse=True)
def no_real_gh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cleanup, "pr_is_merged", lambda *args, **kwargs: False)


def test_git_refuses_submodule_worktree_without_force(repo: Path) -> None:
    """自動削除しない理由の前提: git は初期化済み submodule を含む worktree の削除を拒否する。"""
    worktree = add_worktree(repo, "refuse", with_submodule=True)
    result = cleanup.remove_worktree(worktree, repo=repo, force=False)
    assert result.returncode != 0
    assert worktree.path.exists()


def test_clean_submodule_worktree_is_skipped_with_manual_steps(repo: Path) -> None:
    worktree = add_worktree(repo, "clean-sub", with_submodule=True)
    assert cleanup.has_submodule_checkout(worktree.path)

    assessment = assess(repo, worktree)

    assert assessment is not None
    assert not assessment.remove
    assert "contains submodule checkout" in assessment.reason
    assert f"git -C {worktree.path} status --porcelain" in assessment.reason
    assert f"git worktree remove --force {worktree.path}" in assessment.reason
    assert "deinit" not in assessment.reason


def test_dirty_submodule_worktree_is_also_skipped(repo: Path) -> None:
    worktree = add_worktree(repo, "dirty-sub", with_submodule=True)
    (worktree.path / "libs" / "sub" / "scratch.txt").write_text("wip\n", encoding="utf-8")

    assessment = assess(repo, worktree)

    assert assessment is not None
    assert not assessment.remove


def test_uninitialized_submodule_worktree_is_removable(repo: Path) -> None:
    worktree = add_worktree(repo, "plain-sub", with_submodule=False)
    assert not cleanup.has_submodule_checkout(worktree.path)

    assessment = assess(repo, worktree)

    assert assessment is not None
    assert assessment.remove
    result = cleanup.remove_worktree(worktree, repo=repo, force=False)
    assert result.returncode == 0, result.stderr
    assert not worktree.path.exists()


def test_dirty_worktree_without_submodule_stays_silent(repo: Path) -> None:
    """submodule を含まない worktree の既存挙動 (差分ありは対象外) を変えない。"""
    worktree = add_worktree(repo, "dirty-plain", with_submodule=False)
    (worktree.path / "README").write_text("changed\n", encoding="utf-8")

    assert assess(repo, worktree) is None


def test_unmerged_submodule_worktree_is_not_reported(repo: Path) -> None:
    worktree = add_worktree(repo, "unmerged", with_submodule=True)
    (worktree.path / "new.txt").write_text("n\n", encoding="utf-8")
    git(worktree.path, "add", "new.txt")
    git(worktree.path, "commit", "-q", "-m", "ahead of main")
    ahead = cleanup.Worktree(
        worktree.path, git(worktree.path, "rev-parse", "HEAD").strip(), worktree.branch
    )

    assert assess(repo, ahead) is None


@pytest.mark.parametrize("dry_run", [True, False])
def test_main_never_removes_submodule_worktree_and_prints_skip(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], dry_run: bool
) -> None:
    with_sub = add_worktree(repo, "with-sub", with_submodule=True)
    without_sub = add_worktree(repo, "without-sub", with_submodule=False)
    monkeypatch.chdir(repo)
    argv = ["cleanup_merged_worktrees.py", "--base", "main", "--force"]
    monkeypatch.setattr(sys, "argv", [*argv, "--dry-run"] if dry_run else argv)

    assert cleanup.main() == 0

    out = capsys.readouterr().out
    assert f"skip {with_sub.path}" in out
    assert "contains submodule checkout, not removed automatically" in out
    assert with_sub.path.exists()
    if dry_run:
        assert f"would remove {without_sub.path}" in out
        assert without_sub.path.exists()
    else:
        assert f"removed {without_sub.path}" in out
        assert not without_sub.path.exists()

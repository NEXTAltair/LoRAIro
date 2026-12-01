"""submodule を含む merged worktree の cleanup 扱い (#1724) を一時 git repo で検証する。"""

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
    worktree = add_worktree(repo, "refuse", with_submodule=True)
    result = cleanup.remove_worktree(worktree, repo=repo, force=False)
    assert result.returncode != 0
    assert worktree.path.exists()


def test_clean_submodule_worktree_is_removed_with_force(repo: Path) -> None:
    worktree = add_worktree(repo, "clean-sub", with_submodule=True)
    assert cleanup.has_submodule_checkout(worktree.path)

    assessment = assess(repo, worktree)

    assert assessment is not None
    assert assessment.remove
    assert assessment.force
    assert "submodule" in assessment.reason
    result = cleanup.remove_worktree(worktree, repo=repo, force=assessment.force)
    assert result.returncode == 0, result.stderr
    assert not worktree.path.exists()


def test_uninitialized_submodule_worktree_needs_no_force(repo: Path) -> None:
    worktree = add_worktree(repo, "plain-sub", with_submodule=False)
    assert not cleanup.has_submodule_checkout(worktree.path)

    assessment = assess(repo, worktree)

    assert assessment is not None
    assert assessment.remove
    assert not assessment.force


def test_untracked_file_inside_submodule_is_skipped(repo: Path) -> None:
    worktree = add_worktree(repo, "dirty-sub", with_submodule=True)
    (worktree.path / "libs" / "sub" / "scratch.txt").write_text("wip\n", encoding="utf-8")

    assessment = assess(repo, worktree)

    assert assessment is not None
    assert not assessment.remove
    assert "uncommitted" in assessment.reason
    assert worktree.path.exists()


def test_untracked_file_is_detected_even_if_user_hides_untracked_files(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """グローバル設定 status.showUntrackedFiles=no でも未追跡ファイルを差分として扱う。"""
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "status.showUntrackedFiles")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "no")
    worktree = add_worktree(repo, "hidden-untracked", with_submodule=True)
    (worktree.path / "libs" / "sub" / "scratch.txt").write_text("wip\n", encoding="utf-8")

    assessment = assess(repo, worktree)

    assert assessment is not None
    assert not assessment.remove


def test_submodule_stash_is_skipped(repo: Path) -> None:
    """submodule の gitdir は worktree と共に消えるため、stash があれば自動 --force しない。"""
    worktree = add_worktree(repo, "stash-sub", with_submodule=True)
    sub = worktree.path / "libs" / "sub"
    (sub / "README").write_text("stashed\n", encoding="utf-8")
    git(sub, "stash", "push", "-q")
    assert not cleanup.has_local_changes(worktree.path)

    assessment = assess(repo, worktree)

    assert assessment is not None
    assert not assessment.remove
    assert "local-only history" in assessment.reason


def test_submodule_unpushed_commit_is_skipped(repo: Path) -> None:
    worktree = add_worktree(repo, "unpushed-sub", with_submodule=True)
    sub = worktree.path / "libs" / "sub"
    git(sub, "switch", "-q", "-c", "local-work")
    (sub / "extra.txt").write_text("e\n", encoding="utf-8")
    git(sub, "add", "extra.txt")
    git(sub, "commit", "-q", "-m", "local only")
    # コミット済みでも superproject 側は submodule ポインタ変更として差分になるため、
    # ここでは履歴判定だけを直接確認する
    assert cleanup.has_submodule_local_only_history(worktree.path)


def test_submodule_annotated_tag_on_pushed_commit_is_skipped(repo: Path) -> None:
    """tag オブジェクト自体の publish 状況は検証できないため、tag があれば skip する。"""
    worktree = add_worktree(repo, "tag-sub", with_submodule=True)
    git(worktree.path / "libs" / "sub", "tag", "-a", "-m", "local note", "v-local")
    assert not cleanup.has_local_changes(worktree.path)

    assessment = assess(repo, worktree)

    assert assessment is not None
    assert not assessment.remove
    assert "local-only history" in assessment.reason


def test_submodule_linked_worktree_is_skipped(repo: Path, tmp_path: Path) -> None:
    """submodule の gitdir に別 checkout (linked worktree) が依存していれば skip する。"""
    worktree = add_worktree(repo, "linked-sub", with_submodule=True)
    sub = worktree.path / "libs" / "sub"
    linked = tmp_path / "sub-linked"
    git(sub, "worktree", "add", "-q", "--detach", str(linked))
    (linked / "x.txt").write_text("x\n", encoding="utf-8")
    git(linked, "add", "x.txt")
    git(linked, "commit", "-q", "-m", "detached unpublished")
    assert not cleanup.has_local_changes(worktree.path)

    assessment = assess(repo, worktree)

    assert assessment is not None
    assert not assessment.remove
    assert "local-only history" in assessment.reason


def test_clean_pushed_submodule_has_no_local_only_history(repo: Path) -> None:
    worktree = add_worktree(repo, "pushed-sub", with_submodule=True)
    assert not cleanup.has_submodule_local_only_history(worktree.path)


def test_modified_superproject_file_is_skipped(repo: Path) -> None:
    worktree = add_worktree(repo, "dirty-top", with_submodule=True)
    (worktree.path / "README").write_text("changed\n", encoding="utf-8")

    assessment = assess(repo, worktree)

    assert assessment is not None
    assert not assessment.remove


def test_unmerged_worktree_is_not_reported(repo: Path) -> None:
    worktree = add_worktree(repo, "unmerged", with_submodule=True)
    (worktree.path / "new.txt").write_text("n\n", encoding="utf-8")
    git(worktree.path, "add", "new.txt")
    git(worktree.path, "commit", "-q", "-m", "ahead of main")
    ahead = cleanup.Worktree(
        worktree.path, git(worktree.path, "rev-parse", "HEAD").strip(), worktree.branch
    )

    assert assess(repo, ahead) is None


def test_dry_run_prints_handling_for_each_case(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clean = add_worktree(repo, "clean-sub", with_submodule=True)
    dirty = add_worktree(repo, "dirty-sub", with_submodule=True)
    (dirty.path / "libs" / "sub" / "scratch.txt").write_text("wip\n", encoding="utf-8")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(sys, "argv", ["cleanup_merged_worktrees.py", "--dry-run", "--base", "main"])

    assert cleanup.main() == 0

    out = capsys.readouterr().out
    assert f"would remove {clean.path}" in out
    assert "contains submodule checkout, clean verified" in out
    assert f"skip {dirty.path}" in out
    assert clean.path.exists()
    assert dirty.path.exists()

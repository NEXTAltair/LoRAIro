#!/usr/bin/env python3
"""Remove clean, merged worktrees owned by the current OS checkout only."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

WORKTREE_DIRECTORIES = (".worktrees", ".agents/worktree")
DEFAULT_BASE = "origin/main"


@dataclass(frozen=True)
class Worktree:
    path: Path
    head: str | None
    branch: str | None


def run_git(args: list[str], *, cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=check,
        capture_output=True,
        text=True,
    )


def run_gh(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["gh", *args],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
    )


def parse_worktrees(output: str) -> list[Worktree]:
    worktrees: list[Worktree] = []
    current: dict[str, str] = {}

    for line in output.splitlines():
        if not line:
            if current:
                worktrees.append(_worktree_from_record(current))
                current = {}
            continue

        key, _, value = line.partition(" ")
        current[key] = value

    if current:
        worktrees.append(_worktree_from_record(current))

    return worktrees


def _worktree_from_record(record: dict[str, str]) -> Worktree:
    branch_ref = record.get("branch")
    branch = branch_ref.removeprefix("refs/heads/") if branch_ref else None
    return Worktree(path=Path(record["worktree"]), head=record.get("HEAD"), branch=branch)


@dataclass(frozen=True)
class Assessment:
    """merged 判定済み worktree に対する扱い (削除 / skip) と、その理由。"""

    remove: bool
    reason: str
    force: bool = False


def has_submodule_checkout(path: Path) -> bool:
    """初期化済み (checkout 済み) の submodule を持つか。

    `git worktree remove` はこの場合 --force なしだと拒否する。
    `git submodule status` の先頭 `-` は未初期化なので除外する。
    """
    result = run_git(["submodule", "status"], cwd=path, check=False)
    return any(line and not line.startswith("-") for line in result.stdout.splitlines())


def has_local_changes(path: Path) -> bool:
    """未コミット差分 (未追跡含む) があるか。submodule 内部も再帰的に確認する。

    `status.showUntrackedFiles=no` 等のユーザー設定で未追跡ファイルが見えなくならないよう、
    `--untracked-files=all` を明示する (--force 削除の安全確認なので設定に依存させない)。
    """
    status_args = ["status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"]
    if run_git(status_args, cwd=path).stdout.strip():
        return True
    nested = run_git(
        [
            "submodule",
            "foreach",
            "--recursive",
            "--quiet",
            "git status --porcelain --untracked-files=all --ignore-submodules=none",
        ],
        cwd=path,
        check=False,
    )
    return bool(nested.stdout.strip())


def has_submodule_local_only_history(path: Path) -> bool:
    """submodule 内に remote へ未 push のコミット・ブランチ・タグ・stash があるか。

    submodule の gitdir は `.git/worktrees/<name>/modules/` 配下にあり、worktree 削除と一緒に
    消える。`git status` では見えない stash や未 push コミットを失わないよう確認する。
    remote が 1 つも無い場合は全コミットが未 push 扱いになり、安全側 (skip) に倒れる。
    tag は remote に publish 済みかをオフラインで検証できない (annotated tag は指す commit が
    push 済みでも tag オブジェクト自体が未 push たり得る) ので、ローカル tag が 1 つでもあれば
    安全側で未 push 扱いにする。submodule 自身の linked worktree が同じ gitdir に依存している
    場合も、その checkout の未 push コミットや gitdir を失うため対象にする。
    """
    result = run_git(
        [
            "submodule",
            "foreach",
            "--recursive",
            "--quiet",
            (
                "git rev-list -n 1 --branches HEAD --not --remotes; "
                "git stash list; "
                "git for-each-ref --count=1 refs/tags; "
                # submodule 自身の linked worktree が同じ gitdir に依存している場合
                "if [ \"$(git worktree list --porcelain | grep -c '^worktree ')\" -gt 1 ]; "
                "then echo linked-worktree; fi"
            ),
        ],
        cwd=path,
        check=False,
    )
    return bool(result.stdout.strip())


def head_is_merged(worktree: Worktree, *, repo: Path, base: str) -> bool:
    if not worktree.head:
        return False

    result = run_git(["merge-base", "--is-ancestor", worktree.head, base], cwd=repo, check=False)
    return result.returncode == 0


def pr_is_merged(worktree: Worktree, *, repo: Path) -> bool:
    if not worktree.branch:
        return False

    result = run_gh(
        [
            "pr",
            "list",
            "--head",
            worktree.branch,
            "--state",
            "merged",
            "--json",
            "number,mergedAt",
            "--limit",
            "1",
        ],
        cwd=repo,
    )
    if result.returncode != 0:
        return False

    try:
        prs = json.loads(result.stdout)
    except json.JSONDecodeError:
        return False

    return bool(prs)


def assess_worktree(
    worktree: Worktree, *, repo: Path, base: str, roots: tuple[Path, ...]
) -> Assessment | None:
    """cleanup 対象 root 配下の merged worktree について扱いを決める。

    対象外 (root 外・実体なし・未 merged) は None を返し、出力しない。
    submodule を含む worktree は、submodule 内も含め差分が無いと確認できた場合だけ
    --force で削除する。`submodule deinit` は共有 venv の editable install を壊すため使わない。
    """
    if not any(root in worktree.path.parents for root in roots):
        return None
    if not worktree.path.exists():
        return None

    if pr_is_merged(worktree, repo=repo):
        merged_reason = "merged PR"
    elif head_is_merged(worktree, repo=repo, base=base):
        merged_reason = f"HEAD is ancestor of {base}"
    else:
        return None

    if has_local_changes(worktree.path):
        return Assessment(
            remove=False,
            reason=f"{merged_reason}, but has uncommitted changes (including submodules); skipped",
        )
    if has_submodule_checkout(worktree.path):
        if has_submodule_local_only_history(worktree.path):
            return Assessment(
                remove=False,
                reason=(
                    f"{merged_reason}, but a submodule has local-only history "
                    "(unpushed commits/branches, tags, stash or linked worktrees) that removal would delete; skipped"
                ),
            )
        return Assessment(
            remove=True,
            reason=f"{merged_reason}; contains submodule checkout, clean verified -> git worktree remove --force",
            force=True,
        )
    return Assessment(remove=True, reason=merged_reason)


def removable_reason(worktree: Worktree, *, repo: Path, base: str, roots: tuple[Path, ...]) -> str | None:
    assessment = assess_worktree(worktree, repo=repo, base=base, roots=roots)
    if assessment is None or not assessment.remove:
        return None
    return assessment.reason


def remove_worktree(worktree: Worktree, *, repo: Path, force: bool) -> subprocess.CompletedProcess[str]:
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.append(str(worktree.path))
    return run_git(args, cwd=repo, check=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base", default=DEFAULT_BASE, help=f"base ref used for ancestry checks (default: {DEFAULT_BASE})"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="list removable worktrees without deleting them"
    )
    parser.add_argument("--force", action="store_true", help="pass --force to git worktree remove")
    args = parser.parse_args()

    repo = Path(run_git(["rev-parse", "--show-toplevel"], cwd=Path.cwd()).stdout.strip())
    common = Path(
        run_git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=repo).stdout.strip()
    )
    roots = tuple(common.parent / directory for directory in WORKTREE_DIRECTORIES)
    worktree_list = run_git(["worktree", "list", "--porcelain"], cwd=repo).stdout
    worktrees = parse_worktrees(worktree_list)

    matched = 0
    removed = 0
    for worktree in worktrees:
        assessment = assess_worktree(worktree, repo=repo, base=args.base, roots=roots)
        if assessment is None:
            continue

        branch = worktree.branch or "(detached)"
        if not assessment.remove:
            print(f"skip {worktree.path} [{branch}]: {assessment.reason}")
            continue

        reason = assessment.reason
        matched += 1
        if args.dry_run:
            print(f"would remove {worktree.path} [{branch}]: {reason}")
            continue

        result = remove_worktree(worktree, repo=repo, force=args.force or assessment.force)
        if result.returncode == 0:
            removed += 1
            print(f"removed {worktree.path} [{branch}]: {reason}")
        else:
            print(
                f"failed to remove {worktree.path} [{branch}]: {result.stderr.strip()}",
                file=sys.stderr,
            )

    if matched == 0:
        locations = ", ".join(map(str, roots))
        print(f"no clean merged worktrees found under {locations}")
        return 0
    elif args.dry_run:
        print(f"found {matched} removable worktree(s)")
        return 0

    print(f"removed {removed} merged worktree(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

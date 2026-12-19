"""Git branch integration, test execution, and integrate CLI subcommand."""

import os
from pathlib import Path
import re
import subprocess
import sys

from .decisions import record_decision
import platform_ops


def integrate_branch(
    worktree: Path,
    task_branch: str,
    into: str | None = None,
    message: str | None = None,
    push: bool = False,
    test_cmd: str | None = None,
    keep: bool = False,
    verbose: bool = False,
) -> int:
    """Integrate a task branch into target worktree.

    1. Runs git merge --no-ff <task_branch>.
       On conflict: prints conflicted files, runs git merge --abort, exits 3.
    2. Runs test command (default: the host interpreter, python on Windows and
       python3 elsewhere, plus skills/coding-compass/tests/run_fast.py).
       On failure: prints undo instructions, keeps merge commit, exits 4 without pushing.
    3. Pushes target branch only if push is True.
       On push failure: exits 5.
    4. Removes clean merged task worktree and deletes branch unless keep is True.
    Returns 0 on success.
    """
    if not into or not into.strip():
        sys.stderr.write("Error: --into is required and cannot be empty\n")
        return 1
    if into.startswith("task/"):
        sys.stderr.write("Error: --into cannot target a task/* branch\n")
        return 1
    if task_branch == into:
        sys.stderr.write("Error: Source and target branches must differ\n")
        return 1

    worktree = worktree.resolve()
    if not worktree.is_dir():
        sys.stderr.write(f"Error: Worktree directory not found: {worktree}\n")
        return 1

    # Check worktree validity and current branch
    res_br = subprocess.run(
        ["git", "-C", str(worktree), "branch", "--show-current"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if res_br.returncode != 0:
        sys.stderr.write(f"Error: Worktree is not a valid git repository: {worktree}\n")
        return 1

    current_branch = res_br.stdout.strip()
    if not current_branch:
        sys.stderr.write(f"Error: Worktree at {worktree} has detached HEAD\n")
        return 1

    if current_branch != into:
        sys.stderr.write(
            f"Error: Worktree checked-out branch '{current_branch}' does not match --into '{into}'\n"
        )
        return 1

    # 1. Run git merge --no-ff <task-branch>
    merge_cmd = ["git", "-C", str(worktree), "merge", "--no-ff"]
    if message:
        merge_cmd.extend(["-m", message])
    else:
        merge_cmd.append("--no-edit")
    merge_cmd.append(task_branch)

    merge_res = subprocess.run(
        merge_cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if merge_res.returncode != 0:
        conflicts = set()
        diff_res = subprocess.run(
            ["git", "-C", str(worktree), "diff", "--name-only", "--diff-filter=U"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if diff_res.stdout.strip():
            conflicts.update(line.strip() for line in diff_res.stdout.splitlines() if line.strip())

        status_res = subprocess.run(
            ["git", "-C", str(worktree), "status", "--porcelain"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        for line in status_res.stdout.splitlines():
            if line[:2] in ("UU", "AA", "UD", "DU", "DD", "AU", "UA"):
                conflicts.add(line[3:].strip())

        combined_text = (merge_res.stdout or "") + "\n" + (merge_res.stderr or "")
        for m in re.finditer(r"CONFLICT\s+\(content\):\s+Merge conflict in (.+)", combined_text):
            conflicts.add(m.group(1).strip())

        subprocess.run(["git", "-C", str(worktree), "merge", "--abort"], capture_output=True)

        if conflicts:
            print("\n".join(sorted(conflicts)))
            return 3
        if "conflict" in combined_text.lower():
            print("Merge conflict detected")
            return 3
        sys.stderr.write(f"Merge error: {combined_text.strip()}\n")
        return 1

    # 2. Run test command
    cmd_to_run = test_cmd or f"{platform_ops.python_command()} skills/coding-compass/tests/run_fast.py"
    test_res = subprocess.run(
        cmd_to_run,
        cwd=str(worktree),
        shell=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if verbose:
        if test_res.stdout:
            sys.stdout.write(test_res.stdout)
            sys.stdout.flush()
        if test_res.stderr:
            sys.stderr.write(test_res.stderr)
            sys.stderr.flush()
    if test_res.returncode != 0:
        if not verbose:
            from .output import format_cmd_failure_output
            combined = (test_res.stdout or "") + "\n" + (test_res.stderr or "")
            tail = format_cmd_failure_output(combined)
            if tail:
                print(f"Integration tests failed. Last output lines:\n{tail}")
            else:
                print("Integration tests failed.")
        sys.stderr.write(
            "Tests failed. Merge commit kept. To undo the merge without discarding history, run:\n"
            "  git revert -m 1 --no-edit HEAD\n"
            "or merge a fixed branch on top. Do not use git reset --hard: the guards deny it.\n"
        )
        return 4
    elif not verbose:
        print("Integration tests passed.")

    # 3. Push if requested
    if push:
        res_remotes = subprocess.run(
            ["git", "-C", str(worktree), "remote"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        remotes = res_remotes.stdout.split()
        if "origin" in remotes:
            push_cmd = ["git", "-C", str(worktree), "push", "origin", current_branch]
        else:
            push_cmd = ["git", "-C", str(worktree), "push"]

        push_res = subprocess.run(
            push_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if push_res.returncode != 0:
            sys.stderr.write(f"Push failed: {push_res.stderr or push_res.stdout}\n")
            return 5

    # 4. Clean up merged task worktree and branch unless --keep
    if not keep:
        reason = cleanup_task_worktree_and_branch(worktree, task_branch)
        if reason:
            print(f"Skipping cleanup: {reason}.")

    return 0


def find_task_worktree(repo_dir: Path, branch_name: str) -> Path | None:
    """Find worktree path for branch_name using git worktree list --porcelain."""
    res = subprocess.run(
        ["git", "-C", str(repo_dir), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0:
        return None

    current_wt = None
    expected_ref = f"refs/heads/{branch_name}"
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            current_wt = None
            continue
        if line.startswith("worktree "):
            current_wt = line[len("worktree "):].strip()
        elif line.startswith("branch "):
            ref = line[len("branch "):].strip()
            if ref == expected_ref or ref == branch_name:
                if current_wt:
                    return Path(current_wt)
    return None


def cleanup_task_worktree_and_branch(
    worktree: Path,
    task_branch: str,
    target_ref: str = "HEAD",
    *,
    approved_worktree: Path | None = None,
) -> str | None:
    """Remove merged task worktree (when clean) and delete branch with git branch -d.

    target_ref must contain task_branch (default HEAD). Returns None when cleaned up,
    otherwise a one-line reason the worktree or branch was kept.
    approved_worktree binds cleanup to the caller's verified real path; it must
    still resolve to itself and have task_branch checked out before removal.
    """
    anc_res = subprocess.run(
        ["git", "-C", str(worktree), "merge-base", "--is-ancestor", task_branch, target_ref],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if anc_res.returncode != 0:
        return f"branch '{task_branch}' is not merged"

    task_wt = approved_worktree if approved_worktree is not None else find_task_worktree(worktree, task_branch)
    if task_wt:
        if approved_worktree is not None:
            try:
                if task_wt.resolve(strict=True) != approved_worktree:
                    return f"worktree '{task_wt}' path identity changed"
            except (OSError, RuntimeError):
                return f"cannot verify worktree '{task_wt}' path identity"
            branch_res = subprocess.run(
                ["git", "-C", str(task_wt), "symbolic-ref", "--quiet", "--short", "HEAD"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            if branch_res.returncode != 0 or branch_res.stdout.strip() != task_branch:
                return f"worktree '{task_wt}' branch changed or cannot be verified"
        if task_wt.resolve() == worktree.resolve():
            return f"'{task_wt}' is the target worktree"

        status_res = subprocess.run(
            ["git", "-C", str(task_wt), "status", "--porcelain"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if status_res.returncode != 0 or status_res.stdout.strip():
            return f"worktree '{task_wt}' has uncommitted changes (dirty)"

        rm_res = subprocess.run(
            ["git", "-C", str(worktree), "worktree", "remove", str(task_wt)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if rm_res.returncode != 0:
            return f"failed to remove worktree '{task_wt}': {rm_res.stderr or rm_res.stdout}".strip()

    from .ship_git import safe_delete_merged_branch
    deleted, note = safe_delete_merged_branch(worktree, task_branch, target_ref)
    if not deleted:
        return f"branch deletion failed: {note}"
    return None


def cmd_integrate(args):
    why = getattr(args, "why", None)
    if not why or not str(why).strip():
        sys.stderr.write("Error: --why is required and cannot be empty\n")
        sys.exit(2)

    runs_dir = Path(args.runs_dir).resolve() if getattr(args, "runs_dir", None) else None
    tickets = [str(t).strip() for t in getattr(args, "ticket", []) if str(t).strip()]
    record_decision(
        runs_dir=runs_dir,
        kind="integrate",
        why=str(why).strip(),
        run_id=getattr(args, "id", None) or os.environ.get("AGY_TASK_RUN_ID"),
        tickets=tickets,
        parent_arg=getattr(args, "parent", None),
    )

    worktree = Path(args.worktree).resolve()
    rc = integrate_branch(
        worktree=worktree,
        task_branch=args.branch,
        into=getattr(args, "into", None),
        message=getattr(args, "message", None),
        push=args.push,
        test_cmd=getattr(args, "test_cmd", None),
        keep=getattr(args, "keep", False),
        verbose=getattr(args, "verbose", False),
    )
    sys.exit(rc)


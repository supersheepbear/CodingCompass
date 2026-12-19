"""Shared CLI argv builders for tests; model executables are guarded by helpers."""
from pathlib import Path
import sys


def spawn_cmd(*, id, brief, cwd, why="test", runs_dir=None, **extra):
    """Build spawn argv; None/False omit options, lists repeat their flag."""
    script = Path(__file__).resolve().parent.parent / "scripts" / "agy-task.py"
    argv = [sys.executable, str(script), "spawn"]
    options = dict(id=id, brief=brief, cwd=cwd, why=why, runs_dir=runs_dir)
    options["agent"] = "agy"
    options.update(extra)
    if "detach" not in options and "foreground" not in options:
        options["foreground"] = True
    for key, value in options.items():
        flag = "--" + key.replace("_", "-")
        values = value if isinstance(value, list) else [value]
        for item in values:
            if item is None or item is False:
                continue
            argv.append(flag)
            if item is not True:
                argv.append(str(item))
    return argv


def run_cli(args, *, cwd=None):
    """Exercise CLI parsing/dispatch in process; entrypoint tests cover execution."""
    import contextlib
    import io
    import os
    import subprocess
    scripts = str(Path(__file__).resolve().parent.parent / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    from agy_task.cli import main
    out, err = io.StringIO(), io.StringIO()
    with contextlib.chdir(cwd or os.getcwd()), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            result = main(args)
            code = result if isinstance(result, int) else 0
        except SystemExit as exc:
            code = exc.code
    return subprocess.CompletedProcess(args, code, out.getvalue(), err.getvalue())

"""Self-registering agy-task subcommands.

Each module here defines NAME, register(subparsers) and run(args); cli.py discovers them,
so a new subcommand never edits cli.py.
"""
import importlib
import pkgutil


def load():
    mods = []
    for info in sorted(pkgutil.iter_modules(__path__), key=lambda i: i.name):
        mods.append(importlib.import_module(f"{__name__}.{info.name}"))
    return mods

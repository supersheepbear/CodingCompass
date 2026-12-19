"""Path containment judged with the running host's real path semantics."""

import ntpath
import posixpath
import sys


def _path_module():
    """Return the path semantics of the running host.

    ``posixpath`` on POSIX (a backslash is an ordinary filename character and
    case matters) and ``ntpath`` on Windows (separators and case are folded).
    Tests that exercise Windows paths patch ``sys.platform`` rather than having
    this module translate one platform's paths into another's.
    """
    return ntpath if sys.platform == "win32" else posixpath


def _containment_parts(path) -> list[str]:
    """Split a path into normalized components using the host's semantics."""
    mod = _path_module()
    resolved = mod.normcase(mod.realpath(str(path)))
    return [part for part in resolved.replace(mod.sep, "/").split("/") if part]


def is_path_inside(target, allowed_roots) -> bool:
    """Return True when ``target`` is one of or below an allowed root."""
    target_parts = _containment_parts(target)
    if not target_parts:
        return False
    for root in allowed_roots:
        root_parts = _containment_parts(root)
        if root_parts and target_parts[:len(root_parts)] == root_parts:
            return True
    return False

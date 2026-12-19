"""Codex Windows sandbox shim: Python >= 3.13 turns mkdir(mode=0o700) into an owner-only ACL that the
sandbox's restricted token cannot write to (tempfile.mkdtemp -> PermissionError). Use inherited ACLs instead."""
import os
import sys

if os.name == "nt" and sys.version_info >= (3, 13):
    _mkdir = os.mkdir

    def _inherit_acl_mkdir(path, mode=0o777, *args, **kwargs):
        return _mkdir(path, 0o777 if mode == 0o700 else mode, *args, **kwargs)

    os.mkdir = _inherit_acl_mkdir

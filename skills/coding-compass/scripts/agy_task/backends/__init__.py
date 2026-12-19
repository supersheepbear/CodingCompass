"""Worker execution backends package for agy-task."""

from .agy import AgyBackend
from .base import WorkerBackend
from .claude import ClaudeBackend
from .codex import CodexBackend
from .commandcode import CommandCodeBackend
from .opencode import OpenCodeBackend
from .pi import PiBackend
from .zcode import ZCodeBackend

_BACKENDS = {
    "agy": AgyBackend,
    "claude": ClaudeBackend,
    "codex": CodexBackend,
    "commandcode": CommandCodeBackend,
    "opencode": OpenCodeBackend,
    "pi": PiBackend,
    "zcode": ZCodeBackend,
}


def get_backend(name: str | None = None) -> WorkerBackend:
    """Get backend instance by name (default: 'agy')."""
    backend_key = (name or "agy").lower()
    cls = _BACKENDS.get(backend_key)
    if not cls:
        raise ValueError(f"Unknown backend '{name}'. Available: {', '.join(_BACKENDS.keys())}")
    return cls()

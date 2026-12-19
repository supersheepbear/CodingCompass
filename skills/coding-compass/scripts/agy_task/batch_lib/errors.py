"""Batch errors."""


class BatchError(RuntimeError):
    """A batch cannot continue without a supervisor decision."""


class ManifestError(BatchError):
    """Manifest validation failed; nothing was started."""

    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))

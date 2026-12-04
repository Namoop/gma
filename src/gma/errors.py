"""Errors with distinct acquisition, overload, and persistence meanings."""


class EndOfStream(Exception):
    """A finite test/replay device has delivered all its captures."""


class CaptureCancelled(Exception):
    """Capture was cancelled without producing a completed frame."""


class PipelineOverload(RuntimeError):
    """A received capture could not enter the bounded pipeline in time."""

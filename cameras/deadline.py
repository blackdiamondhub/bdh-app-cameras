"""One wall-clock budget for everything a caller does (#118).

A request makes one :class:`Deadline` and hands the same object to every
step (listing go2rtc, registering streams, refreshing Protect), so no step
starts a fresh budget of its own. Socket timeouts are per read, not wall
clock, so code that must answer by a deadline waits on a Future with
:meth:`Deadline.left` rather than trusting a socket timeout.
"""
import time


class Deadline:
    """``Deadline(seconds)`` from now; ``Deadline(None)`` never expires."""

    __slots__ = ("at",)

    def __init__(self, seconds):
        self.at = None if seconds is None else time.monotonic() + seconds

    @property
    def unbounded(self):
        return self.at is None

    def left(self):
        """Seconds left (0 once passed), or None if unbounded."""
        return None if self.at is None else max(0.0, self.at - time.monotonic())

    def expired(self):
        return self.at is not None and time.monotonic() >= self.at

    def timeout(self, cap):
        """A per-call timeout: ``cap``, or less if the deadline is nearer."""
        left = self.left()
        return cap if left is None else min(cap, left)

    def __repr__(self):
        left = self.left()
        return "Deadline(never)" if left is None else f"Deadline({left:.3f}s left)"


NEVER = Deadline(None)

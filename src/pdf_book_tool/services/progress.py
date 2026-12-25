"""Progress updates that a worker thread can hand to the window."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class StageProgress:
    """One progress update: a human message plus optional item counts.

    ``total == 0`` means the step cannot report counts (a single call or an
    external program), which the UI shows as a busy indicator rather than a
    frozen percentage.
    """

    message: str
    done: int = 0
    total: int = 0

    @property
    def percent(self) -> int | None:
        """Completion percentage, or ``None`` when the step is uncountable."""

        if self.total <= 0:
            return None
        return max(0, min(100, round(self.done / self.total * 100)))

    def __str__(self) -> str:  # keeps old string-based logging readable
        if self.percent is None:
            return self.message
        return f"{self.message} {self.percent}%"

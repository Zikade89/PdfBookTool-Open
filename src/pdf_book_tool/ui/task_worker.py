"""Run a blocking workflow call off the GUI thread."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QThread, Signal


class WorkflowTask(QThread):
    """Execute one callable in the background and report its outcome.

    Optimization and colour-page correction both take seconds to minutes; doing
    them on the GUI thread would freeze the window with no progress feedback.
    Pass ``with_progress=True`` for a task that accepts a ``report`` callback.
    """

    completed = Signal(object)
    failed = Signal(str)
    progress = Signal(object)

    def __init__(
        self,
        task: Callable[..., object],
        parent: object | None = None,
        *,
        with_progress: bool = False,
    ) -> None:
        super().__init__(parent)
        self._task = task
        self._with_progress = with_progress

    def report(self, update: object) -> None:
        """Progress hook for the workflow; called from the worker thread."""

        self.progress.emit(update)

    def run(self) -> None:  # pragma: no cover - exercised through its signals
        try:
            result = self._task(self.report) if self._with_progress else self._task()
        except Exception as exc:  # noqa: BLE001 - the message is shown verbatim
            self.failed.emit(str(exc) or exc.__class__.__name__)
            return
        self.completed.emit(result)

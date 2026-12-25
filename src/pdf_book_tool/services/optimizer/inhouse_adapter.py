"""In-process monochrome optimizer adapter."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from pdf_book_tool.services import bundled
from pdf_book_tool.services.bw_export import DEFAULT_DPI
from pdf_book_tool.services.bw_pipeline import optimize_monochrome
from pdf_book_tool.services.progress import StageProgress


class OptimizationError(RuntimeError):
    """Raised when the built-in optimizer cannot finish."""


@dataclass(frozen=True)
class ProcessResult:
    succeeded: bool
    detail: str

ProgressCallback = Callable[[StageProgress], None]


class InHouseOptimizerAdapter:
    """Render and assemble the monochrome PDF inside this process."""

    def __init__(
        self,
        *,
        toolchain: Path | None = None,
        dpi: int = DEFAULT_DPI,
        remove_watermarks: bool = True,
        progress: ProgressCallback | None = None,
    ) -> None:
        self._toolchain = Path(toolchain) if toolchain is not None else None
        self._dpi = int(dpi)
        self._remove_watermarks = bool(remove_watermarks)
        self._progress = progress

    def optimize(
        self,
        source: Path,
        destination: Path,
        *,
        work_directory: Path | None = None,
        progress: ProgressCallback | None = None,
    ) -> ProcessResult:
        source = Path(source)
        destination = Path(destination)
        if source.resolve() == destination.resolve():
            raise ValueError("optimizer output path must differ from the source path")
        if not source.is_file():
            raise FileNotFoundError(f"source PDF does not exist: {source}")
        try:
            result = optimize_monochrome(
                source,
                destination,
                work_directory=work_directory,
                dpi=self._dpi,
                remove_watermarks=self._remove_watermarks,
                toolchain=self._toolchain,
                # An explicit hook from the window wins over the adapter default.
                progress=progress or self._progress,
            )
        except (RuntimeError, ValueError) as error:
            raise OptimizationError(f"内置黑白优化失败：{error}") from error
        detail = (
            f"内置引擎完成：{result.page_count} 页，书签 {result.toc_count} 个，"
            f"判定报告 {result.report.name}"
        )
        return ProcessResult(succeeded=True, detail=detail)

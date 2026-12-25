"""Application-level, non-destructive PDF processing workflow."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
import json
import shutil
import threading
from typing import Protocol, Union

import fitz

from pdf_book_tool.domain.models import JobStage, PdfJob
from pdf_book_tool.domain.toc import TocCandidate
from pdf_book_tool.services.bookmarks import write_bookmarks
from pdf_book_tool.services.color_pages import (
    COLOR_PAGES_REPORT_NAME,
    PIPELINE_REPORT_NAME,
    PageDecision,
    infer_decisions,
    parse_report,
    rebuild_candidate,
    write_report,
)
from pdf_book_tool.services.file_transaction import (
    OutputVerificationError,
    available_path,
    discard_backup,
    next_available_backup,
    backup_directory,
    replace_with_backup,
)
from pdf_book_tool.services.job_manager import JobManager
from pdf_book_tool.services.app_settings import EpubSettings
from pdf_book_tool.services.epub.detection import EpubFonts, detect_ebook_convert, detect_fonts
from pdf_book_tool.services.epub.normalize import EpubNormalizeStats, normalize_epub
from pdf_book_tool.services.epub.pdf_export import EpubConversionCancelled, EpubPdfOptions, EpubPdfResult, PdfFacts, export_pdf, font_role_report, verify_pdf
from pdf_book_tool.services.pdg import (
    ConversionReport,
    EmbeddedPdf,
    convert,
    embedded_pdf_members,
    extract_embedded_pdfs,
    is_pdf_member,
    list_members,
)
from pdf_book_tool.services.pdg.pages import is_page_file
from pdf_book_tool.services.progress import StageProgress
from pdf_book_tool.services.verifier import VerificationReport, verify_output
from pdf_book_tool.services.work_directory import is_within


#: Job artifact holding the archive's own directory (``BookContents.dat``).
ARCHIVE_CONTENTS_ARTIFACT = "book_contents"


class Optimizer(Protocol):
    """The small compatibility boundary required by this workflow."""

    def optimize(
        self,
        source: Path,
        destination: Path,
        *,
        work_directory: Path | None = None,
        progress: object | None = None,
    ) -> object: ...


class WorkflowUnavailableError(RuntimeError):
    """Raised when the user has not configured a compatible optimizer."""


class WorkflowExecutionError(RuntimeError):
    """Raised when a configured optimizer cannot produce a valid PDF."""


@dataclass(frozen=True)
class OptimizationResult:
    """A verified candidate retained separately from the original PDF."""

    candidate: Path
    report: VerificationReport


@dataclass(frozen=True)
class EpubBookResult:
    source: Path
    normalized_epub: Path | None
    pdf: Path | None
    normalize_stats: EpubNormalizeStats | None
    pdf_result: EpubPdfResult | None
    pdf_facts: PdfFacts | None
    job_id: str | None


@dataclass(frozen=True)
class EpubBatchResult:
    results: tuple[EpubBookResult, ...]
    failures: tuple[tuple[str, str], ...]

    @property
    def succeeded_count(self) -> int:
        return len(self.results)

    @property
    def failed_count(self) -> int:
        return len(self.failures)


@dataclass(frozen=True)
class EpubFinishResult:
    source: Path
    removed_original: bool
    backup: Path | None
    cleaned: tuple[Path, ...]


@dataclass(frozen=True)
class EpubFinishBatchResult:
    results: tuple[EpubFinishResult, ...]
    failures: tuple[tuple[str, str], ...]

    @property
    def removed_count(self) -> int:
        return sum(result.removed_original for result in self.results)

    @property
    def cleaned(self) -> tuple[Path, ...]:
        return tuple(path for result in self.results for path in result.cleaned)


@dataclass(frozen=True)
class OptimizationBatchResult:
    """The outcome of optimizing several jobs in one run.

    Jobs are independent: one failure is reported as ``(文件名, 原因)`` and never
    stops the rest of the batch.
    """

    results: tuple[OptimizationResult, ...]
    failures: tuple[tuple[str, str], ...]

    @property
    def optimized_count(self) -> int:
        return len(self.results)

    @property
    def failed_count(self) -> int:
        return len(self.failures)


@dataclass(frozen=True)
class TocWriteResult:
    """A separately written and verified PDF containing reviewed bookmarks."""

    candidate: Path
    report: VerificationReport


@dataclass(frozen=True)
class ColorPageReview:
    """The colour-page decision for a job, ready for display and correction."""

    job_id: str
    source: Path
    candidate: Path
    decisions: tuple[PageDecision, ...]
    correction_available: bool
    inferred: bool
    note: str

    @property
    def kept_pages(self) -> tuple[int, ...]:
        """Pages kept from the source PDF (colour preserved)."""

        return tuple(decision.page for decision in self.decisions if decision.kept)

    @property
    def replaced_pages(self) -> tuple[int, ...]:
        """Pages taken from the monochrome rebuild."""

        return tuple(decision.page for decision in self.decisions if not decision.kept)

    @property
    def suspicious_pages(self) -> tuple[int, ...]:
        """Pages whose decision sits close to the automatic threshold."""

        return tuple(decision.page for decision in self.decisions if decision.suspicious)


@dataclass(frozen=True)
class FinishPreview:
    """What finishing a job would use, shown before anything is touched."""

    job_id: str
    source: Path
    candidate: Path
    replace_destination: Path
    report: VerificationReport

    @property
    def uses_bookmarks(self) -> bool:
        return self.candidate.name.endswith(".bookmarked.pdf")


@dataclass(frozen=True)
class FinishResult:
    """The outcome of finishing one job."""

    job_id: str
    destination: Path
    backup: Path | None
    cleaned: tuple[Path, ...]
    report: VerificationReport
    job_removed: bool


@dataclass(frozen=True)
class FinishBatchResult:
    """The outcome of finishing several jobs at once."""

    results: tuple[FinishResult, ...]
    failures: tuple[tuple[str, str], ...]

    @property
    def finished_count(self) -> int:
        return len(self.results)

    @property
    def failed_count(self) -> int:
        return len(self.failures)

    @property
    def cleaned(self) -> tuple[Path, ...]:
        return tuple(path for result in self.results for path in result.cleaned)


@dataclass(frozen=True)
class ArchiveImportResult:
    """One PDG archive/folder converted into a PDF and queued as a job."""

    job_id: str
    report: ConversionReport


@dataclass(frozen=True)
class EmbeddedPdfImport:
    """Existing PDFs extracted from one archive and queued as separate jobs."""

    job_id: str
    source: Path
    pdfs: tuple[EmbeddedPdf, ...]


@dataclass(frozen=True)
class ArchiveImportBatchResult:
    """The outcome of converting several archives in one go."""

    results: tuple[ArchiveImportResult, ...]
    failures: tuple[tuple[str, str], ...]
    pdf_results: tuple[EmbeddedPdfImport, ...] = ()

    @property
    def imported_count(self) -> int:
        return len(self.results)

    @property
    def embedded_archive_count(self) -> int:
        return len(self.pdf_results)

    @property
    def embedded_pdf_count(self) -> int:
        return sum(len(result.pdfs) for result in self.pdf_results)

    @property
    def pdf_count(self) -> int:
        """兼容旧界面代码：现成 PDF 的总份数。"""

        return self.embedded_pdf_count

    @property
    def failed_count(self) -> int:
        return len(self.failures)

    @property
    def skipped_pages(self) -> int:
        return sum(len(result.report.skipped) for result in self.results)

    @property
    def needs_decoder(self) -> int:
        """Pages that only an external decoder can handle, across the batch."""

        return sum(len(result.report.needs_decoder) for result in self.results)


class PdfWorkflow:
    """Runs one persisted job without writing over a source file by surprise.

    Every processing step produces a separate candidate.  Only the explicit
    ``finish_job`` step replaces the source document, and it keeps a backup.
    """

    def __init__(self, job_manager: JobManager, *, optimizer: Optimizer | None = None, workers: int = 1) -> None:
        self._job_manager = job_manager
        self._optimizer = optimizer
        self._workers = max(1, min(workers, 8))  # clamp to 1-8
        self._epub_cancel = threading.Event()

    def cancel_epubs(self) -> None:
        """Cancel the active Calibre process and skip remaining books."""
        self._epub_cancel.set()

    def export_epubs(
        self, sources: Iterable[Path], *, options: EpubSettings,
        progress: Callable[[object], None] | None = None, add_to_queue: bool = True,
    ) -> EpubBatchResult:
        """Normalize and/or convert each EPUB independently."""
        books = [Path(source) for source in sources]
        self._epub_cancel.clear()
        results: list[EpubBookResult] = []
        failures: list[tuple[str, str]] = []
        for index, source in enumerate(books, 1):
            if self._epub_cancel.is_set():
                failures.append((source.name, "已取消"))
                continue
            def report(message: str) -> None:
                if progress:
                    progress(_scoped_progress(StageProgress(message), index, len(books)))
            try:
                if not options.normalize_notes and not options.to_pdf:
                    raise ValueError("请至少选择脚注整理或 PDF 转换")
                directory = options.output_directory or source.parent
                directory.mkdir(parents=True, exist_ok=True)
                normalized = None
                stats = None
                pdf = None
                conversion = None
                facts = None
                job_id = None
                input_epub = source
                if options.normalize_notes:
                    report("整理脚注")
                    normalized = available_path(directory / f"{source.stem}.normalized.epub")
                    stats = normalize_epub(source, normalized)
                    input_epub = normalized
                if options.to_pdf:
                    report("检测 Calibre 与字体")
                    calibre = detect_ebook_convert(options.ebook_convert)
                    fonts = detect_fonts(EpubFonts(options.body_font, options.hei_font, options.kai_font))
                    if calibre is None:
                        raise RuntimeError("找不到 Calibre 的 ebook-convert，请在设置中指定。")
                    if not all((fonts.body, fonts.hei, fonts.kai)):
                        raise RuntimeError("找不到完整的正文字体、黑体和楷体字体，请在设置中指定。")
                    pdf = available_path(directory / f"{source.stem}.pdf")
                    report("Calibre 正在转换 PDF")
                    conversion = export_pdf(input_epub, pdf, EpubPdfOptions(body_font=fonts.body, hei_font=fonts.hei, kai_font=fonts.kai, ebook_convert=calibre, page_numbers=options.page_numbers, font_size_pt=options.font_size_pt, line_height=options.line_height, margin_pt=options.margin_pt, indent_em=options.indent_em, justify=options.justify, split_mode=options.split_mode, documents_per_volume=options.documents_per_volume), cancel=self._epub_cancel, on_log=report)
                    facts = verify_pdf(pdf)
                    roles = {"body": "正文", "hei": "黑体", "kai": "楷体"}
                    requested = set(conversion.fonts_stats.get("source_roles", ()))
                    present = font_role_report(facts.fonts_used)
                    report(f"成品字体：{' '.join(roles[k] + (' ✓' if present[k] else ' ✗' if k in requested else ' —') for k in roles)}；{'分卷 ' + str(conversion.volume_count) + ' 卷' if conversion.used_split else '单次转换'}")
                    if add_to_queue and options.add_to_queue:
                        job_id = self._job_manager.create(pdf).id
                results.append(EpubBookResult(source, normalized, pdf, stats, conversion, facts, job_id))
                report("完成")
            except EpubConversionCancelled:
                failures.append((source.name, "已取消"))
                self._epub_cancel.set()
            except Exception as exc:  # one bad book must not stop the batch
                failures.append((source.name, str(exc)))
                report(f"失败：{exc}")
        return EpubBatchResult(tuple(results), tuple(failures))

    def finish_epubs(self, books, *, delete_original: bool = True, keep_backup: bool = True, cleanup: bool = True) -> EpubFinishBatchResult:
        results: list[EpubFinishResult] = []
        failures: list[tuple[str, str]] = []
        for book in books:
            cleaned: list[Path] = []
            backup: Path | None = None
            removed = False
            try:
                source, pdf = Path(book.source), Path(book.pdf) if book.pdf is not None else None
                normalized = Path(book.normalized_epub) if book.normalized_epub is not None else None
                if cleanup and normalized is not None and normalized.is_file() and normalized.resolve() not in {source.resolve(), pdf.resolve() if pdf else None}:
                    normalized.unlink()
                    cleaned.append(normalized)
                if delete_original:
                    if pdf is not None and source.resolve() == pdf.resolve():
                        failures.append((source.name, "成品与原件是同一个文件，已跳过"))
                    elif not source.is_file():
                        failures.append((source.name, "原文件已不存在"))
                    elif keep_backup:
                        backup = next_available_backup(source)
                        backup_directory(source).mkdir(parents=True, exist_ok=True)
                        source.replace(backup)
                        removed = True
                    else:
                        source.unlink()
                        removed = True
                results.append(EpubFinishResult(source, removed, backup, tuple(cleaned)))
            except Exception as exc:
                reason = str(exc) if isinstance(exc, ValueError) and str(exc) == "成品与原件是同一个文件，已跳过" else "无法完成文件处理，请检查文件是否被占用或权限是否足够"
                failures.append((Path(book.source).name, reason))
                results.append(EpubFinishResult(Path(book.source), removed, backup, tuple(cleaned)))
        return EpubFinishBatchResult(tuple(results), tuple(failures))

    def set_workers(self, workers: int) -> None:
        """Update the number of parallel workers for batch operations."""
        self._workers = max(1, min(workers, 8))

    def set_optimizer(self, optimizer: Optimizer | None) -> None:
        """Swap the optimizer, e.g. after the user changed the tool paths."""

        self._optimizer = optimizer

    @property
    def optimizer(self) -> Optimizer | None:
        """The optimizer in use; exposed so tests can pin the selected engine."""

        return self._optimizer

    def run_optimization(
        self, job_id: str, *, progress: Callable[[object], None] | None = None
    ) -> OptimizationResult:
        """Create and verify an external-optimizer candidate for *job_id*.

        A later explicit export/replacement step is responsible for moving this
        candidate.  This method only writes below the application's work folder.
        *progress* is forwarded to the optimizer when it accepts one, so the
        window can show a percentage instead of an apparently frozen dialog.
        """

        job = self._job_manager.get(job_id)
        if self._optimizer is None:
            self._mark_failed(job_id)
            raise WorkflowUnavailableError(
                "黑白优化不可用：内置引擎未初始化"
            )

        self._job_manager.transition(job_id, JobStage.OPTIMIZATION)
        candidate = self._candidate_path(job_id, job.source)
        work_directory = self._optimization_work_directory(job_id)
        candidate.parent.mkdir(parents=True, exist_ok=True)
        if candidate.exists():
            candidate.unlink()

        try:
            self._call_optimizer(job.source, candidate, work_directory, progress)
            if not candidate.is_file():
                raise WorkflowExecutionError("黑白优化未生成候选 PDF")
            report = verify_output(job.source, candidate)
            if not report.ok:
                raise WorkflowExecutionError("黑白优化候选 PDF 核验未通过")
        except Exception as exc:
            self._mark_failed(job_id)
            if isinstance(exc, WorkflowExecutionError):
                raise
            raise WorkflowExecutionError(f"黑白优化失败：{exc}") from exc

        self._job_manager.transition(
            job_id,
            JobStage.TOC_REVIEW,
            artifacts={
                **job.artifacts,
                **self._optimization_artifacts(job_id, job.source, candidate, work_directory),
            },
        )
        return OptimizationResult(candidate=candidate, report=report)

    def run_optimizations(
        self,
        job_ids: Iterable[str],
        *,
        progress: Callable[[object], None] | None = None,
    ) -> OptimizationBatchResult:
        """Optimize several jobs, sequentially or in parallel per settings.

        Each book goes through exactly the same verified single-job path as
        :meth:`run_optimization`; a book that fails is recorded and the batch
        continues, so an unattended batch of scans cannot be lost to one bad
        file.  Every progress update is prefixed with ``第 i/N 本`` so the
        window can show which book is being worked on.

        When ``self._workers > 1``, jobs run in parallel up to that limit.
        """

        pending = list(job_ids)
        total = len(pending)
        
        if self._workers == 1:
            # Sequential path: original behavior
            return self._run_optimizations_sequential(pending, total, progress)
        
        # Parallel path: use ThreadPoolExecutor
        return self._run_optimizations_parallel(pending, total, progress)

    def _run_optimizations_sequential(
        self,
        pending: list[str],
        total: int,
        progress: Callable[[object], None] | None,
    ) -> OptimizationBatchResult:
        """Sequential optimization: one job after another."""
        results: list[OptimizationResult] = []
        failures: list[tuple[str, str]] = []
        for index, job_id in enumerate(pending, start=1):
            label = job_id
            try:
                job = self._job_manager.get(job_id)
                label = job.source.name
            except Exception as exc:  # noqa: BLE001 - a broken record must not stop the batch
                failures.append((label, str(exc) or exc.__class__.__name__))
                continue

            def report(update: object, *, index: int = index, total: int = total) -> None:
                if progress is not None:
                    progress(_scoped_progress(update, index, total))

            try:
                results.append(self.run_optimization(job_id, progress=report if progress else None))
            except Exception as exc:  # noqa: BLE001 - one failure must not stop the batch
                failures.append((label, str(exc) or exc.__class__.__name__))
        return OptimizationBatchResult(results=tuple(results), failures=tuple(failures))

    def _run_optimizations_parallel(
        self,
        pending: list[str],
        total: int,
        progress: Callable[[object], None] | None,
    ) -> OptimizationBatchResult:
        """Parallel optimization: up to self._workers jobs concurrently."""
        results: list[OptimizationResult] = []
        failures: list[tuple[str, str]] = []
        completed_count = 0

        def optimize_one(job_id: str, index: int) -> tuple[int, str, OptimizationResult | None, str | None]:
            """Run one optimization, returning (index, label, result_or_none, error_or_none)."""
            label = job_id
            try:
                job = self._job_manager.get(job_id)
                label = job.source.name
            except Exception as exc:  # noqa: BLE001
                return (index, label, None, str(exc) or exc.__class__.__name__)

            def report(update: object, *, index: int = index, total: int = total) -> None:
                if progress is not None:
                    progress(_scoped_progress(update, index, total))

            try:
                result = self.run_optimization(job_id, progress=report if progress else None)
                return (index, label, result, None)
            except Exception as exc:  # noqa: BLE001
                return (index, label, None, str(exc) or exc.__class__.__name__)

        with ThreadPoolExecutor(max_workers=self._workers) as executor:
            futures = {
                executor.submit(optimize_one, job_id, idx): (job_id, idx)
                for idx, job_id in enumerate(pending, start=1)
            }
            
            for future in as_completed(futures):
                completed_count += 1
                index, label, result, error = future.result()
                
                if result is not None:
                    results.append(result)
                else:
                    failures.append((label, error or "未知错误"))
                
                # Report overall progress
                if progress is not None:
                    progress(StageProgress(
                        stage=f"已完成 {completed_count}/{total}",
                        ratio=completed_count / total if total > 0 else 1.0,
                    ))

        return OptimizationBatchResult(results=tuple(results), failures=tuple(failures))

    def import_archive(
        self,
        source: Path,
        *,
        password_file: Path | None = None,
        progress: Callable[[object], None] | None = None,
    ) -> Union[ArchiveImportResult, EmbeddedPdfImport]:
        """Convert one PDG zip/folder into a PDF and queue it as a normal job.

        The record is created first because its id names the ``candidates/<id>``
        folder the PDF lands in; the record is then pointed at that PDF, with the
        archive and the parsed directory kept as artifacts.  A conversion that
        produces nothing removes the record again rather than leaving an empty
        job behind.
        """

        source = Path(source)
        members = list_members(source)
        if any(is_pdf_member(name) for name in members) and not any(is_page_file(name) for name in members):
            return self._import_embedded_pdfs(
                source, password_file=password_file, progress=progress
            )
        job = self._job_manager.create(source)
        directory = self._job_manager.work_directory / "candidates" / job.id
        try:
            report = convert(source, directory, password_file=password_file, progress=progress, temp_directory=directory)
        except Exception:
            try:
                self._job_manager.remove(job.id)
            except Exception:  # noqa: BLE001 - the conversion error is the one that matters
                pass
            raise
        artifacts: dict[str, Path] = {"archive": source, "pdf_from_archive": report.output}
        contents_path = _write_contents_artifact(report, directory)
        if contents_path is not None:
            artifacts[ARCHIVE_CONTENTS_ARTIFACT] = contents_path
        self._job_manager.update_source(job.id, report.output, artifacts=artifacts)
        return ArchiveImportResult(job_id=job.id, report=report)

    def _import_embedded_pdfs(
        self,
        source: Path,
        *,
        password_file: Path | None,
        progress: Callable[[object], None] | None,
    ) -> EmbeddedPdfImport:
        members = embedded_pdf_members(source)
        jobs: list[str] = []
        extracted_pdfs: list[EmbeddedPdf] = []
        for member in members:
            job = self._job_manager.create(source)
            directory = self._job_manager.work_directory / "candidates" / job.id
            try:
                extracted = extract_embedded_pdfs(
                    source,
                    directory,
                    members=(member,),
                    password_file=password_file,
                    progress=progress,
                )
                pdf = next(item for item in extracted if item.member == member)
                self._job_manager.update_source(
                    job.id, pdf.path, artifacts={"archive": source}
                )
            except Exception:
                try:
                    self._job_manager.remove(job.id, delete_files=True)
                except Exception:  # noqa: BLE001 - preserve the extraction error
                    pass
                raise
            jobs.append(job.id)
            extracted_pdfs.append(pdf)
        return EmbeddedPdfImport(
            job_id=jobs[0], source=source, pdfs=tuple(extracted_pdfs)
        )

    def import_archives(
        self,
        sources: Iterable[Path],
        *,
        password_file: Path | None = None,
        progress: Callable[[object], None] | None = None,
    ) -> ArchiveImportBatchResult:
        """Convert several archives one after another, reporting failures per item."""

        pending = [Path(item) for item in sources]
        total = len(pending)
        results: list[ArchiveImportResult] = []
        pdf_results: list[EmbeddedPdfImport] = []
        failures: list[tuple[str, str]] = []
        for index, source in enumerate(pending, start=1):

            def report(update: object, *, index: int = index, total: int = total) -> None:
                if progress is not None:
                    progress(_scoped_progress(update, index, total))

            try:
                imported = self.import_archive(
                        source,
                        password_file=password_file,
                        progress=report if progress else None,
                    )
                if isinstance(imported, EmbeddedPdfImport):
                    pdf_results.append(imported)
                else:
                    results.append(imported)
            except Exception as exc:  # noqa: BLE001 - one bad archive must not stop the batch
                failures.append((source.name, str(exc) or exc.__class__.__name__))
        return ArchiveImportBatchResult(
            results=tuple(results), failures=tuple(failures), pdf_results=tuple(pdf_results)
        )

    def _call_optimizer(
        self,
        source: Path,
        candidate: Path,
        work_directory: Path,
        progress: Callable[[object], None] | None,
    ) -> None:
        """Run the optimizer, forwarding *progress* when it accepts one.

        Test doubles and older adapters only take ``work_directory``; probing the
        signature keeps both call shapes working without a swallowed TypeError.
        """

        import inspect

        optimize = self._optimizer.optimize  # type: ignore[union-attr]
        if progress is None:
            optimize(source, candidate, work_directory=work_directory)
            return
        try:
            supports_progress = "progress" in inspect.signature(optimize).parameters
        except (TypeError, ValueError):
            supports_progress = False
        if supports_progress:
            optimize(source, candidate, work_directory=work_directory, progress=progress)
        else:
            optimize(source, candidate, work_directory=work_directory)

    def begin_toc_review(self, job_id: str) -> Path:
        """Return the PDF to write bookmarks into, entering TOC review if needed.

        The OCR workbench can start from an analysed job: the source PDF is a
        valid base for bookmarks even before any optimisation has run.
        """

        job = self._job_manager.get(job_id)
        source = Path(job.artifacts.get("optimized_pdf", job.source))
        if job.stage is JobStage.ANALYSIS:
            self._job_manager.transition(job_id, JobStage.TOC_REVIEW)
        elif job.stage is not JobStage.TOC_REVIEW:
            raise WorkflowExecutionError(
                f"当前任务状态（{job.stage.value}）不能识别目录；请重新导入该 PDF 后再试"
            )
        return source

    def prepare_toc_review(self, job_id: str) -> tuple[TocCandidate, ...]:
        """Read bookmark candidates without writing anything.

        Scanned documents with no text layer return no candidates from the text
        layer, so a job created from a PDG archive falls back to the directory
        stored inside that archive (``BookContents.dat``), mapped onto PDF pages
        via the 「正文首页」 the converter detected.  Either way the result is only
        a proposal: it still has to be reviewed before bookmarks are written.
        """

        job = self._job_manager.get(job_id)
        source = job.artifacts.get("optimized_pdf", job.source)
        candidates = _extract_text_layer_toc(source)
        if not candidates:
            stored = job.artifacts.get(ARCHIVE_CONTENTS_ARTIFACT)
            if stored is not None:
                with fitz.open(source) as document:
                    page_count = document.page_count
                candidates = _stored_contents_candidates(Path(stored), page_count)
        if job.stage is JobStage.ANALYSIS:
            self._job_manager.transition(job_id, JobStage.TOC_REVIEW)
        elif job.stage is not JobStage.TOC_REVIEW:
            raise WorkflowExecutionError("当前任务不能开始目录校对")
        return candidates

    def write_reviewed_toc(
        self, job_id: str, candidates: list[TocCandidate] | tuple[TocCandidate, ...]
    ) -> TocWriteResult:
        """Persist reviewed candidates, verify them, and retain a new output file."""

        job = self._job_manager.get(job_id)
        if job.stage is JobStage.ANALYSIS:
            # The OCR workbench may write bookmarks for a job that has not been
            # optimised yet; entering TOC review is the same first step the
            # text-layer flow took.
            self._job_manager.transition(job_id, JobStage.TOC_REVIEW)
            job = self._job_manager.get(job_id)
        elif job.stage is not JobStage.TOC_REVIEW:
            raise WorkflowExecutionError(f"当前任务状态（{job.stage.value}）不能写入目录书签")
        source = job.artifacts.get("optimized_pdf", job.source)
        output = self._bookmarked_path(job_id, source)
        output.parent.mkdir(parents=True, exist_ok=True)
        if output.exists():
            output.unlink()
        try:
            self._job_manager.transition(job_id, JobStage.BOOKMARK_WRITE)
            write_bookmarks(source, output, candidates)
            self._job_manager.transition(job_id, JobStage.VERIFY)
            report = verify_output(source, output)
            if not report.ok:
                raise WorkflowExecutionError("目录候选 PDF 核验未通过")
            completed = self._job_manager.get(job_id)
            self._job_manager.transition(
                job_id,
                JobStage.COMPLETE,
                artifacts={**completed.artifacts, "bookmarked_pdf": output},
            )
        except Exception as exc:
            self._mark_failed(job_id)
            if isinstance(exc, WorkflowExecutionError):
                raise
            raise WorkflowExecutionError(f"写入书签失败：{exc}") from exc
        return TocWriteResult(candidate=output, report=report)

    def load_color_page_review(self, job_id: str) -> ColorPageReview:
        """Return which pages were kept in colour for *job_id*.

        Jobs optimized before the per-page report was retained fall back to
        measuring the candidate, which the note labels as inferred.
        """

        job = self._job_manager.get(job_id)
        candidate = Path(job.artifacts.get("optimized_pdf", job.source))
        decisions = parse_report(job.artifacts.get("color_pages_report"))
        inferred = not decisions
        if inferred:
            decisions = infer_decisions(candidate)
        rebuilt = job.artifacts.get("rebuilt_pdf")
        correction_available = rebuilt is not None and Path(rebuilt).is_file()
        return ColorPageReview(
            job_id=job_id,
            source=job.source,
            candidate=candidate,
            decisions=decisions,
            correction_available=correction_available,
            inferred=inferred,
            note=_color_page_note(inferred=inferred, correction_available=correction_available),
        )

    def apply_color_page_corrections(
        self, job_id: str, kept_pages: Iterable[int]
    ) -> ColorPageReview:
        """Rebuild the candidate with exactly *kept_pages* left in colour.

        Only the page merge is repeated; the optimization work is
        reused from the retained work folder.  The result is verified and kept as
        a separate ``*.corrected.pdf`` candidate.
        """

        job = self._job_manager.get(job_id)
        candidate = job.artifacts.get("optimized_pdf")
        rebuilt = job.artifacts.get("rebuilt_pdf")
        if candidate is None or rebuilt is None or not Path(rebuilt).is_file():
            raise WorkflowExecutionError(
                "缺少黑白重建中间文件，无法直接修正；请重新运行一次“黑白优化”后再核对"
            )
        candidate = Path(candidate)
        # Always derived from the source stem so repeated corrections overwrite
        # the same file instead of producing *.corrected.corrected.pdf.
        output = candidate.parent / f"{job.source.stem}.optimized.corrected.pdf"
        try:
            decisions = rebuild_candidate(
                source=job.source,
                replacement=Path(rebuilt),
                output=output,
                kept_pages=kept_pages,
                previous=parse_report(job.artifacts.get("color_pages_report")),
            )
            report = verify_output(job.source, output)
            if not report.ok:
                raise WorkflowExecutionError("修正后的候选 PDF 核验未通过（页数或书签目标异常）")
            report_path = write_report(self._color_pages_report_path(job_id), decisions)
        except Exception as exc:
            if isinstance(exc, WorkflowExecutionError):
                raise
            raise WorkflowExecutionError(f"修正彩色页失败：{exc}") from exc

        self._job_manager.update_artifacts(
            job_id, {"optimized_pdf": output, "color_pages_report": report_path}
        )
        return self.load_color_page_review(job_id)

    def preview_finish(self, job_id: str) -> FinishPreview:
        """Return which candidate finishing would use, already verified."""

        job = self._job_manager.get(job_id)
        candidate = self.final_candidate(job_id)
        if candidate is None:
            raise WorkflowExecutionError("该任务还没有可用的候选 PDF，请先执行“黑白优化”")
        report = verify_output(job.source, candidate)
        if not report.ok:
            raise WorkflowExecutionError("候选 PDF 未通过核验，不能作为最终成品")
        return FinishPreview(
            job_id=job_id,
            source=job.source,
            candidate=candidate,
            replace_destination=self._replacement_destination(job),
            report=report,
        )

    def preview_finish_many(self, job_ids: Iterable[str]) -> tuple[FinishPreview, ...]:
        """Previews for the jobs that already have a verified candidate.

        Jobs without one are skipped rather than blocking the batch.
        """

        previews: list[FinishPreview] = []
        for job_id in job_ids:
            try:
                previews.append(self.preview_finish(job_id))
            except WorkflowExecutionError:
                continue
        return tuple(previews)

    def finish_jobs(
        self,
        job_ids: Iterable[str],
        *,
        replace_source: bool,
        save_to_directory: Path | None = None,
        cleanup: bool = True,
        remove_from_queue: bool = True,
        keep_backup: bool = True,
    ) -> FinishBatchResult:
        """Finish several jobs, reporting failures instead of stopping at the first.

        Each job keeps its own transactional replacement and its own backup, so
        one bad document cannot damage the others.
        """

        results: list[FinishResult] = []
        failures: list[tuple[str, str]] = []
        for job_id in job_ids:
            label = job_id
            try:
                job = self._job_manager.get(job_id)
                label = job.source.name
                save_as: Path | None = None
                if not replace_source:
                    if save_to_directory is None:
                        raise WorkflowExecutionError("请选择另存文件夹")
                    save_as = available_path(
                        Path(save_to_directory) / f"{job.source.stem}.completed.pdf"
                    )
                results.append(
                    self.finish_job(
                        job_id,
                        replace_source=replace_source,
                        save_as=save_as,
                        cleanup=cleanup,
                        remove_from_queue=remove_from_queue,
                        keep_backup=keep_backup,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - one failure must not stop the batch
                failures.append((label, str(exc) or exc.__class__.__name__))
        return FinishBatchResult(results=tuple(results), failures=tuple(failures))

    def final_candidate(self, job_id: str) -> Path | None:
        """Return the most complete candidate for *job_id*, when one exists."""

        return self._final_candidate(self._job_manager.get(job_id))

    def finish_job(
        self,
        job_id: str,
        *,
        replace_source: bool,
        save_as: Path | None = None,
        cleanup: bool = True,
        remove_from_queue: bool = True,
        keep_backup: bool = True,
    ) -> FinishResult:
        """Finish a job: publish the candidate, then clean up its working files.

        ``replace_source`` swaps the candidate into the imported document's
        place, keeping the previous content as ``backup/*.backup.pdf`` (verified before
        and after the swap, restored on failure). ``keep_backup=False`` still uses the
        same transactional flow but deletes the backup after success, so failures can
        still roll back. ``cleanup`` deletes this job's ``candidates/<id>`` folder, so
        the work area does not grow with every finished book, and ``remove_from_queue``
        drops the queue record.
        """

        preview = self.preview_finish(job_id)
        source = Path(preview.source)
        candidate = Path(preview.candidate)

        backup: Path | None = None
        destination = Path(preview.replace_destination) if replace_source else source
        try:
            if replace_source:
                if destination != source:
                    # Imported archives put their first PDF inside the folder
                    # cleaned below. Publish a copy beside the archive first;
                    # the original remains recoverable until finishing succeeds.
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with source.open("rb") as original, destination.open("xb") as published:
                        shutil.copyfileobj(original, published)
                    shutil.copystat(source, destination)
                backup = replace_with_backup(
                    destination,
                    candidate,
                    verify_output,
                    backup=next_available_backup(destination),
                )
                if not keep_backup:
                    discard_backup(backup)
                    backup = None
            else:
                if save_as is None:
                    raise WorkflowExecutionError("请选择另存位置")
                destination = Path(save_as)
                if destination.resolve() == source.resolve():
                    raise WorkflowExecutionError("另存位置不能就是原文件本身")
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(candidate, destination)
        except OutputVerificationError as exc:
            raise WorkflowExecutionError(f"成品未通过核验，已完成的操作已回滚：{exc}") from exc
        except (OSError, ValueError) as exc:
            raise WorkflowExecutionError(f"完成失败：{exc}") from exc

        if replace_source and destination != source and not remove_from_queue:
            self._job_manager.update_source(job_id, destination)
        cleaned = (
            self._clean_working_files(job_id, protected=(destination, backup))
            if cleanup
            else ()
        )
        removed = False
        if remove_from_queue:
            self._job_manager.remove(job_id)
            removed = True
        return FinishResult(
            job_id=job_id,
            destination=destination,
            backup=backup,
            cleaned=cleaned,
            report=preview.report,
            job_removed=removed,
        )

    @staticmethod
    def _final_candidate(job: PdfJob) -> Path | None:
        """Return the most complete candidate a job has produced so far."""

        for name in ("bookmarked_pdf", "optimized_pdf"):
            candidate = job.artifacts.get(name)
            if candidate is not None and Path(candidate).is_file():
                return Path(candidate)
        return None

    def _replacement_destination(self, job: PdfJob) -> Path:
        """Choose a lasting location when the source lives in disposable work."""

        source = Path(job.source)
        folder = self._job_manager.work_directory / "candidates" / job.id
        if not is_within(source, folder):
            return source
        archive = job.artifacts.get("archive")
        parent = Path(archive).parent if archive is not None else self._job_manager.work_directory
        if not parent.is_dir() or is_within(parent, folder):
            parent = self._job_manager.work_directory
        return available_path(parent / source.name)

    def _clean_working_files(
        self, job_id: str, *, protected: tuple[Path | None, ...] = ()
    ) -> tuple[Path, ...]:
        """Delete this job's working folder: candidates, corrections, work dir."""

        folder = self._job_manager.work_directory / "candidates" / job_id
        if not folder.is_dir() or not is_within(folder, self._job_manager.work_directory):
            return ()
        if any(path is not None and is_within(path, folder) for path in protected):
            return ()
        shutil.rmtree(folder)
        return (folder,)

    def _optimization_work_directory(self, job_id: str) -> Path:
        return self._job_manager.work_directory / "candidates" / job_id / "optimization-work"

    def ocr_work_directory(self, job_id: str) -> Path:
        """本次目录识别的工作目录（放在该任务的 candidates 目录里，随任务一起清理）。"""
        folder = self._job_manager.work_directory / "candidates" / job_id / "ocr-work"
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def ocr_text_directory(self, job_id: str) -> Path:
        """识别文本和候选记录的长期留存目录。"""
        folder = self._job_manager.work_directory / "candidates" / job_id / "ocr-text"
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def _color_pages_report_path(self, job_id: str) -> Path:
        return (
            self._job_manager.work_directory
            / "candidates"
            / job_id
            / COLOR_PAGES_REPORT_NAME
        )

    def _optimization_artifacts(
        self, job_id: str, source: Path, candidate: Path, work_directory: Path
    ) -> dict[str, Path]:
        """Collect the files a later colour-page review needs from the work folder."""

        artifacts: dict[str, Path] = {
            "optimized_pdf": candidate,
            "optimization_work": work_directory,
        }
        rebuilt = work_directory / f"{source.stem}.monochrome.pdf"
        if rebuilt.is_file():
            artifacts["rebuilt_pdf"] = rebuilt
        decisions = parse_report(work_directory / PIPELINE_REPORT_NAME)
        if decisions:
            artifacts["color_pages_report"] = write_report(
                self._color_pages_report_path(job_id), decisions
            )
        return artifacts

    def _candidate_path(self, job_id: str, source: Path) -> Path:
        return (
            self._job_manager.work_directory
            / "candidates"
            / job_id
            / f"{source.stem}.optimized.pdf"
        )

    def _bookmarked_path(self, job_id: str, source: Path) -> Path:
        return (
            self._job_manager.work_directory
            / "candidates"
            / job_id
            / f"{source.stem}.bookmarked.pdf"
        )

    def _mark_failed(self, job_id: str) -> None:
        try:
            current = self._job_manager.get(job_id)
            if current.stage is not JobStage.FAILED:
                self._job_manager.transition(job_id, JobStage.FAILED)
        except Exception:
            # Preserve the original processing exception; failure persistence is
            # best-effort when a corrupt job record itself is the root problem.
            pass


def _write_contents_artifact(report: ConversionReport, directory: Path) -> Path | None:
    """Persist the archive's directory next to the generated PDF, as JSON.

    ``BookContents.dat`` page numbers are printed page numbers, so the detected
    「正文首页」 travels with the entries — without it the mapping would be a guess.
    """

    if not report.contents:
        return None
    payload = {
        "first_body_page": report.first_body_page,
        "source": str(report.source),
        "entries": [
            {
                "title": entry.title,
                "level": entry.level,
                "printed_page": entry.printed_page,
                "code": entry.code,
            }
            for entry in report.contents
        ],
    }
    try:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "book_contents.json"
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n"
        )
    except OSError:
        return None
    return path


def _stored_contents_candidates(stored: Path, page_count: int) -> tuple[TocCandidate, ...]:
    """Turn a stored ``book_contents.json`` into reviewable candidates."""

    try:
        payload = json.loads(Path(stored).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    if not isinstance(payload, dict):
        return ()
    first_body_page = payload.get("first_body_page")
    entries = payload.get("entries")
    if not isinstance(first_body_page, int) or not isinstance(entries, list):
        return ()
    candidates: list[TocCandidate] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        printed = item.get("printed_page")
        if not isinstance(title, str) or not title.strip() or not isinstance(printed, int):
            continue
        level = item.get("level")
        page = printed + first_body_page - 1
        if 1 <= page <= page_count:
            candidates.append(
                TocCandidate(
                    title=title.strip(),
                    level=level if isinstance(level, int) and level > 0 else 1,
                    page=page,
                    confidence=None,
                    source="pdg-contents",
                )
            )
    return tuple(candidates)


def _scoped_progress(update: object, index: int, total: int) -> StageProgress:
    """One job's progress update, labelled with its place in a batch."""

    message = str(getattr(update, "message", update))
    return StageProgress(
        f"第 {index}/{total} 本 · {message}",
        int(getattr(update, "done", 0) or 0),
        int(getattr(update, "total", 0) or 0),
    )


def _color_page_note(*, inferred: bool, correction_available: bool) -> str:
    """Explain where the colour-page data came from and whether it can be fixed."""

    if not correction_available:
        return (
            "此任务缺少黑白重建中间文件，只能查看判定结果；"
            "如需修改，请重新运行一次“黑白优化”（新版会保留核对数据）。"
        )
    if inferred:
        return (
            "此任务未保留优化时的逐页判定报告，色度由成品页重新测量推断"
            "（原因标注为“推断”），修改后可直接重新生成候选。"
        )
    return "数据来自黑白优化时的逐页判定报告；修改后可重新生成候选并再次核验。"


def _extract_text_layer_toc(source: Path) -> tuple[TocCandidate, ...]:
    """Extract common ``title .... page`` lines from a PDF's selectable text."""

    candidates: list[TocCandidate] = []
    with fitz.open(source) as document:
        for page in document:
            for raw_line in page.get_text("text").splitlines():
                parsed = _parse_toc_line(raw_line)
                if parsed is None:
                    continue
                title, target = parsed
                if 1 <= target <= document.page_count:
                    candidates.append(
                        TocCandidate(title, 1, target, None, "text-layer")
                    )
    return tuple(candidates)


def _parse_toc_line(line: str) -> tuple[str, int] | None:
    """Parse a conservative dotted-leader TOC line without guessing headings."""

    import re

    match = re.match(r"^\s*(.+?)\s*(?:\.{2,}|…{2,})\s*(\d+)\s*$", line)
    if match is None:
        return None
    title = match.group(1).strip()
    return (title, int(match.group(2))) if title else None

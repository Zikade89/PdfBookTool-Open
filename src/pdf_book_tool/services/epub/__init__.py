"""In-process EPUB preparation and academic PDF export."""

from .normalize import EpubNormalizeStats, normalize_epub
from .pdf_export import EpubConversionCancelled, EpubPdfOptions, EpubPdfResult, export_pdf, verify_pdf
from .volumes import Volume, VolumePlan, plan_volumes, merge_pdfs
from .pdf_export import build_volume_epub

__all__ = ["EpubNormalizeStats", "normalize_epub", "EpubConversionCancelled", "EpubPdfOptions", "EpubPdfResult", "export_pdf", "verify_pdf", "Volume", "VolumePlan", "plan_volumes", "build_volume_epub", "merge_pdfs"]

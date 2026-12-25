"""Consented OpenAI-compatible visual OCR provider.

The provider accepts rendered images only.  It has no PDF path argument, which
keeps the remote request limited to images explicitly named in its manifest.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Sequence

import httpx

from pdf_book_tool.domain.provider_settings import ProviderSettings
from pdf_book_tool.domain.toc import TocCandidate
from pdf_book_tool.services.ocr.providers import OcrProviderResult, ProviderSource


@dataclass(frozen=True)
class RequestManifest:
    """The human-reviewable description of a single remote OCR request."""

    destination_origin: str
    model: str
    selected_page_numbers: tuple[int, ...]


def build_request_manifest(
    settings: ProviderSettings, selected_page_numbers: Sequence[int]
) -> RequestManifest:
    """Build the exact request scope that the UI must show for approval."""

    pages = tuple(selected_page_numbers)
    if not pages or any(page < 1 for page in pages) or len(set(pages)) != len(pages):
        raise ValueError("selected OCR pages must be unique one-based page numbers")
    return RequestManifest(
        destination_origin=settings.destination_origin,
        model=settings.model,
        selected_page_numbers=pages,
    )


class OpenAICompatibleOcrProvider:
    """Extract unreviewed TOC candidates through a user-configured API."""

    def __init__(
        self,
        settings: ProviderSettings,
        *,
        api_key: str,
        client: httpx.Client | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        if not api_key:
            raise ValueError("OCR API key is required")
        if timeout_seconds <= 0:
            raise ValueError("OCR timeout must be positive")
        self._settings = settings
        self._api_key = api_key
        self._client = client or httpx.Client()
        self._timeout_seconds = timeout_seconds

    def extract(
        self,
        images: Sequence[bytes],
        *,
        approved_manifest: RequestManifest,
    ) -> OcrProviderResult:
        """Send only manifest-approved page renderings and parse candidates."""

        pages = tuple(images)
        self._validate_manifest(approved_manifest, pages)
        response = self._client.post(
            self._settings.chat_completions_url,
            headers={"Authorization": f"Bearer {self._api_key}"},
            json=self._payload(pages),
            timeout=self._timeout_seconds,
        )
        response.raise_for_status()
        candidates = self._parse_candidates(response.json())
        return OcrProviderResult(
            candidates=candidates,
            source=ProviderSource(
                provider="openai-compatible",
                model=self._settings.model,
                toc_pages=approved_manifest.selected_page_numbers,
            ),
        )

    def _validate_manifest(
        self, manifest: RequestManifest, images: tuple[bytes, ...]
    ) -> None:
        if (
            manifest.destination_origin != self._settings.destination_origin
            or manifest.model != self._settings.model
            or len(manifest.selected_page_numbers) != len(images)
        ):
            raise ValueError("OCR request does not match the approved manifest")
        if any(not image for image in images):
            raise ValueError("rendered OCR page data is required")

    def _payload(self, images: tuple[bytes, ...]) -> dict[str, object]:
        content: list[dict[str, object]] = [
            {
                "type": "text",
                "text": (
                    "Read these table-of-contents page images. Return JSON only, with "
                    "an entries array containing title, level, page, and confidence."
                ),
            }
        ]
        for image in images:
            encoded = base64.b64encode(image).decode("ascii")
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,{encoded}"},
                }
            )
        return {
            "model": self._settings.model,
            "messages": [{"role": "user", "content": content}],
            "temperature": 0,
            "response_format": {"type": "json_object"},
        }

    @staticmethod
    def _parse_candidates(response: object) -> tuple[TocCandidate, ...]:
        try:
            content = response["choices"][0]["message"]["content"]
            data = json.loads(content)
            entries = data["entries"] if isinstance(data, dict) else data
        except (IndexError, KeyError, TypeError, json.JSONDecodeError) as error:
            raise ValueError("OCR response did not contain TOC JSON entries") from error
        if not isinstance(entries, list):
            raise ValueError("OCR entries must be a JSON array")

        candidates: list[TocCandidate] = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("OCR entry must be an object")
            try:
                confidence = entry.get("confidence")
                # 页码可以缺：模型读不出的条目仍然保留（page=None → 界面上标「待确认」），
                # 而不是把整条丢掉或让整个请求失败。
                raw_page = entry.get("page")
                try:
                    page = int(raw_page) if raw_page is not None and str(raw_page).strip() != "" else None
                except (TypeError, ValueError):
                    page = None
                candidates.append(
                    TocCandidate(
                        title=str(entry["title"]),
                        level=int(entry.get("level") or 1),
                        page=page,
                        confidence=float(confidence) if confidence is not None else None,
                        source="openai-compatible",
                    )
                )
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError("OCR entry has invalid TOC fields") from error
        return tuple(candidates)

"""
Translation orchestration.

- translate(): translate one block of text (used by the text tool).
- translate_segments(): translate many short texts (document paragraphs) over a
  single shared connection — used by document mode.

Both share _translate_one(), which runs the full pipeline for one text:
protect glossary terms -> sentence-aware chunk -> translate chunks -> reassemble
-> restore glossary terms.
"""

import asyncio

import httpx

from services.sarvam_service import SarvamClient, SarvamError
from utils import language_config as cfg
from utils import term_protection
from utils.text_chunker import plan_chunks, reassemble

# Max simultaneous requests to the engine. Text mode sends only a few chunks, so
# it can go wider; documents send dozens of paragraphs. We keep document
# concurrency moderate so a big file finishes quickly (well under any HTTP
# timeout), and rely on the patient, Retry-After-aware retries in
# sarvam_service to recover from the occasional rate-limit blip.
_CONCURRENCY = 5
_DOC_CONCURRENCY = 4

# Sarvam's free/Starter plan allows ~60 requests/minute per ACCOUNT. Document
# mode makes one request per paragraph, so a big document easily exceeds that
# and gets HTTP 429. We cap the document request rate safely below the limit.
# On a paid plan (Pro 200/min, Business 1000/min) raise this number.
_DOC_MAX_RPM = 50
_DOC_MIN_INTERVAL = 60.0 / _DOC_MAX_RPM  # seconds between request dispatches


class _RateLimiter:
    """Spaces out request dispatches so we never exceed a target requests/min."""

    def __init__(self, min_interval: float):
        self._min_interval = min_interval
        self._lock = asyncio.Lock()
        self._next = 0.0

    async def acquire(self) -> None:
        async with self._lock:
            loop = asyncio.get_event_loop()
            now = loop.time()
            scheduled = max(now, self._next)
            self._next = scheduled + self._min_interval
            delay = scheduled - now
        if delay > 0:
            await asyncio.sleep(delay)


class TranslationError(Exception):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


async def _translate_one(
    sarvam: SarvamClient,
    http_client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    text: str,
    target_language_key: str,
    style_key: str,
    speaker_gender: str,
    protect_terms: bool,
    rate_limiter: "_RateLimiter | None" = None,
) -> tuple[str, int, int]:
    """
    Translate a single text. Returns (translated_text, chunk_count, protected_count).
    Uses a shared http client and semaphore so callers can batch many texts.
    When a rate_limiter is given, each engine request is paced through it.
    """
    language = cfg.get_language(target_language_key)
    style = cfg.get_style(style_key)

    mapping: dict[str, dict] = {}
    source_text = text
    if protect_terms:
        source_text, mapping = term_protection.protect(text)

    template, pieces = plan_chunks(source_text, cfg.MAX_CHARS_PER_REQUEST)
    if not pieces:
        # Nothing translatable (e.g. a line of only digits/punctuation).
        return text, 0, 0

    async def run(piece: str) -> str:
        async with semaphore:
            if rate_limiter is not None:
                await rate_limiter.acquire()
            return await sarvam.translate_chunk(
                http_client,
                text=piece,
                source_language_code=cfg.SOURCE_LANGUAGE_CODE,
                target_language_code=language["code"],
                model=style["model"],
                mode=style["mode"],
                speaker_gender=speaker_gender,
            )

    translated_pieces = await asyncio.gather(*(run(p) for p in pieces))
    out = reassemble(template, list(translated_pieces))
    if mapping:
        out = term_protection.restore(out, mapping, target_language_key)
    return out, len(pieces), len(mapping)


async def translate(
    client: SarvamClient,
    text: str,
    target_language_key: str,
    style_key: str,
    speaker_gender: str = "Male",
    protect_terms: bool = True,
) -> dict:
    """Translate `text` into one target language with one style (text tool)."""
    text = (text or "").strip()
    if not text:
        raise TranslationError("No text provided to translate.", status_code=400)
    if not cfg.is_supported_language(target_language_key):
        raise TranslationError(
            f"Unsupported target language: '{target_language_key}'.", status_code=400
        )

    language = cfg.get_language(target_language_key)
    style = cfg.get_style(style_key)
    semaphore = asyncio.Semaphore(_CONCURRENCY)

    try:
        async with httpx.AsyncClient() as http_client:
            out, chunks, protected = await _translate_one(
                client, http_client, semaphore, text,
                target_language_key, style_key, speaker_gender, protect_terms,
            )
    except SarvamError as exc:
        raise TranslationError(exc.message, status_code=exc.status_code or 502)

    return {
        "translated_text": out,
        "source_language": "English",
        "target_language": language["english_name"],
        "target_language_key": target_language_key,
        "style": style["label"],
        "characters": len(text),
        "chunks": chunks,
        "protected_terms": protected,
    }


async def translate_many(
    client: SarvamClient,
    text: str,
    target_language_keys: list[str],
    style_key: str,
    speaker_gender: str = "Male",
    protect_terms: bool = True,
) -> list[dict]:
    """Translate the same text into several target languages (one per entry)."""
    results = []
    for key in target_language_keys:
        results.append(
            await translate(client, text, key, style_key, speaker_gender, protect_terms)
        )
    return results


async def translate_segments(
    client: SarvamClient,
    texts: list[str],
    target_language_key: str,
    style_key: str,
    speaker_gender: str = "Male",
    protect_terms: bool = True,
) -> list[str]:
    """
    Translate a list of texts (document paragraphs) concurrently over one shared
    connection, preserving order. Empty texts pass through unchanged.
    """
    if not cfg.is_supported_language(target_language_key):
        raise TranslationError(
            f"Unsupported target language: '{target_language_key}'.", status_code=400
        )

    semaphore = asyncio.Semaphore(_DOC_CONCURRENCY)
    try:
        async with httpx.AsyncClient() as http_client:
            async def one(text: str) -> str:
                if not text or not text.strip():
                    return text
                # No hard rate-limiter: translate quickly (like it did on the
                # first working build) and let sarvam_service's retries ride out
                # any transient 429.
                out, _c, _p = await _translate_one(
                    client, http_client, semaphore, text,
                    target_language_key, style_key, speaker_gender, protect_terms,
                    None,
                )
                return out

            return list(await asyncio.gather(*(one(t) for t in texts)))
    except SarvamError as exc:
        raise TranslationError(exc.message, status_code=exc.status_code or 502)

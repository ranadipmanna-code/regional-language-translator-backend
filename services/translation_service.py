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

# Max simultaneous requests to the engine, to respect rate limits while still
# translating long documents quickly.
_CONCURRENCY = 5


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
) -> tuple[str, int, int]:
    """
    Translate a single text. Returns (translated_text, chunk_count, protected_count).
    Uses a shared http client and semaphore so callers can batch many texts.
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

    semaphore = asyncio.Semaphore(_CONCURRENCY)
    try:
        async with httpx.AsyncClient() as http_client:
            async def one(text: str) -> str:
                if not text or not text.strip():
                    return text
                out, _c, _p = await _translate_one(
                    client, http_client, semaphore, text,
                    target_language_key, style_key, speaker_gender, protect_terms,
                )
                return out

            return list(await asyncio.gather(*(one(t) for t in texts)))
    except SarvamError as exc:
        raise TranslationError(exc.message, status_code=exc.status_code or 502)

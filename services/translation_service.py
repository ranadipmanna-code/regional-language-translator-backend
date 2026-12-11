"""
Translation orchestration.

Takes a full English passage, chunks it, sends every chunk to the engine
concurrently (bounded), and reassembles the translated text in the original
paragraph structure. This is the "pipeline" the frontend calls into.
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


async def translate(
    client: SarvamClient,
    text: str,
    target_language_key: str,
    style_key: str,
    speaker_gender: str = "Male",
    protect_terms: bool = True,
) -> dict:
    """
    Translate `text` (English) into one target language with one style.

    When `protect_terms` is True, glossary terms (tool names, technical
    vocabulary) are shielded from translation and restored afterwards so they
    stay consistent and in English. See config/glossary.py.

    Returns a dict with the translated text and useful metadata.
    """
    text = (text or "").strip()
    if not text:
        raise TranslationError("No text provided to translate.", status_code=400)

    if not cfg.is_supported_language(target_language_key):
        raise TranslationError(
            f"Unsupported target language: '{target_language_key}'.",
            status_code=400,
        )

    language = cfg.get_language(target_language_key)
    style = cfg.get_style(style_key)

    # Shield glossary terms before chunking so placeholders never split across
    # a chunk boundary. mapping is empty when protection is off.
    mapping: dict[str, str] = {}
    source_text = text
    if protect_terms:
        source_text, mapping = term_protection.protect(text)

    template, pieces = plan_chunks(source_text, cfg.MAX_CHARS_PER_REQUEST)
    if not pieces:
        raise TranslationError("No translatable text found.", status_code=400)

    semaphore = asyncio.Semaphore(_CONCURRENCY)

    async with httpx.AsyncClient() as http_client:

        async def run(piece: str) -> str:
            async with semaphore:
                return await client.translate_chunk(
                    http_client,
                    text=piece,
                    source_language_code=cfg.SOURCE_LANGUAGE_CODE,
                    target_language_code=language["code"],
                    model=style["model"],
                    mode=style["mode"],
                    speaker_gender=speaker_gender,
                )

        try:
            translated_pieces = await asyncio.gather(*(run(p) for p in pieces))
        except SarvamError as exc:
            raise TranslationError(exc.message, status_code=exc.status_code or 502)

    translated_text = reassemble(template, list(translated_pieces))

    # Swap glossary placeholders back for their final (English / override) form.
    protected_count = len(mapping)
    if mapping:
        translated_text = term_protection.restore(
            translated_text, mapping, target_language_key
        )

    return {
        "translated_text": translated_text,
        "source_language": "English",
        "target_language": language["english_name"],
        "target_language_key": target_language_key,
        "style": style["label"],
        "characters": len(text),
        "chunks": len(pieces),
        "protected_terms": protected_count,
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
            await translate(
                client, text, key, style_key, speaker_gender, protect_terms
            )
        )
    return results

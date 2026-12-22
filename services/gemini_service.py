"""
Google Gemini translation engine.

Why this exists: Sarvam translates one request per chunk, so a document of ~80
paragraphs makes ~80 requests and trips the free-tier 60/min rate limit (or, once
paced, takes minutes and times out). Gemini is an LLM, so it translates MANY
paragraphs in a single request — a whole FG is usually one call that returns in
seconds. It also follows instructions, so tone and "keep technical terms in
English" are handled in the prompt instead of a hand-maintained glossary.

This talks to the Gemini REST API over httpx (no extra SDK dependency).
Docs: https://ai.google.dev/gemini-api/docs
"""

import asyncio
import json
import random

import httpx

from config import glossary
from utils import language_config as cfg

GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"

# How many characters of source text to put in one request. The whole FG
# (~3,800 chars) fits in one call; bigger documents split into a few calls.
_CHAR_BUDGET = 6000
_MAX_RETRIES = 5
_RETRYABLE = {429, 500, 502, 503, 504}


class GeminiError(Exception):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _batch_by_budget(texts: list[str], budget: int) -> list[list[int]]:
    """Group consecutive item indices so each group's text stays under budget."""
    batches: list[list[int]] = []
    current: list[int] = []
    size = 0
    for i, t in enumerate(texts):
        length = len(t)
        if current and size + length > budget:
            batches.append(current)
            current, size = [], 0
        current.append(i)
        size += length
    if current:
        batches.append(current)
    return batches


class GeminiClient:
    def __init__(self, api_key: str, model: str = "gemini-3.1-flash-lite"):
        if not api_key:
            raise GeminiError("GEMINI_API_KEY is not configured on the server.")
        self._api_key = api_key
        self._model = model

    def _system_prompt(self, language_name: str, style_label: str, style_desc: str) -> str:
        terms = ", ".join(glossary.KEEP_VERBATIM)
        return (
            f"You are an expert LOCALIZER into {language_name} — not a literal "
            f"translator. You will receive a JSON array of English strings from a "
            f"training/course deck. Your job is transcreation: make each string read as "
            f"if a skilled native {language_name} speaker wrote it from scratch.\n"
            f"CORE PRINCIPLE (balanced): First understand the full meaning and context "
            f"of a string, then express it the way a native {language_name} speaker would "
            f"actually say or write it — natural word order, idiom and phrasing — NOT a "
            f"word-by-word rendering of the English. Restructure sentences freely for a "
            f"natural flow. BUT stay faithful: never change or add facts, numbers, names "
            f"or steps, never drop information and never invent any. Natural, yet "
            f"accurate — a balance, not a loose paraphrase.\n"
            f"HEADINGS & LABELS: short titles, headings, section headers and term labels "
            f"(a few words, not a full sentence) must be rendered PRECISELY, accurately "
            f"and consistently — use the standard correct term and do NOT creatively "
            f"reword them. Only full sentences and paragraphs get the natural "
            f"transcreation above.\n"
            f"VOCABULARY: prefer the natural everyday {language_name} word for a common "
            f"concept over a transliteration of the English (for example, in Bengali "
            f"'industry' becomes 'শিল্প', not 'ইন্ডাস্ট্রি'; 'management' becomes "
            f"'ব্যবস্থাপনা'). Apply the equivalent natural-vocabulary rule for whatever "
            f"{language_name} is.\n"
            f"Tone/register: {style_label} — {style_desc} Use the polite, respectful "
            f"register a native {language_name} trainer would use with adult learners.\n"
            f"Keep the following terms EXACTLY in English (do not translate or "
            f"transliterate them): {terms}. Also keep in English any genuine product "
            f"names, tool names, software/UI labels, AI/ML technical terms, and model "
            f"names.\n"
            f"FORMATTING TAGS: some strings contain inline tags — <b>…</b> marks bold "
            f"text, <i>…</i> italic, <h>…</h> highlighted text. These mark words that "
            f"must keep that formatting in {language_name}. Rules: (1) keep every tag "
            f"exactly as written — <b> </b> <i> </i> <h> </h> — never translate, rename, "
            f"drop, add or reorder a tag; (2) wrap the translated words that correspond to "
            f"the wrapped source words, so the SAME phrase stays bold/italic/highlighted; "
            f"(3) keep tags balanced and correctly nested; (4) a string with no tags gets "
            f"no tags. Treat the tags as markup, not as words to translate.\n"
            f"Return ONLY a JSON array of the translated strings, in the SAME order and "
            f"the SAME length as the input array. Do not add, merge, split, drop, number "
            f"or comment on items. An empty input string stays an empty string."
        )

    async def _generate(self, http: httpx.AsyncClient, system_prompt: str, user_text: str) -> str:
        url = f"{GEMINI_BASE}/models/{self._model}:generateContent"
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_text}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "temperature": 0.4,
            },
        }
        headers = {"x-goog-api-key": self._api_key, "Content-Type": "application/json"}

        for attempt in range(_MAX_RETRIES):
            try:
                resp = await http.post(url, json=payload, headers=headers, timeout=120.0)
            except httpx.RequestError as exc:
                if attempt == _MAX_RETRIES - 1:
                    raise GeminiError(f"Network error contacting Gemini: {exc}")
                await asyncio.sleep(1.5 * (attempt + 1))
                continue

            if resp.status_code == 200:
                data = resp.json()
                try:
                    return data["candidates"][0]["content"]["parts"][0]["text"]
                except (KeyError, IndexError, TypeError):
                    # Safety blocks or empty candidates land here.
                    raise GeminiError("Gemini returned no translation for a section.")

            if resp.status_code in _RETRYABLE:
                retry_after = resp.headers.get("Retry-After", "")
                delay = (
                    float(retry_after)
                    if retry_after.strip().isdigit()
                    else min(2.0 * (2 ** attempt), 20.0) + random.uniform(0, 0.5)
                )
                await asyncio.sleep(delay)
                continue

            if resp.status_code in (400, 403):
                raise GeminiError(
                    f"Gemini rejected the request (HTTP {resp.status_code}). "
                    f"Check GEMINI_API_KEY and GEMINI_MODEL.",
                    status_code=resp.status_code,
                )
            raise GeminiError(
                f"Gemini error (HTTP {resp.status_code}).", status_code=resp.status_code
            )

        raise GeminiError(
            "Gemini is rate-limiting right now. Please wait a moment and try again.",
            status_code=429,
        )

    async def _translate_group(
        self, http: httpx.AsyncClient, system_prompt: str, group: list[str]
    ) -> list[str]:
        """Translate one group of strings, with an alignment-safe fallback."""
        user_text = json.dumps(group, ensure_ascii=False)
        raw = await self._generate(http, system_prompt, user_text)

        parsed = None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None

        if isinstance(parsed, list) and len(parsed) == len(group):
            return [str(x) for x in parsed]

        # Alignment failed. If it's a single item, best-effort return the raw text.
        if len(group) == 1:
            text = raw.strip()
            if text.startswith("[") and text.endswith("]"):
                try:
                    one = json.loads(text)
                    if isinstance(one, list) and one:
                        return [str(one[0])]
                except json.JSONDecodeError:
                    pass
            return [text or group[0]]

        # Otherwise split the group and retry each half — never misalign output.
        mid = len(group) // 2
        left = await self._translate_group(http, system_prompt, group[:mid])
        right = await self._translate_group(http, system_prompt, group[mid:])
        return left + right

    async def translate_texts(
        self, texts: list[str], target_language_key: str, style_key: str
    ) -> list[str]:
        """
        Translate a list of strings into one language, preserving order and length.
        Empty strings pass through unchanged. Batches many strings per request.
        """
        if not cfg.is_supported_language(target_language_key):
            raise GeminiError(
                f"Unsupported target language: '{target_language_key}'.", status_code=400
            )
        language = cfg.get_language(target_language_key)
        style = cfg.get_style(style_key)
        system_prompt = self._system_prompt(
            language["english_name"], style["label"], style.get("description", "")
        )

        # Work only on the non-empty items; keep empties in place.
        nonempty_idx = [i for i, t in enumerate(texts) if t and t.strip()]
        payload = [texts[i] for i in nonempty_idx]
        results = list(texts)  # start as a copy; empties stay as-is

        if payload:
            async with httpx.AsyncClient() as http:
                for group in _batch_by_budget(payload, _CHAR_BUDGET):
                    group_texts = [payload[j] for j in group]
                    translated = await self._translate_group(http, system_prompt, group_texts)
                    for local_j, translated_text in zip(group, translated):
                        results[nonempty_idx[local_j]] = translated_text

        return results

"""
Thin async client for the Sarvam Translation API.

This is the ONLY file that knows how to talk to Sarvam. If we ever switch
translation providers, we replace this file and keep the same
`translate_chunk` signature — the rest of the backend is unaffected.

Docs: https://docs.sarvam.ai/api-reference/text/translate-text
Endpoint: POST https://api.sarvam.ai/translate
Auth: api-subscription-key header
"""

import asyncio

import httpx

SARVAM_BASE_URL = "https://api.sarvam.ai"
TRANSLATE_PATH = "/translate"

import random

# Status codes worth retrying (transient) vs. failing fast (client error).
_RETRYABLE = {429, 500, 502, 503, 504}
# Rate limiting (429) on a big document needs patient retries, so we try several
# times with growing backoff and honour any Retry-After the server sends.
_MAX_RETRIES = 6
_BACKOFF_BASE = 2.0
_BACKOFF_CAP = 20.0


def _backoff_delay(attempt: int) -> float:
    """Exponential backoff with jitter: ~2, 4, 8, 16, 20, 20s (+ a little)."""
    return min(_BACKOFF_BASE * (2 ** attempt), _BACKOFF_CAP) + random.uniform(0, 0.75)


class SarvamError(Exception):
    """Raised when the Sarvam API returns an unrecoverable error."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class SarvamClient:
    def __init__(self, api_key: str, base_url: str = SARVAM_BASE_URL):
        if not api_key:
            # Surfaced clearly on startup / first call so deploys fail loud.
            raise SarvamError("SARVAM_API_KEY is not configured on the server.")
        self._api_key = api_key
        self._url = base_url.rstrip("/") + TRANSLATE_PATH

    @property
    def _headers(self) -> dict:
        return {
            "api-subscription-key": self._api_key,
            "Content-Type": "application/json",
        }

    async def translate_chunk(
        self,
        client: httpx.AsyncClient,
        text: str,
        source_language_code: str,
        target_language_code: str,
        model: str,
        mode: str,
        speaker_gender: str = "Male",
        numerals_format: str = "international",
    ) -> str:
        """
        Translate a single chunk (<= engine char limit).

        `client` is a shared httpx.AsyncClient so connections are pooled across
        all chunks of one request.
        """
        payload = {
            "input": text,
            "source_language_code": source_language_code,
            "target_language_code": target_language_code,
            "model": model,
            "mode": mode,
            "speaker_gender": speaker_gender,
            "numerals_format": numerals_format,
        }

        last_error: str = "Unknown translation error."
        for attempt in range(_MAX_RETRIES):
            try:
                response = await client.post(
                    self._url,
                    json=payload,
                    headers=self._headers,
                    timeout=60.0,
                )
            except httpx.RequestError as exc:
                last_error = f"Network error contacting translation engine: {exc}"
                await asyncio.sleep(_backoff_delay(attempt))
                continue

            if response.status_code == 200:
                data = response.json()
                translated = data.get("translated_text")
                if translated is None:
                    raise SarvamError("Translation engine returned no text.")
                return translated

            if response.status_code in _RETRYABLE:
                last_error = f"Engine busy (HTTP {response.status_code})."
                # Prefer the server's Retry-After hint when rate-limited (429).
                retry_after = response.headers.get("Retry-After", "")
                if retry_after.strip().isdigit():
                    delay = min(float(retry_after), 60.0)
                else:
                    delay = _backoff_delay(attempt)
                await asyncio.sleep(delay)
                continue

            # Non-retryable (400/403/422 etc.). Surface a clean message,
            # never echo the API key or raw internals to the client.
            detail = _safe_detail(response)
            if response.status_code == 403:
                raise SarvamError(
                    "Translation engine rejected the API key (HTTP 403).",
                    status_code=403,
                )
            raise SarvamError(
                f"Translation failed (HTTP {response.status_code}): {detail}",
                status_code=response.status_code,
            )

        raise SarvamError(
            "The translation service is rate-limiting right now (too many requests "
            "in a short time). Please wait a minute and try again — large documents "
            "are more likely to hit this on the free tier.",
            status_code=429,
        )


def _safe_detail(response: httpx.Response) -> str:
    """Pull a short human-readable reason from an error response, safely."""
    try:
        body = response.json()
        err = body.get("error", {})
        if isinstance(err, dict):
            return str(err.get("message") or err.get("code") or body)[:200]
        return str(err)[:200]
    except Exception:
        return response.text[:200] if response.text else "no detail"

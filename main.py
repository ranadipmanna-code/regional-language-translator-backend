"""
Regional Language AI Translator — Backend API (FastAPI).

Exposes a small, provider-independent HTTP API that the React frontend calls.
The Sarvam API key never leaves this backend; the browser only ever talks to
these endpoints.

Run locally:
    uvicorn main:app --reload

On Render (start command):
    uvicorn main:app --host 0.0.0.0 --port $PORT
"""

import base64
import os

# Load a local .env file during development. On Render the environment
# variables are provided by the platform, so this is a no-op there.
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from services.sarvam_service import SarvamClient, SarvamError
from services import translation_service
from services import document_service
from services import gemini_service
from utils import language_config as cfg
from config import glossary

_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

# --- Configuration from environment -----------------------------------------

SARVAM_API_KEY = os.environ.get("SARVAM_API_KEY", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite")

# Which translation engine to use. Defaults to Sarvam (Mayura). Set
# TRANSLATION_PROVIDER=gemini to use Gemini instead (needs GEMINI_API_KEY and,
# in practice, billing enabled on the Gemini project).
PROVIDER = os.environ.get("TRANSLATION_PROVIDER", "sarvam").strip().lower()

# Comma-separated list of allowed frontend origins, e.g.
# "https://your-app.vercel.app,http://localhost:5173". "*" allows all.
_origins_raw = os.environ.get("ALLOWED_ORIGINS", "*").strip()
ALLOWED_ORIGINS = ["*"] if _origins_raw == "*" else [
    o.strip() for o in _origins_raw.split(",") if o.strip()
]

app = FastAPI(
    title="Regional Language AI Translator",
    description="English → Indian regional languages, meaning- and tone-preserving.",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# --- Request / response models ----------------------------------------------

class TranslateRequest(BaseModel):
    text: str = Field(..., description="English text to translate.")
    target_languages: list[str] = Field(
        ...,
        description="One or more language keys, e.g. ['kannada', 'bengali'].",
    )
    style: str = Field(default=cfg.DEFAULT_STYLE, description="Translation style key.")
    speaker_gender: str = Field(default="Male", description="'Male' or 'Female'.")
    protect_terms: bool = Field(
        default=True,
        description="Keep glossary terms (tool names, tech terms) in English.",
    )


# --- Shared client -----------------------------------------------------------

def get_client() -> SarvamClient:
    try:
        return SarvamClient(SARVAM_API_KEY)
    except SarvamError as exc:
        # Key missing / misconfigured → 503 so the frontend can show a clear message.
        raise HTTPException(status_code=503, detail=exc.message)


def _get_gemini() -> gemini_service.GeminiClient:
    try:
        return gemini_service.GeminiClient(GEMINI_API_KEY, GEMINI_MODEL)
    except gemini_service.GeminiError as exc:
        raise HTTPException(status_code=503, detail=exc.message)


async def _translate_texts(texts: list[str], target_language_key: str, style: str,
                           protect_terms: bool = True) -> list[str]:
    """Translate a list of strings with the active provider, preserving order."""
    if PROVIDER == "gemini":
        client = _get_gemini()
        try:
            return await client.translate_texts(texts, target_language_key, style)
        except gemini_service.GeminiError as exc:
            raise HTTPException(status_code=exc.status_code or 502, detail=exc.message)
    client = get_client()
    try:
        return await translation_service.translate_segments(
            client, texts=texts, target_language_key=target_language_key,
            style_key=style, protect_terms=protect_terms,
        )
    except translation_service.TranslationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# --- Endpoints ---------------------------------------------------------------

@app.get("/")
def root():
    return {"service": "Regional Language AI Translator", "status": "ok"}


@app.get("/api/health")
def health():
    key_configured = bool(GEMINI_API_KEY) if PROVIDER == "gemini" else bool(SARVAM_API_KEY)
    return {
        "status": "ok",
        "provider": PROVIDER,
        "model": GEMINI_MODEL if PROVIDER == "gemini" else "mayura:v1",
        "api_key_configured": key_configured,
        "doc_service_version": document_service.SERVICE_VERSION,
    }


@app.get("/api/languages")
def languages():
    """Everything the frontend needs to build its selectors."""
    return {
        "languages": [
            {"key": key, **value}
            for key, value in cfg.SUPPORTED_LANGUAGES.items()
        ],
        "styles": [
            {"key": key, "label": v["label"], "description": v["description"]}
            for key, v in cfg.TRANSLATION_STYLES.items()
        ],
        "default_style": cfg.DEFAULT_STYLE,
    }


@app.post("/api/translate")
async def translate(request: TranslateRequest):
    if not request.text or not request.text.strip():
        raise HTTPException(status_code=400, detail="Please provide text to translate.")
    if not request.target_languages:
        raise HTTPException(status_code=400, detail="Select at least one target language.")

    results = []
    for key in request.target_languages:
        translated = (await _translate_texts(
            [request.text], key, request.style, request.protect_terms
        ))[0]
        language = cfg.get_language(key)
        results.append({
            "translated_text": translated,
            "source_language": "English",
            "target_language": language["english_name"],
            "target_language_key": key,
            "style": cfg.get_style(request.style)["label"],
            "characters": len(request.text),
            "chunks": 1,
        })

    return {"results": results}


@app.get("/api/glossary")
def get_glossary():
    """The terms currently protected from translation (for transparency/debugging)."""
    return {
        "keep_verbatim": glossary.KEEP_VERBATIM,
        "overrides": glossary.TERM_OVERRIDES,
    }


# --- Document mode -----------------------------------------------------------

class DocumentDownloadRequest(BaseModel):
    working_docx: str = Field(..., description="Base64 of the template DOCX.")
    filename: str = Field(default="document.docx")
    segments: list[dict] = Field(
        ..., description="Segments with 'index' and final 'translated' text."
    )


@app.post("/api/document/translate")
async def document_translate(
    file: UploadFile = File(...),
    target_language: str = Form(...),
    style: str = Form(default=cfg.DEFAULT_STYLE),
    protect_terms: bool = Form(default=True),
):
    """
    Upload a DOCX or PDF, translate every paragraph, and return editable
    segments plus the template DOCX (base64) to rebuild from later.
    """
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="The uploaded file is empty.")

    try:
        segments, working_docx, kind = document_service.parse_document(
            data, file.filename or ""
        )
    except document_service.DocumentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    originals = [s["original"] for s in segments]
    translations = await _translate_texts(
        originals, target_language, style, protect_terms
    )

    for seg, translated in zip(segments, translations):
        seg["translated"] = translated

    return {
        "filename": file.filename,
        "kind": kind,
        "segment_count": len(segments),
        "characters": sum(len(o) for o in originals),
        "segments": segments,
        "working_docx": base64.b64encode(working_docx).decode("ascii"),
    }


@app.post("/api/document/download")
def document_download(request: DocumentDownloadRequest):
    """Apply the (edited) translations onto the template DOCX and return it."""
    try:
        working = base64.b64decode(request.working_docx)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid document payload.")

    try:
        result = document_service.apply_translations(working, request.segments)
    except document_service.DocumentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    # PowerPoint in -> PowerPoint out; everything else -> DOCX.
    from services import pptx_service

    is_pptx = pptx_service.is_pptx(request.filename or "", result)
    ext = "pptx" if is_pptx else "docx"
    mime = (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation"
        if is_pptx
        else _DOCX_MIME
    )
    stem = (request.filename or "document").rsplit(".", 1)[0]
    out_name = f"{stem}-translated.{ext}"
    return StreamingResponse(
        iter([result]),
        media_type=mime,
        headers={"Content-Disposition": f'attachment; filename="{out_name}"'},
    )

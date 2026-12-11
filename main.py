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
from utils import language_config as cfg
from config import glossary

_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

# --- Configuration from environment -----------------------------------------

SARVAM_API_KEY = os.environ.get("SARVAM_API_KEY", "")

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


# --- Endpoints ---------------------------------------------------------------

@app.get("/")
def root():
    return {"service": "Regional Language AI Translator", "status": "ok"}


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "api_key_configured": bool(SARVAM_API_KEY),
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

    client = get_client()

    try:
        results = await translation_service.translate_many(
            client,
            text=request.text,
            target_language_keys=request.target_languages,
            style_key=request.style,
            speaker_gender=request.speaker_gender,
            protect_terms=request.protect_terms,
        )
    except translation_service.TranslationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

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

    client = get_client()
    originals = [s["original"] for s in segments]
    try:
        translations = await translation_service.translate_segments(
            client,
            texts=originals,
            target_language_key=target_language,
            style_key=style,
            protect_terms=protect_terms,
        )
    except translation_service.TranslationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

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

    stem = (request.filename or "document").rsplit(".", 1)[0]
    out_name = f"{stem}-translated.docx"
    return StreamingResponse(
        iter([result]),
        media_type=_DOCX_MIME,
        headers={"Content-Disposition": f'attachment; filename="{out_name}"'},
    )

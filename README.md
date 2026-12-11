# Regional Language AI Translator — Backend

FastAPI backend that translates English into Indian regional languages
(Kannada and Bengali to start) using the **Sarvam AI** translation engine.
The Sarvam API key lives only here — the frontend never sees it.

## What it does

- Accepts English text + one or more target languages + a style
- Splits long text into sentence-aware chunks (Mayura caps requests at 1,000 chars)
- Translates each chunk and reassembles the original paragraph structure
- Returns the translated text with metadata (characters, chunk count)

## Project structure

```
backend/
├── main.py                     # FastAPI app + endpoints
├── requirements.txt
├── render.yaml                 # optional Render blueprint
├── .env.example
├── services/
│   ├── sarvam_service.py       # the only file that talks to Sarvam
│   └── translation_service.py  # protect -> chunk -> translate -> reassemble -> restore
├── utils/
│   ├── language_config.py      # languages, styles, limits (edit to add more)
│   ├── text_chunker.py         # sentence-aware chunking
│   └── term_protection.py      # shields glossary terms during translation
└── config/
    └── glossary.py             # YOUR term list — edit to manage course vocabulary
```

## Keeping course terminology clean (the glossary)

Mayura has no "keep this in English" setting, so the backend does it:
before each chunk is sent, every term in `config/glossary.py` is swapped for a
placeholder, and after translation the placeholder is swapped back. This keeps
tool names (ChatGPT, Excel, Copilot…) and technical terms in English and
consistent, instead of being transliterated differently each time.

- Edit `config/glossary.py` to add/remove terms (`KEEP_VERBATIM`) or force a
  fixed per-language rendering (`TERM_OVERRIDES`).
- Protection is **on by default**; the frontend can turn it off per request, or
  send `"protect_terms": false` to `/api/translate`.
- `GET /api/glossary` returns the current term list.
- It's a heuristic — confirm on real content during your pilot. If raw
  placeholders ever leak into output, change `PLACEHOLDER` in `glossary.py`.

## API

| Method | Path             | Purpose                                  |
|--------|------------------|------------------------------------------|
| GET    | `/api/health`    | Health check + whether the key is set    |
| GET    | `/api/languages` | Supported languages and styles           |
| GET    | `/api/glossary`  | Terms currently protected from translation |
| POST   | `/api/translate` | Translate text                           |

**POST `/api/translate`**

```json
{
  "text": "Education can transform lives.",
  "target_languages": ["kannada", "bengali"],
  "style": "educational",
  "speaker_gender": "Male",
  "protect_terms": true
}
```

Returns:

```json
{
  "results": [
    {
      "translated_text": "...",
      "source_language": "English",
      "target_language": "Kannada",
      "target_language_key": "kannada",
      "style": "Educational",
      "characters": 30,
      "chunks": 1
    }
  ]
}
```

## Run locally

```bash
cd backend
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env          # then put your real SARVAM_API_KEY in .env
uvicorn main:app --reload
```

Open http://127.0.0.1:8000/docs for interactive API docs.

## Deploy on Render

1. Push this folder to a GitHub repo (`regional-language-translator-backend`).
2. On Render: **New + → Web Service**, connect the repo.
3. Settings:
   - **Build command:** `pip install -r requirements.txt`
   - **Start command:** `uvicorn main:app --host 0.0.0.0 --port $PORT`
4. **Environment → Add Environment Variable:**
   - `SARVAM_API_KEY` = your real key
   - `ALLOWED_ORIGINS` = your Vercel URL (e.g. `https://your-app.vercel.app`)
5. Deploy. Your backend URL will look like
   `https://regional-language-translator-backend.onrender.com`.

> Free Render services sleep after ~15 minutes idle and take ~1 minute to wake.

## Adding more languages later

Edit `utils/language_config.py` → add an entry to `SUPPORTED_LANGUAGES`
(e.g. Hindi `hi-IN`, Tamil `ta-IN`). Nothing else needs to change.
To translate text longer than 1,000 chars per chunk, switch the model to
`sarvam-translate:v1` and raise `MAX_CHARS_PER_REQUEST` to 2000.

"""
Language and engine configuration for the Regional Language AI Translator.

Everything the backend knows about *which* languages and *which* styles are
supported lives here, so adding a new language or a new engine later means
editing this one file — not the translation logic.
"""

# Source language is always English for this platform (Phase 1).
SOURCE_LANGUAGE_CODE = "en-IN"

# Target languages exposed by the API.
# `code` is the Sarvam BCP-47 style code sent to the translation engine.
# Add Hindi/Tamil/Telugu/Odia etc. here later — no other file needs changing.
SUPPORTED_LANGUAGES = {
    "kannada": {
        "code": "kn-IN",
        "label": "ಕನ್ನಡ",
        "english_name": "Kannada",
    },
    "bengali": {
        "code": "bn-IN",
        "label": "বাংলা",
        "english_name": "Bengali",
    },
}

# Translation "styles" the user picks in the UI, mapped to the engine's
# actual parameters. Mayura supports: formal, modern-colloquial,
# classic-colloquial, code-mixed. We keep the user-facing names friendly
# and translate them to engine settings here.
TRANSLATION_STYLES = {
    "educational": {
        "label": "Educational",
        "description": "Clear, instructional tone for learning content.",
        "model": "mayura:v1",
        "mode": "formal",
    },
    "professional": {
        "label": "Professional",
        "description": "Polished tone for business and formal communication.",
        "model": "mayura:v1",
        "mode": "formal",
    },
    "conversational": {
        "label": "Conversational",
        "description": "Natural, everyday spoken style.",
        "model": "mayura:v1",
        "mode": "modern-colloquial",
    },
    "storytelling": {
        "label": "Storytelling",
        "description": "Expressive, narrative style that preserves emotion.",
        "model": "mayura:v1",
        "mode": "classic-colloquial",
    },
}

DEFAULT_STYLE = "educational"

# Mayura caps input at 1,000 characters per request. We chunk below that with
# headroom so sentence boundaries and the join spaces never push us over.
# Switch to "sarvam-translate:v1" (2,000 char cap, 22 languages, formal only)
# by raising this and changing the model in TRANSLATION_STYLES.
MAX_CHARS_PER_REQUEST = 900


def is_supported_language(language_key: str) -> bool:
    return language_key in SUPPORTED_LANGUAGES


def get_language(language_key: str) -> dict:
    return SUPPORTED_LANGUAGES[language_key]


def get_style(style_key: str) -> dict:
    return TRANSLATION_STYLES.get(style_key, TRANSLATION_STYLES[DEFAULT_STYLE])

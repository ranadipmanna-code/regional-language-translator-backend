"""
Glossary / term-protection configuration.

The plain-text (Mayura) translation API has no "keep this in English" setting,
so we handle it ourselves: before a chunk is sent to Sarvam, every term listed
here is swapped for a neutral placeholder; after translation, the placeholder is
swapped back. This keeps product names and technical vocabulary consistent and
in English (Latin script) instead of being transliterated differently each time.

Edit THIS file to manage your course terminology — nothing else needs to change.

Two kinds of entries:

1. KEEP_VERBATIM  — the term must appear in English in the output (e.g.
   "ChatGPT", "Excel", "prompt engineering", "AI", "text"). Matching in the
   source is case-insensitive and covers simple plurals ("Image" also catches
   "images"). The word is restored exactly as it appeared in the source, so a
   lowercase "text" stays lowercase and "images" stays plural.

2. TERM_OVERRIDES — the term must be replaced by a specific rendering you choose,
   per language. Use this when you DO want a local-script word but want it to be
   the same every time. Keys are language keys from language_config.py.
"""

# Terms kept verbatim (English / Latin script) in every language.
# Order does not matter — the code always matches the longest term first, so
# "Microsoft Copilot" wins over "Copilot".
KEEP_VERBATIM = [
    # Common keywords — kept in English everywhere. Plurals are handled
    # automatically (Image also covers "images", Video covers "videos"),
    # and the word is restored exactly as written, so lowercase "text" in a
    # sentence stays lowercase. This is the list you'll grow over time.
    "AI",
    "Artificial Intelligence",
    "Text",
    "Image",
    "Video",
    # Tools, products & model names
    "ChatGPT",
    "GPT-4",
    "GPT",
    "Microsoft Copilot",
    "Copilot",
    "Gemini",
    "Google Workspace",
    "Microsoft Word",
    "Word",
    "Excel",
    "Power BI",
    "Outlook",
    "Docs",
    "Sheets",
    "Slides",
    # Technical vocabulary
    "Generative AI",
    "GenAI",
    "Machine Learning",
    "Training Data",
    "Tokens",
    "prompt engineering",
    "VLOOKUP",
    "pivot table",
    "dashboard",
    "slicer",
]

# ============================================================================
# PHRASE GLOSSARY / TRANSLATION MEMORY
# ============================================================================
# Pin the EXACT translation for a word or phrase, per language. Whenever the
# phrase appears in a source document, the engine is bypassed and your pinned
# translation is used verbatim — so recurring terms and labels come out the same,
# correct way every time, in every document.
#
# This is the lever for "translate X exactly as Y". It works for multi-word
# phrases too (matching is case-insensitive and handles simple plurals), and the
# phrase keeps its position/formatting in the sentence.
#
# HOW TO ADD AN ENTRY
#   "English phrase": {"<language key>": "<exact translation>", ...}
# Language keys come from utils/language_config.py — currently "bengali" and
# "kannada". Add a key only when you have the exact translation you want; a
# language you leave out just falls back to the engine's translation.
#
# Grow this list as you review documents: each time the engine renders a term in
# a way you want fixed, pin it here once and every future document uses it.
TERM_OVERRIDES: dict[str, dict[str, str]] = {
    # Provided exact translation:
    "Definition and Overview": {"bengali": "সংজ্ঞা ও সারসংক্ষেপ"},

    # --- Add your recurring terms/labels below, e.g.: -----------------------
    # "Content Delivery":     {"bengali": "...", "kannada": "..."},
    # "Example":              {"bengali": "...", "kannada": "..."},
    # "Activity":             {"bengali": "...", "kannada": "..."},
    # "Discussion":           {"bengali": "...", "kannada": "..."},
    # "spreadsheet":          {"kannada": "ಸ್ಪ್ರೆಡ್‌ಶೀಟ್", "bengali": "স্প্রেডশিট"},
}

# Placeholder format used while a term is "in flight". {i} is the term index.
# Short and symbol-wrapped so the translation engine leaves it alone. Restoration
# is tolerant of extra spaces and native-script digits, so minor engine changes
# to this token are still recovered. If you ever see raw placeholders leaking
# into output during the pilot, change this delimiter and re-test.
PLACEHOLDER = "#{i}#"

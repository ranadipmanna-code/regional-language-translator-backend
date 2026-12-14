"""
Term protection: keep glossary terms stable across translation.

How it works
------------
protect(text)
    Replaces every glossary term in `text` with a short placeholder (e.g. "#0#")
    and returns the protected text plus a mapping {placeholder -> canonical term}.
    The placeholder travels through the translation engine *inside the sentence*,
    so the engine still places it correctly in the target word order.

restore(text, mapping, language_key)
    Swaps each placeholder back for its final value — the canonical English term,
    or a per-language override from the glossary. Restoration is tolerant: the
    engine may add spaces around the placeholder or convert its digits to native
    numerals (Kannada/Bengali), and these are still matched.

This is a heuristic. Validate placeholder survival on real content during the
pilot; if raw placeholders ever leak into output, change PLACEHOLDER in
config/glossary.py and re-test.
"""

import re

from config import glossary as g

# Native digit ranges so restoration survives numerals_format="native".
_KANNADA_ZERO = 0x0CE6  # ೦
_BENGALI_ZERO = 0x09E6  # ০


def _ordered_terms() -> list[str]:
    """All glossary terms, de-duplicated case-insensitively, longest first."""
    terms = list(g.KEEP_VERBATIM) + list(g.TERM_OVERRIDES.keys())
    seen: dict[str, str] = {}
    for term in terms:
        key = term.lower()
        if key not in seen:
            seen[key] = term  # keep the canonical spelling
    return sorted(seen.values(), key=len, reverse=True)


def protect(text: str) -> tuple[str, dict[str, dict]]:
    """
    Replace glossary terms with placeholders. Returns (text, mapping).

    mapping maps each placeholder to {"term": <canonical>, "surface": <as-matched>}.
    The surface is what actually appeared in the source (its case and plural), so
    restoration can put the word back exactly as the user wrote it.
    """
    mapping: dict[str, dict] = {}
    counter = 0

    for term in _ordered_terms():
        # \b word boundaries avoid matching inside other words (e.g. "Word" in
        # "password"). A trailing "s?" catches simple plurals ("images",
        # "videos"). re.escape handles terms with spaces/punctuation.
        pattern = re.compile(r"\b" + re.escape(term) + r"s?\b", re.IGNORECASE)

        def _replace(match, term=term):
            nonlocal counter
            placeholder = g.PLACEHOLDER.format(i=counter)
            mapping[placeholder] = {"term": term, "surface": match.group(0)}
            counter += 1
            return placeholder

        text = pattern.sub(_replace, text)

    return text, mapping


def _target_value(info: dict, language_key: str) -> str:
    """
    Final output form for a protected term:
      - a per-language override if one is configured, otherwise
      - the exact surface form that appeared in the source (preserves case/plural).
    """
    term = info["term"]
    override = g.TERM_OVERRIDES.get(term) or g.TERM_OVERRIDES.get(term.lower())
    if override and language_key in override:
        return override[language_key]
    return info["surface"]


def _digit_class(d: str) -> str:
    """Character class matching ASCII digit `d` plus its Kannada/Bengali forms."""
    n = int(d)
    kn = chr(_KANNADA_ZERO + n)
    bn = chr(_BENGALI_ZERO + n)
    return f"[{re.escape(d)}{kn}{bn}]"


def _tolerant_pattern(placeholder: str) -> re.Pattern:
    """
    Build a regex that matches a placeholder even if the engine inserted spaces
    or converted its digits to native numerals. e.g. "#0#" also matches
    "# ೦ #".
    """
    m = re.match(r"^(\D*)(\d+)(\D*)$", placeholder)
    if not m:
        return re.compile(re.escape(placeholder))
    pre, num, post = m.groups()
    num_pattern = r"\s*".join(_digit_class(d) for d in num)
    # Any digit (ASCII or native) — used to stop "#1" matching inside "#12".
    any_digit = r"[0-9೦-೯০-৯]"
    # The closing delimiter is OPTIONAL: the engine sometimes drops it (turning
    # "#0#" into "#0"). When it's absent we require the next character not to be
    # a digit, so a shorter index can't match inside a longer one.
    if post:
        tail = r"(?:\s*" + re.escape(post) + r"|(?!" + any_digit + r"))"
    else:
        tail = r"(?!" + any_digit + r")"
    return re.compile(re.escape(pre) + r"\s*" + num_pattern + tail)


def _index_of(placeholder: str) -> int:
    m = re.search(r"\d+", placeholder)
    return int(m.group(0)) if m else 0


def restore(text: str, mapping: dict[str, dict], language_key: str) -> str:
    """Replace placeholders with their final term values."""
    # Restore higher indices first so "#12" is handled before "#1".
    for placeholder in sorted(mapping, key=_index_of, reverse=True):
        value = _target_value(mapping[placeholder], language_key)
        pattern = _tolerant_pattern(placeholder)
        text = pattern.sub(lambda _m, value=value: value, text)
    return text


def count_unresolved(text: str) -> int:
    """How many raw placeholders remain (for logging / pilot diagnostics)."""
    # Matches the symbol-wrapped-number shape of the default placeholder.
    return len(re.findall(r"#\s*[\d೦-೯০-৯]+\s*#", text))

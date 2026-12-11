"""
Sentence-aware text chunking.

Mayura accepts at most ~1,000 characters per request, so long paragraphs,
storyboards and voiceover scripts must be split before translation and
reassembled afterwards — without losing paragraph structure.

A chunk boundary is only ever placed at the end of a sentence — never in the
middle of one. A sentence is considered complete only at a terminal mark
(full stop, question mark, exclamation mark, or the Indic danda । ॥). A soft
line break inside a sentence (e.g. from a wrapped paste) is treated as part of
that sentence, not as a boundary; only a blank line counts as a paragraph break.

Strategy:
  1. Split the input into paragraphs on blank lines only, keeping those blank
     lines so paragraph structure survives.
  2. Chunk each paragraph on sentence boundaries, keeping every chunk under
     the character limit. A single over-long sentence is hard-split on word
     boundaries as a last resort.
  3. Produce a `template` describing how to stitch the translated pieces back
     into the original shape.
"""

import re

# Split on sentence-ending punctuation followed by whitespace.
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?।॥])\s+")
# Treat only a BLANK LINE (two line breaks, possibly with spaces) as a paragraph
# break — a single/soft newline stays inside the sentence so it is not a cut.
_PARAGRAPH_SPLIT = re.compile(r"(\n[ \t]*\n\s*)")


def _word_split(sentence: str, limit: int) -> list[str]:
    """Hard-split a sentence that is itself longer than `limit`, on spaces."""
    words = sentence.split(" ")
    chunks: list[str] = []
    current = ""
    for word in words:
        # A single word longer than the limit: slice it hard.
        if len(word) > limit:
            if current:
                chunks.append(current.strip())
                current = ""
            for i in range(0, len(word), limit):
                chunks.append(word[i : i + limit])
            continue
        if len(current) + len(word) + 1 <= limit:
            current = f"{current} {word}".strip()
        else:
            if current:
                chunks.append(current.strip())
            current = word
    if current:
        chunks.append(current.strip())
    return chunks


def _sentence_chunks(paragraph: str, limit: int) -> list[str]:
    """Split one paragraph into chunks of <= limit characters."""
    # Flatten soft line breaks (and any run of whitespace) to a single space so
    # the translation engine never sees a newline mid-sentence and break on it.
    # Paragraph breaks are already handled one level up (blank lines), so this
    # only collapses within-paragraph whitespace.
    paragraph = re.sub(r"\s+", " ", paragraph).strip()
    if not paragraph:
        return []
    if len(paragraph) <= limit:
        return [paragraph]

    sentences = _SENTENCE_SPLIT.split(paragraph)
    chunks: list[str] = []
    current = ""
    for sentence in sentences:
        sentence = sentence.strip()
        if not sentence:
            continue
        if len(sentence) > limit:
            if current:
                chunks.append(current.strip())
                current = ""
            chunks.extend(_word_split(sentence, limit))
            continue
        if len(current) + len(sentence) + 1 <= limit:
            current = f"{current} {sentence}".strip()
        else:
            if current:
                chunks.append(current.strip())
            current = sentence
    if current:
        chunks.append(current.strip())
    return chunks


def plan_chunks(text: str, limit: int):
    """
    Break `text` into translatable pieces while remembering how to rebuild it.

    Returns:
        template: list of items. A str item is a literal passthrough
                  (the newline runs between paragraphs). A list-of-ints item
                  holds indices into `pieces` whose translations are joined
                  with a single space to rebuild one paragraph.
        pieces:   the list of text strings to send to the translation engine.
    """
    parts = _PARAGRAPH_SPLIT.split(text)
    template: list = []
    pieces: list[str] = []

    for part in parts:
        if part == "":
            continue
        if _PARAGRAPH_SPLIT.fullmatch(part):
            # A run of newlines — preserve it verbatim.
            template.append(part)
        else:
            indices: list[int] = []
            for chunk in _sentence_chunks(part, limit):
                indices.append(len(pieces))
                pieces.append(chunk)
            template.append(indices)

    return template, pieces


def reassemble(template, translated_pieces: list[str]) -> str:
    """Rebuild the full translated text from the template and translated pieces."""
    out: list[str] = []
    for item in template:
        if isinstance(item, str):
            out.append(item)
        else:
            out.append(" ".join(translated_pieces[i] for i in item))
    return "".join(out)

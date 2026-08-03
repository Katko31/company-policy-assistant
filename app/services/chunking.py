"""Splitting document text into retrievable chunks.

Chunk size is the central trade-off of a RAG system. Too large and a chunk
contains several unrelated rules, so the retrieved context is mostly noise and
the citation points at a page rather than a statement. Too small and a rule gets
separated from the condition that qualifies it -- "220 EUR per night" in one
chunk, "in Paris and London" in another -- which produces answers that are
confidently wrong.

The strategy here is paragraph-first with sentence-level fallback: policy
documents are written as short, self-contained clauses, so paragraph boundaries
usually are the semantic boundaries. Overlap carries a tail of the previous
chunk into the next, so a rule split across a boundary still appears whole in
one of them.
"""

import re
from dataclasses import dataclass

# Blank line, optionally with surrounding whitespace.
_PARAGRAPH_SPLIT = re.compile(r"\n\s*\n")
# Sentence end followed by whitespace. Deliberately simple: it over-splits on
# abbreviations, which costs a little context, whereas a heavier NLP dependency
# would not change retrieval quality enough to justify itself here.
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
_WHITESPACE = re.compile(r"[ \t]+")
_EXCESS_NEWLINES = re.compile(r"\n{3,}")

DEFAULT_CHUNK_SIZE = 900
DEFAULT_CHUNK_OVERLAP = 150


@dataclass(frozen=True, slots=True)
class TextChunk:
    """A chunk of text together with where it came from."""

    text: str
    index: int
    page: int | None = None


def normalise_whitespace(text: str) -> str:
    """Collapse noisy whitespace while preserving paragraph structure.

    PDF extraction in particular produces ragged spacing. Paragraph breaks are
    kept because chunking relies on them as boundaries.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _WHITESPACE.sub(" ", text)
    # Strip trailing spaces left on individual lines.
    text = "\n".join(line.strip() for line in text.split("\n"))
    text = _EXCESS_NEWLINES.sub("\n\n", text)
    return text.strip()


def chunk_text(
    text: str,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overlap: int = DEFAULT_CHUNK_OVERLAP,
    page: int | None = None,
    start_index: int = 0,
) -> list[TextChunk]:
    """Split text into overlapping chunks.

    Args:
        text: Text to split; whitespace is normalised first.
        chunk_size: Target maximum size in characters.
        overlap: Characters of the previous chunk repeated at the start of the
            next one, so a statement spanning a boundary survives intact.
        page: Page number to attach, when the source has pages.
        start_index: First chunk index, so a multi-page document can number its
            chunks continuously.

    Returns:
        Chunks in document order. Empty input yields an empty list rather than
        one empty chunk: an empty chunk has no meaning and would still consume
        an embedding call and a database row.
    """
    if overlap >= chunk_size:
        raise ValueError("overlap must be smaller than chunk_size")

    text = normalise_whitespace(text)
    if not text:
        return []

    pieces = _split_into_units(text, chunk_size)

    chunks: list[TextChunk] = []
    current = ""

    for piece in pieces:
        candidate = f"{current}\n\n{piece}" if current else piece

        if len(candidate) <= chunk_size:
            current = candidate
            continue

        if current:
            chunks.append(TextChunk(current, start_index + len(chunks), page))
            tail = _overlap_tail(current, overlap)
            current = f"{tail}\n\n{piece}" if tail else piece
        else:
            current = piece

    if current:
        chunks.append(TextChunk(current, start_index + len(chunks), page))

    return chunks


def _split_into_units(text: str, chunk_size: int) -> list[str]:
    """Break text into the smallest units that chunks are assembled from.

    Paragraphs first; any paragraph that is itself too large is broken into
    sentences, and a sentence longer than a whole chunk is cut by length as a
    last resort. Without that final fallback a single unbroken block -- a table
    dumped from a PDF, say -- would produce one oversized chunk.
    """
    units: list[str] = []

    for paragraph in _PARAGRAPH_SPLIT.split(text):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        if len(paragraph) <= chunk_size:
            units.append(paragraph)
            continue

        for sentence in _SENTENCE_SPLIT.split(paragraph):
            sentence = sentence.strip()
            if not sentence:
                continue
            if len(sentence) <= chunk_size:
                units.append(sentence)
            else:
                units.extend(
                    sentence[offset : offset + chunk_size]
                    for offset in range(0, len(sentence), chunk_size)
                )

    return units


def _overlap_tail(text: str, overlap: int) -> str:
    """Take the trailing portion of a chunk to prepend to the next one.

    Cut at a word boundary where possible: a tail starting mid-word adds a
    meaningless token to the next chunk's embedding.
    """
    if overlap <= 0 or not text:
        return ""

    tail = text[-overlap:]
    space = tail.find(" ")
    if space != -1:
        tail = tail[space + 1 :]
    return tail.strip()

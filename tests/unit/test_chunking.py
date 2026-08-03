"""Tests for text chunking."""

from app.services.chunking import chunk_text, normalise_whitespace


def test_empty_input_produces_no_chunks() -> None:
    """Whitespace-only input yields nothing.

    An empty chunk would still cost an embedding call and a database row while
    matching nothing meaningful.
    """
    assert chunk_text("") == []
    assert chunk_text("   \n\n\t  ") == []


def test_short_text_stays_in_one_chunk() -> None:
    """Text below the limit must not be split."""
    chunks = chunk_text("Hotel limit is 220 EUR per night.", chunk_size=200)

    assert len(chunks) == 1
    assert chunks[0].text == "Hotel limit is 220 EUR per night."
    assert chunks[0].index == 0


def test_long_text_is_split_and_indexed_in_order() -> None:
    """Chunks are numbered sequentially in document order."""
    text = "\n\n".join(f"Paragraph number {i} with some policy text." for i in range(12))

    chunks = chunk_text(text, chunk_size=120, overlap=20)

    assert len(chunks) > 1
    assert [chunk.index for chunk in chunks] == list(range(len(chunks)))


def test_chunks_overlap_so_split_statements_survive() -> None:
    """The tail of one chunk reappears at the start of the next.

    This is what stops a rule being severed from its qualifying condition: a
    sentence spanning a boundary still appears whole in one of the chunks.
    """
    text = "\n\n".join(f"Sentence {i} about travel policy rules." for i in range(10))

    chunks = chunk_text(text, chunk_size=120, overlap=40)

    assert len(chunks) >= 2
    # The opening of a later chunk must appear somewhere in the previous one.
    first_words = " ".join(chunks[1].text.split()[:3])
    assert first_words in chunks[0].text


def test_oversized_paragraph_is_broken_up() -> None:
    """A single unbroken block must not produce an oversized chunk.

    Tables extracted from PDFs arrive as one long line; without a length-based
    fallback the chunk would exceed the limit and could overflow the model's
    context.
    """
    text = "word " * 500

    chunks = chunk_text(text, chunk_size=200, overlap=20)

    assert len(chunks) > 1
    assert all(len(chunk.text) <= 260 for chunk in chunks)


def test_page_number_is_attached() -> None:
    """Page provenance is carried through, so citations can reference it."""
    chunks = chunk_text("Some policy text.", page=7)

    assert chunks[0].page == 7


def test_start_index_continues_numbering() -> None:
    """A multi-page document numbers its chunks continuously."""
    chunks = chunk_text("Some policy text.", start_index=5)

    assert chunks[0].index == 5


def test_overlap_must_be_smaller_than_chunk_size() -> None:
    """An overlap at least as large as the chunk would never terminate."""
    try:
        chunk_text("text", chunk_size=100, overlap=100)
    except ValueError:
        return
    raise AssertionError("expected ValueError")


def test_normalise_whitespace_keeps_paragraphs() -> None:
    """Ragged spacing is cleaned up, paragraph breaks are preserved.

    Chunking relies on blank lines as boundaries, so collapsing them would
    destroy the structure it depends on.
    """
    messy = "Hotel   limit  \r\n\r\n\r\n\r\n   is 220 EUR   \n  per night  "

    result = normalise_whitespace(messy)

    assert result == "Hotel limit\n\nis 220 EUR\nper night"

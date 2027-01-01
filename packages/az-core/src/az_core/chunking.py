"""One document cut into pieces, the same way at every door (1.10.0, 2026-12-31).

A backend writes a document into its knowledge base through several doors: a
file sync, an upload, a queued upload, a quarantine release. Each had its own
loop or its own choice of splitter, so one document was stored differently by
which door it came in, and the uploads' blind windows could leave a table in one
piece and the heading that names it in another. These three functions are the
one place a document is cut:

chunk_plain: a fixed window of characters with an overlap. The fallback for text
with no '## ' sections, and the cut inside a section too long for one piece.

chunk_dated_markdown: for a log. A piece never straddles two '## ' entries, an
oversized entry is cut with its heading in front of every piece (each carries
its own date and title), and the date parsed from the heading comes back beside
the text, for a backend that weighs recency by it.

chunk_markdown_sections: the same cut for any document, dates ignored. Blind
windows dilute a single fact below the bar that enters it in a search; a dense
piece about one thing clears it.

It imports nothing from a host.
"""
import re

# Bump when a cut changes: a backend that skips unchanged files puts this in the
# fingerprint it skips by, so a bump re-ingests every file once instead of leaving
# the old pieces in place.
CHUNKER_VERSION = "3"

CHUNK_SIZE = 1000
CHUNK_OVERLAP = 200


def _without_nul(text: str) -> str:
    """The text with every NUL character (0x00) taken out (2026-12-01). The
    vector store is Postgres, whose text type cannot hold one, and a NUL
    carries nothing a reader sees: a file whose decode kept one would
    otherwise fail its whole write. Taken out HERE, before a chunk exists,
    because a chunk's id is a hash of its text: stripped later, the stored
    text would differ from the text its id names, and every re-sync would
    rewrite the row. The store refuses a NUL that reaches it anyway."""
    return text.replace("\x00", "") if "\x00" in text else text


def chunk_plain(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    text = _without_nul(text)
    chunks, start = [], 0
    while start < len(text):
        chunks.append(text[start:start + size])
        start += size - overlap
    return chunks


_H2 = re.compile(r"^## ", re.MULTILINE)
_DATE_IN_HEADING = re.compile(r"^##\s+(\d{4}-\d{2}-\d{2})")


def chunk_dated_markdown(text: str) -> list[dict]:
    """Split on '## ' sections into [{'text', 'entry_date'}] chunks.
    entry_date is 'YYYY-MM-DD' when the section heading starts with a date
    (the session log's '## 2026-01-15 - ...' convention), else None.
    Falls back to plain chunking when the text has no '## ' sections."""
    text = _without_nul(text)
    starts = [m.start() for m in _H2.finditer(text)]
    if not starts:
        return [{"text": c, "entry_date": None} for c in chunk_plain(text)]
    out: list[dict] = []
    pre = text[:starts[0]].strip()
    if pre:
        out += [{"text": c, "entry_date": None} for c in chunk_plain(pre)]
    for s, e in zip(starts, starts[1:] + [len(text)]):
        section = text[s:e].strip()
        if not section:
            continue
        m = _DATE_IN_HEADING.match(section)
        entry_date = m.group(1) if m else None
        if len(section) <= CHUNK_SIZE + CHUNK_OVERLAP:
            out.append({"text": section, "entry_date": entry_date})
            continue
        heading, _, body = section.partition("\n")
        for piece in chunk_plain(body):
            out.append({"text": f"{heading}\n{piece}", "entry_date": entry_date})
    return out


def chunk_markdown_sections(text: str) -> list[str]:
    """Section-aware chunking for general markdown: one chunk per '## '
    section (heading kept with its body, oversized sections sub-chunked with
    the heading re-carried), preamble before the first '## ' on its own,
    plain-chunk fallback for text with no sections. Same algorithm as the
    history mode - the dated variant IS the section splitter, general
    ingestion just doesn't stamp dates (a general doc must not silently pick
    up recency decay from a dated heading)."""
    return [p["text"] for p in chunk_dated_markdown(text)]

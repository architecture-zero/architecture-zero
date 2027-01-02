"""One document cut into pieces, the same way at every door (1.10.0, 2026-12-31).

A backend writes a document into its knowledge base through several doors: a
file sync, an upload, a queued upload, a quarantine release. Each had its own
loop or its own choice of splitter, so one document was stored differently by
which door it came in, and the uploads' blind windows could leave a table in one
piece and the heading that names it in another. These three functions are the
one place a document is cut:

chunk_plain: a fixed window of characters with an overlap, blind to what it cuts.

chunk_dated_markdown: for a log. A piece never straddles two '## ' entries, an
oversized entry is cut with its heading in front of every piece (each carries
its own date and title), and the date parsed from the heading comes back beside
the text, for a backend that weighs recency by it.

chunk_markdown_sections: the same cut for any document, dates ignored. Blind
windows dilute a single fact below the bar that enters it in a search; a dense
piece about one thing clears it.

Inside a section too long for one piece (1.11.0, 2027-01-01) the cut goes, in
this order, at a deeper heading, then at the end of a table's row, then at the
character count with an overlap. What a piece would lose by the cut is put in
front of it: the headings above it, a table's header row, and the first cell of
a row that is itself longer than a piece. Before this a long table was cut in
the middle of a row, and every piece after the first was values with no column
names.

It imports nothing from a host.
"""
import re
from bisect import bisect_right

# Bump when a cut changes: a backend that skips unchanged files puts this in the
# fingerprint it skips by, so a bump re-ingests every file once instead of leaving
# the old pieces in place.
CHUNKER_VERSION = "4"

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
# A table: a header row, the rule under it, then its rows. Each part is one
# character class up to a line's end, so a hostile line cannot make it backtrack;
# that the rule holds a dash is checked after the match.
_TABLE = re.compile(r"^(\|[^\n]*\n)(\|[ \t\r:|-]*\n)((?:\|[^\n]*(?:\n|\Z))+)", re.MULTILINE)
# What may be carried in front of a piece, so a heading or a header row as long
# as a page is not repeated on every piece.
_CARRY_MAX = CHUNK_SIZE // 2


class _Tables:
    """Where the tables of a text lie, looked up by position."""

    def __init__(self, text: str):
        self.starts: list[int] = []
        self.headers: list[str] = []
        self.rows: list[list[int]] = []   # each row's start, then the table's end
        for m in _TABLE.finditer(text):
            if "-" not in m.group(2):
                continue
            marks = [m.start(3)]
            for line in m.group(3).splitlines(keepends=True):
                marks.append(marks[-1] + len(line))
            self.starts.append(m.start())
            self.headers.append(m.group(1) + m.group(2))
            self.rows.append(marks)

    def around(self, pos: int) -> int | None:
        """The table with pos strictly inside it."""
        i = bisect_right(self.starts, pos) - 1
        return i if i >= 0 and self.starts[i] < pos < self.rows[i][-1] else None


def _table_head(text: str, tables: _Tables, pos: int) -> str:
    """What a piece that opens at pos has lost: the table's header when pos is
    among its rows, and the row's first cell when pos is inside a row."""
    i = tables.around(pos)
    if i is None or pos < tables.rows[i][0]:
        return ""
    header, rows = tables.headers[i], tables.rows[i]
    row = rows[bisect_right(rows, pos) - 1]
    cell = f"|{text[row:pos].split('|', 2)[1]}| " if row < pos else ""
    return next((h for h in (header + cell, header) if len(h) <= _CARRY_MAX), "")


def _cut_body(text: str, carry: str = "") -> list[str]:
    """Windows of CHUNK_SIZE that overlap by CHUNK_OVERLAP, except in a table: a
    window ends at a row's end, and the next opens on the next row with the
    table's header in front. Only a row too long for one piece is cut inside,
    and its later pieces open with its first cell too. `carry` goes in front of
    every piece. No last piece that only repeats the end of the one before."""
    tables, pieces, pos = _Tables(text), [], 0
    while pos < len(text):
        head = _table_head(text, tables, pos)
        end = pos + CHUNK_SIZE - len(head)
        if end >= len(text):
            pieces.append(carry + head + text[pos:])
            break
        after = end - CHUNK_OVERLAP
        i = tables.around(end)
        if i is not None:
            start, rows = tables.starts[i], tables.rows[i]
            row = rows[bisect_right(rows, end) - 1] if end >= rows[0] else start
            if row > max(pos, rows[0]):
                end = after = row             # the last whole row that fits
            elif start > pos:
                end, after = start, start - CHUNK_OVERLAP   # no whole row does
        if after < end:
            i = tables.around(after)
            if i is not None and end >= tables.rows[i][-1]:
                # The overlap would open inside a table this piece holds whole.
                after = next(r for r in tables.rows[i] if r >= after)
        pieces.append(carry + head + text[pos:end])
        pos = after if after > pos else end
    return pieces


def _cut_section(text: str, level: int = 2, carry: str = "") -> list[str]:
    """A section too long for one piece: cut at its next level of heading, with
    neighbours that fit in one piece kept together, and a part still too long
    cut the same way one level down. Each piece opens with the headings above it."""
    if text.startswith("#" * level + " "):
        heading, _, body = text.partition("\n")
        if len(carry) + len(heading) <= _CARRY_MAX:
            text, carry = body, f"{carry}{heading}\n"
    if len(text) <= CHUNK_SIZE:
        return [carry + text]
    if level == 6:
        return _cut_body(text, carry)
    starts = [m.start() for m in re.finditer(r"^#{%d} " % (level + 1), text, re.MULTILINE)]
    parts, held = [], ""
    for s, e in zip([0, *starts], [*starts, len(text)]):
        if held and len(held) + e - s > CHUNK_SIZE:
            parts.append(held)
            held = ""
        held += text[s:e]
    parts.append(held)
    return [piece for part in parts if part.strip()
            for piece in ([carry + part] if len(part) <= CHUNK_SIZE else _cut_section(part, level + 1, carry))]


def chunk_dated_markdown(text: str) -> list[dict]:
    """Split on '## ' sections into [{'text', 'entry_date'}] chunks.
    entry_date is 'YYYY-MM-DD' when the section heading starts with a date
    (the session log's '## 2026-01-15 - ...' convention), else None.
    Text with no '## ' sections is cut as one body."""
    text = _without_nul(text)
    starts = [m.start() for m in _H2.finditer(text)]
    if not starts:
        return [{"text": c, "entry_date": None} for c in _cut_body(text)]
    out: list[dict] = []
    pre = text[:starts[0]].strip()
    if pre:
        out += [{"text": c, "entry_date": None} for c in _cut_body(pre)]
    for s, e in zip(starts, starts[1:] + [len(text)]):
        section = text[s:e].strip()
        if not section:
            continue
        m = _DATE_IN_HEADING.match(section)
        entry_date = m.group(1) if m else None
        if len(section) <= CHUNK_SIZE + CHUNK_OVERLAP:
            out.append({"text": section, "entry_date": entry_date})
            continue
        out += [{"text": piece, "entry_date": entry_date} for piece in _cut_section(section)]
    return out


def chunk_markdown_sections(text: str) -> list[str]:
    """Section-aware chunking for general markdown: one chunk per '## '
    section (heading kept with its body, oversized sections sub-chunked with
    the heading re-carried), preamble before the first '## ' on its own, text
    with no sections cut as one body. Same algorithm as the
    history mode - the dated variant IS the section splitter, general
    ingestion just doesn't stamp dates (a general doc must not silently pick
    up recency decay from a dated heading)."""
    return [p["text"] for p in chunk_dated_markdown(text)]

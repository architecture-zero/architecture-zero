"""The one splitter: windows, dated entries, sections (az_core 1.10.0), and what
happens inside a section too long for one piece (1.11.0)."""
import hashlib
import random
import re
import time

from az_core.chunking import (
    CHUNK_OVERLAP, CHUNK_SIZE, CHUNKER_VERSION, chunk_dated_markdown, chunk_markdown_sections, chunk_plain,
)


def test_chunk_plain_matches_legacy_behavior():
    text = "x" * 2500
    chunks = chunk_plain(text)
    # Legacy loop: 1000-char windows advancing by 800.
    assert [len(c) for c in chunks] == [1000, 1000, 900, 100]
    assert chunks[0][-CHUNK_OVERLAP:] == chunks[1][:CHUNK_OVERLAP]


def test_chunk_plain_short_text_is_single_chunk():
    assert chunk_plain("short") == ["short"]
    assert chunk_plain("") == []


def test_dated_markdown_splits_on_entries_and_stamps_dates():
    text = (
        "# Log\npreamble line\n\n"
        "## 2031-03-08 - Dock door retrofit\nshort entry body\n\n"
        "## 2031-03-07 - Long inventory day\n" + ("y" * 3000) + "\n\n"
        "## Undated section\nno date here\n"
    )
    parts = chunk_dated_markdown(text)

    pre = [p for p in parts if p["entry_date"] is None and "preamble" in p["text"]]
    assert len(pre) == 1

    short = [p for p in parts if p["entry_date"] == "2031-03-08"]
    assert len(short) == 1 and short[0]["text"].startswith("## 2031-03-08")

    # Oversized entry: sub-chunked, each piece re-carries the dated heading.
    long = [p for p in parts if p["entry_date"] == "2031-03-07"]
    assert len(long) > 1
    for p in long:
        assert p["text"].startswith("## 2031-03-07 - Long inventory day")

    undated = [p for p in parts if "Undated section" in p["text"]]
    assert len(undated) == 1 and undated[0]["entry_date"] is None

    # No chunk straddles two entries.
    for p in parts:
        assert p["text"].count("\n## ") == 0


def test_dated_markdown_without_headings_falls_back_to_plain():
    text = "no headings at all " * 100
    parts = chunk_dated_markdown(text)
    assert [p["text"] for p in parts] == chunk_plain(text)
    assert all(p["entry_date"] is None for p in parts)


def test_markdown_sections_keeps_dense_facts_whole():
    # A fact doc with small single-topic sections: each section must come out
    # as ONE chunk - the dense embedding target. Blind fixed-size windows
    # dilute atomic facts below the retrieval pool-entry bar.
    text = (
        "# Vendor Handbook\npreamble identity line\n\n"
        "## Payment Terms\n\nNet-30 from invoice receipt; 2% discount within 10 days.\n\n"
        "## Claims\n\nDamage claims must be filed within 14 days of delivery.\n"
    )
    chunks = chunk_markdown_sections(text)
    edu = [c for c in chunks if "Payment Terms" in c]
    assert len(edu) == 1
    assert "Net-30" in edu[0] and edu[0].startswith("## Payment Terms")
    # No chunk straddles two sections, preamble survives on its own.
    assert all(c.count("\n## ") == 0 for c in chunks)
    assert any("preamble identity line" in c and "## " not in c.splitlines()[0][:3] for c in chunks)


def test_markdown_sections_oversized_section_recarries_heading():
    text = "## Shipping SLAs\n" + ("z" * 3000)
    chunks = chunk_markdown_sections(text)
    assert len(chunks) > 1
    assert all(c.startswith("## Shipping SLAs") for c in chunks)


def test_markdown_sections_without_headings_falls_back_to_plain():
    text = "no headings at all " * 100
    assert chunk_markdown_sections(text) == chunk_plain(text)


def test_markdown_sections_matches_dated_texts():
    # The general mode IS the dated splitter minus dates - parity guard so the
    # two modes can't silently diverge.
    text = "# T\npre\n\n## 2031-03-08 - dated\nbody\n\n## Plain section\n" + ("w" * 2500)
    assert chunk_markdown_sections(text) == [p["text"] for p in chunk_dated_markdown(text)]


def test_a_table_stays_with_the_heading_that_names_it():
    """FIX: the section cut keeps them in one piece. CONTROL: windows do not."""
    table = "| Plan | Price |\n| --- | --- |\n" + "\n".join("| Tier %d | %d a month |" % (n, n * 40) for n in range(1, 13))
    text = "# Handbook\n\n" + "How the office runs, day to day. " * 22 + "\n\n## Plan prices\n\n" + table + "\n"
    whole = [c for c in chunk_markdown_sections(text) if "## Plan prices" in c]
    assert len(whole) == 1 and "| Tier 12 | 480 a month |" in whole[0]
    assert not [c for c in chunk_plain(text) if "## Plan prices" in c and "| Tier 12 |" in c]


def test_no_cut_keeps_a_nul():
    """A NUL (0x00) is out before a piece exists: Postgres holds none, and a
    piece's id is a hash of its text."""
    for cut in (chunk_plain, chunk_markdown_sections, lambda t: [p["text"] for p in chunk_dated_markdown(t)]):
        assert "\x00" not in "".join(cut("## A\n\none\x00two\n")) and "onetwo" in "".join(cut("## A\n\none\x00two\n"))


# Inside a section too long for one piece (1.11.0)

HEADER = "| Endpoint | Method | What it does |\n| --- | --- | --- |\n"
ROWS = ["| /api/item/%02d | GET | %s |\n" % (n, "Reads item %02d and nothing else. " % n * 3) for n in range(40)]


def _v3(text):
    """How a long section was cut before: blind windows under its heading."""
    heading, _, body = text.strip().partition("\n")
    return [f"{heading}\n{p}" for p in chunk_plain(body)]


def test_a_long_table_is_cut_between_rows_with_its_header_on_every_piece():
    """FIX: every row whole, once, under the column names. CONTROL: the old
    windows broke rows and left later pieces with no column names."""
    text = "## Endpoints\n\nEvery route, one a row.\n\n" + HEADER + "".join(ROWS)
    pieces = chunk_markdown_sections(text)
    assert len(pieces) > 3
    for p in pieces:
        assert p.startswith("## Endpoints\n") and p.count(HEADER) == 1
        assert all(line.endswith(" |") for line in p.splitlines() if line.startswith("|") and "---" not in line)
    assert all(sum(row.strip() in p for p in pieces) == 1 for row in ROWS)
    old = _v3(text)
    assert any(HEADER not in p for p in old)
    assert any(not p.rstrip().endswith("|") for p in old[:-1])


def test_a_row_longer_than_a_piece_keeps_its_first_cell_on_every_piece():
    long_row = "| /api/streams/delete | DELETE | " + " ".join("Step%03d" % n for n in range(400)) + " |\n"
    text = "## Endpoints\n\n" + HEADER + ROWS[0] + long_row + ROWS[1]
    pieces = chunk_markdown_sections(text)
    inside = [p for p in pieces if "Step" in p]
    assert len(inside) > 2
    for p in inside:
        assert HEADER in p and "| /api/streams/delete |" in p
    for n in range(400):
        assert any("Step%03d" % n in p for p in inside), n


def test_a_table_near_the_end_of_a_piece_is_not_left_as_a_bare_header():
    text = "## A\n\n" + "Plain words before the table. " * 32 + "\n\n" + HEADER + "".join(ROWS[:6])
    for p in chunk_markdown_sections(text):
        assert HEADER not in p or "| /api/item/" in p


def test_a_long_section_is_cut_at_its_deeper_headings():
    """Each piece opens with the headings above it, and short neighbours stay
    together instead of becoming one thin piece each."""
    body = lambda w, n: (w + " is described here in plain words. ") * n
    text = ("## Setup\n\nIntro line.\n\n### Short one\n\n" + body("One", 3) + "\n\n### Short two\n\n" + body("Two", 3)
            + "\n\n### Long\n\n" + body("Long", 20) + "\n\n#### Deep\n\n" + body("Deep", 40))
    pieces = chunk_markdown_sections(text)
    assert all(p.startswith("## Setup\n") for p in pieces)
    assert "### Short one" in pieces[0] and "### Short two" in pieces[0]
    deep = [p for p in pieces if "Deep is described" in p]
    assert len(deep) > 1 and all(p.startswith("## Setup\n### Long\n#### Deep\n") for p in deep)
    assert not [p for p in pieces if "Two is described" in p and "Long is described" in p]


def test_the_last_piece_never_only_repeats_the_one_before():
    text = " ".join("w%05d" % n for n in range(400))
    for size in range(1000, 2700, 50):
        body = text[:size]
        for pieces in (chunk_markdown_sections(body), chunk_markdown_sections("## A\n" + body)):
            assert not any(a.endswith(b.split("\n", 1)[-1]) for a, b in zip(pieces, pieces[1:])), size
    old = chunk_plain(text[:2500])
    assert old[-2].endswith(old[-1])      # CONTROL: the plain windows still do


def test_control_long_prose_is_cut_as_before():
    for n in (30, 77, 160):
        text = "## Policy\n" + " ".join("Sentence number %d stands on its own." % i for i in range(n))
        new, old = chunk_markdown_sections(text), _v3(text) if len(text) > CHUNK_SIZE + CHUNK_OVERLAP else [text]
        assert new == old[:len(new)] and len(old) - len(new) <= 1


def test_control_lines_with_pipes_that_are_no_table_are_cut_as_before():
    """A drawing in a code block has no rule under a first row: nothing to carry."""
    box = "+--------+\n| server |\n+--------+\n    |\n    v\n"
    text = "## Drawing\n" + box * 60
    assert chunk_markdown_sections(text) == _v3(text)[:len(chunk_markdown_sections(text))]


def test_a_table_with_windows_line_ends_is_still_a_table():
    text = ("## Endpoints\n\n" + HEADER + "".join(ROWS)).replace("\n", "\r\n")
    pieces = chunk_markdown_sections(text)
    assert len(pieces) > 3 and all(HEADER.replace("\n", "\r\n") in p for p in pieces)


def test_no_text_is_lost_and_no_piece_runs_long():
    """Documents built at random from every shape the cut knows: each 40
    characters of each line is in some piece, and a piece is never longer than a
    window and what is carried in front of it."""
    rnd = random.Random(1110)
    word = lambda: "w%05d" % rnd.randrange(100000)
    words = lambda n: " ".join(word() for _ in range(n))
    for _ in range(40):
        parts = [words(rnd.randrange(60))]
        for _ in range(rnd.randrange(1, 14)):
            kind = rnd.randrange(4)
            if kind == 0:
                parts.append("#" * rnd.randrange(2, 7) + " " + words(rnd.randrange(1, 90 if rnd.random() < .1 else 8)))
            elif kind == 1:
                parts.append(words(rnd.randrange(300)))
            else:
                cols = rnd.randrange(1, 4)
                row = lambda n: "|" + "|".join(" %s " % words(rnd.randrange(1, n)) for _ in range(cols)) + "|"
                parts.append("\n".join([row(4), "|" + " --- |" * cols] + [row(rnd.choice((4, 12, 300))) for _ in range(rnd.randrange(1, 30))]))
        text = rnd.choice(("\n", "\n\n")).join(parts)
        pieces = chunk_markdown_sections(text)
        whole = "\0".join(pieces)
        for line in text.splitlines():
            line = line.strip()
            for at in range(0, max(1, len(line) - 40), 30):
                assert line[at:at + 40].strip() in whole, line[at:at + 40]
        assert max(map(len, pieces)) <= CHUNK_SIZE + CHUNK_OVERLAP + CHUNK_SIZE // 2 + 10


def test_a_hostile_document_costs_what_a_plain_one_does():
    """An upload reaches this code. Each of these is built to make a pattern
    backtrack, a row be looked up by walking every row, or a heading as long as
    a page be repeated on every piece (which the cut before this one did)."""
    docs = ("## a\n|x\n|" + "-" * 300_000 + "x\n", "## a\n|h|\n|-|\n" + "|a\n" * 100_000,
            "## " + "x" * 200_000 + "\n" + "y " * 100_000, "## a\n" + "### b\n" * 60_000,
            "## a\n|" + "h" * 150_000 + "|\n|-|\n" + "|a|b|\n" * 40_000, "## a\n" + "|h|\n|-|\n" * 50_000)
    for text in docs:
        began = time.perf_counter()
        pieces = chunk_markdown_sections(text)
        assert time.perf_counter() - began < 10, text[:20]
        assert sum(map(len, pieces)) < 2 * len(text), text[:20]


def test_a_changed_cut_comes_with_a_new_version():
    """A backend skips a file whose fingerprint it has seen, and CHUNKER_VERSION
    is in that fingerprint: a cut changed without it leaves the old pieces in
    place for good. So the cut of one document is held here beside its version.
    When this fails, bump CHUNKER_VERSION and put the new digest in."""
    text = ("# Log\nintro\n\n## 2031-03-08 - Long\n\n" + "Words in a row. " * 90 + "\n\n### Part\n\n" + HEADER
            + "".join(ROWS) + "\n## Short\n\nend\n")
    digest = hashlib.sha256("\0".join(chunk_markdown_sections(text)).encode()).hexdigest()[:16]
    assert (CHUNKER_VERSION, digest) == ("4", "edeeb543580af3e5")

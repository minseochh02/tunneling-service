"""
Turns the zip of a DART filing into readable text.

dart_router.py runs this file as its own short-lived process, with a time limit: the zip comes in
on stdin and the text goes out on stdout. The gateway carries every customer's tunnel in one
process, so a slow or broken document must never run inside it. Standard library only.
"""

from __future__ import annotations

import io
import re
import sys
import zipfile
from html import unescape

MAX_UNPACKED_BYTES = 120 * 1024 * 1024
MAX_TEXT_CHARS = 5_000_000


def _decode(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "cp949"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("cp949", errors="replace")


def document_text(markup: str) -> str:
    """Readable text: one line per paragraph or table row, cells split by ' | '.

    DART files are often not valid XML, so no parser.
    """
    out: list[str] = []
    # Notes for DART's own system. Left alone when the closing tag is missing, or the rest would vanish.
    hidden = [tag for tag in ("STYLE", "SCRIPT", "SUMMARY") if f"</{tag}" in markup or f"</{tag.lower()}" in markup]
    skipping, in_cell = "", False
    for position, piece in enumerate(markup.split("<")):
        match = re.match(r"(/?)([A-Za-z][\w:-]*)", piece) if position else None
        if position and not match and piece[:1] not in ("!", "?"):
            if not skipping:
                out.append("<" + piece)  # a real "less than" sign
            continue
        closing, tag = (bool(match.group(1)), match.group(2).upper()) if match else (False, "")
        body = piece.partition(">")[2] if position else piece
        if skipping:
            if closing and tag == skipping:
                skipping = ""
            else:
                continue
        elif tag in hidden and not closing and not piece.partition(">")[0].endswith("/"):
            skipping = tag
            continue
        if tag in ("TD", "TH", "TE", "TU"):
            in_cell = not closing
            out.append(" | " if closing else "")
        elif in_cell and tag in ("P", "BR", "DIV"):
            out.append(" ")  # a paragraph inside a table cell stays on the row's line
        elif tag in ("P", "TR", "TITLE", "TABLE", "BR", "DIV", "LI", "PGBRK", "COVER-TITLE", "H1", "H2", "H3"):
            out.append("\n" if closing or tag in ("TR", "TABLE", "BR", "PGBRK") else "")
        # The files wrap long paragraphs; only tags end a line.
        out.append(re.sub(r"\s+", " ", unescape(body)))
    lines = []
    for line in "".join(out).split("\n"):
        # rstrip, not a pattern: rows with many empty cells made a pattern run for ever.
        line = re.sub(r"[ \u00a0]+", " ", line).rstrip(" |").strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def read_document(content: bytes) -> str:
    parts = []
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        if sum(info.file_size for info in archive.infolist()) > MAX_UNPACKED_BYTES:
            raise ValueError("too large")
        # The report itself has the shortest name; attached audit reports add a number to it.
        for name in sorted(archive.namelist(), key=lambda n: (len(n), n)):
            if name.lower().endswith((".xml", ".html", ".htm")):
                text = document_text(_decode(archive.read(name)))
                if text:
                    parts.append(f"=== {name} ===\n{text}" if len(archive.namelist()) > 1 else text)
    return "\n\n".join(parts)


if __name__ == "__main__":
    sys.stdout.buffer.write(read_document(sys.stdin.buffer.read())[:MAX_TEXT_CHARS].encode("utf-8", "replace"))

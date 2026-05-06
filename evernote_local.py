#!/usr/bin/env python3
"""
Read-only access to the local Evernote v10+ data store on macOS.

No API key required. Reads the Conduit graph SQLite DB plus the Yjs CRDT
content blobs that the Evernote app keeps on disk. Also surfaces image OCR
text (from Evernote's own AttachmentSearchText), extracts PDF text, and
pulls URLs out of note bodies.

Subcommands:
    list-notebooks
    list-notes [--since-days N] [--notebook NAME] [--limit N]
    get-note <note-id>
    get-attachment <attachment-id>          # prints local file path
    weekly-review [--days 7]                # JSON dump for Claude
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

EVERNOTE_BASE = Path.home() / (
    "Library/Containers/com.evernote.Evernote/Data/Library/Application Support/Evernote"
)
CONDUIT_STORAGE = EVERNOTE_BASE / "conduit-storage/https%3A%2F%2Fwww.evernote.com"
CONDUIT_FS = EVERNOTE_BASE / "conduit-fs/https%3A%2F%2Fwww.evernote.com"
RESOURCE_CACHE = EVERNOTE_BASE / "resource-cache"

# Mime types we'll inline-extract text for (anything else gets metadata only)
_TEXTUAL_MIMES = {
    "text/plain", "text/markdown", "text/html", "text/csv", "text/xml",
    "application/json", "application/xml", "text/x-python", "text/javascript",
}

URL_RE = re.compile(r"https?://[^\s<>'\"()\[\]{}]+", re.IGNORECASE)
_URL_TRIM = ".,;:!?\"')]}>"


# ----- DB / path resolution ----------------------------------------------

def find_active_db() -> Path:
    """Return the most recently modified RemoteGraph DB (the active account)."""
    candidates = [
        p for p in CONDUIT_STORAGE.glob("UDB-User*+RemoteGraph.sql")
        if "Backup" not in p.name
    ]
    if not candidates:
        raise SystemExit(
            f"No Evernote RemoteGraph DB found under {CONDUIT_STORAGE}. "
            "Is the Evernote desktop app installed and signed in?"
        )
    return max(candidates, key=lambda p: p.stat().st_mtime)


def user_id_from_db(db_path: Path) -> str:
    """Parse 'User<numeric_id>' out of e.g. 'UDB-User12345678+RemoteGraph.sql'."""
    m = re.search(r"UDB-(User\d+)\+", db_path.name)
    if not m:
        raise SystemExit(f"Cannot parse user id from {db_path.name}")
    return m.group(1)


def open_db(db_path: Path) -> sqlite3.Connection:
    """Copy DB to temp file (avoid lock contention) and open read-only."""
    tmp = Path(tempfile.gettempdir()) / f"evernote_{db_path.name}"
    shutil.copy2(db_path, tmp)
    conn = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def ms_to_iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone().isoformat(timespec="seconds")


# ----- Yjs blob text extraction ------------------------------------------

def find_content_dat(note_id: str) -> Path | None:
    if not CONDUIT_FS.exists():
        return None
    first3, last3 = note_id[:3], note_id[-3:]
    for profile in CONDUIT_FS.iterdir():
        candidate = profile / "rte/Note/internal_rteDoc" / first3 / last3 / f"{note_id}.dat"
        if candidate.exists():
            return candidate
    return None


_NOISE = {
    "content", "en-note", "div", "span", "title", "customNoteStyle",
    "customNoteStyles", "headingStyles", "isEmpty", "meta", "resources",
    "taskGroupOrder", "calendarEventIds", "lastENMLNormalizationVersion",
    "schemaVersion", "taskIdClocksMap", "fontFamily", "fontFamilyw",
    "fontSize", "fontSizew", "color", "colorw", "fontWeight", "fontWeightw",
    "fontStyle", "fontStylew", "textDecoration", "textDecorationw", "inherit",
    "p", "br", "ul", "li", "ol", "strong", "em", "u", "s", "a", "href",
    "img", "src", "alt", "table", "tr", "td", "th", "tbody", "thead",
    "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "code", "pre", "hr",
    "input", "checked", "type", "checkbox", "task", "list", "bullet",
    "ordered", "indent", "align", "left", "right", "center", "justify",
    "background", "font", "size", "bold", "italic", "underline", "strike",
    "link", "target", "_blank", "rel", "noopener", "data", "value", "attrs",
    "marks", "mark", "node", "text", "brG",
}


def extract_text_from_ydoc(dat_path: Path) -> str:
    data = dat_path.read_bytes()
    runs = re.findall(rb"[\x20-\x7e]{3,}", data)
    out: list[str] = []
    seen: set[str] = set()
    for run in runs:
        s = run.decode("ascii", errors="ignore").strip()
        if not s or s.lower() in _NOISE or s in seen:
            continue
        if re.fullmatch(r"[0-9a-f-]{8,}", s):
            continue
        if re.fullmatch(r"[\W_]+", s):
            continue
        seen.add(s)
        out.append(s)
    return "\n".join(out)


# ----- Attachment handling -----------------------------------------------

def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone())


def _attachment_select(conn: sqlite3.Connection) -> tuple[str, dict] | None:
    """
    Return (sql_template, column_map) appropriate for this DB version.
    Newer DBs use `Attachment` with `filename`/`dataHash`/`dataSize`.
    Older DBs use `Nodes_Attachment` with `label`/`data_hash`/`data_size`.
    """
    if _has_table(conn, "Attachment"):
        return (
            "SELECT id, filename AS filename, mime, dataHash AS data_hash, "
            "dataSize AS data_size, parent_Note_id, "
            "COALESCE(isDownloadedLocally,0) AS downloaded "
            "FROM Attachment WHERE isActive=1 AND parent_Note_id = ?",
            {},
        )
    if _has_table(conn, "Nodes_Attachment"):
        return (
            "SELECT id, label AS filename, mime, data_hash, data_size, "
            "parent_Note_id, 1 AS downloaded "
            "FROM Nodes_Attachment WHERE isActive=1 AND parent_Note_id = ?",
            {},
        )
    return None


def attachment_path(user_id: str, note_id: str, data_hash: str) -> Path | None:
    p = RESOURCE_CACHE / user_id / note_id / data_hash
    return p if p.exists() else None


def ocr_text(conn: sqlite3.Connection, attachment_id: str) -> str | None:
    """Evernote pre-computes OCR text for images; pull it if available."""
    if not _has_table(conn, "AttachmentSearchText"):
        return None
    row = conn.execute(
        "SELECT searchText FROM AttachmentSearchText WHERE id = ?", (attachment_id,)
    ).fetchone()
    return row["searchText"] if row and row["searchText"] else None


def extract_pdf_text(path: Path, max_chars: int = 20_000) -> str | None:
    try:
        from pypdf import PdfReader
    except ImportError:
        return None
    try:
        reader = PdfReader(str(path))
        chunks = []
        total = 0
        for page in reader.pages:
            t = page.extract_text() or ""
            chunks.append(t)
            total += len(t)
            if total >= max_chars:
                break
        text = "\n".join(chunks)
        return text[:max_chars] + ("\n...[truncated]" if len(text) > max_chars else "")
    except Exception as e:
        return f"[PDF extraction failed: {e}]"


def get_attachments_for_note(conn: sqlite3.Connection, note_id: str, user_id: str) -> list[dict]:
    sel = _attachment_select(conn)
    if sel is None:
        return []
    sql, _ = sel
    out = []
    for row in conn.execute(sql, (note_id,)).fetchall():
        att_id = row["id"]
        mime = row["mime"]
        path = attachment_path(user_id, note_id, row["data_hash"])
        entry: dict = {
            "id": att_id,
            "filename": row["filename"],
            "mime": mime,
            "size_bytes": int(row["data_size"]) if row["data_size"] is not None else None,
            "local_path": str(path) if path else None,
            "downloaded": bool(row["downloaded"]),
        }
        # OCR text for images (Evernote pre-computes this)
        if mime.startswith("image/"):
            entry["ocr_text"] = ocr_text(conn, att_id)
        # Inline-extract for PDFs and small text files
        if path:
            if mime == "application/pdf":
                entry["pdf_text"] = extract_pdf_text(path)
            elif mime in _TEXTUAL_MIMES and path.stat().st_size < 200_000:
                try:
                    entry["text"] = path.read_text(errors="replace")
                except Exception:
                    pass
        out.append(entry)
    return out


def find_attachment(conn: sqlite3.Connection, attachment_id: str, user_id: str) -> dict | None:
    """Look up a single attachment by id (used by get-attachment / MCP image tool)."""
    if _has_table(conn, "Attachment"):
        row = conn.execute(
            "SELECT id, filename, mime, dataHash AS data_hash, dataSize AS data_size, "
            "parent_Note_id FROM Attachment WHERE id = ?", (attachment_id,)
        ).fetchone()
    elif _has_table(conn, "Nodes_Attachment"):
        row = conn.execute(
            "SELECT id, label AS filename, mime, data_hash, data_size, "
            "parent_Note_id FROM Nodes_Attachment WHERE id = ?", (attachment_id,)
        ).fetchone()
    else:
        return None
    if not row:
        return None
    path = attachment_path(user_id, row["parent_Note_id"], row["data_hash"])
    return {
        "id": row["id"],
        "filename": row["filename"],
        "mime": row["mime"],
        "size_bytes": int(row["data_size"]) if row["data_size"] is not None else None,
        "local_path": str(path) if path else None,
        "parent_note_id": row["parent_Note_id"],
    }


# ----- URL extraction ----------------------------------------------------

def extract_urls(*texts: str | None) -> list[str]:
    seen: set[str] = set()
    for t in texts:
        if not t:
            continue
        for m in URL_RE.findall(t):
            url = m.rstrip(_URL_TRIM)
            if url not in seen:
                seen.add(url)
    return list(seen)


# ----- Note assembly -----------------------------------------------------

def _fetch_note(conn: sqlite3.Connection, note_id: str, user_id: str) -> dict | None:
    row = conn.execute(
        """
        SELECT n.id, n.label, n.created, n.updated, n.snippet,
               nb.label AS notebook, n.source_URL
        FROM Nodes_Note n
        LEFT JOIN Nodes_Notebook nb ON n.parent_Notebook_id = nb.id
        WHERE n.id = ? AND n.deleted IS NULL
        """,
        (note_id,),
    ).fetchone()
    if not row:
        return None
    dat = find_content_dat(note_id)
    content_text = extract_text_from_ydoc(dat) if dat else None
    attachments = get_attachments_for_note(conn, note_id, user_id)
    # Aggregate URLs from snippet + body + any extracted attachment text
    extra_text_for_urls = [content_text, row["snippet"]]
    for a in attachments:
        extra_text_for_urls.extend([a.get("text"), a.get("pdf_text"), a.get("ocr_text")])
    return {
        "id": row["id"],
        "label": row["label"],
        "created": ms_to_iso(row["created"]),
        "updated": ms_to_iso(row["updated"]),
        "notebook": row["notebook"],
        "source_url": row["source_URL"],
        "snippet": row["snippet"],
        "content_text": content_text,
        "content_available": dat is not None,
        "urls": extract_urls(*extra_text_for_urls),
        "attachments": attachments,
    }


# ----- Subcommands -------------------------------------------------------

def cmd_list_notebooks(conn, args, user_id):
    rows = conn.execute(
        "SELECT id, label, created, updated FROM Nodes_Notebook ORDER BY label COLLATE NOCASE"
    ).fetchall()
    print(json.dumps([
        {"id": r["id"], "label": r["label"],
         "created": ms_to_iso(r["created"]), "updated": ms_to_iso(r["updated"])}
        for r in rows
    ], indent=2))


def cmd_list_notes(conn, args, user_id):
    where = ["n.deleted IS NULL"]
    params: list = []
    if args.since_days is not None:
        cutoff_ms = int((datetime.now(timezone.utc) - timedelta(days=args.since_days)).timestamp() * 1000)
        where.append("n.updated >= ?")
        params.append(cutoff_ms)
    if args.notebook:
        where.append("nb.label = ?")
        params.append(args.notebook)
    sql = f"""
        SELECT n.id, n.label, n.created, n.updated, n.snippet, nb.label AS notebook
        FROM Nodes_Note n
        LEFT JOIN Nodes_Notebook nb ON n.parent_Notebook_id = nb.id
        WHERE {' AND '.join(where)}
        ORDER BY n.updated DESC
        LIMIT ?
    """
    params.append(args.limit)
    rows = conn.execute(sql, params).fetchall()
    print(json.dumps([
        {
            "id": r["id"], "label": r["label"],
            "created": ms_to_iso(r["created"]), "updated": ms_to_iso(r["updated"]),
            "snippet": r["snippet"], "notebook": r["notebook"],
        }
        for r in rows
    ], indent=2))


def cmd_get_note(conn, args, user_id):
    note = _fetch_note(conn, args.note_id, user_id)
    if not note:
        print(json.dumps({"error": f"note {args.note_id} not found or deleted"}), file=sys.stderr)
        sys.exit(1)
    print(json.dumps(note, indent=2))


def cmd_get_attachment(conn, args, user_id):
    att = find_attachment(conn, args.attachment_id, user_id)
    if not att:
        print(json.dumps({"error": f"attachment {args.attachment_id} not found"}), file=sys.stderr)
        sys.exit(1)
    print(json.dumps(att, indent=2))


def cmd_weekly_review(conn, args, user_id):
    cutoff_ms = int((datetime.now(timezone.utc) - timedelta(days=args.days)).timestamp() * 1000)
    rows = conn.execute(
        "SELECT n.id FROM Nodes_Note n "
        "WHERE n.deleted IS NULL AND n.updated >= ? "
        "ORDER BY n.updated DESC",
        (cutoff_ms,),
    ).fetchall()
    notes = [_fetch_note(conn, r["id"], user_id) for r in rows]
    print(json.dumps({
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "window_days": args.days,
        "note_count": len(notes),
        "notes": notes,
    }, indent=2))


# ----- Entry point -------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, help="Path to RemoteGraph.sql (default: auto-detect active account)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list-notebooks")

    p_ln = sub.add_parser("list-notes")
    p_ln.add_argument("--since-days", type=int, default=None)
    p_ln.add_argument("--notebook", type=str, default=None)
    p_ln.add_argument("--limit", type=int, default=50)

    p_gn = sub.add_parser("get-note")
    p_gn.add_argument("note_id")

    p_ga = sub.add_parser("get-attachment")
    p_ga.add_argument("attachment_id")

    p_wr = sub.add_parser("weekly-review")
    p_wr.add_argument("--days", type=int, default=7)

    args = parser.parse_args()
    db_path = args.db or find_active_db()
    user_id = user_id_from_db(db_path)
    conn = open_db(db_path)
    try:
        {
            "list-notebooks": cmd_list_notebooks,
            "list-notes": cmd_list_notes,
            "get-note": cmd_get_note,
            "get-attachment": cmd_get_attachment,
            "weekly-review": cmd_weekly_review,
        }[args.cmd](conn, args, user_id)
    finally:
        conn.close()


if __name__ == "__main__":
    main()

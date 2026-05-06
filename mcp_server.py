#!/usr/bin/env python3
"""
Evernote (local, read-only) MCP server.

Wraps evernote_local.py and exposes its commands as MCP tools so Claude
Desktop / Claude Code can pull notes, attachments, OCR text, PDF text, and
URLs for weekly reviews and other queries.

Tools:
    list_notebooks
    list_notes(since_days?, notebook?, limit?)
    get_note(note_id)               - includes attachments, OCR, PDF text, URLs
    get_attachment(attachment_id)   - metadata + local path
    view_image(attachment_id)       - returns image inline so Claude can SEE it
    weekly_review(days?)            - bundle of recent notes for the weekly review
"""
from __future__ import annotations

import io
import json
import mimetypes
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.utilities.types import Image

import evernote_local as ev

mcp = FastMCP("evernote-local")


def _open():
    db_path = ev.find_active_db()
    return ev.open_db(db_path), ev.user_id_from_db(db_path)


@mcp.tool()
def list_notebooks() -> str:
    """List all Evernote notebooks for the currently signed-in account."""
    conn, _user = _open()
    try:
        rows = conn.execute(
            "SELECT id, label, created, updated FROM Nodes_Notebook ORDER BY label COLLATE NOCASE"
        ).fetchall()
        return json.dumps([
            {"id": r["id"], "label": r["label"],
             "created": ev.ms_to_iso(r["created"]), "updated": ev.ms_to_iso(r["updated"])}
            for r in rows
        ], indent=2)
    finally:
        conn.close()


@mcp.tool()
def list_notes(since_days: int | None = None, notebook: str | None = None, limit: int = 50) -> str:
    """
    List notes (most recently updated first). Returns metadata + snippets only —
    use get_note or weekly_review for full content + attachments.
    """
    import argparse
    args = argparse.Namespace(since_days=since_days, notebook=notebook, limit=limit)
    conn, user_id = _open()
    try:
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ev.cmd_list_notes(conn, args, user_id)
        return buf.getvalue()
    finally:
        conn.close()


@mcp.tool()
def get_note(note_id: str) -> str:
    """
    Fetch full metadata + extracted body text + attachments + URLs for one note.

    Each attachment includes mime type, filename, local file path, and:
      - OCR text (for images, pre-computed by Evernote)
      - extracted text (for PDFs)
      - inline text (for small text/markdown files)

    To actually SEE an image, call view_image with the attachment id.
    """
    conn, user_id = _open()
    try:
        note = ev._fetch_note(conn, note_id, user_id)
        if not note:
            return json.dumps({"error": f"note {note_id} not found or deleted"})
        return json.dumps(note, indent=2)
    finally:
        conn.close()


@mcp.tool()
def get_attachment(attachment_id: str) -> str:
    """Look up an attachment's metadata + local file path by id."""
    conn, user_id = _open()
    try:
        att = ev.find_attachment(conn, attachment_id, user_id)
        if not att:
            return json.dumps({"error": f"attachment {attachment_id} not found"})
        return json.dumps(att, indent=2)
    finally:
        conn.close()


@mcp.tool()
def view_image(attachment_id: str) -> Image:
    """
    Return an image attachment inline so Claude can analyze it visually.
    Use for screenshots, photos, diagrams. Errors if the attachment isn't
    an image or hasn't been downloaded locally.
    """
    conn, user_id = _open()
    try:
        att = ev.find_attachment(conn, attachment_id, user_id)
        if not att:
            raise ValueError(f"attachment {attachment_id} not found")
        if not att["mime"].startswith("image/"):
            raise ValueError(f"attachment is {att['mime']}, not an image — use get_attachment instead")
        if not att["local_path"]:
            raise ValueError("attachment not downloaded locally — open it in Evernote first to cache it")
        path = Path(att["local_path"])
        # Map mime to a format hint pillow/Image expects (e.g. 'png', 'jpeg')
        fmt = att["mime"].split("/", 1)[1].lower()
        if fmt == "jpg":
            fmt = "jpeg"
        return Image(data=path.read_bytes(), format=fmt)
    finally:
        conn.close()


@mcp.tool()
def weekly_review(days: int = 7) -> str:
    """
    Bundle all notes updated in the last N days with their full content,
    attachments (metadata + OCR + PDF text), and extracted URLs. Designed
    as the single call needed for a weekly review — pair with calendar +
    Asana to plan the upcoming week.
    """
    import argparse
    args = argparse.Namespace(days=days)
    conn, user_id = _open()
    try:
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ev.cmd_weekly_review(conn, args, user_id)
        return buf.getvalue()
    finally:
        conn.close()


if __name__ == "__main__":
    mcp.run()

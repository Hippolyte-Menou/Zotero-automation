"""Shared fixtures for the zotero-bot suite.

No test here may touch the real Zotero library, the real corpus, or the network.
`tmp_zotero` builds a miniature zotero.sqlite with the same table shapes the
production queries rely on, plus a matching storage/ tree on disk.
"""

import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pytest

# Zotero linkMode values, verified against the live database:
# 0 imported_file (15,250 PDFs), 1 imported_url (1,978), 3 linked_url (1).
IMPORTED_FILE, IMPORTED_URL, LINKED_FILE, LINKED_URL = 0, 1, 2, 3

# citationKey sits at fieldID 9 in the real database. The fixture deliberately
# puts it somewhere else, with a decoy at 9, so any code that hardcodes 9 fails.
CITEKEY_FIELD_ID = 42
DECOY_FIELD_ID = 9

GROUP_ID = 6432168
LIBRARY_ID = 4

SCHEMA = """
create table fields (fieldID integer primary key, fieldName text);
create table itemDataValues (valueID integer primary key, value text);
create table itemData (itemID int, fieldID int, valueID int);
create table items (itemID integer primary key, itemTypeID int, libraryID int, key text);
create table itemAttachments (
    itemID integer primary key, parentItemID int, linkMode int,
    contentType text, path text
);
create table groups (groupID int, libraryID int, name text);
"""


def _pdf_bytes(filler: int) -> bytes:
    """A byte string that passes a %PDF- magic check, of a controllable size."""
    return b"%PDF-1.4\n" + (b"x" * filler)


@dataclass
class FakeZotero:
    db: Path
    data_dir: Path

    def storage(self, key: str) -> Path:
        return self.data_dir / "storage" / key


@pytest.fixture
def tmp_zotero(tmp_path) -> FakeZotero:
    db = tmp_path / "zotero.sqlite"
    data_dir = tmp_path / "Zotero"
    (data_dir / "storage").mkdir(parents=True)

    conn = sqlite3.connect(db)
    conn.executescript(SCHEMA)
    conn.execute("insert into fields values (?, 'citationKey')", (CITEKEY_FIELD_ID,))
    conn.execute("insert into fields values (?, 'title')", (DECOY_FIELD_ID,))
    conn.execute("insert into groups values (?, ?, 'Ophtalmogenetics')", (GROUP_ID, LIBRARY_ID))

    state = {"item": 0, "value": 0}

    def add_paper(citekey: str, attachments: list[dict], library_id: int = LIBRARY_ID) -> int:
        """attachments: [{key, link_mode, path, filler, on_disk}] -- path may be None."""
        state["item"] += 1
        parent = state["item"]
        state["value"] += 1
        vid = state["value"]
        conn.execute("insert into items values (?, 2, ?, ?)", (parent, library_id, f"P{parent:06X}"))
        conn.execute("insert into itemDataValues values (?, ?)", (vid, citekey))
        conn.execute("insert into itemData values (?, ?, ?)", (parent, CITEKEY_FIELD_ID, vid))
        for att in attachments:
            state["item"] += 1
            aid = state["item"]
            conn.execute(
                "insert into items values (?, 14, ?, ?)", (aid, library_id, att["key"])
            )
            conn.execute(
                "insert into itemAttachments values (?, ?, ?, 'application/pdf', ?)",
                (aid, parent, att["link_mode"], att.get("path")),
            )
            if att.get("on_disk", True):
                d = data_dir / "storage" / att["key"]
                d.mkdir(parents=True, exist_ok=True)
                name = att.get("filename") or (
                    att["path"].split("storage:")[1] if att.get("path") else "scanned.pdf"
                )
                (d / name).write_bytes(_pdf_bytes(att.get("filler", 100)))
        return parent

    # -- the cases the selection rule has to get right -----------------------

    # happy path: one stored file, filename matches the citekey
    add_paper("2001_alpha", [
        {"key": "AAAAAAAA", "link_mode": IMPORTED_FILE, "path": "storage:2001_alpha.pdf"},
    ])

    # stem match must beat both link mode and size: the junk '_.pdf' is an
    # imported_url AND larger, but the citekey-named file is the real one.
    add_paper("2002_beta", [
        {"key": "BBBBBBB1", "link_mode": IMPORTED_URL, "path": "storage:_.pdf", "filler": 5000},
        {"key": "BBBBBBB2", "link_mode": IMPORTED_FILE, "path": "storage:2002_beta.pdf", "filler": 100},
    ])

    # no stem match, same link mode -> largest wins
    add_paper("2003_gamma", [
        {"key": "CCCCCCC1", "link_mode": IMPORTED_URL, "path": "storage:small.pdf", "filler": 10},
        {"key": "CCCCCCC2", "link_mode": IMPORTED_URL, "path": "storage:big.pdf", "filler": 9000},
    ])

    # NULL path -> fall back to scanning storage/<KEY>/
    add_paper("2004_delta", [
        {"key": "DDDDDDDD", "link_mode": IMPORTED_FILE, "path": None, "filename": "whatever.pdf"},
    ])

    # metadata only -- no attachment at all. This is the 13,709 case.
    add_paper("2005_epsilon", [])

    # row exists but the file does not: must be excluded, not emitted broken
    add_paper("2006_zeta", [
        {"key": "EEEEEEEE", "link_mode": IMPORTED_FILE, "path": "storage:2006_zeta.pdf",
         "on_disk": False},
    ])

    # a linked_url attachment is not a stored file
    add_paper("2007_eta", [
        {"key": "FFFFFFFF", "link_mode": LINKED_URL, "path": "http://example.org/x.pdf",
         "on_disk": False},
    ])

    # belongs to a different library -- must never appear
    add_paper("2008_theta", [
        {"key": "99999999", "link_mode": IMPORTED_FILE, "path": "storage:2008_theta.pdf"},
    ], library_id=1)

    conn.commit()
    conn.close()
    return FakeZotero(db=db, data_dir=data_dir)

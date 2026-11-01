#!/usr/bin/env python3
"""Publish the citekey -> PDF manifest from Zotero's database.

Zotero owns the corpus bytes; this publishes *where they are* so nothing
downstream has to derive identity from a filesystem path. That derivation is
unsound here: storage/ is keyed by opaque Zotero item keys, and its filenames
are not unique -- 2,181 citekeys hold more than one PDF attachment, and 45
attachments share the name '_.pdf' from bot downloads that never got named.

Reads the database, never writes it. The write path is attach_pdfs.py.

Design: lab/docs/superpowers/specs/2026-08-20-corpus-single-source-design.md
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import sqlite3
import sys
import tempfile
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_GROUP_ID = 6432168
from bio_toolkit.util.cache import _genetics_root, zotero_data_dir

DEFAULT_DATA_DIR = zotero_data_dir()
DEFAULT_DB = DEFAULT_DATA_DIR / "zotero.sqlite"


def portable(data_dir: Path) -> str:
    """data_dir relative to the Genetics root when it sits inside it.

    The manifest lives in OneDrive and is read on machines with different
    usernames; an absolute C:/Users/<name>/... path resolves on only one of them.
    """
    try:
        return data_dir.resolve().relative_to(_genetics_root().resolve()).as_posix()
    except ValueError:
        return data_dir.as_posix()

# Verified against the live database: 0 imported_file, 1 imported_url,
# 2 linked_file, 3 linked_url. Only the first two are stored under storage/.
IMPORTED_FILE, IMPORTED_URL = 0, 1
STORED_MODES = (IMPORTED_FILE, IMPORTED_URL)

STORAGE_PREFIX = "storage:"

# Zotero's read-only local API. Available exactly when the database is NOT
# readable: it is served by the running Zotero that holds the lock. The two
# sources are complements, not alternatives.
LOCAL_API = "http://127.0.0.1:23119/api"      # 127.0.0.1, not localhost: the
                                              # server binds IPv4 and localhost
                                              # resolves to ::1 on this box.
LINK_MODES = {"imported_file": 0, "imported_url": 1,
              "linked_file": 2, "linked_url": 3}


@dataclass(frozen=True)
class Resolved:
    zotero_key: str
    link_mode: int
    rel: str
    size: int


def _shared_copy(src: Path, dst: Path, chunk: int = 8 << 20) -> None:
    """Byte-copy with a plain shared read.

    Not shutil.copy2: that goes through CopyFile2, which fails outright on a file
    Zotero has locked a region of. A normal read handle opens in share mode and
    gets through.
    """
    with src.open("rb") as fh_in, dst.open("wb") as fh_out:
        while block := fh_in.read(chunk):
            fh_out.write(block)


def open_readonly(db: Path, timeout: float = 30.0) -> tuple[sqlite3.Connection, Path | None]:
    """Open *db* read-only, falling back to a scratch copy if it stays locked.

    Deliberately not `immutable=1`: that pragma promises SQLite the file cannot
    change, which is false while Zotero is running, and makes the results of a
    concurrent write undefined rather than merely stale.

    *timeout* is a busy timeout, so a passing Zotero write is waited out rather
    than treated as failure.

    Returns (connection, scratch_copy_or_None) so the caller can clean up.
    """
    try:
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=timeout)
        conn.execute("select count(*) from fields").fetchone()
        return conn, None
    except sqlite3.Error:
        pass

    scratch_dir = Path(tempfile.mkdtemp(prefix="corpus-manifest-"))
    scratch = scratch_dir / "zotero.sqlite"
    try:
        _shared_copy(db, scratch)
    except OSError as e:
        shutil.rmtree(scratch_dir, ignore_errors=True)
        raise RuntimeError(
            f"{db} is locked and could not be copied ({e}). Close Zotero and retry."
        ) from e
    return sqlite3.connect(f"file:{scratch.as_posix()}?mode=ro", uri=True), scratch


def citekey_field_id(conn: sqlite3.Connection) -> int:
    """Resolve citationKey's fieldID by name.

    It is 9 in the current database, but that is schema numbering, not API.
    """
    row = conn.execute("select fieldID from fields where fieldName = 'citationKey'").fetchone()
    if row is None:
        raise RuntimeError("no 'citationKey' field in this database -- Zotero too old?")
    return int(row[0])


def library_id_for_group(conn: sqlite3.Connection, group_id: int) -> int:
    row = conn.execute("select libraryID from groups where groupID = ?", (group_id,)).fetchone()
    if row is None:
        raise RuntimeError(f"group {group_id} not found in this database")
    return int(row[0])


def _citekeys(conn, library_id: int, field_id: int) -> dict[int, str]:
    return {
        item_id: value
        for item_id, value in conn.execute(
            "select i.itemID, v.value from itemData d "
            "join itemDataValues v on v.valueID = d.valueID "
            "join items i on i.itemID = d.itemID "
            "where d.fieldID = ? and i.libraryID = ?",
            (field_id, library_id),
        )
    }


def _attachments(conn, library_id: int) -> dict[int, list[tuple[str, int, str | None]]]:
    out: dict[int, list[tuple[str, int, str | None]]] = {}
    for parent, key, mode, path in conn.execute(
        "select a.parentItemID, i.key, a.linkMode, a.path from itemAttachments a "
        "join items i on i.itemID = a.itemID "
        "where a.contentType = 'application/pdf' and i.libraryID = ?",
        (library_id,),
    ):
        if parent is not None:
            out.setdefault(parent, []).append((key, mode, path))
    return out


def collect_from_db(conn, library_id: int) -> dict[str, list[tuple]]:
    """citekey -> [(zotero_key, link_mode, path), ...] from the database."""
    citekeys = _citekeys(conn, library_id, citekey_field_id(conn))
    attachments = _attachments(conn, library_id)
    out: dict[str, list[tuple]] = {}
    for item_id, citekey in citekeys.items():
        for key, mode, path in sorted(attachments.get(item_id, [])):
            out.setdefault(citekey, []).append((key, mode, path))
        out.setdefault(citekey, [])
    return out


def _api_items(base: str, group_id: int, limit: int = 100):
    """Every item in the group, paginated. Read-only; Zotero must be running."""
    start = 0
    while True:
        url = f"{base}/groups/{group_id}/items?limit={limit}&start={start}&format=json"
        with urllib.request.urlopen(url, timeout=120) as resp:
            batch = json.load(resp)
        if not batch:
            return
        yield from batch
        start += len(batch)
        if len(batch) < limit:
            return


def collect_from_api(base: str, group_id: int, items=None) -> dict[str, list[tuple]]:
    """Same shape as collect_from_db, via the local API.

    The API reports a filename rather than a stored path, so the 'storage:' form
    is reconstructed; resolve() then treats both sources identically.
    """
    citekey_by_key: dict[str, str] = {}
    children: dict[str, list[tuple]] = {}
    for item in (items if items is not None else _api_items(base, group_id)):
        data = item.get("data", {})
        if data.get("itemType") == "attachment":
            if data.get("contentType") != "application/pdf":
                continue
            parent = data.get("parentItem")
            if not parent:
                continue
            mode = LINK_MODES.get(data.get("linkMode"), -1)
            name = data.get("filename")
            path = f"{STORAGE_PREFIX}{name}" if name and mode in STORED_MODES else None
            children.setdefault(parent, []).append((item["key"], mode, path))
        elif data.get("citationKey"):
            citekey_by_key[item["key"]] = data["citationKey"]

    out: dict[str, list[tuple]] = {}
    for key, citekey in citekey_by_key.items():
        out.setdefault(citekey, []).extend(sorted(children.get(key, [])))
    return out


def resolve(data_dir: Path, zotero_key: str, link_mode: int, path: str | None):
    """Locate an attachment on disk. Returns (Resolved, None) or (None, reason)."""
    if link_mode not in STORED_MODES:
        return None, "not-stored"

    folder = data_dir / "storage" / zotero_key
    if path and path.startswith(STORAGE_PREFIX):
        target = folder / path[len(STORAGE_PREFIX):]
    elif path is None:
        # One real attachment has a NULL path. Recover it if the folder holds
        # exactly one PDF; guessing between several would be worse than skipping.
        found = sorted(folder.glob("*.pdf")) if folder.is_dir() else []
        if len(found) != 1:
            return None, "null-path-ambiguous" if found else "null-path-empty"
        target = found[0]
    else:
        return None, "not-stored"

    if not target.is_file():
        return None, "missing-file"
    size = target.stat().st_size
    if size == 0:
        return None, "empty-file"
    return Resolved(zotero_key, link_mode, target.relative_to(data_dir).as_posix(), size), None


def pick(citekey: str, candidates: list[Resolved]) -> tuple[Resolved, list[Resolved]]:
    """Choose the canonical PDF. Total and deterministic, so two builds of an
    unchanged library are identical.

    Order: filename stem == citekey, then imported_file over imported_url, then
    largest, then lowest item key.
    """
    def rank(c: Resolved):
        return (
            0 if Path(c.rel).stem == citekey else 1,
            0 if c.link_mode == IMPORTED_FILE else 1,
            -c.size,
            c.zotero_key,
        )

    ordered = sorted(candidates, key=rank)
    return ordered[0], ordered[1:]


def build(db: Path, data_dir: Path, group_id: int = DEFAULT_GROUP_ID,
          source: str = "auto", api_base: str = LOCAL_API):
    """Return (manifest, issues). Every manifest entry is verified to exist.

    *source*: 'db' reads zotero.sqlite, 'api' the local read-only API, 'auto'
    tries the database and falls back to the API when Zotero holds the lock --
    which is precisely when the API is up.
    """
    by_citekey: dict[str, list[tuple]] | None = None
    if source in ("auto", "db"):
        try:
            conn, scratch = open_readonly(Path(db))
        except RuntimeError:
            if source == "db":
                raise
            conn = scratch = None
        if conn is not None:
            try:
                by_citekey = collect_from_db(conn, library_id_for_group(conn, group_id))
                used = "database"
            finally:
                conn.close()
                if scratch:
                    shutil.rmtree(scratch.parent, ignore_errors=True)
    if by_citekey is None:
        by_citekey = collect_from_api(api_base, group_id)
        used = "local API"
    print(f"source   : {used}", file=sys.stderr)

    data_dir = Path(data_dir)
    papers: dict[str, dict] = {}
    issues: list[dict] = []

    for citekey in sorted(by_citekey):
        resolved: list[Resolved] = []
        for key, mode, path in by_citekey[citekey]:
            got, reason = resolve(data_dir, key, mode, path)
            if got:
                resolved.append(got)
            else:
                issues.append({"citekey": citekey, "zotero_key": key,
                               "pdf": path or "", "reason": reason})
        if not resolved:
            continue
        winner, losers = pick(citekey, resolved)
        papers[citekey] = {"pdf": winner.rel, "zotero_key": winner.zotero_key,
                           "bytes": winner.size}
        issues.extend({"citekey": citekey, "zotero_key": l.zotero_key,
                       "pdf": l.rel, "reason": "duplicate-loser"} for l in losers)

    manifest = {
        "built": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "library": group_id,
        "data_dir": portable(data_dir),
        "count": len(papers),
        "papers": papers,
    }
    return manifest, issues


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    ap.add_argument("--group-id", type=int, default=DEFAULT_GROUP_ID)
    ap.add_argument("--out", type=Path, default=None,
                    help="manifest path (default: bio_toolkit's corpus_manifest_path())")
    ap.add_argument("--source", choices=("auto", "db", "api"), default="auto",
                    help="auto (default): database, falling back to the local API")
    ap.add_argument("--dry-run", action="store_true", help="report, write nothing")
    args = ap.parse_args(argv)

    out = args.out
    if out is None:
        from bio_toolkit.util.cache import corpus_manifest_path
        out = corpus_manifest_path()

    manifest, issues = build(args.db, args.data_dir, group_id=args.group_id,
                             source=args.source)

    by_reason: dict[str, int] = {}
    for i in issues:
        by_reason[i["reason"]] = by_reason.get(i["reason"], 0) + 1

    print(f"data dir : {manifest['data_dir']}")
    print(f"papers   : {manifest['count']}")
    total = sum(p["bytes"] for p in manifest["papers"].values())
    print(f"bytes    : {total / 2**30:.2f} GB")
    for reason, n in sorted(by_reason.items()):
        print(f"  {reason:<22} {n:>6}")

    if args.dry_run:
        print("\n(dry run -- nothing written)")
        return 0

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    issues_path = out.with_name("manifest_issues.csv")
    with issues_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["citekey", "zotero_key", "pdf", "reason"])
        w.writeheader()
        w.writerows(issues)
    print(f"\nwrote {out}")
    print(f"wrote {issues_path}  ({len(issues)} rows)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

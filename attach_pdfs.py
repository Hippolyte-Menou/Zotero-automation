#!/usr/bin/env python3
"""Attach PDFs from a staging directory to the Zotero items that lack them.

Replaces the hand-run attach_pdfs.js, which had to be pasted into Zotero's
Run-JavaScript console and batched by hand with a LIMIT.

The gap set is "citekeys with no *resolvable* PDF" -- not "no PDF child". The
library holds attachment rows whose file never landed anywhere (no local file,
no storage folder, no storageHash), and an item like that has a child but no
bytes. Keying on the child alone would silently skip them.

Attachments go through Zotero desktop's local API (Zotero 10+,
bio_toolkit.clients.zotero_local): the PDF lands only in the local storage/, which
OneDrive shares between machines. Nothing is uploaded to zotero.org (no paid
storage; file syncing is off). Zotero must be running with "Allow other applications
on this computer to communicate with Zotero" ticked, and a local key must exist
(bio_toolkit.config.zotero_local_api_key()). There is no upload fallback.

Design: lab/docs/superpowers/specs/2026-08-20-corpus-single-source-design.md
"""

from __future__ import annotations

import argparse
import csv
import sys
from dataclasses import dataclass
from pathlib import Path

import build_manifest as bm

PDF_MAGIC = b"%PDF-"


@dataclass(frozen=True)
class Work:
    citekey: str
    parent_key: str
    path: Path


def item_keys_by_citekey(conn, library_id: int, field_id: int) -> dict[str, list[str]]:
    """citekey -> [item key, ...]. A citekey can sit on more than one item (297 do)."""
    out: dict[str, list[str]] = {}
    for key, citekey in conn.execute(
        "select i.key, v.value from itemData d "
        "join itemDataValues v on v.valueID = d.valueID "
        "join items i on i.itemID = d.itemID "
        "where d.fieldID = ? and i.libraryID = ?",
        (field_id, library_id),
    ):
        out.setdefault(citekey, []).append(key)
    return {k: sorted(v) for k, v in out.items()}


def classify(path: Path) -> str:
    """'ok' | 'empty-file' | 'unreadable' | 'invalid-pdf'.

    'unreadable' is its own answer because the corpus lives on OneDrive: an
    online-only placeholder raises OSError(EINVAL) when the sync client is not
    running, and reporting that as a corrupt PDF would be a lie that costs real
    papers. A file we cannot read is a file we must not conclude anything about.
    """
    try:
        if path.stat().st_size == 0:
            return "empty-file"
        with path.open("rb") as fh:
            head = fh.read(len(PDF_MAGIC))
    except OSError:
        return "unreadable"
    return "ok" if head == PDF_MAGIC else "invalid-pdf"


def plan(source: Path, resolvable: set[str], keys: dict[str, list[str]]):
    """Return (worklist, skipped). Pure: no database, no network, no uploads."""
    work: list[Work] = []
    skipped: list[dict] = []
    for pdf in sorted(source.glob("*.pdf")):
        citekey = pdf.stem
        if citekey in resolvable:
            continue                      # Zotero already has usable bytes
        candidates = keys.get(citekey)
        if not candidates:
            skipped.append({"citekey": citekey, "parent_key": "", "file": pdf.name,
                            "status": "no-item"})
        elif len(candidates) > 1:
            # Attaching to the wrong twin is worse than not attaching.
            skipped.append({"citekey": citekey, "parent_key": "|".join(candidates),
                            "file": pdf.name, "status": "ambiguous-parent"})
        else:
            verdict = classify(pdf)
            if verdict == "ok":
                work.append(Work(citekey, candidates[0], pdf))
            else:
                skipped.append({"citekey": citekey, "parent_key": candidates[0],
                                "file": pdf.name, "status": verdict})
    return work, skipped


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", type=Path, required=True)
    ap.add_argument("--db", type=Path, default=bm.DEFAULT_DB)
    ap.add_argument("--data-dir", type=Path, default=bm.DEFAULT_DATA_DIR)
    ap.add_argument("--group-id", type=int, default=bm.DEFAULT_GROUP_ID)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--report", type=Path, default=Path("attach_report.csv"))
    args = ap.parse_args(argv)

    manifest, _ = bm.build(args.db, args.data_dir, group_id=args.group_id)
    conn, scratch = bm.open_readonly(args.db)
    try:
        library_id = bm.library_id_for_group(conn, args.group_id)
        keys = item_keys_by_citekey(conn, library_id, bm.citekey_field_id(conn))
    finally:
        conn.close()

    work, skipped = plan(args.source, set(manifest["papers"]), keys)
    if args.limit is not None:
        work = work[: args.limit]

    print(f"resolvable already : {manifest['count']}")
    print(f"to attach          : {len(work)}")
    for status in ("no-item", "ambiguous-parent", "empty-file",
                   "unreadable", "invalid-pdf"):
        n = sum(1 for s in skipped if s["status"] == status)
        if n:
            print(f"  skipped {status:<18} {n:>5}")

    if args.dry_run:
        for w in work[:20]:
            print(f"   {w.citekey:<28} -> {w.parent_key}  ({w.path.name})")
        if len(work) > 20:
            print(f"   ... and {len(work) - 20} more")
        print("\n(dry run -- nothing attached)")
        return 0

    from bio_toolkit.clients.zotero_local import LocalZotero

    local = LocalZotero.connect(group_id=args.group_id)
    if local is None:
        print("Zotero's local API is not reachable (Zotero closed, the setting off, or no local key). "
              "Nothing attached: there is no upload fallback.", file=sys.stderr)
        return 2

    rows = list(skipped)
    failures = 0
    for i, w in enumerate(work, 1):
        try:
            local.attach_pdf(w.parent_key, w.path.read_bytes(), f"{w.citekey}.pdf")
            rows.append({"citekey": w.citekey, "parent_key": w.parent_key,
                         "file": w.path.name, "status": "attached"})
            print(f"  [{i}/{len(work)}] {w.citekey}")
        except Exception as e:                      # noqa: BLE001 - report, keep going
            failures += 1
            rows.append({"citekey": w.citekey, "parent_key": w.parent_key,
                         "file": w.path.name, "status": f"failed: {e}"})
            print(f"  [{i}/{len(work)}] {w.citekey} FAILED: {e}", file=sys.stderr)

    with args.report.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["citekey", "parent_key", "file", "status"])
        writer.writeheader()
        writer.writerows(rows)
    print(f"\nwrote {args.report}  ({len(rows)} rows, {failures} failed)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

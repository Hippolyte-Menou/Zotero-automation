#!/usr/bin/env python3
"""Move mirror PDFs that Zotero has no record of into a triage folder.

An orphan is a file in the mirror whose citekey matches no item in the group
library at all -- not a paper Zotero is missing bytes for (that is attach_pdfs.py's
job), but one Zotero has never heard of. Deleting the mirror would destroy them,
so they are parked rather than dropped, with a CSV saying what each one is.

Moves, never copies: a rename within a volume needs no file content, so this works
on OneDrive placeholders that have not been hydrated.

Design: lab/docs/superpowers/specs/2026-08-20-corpus-single-source-design.md
"""

from __future__ import annotations

import argparse
import csv
import shutil
import sys
from pathlib import Path

import build_manifest as bm

FRONTMATTER_KEYS = ("title", "doi", "year")


def group_citekeys(db: Path, group_id: int, source: str = "auto",
                   api_base: str = bm.LOCAL_API) -> set[str]:
    """Every citekey in the group, whether or not it has a PDF.

    Must include metadata-only items: a paper Zotero knows but holds no bytes for
    is emphatically not an orphan, and parking it would hide a real gap.

    Same source switch as the manifest builder -- the database when it is
    readable, the local API when Zotero holds the lock.
    """
    if source in ("auto", "db"):
        try:
            conn, scratch = bm.open_readonly(db)
        except RuntimeError:
            if source == "db":
                raise
            conn = scratch = None
        if conn is not None:
            try:
                library_id = bm.library_id_for_group(conn, group_id)
                return set(bm._citekeys(conn, library_id, bm.citekey_field_id(conn)).values())
            finally:
                conn.close()
                if scratch:
                    shutil.rmtree(scratch.parent, ignore_errors=True)
    return set(bm.collect_from_api(api_base, group_id))


def describe(citekey: str, mds_dir: Path) -> dict:
    """Pull what we can from the converted markdown, so triage has something to go on."""
    out = {k: "" for k in FRONTMATTER_KEYS}
    md = mds_dir / f"{citekey}.md"
    try:
        with md.open("r", encoding="utf-8", errors="replace") as fh:
            if fh.readline().strip() != "---":
                return out
            for line in fh:
                if line.strip() == "---":
                    break
                key, _, value = line.partition(":")
                if key.strip() in out:
                    out[key.strip()] = value.strip().strip('"')
    except OSError:
        pass          # no markdown, or an unhydrated placeholder -- not fatal
    return out


def find_orphans(source: Path, known: set[str]) -> list[Path]:
    return sorted(p for p in source.glob("*.pdf") if p.stem not in known)


def main(argv: list[str] | None = None) -> int:
    from bio_toolkit.util.cache import md_corpus_dir, orphans_dir

    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", type=Path, required=True)
    ap.add_argument("--dest", type=Path, default=None, help="default: orphans_dir()")
    ap.add_argument("--db", type=Path, default=bm.DEFAULT_DB)
    ap.add_argument("--group-id", type=int, default=bm.DEFAULT_GROUP_ID)
    ap.add_argument("--read-from", choices=("auto", "db", "api"), default="auto",
                    dest="read_from",
                    help="where to read the citekey list: auto (default) tries the "
                         "database and falls back to Zotero's local API")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    dest = args.dest or orphans_dir()
    known = group_citekeys(args.db, args.group_id, source=args.read_from)
    orphans = find_orphans(args.source, known)

    print(f"group citekeys : {len(known)}")
    print(f"mirror files   : {sum(1 for _ in args.source.glob('*.pdf'))}")
    print(f"orphans        : {len(orphans)}")
    if args.dry_run:
        for p in orphans[:15]:
            print(f"   {p.name}")
        if len(orphans) > 15:
            print(f"   ... and {len(orphans) - 15} more")
        print("\n(dry run -- nothing moved)")
        return 0

    dest.mkdir(parents=True, exist_ok=True)
    mds = md_corpus_dir()
    rows, moved, failed = [], 0, 0
    for pdf in orphans:
        row = {"citekey": pdf.stem, "bytes": "", "status": "", **{k: "" for k in FRONTMATTER_KEYS}}
        try:
            row["bytes"] = pdf.stat().st_size
        except OSError:
            pass
        row.update(describe(pdf.stem, mds))
        target = dest / pdf.name
        try:
            if target.exists():
                row["status"] = "already-parked"
            else:
                pdf.rename(target)          # same volume: a rename, no content read
                row["status"] = "moved"
                moved += 1
        except OSError as e:
            row["status"] = f"failed: {e}"
            failed += 1
        rows.append(row)

    report = dest / "orphans.csv"
    with report.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(
            fh, fieldnames=["citekey", "bytes", "status", *FRONTMATTER_KEYS])
        writer.writeheader()
        writer.writerows(rows)

    print(f"\nmoved {moved}, failed {failed}")
    print(f"wrote {report}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

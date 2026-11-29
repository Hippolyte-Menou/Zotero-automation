"""Seed a hand-curated list of papers into the Zotero group library.

Complements ``run.py`` (search-driven) for the case where a project already knows
exactly which papers the corpus is missing -- e.g. the APC-myopia axis for
dj715_myopia, which the APC search config never reaches because its
``exclude_text`` drops anything mentioning polyposis.

Input: a TSV with at least a ``doi`` and/or ``pmid`` column (extra columns ignored).
Every row is looked up on OpenAlex (by DOI first, PMID fallback), de-duplicated
against the library (active + trashed, by DOI and PMID), and -- in write mode only --
added with ``add_papers`` under a collection, gene tag and ``source:seed`` tag, so
``fetch_pdfs.py --tag source:seed`` can pick the items up next.

    python seed_papers.py --tsv ../dj715_myopia/out/APC_facts_seed_papers.tsv --gene APC --dry-run
    python seed_papers.py --tsv ... --gene APC --collection APC        # WRITES to the group library

``--dry-run`` (default when neither --dry-run nor --write is given) touches only
OpenAlex. ``--write`` is required to reach Zotero.
"""
from __future__ import annotations

import argparse
import csv
import logging
import sys
from pathlib import Path

from genebot.runtime import configure_logging, make_openalex_client, make_zotero_client

logger = logging.getLogger("seed_papers")


def read_rows(tsv: Path) -> list[dict]:
    with open(tsv, encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh, delimiter="\t"))
    if not rows or not ({"doi", "pmid"} & set(rows[0])):
        sys.exit(f"{tsv}: need a 'doi' and/or 'pmid' column")
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tsv", type=Path, required=True)
    ap.add_argument("--gene", help="gene symbol tag (e.g. APC)")
    ap.add_argument("--collection", help="Zotero collection name (created if missing); default = --gene")
    ap.add_argument("--tag", action="append", default=[], help="extra tag(s)")
    ap.add_argument("--source-tag", default="source:seed")
    ap.add_argument("--tier", action="append", default=[], help="only rows whose 'tier' column is in this set")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="resolve on OpenAlex only (default)")
    g.add_argument("--write", action="store_true", help="add the resolved records to the group library")
    args = ap.parse_args()
    configure_logging("seed" if args.write else None)

    rows = read_rows(args.tsv)
    if args.tier:
        rows = [r for r in rows if r.get("tier") in set(args.tier)]
    dois = [r["doi"].strip().lower() for r in rows if r.get("doi", "").strip()]
    pmids = [r["pmid"].strip() for r in rows if r.get("pmid", "").strip() and not r.get("doi", "").strip()]
    logger.info("%d rows: %d with DOI, %d PMID-only", len(rows), len(dois), len(pmids))

    oa = make_openalex_client()
    works = oa.fetch_works_by_dois(dois) if dois else []
    if pmids:
        works += oa.fetch_works_by_pmids(pmids)
    records = [oa.work_to_record(w) for w in works]
    got_doi = {(r.get("doi") or "").lower() for r in records}
    got_pmid = {str(r.get("pmid") or "") for r in records}
    missing = [r for r in rows if r.get("doi", "").strip().lower() not in got_doi and r.get("pmid", "").strip() not in got_pmid]
    for r in records:
        logger.info("  OpenAlex ok  %-8s %s  %s", r.get("pmid") or "-", r.get("doi") or "-", (r.get("title") or "")[:70])
    for r in missing:
        logger.warning("  NOT on OpenAlex: pmid=%s doi=%s %s", r.get("pmid"), r.get("doi"), r.get("title", "")[:60])

    if not args.write:
        logger.info("dry run: %d resolvable / %d requested; nothing written", len(records), len(rows))
        return 0

    zot = make_zotero_client()
    base = zot.get_dedup_baseline()
    have_doi, have_pmid = base.existing_dois, base.existing_pmids
    new = [r for r in records if (r.get("doi") or "").lower() not in have_doi and str(r.get("pmid") or "") not in have_pmid]
    logger.info("%d already in library, %d new", len(records) - len(new), len(new))
    if not new:
        return 0
    coll = zot.get_or_create_collection(args.collection or args.gene) if (args.collection or args.gene) else None
    stats = zot.add_papers(new, collection_key=coll, gene_symbol=args.gene, extra_tags=args.tag or None,
                           source_tag=args.source_tag)
    logger.info("added=%s failed=%s skipped=%s", stats["added"], stats["failed"], stats["skipped_no_data"])
    return 0 if not stats["failed"] else 1


if __name__ == "__main__":
    sys.exit(main())

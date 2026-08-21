"""Unit tests for park_orphans.py. Fixture database only; no real corpus."""

import csv

import park_orphans


def _mirror(tmp_path, *stems):
    d = tmp_path / "pdfs"
    d.mkdir()
    for s in stems:
        (d / f"{s}.pdf").write_bytes(b"%PDF-1.4\n")
    return d


def test_orphan_is_a_citekey_zotero_never_heard_of(tmp_path):
    src = _mirror(tmp_path, "known_paper", "stranger")
    assert [p.stem for p in park_orphans.find_orphans(src, {"known_paper"})] == ["stranger"]


def test_a_paper_zotero_knows_but_lacks_bytes_is_not_an_orphan(tmp_path):
    """That is attach_pdfs.py's job, not this one -- parking it would hide it."""
    src = _mirror(tmp_path, "no_pdf_yet")
    assert park_orphans.find_orphans(src, {"no_pdf_yet"}) == []


def test_orphans_are_sorted(tmp_path):
    src = _mirror(tmp_path, "c_x", "a_x", "b_x")
    assert [p.stem for p in park_orphans.find_orphans(src, set())] == ["a_x", "b_x", "c_x"]


def test_describe_reads_markdown_frontmatter(tmp_path):
    mds = tmp_path / "mds"
    mds.mkdir()
    (mds / "1975_woolsey.md").write_text(
        '---\nsource-pdf: "1975_woolsey.pdf"\ntitle: "Cortical maps"\nyear: 1975\n---\n\nbody',
        encoding="utf-8")
    got = park_orphans.describe("1975_woolsey", mds)
    assert got["title"] == "Cortical maps"
    assert got["year"] == "1975"


def test_describe_tolerates_a_missing_markdown_file(tmp_path):
    assert park_orphans.describe("nope", tmp_path) == {"title": "", "doi": "", "year": ""}


def test_describe_tolerates_a_file_with_no_frontmatter(tmp_path):
    (tmp_path / "plain.md").write_text("no frontmatter here", encoding="utf-8")
    assert park_orphans.describe("plain", tmp_path)["title"] == ""


def test_dry_run_moves_nothing(tmp_path, tmp_zotero, monkeypatch, capsys):
    src = _mirror(tmp_path, "stranger")
    monkeypatch.setenv("ORPHANS_DIR", str(tmp_path / "orphans"))
    monkeypatch.setenv("MD_CORPUS_DIR", str(tmp_path / "mds"))
    park_orphans.main(["--source", str(src), "--db", str(tmp_zotero.db), "--dry-run"])
    assert (src / "stranger.pdf").exists()
    assert not (tmp_path / "orphans").exists()
    assert "dry run" in capsys.readouterr().out


def test_moves_orphans_and_writes_a_report(tmp_path, tmp_zotero, monkeypatch):
    """2001_alpha is in the fixture library; stranger is not."""
    src = _mirror(tmp_path, "2001_alpha", "stranger")
    dest = tmp_path / "orphans"
    monkeypatch.setenv("ORPHANS_DIR", str(dest))
    monkeypatch.setenv("MD_CORPUS_DIR", str(tmp_path / "mds"))

    rc = park_orphans.main(["--source", str(src), "--db", str(tmp_zotero.db)])
    assert rc == 0
    assert (dest / "stranger.pdf").is_file()
    assert (src / "stranger.pdf").exists() is False
    assert (src / "2001_alpha.pdf").is_file()          # known: left alone

    with (dest / "orphans.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert [r["citekey"] for r in rows] == ["stranger"]
    assert rows[0]["status"] == "moved"


def test_rerun_is_idempotent(tmp_path, tmp_zotero, monkeypatch):
    src = _mirror(tmp_path, "stranger")
    dest = tmp_path / "orphans"
    monkeypatch.setenv("ORPHANS_DIR", str(dest))
    monkeypatch.setenv("MD_CORPUS_DIR", str(tmp_path / "mds"))
    park_orphans.main(["--source", str(src), "--db", str(tmp_zotero.db)])
    (src / "stranger.pdf").write_bytes(b"%PDF-1.4\n")   # a second copy reappears
    park_orphans.main(["--source", str(src), "--db", str(tmp_zotero.db)])

    with (dest / "orphans.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert rows[0]["status"] == "already-parked"        # never silently overwritten

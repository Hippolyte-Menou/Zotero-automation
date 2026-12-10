"""Unit tests for attach_pdfs.py. The uploader is never exercised against Zotero."""

from pathlib import Path

import pytest

import attach_pdfs


def _src(tmp_path: Path, **files: bytes) -> Path:
    d = tmp_path / "incoming"
    d.mkdir()
    for stem, content in files.items():
        (d / f"{stem}.pdf").write_bytes(content)
    return d


PDF = b"%PDF-1.4\nbody"
NOT_PDF = b"<html>404 not found</html>"


def test_skips_citekeys_that_already_resolve(tmp_path):
    src = _src(tmp_path, a_paper=PDF)
    work, skipped = attach_pdfs.plan(src, {"a_paper"}, {"a_paper": ["KEY1"]})
    assert work == [] and skipped == []


def test_queues_a_citekey_with_no_resolvable_pdf(tmp_path):
    src = _src(tmp_path, a_paper=PDF)
    work, skipped = attach_pdfs.plan(src, set(), {"a_paper": ["KEY1"]})
    assert len(work) == 1
    assert work[0].citekey == "a_paper" and work[0].parent_key == "KEY1"


def test_broken_attachment_still_counts_as_a_gap(tmp_path):
    """An item can have a PDF child whose file never landed. It has no bytes, so
    it is a gap -- keying on the child alone would skip it."""
    src = _src(tmp_path, ghost=PDF)
    work, _ = attach_pdfs.plan(src, set(), {"ghost": ["KEY9"]})
    assert [w.citekey for w in work] == ["ghost"]


def test_no_matching_item_is_reported_not_attached(tmp_path):
    src = _src(tmp_path, stranger=PDF)
    work, skipped = attach_pdfs.plan(src, set(), {})
    assert work == []
    assert skipped[0]["status"] == "no-item"


def test_ambiguous_parent_is_refused(tmp_path):
    """297 citekeys sit on more than one item; attaching to the wrong twin is
    worse than not attaching."""
    src = _src(tmp_path, twin=PDF)
    work, skipped = attach_pdfs.plan(src, set(), {"twin": ["KEY1", "KEY2"]})
    assert work == []
    assert skipped[0]["status"] == "ambiguous-parent"
    assert skipped[0]["parent_key"] == "KEY1|KEY2"


def test_non_pdf_is_refused(tmp_path):
    src = _src(tmp_path, fake=NOT_PDF)
    work, skipped = attach_pdfs.plan(src, set(), {"fake": ["KEY1"]})
    assert work == []
    assert skipped[0]["status"] == "invalid-pdf"


def test_empty_file_is_its_own_status(tmp_path):
    src = _src(tmp_path, stub=b"")
    work, skipped = attach_pdfs.plan(src, set(), {"stub": ["KEY1"]})
    assert work == []
    assert skipped[0]["status"] == "empty-file"


def test_unreadable_is_not_reported_as_invalid(tmp_path, monkeypatch):
    """OneDrive online-only placeholders raise OSError. Calling that 'invalid-pdf'
    would discard real papers -- the corpus is full of such placeholders."""
    src = _src(tmp_path, cloudy=PDF)
    real_open = Path.open

    def boom(self, *a, **k):
        if self.name == "cloudy.pdf":
            raise OSError(22, "Invalid argument")
        return real_open(self, *a, **k)

    monkeypatch.setattr(Path, "open", boom)
    work, skipped = attach_pdfs.plan(src, set(), {"cloudy": ["KEY1"]})
    assert work == []
    assert skipped[0]["status"] == "unreadable"


def test_plan_is_sorted_and_stable(tmp_path):
    src = _src(tmp_path, c_paper=PDF, a_paper=PDF, b_paper=PDF)
    keys = {k: [f"K{k}"] for k in ("a_paper", "b_paper", "c_paper")}
    work, _ = attach_pdfs.plan(src, set(), keys)
    assert [w.citekey for w in work] == ["a_paper", "b_paper", "c_paper"]


def test_idempotent_once_the_manifest_sees_the_file(tmp_path):
    """Second run: the citekey now resolves, so the worklist empties."""
    src = _src(tmp_path, a_paper=PDF)
    keys = {"a_paper": ["KEY1"]}
    first, _ = attach_pdfs.plan(src, set(), keys)
    second, _ = attach_pdfs.plan(src, {"a_paper"}, keys)
    assert len(first) == 1 and second == []


def test_classify_handles_missing_file(tmp_path):
    assert attach_pdfs.classify(tmp_path / "nope.pdf") == "unreadable"


# -- the CLI's write path, with Zotero's local API mocked --------------------

def test_dry_run_uploads_nothing(tmp_path, tmp_zotero, capsys):
    src = _src(tmp_path, brand_new=PDF)
    rc = attach_pdfs.main(["--source", str(src), "--db", str(tmp_zotero.db),
                           "--data-dir", str(tmp_zotero.data_dir), "--dry-run"])
    assert rc == 0
    assert "dry run" in capsys.readouterr().out


def test_dry_run_reports_the_real_fixture_gaps(tmp_path, tmp_zotero, capsys):
    """2006_zeta has a broken attachment; a file for it must show as attachable."""
    src = _src(tmp_path, **{"2006_zeta": PDF})
    attach_pdfs.main(["--source", str(src), "--db", str(tmp_zotero.db),
                      "--data-dir", str(tmp_zotero.data_dir), "--dry-run"])
    out = capsys.readouterr().out
    assert "to attach          : 1" in out


class _FakeLocal:
    def __init__(self):
        self.attached = []

    def attach_pdf(self, parent_key, data, filename):
        self.attached.append((parent_key, filename, data))
        return "NEWATT01"


def test_write_attaches_through_the_local_api(tmp_path, tmp_zotero, monkeypatch):
    from bio_toolkit.clients import zotero_local
    fake = _FakeLocal()
    monkeypatch.setattr(zotero_local.LocalZotero, "connect", classmethod(lambda cls, *a, **k: fake))
    src = _src(tmp_path, **{"2006_zeta": PDF})
    rc = attach_pdfs.main(["--source", str(src), "--db", str(tmp_zotero.db), "--data-dir", str(tmp_zotero.data_dir),
                           "--report", str(tmp_path / "r.csv")])
    assert rc == 0 and [(f, d) for _, f, d in fake.attached] == [("2006_zeta.pdf", PDF)]
    assert "attached" in (tmp_path / "r.csv").read_text(encoding="utf-8")


def test_write_refuses_without_the_local_api_and_never_uploads(tmp_path, tmp_zotero, monkeypatch, capsys):
    from bio_toolkit.clients import zotero_local
    monkeypatch.setattr(zotero_local.LocalZotero, "connect", classmethod(lambda cls, *a, **k: None))
    import pyzotero.zotero as pyz
    monkeypatch.setattr(pyz.Zotero, "attachment_simple", lambda *a, **k: (_ for _ in ()).throw(AssertionError("upload")))
    src = _src(tmp_path, **{"2006_zeta": PDF})
    rc = attach_pdfs.main(["--source", str(src), "--db", str(tmp_zotero.db), "--data-dir", str(tmp_zotero.data_dir),
                           "--report", str(tmp_path / "r.csv")])
    assert rc == 2 and "no upload fallback" in capsys.readouterr().err

"""Unit tests for build_manifest.py. Fixture database only -- never the real library."""

import pytest

import build_manifest
from tests.conftest import GROUP_ID


def _build(z, **kw):
    return build_manifest.build(z.db, z.data_dir, group_id=GROUP_ID, **kw)


# -- field / library resolution ----------------------------------------------

def test_resolves_citekey_field_by_name_not_by_id(tmp_zotero):
    """The fixture puts citationKey at 42 and a decoy at 9. Hardcoding 9 fails here."""
    manifest, _ = _build(tmp_zotero)
    assert "2001_alpha" in manifest["papers"]


def test_unknown_group_is_an_error(tmp_zotero):
    with pytest.raises(RuntimeError, match="group 999"):
        build_manifest.build(tmp_zotero.db, tmp_zotero.data_dir, group_id=999)


def test_other_libraries_are_excluded(tmp_zotero):
    manifest, _ = _build(tmp_zotero)
    assert "2008_theta" not in manifest["papers"]


# -- the selection rule ------------------------------------------------------

def test_stem_match_beats_link_mode_and_size(tmp_zotero):
    manifest, _ = _build(tmp_zotero)
    assert manifest["papers"]["2002_beta"]["pdf"].endswith("2002_beta.pdf")


def test_largest_wins_when_no_stem_match(tmp_zotero):
    manifest, _ = _build(tmp_zotero)
    assert manifest["papers"]["2003_gamma"]["pdf"].endswith("big.pdf")


def test_losers_are_reported_with_a_reason(tmp_zotero):
    _, issues = _build(tmp_zotero)
    losers = [i for i in issues if i["citekey"] == "2003_gamma"]
    assert len(losers) == 1
    assert losers[0]["reason"] == "duplicate-loser"
    assert losers[0]["pdf"].endswith("small.pdf")


# -- degenerate rows ---------------------------------------------------------

def test_null_path_falls_back_to_directory_scan(tmp_zotero):
    manifest, _ = _build(tmp_zotero)
    assert manifest["papers"]["2004_delta"]["pdf"].endswith("whatever.pdf")


def test_metadata_only_item_is_absent(tmp_zotero):
    manifest, _ = _build(tmp_zotero)
    assert "2005_epsilon" not in manifest["papers"]


def test_missing_file_is_excluded_and_reported(tmp_zotero):
    """A manifest entry that does not resolve is worse than no entry at all."""
    manifest, issues = _build(tmp_zotero)
    assert "2006_zeta" not in manifest["papers"]
    assert any(i["citekey"] == "2006_zeta" and i["reason"] == "missing-file" for i in issues)


def test_linked_url_is_not_a_stored_file(tmp_zotero):
    manifest, issues = _build(tmp_zotero)
    assert "2007_eta" not in manifest["papers"]
    assert any(i["citekey"] == "2007_eta" and i["reason"] == "not-stored" for i in issues)


# -- manifest shape ----------------------------------------------------------

def test_paths_are_relative_to_data_dir(tmp_zotero):
    """Relative to data_dir, not to the Genetics root: the data dir lives outside
    the workspace until the migration moves it, and must survive that move."""
    manifest, _ = _build(tmp_zotero)
    rel = manifest["papers"]["2001_alpha"]["pdf"]
    assert not rel.startswith("/") and ":" not in rel
    assert (tmp_zotero.data_dir / rel).is_file()


def test_records_data_dir_and_count(tmp_zotero):
    manifest, _ = _build(tmp_zotero)
    assert manifest["data_dir"] == tmp_zotero.data_dir.as_posix()
    assert manifest["count"] == len(manifest["papers"]) == 4
    assert manifest["library"] == GROUP_ID


def test_entries_carry_key_and_size(tmp_zotero):
    manifest, _ = _build(tmp_zotero)
    e = manifest["papers"]["2001_alpha"]
    assert e["zotero_key"] == "AAAAAAAA"
    assert e["bytes"] > 0


def test_build_is_deterministic(tmp_zotero):
    a, _ = _build(tmp_zotero)
    b, _ = _build(tmp_zotero)
    assert a["papers"] == b["papers"]
    assert list(a["papers"]) == sorted(a["papers"])


# -- the local-API source ----------------------------------------------------

def _api(key, itype, **data):
    return {"key": key, "data": {"itemType": itype, **data}}


def test_api_reconstructs_the_storage_path():
    """The API reports a filename; resolve() expects a 'storage:' path."""
    got = build_manifest.collect_from_api("", 0, items=[
        _api("PARENT01", "journalArticle", citationKey="2001_alpha"),
        _api("ATT00001", "attachment", parentItem="PARENT01",
             contentType="application/pdf", linkMode="imported_file",
             filename="2001_alpha.pdf"),
    ])
    assert got["2001_alpha"] == [("ATT00001", 0, "storage:2001_alpha.pdf")]


def test_api_ignores_non_pdf_and_parentless_attachments():
    got = build_manifest.collect_from_api("", 0, items=[
        _api("PARENT01", "journalArticle", citationKey="2001_alpha"),
        _api("ATT00001", "attachment", parentItem="PARENT01",
             contentType="text/html", linkMode="imported_url", filename="x.html"),
        _api("ATT00002", "attachment", contentType="application/pdf",
             linkMode="imported_file", filename="orphaned.pdf"),
    ])
    assert got["2001_alpha"] == []


def test_api_linked_url_carries_no_storage_path():
    got = build_manifest.collect_from_api("", 0, items=[
        _api("PARENT01", "journalArticle", citationKey="2001_alpha"),
        _api("ATT00001", "attachment", parentItem="PARENT01",
             contentType="application/pdf", linkMode="linked_url"),
    ])
    assert got["2001_alpha"] == [("ATT00001", 3, None)]


def test_api_item_without_citekey_is_skipped():
    got = build_manifest.collect_from_api("", 0, items=[
        _api("PARENT01", "journalArticle", title="no citekey here"),
    ])
    assert got == {}


def test_both_sources_agree_on_shape(tmp_zotero):
    """collect_from_db and collect_from_api must be interchangeable."""
    conn, _ = build_manifest.open_readonly(tmp_zotero.db)
    db_shape = build_manifest.collect_from_db(
        conn, build_manifest.library_id_for_group(conn, GROUP_ID))
    conn.close()
    api_shape = build_manifest.collect_from_api("", 0, items=[
        _api("P1", "journalArticle", citationKey="2001_alpha"),
        _api("AAAAAAAA", "attachment", parentItem="P1",
             contentType="application/pdf", linkMode="imported_file",
             filename="2001_alpha.pdf"),
    ])
    assert db_shape["2001_alpha"] == api_shape["2001_alpha"]


def test_data_dir_inside_root_is_recorded_relative(tmp_path, monkeypatch):
    monkeypatch.setenv("GENETICS_ROOT", str(tmp_path))
    assert build_manifest.portable(tmp_path / "zotero") == "zotero"


def test_data_dir_outside_root_stays_absolute(tmp_path, monkeypatch):
    monkeypatch.setenv("GENETICS_ROOT", str(tmp_path / "root"))
    elsewhere = tmp_path / "elsewhere"
    assert build_manifest.portable(elsewhere) == elsewhere.as_posix()

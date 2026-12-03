from __future__ import annotations

import os
from pathlib import Path

import pytest

from scripts.ledger import link_inventory as li


def write_tsv(path: Path, rows: list[dict[str, str]]) -> None:
    li.write_inventory(path, rows)


def read_tsv(path: Path) -> list[dict[str, str]]:
    return li.read_inventory(path)


def test_doi_of_hosts():
    assert li.doi_of("https://doi.org/10.1000/xyz") == ("10.1000/xyz", "doi")
    assert li.doi_of("https://dx.doi.org/10.1000/xyz") == ("10.1000/xyz", "doi")
    assert li.doi_of("https://www.aeaweb.org/articles?id=10.1257/aer.20161163") == (
        "10.1257/aer.20161163",
        "doi-in-url",
    )
    assert li.doi_of("https://onlinelibrary.wiley.com/doi/abs/10.1111/j.1468-0297.2008.02219.x") == (
        "10.1111/j.1468-0297.2008.02219.x",
        "doi-in-url",
    )
    assert li.doi_of("https://journals.sagepub.com/doi/full/10.1177/0003122414530636") == (
        "10.1177/0003122414530636",
        "doi-in-url",
    )
    assert li.doi_of("https://www.journals.uchicago.edu/doi/pdf/10.1086/590674") == (
        "10.1086/590674",
        "doi-in-url",
    )
    assert li.doi_of("https://www.journals.uchicago.edu/doi/epdf/10.1086/590674") == (
        "10.1086/590674",
        "doi-in-url",
    )
    assert li.doi_of("https://example.com/not-a-doi") is None


def test_doi_of_parentheses_and_decoding():
    doi, method = li.doi_of("https://doi.org/10.1016/S2215-0366(17)30159-1")
    assert method == "doi"
    assert doi == "10.1016/S2215-0366(17)30159-1"
    doi2, method2 = li.doi_of("https://doi.org/10.1000%2Fabc%281%29")
    assert method2 == "doi"
    assert doi2 == "10.1000/abc(1)"


def test_check_doi_ok(monkeypatch):
    calls = []

    def fake_get_json(url, timeout):
        calls.append(url)
        if "api.crossref.org" in url:
            return {"message": {"title": ["My Title"]}}
        if "doi.org/api/handles/" in url:
            return {"responseCode": 1}
        return None

    monkeypatch.setattr(li, "_get_json", fake_get_json)
    monkeypatch.setattr(li, "_get", lambda url, timeout: 200)
    status, method, title = li.check("https://doi.org/10.1000/xyz", 15)
    assert (status, method, title) == ("doi_ok", "doi", "My Title")


def test_check_doi_dead(monkeypatch):
    monkeypatch.setattr(li, "_get_json", lambda url, timeout: {"responseCode": 100})
    monkeypatch.setattr(li, "_get", lambda url, timeout: pytest.fail("should not http"))
    status, method, title = li.check("https://doi.org/10.1000/missing", 15)
    assert (status, method, title) == ("dead", "doi", "")


def test_check_doi_json_none_falls_through(monkeypatch):
    monkeypatch.setattr(li, "_get_json", lambda url, timeout: None)
    monkeypatch.setattr(li, "_get", lambda url, timeout: 200)
    status, method, title = li.check("https://doi.org/10.1000/xyz", 15)
    assert (status, method, title) == ("ok", "http", "")


def test_check_doi_other_code_falls_through(monkeypatch):
    monkeypatch.setattr(li, "_get_json", lambda url, timeout: {"responseCode": 2})
    monkeypatch.setattr(li, "_get", lambda url, timeout: 404)
    status, method, title = li.check("https://doi.org/10.1000/xyz", 15)
    assert (status, method, title) == ("dead", "http", "")


def test_check_http_branches(monkeypatch):
    monkeypatch.setattr(li, "doi_of", lambda url: None)
    cases = [
        (200, "ok"),
        (301, "ok"),
        (399, "ok"),
        (404, "dead"),
        (410, "dead"),
        (401, "needs_check"),
        (403, "needs_check"),
        (429, "needs_check"),
        (500, "needs_check"),
        (0, "needs_check"),
        (-1, "needs_check"),
    ]
    for code, expected in cases:
        monkeypatch.setattr(li, "_get", lambda url, timeout, c=code: c)
        status, method, title = li.check("https://example.com/x", 15)
        assert (status, method, title) == (expected, "http", ""), code


def test_update_adds_new(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "a.mdx").write_text("[x](https://example.com/new)", encoding="utf-8")
    inv = tmp_path / "inv.tsv"

    monkeypatch.setattr(li, "check", lambda url, timeout: ("ok", "http", ""))
    rc = li.main(["update", "--inventory", str(inv), "--docs", str(docs), "--today", "2026-01-01"])
    assert rc == 0
    rows = read_tsv(inv)
    assert len(rows) == 1
    r = rows[0]
    assert r["url"] == "https://example.com/new"
    assert r["status"] == "ok"
    assert r["first_seen"] == "2026-01-01"
    assert r["checked_on"] == "2026-01-01"
    assert r["pages"] == "a.mdx"


def test_update_keeps_human_ok(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "a.md").write_text("[x](https://example.com/h)", encoding="utf-8")
    inv = tmp_path / "inv.tsv"
    write_tsv(inv, [{
        "url": "https://example.com/h", "status": "human_ok", "checked_on": "2020-01-01",
        "method": "human", "title": "", "pages": "", "first_seen": "2020-01-01", "note": "n",
    }])
    monkeypatch.setattr(li, "check", lambda url, timeout: (_ for _ in ()).throw(AssertionError("no recheck")))
    rc = li.main(["update", "--inventory", str(inv), "--docs", str(docs), "--today", "2026-01-01"])
    assert rc == 0
    rows = read_tsv(inv)
    assert rows[0]["status"] == "human_ok"
    assert rows[0]["checked_on"] == "2020-01-01"
    assert rows[0]["pages"] == "a.md"


def test_update_rechecks_needs_check(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "a.mdx").write_text("[x](https://example.com/nc)", encoding="utf-8")
    inv = tmp_path / "inv.tsv"
    write_tsv(inv, [{
        "url": "https://example.com/nc", "status": "needs_check", "checked_on": "2026-01-01",
        "method": "http", "title": "", "pages": "a.mdx", "first_seen": "2026-01-01", "note": "",
    }])
    monkeypatch.setattr(li, "check", lambda url, timeout: ("ok", "http", ""))
    rc = li.main(["update", "--inventory", str(inv), "--docs", str(docs), "--today", "2026-01-02"])
    assert rc == 0
    rows = read_tsv(inv)
    assert rows[0]["status"] == "ok"
    assert rows[0]["checked_on"] == "2026-01-02"


def test_update_skips_fresh_ok(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "a.mdx").write_text("[x](https://example.com/ok)", encoding="utf-8")
    inv = tmp_path / "inv.tsv"
    write_tsv(inv, [{
        "url": "https://example.com/ok", "status": "ok", "checked_on": "2026-01-01",
        "method": "http", "title": "t", "pages": "a.mdx", "first_seen": "2025-01-01", "note": "",
    }])
    monkeypatch.setattr(li, "check", lambda url, timeout: (_ for _ in ()).throw(AssertionError("no recheck")))
    rc = li.main(["update", "--inventory", str(inv), "--docs", str(docs), "--today", "2026-06-01", "--recheck-days", "365"])
    assert rc == 0
    rows = read_tsv(inv)
    assert rows[0]["status"] == "ok"
    assert rows[0]["checked_on"] == "2026-01-01"


def test_update_keeps_removed_url_with_empty_pages(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "a.mdx").write_text("no links", encoding="utf-8")
    inv = tmp_path / "inv.tsv"
    write_tsv(inv, [{
        "url": "https://example.com/old", "status": "ok", "checked_on": "2026-01-01",
        "method": "http", "title": "", "pages": "old.mdx", "first_seen": "2025-01-01", "note": "",
    }])
    monkeypatch.setattr(li, "check", lambda url, timeout: (_ for _ in ()).throw(AssertionError("no recheck")))
    rc = li.main(["update", "--inventory", str(inv), "--docs", str(docs), "--today", "2026-01-02"])
    assert rc == 0
    rows = read_tsv(inv)
    assert rows[0]["url"] == "https://example.com/old"
    assert rows[0]["pages"] == ""


def test_mark_unknown_url_exits_2_and_leaves_file(tmp_path):
    inv = tmp_path / "inv.tsv"
    write_tsv(inv, [{
        "url": "https://example.com/known", "status": "ok", "checked_on": "2026-01-01",
        "method": "http", "title": "", "pages": "a.mdx", "first_seen": "2026-01-01", "note": "",
    }])
    before = inv.read_bytes()
    with pytest.raises(SystemExit) as excinfo:
        li.main(["mark", "--inventory", str(inv), "--status", "human_ok", "--today", "2026-01-02", "https://example.com/unknown"])
    assert excinfo.value.code == 2
    after = inv.read_bytes()
    assert after == before


def test_todo_grouping_and_new_since(tmp_path, capsys):
    inv = tmp_path / "inv.tsv"
    write_tsv(inv, [
        {"url": "https://b.com", "status": "needs_check", "checked_on": "2026-01-01", "method": "http", "title": "B", "pages": "z.mdx,a.mdx", "first_seen": "2026-01-01", "note": ""},
        {"url": "https://a.com", "status": "dead", "checked_on": "2026-01-01", "method": "http", "title": "", "pages": "a.mdx", "first_seen": "2026-01-01", "note": ""},
        {"url": "https://c.com", "status": "ok", "checked_on": "2026-01-01", "method": "http", "title": "", "pages": "a.mdx", "first_seen": "2026-01-01", "note": ""},
        {"url": "https://d.com", "status": "dead", "checked_on": "2026-01-01", "method": "http", "title": "D", "pages": "", "first_seen": "2026-01-01", "note": ""},
    ])
    rc = li.main(["todo", "--inventory", str(inv)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "## a.mdx" in out
    assert "## z.mdx" not in out  # first page is a.mdx for b.com? pages sorted, first is a.mdx
    # b.com first page is a.mdx, a.com first is a.mdx -> same group
    assert "- [ ] dead https://a.com" in out
    assert "- [ ] needs_check https://b.com (B)" in out
    assert "https://c.com" not in out
    assert "https://d.com" not in out

    ns = tmp_path / "ns.tsv"
    write_tsv(ns, [{"url": "https://a.com", "status": "dead", "checked_on": "2026-01-01", "method": "http", "title": "", "pages": "a.mdx", "first_seen": "2026-01-01", "note": ""}])
    rc2 = li.main(["todo", "--inventory", str(inv), "--new-since", str(ns)])
    assert rc2 == 0
    out2 = capsys.readouterr().out
    assert "https://a.com" not in out2
    assert "https://b.com" in out2


def test_tsv_round_trip(tmp_path):
    inv = tmp_path / "inv.tsv"
    rows = [{
        "url": "https://example.com/a\tb\nc",
        "status": "ok",
        "checked_on": "2026-01-01",
        "method": "http",
        "title": "ti\ttle",
        "pages": "a.mdx,b.mdx",
        "first_seen": "2026-01-01",
        "note": "no\nte",
    }]
    write_tsv(inv, rows)
    got = read_tsv(inv)
    assert got[0]["url"] == "https://example.com/a b c"
    assert got[0]["title"] == "ti tle"
    assert got[0]["note"] == "no te"

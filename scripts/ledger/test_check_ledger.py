from __future__ import annotations

from pathlib import Path

import pytest

from scripts.ledger import check_links as check_links_mod
from scripts.ledger.check_ledger import (
    LedgerError,
    check,
    load_ledger,
    partial_list,
    scan_markers,
)


def row(**overrides):
    base = {
        "id": "P-01",
        "topic": "P",
        "claim": "Test claim",
        "target": "section/page#anchor",
        "tier": "T1",
        "cite": {
            "authors": "Author",
            "year": 2024,
            "title": "Title",
            "venue": "Venue",
            "doi": "10.1000/x",
            "url": "",
        },
        "quote": "A quote",
        "verified_in": "full_text",
        "status": "VERIFIED",
        "missing": "",
        "effect": "",
        "population": "",
        "critique": [],
        "retraction_check": "checked",
        "notes": "",
    }
    base.update(overrides)
    return base


def write_ledger(tmp_path: Path, rows):
    import yaml

    path = tmp_path / "ledger.yaml"
    path.write_text(yaml.safe_dump(rows, sort_keys=False), encoding="utf-8")
    return path


def test_valid_row_loads(tmp_path):
    path = write_ledger(tmp_path, [row()])
    rows = load_ledger(path)
    assert len(rows) == 1
    assert rows[0]["id"] == "P-01"


def test_duplicate_id_rejected(tmp_path):
    path = write_ledger(tmp_path, [row(), row()])
    with pytest.raises(LedgerError) as excinfo:
        load_ledger(path)
    assert "P-01" in str(excinfo.value)


def test_topic_must_match_prefix(tmp_path):
    path = write_ledger(tmp_path, [row(id="M-01", topic="P")])
    with pytest.raises(LedgerError) as excinfo:
        load_ledger(path)
    assert str(excinfo.value)


def test_verified_requires_primary(tmp_path):
    path = write_ledger(tmp_path, [row(verified_in="none")])
    with pytest.raises(LedgerError) as excinfo:
        load_ledger(path)
    assert str(excinfo.value)


def test_verified_requires_retraction_check(tmp_path):
    path = write_ledger(tmp_path, [row(retraction_check="")])
    with pytest.raises(LedgerError) as excinfo:
        load_ledger(path)
    assert str(excinfo.value)


def test_partial_requires_missing(tmp_path):
    path = write_ledger(tmp_path, [row(status="PARTIAL", missing="")])
    with pytest.raises(LedgerError) as excinfo:
        load_ledger(path)
    assert str(excinfo.value)

    path_ok = write_ledger(tmp_path, [row(status="PARTIAL", missing="need PDF p.3")])
    rows = load_ledger(path_ok)
    assert rows[0]["status"] == "PARTIAL"


def test_contested_requires_critique(tmp_path):
    path = write_ledger(tmp_path, [row(status="CONTESTED", critique=[])])
    with pytest.raises(LedgerError) as excinfo:
        load_ledger(path)
    assert str(excinfo.value)


def test_all_violations_reported(tmp_path):
    path = write_ledger(tmp_path, [row(tier="T9", status="BOGUS")])
    with pytest.raises(LedgerError) as excinfo:
        load_ledger(path)
    err = excinfo.value
    assert len(err.errors) >= 2


def test_marker_scan_multi_id(tmp_path):
    mdx = tmp_path / "page.mdx"
    mdx.write_text("Text {/* L:P-01,S-02 */} more", encoding="utf-8")
    markers = scan_markers(tmp_path)
    assert len(markers) == 1
    assert markers[0].ids == ("P-01", "S-02")


def test_marker_unknown_id(tmp_path):
    mdx = tmp_path / "page.mdx"
    mdx.write_text("Text {/* L:P-09 */} https://doi.org/10.1000/x", encoding="utf-8")
    rows = [row(id="P-01")]
    markers = scan_markers(tmp_path)
    errors = check(rows, markers)
    assert any("P-09" in e for e in errors)


def test_marker_to_partial_rejected(tmp_path):
    mdx = tmp_path / "page.mdx"
    mdx.write_text("Text {/* L:P-01 */} https://doi.org/10.1000/x", encoding="utf-8")
    rows = [row(id="P-01", status="PARTIAL", missing="need PDF p.3")]
    markers = scan_markers(tmp_path)
    errors = check(rows, markers)
    assert errors

    mdx.write_text("Text {/* L:P-02 */} https://doi.org/10.1000/y", encoding="utf-8")
    rows2 = [row(id="P-02", status="DROPPED", cite={**row()["cite"], "doi": "10.1000/y"})]
    markers2 = scan_markers(tmp_path)
    errors2 = check(rows2, markers2)
    assert errors2


def test_marker_all_t4_rejected(tmp_path):
    mdx = tmp_path / "page.mdx"
    mdx.write_text(
        "Text {/* L:P-01,P-02 */} https://doi.org/10.1000/x https://doi.org/10.1000/y",
        encoding="utf-8",
    )
    rows = [
        row(id="P-01", tier="T4"),
        row(id="P-02", tier="T4", cite={**row()["cite"], "doi": "10.1000/y"}),
    ]
    markers = scan_markers(tmp_path)
    errors = check(rows, markers)
    assert errors

    rows_ok = [
        row(id="P-01", tier="T1"),
        row(id="P-02", tier="T4", cite={**row()["cite"], "doi": "10.1000/y"}),
    ]
    errors_ok = check(rows_ok, markers)
    assert not errors_ok


def test_marker_row_link_absent_from_file(tmp_path):
    mdx = tmp_path / "page.mdx"
    mdx.write_text("Text {/* L:P-01 */}", encoding="utf-8")
    rows = [row(id="P-01")]
    markers = scan_markers(tmp_path)
    errors = check(rows, markers)
    assert errors

    mdx.write_text("Text {/* L:P-01 */} https://doi.org/10.1000/x", encoding="utf-8")
    markers2 = scan_markers(tmp_path)
    errors2 = check(rows, markers2)
    assert not errors2


def test_partial_list_format():
    rows = [row(id="P-01", status="PARTIAL", missing="need PDF p.3")]
    out = partial_list(rows)
    assert "- [ ] P-01:" in out
    assert "need PDF p.3" in out


def test_check_links_classifies(tmp_path, monkeypatch):
    f = tmp_path / "doc.md"
    f.write_text(
        "[a](https://example.com/ok) [b](https://example.com/dead) [c](https://example.com/blocked)",
        encoding="utf-8",
    )

    def fake_get(url, timeout):
        if url.endswith("/ok"):
            return 200
        if url.endswith("/dead"):
            return 404
        if url.endswith("/blocked"):
            return 403
        return 0

    monkeypatch.setattr(check_links_mod, "_get", fake_get)
    result = check_links_mod.check_links([f])
    assert "https://example.com/ok" in result["ok"]
    assert "https://example.com/dead" in result["dead"]
    assert "https://example.com/blocked" in result["blocked"]


def test_contested_requires_primary_and_retraction_check(tmp_path):
    bad = row(status="CONTESTED", critique=["Critic (2020) 10.1/c"], verified_in="none", retraction_check="")
    with pytest.raises(LedgerError) as exc:
        load_ledger(write_ledger(tmp_path, [bad]))
    msgs = " ".join(exc.value.errors)
    assert "verified_in" in msgs
    assert "retraction_check" in msgs


def test_extract_urls_keeps_parenthesised_doi(tmp_path):
    f = tmp_path / "doc.md"
    f.write_text("[Ribeiro (2017)](https://doi.org/10.1016/s2215-0366(17)30159-1).", encoding="utf-8")
    assert check_links_mod.extract_urls([f]) == ["https://doi.org/10.1016/s2215-0366(17)30159-1"]


def test_get_timeout_wrapped_in_urlerror_is_blocked(monkeypatch):
    import urllib.error

    def boom(req, timeout):
        raise urllib.error.URLError(TimeoutError("timed out"))

    monkeypatch.setattr(check_links_mod.urllib.request, "urlopen", boom)
    assert check_links_mod._get("https://example.com", 1.0) == -1

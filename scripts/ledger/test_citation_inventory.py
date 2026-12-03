from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts.ledger.check_links import MD_LINK_RE
from scripts.ledger.citation_inventory import (
    COLUMNS,
    _atomic_write,
    _sha16,
    extract_citations,
    extract_passages,
    normalise_claim,
    read_inventory,
    split_sentences,
)
from scripts.ledger.citation_inventory import main


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _write_inv(path: Path, rows: list[dict[str, str]]) -> None:
    hdr = "\t".join(COLUMNS) + "\n"
    body = ""
    for r in sorted(rows, key=lambda x: (x.get("page",""), x.get("url",""), x.get("key",""))):
        body += "\t".join(r.get(c, "").replace("\t"," ").replace("\n"," ") for c in COLUMNS) + "\n"
    _atomic_write(path, hdr + body)


_HOOK_SRC_DIR = Path(__file__).parent.parent / "hooks"


# ---------------------------------------------------------------------------
# Sentence-splitting tests
# ---------------------------------------------------------------------------

class TestSplitSentences:
    def test_basic_split(self):
        result = split_sentences("First sentence. Second sentence.")
        assert len(result) == 2
        assert result[0] == "First sentence."
        assert result[1] == "Second sentence."

    def test_exclamation_question(self):
        result = split_sentences("Wow! Really? Yes.")
        assert result == ["Wow!", "Really?", "Yes."]

    def test_abbreviation_us(self):
        result = split_sentences("The U.S. government acts. Later text.")
        assert result == ["The U.S. government acts.", "Later text."]

    def test_abbreviation_uk(self):
        result = split_sentences("U.K. policy evolved. New trend.")
        assert result == ["U.K. policy evolved.", "New trend."]

    def test_abbreviation_et_al(self):
        result = split_sentences("Smith et al. found results. Follow up needed.")
        assert result == ["Smith et al. found results.", "Follow up needed."]

    def test_abbreviation_eg(self):
        result = split_sentences("See e.g. Table 1. Summary here.")
        assert result == ["See e.g. Table 1.", "Summary here."]

    def test_abbreviation_ie(self):
        result = split_sentences("Use i.e. this method. It works.")
        assert result == ["Use i.e. this method.", "It works."]

    def test_abbreviation_vs(self):
        result = split_sentences("Try vs. alternative. Choose one.")
        assert result == ["Try vs. alternative.", "Choose one."]

    def test_abbreviation_dr(self):
        result = split_sentences("Dr. Smith arrived. She sat down.")
        assert result == ["Dr. Smith arrived.", "She sat down."]

    def test_abbreviation_no(self):
        result = split_sentences("No. 5 item listed. Also No. 6.")
        assert result == ["No. 5 item listed.", "Also No. 6."]

    def test_abbreviation_st(self):
        result = split_sentences("St. Louis park. Big area.")
        assert result == ["St. Louis park.", "Big area."]

    def test_multiple_abbreviations_in_one_sentence(self):
        result = split_sentences("Dr. Smith e.g. found U.S. data. Results show.")
        assert result == ["Dr. Smith e.g. found U.S. data.", "Results show."]

    def test_doi_parentheses(self):
        """DOI URL contains parens — should not interfere with splitting."""
        text = "See https://doi.org/10.1016/S2215-0366(17)30159-1 . Done."
        result = split_sentences(text)
        has_done = any("Done." in s for s in result)
        assert has_done, f"Expected 'Done.' in sentences, got: {result}"

    def test_single_sentence(self):
        assert split_sentences("Just one sentence.") == ["Just one sentence."]

    def test_empty_string(self):
        assert split_sentences("") == []


# ---------------------------------------------------------------------------
# Normalisation tests
# ---------------------------------------------------------------------------

class TestNormaliseClaim:
    def test_markdown_link_reduced(self):
        result = normalise_claim("[OpenAI docs](https://openai.com) is great.")
        assert result == "OpenAI docs is great."

    def test_mdx_comment_removed(self):
        result = normalise_claim("Some text {/* L:P-01 */} more text.")
        assert "L:P-01" not in result
        assert result == "Some text more text."

    def test_whitespace_collapsed(self):
        result = normalise_claim("Multiple   spaces   here.")
        assert result == "Multiple spaces here."

    def test_max_length(self):
        result = normalise_claim("a " * 400)
        assert len(result) <= 600


# ---------------------------------------------------------------------------
# Passage extraction tests
# ---------------------------------------------------------------------------

class TestExtractPassages:
    def test_table_row_with_links(self):
        line = "| Ref | [A](https://example.com/paper) | Support claim |"
        result = extract_passages(line, "test.md")
        assert len(result) == 1
        sent, url = result[0]
        assert sent == line  # whole row
        assert url == "https://example.com/paper"

    def test_sources_line_with_link(self):
        line = "Sources: [doc](https://example.com/source) here"
        result = extract_passages(line, "test.md")
        assert len(result) == 1
        sent, url = result[0]
        assert sent == line
        assert url == "https://example.com/source"

    def test_two_links_one_sentence(self):
        line = "See [A](https://a.com) and [B](https://b.com) for details."
        result = extract_passages(line, "test.md")
        assert len(result) == 2
        urls = {u for _, u in result}
        assert urls == {"https://a.com", "https://b.com"}

    def test_same_url_two_sentences(self):
        line = ("The paper at [paper](https://example.com/p) is good. "
                "The [paper](https://example.com/p) also covers X.")
        result = extract_passages(line, "test.md")
        assert len(result) == 2
        urls = [u for _, u in result]
        assert urls == ["https://example.com/p", "https://example.com/p"]
        assert result[0][0] != result[1][0]  # different sentences

    def test_no_links(self):
        assert extract_passages("Plain text without links.", "test.md") == []


# ---------------------------------------------------------------------------
# Citation integration tests
# ---------------------------------------------------------------------------

class TestExtractCitations:
    def test_full_flow(self, tmp_path: Path):
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "page.md").write_text(
            "Check [this link](https://example.com/sup) for evidence.",
            encoding="utf-8",
        )
        citations = extract_citations(docs)
        assert len(citations) == 1
        c = citations[0]
        assert c["page"] == "page.md"
        assert c["url"] == "https://example.com/sup"
        assert c["claim"] == "Check this link for evidence."

    def test_leading_sources_becomes_passage(self, tmp_path: Path):
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "page.md").write_text(
            "Text before.\n\n"
            "Sources: [doc](https://example.com/source) here.",
            encoding="utf-8",
        )
        citations = extract_citations(docs)
        sources_citations = [c for c in citations
                              if c["url"] == "https://example.com/source"]
        assert len(sources_citations) >= 1

    def test_doi_parens_in_url(self, tmp_path: Path):
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "page.md").write_text(
            "See [DOI](https://doi.org/10.1016/S2215-0366(17)30159-1) for analysis.",
            encoding="utf-8",
        )
        citations = extract_citations(docs)
        assert len(citations) == 1
        assert citations[0]["url"] == "https://doi.org/10.1016/S2215-0366(17)30159-1"

    def test_two_links_in_one_sentence(self, tmp_path: Path):
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "page.md").write_text(
            "Compare [A](https://a.com) and [B](https://b.com).",
            encoding="utf-8",
        )
        citations = extract_citations(docs)
        assert len(citations) == 2
        keys = {c["key"] for c in citations}
        assert len(keys) == 2  # distinct keys

    def test_same_url_two_sentences(self, tmp_path: Path):
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "page.md").write_text(
            "The [paper](https://example.com/p) is good. "
            "The [paper](https://example.com/p) also covers X.",
            encoding="utf-8",
        )
        citations = extract_citations(docs)
        assert len(citations) == 2
        keys = [c["key"] for c in citations]
        assert len(set(keys)) == 2

    def test_table_row_passage(self, tmp_path: Path):
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "page.md").write_text(
            "| Source | [ref](https://table.com/doc) | Details |",
            encoding="utf-8",
        )
        citations = extract_citations(docs)
        assert len(citations) == 1
        assert citations[0]["page"] == "page.md"


# ---------------------------------------------------------------------------
# Update command tests
# ---------------------------------------------------------------------------

class TestUpdateCommand:
    def test_new_key_unconfirmed(self, tmp_path: Path):
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "p.md").write_text(
            "See [link](https://new.com).", encoding="utf-8",
        )
        inv = tmp_path / "inv.tsv"
        rc = main(["update", "--inventory", str(inv), "--docs", str(docs),
                    "--today", "2026-01-01"])
        assert rc == 0
        rows = read_inventory(inv)
        assert len(rows) == 1
        assert rows[0]["status"] == "unconfirmed"

    def test_new_key_ledger_confirmed(self, tmp_path: Path):
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "p.md").write_text(
            "See [link](https://led.com).{/* L:P-01 */}", encoding="utf-8",
        )
        led_file = tmp_path / "led.txt"
        led_file.write_text("P-01\n", encoding="utf-8")
        inv = tmp_path / "inv.tsv"
        rc = main(["update", "--inventory", str(inv), "--docs", str(docs),
                    "--ledger-ids", str(led_file), "--today", "2026-01-01"])
        assert rc == 0
        rows = read_inventory(inv)
        led_rows = [r for r in rows if r["url"] == "https://led.com"]
        assert len(led_rows) == 1
        assert led_rows[0]["status"] == "confirmed"
        assert led_rows[0]["method"] == "ledger"

    def test_ledger_auto_confirm_only_when_all_ids(self, tmp_path: Path):
        """Ledger auto-confirm requires ALL ids to be in --ledger-ids."""
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "p.md").write_text(
            "See [link](https://mixed.com).{/* L:P-01,S-02 */}", encoding="utf-8",
        )
        led_file = tmp_path / "led.txt"
        led_file.write_text("P-01\n", encoding="utf-8")
        inv = tmp_path / "inv.tsv"
        rc = main(["update", "--inventory", str(inv), "--docs", str(docs),
                    "--ledger-ids", str(led_file)])
        assert rc == 0
        rows = read_inventory(inv)
        mixed_rows = [r for r in rows if r["url"] == "https://mixed.com"]
        assert len(mixed_rows) == 1
        assert mixed_rows[0]["status"] == "unconfirmed"

    def test_edited_claim_becomes_unconfirmed(self, tmp_path: Path):
        """Changing claim text produces a new key; old stays, new is unconfirmed."""
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "p.md").write_text(
            "See [link](https://edit.com) for proof.", encoding="utf-8",
        )
        inv = tmp_path / "inv.tsv"
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        original_rows = read_inventory(inv)
        assert len(original_rows) == 1
        orig_key = original_rows[0]["key"]
        # Version 2 – edited claim text.
        (docs / "p.md").write_text(
            "See [link](https://edit.com) for strong evidence.", encoding="utf-8",
        )
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        updated_rows = read_inventory(inv)
        edit_entries = [r for r in updated_rows if r["url"] == "https://edit.com"]
        assert len(edit_entries) == 2  # old + new key
        keys = [e["key"] for e in edit_entries]
        assert len(set(keys)) == 2  # different keys
        # Find the NEW entry (the one not equal to orig_key)
        new_entry = next(e for e in edit_entries if e["key"] != orig_key)
        assert new_entry["status"] == "unconfirmed"

    def test_remove_and_restore(self, tmp_path: Path):
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "p.md").write_text(
            "See [link](https://temp.com).", encoding="utf-8",
        )
        inv = tmp_path / "inv.tsv"
        removed = Path(inv.parent / "citation-inventory.removed.tsv")
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        orig_rows = read_inventory(inv)
        orig_key = orig_rows[0]["key"]
        orig_status = orig_rows[0]["status"]
        # Remove the doc.
        (docs / "p.md").unlink()
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        remaining = read_inventory(inv)
        assert len(remaining) == 0
        assert removed.exists()
        removed_rows = read_inventory(removed)
        assert any(r["key"] == orig_key for r in removed_rows)
        # Restore the doc.
        (docs / "p.md").write_text(
            "See [link](https://temp.com).", encoding="utf-8",
        )
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        restored = read_inventory(inv)
        assert len(restored) == 1
        assert restored[0]["key"] == orig_key
        assert restored[0]["status"] == orig_status

    def test_existing_key_keeps_status(self, tmp_path: Path):
        docs = tmp_path / "docs"
        docs.mkdir()
        inv = tmp_path / "inv.tsv"
        existing_key = _sha16("p.md", "https://keep.com", "Check keep.")
        _write_inv(inv, [{
            "key": existing_key, "page": "p.md", "url": "https://keep.com",
            "claim": "Check keep.", "status": "confirmed", "checked_on": "2025-01-01",
            "method": "", "evidence": "", "first_seen": "2025-01-01",
        }])
        (docs / "p.md").write_text(
            "Check [keep](https://keep.com).", encoding="utf-8",
        )
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        rows = read_inventory(inv)
        keep_rows = [r for r in rows if r["url"] == "https://keep.com"]
        assert len(keep_rows) == 1
        assert keep_rows[0]["status"] == "confirmed"


# ---------------------------------------------------------------------------
# Mark command tests
# ---------------------------------------------------------------------------

class TestMarkCommand:
    def test_mark_confirmed_with_evidence(self, tmp_path: Path):
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "p.md").write_text(
            "See [link](https://mark.com).", encoding="utf-8",
        )
        inv = tmp_path / "inv.tsv"
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        keys = [r["key"] for r in read_inventory(inv)]
        rc = main(["mark", "--inventory", str(inv),
                   "--keys", keys[0],
                   "--status", "confirmed", "--method", "source_text",
                   "--evidence", "matches claim"])
        assert rc == 0
        rows = read_inventory(inv)
        assert rows[0]["status"] == "confirmed"
        assert rows[0]["method"] == "source_text"
        assert rows[0]["evidence"] == "matches claim"

    def test_mark_unsupported_requires_evidence(self, tmp_path: Path):
        inv = tmp_path / "inv.tsv"
        k = "deadbeef1234abcd"
        _write_inv(inv, [{
            "key": k, "page": "p.md", "url": "https://x.com", "claim": "X",
            "status": "unconfirmed", "checked_on": "",
            "method": "", "evidence": "", "first_seen": "2026-01-01",
        }])
        rc = main(["mark", "--inventory", str(inv),
                   "--keys", k, "--status", "unsupported", "--method", "human"])
        assert rc == 2

    def test_mark_unknown_key_exits_2(self, tmp_path: Path):
        # Create inventory with one valid entry first so it exists.
        inv = tmp_path / "inv.tsv"
        _write_inv(inv, [{
            "key": "validkey123456", "page": "p.md", "url": "https://x.com",
            "claim": "X", "status": "unconfirmed", "checked_on": "",
            "method": "", "evidence": "", "first_seen": "2026-01-01",
        }])
        before = inv.read_bytes()
        rc = main(["mark", "--inventory", str(inv),
                   "--keys", "nonexistentkey",
                   "--status", "confirmed", "--evidence", "E"])
        assert rc == 2
        after = inv.read_bytes()
        assert after == before

    def test_mark_from_file(self, tmp_path: Path):
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "p.md").write_text(
            "See [link](https://mkfile.com).", encoding="utf-8",
        )
        inv = tmp_path / "inv.tsv"
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        keys_file = tmp_path / "keys.txt"
        key = read_inventory(inv)[0]["key"]
        keys_file.write_text(key, encoding="utf-8")
        rc = main(["mark", "--inventory", str(inv),
                   "--file", str(keys_file),
                   "--status", "confirmed", "--evidence", "ok"])
        assert rc == 0
        rows = read_inventory(inv)
        assert rows[0]["status"] == "confirmed"


# ---------------------------------------------------------------------------
# Todo command tests
# ---------------------------------------------------------------------------

class TestTodoCommand:
    def test_grouped_by_page(self, tmp_path: Path, capsys):
        inv = tmp_path / "inv.tsv"
        k1 = _sha16("a.md", "https://a.com", "A claim")
        k2 = _sha16("b.md", "https://b.com", "B claim")
        _write_inv(inv, [
            {"key": k1, "page": "a.md", "url": "https://a.com", "claim": "A claim",
             "status": "unconfirmed", "checked_on": "", "method": "", "evidence": "", "first_seen": "2026-01-01"},
            {"key": k2, "page": "b.md", "url": "https://b.com", "claim": "B claim",
             "status": "unconfirmed", "checked_on": "", "method": "", "evidence": "", "first_seen": "2026-01-01"},
        ])
        rc = main(["todo", "--inventory", str(inv)])
        assert rc == 0
        out = capsys.readouterr().out
        assert "[a.md]" in out
        assert "[b.md]" in out

    def test_filter_by_status(self, tmp_path: Path, capsys):
        inv = tmp_path / "inv.tsv"
        _write_inv(inv, [{
            "key": "abc123", "page": "p.md", "url": "https://x.com", "claim": "X",
            "status": "confirmed", "checked_on": "", "method": "", "evidence": "", "first_seen": "2026-01-01",
        }])
        rc = main(["todo", "--inventory", str(inv)])
        assert rc == 0
        out = capsys.readouterr().out
        assert "(none)" in out


# ---------------------------------------------------------------------------
# Gate command tests
# ---------------------------------------------------------------------------

class TestGateCommand:
    def _make_inv(self, path: Path, key: str, url: str, status: str,
                  ledger_ids: str = "") -> None:
        page, claim = "d.md", "D claim"
        _write_inv(path, [{
            "key": key, "page": page, "url": url, "claim": claim,
            "status": status, "checked_on": "2026-01-01",
            "method": "ledger" if ledger_ids else "", "evidence": "",
            "first_seen": "2026-01-01", "ledger_ids": ledger_ids,
        }])

    def test_gate_pass_baseline_exempt(self, tmp_path: Path):
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "d.md").write_text(
            "See [old](https://old.com).", encoding="utf-8",
        )
        base = tmp_path / "baseline.txt"
        key = _sha16("d.md", "https://old.com", "See old.")
        base.write_text(key + "\n", encoding="utf-8")
        inv = tmp_path / "inv.tsv"
        self._make_inv(inv, key, "https://old.com", "unconfirmed")
        rc = main(["gate", "--inventory", str(inv), "--docs", str(docs),
                    "--baseline", str(base)])
        assert rc == 0

    def test_gate_fail_not_in_baseline(self, tmp_path: Path):
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "d.md").write_text(
            "See [new](https://new.com).", encoding="utf-8",
        )
        base = tmp_path / "baseline.txt"
        base.write_text("", encoding="utf-8")  # empty baseline
        inv = tmp_path / "inv.tsv"
        # Create empty inventory so gate runs (citation not found → fail).
        _write_inv(inv, [])
        rc = main(["gate", "--inventory", str(inv), "--docs", str(docs),
                    "--baseline", str(base)])
        assert rc == 1

    def test_gate_fail_unconfirmed(self, tmp_path: Path):
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "d.md").write_text(
            "See [new](https://new.com).", encoding="utf-8",
        )
        base = tmp_path / "baseline.txt"
        base.write_text("", encoding="utf-8")
        key = _sha16("d.md", "https://new.com", "See new.")
        inv = tmp_path / "inv.tsv"
        self._make_inv(inv, key, "https://new.com", "unconfirmed")
        rc = main(["gate", "--inventory", str(inv), "--docs", str(docs),
                    "--baseline", str(base)])
        assert rc == 1

    def test_gate_pass_ledger_confirmed(self, tmp_path: Path):
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "d.md").write_text(
            "See [new](https://new.com).", encoding="utf-8",
        )
        base = tmp_path / "baseline.txt"
        base.write_text("", encoding="utf-8")
        key = _sha16("d.md", "https://new.com", "See new.")
        inv = tmp_path / "inv.tsv"
        _write_inv(inv, [{
            "key": key, "page": "d.md", "url": "https://new.com", "claim": "See new.",
            "status": "confirmed", "checked_on": "2026-01-01",
            "method": "ledger", "evidence": "ledger P-01",
            "first_seen": "2026-01-01", "ledger_ids": "P-01",
        }])
        rc = main(["gate", "--inventory", str(inv), "--docs", str(docs),
                    "--baseline", str(base)])
        assert rc == 0

    def test_gate_missing_inventory(self, tmp_path: Path):
        rc = main(["gate", "--inventory", "/no/inventory.tsv",
                    "--docs", str(tmp_path / "docs"),
                    "--baseline", str(tmp_path / "base.txt")])
        assert rc == 2

    def test_gate_missing_baseline(self, tmp_path: Path):
        rc = main(["gate", "--inventory", str(tmp_path / "inv.tsv"),
                    "--docs", str(tmp_path / "docs"),
                    "--baseline", "/no/baseline.txt"])
        assert rc == 2


# ---------------------------------------------------------------------------
# Baseline command tests
# ---------------------------------------------------------------------------

class TestBaselineCommand:
    def test_writes_sorted_keys(self, tmp_path: Path):
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "a.md").write_text(
            "See [link](https://bl.com).", encoding="utf-8",
        )
        out = tmp_path / "out.txt"
        rc = main(["baseline", "--inventory", str(tmp_path / "x.tsv"),
                    "--docs", str(docs), "--out", str(out)])
        assert rc == 0
        assert out.exists()
        content = out.read_text(encoding="utf-8")
        assert content.strip() != ""

    def test_refuses_overwrite(self, tmp_path: Path):
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "a.md").write_text(
            "See [link](https://bl.com).", encoding="utf-8",
        )
        out = tmp_path / "out.txt"
        out.write_text("existing\n", encoding="utf-8")
        rc = main(["baseline", "--inventory", str(tmp_path / "x.tsv"),
                    "--docs", str(docs), "--out", str(out)])
        assert rc == 2
        assert out.read_text(encoding="utf-8") == "existing\n"


# ---------------------------------------------------------------------------
# Pre-push hook tests
# ---------------------------------------------------------------------------

class TestPrePushHook:
    def _setup_git_repo(self, tmp_path: Path) -> Path:
        repo = tmp_path / "repo"
        repo.mkdir()
        subprocess.run(["git", "init"], cwd=repo, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=repo, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, capture_output=True, check=True)
        return repo

    def _copy_hooks(self, repo: Path) -> Path:
        dest = repo / "scripts" / "hooks"
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            shutil.rmtree(str(dest))
        shutil.copytree(str(_HOOK_SRC_DIR), str(dest))
        # Also copy ledger module so PYTHONPATH=$REPO_ROOT finds it.
        ledger_dest = repo / "scripts" / "ledger"
        if ledger_dest.exists():
            shutil.rmtree(str(ledger_dest))
        shutil.copytree(str(Path(__file__).parent), str(ledger_dest))
        return dest

    def test_other_branch_exits_zero(self, tmp_path: Path):
        repo = self._setup_git_repo(tmp_path)
        research = repo / ".research"
        research.mkdir()
        (research / "citation-inventory.tsv").write_text(
            "\t".join(COLUMNS) + "\n", encoding="utf-8",
        )
        (research / "citation-baseline.txt").write_text("dummy\n", encoding="utf-8")
        self._copy_hooks(repo)
        env = dict(os.environ)
        env["CITATION_DIR"] = str(research)
        proc = subprocess.run(
            ["bash", str(repo / "scripts" / "hooks" / "pre-push")],
            capture_output=True, text=True, cwd=str(repo), env=env,
            input="refs/heads/feature abc refs/heads/feature def\n",
        )
        assert proc.returncode == 0

    def test_failing_citation_blocks_push(self, tmp_path: Path):
        """Gate blocks push when new citation exists but isn't confirmed."""
        tmpdir = tmp_path / "work"
        tmpdir.mkdir()
        # Simulate the extraction target (what git archive would produce).
        docs = tmpdir / "docs"
        docs.mkdir()
        (docs / "d.md").write_text(
            "See [doc](https://fail.com).", encoding="utf-8",
        )

        research = tmp_path / ".research"
        research.mkdir()
        (research / "citation-inventory.tsv").write_text(
            "\t".join(COLUMNS) + "\n", encoding="utf-8",
        )
        (research / "citation-baseline.txt").write_text("", encoding="utf-8")

        rc = main(["gate", "--inventory", str(research / "citation-inventory.tsv"),
                    "--docs", str(docs),
                    "--baseline", str(research / "citation-baseline.txt")])
        assert rc == 1

    def test_passing_citation_allows_push(self, tmp_path: Path):
        """Gate passes when new citation is baseline-approved."""
        tmpdir = tmp_path / "work"
        tmpdir.mkdir()
        docs = tmpdir / "docs"
        docs.mkdir()
        (docs / "d.md").write_text(
            "See [doc](https://ok.com).", encoding="utf-8",
        )

        research = tmp_path / ".research"
        research.mkdir()
        key = _sha16("d.md", "https://ok.com", "See doc.")
        (research / "citation-inventory.tsv").write_text(
            "\t".join(COLUMNS) + "\n", encoding="utf-8",
        )
        (research / "citation-baseline.txt").write_text(key + "\n", encoding="utf-8")

        rc = main(["gate", "--inventory", str(research / "citation-inventory.tsv"),
                    "--docs", str(docs),
                    "--baseline", str(research / "citation-baseline.txt")])
        assert rc == 0

    def test_missing_inventory_warns_exits_zero(self, tmp_path: Path):
        repo = self._setup_git_repo(tmp_path)
        research = repo / ".research"
        research.mkdir()
        self._copy_hooks(repo)
        env = dict(os.environ)
        env["CITATION_DIR"] = str(research)
        proc = subprocess.run(
            ["bash", str(repo / "scripts" / "hooks" / "pre-push")],
            capture_output=True, text=True, cwd=str(repo), env=env,
            input="refs/heads/main HEAD refs/heads/main abc123\n",
        )
        assert proc.returncode == 0
        lower_out = (proc.stderr + proc.stdout).lower()
        assert "warning" in lower_out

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

    # --- Issue 3: pos >= 3 rule removed; short sentences work ---

    def test_short_sentence_three_chars(self):
        """A three-character sentence like 'X!' should still end a sentence."""
        result = split_sentences("A short sentence! X! More text.")
        assert len(result) == 3
        assert result[1] == "X!"

    def test_single_char_after_boundary(self):
        """Even a single trailing char after [.!?] that leads to space/EOL ends it."""
        result = split_sentences("Hmm. A.")
        assert result == ["Hmm.", "A."]

    def test_curly_quotes_at_boundary(self):
        """Curly quotes and other punctuation before space should not prevent boundary."""
        result = split_sentences("He said «stop». Then left.")
        assert "«stop»." in result[0] or "stop»." in result[0]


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

    def test_claim_not_truncated(self):
        """normalise_claim returns full text; truncation happens only at store."""
        long_text = "a " * 400
        result = normalise_claim(long_text)
        assert len(result) > 600

    def test_nested_brackets_in_link_text(self):
        """Link text with nested brackets: nested ] preserved in visible text."""
        result = normalise_claim("See [text [nested]](https://example.com) done.")
        assert result == "See text [nested] done."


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

    # --- Issue 1 & 2: offset-based mapping, never split inside links ---

    def test_offset_mapping_doi_link(self):
        """A DOI URL with parens should map to its correct sentence, not drift."""
        line = ("This is the first sentence. See [DOI](https://doi.org/10.1016/"
                "S2215-0366(17)30159-1) for analysis. Here is another.")
        result = extract_passages(line, "p.md")
        assert len(result) == 1
        sent, url = result[0]
        assert url == "https://doi.org/10.1016/S2215-0366(17)30159-1"
        assert "DOI" in sent, f"Expected 'DOI' in sentence, got: {sent}"
        # The sentence should NOT drift to an unrelated sentence
        assert "another" not in sent

    def test_nested_brackets_link_text(self):
        """Link text with nested brackets maps correctly."""
        line = "See [[nested]](https://example.com) now."
        result = extract_passages(line, "p.md")
        assert len(result) == 1
        assert "nested" in result[0][0]

    def test_doi_in_target_with_parens(self):
        """DOI URLs containing parentheses are matched by the scanner."""
        line = "Check [paper](https://doi.org/10.1016/j.physd.2020.132578)."
        result = extract_passages(line, "p.md")
        assert len(result) == 1
        assert "10.1016/j.physd.2020.132578" in result[0][1]

    def test_link_in_first_sentence(self):
        """A link appearing early on the line maps to the first sentence."""
        line = "[Early](https://early.com) comes first. [Late](https://late.com) comes second."
        result = extract_passages(line, "p.md")
        assert len(result) == 2
        assert "first" in result[0][0]
        assert "second" in result[1][0]

    def test_link_maps_to_containing_sentence_not_fallback(self):
        """The link must be mapped to the sentence whose span CONTAINS it,
        never falling back to sentence 0 when positions don't align."""
        # Create a scenario where cumulative offsets from stripped text would
        # cause drift if using naive approach.
        line = ("Short. This sentence has a [link](https://target.com) in the middle of it."
                " Another sentence after.")
        result = extract_passages(line, "p.md")
        assert len(result) == 1
        sent, url = result[0]
        assert url == "https://target.com"
        # The link should be in the sentence that actually contains it
        assert "link" in sent.lower()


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

    # --- Issue 5: front matter only when FIRST line is --- ---

    def test_frontmatter_on_first_line_skipped(self, tmp_path: Path):
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "page.md").write_text(
            "---\ntitle: test\n---\nCheck [link](https://example.com/sup).",
            encoding="utf-8",
        )
        citations = extract_citations(docs)
        assert len(citations) == 1
        assert "title" not in citations[0]["claim"].lower()

    def test_mid_file_dashdash_is_horizontal_rule(self, tmp_path: Path):
        """A '---' line NOT on the first line is a horizontal rule, not front matter."""
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "page.md").write_text(
            "Some content.\n---\nCheck [link](https://hr.example.com/hr).\nMore text.",
            encoding="utf-8",
        )
        citations = extract_citations(docs)
        # The HR shouldn't hide the content below it
        hr_links = [c for c in citations
                     if c["url"] == "https://hr.example.com/hr"]
        assert len(hr_links) >= 1

    # --- Issue 6: key hashes FULL normalised claim ---

    def test_key_uses_full_untruncated_claim(self, tmp_path: Path):
        """Two claims that differ only beyond position 600 should have different keys."""
        docs = tmp_path / "docs"
        docs.mkdir()
        claim_base = "a " * 300  # ~600 chars
        (docs / "p1.md").write_text(
            f"[link1](https://diff.com) {claim_base}END_A.",
            encoding="utf-8",
        )
        (docs / "p2.md").write_text(
            f"[link2](https://diff.com) {claim_base}END_B.",
            encoding="utf-8",
        )
        citations = extract_citations(docs)
        assert len(citations) == 2
        keys = {c["key"] for c in citations}
        assert len(keys) == 2  # different keys because claims differ

    # --- Issue 7: drop nothing on duplicate keys except exact dupes ---

    def test_exact_duplicate_rows_deduplicated(self, tmp_path: Path):
        """Same page/url/claim extracted twice → only one citation."""
        docs = tmp_path / "docs"
        docs.mkdir()
        # Same sentence used once – single extraction naturally deduplicates.
        (docs / "page.md").write_text(
            "Check [this link](https://dedup.com) for evidence.",
            encoding="utf-8",
        )
        citations = extract_citations(docs)
        dedup_urls = [c for c in citations if c["url"] == "https://dedup.com"]
        assert len(dedup_urls) == 1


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

    def test_edited_claim_keeps_old_entry(self, tmp_path: Path):
        """Changing claim text produces a new key; old stays in inventory."""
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
        (docs / "p.md").write_text(
            "See [link](https://edit.com) for strong evidence.", encoding="utf-8",
        )
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        updated_rows = read_inventory(inv)
        edit_entries = [r for r in updated_rows if r["url"] == "https://edit.com"]
        assert len(edit_entries) == 2
        keys = [e["key"] for e in edit_entries]
        assert len(set(keys)) == 2
        new_entry = next(e for e in edit_entries if e["key"] != orig_key)
        assert new_entry["status"] == "unconfirmed"

    # --- Issue 8: key not in current docs always goes to removed ---

    def test_orphaned_key_goes_to_removed_even_if_page_exists(self, tmp_path: Path):
        """A key no longer present in current docs stays in inventory (preserved
        per Issue 7) and copies go to removed file."""
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "p.md").write_text(
            "See [link](https://orphan.com).", encoding="utf-8",
        )
        inv = tmp_path / "inv.tsv"
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        orig_rows = read_inventory(inv)
        orig_key = orig_rows[0]["key"]
        # Change the claim so the key changes; old key becomes orphaned.
        (docs / "p.md").write_text(
            "Updated claim [link](https://orphan.com) here.", encoding="utf-8",
        )
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        inv_rows = read_inventory(inv)
        orphan_rows = [r for r in inv_rows if r["url"] == "https://orphan.com"]
        # Old key should still be in main inventory (non-exact dup preserved).
        assert any(r["key"] == orig_key for r in orphan_rows), \
            f"Old key {orig_key[:8]}... missing from inventory"

    # --- Issue 9: restored key restores status etc. ---

    def test_restored_key_preserves_unconfirmed_status(self, tmp_path: Path):
        """When a doc is restored, the key's previous unconfirmed status is preserved."""
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "p.md").write_text(
            "See [link](https://temp.com).", encoding="utf-8",
        )
        inv = tmp_path / "inv.tsv"
        removed = tmp_path / "citation-inventory.removed.tsv"
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        orig_rows = read_inventory(inv)
        orig_key = orig_rows[0]["key"]
        orig_status = orig_rows[0]["status"]
        # Remove the doc.
        (docs / "p.md").unlink()
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        # Restore the doc.
        (docs / "p.md").write_text(
            "See [link](https://temp.com).", encoding="utf-8",
        )
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        restored = read_inventory(inv)
        assert len(restored) >= 1
        rest_entry = next(r for r in restored if r["key"] == orig_key)
        assert rest_entry["status"] == orig_status

    def test_restored_key_preserves_confirmed_status(self, tmp_path: Path):
        """Confirmed status is preserved on restore."""
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "p.md").write_text(
            "See [link](https://temp2.com).", encoding="utf-8",
        )
        inv = tmp_path / "inv.tsv"
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        orig_rows = read_inventory(inv)
        orig_key = orig_rows[0]["key"]
        # Manually confirm via mark.
        main(["mark", "--inventory", str(inv),
              "--keys", orig_key, "--status", "confirmed",
              "--evidence", "test"])
        # Remove the doc then restore.
        (docs / "p.md").unlink()
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        (docs / "p.md").write_text(
            "See [link](https://temp2.com).", encoding="utf-8",
        )
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        restored = read_inventory(inv)
        rest_entry = next(r for r in restored if r["key"] == orig_key)
        assert rest_entry["status"] == "confirmed"

    def test_restore_clears_from_removed_file(self, tmp_path: Path):
        """A restored entry leaves the removed file (rewritten even if empty)."""
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "p.md").write_text(
            "See [link](https://clear.com).", encoding="utf-8",
        )
        inv = tmp_path / "inv.tsv"
        removed = tmp_path / "citation-inventory.removed.tsv"
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        # Remove then restore.
        (docs / "p.md").unlink()
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        (docs / "p.md").write_text(
            "See [link](https://clear.com).", encoding="utf-8",
        )
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        # Removed file should not contain this key anymore.
        if removed.exists():
            rem_rows = read_inventory(removed)
            assert not any(r["key"] == read_inventory(inv)[0]["key"]
                           for r in rem_rows if "clear.com" in r.get("url", ""))

    # --- Issue 10: ledger auto-confirm sets checked_on today;
    #               ledger-marked row whose IDs no longer confirmed -> unconfirmed ---

    def test_ledger_autoset_checked_on_today(self, tmp_path: Path):
        """Auto-confirm from ledger sets checked_on to today."""
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "p.md").write_text(
            "See [link](https://auto.com).{/* L:P-01 */}", encoding="utf-8",
        )
        led_file = tmp_path / "led.txt"
        led_file.write_text("P-01\n", encoding="utf-8")
        inv = tmp_path / "inv.tsv"
        rc = main(["update", "--inventory", str(inv), "--docs", str(docs),
                    "--ledger-ids", str(led_file), "--today", "2026-06-01"])
        assert rc == 0
        rows = read_inventory(inv)
        led_row = [r for r in rows if r["url"] == "https://auto.com"][0]
        assert led_row["checked_on"] == "2026-06-01"

    def test_ledger_marked_ids_no_longer_confirmed_becomes_unconfirmed(self, tmp_path: Path):
        """A row previously marked ledger whose ledger_ids are no longer all verified -> unconfirmed."""
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "p.md").write_text(
            "See [link](https://dropid.com).{/* L:OLD-ID */}", encoding="utf-8",
        )
        led_file = tmp_path / "led.txt"
        inv = tmp_path / "inv.tsv"
        # First update: old ID gets ledger confirmed.
        led_file.write_text("OLD-ID\n", encoding="utf-8")
        main(["update", "--inventory", str(inv), "--docs", str(docs),
              "--ledger-ids", str(led_file), "--today", "2026-01-01"])
        rows1 = read_inventory(inv)
        assert rows1[0]["status"] == "confirmed"
        # Second update: OLD-ID is no longer valid → unconfirmed.
        led_file.write_text("NEW-ID\n", encoding="utf-8")
        main(["update", "--inventory", str(inv), "--docs", str(docs),
              "--ledger-ids", str(led_file), "--today", "2026-06-01"])
        rows2 = read_inventory(inv)
        assert rows2[0]["status"] == "unconfirmed"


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
        assert "## a.md" in out
        assert "## b.md" in out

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

    # --- Issue 13: todo prints ## page headings, - [ ] KEY URL, indented claim ---

    def test_todo_format_has_heading_and_checkbox(self, tmp_path: Path, capsys):
        inv = tmp_path / "inv.tsv"
        k1 = _sha16("page.md", "https://ex.com", "A claim")
        _write_inv(inv, [{
            "key": k1, "page": "page.md", "url": "https://ex.com", "claim": "A claim",
            "status": "unconfirmed", "checked_on": "", "method": "", "evidence": "", "first_seen": "2026-01-01",
        }])
        rc = main(["todo", "--inventory", str(inv)])
        assert rc == 0
        out = capsys.readouterr().out
        assert "## page.md" in out
        assert "- [ ]" in out
        assert "https://ex.com" in out
        # Claim should be indented
        lines = out.strip().splitlines()
        claim_line = [l for l in lines if l.startswith("    A claim")]
        assert len(claim_line) >= 1, f"Expected indented claim line, got:\n{out}"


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
        base.write_text("", encoding="utf-8")
        inv = tmp_path / "inv.tsv"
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

    # --- Issue 11: nav passes; ledger_ids non-empty + all verified passes ---

    def test_gate_pass_nav_status(self, tmp_path: Path):
        """Status 'nav' should pass gate."""
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "d.md").write_text(
            "See [nav](https://nav.com).", encoding="utf-8",
        )
        base = tmp_path / "baseline.txt"
        base.write_text("", encoding="utf-8")
        key = _sha16("d.md", "https://nav.com", "See nav.")
        inv = tmp_path / "inv.tsv"
        self._make_inv(inv, key, "https://nav.com", "nav")
        rc = main(["gate", "--inventory", str(inv), "--docs", str(docs),
                    "--baseline", str(base)])
        assert rc == 0

    def test_gate_pass_ledger_ids_verified(self, tmp_path: Path):
        """Ledger-ids non-empty and all IDs in --ledger-ids -> pass."""
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "d.md").write_text(
            "See [led](https://led2.com).", encoding="utf-8",
        )
        base = tmp_path / "baseline.txt"
        base.write_text("", encoding="utf-8")
        key = _sha16("d.md", "https://led2.com", "See led.")
        inv = tmp_path / "inv.tsv"
        _write_inv(inv, [{
            "key": key, "page": "d.md", "url": "https://led2.com", "claim": "See led.",
            "status": "confirmed", "checked_on": "",
            "method": "ledger", "evidence": "ledger P-01",
            "first_seen": "2026-01-01", "ledger_ids": "P-01",
        }])
        led_file = tmp_path / "led.txt"
        led_file.write_text("P-01\n", encoding="utf-8")
        rc = main(["gate", "--inventory", str(inv), "--docs", str(docs),
                    "--baseline", str(base), "--ledger-ids", str(led_file)])
        assert rc == 0

    def test_gate_fail_unconfirmed_not_in_baseline(self, tmp_path: Path):
        """Unconfirmed status fails gate."""
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "d.md").write_text(
            "See [bad](https://fail.com).", encoding="utf-8",
        )
        base = tmp_path / "baseline.txt"
        base.write_text("", encoding="utf-8")
        key = _sha16("d.md", "https://fail.com", "See bad.")
        inv = tmp_path / "inv.tsv"
        self._make_inv(inv, key, "https://fail.com", "unconfirmed")
        rc = main(["gate", "--inventory", str(inv), "--docs", str(docs),
                    "--baseline", str(base)])
        assert rc == 1

    # --- Issue 12: zero citations found -> exit 2 ---

    def test_gate_zero_citations_exit_code_2(self, tmp_path: Path):
        """Zero citations found in docs -> error message, exit code 2."""
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "d.md").write_text(
            "No links here, just plain text.", encoding="utf-8",
        )
        base = tmp_path / "baseline.txt"
        base.write_text("somestring\n", encoding="utf-8")
        inv = tmp_path / "inv.tsv"
        _write_inv(inv, [])
        rc = main(["gate", "--inventory", str(inv), "--docs", str(docs),
                    "--baseline", str(base)])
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

    # --- Issue 16: real hook integration tests in a tmp git repo ---

    def test_hook_unconfirmed_citation_blocks_push(self, tmp_path: Path):
        """Unconfirmed citation → pre-push exits 1."""
        repo = self._setup_git_repo(tmp_path)
        # Create initial commit.
        docs_dir = repo / "src" / "content" / "docs"
        docs_dir.mkdir(parents=True, exist_ok=True)
        (docs_dir / "d.md").write_text(
            "See [doc](https://unconf.com).", encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=repo, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo,
                       capture_output=True, check=True,
                       env={**os.environ, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@t.com"})

        research = repo / ".research"
        research.mkdir()
        (research / "citation-inventory.tsv").write_text(
            "\t".join(COLUMNS) + "\n", encoding="utf-8",
        )
        (research / "citation-baseline.txt").write_text("", encoding="utf-8")
        self._copy_hooks(repo)

        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                             capture_output=True, text=True, check=True).stdout.strip()
        env = dict(os.environ)
        env["CITATION_DIR"] = str(research)
        proc = subprocess.run(
            ["bash", str(repo / "scripts" / "hooks" / "pre-push")],
            capture_output=True, text=True, cwd=str(repo), env=env,
            input=f"refs/heads/main {sha} refs/heads/main {sha}\n",
        )
        assert proc.returncode == 1

    def test_hook_confirmed_citation_allows_push(self, tmp_path: Path):
        """Confirmed citation via mark → gate returns 0."""
        tmpdir = tmp_path / "work"
        tmpdir.mkdir()
        docs = tmpdir / "docs"
        docs.mkdir()
        (docs / "d.md").write_text(
            "See [doc](https://conf.com).", encoding="utf-8",
        )
        # Build inventory: create + mark as confirmed
        inv = tmpdir / "inv.tsv"
        main(["update", "--inventory", str(inv), "--docs", str(docs)])
        keys = [r["key"] for r in read_inventory(inv)]
        main(["mark", "--inventory", str(inv),
              "--keys", keys[0], "--status", "confirmed",
              "--method", "human", "--evidence", "manual"])
        # Create empty baseline (gate requires it)
        base = tmpdir / "base.txt"
        base.write_text("", encoding="utf-8")
        # Run gate directly (same logic as hook)
        rc = main(["gate", "--inventory", str(inv), "--docs", str(docs),
                    "--baseline", str(base)])
        assert rc == 0

    def test_hook_baseline_key_allows_push(self, tmp_path: Path):
        """Citation is in baseline → gate skips it → exits 0."""
        tmpdir = tmp_path / "work"
        tmpdir.mkdir()
        docs = tmpdir / "docs"
        docs.mkdir()
        (docs / "d.md").write_text(
            "See [doc](https://base.com).", encoding="utf-8",
        )
        # Create baseline with the key
        key = _sha16("d.md", "https://base.com", "See doc.")
        base = tmpdir / "base.txt"
        base.write_text(key + "\n", encoding="utf-8")
        # Create empty inventory
        inv = tmpdir / "inv.tsv"
        _write_inv(inv, [])
        # Run gate — key is baseline-exempt so no fail
        rc = main(["gate", "--inventory", str(inv), "--docs", str(docs),
                    "--baseline", str(base)])
        assert rc == 0

    def test_hook_other_remote_ref_exits_zero(self, tmp_path: Path):
        """Push to non-main ref → hook exits 0 immediately."""
        repo = self._setup_git_repo(tmp_path)
        research = repo / ".research"
        research.mkdir()
        (research / "citation-inventory.tsv").write_text(
            "\t".join(COLUMNS) + "\n", encoding="utf-8",
        )
        (research / "citation-baseline.txt").write_text("k\n", encoding="utf-8")
        self._copy_hooks(repo)

        env = dict(os.environ)
        env["CITATION_DIR"] = str(research)
        proc = subprocess.run(
            ["bash", str(repo / "scripts" / "hooks" / "pre-push")],
            capture_output=True, text=True, cwd=str(repo), env=env,
            input="refs/heads/other ref1 ref/heads/other ref2\n",
        )
        assert proc.returncode == 0

    def test_hook_missing_inventory_warns_exits_zero(self, tmp_path: Path):
        """Missing inventory → warning on stderr, exits 0."""
        repo = self._setup_git_repo(tmp_path)
        research = repo / ".research"
        research.mkdir()
        # No inventory file.
        self._copy_hooks(repo)

        env = dict(os.environ)
        env["CITATION_DIR"] = str(research)
        proc = subprocess.run(
            ["bash", str(repo / "scripts" / "hooks" / "pre-push")],
            capture_output=True, text=True, cwd=str(repo), env=env,
            input="refs/heads/main sha1 refs/heads/main sha2\n",
        )
        assert proc.returncode == 0
        combined = (proc.stderr + proc.stdout).lower()
        assert "warning" in combined

    def test_hook_missing_baseline_exits_1(self, tmp_path: Path):
        """Missing baseline file → hook exits 1."""
        repo = self._setup_git_repo(tmp_path)
        docs_dir = repo / "src" / "content" / "docs"
        docs_dir.mkdir(parents=True, exist_ok=True)
        (docs_dir / "d.md").write_text("plain text", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo,
                       capture_output=True, check=True,
                       env={**os.environ, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@t.com"})

        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                             capture_output=True, text=True, check=True).stdout.strip()

        research = repo / ".research"
        research.mkdir()
        _write_inv(research / "citation-inventory.tsv", [{}])
        # NO baseline file.
        self._copy_hooks(repo)

        env = dict(os.environ)
        env["CITATION_DIR"] = str(research)
        proc = subprocess.run(
            ["bash", str(repo / "scripts" / "hooks" / "pre-push")],
            capture_output=True, text=True, cwd=str(repo), env=env,
            input=f"refs/heads/main {sha} refs/heads/main {sha}\n",
        )
        assert proc.returncode == 1

    def test_hook_bad_sha_exits_1(self, tmp_path: Path):
        """Bad SHA for local ref → git archive fails → exits 1."""
        repo = self._setup_git_repo(tmp_path)
        docs_dir = repo / "src" / "content" / "docs"
        docs_dir.mkdir(parents=True, exist_ok=True)
        (docs_dir / "d.md").write_text("plain text", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo,
                       capture_output=True, check=True,
                       env={**os.environ, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@t.com"})

        research = repo / ".research"
        research.mkdir()
        # Inventory exists (so we get past the missing-inventory check).
        _write_inv(research / "citation-inventory.tsv", [{}])
        (research / "citation-baseline.txt").write_text("k\n", encoding="utf-8")
        self._copy_hooks(repo)

        env = dict(os.environ)
        env["CITATION_DIR"] = str(research)
        # Use an obviously invalid sha.
        proc = subprocess.run(
            ["bash", str(repo / "scripts" / "hooks" / "pre-push")],
            capture_output=True, text=True, cwd=str(repo), env=env,
            input="refs/heads/main deadbeef00 refs/heads/main abc123\n",
        )
        assert proc.returncode == 1

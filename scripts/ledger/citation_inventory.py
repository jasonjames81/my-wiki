from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import tempfile
from datetime import date
from pathlib import Path

from scripts.ledger.check_links import MD_LINK_RE

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

COLUMNS = ["key", "page", "url", "claim", "status", "checked_on",
           "method", "evidence", "first_seen", "ledger_ids"]

LEDGER_MARKER_RE = re.compile(
    r"\{/\*\s*L:\s*(.*?)\s*\*/\}"
)


def _split_ids(text: str) -> tuple[str, ...]:
    """Split ledger-ID string on commas and whitespace, return non-empty."""
    parts = re.split(r"[,\s]+", text.strip())
    return tuple(p for p in parts if p)


# Abbreviations whose trailing punctuation is NOT a sentence boundary.
_ABBR_WORDS = frozenset({"u.s.", "u.k.", "et al.", "e.g.", "i.e.",
                          "vs.", "dr.", "no.", "st."})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _clean(value: str) -> str:
    return value.replace("\t", " ").replace("\n", " ").replace("\r", " ")


def _today(today_str: str | None) -> date:
    if today_str:
        return date.fromisoformat(today_str.strip())
    return date.today()


def _sha16(page: str, url: str, claim_raw: str) -> str:
    raw = f"{page}\x00{url}\x00{claim_raw}"
    h = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return h[:16]


# ---------------------------------------------------------------------------
# Shared link scanner – handles nested brackets & one-level parens in targets
# ---------------------------------------------------------------------------

def _scan_links(line: str):
    """Yield (start, end, url) for every markdown link in *line*.

    Handles arbitrary nesting of ``[...]`` in link text.
    """
    i = 0
    n = len(line)
    while i < n:
        lb = line.find("[", i)
        if lb == -1:
            break
        depth = 0
        j = lb
        while j < n:
            ch = line[j]
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if j >= n or depth != 0:
            i = lb + 1
            continue
        if j + 1 >= n or line[j + 1] != "(":
            i = lb + 1
            continue
        # Find matching ')', allowing one level of parens in target.
        k = j + 2
        paren_depth = 0
        while k < n:
            ch = line[k]
            if ch == "(":
                paren_depth += 1
            elif ch == ")":
                if paren_depth > 0:
                    paren_depth -= 1
                else:
                    # Depth was already zero – this ')' closes the link URL.
                    break
            k += 1
        if k >= n:
            i = lb + 1
            continue
        url = line[j + 2:k]
        yield (lb, k + 1, url)
        i = k + 1


# ---------------------------------------------------------------------------
# Markdown-link → visible-text extraction
# ---------------------------------------------------------------------------

def _reduce_links(text: str) -> str:
    """Replace ``[visible](url)`` with *visible*."""
    i = 0
    result = []
    n = len(text)
    while i < n:
        lb = text.find("[", i)
        if lb == -1:
            result.append(text[i:])
            break
        result.append(text[i:lb])
        depth = 0
        j = lb
        while j < n:
            ch = text[j]
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if j >= n or depth != 0 or j + 1 >= n or text[j + 1] != "(":
            result.append(text[lb:j + 1] if j < n else text[lb:])
            i = lb + 1
            continue
        link_text = text[lb + 1:j]
        result.append(link_text)
        k = j + 2
        paren_depth = 0
        while k < n:
            ch = text[k]
            if ch == "(":
                paren_depth += 1
            elif ch == ")":
                if paren_depth > 0:
                    paren_depth -= 1
                else:
                    break
            k += 1
        i = k + 1
    return "".join(result)


# ---------------------------------------------------------------------------
# Sentence splitting
# ---------------------------------------------------------------------------

_SENTENCE_BOUNDARY_RE = re.compile(r"[.!?]")


def _is_abbr_boundary(text: str, pos: int) -> bool:
    for abbr in _ABBR_WORDS:
        n_len = len(abbr)
        ws = pos - n_len + 1
        if ws < 0:
            continue
        if text[ws:pos + 1].lower() != abbr:
            continue
        if ws > 0 and text[ws - 1].isalnum():
            continue
        return True
    return False


def _mask_spans_and_map(line: str, spans: list[tuple[int, int]]):
    """Build masked string and span_list mapping masked_idx → original idx."""
    parts: list[str] = []
    span_list: list[int] = []
    last = 0
    for s, e in spans:
        seg = line[last:s]
        if seg:
            parts.append(seg)
            span_list.extend(range(last, s))
        parts.append("~" * (e - s))
        span_list.extend([s] * (e - s))
        last = e
    rem = line[last:]
    if rem:
        parts.append(rem)
        span_list.extend(range(last, len(line)))
    # Ensure span_list covers entire masked string even when spans is empty.
    masked_len = sum(len(p) for p in parts)
    while len(span_list) < masked_len:
        span_list.append(len(line) - 1)
    return "".join(parts), span_list


def _find_split_indices(masked: str):
    """Return list of indices in *masked* where sentences split."""
    matches = list(_SENTENCE_BOUNDARY_RE.finditer(masked))
    result = []
    for m in matches:
        pos = m.start()
        # Start scanning from the character AFTER the boundary char.
        tp = m.end()
        while tp < len(masked) and masked[tp] in "')\"'_*''""":
            tp += 1
        ch = masked[tp] if tp < len(masked) else ""
        ok = tp >= len(masked) or ch == " "
        if not ok and ch == "{":
            rest_check = ch
            cp = tp + 1
            while cp < len(masked):
                if masked[cp] == "}":
                    break
                rest_check += masked[cp]
                cp += 1
            # Check for ledger-marker pattern: { /* L:... */ }
            if "/**/L:" in rest_check or ("/*" in rest_check and ":" in rest_check and "/" in rest_check):
                ok = True
        if not ok:
            continue
        if _is_abbr_boundary(masked, pos):
            continue
        result.append(pos)
    return result


def _build_sentence_spans(masked: str, line: str,
                          span_list: list[int], split_indices: list[int]):
    """Yield (orig_start, orig_end, sentence_text) for each sentence."""
    prev_ms = 0
    for bpos in split_indices:
        orig_start = span_list[prev_ms] if prev_ms < len(span_list) else 0
        orig_end = span_list[bpos] + 1 if bpos < len(span_list) else len(line)
        sent = line[orig_start:orig_end].strip()
        # Append trailing ledger-marker spans found right after the boundary.
        if bpos + 1 < len(masked):
            trail = masked[bpos + 1:]
            sp = 0
            while sp < len(trail) and trail[sp] == "~":
                sp += 1
            rest_after = trail[sp:]
            rs = rest_after.lstrip()
            if rs.startswith("{"):
                cp = 0
                while cp < len(rs) and rs[cp] != "}":
                    cp += 1
                if cp > 0:
                    chunk_text = rs[:cp + 1]
                    if "/**/L:" in chunk_text or ("/*" in chunk_text
                                                   and ":" in chunk_text
                                                   and "/" in chunk_text):
                        sent = sent + " " + chunk_text.strip()
        if sent:
            yield (orig_start, orig_end), sent
        prev_ms = bpos + 1
    # Remainder
    if prev_ms <= len(masked):
        count = sum(1 for ii in range(prev_ms, min(prev_ms + 10000, len(masked)))
                     if masked[ii] != "~")
        if count > 0:
            rs = span_list[prev_ms] if prev_ms < len(span_list) else len(line) - 1
            re_ = rs + count
            sent = line[rs:re_].strip()
            if sent:
                yield (rs, min(re_, len(line))), sent


def split_sentences(line: str, link_spans: list[tuple[int, int]] | None = None) -> list[str]:
    """Split *line* at [.!?] followed by optional trailing punctuation then
    space or EOL. Never splits after known abbreviations."""
    if link_spans is None:
        link_spans = []
    masked, sl = _mask_spans_and_map(line, link_spans)
    idxs = _find_split_indices(masked)
    result = []
    for _, sent in _build_sentence_spans(masked, line, sl, idxs):
        result.append(sent)
    return result


# ---------------------------------------------------------------------------
# Claim normalisation
# ---------------------------------------------------------------------------

_CLAIM_MAX = 600


def normalise_claim(text: str) -> str:
    """Markdown links → visible text; strip MDX comments; collapse ws."""
    t = _reduce_links(text)
    t = re.sub(r"\{/\*.*?\*/\}", "", t, flags=re.DOTALL)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _truncate_for_store(claim: str) -> str:
    return claim[:_CLAIM_MAX]


# ---------------------------------------------------------------------------
# Passage extraction
# ---------------------------------------------------------------------------

def extract_passages(line: str, filename: str) -> list[tuple[str, str]]:
    """For every markdown link in *line* return ``(sentence, url)``.

    For table rows (*starts with '|'*) and ``Sources:`` lines the WHOLE
    line is used as the passage (no sentence-splitting).
    """
    stripped = line.lstrip()
    if stripped.startswith("|") or stripped.startswith("Sources:"):
        urls = [(m.group(1), m.start(1)) for m in MD_LINK_RE.finditer(line)]
        return [(line, url) for url, _ in urls] if urls else []

    all_links = list(_scan_links(line))
    if not all_links:
        return []

    link_spans = [(s, e) for s, e, _ in all_links]
    masked, span_list = _mask_spans_and_map(line, link_spans)
    split_idxs = _find_split_indices(masked)
    sent_ranges: list[tuple[int, int]] = []
    sent_texts: list[str] = []
    for rng, stxt in _build_sentence_spans(masked, line, span_list, split_idxs):
        sent_ranges.append(rng)
        sent_texts.append(stxt)

    result: list[tuple[str, str]] = []
    for start, end, url in all_links:
        si = 0
        for i, (st, en) in enumerate(sent_ranges):
            if st <= start < en:
                si = i
                break
        else:
            # Link not in any sentence — assign to last sentence (should not happen
            # with proper span mapping; sentences cover the entire line).
            si = len(sent_texts) - 1 if sent_texts else 0
        result.append((sent_texts[si], url))

    return result


# ---------------------------------------------------------------------------
# Ledger marker detection
# ---------------------------------------------------------------------------

def _find_ledger_ids(sentence: str) -> tuple[str, ...]:
    m = LEDGER_MARKER_RE.search(sentence)
    if m:
        return _split_ids(m.group(1))
    return ()


# ---------------------------------------------------------------------------
# File scanning
# ---------------------------------------------------------------------------

def _scan_docs(docs_dir: Path):
    exts = {".md", ".mdx"}
    for path in sorted(docs_dir.rglob("*")):
        if not path.is_file() or path.suffix not in exts:
            continue
        try:
            rel = path.relative_to(docs_dir).as_posix()
        except ValueError:
            rel = path.as_posix()
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        i = 0
        # Skip YAML front matter only when FIRST line of the file is '---'.
        if i < len(lines) and lines[i].strip() == "---":
            i = 1
            while i < len(lines) and lines[i].strip() != "---":
                i += 1
            if i < len(lines):
                i += 1
        while i < len(lines):
            ln = lines[i]
            if ln.strip().startswith("```"):
                i += 1
                while i < len(lines) and not lines[i].strip().startswith("```"):
                    i += 1
                if i < len(lines):
                    i += 1
                continue
            yield ln, rel
            i += 1


# ---------------------------------------------------------------------------
# Citation extraction
# ---------------------------------------------------------------------------

def _exact_dup_check(existing: dict[str, dict[str, str]],
                      page: str, url: str, claim: str) -> bool:
    for row in existing.values():
        if (row.get("page", "") == page
                and row.get("url", "") == url
                and row.get("claim", "") == claim):
            return True
    return False


def extract_citations(docs_dir: Path) -> list[dict]:
    citations: list[dict] = []
    seen_keys: set[str] = set()
    lines_all = list(_scan_docs(docs_dir))
    existing_rows: dict[str, dict[str, str]] = {}

    for idx, (line, filename) in enumerate(lines_all):
        passages = extract_passages(line, filename)
        for sentence, url in passages:
            normalized = normalise_claim(sentence)
            key = _sha16(filename, url, normalized)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            if _exact_dup_check(existing_rows, filename, url, normalized):
                continue
            ledger_ids = _find_ledger_ids(sentence)
            entry = {
                "key": key, "page": filename, "url": url,
                "claim": normalized, "ledger_ids": ledger_ids,
            }
            citations.append(entry)
            existing_rows[key] = entry
    return citations


# ---------------------------------------------------------------------------
# Inventory I/O
# ---------------------------------------------------------------------------

def read_inventory(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines:
        return []
    header = lines[0].split("\t")
    if header != COLUMNS:
        raise SystemExit(f"invalid inventory columns: {header}")
    rows: list[dict[str, str]] = []
    for ln in lines[1:]:
        if not ln:
            continue
        parts = ln.split("\t")
        if len(parts) != len(COLUMNS):
            continue
        rows.append(dict(zip(COLUMNS, parts)))
    return rows


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=str(path.parent),
        delete=False, newline="\n",
    ) as f:
        f.write(content)
        tmp_path = Path(f.name)
    os.replace(tmp_path, path)


def write_inventory(path: Path, rows: list[dict[str, str]]) -> None:
    sorted_rows = sorted(rows, key=lambda r: (
        r.get("page", ""), r.get("url", ""), r.get("key", "")
    ))
    hdr = "\t".join(COLUMNS) + "\n"
    body = "".join(
        "\t".join(_clean(str(r.get(c, ""))) for c in COLUMNS) + "\n"
        for r in sorted_rows
    )
    _atomic_write(path, hdr + body)


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------

def cmd_update(args: argparse.Namespace) -> int:
    inv_path = Path(args.inventory)
    docs_dir = Path(args.docs)

    led_set: set[str] = set()
    if args.ledger_ids:
        led_path = Path(args.ledger_ids)
        if led_path.exists():
            for ln in led_path.read_text(encoding="utf-8").splitlines():
                s = ln.strip()
                if s:
                    led_set.add(s)

    existing = read_inventory(inv_path)
    by_key: dict[str, dict[str, str]] = {r["key"]: dict(r) for r in existing}

    current = extract_citations(docs_dir)
    current_keys: set[str] = {c["key"] for c in current}
    all_keys = set(by_key.keys()) | current_keys

    removed_path = Path(inv_path.parent / "citation-inventory.removed.tsv")
    old_removed: dict[str, dict[str, str]] = {}
    if removed_path.exists():
        old_removed = {r["key"]: dict(r) for r in read_inventory(removed_path)}

    restored_keys: set[str] = set()
    for ck in current_keys:
        if ck in old_removed:
            restored_keys.add(ck)

    new_rows: list[dict[str, str]] = []
    removed_rows_out: list[dict[str, str]] = []
    today_iso = _today(args.today).isoformat()

    for k in sorted(all_keys):
        # Determine source data for this key
        source_cit = None  # Current extraction data
        if k in current_keys:
            source_cit = next(c for c in current if c["key"] == k)

        is_restored = k in restored_keys
        has_prev = k in by_key
        has_old_removed = k in old_removed

        # Determine status/method/evidence based on source type
        if is_restored:
            # Restored from removed — bring back metadata
            prev = by_key.get(k) or old_removed.pop(k, {})
            old_status = prev.get("status", "unconfirmed")
            old_method = prev.get("method", "")
            rid_old = ()
            if old_method.startswith("ledger "):
                rid_old = tuple(old_method[len("ledger "):].split(","))
            has_valid = (old_method.startswith("ledger ")
                         and rid_old
                         and all(v in led_set for v in rid_old))
            if has_valid:
                status, method, evidence, checked_on = "confirmed", "ledger", \
                    "ledger " + ",".join(sorted(rid_old)), today_iso
            elif rid_old:
                status, method, evidence, checked_on = "unconfirmed", "", "", ""
            else:
                status, method, evidence, checked_on = old_status, "", "", ""
            page = prev.get("page", "")
            url = prev.get("url", "")
            claim = prev.get("claim", "")
            first_seen = prev.get("first_seen", "")
        elif source_cit is not None:
            # Currently extracted (new or unchanged)
            rid = source_cit["ledger_ids"]
            prev = by_key.get(k)
            had_ledger_conf = False
            if prev:
                pm = prev.get("method", "")
                pe = prev.get("evidence", "")
                pl = prev.get("ledger_ids", "")
                if pm == "ledger" and (pl or pe.startswith("ledger ")):
                    had_ledger_conf = True
            if rid and all(v in led_set for v in rid):
                status, method, evidence, checked_on = "confirmed", "ledger", \
                    "ledger " + ",".join(sorted(rid)), today_iso
            elif had_ledger_conf and rid and not all(v in led_set for v in rid):
                # Previously ledger-confirmed but IDs no longer valid
                status, method, evidence, checked_on = "unconfirmed", "", "", ""
            elif prev is not None:
                # Existing entry — preserve its status unless we have a
                # compelling reason to change it.
                status = prev.get("status", "unconfirmed")
                method = prev.get("method", "")
                evidence = prev.get("evidence", "")
                checked_on = prev.get("checked_on", "")
                if rid and all(v in led_set for v in rid):
                    method = "ledger"
                    evidence = "ledger " + ",".join(sorted(rid))
                    checked_on = today_iso
            else:
                status, method, evidence, checked_on = "unconfirmed", "", "", ""
            page = source_cit["page"]
            url = source_cit["url"]
            claim = _truncate_for_store(source_cit["claim"])
            first_seen = today_iso
        else:
            # Orphaned key (no longer extracted, no restore needed) — keep as-is
            prev = by_key.get(k)
            if prev:
                status = prev.get("status", "unconfirmed")
                method = prev.get("method", "")
                evidence = prev.get("evidence", "")
                checked_on = prev.get("checked_on", "")
            else:
                prev_rm = old_removed.get(k, {})
                status = prev_rm.get("status", "unconfirmed")
                method = prev_rm.get("method", "")
                evidence = prev_rm.get("evidence", "")
                checked_on = prev_rm.get("checked_on", "")
            page = prev.get("page", old_removed.get(k, {}).get("page", ""))
            url = prev.get("url", old_removed.get(k, {}).get("url", ""))
            claim = prev.get("claim", old_removed.get(k, {}).get("claim", ""))
            first_seen = prev.get("first_seen", old_removed.get(k, {}).get("first_seen", ""))
            ledger_ids_val = ""
        new_rows.append({
            "key": k, "page": page, "url": url,
            "claim": claim, "status": status,
            "checked_on": checked_on, "method": method,
            "evidence": evidence, "first_seen": first_seen,
            "ledger_ids": source_cit["ledger_ids"] and ",".join(source_cit["ledger_ids"]) or ""
            if source_cit else (prev.get("ledger_ids", "") if prev else ""),
        })

    remaining = {k: v for k, v in old_removed.items() if k not in restored_keys}
    removed_rows_out.extend(remaining.values())

    write_inventory(inv_path, new_rows)
    if removed_rows_out:
        write_inventory(removed_path, removed_rows_out)

    counts: dict[str, int] = {"confirmed": 0, "unconfirmed": 0,
                               "unsupported": 0, "nav": 0}
    for r in new_rows:
        s = r.get("status", "")
        if s in counts:
            counts[s] += 1
    for s in sorted(counts):
        print(f"{s}\t{counts[s]}")
    return 0


def cmd_mark(args: argparse.Namespace) -> int:
    keys_list = list(args.keys or [])
    if args.file:
        keys_list.extend(Path(args.file).read_text(encoding="utf-8").splitlines())
    keys_list = [k.strip() for k in keys_list if k.strip()]
    if not keys_list:
        return 2
    valid_methods = {"", "ledger", "source_text", "human"}
    if args.method not in valid_methods:
        print(f"invalid method: {args.method}. Choices: ledger, source_text, human",
              file=sys.stderr)
        return 2
    inv_path = Path(args.inventory)
    if not inv_path.exists():
        print(f"inventory not found: {inv_path}", file=sys.stderr)
        return 2
    rows = read_inventory(inv_path)
    by_key: dict[str, dict[str, str]] = {r["key"]: r for r in rows}
    if args.status in ("confirmed", "unsupported") and not args.evidence:
        print("mark requires --evidence for confirmed/unsupported", file=sys.stderr)
        return 2
    unknown = [k for k in keys_list if k not in by_key]
    if unknown:
        for k in unknown:
            print(f"unknown: {k}", file=sys.stderr)
        return 2
    today_iso = _today(args.today).isoformat()
    for k in keys_list:
        r = by_key[k]
        r["status"] = args.status
        r["method"] = args.method or ""
        r["evidence"] = args.evidence or ""
        r["checked_on"] = today_iso
    write_inventory(inv_path, list(by_key.values()))
    print(f"marked {len(keys_list)} citation(s)")
    return 0


def cmd_todo(args: argparse.Namespace) -> int:
    inv_path = Path(args.inventory)
    if not inv_path.exists():
        print(f"inventory not found: {inv_path}", file=sys.stderr)
        return 2
    rows = read_inventory(inv_path)
    target = args.status or "unconfirmed"
    selected = [r for r in rows if r.get("status") == target]
    groups: dict[str, list[dict[str, str]]] = {}
    for r in selected:
        groups.setdefault(r["page"], []).append(r)
    out_lines: list[str] = []
    for page in sorted(groups):
        out_lines.append(f"## {page}")
        for r in sorted(groups[page], key=lambda x: x.get("url", "")):
            claim_short = r.get("claim", "").strip()[:120]
            out_lines.append(f"- [ ] {r['key']} {r['url']}")
            out_lines.append(f"    {claim_short}")
    if out_lines:
        print("\n".join(out_lines))
    else:
        print("(none)")
    return 0


def cmd_gate(args: argparse.Namespace) -> int:
    inv_path = Path(args.inventory)
    baseline_path = Path(args.baseline)
    if not inv_path.exists():
        print(f"inventory not found: {inv_path}", file=sys.stderr)
        return 2
    if not baseline_path.exists():
        print(f"baseline not found: {baseline_path}", file=sys.stderr)
        return 2

    baseline_keys: set[str] = set()
    for ln in baseline_path.read_text(encoding="utf-8").splitlines():
        s = ln.strip()
        if s:
            baseline_keys.add(s)

    led_set: set[str] = set()
    if args.ledger_ids:
        led_path = Path(args.ledger_ids)
        if led_path.exists():
            for ln in led_path.read_text(encoding="utf-8").splitlines():
                s = ln.strip()
                if s:
                    led_set.add(s)

    rows = read_inventory(inv_path)
    by_key: dict[str, dict[str, str]] = {r["key"]: r for r in rows}

    current = extract_citations(Path(args.docs))

    if not current:
        print("error: no citations found in docs", file=sys.stderr)
        return 2

    fails: list[tuple[str, str, str]] = []
    for cit in current:
        k = cit["key"]
        if k in baseline_keys:
            continue
        row = by_key.get(k)
        if row is None:
            fails.append((cit["page"], cit["url"], cit["claim"]))
            continue
        row_status = row.get("status", "")
        if row_status == "nav":
            continue
        if row_status == "confirmed":
            continue
        row_ledger_ids = row.get("ledger_ids", "")
        if row_ledger_ids and led_set:
            id_list = [v.strip() for v in row_ledger_ids.split(",") if v.strip()]
            if id_list and all(v in led_set for v in id_list):
                continue
        fails.append((cit["page"], cit["url"], cit["claim"]))

    if fails:
        fails.sort()
        for page, url, claim in fails:
            print(f"{page}\t{url}\t{claim[:120]}")
        return 1
    return 0


def cmd_baseline(args: argparse.Namespace) -> int:
    out_path = Path(args.out)
    if out_path.exists():
        print(f"refusing to overwrite: {out_path}", file=sys.stderr)
        return 2
    docs_dir = Path(args.docs)
    citations = extract_citations(docs_dir)
    keys = sorted({c["key"] for c in citations})
    content = "\n".join(keys) + ("\n" if keys else "")
    _atomic_write(out_path, content)
    print(f"wrote {len(keys)} key(s) to {out_path}")
    return 0


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Citation inventory")
    subparsers = parser.add_subparsers(dest="cmd", required=True)

    p_up = subparsers.add_parser("update")
    p_up.add_argument("--inventory", required=True)
    p_up.add_argument("--docs", required=True)
    p_up.add_argument("--ledger-ids")
    p_up.add_argument("--today")
    p_up.set_defaults(func=cmd_update)

    p_mk = subparsers.add_parser("mark")
    p_mk.add_argument("--inventory", required=True)
    p_mk.add_argument("--keys", nargs="*", default=[])
    p_mk.add_argument("--file")
    p_mk.add_argument("--status", required=True,
                       choices=["confirmed", "unconfirmed",
                                "unsupported", "nav"])
    p_mk.add_argument("--method", default="")
    p_mk.add_argument("--evidence", default="")
    p_mk.add_argument("--today")
    p_mk.set_defaults(func=cmd_mark)

    p_td = subparsers.add_parser("todo")
    p_td.add_argument("--inventory", required=True)
    p_td.add_argument("--status", default="unconfirmed")
    p_td.set_defaults(func=cmd_todo)

    p_gt = subparsers.add_parser("gate")
    p_gt.add_argument("--inventory", required=True)
    p_gt.add_argument("--docs", required=True)
    p_gt.add_argument("--baseline", required=True)
    p_gt.add_argument("--ledger-ids")
    p_gt.set_defaults(func=cmd_gate)

    p_bl = subparsers.add_parser("baseline")
    p_bl.add_argument("--inventory", required=True)
    p_bl.add_argument("--docs", required=True)
    p_bl.add_argument("--out", required=True)
    p_bl.set_defaults(func=cmd_baseline)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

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
           "method", "evidence", "first_seen"]

STATUS_OPTIONS = {"confirmed", "unconfirmed", "unsupported", "nav"}
METHOD_OPTIONS = {"ledger", "source_text", "human", ""}

LEDGER_MARKER_RE = re.compile(r"\{/\*\s*L:([PMS]-\d{2}(?:,[PMS]-\d{2})*)\s*\*/\}")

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
# Markdown-link → visible-text extraction
# ---------------------------------------------------------------------------

_MD_FULL_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]+\)")


def _reduce_links(text: str) -> str:
    """Replace ``[visible](url)`` with *visible*."""
    return _MD_FULL_LINK_RE.sub(r"\1", text)


# ---------------------------------------------------------------------------
# Sentence splitting
# ---------------------------------------------------------------------------

_SENTENCE_BOUNDARY_RE = re.compile(r"[.!?]")


def _is_abbr_boundary(text: str, pos: int) -> bool:
    """Check if position *pos* (the boundary char index) falls inside an
    abbreviation.  E.g. for "Dr. Smith", the '.' at position 2 is inside
    "Dr." and should NOT trigger a split.  Also rejects partial-word
    matches like 'st.' inside 'First'.
    """
    for abbr in _ABBR_WORDS:
        n = len(abbr)
        window_start = pos - n + 1
        if window_start < 0:
            continue
        if text[window_start:pos + 1].lower() != abbr:
            continue
        # Word-boundary check: char before the abbr must be space or BOS.
        if window_start > 0 and text[window_start - 1].isalnum():
            continue
        return True
    return False


def split_sentences(text: str) -> list[str]:
    """Split *text* at [.!?] followed by space or EOL.

    Never splits after known abbreviations.  The boundary character is
    included in the returned sentence.
    """
    matches = list(_SENTENCE_BOUNDARY_RE.finditer(text))
    splits: list[int] = []
    for m in matches:
        pos = m.start()
        after = text[m.end():]
        ok = (not after or after[0] == " ") and pos >= 3
        if not ok:
            continue
        if _is_abbr_boundary(text, pos):
            continue
        splits.append(pos)
    sentences: list[str] = []
    prev_end = 0
    for s in splits:
        sent = text[prev_end:s + 1]  # include boundary char
        stripped = sent.strip()
        if stripped:
            sentences.append(stripped)
        prev_end = s + 1
    rest = text[prev_end:].strip()
    if rest:
        sentences.append(rest)
    return [s for s in sentences if s]


# ---------------------------------------------------------------------------
# Claim normalisation
# ---------------------------------------------------------------------------

_CLAIM_MAX = 600


def normalise_claim(text: str) -> str:
    """Markdown links → visible text; strip MDX comments; collapse ws; cap.

    Returns the truncated form.  The hash key uses this SAME text.
    """
    t = _reduce_links(text)
    t = re.sub(r"\{/\*.*?\*/\}", "", t, flags=re.DOTALL)
    t = re.sub(r"\s+", " ", t).strip()
    return t[:_CLAIM_MAX]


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
        # Whole-line passage – every link gets the full row.
        urls = [(m.group(1), m.start(1)) for m in MD_LINK_RE.finditer(line)]
        return [(line, url) for url, _ in urls] if urls else []

    matches = list(MD_LINK_RE.finditer(line))
    if not matches:
        return []

    sentences = split_sentences(line)
    if not sentences:
        return []

    result: list[tuple[str, str]] = []
    # Build cumulative offsets for original-text-position → sentence mapping.
    cum = 0
    sen_bounds: list[tuple[int, int]] = []
    for sen in sentences:
        sen_bounds.append((cum, cum + len(sen)))
        cum += len(sen)

    for m in matches:
        abs_pos = m.start(1)
        # Find which sentence contains abs_pos.
        si = 0
        for i, (st, en) in enumerate(sen_bounds):
            if st <= abs_pos < en:
                si = i
                break
        sent = sentences[si] if si < len(sentences) else sentences[-1]
        result.append((sent, m.group(1)))

    return result


# ---------------------------------------------------------------------------
# Ledger marker detection
# ---------------------------------------------------------------------------

def _find_ledger_ids(sentence: str, next_line: str | None) -> tuple[str, ...]:
    m = LEDGER_MARKER_RE.search(sentence)
    if m:
        return tuple(m.group(1).split(","))
    if next_line is not None:
        ml = LEDGER_MARKER_RE.search(next_line)
        if ml:
            return tuple(ml.group(1).split(","))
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
        while i < len(lines):
            ln = lines[i]
            # Skip YAML front matter.
            if ln.strip() == "---":
                i += 1
                while i < len(lines) and lines[i].strip() != "---":
                    i += 1
                i += 1
                continue
            # Skip fenced code blocks.
            if ln.strip().startswith("```"):
                i += 1
                while i < len(lines) and not lines[i].strip().startswith("```"):
                    i += 1
                i += 1
                continue
            yield ln, rel
            i += 1


# ---------------------------------------------------------------------------
# Citation extraction
# ---------------------------------------------------------------------------

def extract_citations(docs_dir: Path) -> list[dict]:
    citations: list[dict] = []
    seen_keys: set[str] = set()

    lines_all = list(_scan_docs(docs_dir))
    for idx, (line, filename) in enumerate(lines_all):
        nxt = lines_all[idx + 1][0] if idx + 1 < len(lines_all) else None
        passages = extract_passages(line, filename)
        for sentence, url in passages:
            normalized = normalise_claim(sentence)
            key = _sha16(filename, url, normalized)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            ledger_ids = _find_ledger_ids(sentence, nxt)
            citations.append({
                "key": key, "page": filename, "url": url,
                "claim": normalized, "ledger_ids": ledger_ids,
            })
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

    led_ids_file = args.ledger_ids
    if led_ids_file:
        led_path = Path(led_ids_file)
    else:
        led_path = Path(inv_path.parent / "citation-ledger-ids.txt")

    led_set: set[str] = set()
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
        if k in current_keys:
            if k not in by_key:
                # New citation from docs (not previously seen).
                cit = next(c for c in current if c["key"] == k)
                rid = cit["ledger_ids"]
                if rid and all(v in led_set for v in rid):
                    status, method, evidence = "confirmed", "ledger", \
                        "ledger " + ",".join(sorted(rid))
                else:
                    status, method, evidence = "unconfirmed", "", ""
                new_rows.append({
                    "key": k, "page": cit["page"], "url": cit["url"],
                    "claim": cit["claim"], "status": status,
                    "checked_on": "", "method": method,
                    "evidence": evidence, "first_seen": today_iso,
                })
            elif k not in restored_keys:
                # Existing row that also appears in current docs — keep it.
                row = by_key[k]
                row.setdefault("first_seen", "")
                new_rows.append(row)
            # restored_keys: was removed, came back → restore.
        else:
            # Key no longer in current docs.
            if k in restored_keys:
                old = old_removed.pop(k, {})
                new_rows.append({
                    "key": k, "page": old.get("page", ""),
                    "url": old.get("url", ""), "claim": old.get("claim", ""),
                    "status": old.get("status", "unconfirmed"),
                    "checked_on": "", "method": "", "evidence": "",
                    "first_seen": old.get("first_seen", today_iso),
                })
            elif k in by_key:
                # Check if the page of this old key still exists in current docs.
                old_page = by_key[k].get("page", "")
                pages_in_docs = {c["page"] for c in current}
                if old_page not in pages_in_docs:
                    # Entire page gone → move to removed.
                    removed_rows_out.append(dict(by_key[k]))
                else:
                    # Page still exists (just different claim text) → keep row.
                    row = dict(by_key[k])
                    row.setdefault("first_seen", "")
                    new_rows.append(row)

    remaining = {k: v for k, v in old_removed.items() if k not in restored_keys}
    removed_rows_out.extend(remaining.values())

    write_inventory(inv_path, new_rows)
    if removed_rows_out:
        write_inventory(removed_path, removed_rows_out)

    counts: dict[str, int] = {s: 0 for s in STATUS_OPTIONS}
    for r in new_rows:
        s = r.get("status", "")
        if s in counts:
            counts[s] += 1
    for s in sorted(counts):
        print(f"{s}\t{counts[s]}")
    return 0


def cmd_mark(args: argparse.Namespace) -> int:
    inv_path = Path(args.inventory)
    if not inv_path.exists():
        print(f"inventory not found: {inv_path}", file=sys.stderr)
        return 2
    rows = read_inventory(inv_path)
    by_key: dict[str, dict[str, str]] = {r["key"]: r for r in rows}
    keys_list: list[str] = list(args.keys or [])
    if args.file:
        keys_list.extend(Path(args.file).read_text(encoding="utf-8").splitlines())
    keys_list = [k.strip() for k in keys_list if k.strip()]
    if not keys_list:
        return 2
    evidence = args.evidence or ""
    if args.status in ("confirmed", "unsupported") and not evidence:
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
        r["evidence"] = evidence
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
        out_lines.append(f"- [{page}]")
        for r in sorted(groups[page], key=lambda x: x.get("url", "")):
            claim_short = r.get("claim", "").strip()[:120]
            out_lines.append(f"  {r['key']} {r['url']}: {claim_short}")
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

    led_ids_file = args.ledger_ids
    led_set: set[str] = set()
    if led_ids_file:
        led_path = Path(led_ids_file)
        if led_path.exists():
            for ln in led_path.read_text(encoding="utf-8").splitlines():
                s = ln.strip()
                if s:
                    led_set.add(s)

    rows = read_inventory(inv_path)
    by_key: dict[str, dict[str, str]] = {r["key"]: r for r in rows}

    current = extract_citations(Path(args.docs))

    fails: list[tuple[str, str, str]] = []
    for cit in current:
        k = cit["key"]
        if k in baseline_keys:
            continue
        row = by_key.get(k)
        if row is None:
            fails.append((cit["page"], cit["url"], cit["claim"]))
            continue
        # Citation passes gate if status is "confirmed" (manual mark or
        # ledger-auto-confirm both produce status=confirmed).
        if row["status"] == "confirmed":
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
# CLI wiring  (each subcommand carries its own --inventory)
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Citation inventory")
    subparsers = parser.add_subparsers(dest="cmd", required=True)

    # --- update ---
    p_up = subparsers.add_parser("update")
    p_up.add_argument("--inventory", required=True)
    p_up.add_argument("--docs", required=True)
    p_up.add_argument("--ledger-ids")
    p_up.add_argument("--today")
    p_up.set_defaults(func=cmd_update)

    # --- mark ---
    p_mk = subparsers.add_parser("mark")
    p_mk.add_argument("--inventory", required=True)
    p_mk.add_argument("--keys", nargs="*", default=[])
    p_mk.add_argument("--file")
    p_mk.add_argument("--status", required=True, choices=sorted(STATUS_OPTIONS))
    p_mk.add_argument("--method", default="")
    p_mk.add_argument("--evidence", default="")
    p_mk.add_argument("--today")
    p_mk.set_defaults(func=cmd_mark)

    # --- todo ---
    p_td = subparsers.add_parser("todo")
    p_td.add_argument("--inventory", required=True)
    p_td.add_argument("--status", default="unconfirmed")
    p_td.set_defaults(func=cmd_todo)

    # --- gate ---
    p_gt = subparsers.add_parser("gate")
    p_gt.add_argument("--inventory", required=True)
    p_gt.add_argument("--docs", required=True)
    p_gt.add_argument("--baseline", required=True)
    p_gt.add_argument("--ledger-ids")
    p_gt.set_defaults(func=cmd_gate)

    # --- baseline ---
    p_bl = subparsers.add_parser("baseline")
    p_bl.add_argument("--inventory", required=True)
    p_bl.add_argument("--docs", required=True)
    p_bl.add_argument("--out", required=True)
    p_bl.set_defaults(func=cmd_baseline)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import tempfile
from datetime import date
from pathlib import Path

COLUMNS = [
    "key", "page", "url", "claim", "status",
    "checked_on", "method", "evidence", "first_seen", "ledger_ids",
]
STATUSES = {"confirmed", "unconfirmed", "unsupported", "nav"}
METHODS = {"ledger", "source_text", "human"}
MARKER_RE = re.compile(r"\{/\*.*?\*/\}")
LEDGER_RE = re.compile(r"\{/\*\s*L:\s*([^}]*?)\*/\}")
ID_RE = re.compile(r"[A-Z]+-\d+")
ABBR_RE = re.compile(
    r"(?<!\w)(?:U\.S\.|U\.K\.|et\ al\.|e\.g\.|i\.e\.|vs\.|Dr\.|No\.|St\.)"
)


def scan_links(line: str):
    i, n = 0, len(line)
    while i < n:
        if line[i] != "[":
            i += 1
            continue
        start = i
        is_image = start > 0 and line[start - 1] == "!"
        # balanced [] in text
        depth, j = 0, i
        while j < n:
            c = line[j]
            if c == "[":
                depth += 1
            elif c == "]":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if j >= n or depth != 0 or j + 1 >= n or line[j + 1] != "(":
            i += 1
            continue
        # balanced () in target
        k = j + 2
        pdepth = 0
        while k < n:
            c = line[k]
            if c == "(":
                pdepth += 1
            elif c == ")":
                if pdepth == 0:
                    break
                pdepth -= 1
            k += 1
        if k >= n:
            i += 1
            continue
        end = k + 1
        text = line[i + 1 : j]
        url = line[j + 2 : k]
        yield (start, end, text, url, is_image)
        i = end


def _mask_line(line: str):
    mask = list(line)
    spans = []
    for start, end, _text, _url, _img in scan_links(line):
        spans.append((start, end))
        for i in range(start, end):
            mask[i] = "x"
    for m in MARKER_RE.finditer(line):
        s, e = m.start(), m.end()
        spans.append((s, e))
        for i in range(s, e):
            if mask[i] != "x":
                mask[i] = " "
    return "".join(mask), spans


def _is_abbrev(masked: str, dot_idx: int) -> bool:
    # check known abbreviations ending at dot_idx (inclusive of final dot)
    for m in ABBR_RE.finditer(masked):
        if m.end() - 1 == dot_idx:
            # "et al." also when followed by space and year - it's in ABBR_RE already
            return True
    return False


def _sentence_spans(line: str):
    stripped = line.lstrip()
    if stripped.startswith("|") or stripped.startswith("Sources:"):
        return [(0, len(line))]
    masked, _ = _mask_line(line)
    n = len(line)
    closers = set(')\"\'*_\u201d\u2019')
    spans = []
    start = 0
    i = 0
    while i < n:
        ch = masked[i]
        if ch in ".!?":
            if _is_abbrev(masked, i):
                i += 1
                continue
            j = i + 1
            while j < n and masked[j] in closers:
                j += 1
            if j >= n or masked[j] == " ":
                spans.append((start, j))
                start = j
                i = j
                continue
        i += 1
    if start < n or not spans:
        spans.append((start, n))
    # merge empty trailing? ensure coverage
    if not spans:
        spans = [(0, n)]
    # fix gaps/coverage - spans should cover whole line
    covered = []
    cur = 0
    for s, e in spans:
        if s > cur:
            # shouldn't happen, but be safe
            covered.append((cur, s))
        covered.append((max(s, cur), e))
        cur = e
    if cur < n:
        covered.append((cur, n))
    # normalize: remove empty except maybe not needed; keep as is
    return [(s, e) for s, e in covered if s < e or (s == e == n)] or [(0, n)]


def _markers_in_span(line: str, s: int, e: int):
    ids = []
    for m in LEDGER_RE.finditer(line, s, e):
        for mid in ID_RE.findall(m.group(1)):
            if mid not in ids:
                ids.append(mid)
    # also include other marker objects? no, only L: markers count for ledger_ids
    return ids


def _span_ledger_ids(line: str, spans: list[tuple[int, int]]):
    result = []
    for idx, (s, e) in enumerate(spans):
        ids = []
        # markers belonging to this span
        for m in MARKER_RE.finditer(line):
            ms, me = m.start(), m.end()
            owner = None
            for j, (ss, se) in enumerate(spans):
                if ss <= ms < se:
                    owner = j
                    break
            if owner is None:
                # marker at very end? check if starts at end of last span
                for j, (ss, se) in enumerate(spans):
                    if ms == se:
                        owner = j
                        break
            if owner != idx:
                continue
            # check reassignment: if owner == idx and only spaces/other comments between end of prev span and marker
            # then belongs to previous span
            if idx > 0:
                prev_end = spans[idx - 1][1]
                if ms >= prev_end:
                    between = line[prev_end:ms]
                    # remove other comments from between
                    between_wo = MARKER_RE.sub("", between)
                    if between_wo.strip() == "":
                        # belongs to previous span
                        continue
            lm = LEDGER_RE.fullmatch(m.group(0))
            if lm:
                for mid in ID_RE.findall(lm.group(1)):
                    if mid not in ids:
                        ids.append(mid)
        result.append(tuple(ids))

    # handle markers that were reassigned to previous span - we skipped them above when owner==idx
    # but we need to add them to prev span. Easier: do assignment pass.
    assigned = [[] for _ in spans]
    for m in MARKER_RE.finditer(line):
        ms = m.start()
        owner = None
        for j, (ss, se) in enumerate(spans):
            if ss <= ms < se or ms == se == len(line) and j == len(spans) - 1:
                if ss <= ms < se:
                    owner = j
                    break
        if owner is None:
            # marker exactly at boundary - find which span it falls after
            for j, (ss, se) in enumerate(spans):
                if ms == se:
                    owner = j
                    break
        if owner is None:
            for j, (ss, se) in enumerate(spans):
                if ss <= ms <= se:
                    owner = j
                    break
        if owner is None:
            continue
        if owner > 0:
            prev_end = spans[owner - 1][1]
            if ms >= prev_end:
                between = line[prev_end:ms]
                between_wo = MARKER_RE.sub("", between)
                if between_wo.strip() == "":
                    owner = owner - 1
        lm = LEDGER_RE.fullmatch(m.group(0))
        if lm:
            for mid in ID_RE.findall(lm.group(1)):
                if mid not in assigned[owner]:
                    assigned[owner].append(mid)
    return [tuple(x) for x in assigned]


def _claim_text(line: str, s: int, e: int) -> str:
    chunk = line[s:e]
    # replace links with text, remove comments
    out = []
    i = 0
    n = len(chunk)
    while i < n:
        # comment?
        if chunk.startswith("{/*", i):
            m = MARKER_RE.match(chunk, i)
            if m:
                i = m.end()
                continue
        if chunk[i] == "[":
            # try parse link
            # use scan_links on chunk? easier: manual
            # find balanced []
            depth = 0
            j = i
            ok = False
            while j < n:
                c = chunk[j]
                if c == "[":
                    depth += 1
                elif c == "]":
                    depth -= 1
                    if depth == 0:
                        ok = True
                        break
                j += 1
            if ok and j + 1 < n and chunk[j + 1] == "(":
                # parse target
                k = j + 2
                pdepth = 0
                target_ok = False
                while k < n:
                    c = chunk[k]
                    if c == "(":
                        pdepth += 1
                    elif c == ")":
                        if pdepth == 0:
                            target_ok = True
                            break
                        pdepth -= 1
                    k += 1
                if target_ok:
                    link_text = chunk[i + 1 : j]
                    out.append(link_text)
                    i = k + 1
                    continue
        out.append(chunk[i])
        i += 1
    text = "".join(out)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _iter_docs(docs_dir: Path):
    for p in sorted(docs_dir.rglob("*")):
        if not p.is_file():
            continue
        if p.suffix not in {".md", ".mdx"}:
            continue
        yield p


def extract_citations(docs_dir: Path) -> list[dict]:
    citations = []
    seen = set()
    for path in _iter_docs(docs_dir):
        page = path.relative_to(docs_dir).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except Exception:
            continue
        lines = text.splitlines()
        i = 0
        # front matter only when first line is ---
        if lines and lines[0] == "---":
            i = 1
            while i < len(lines) and lines[i] != "---":
                i += 1
            i += 1 if i < len(lines) else 0
        in_code = False
        while i < len(lines):
            line = lines[i]
            stripped = line.lstrip()
            if stripped.startswith("```"):
                in_code = not in_code
                i += 1
                continue
            if in_code:
                i += 1
                continue
            spans = _sentence_spans(line)
            span_ids = _span_ledger_ids(line, spans)
            for idx, (s, e) in enumerate(spans):
                # find citations in this span
                for start, end, _text, url, is_image in scan_links(line):
                    if not (s <= start < e):
                        continue
                    if is_image:
                        continue
                    if not (url.startswith("http://") or url.startswith("https://")):
                        continue
                    claim = _claim_text(line, s, e)
                    key = hashlib.sha256(f"{page}\0{url}\0{claim}".encode("utf-8")).hexdigest()[:16]
                    if key in seen:
                        continue
                    seen.add(key)
                    citations.append({
                        "key": key,
                        "page": page,
                        "url": url,
                        "claim": claim,
                        "ledger_ids": span_ids[idx],
                    })
            i += 1
    return citations


def _atomic_write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".tsv")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def read_inventory(path: Path) -> list[dict]:
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    if text == "":
        raise SystemExit(f"empty inventory: {path}")
    lines = text.splitlines()
    if not lines:
        raise SystemExit(f"empty inventory: {path}")
    header = lines[0].split("\t")
    if header != COLUMNS:
        raise SystemExit(f"bad inventory header in {path}: {header}")
    rows = []
    for n, line in enumerate(lines[1:], start=2):
        parts = line.split("\t")
        if len(parts) != len(COLUMNS):
            raise SystemExit(f"bad row field count in {path}:{n}: {len(parts)}")
        row = dict(zip(COLUMNS, parts))
        row["ledger_ids"] = tuple(x for x in row["ledger_ids"].split(",") if x)
        rows.append(row)
    return rows


def write_inventory(path: Path, rows: list[dict]):
    rows = sorted(rows, key=lambda r: (r["page"], r["url"], r["key"]))
    out = ["\t".join(COLUMNS)]
    for r in rows:
        vals = []
        for c in COLUMNS:
            v = r.get(c, "")
            if c == "claim":
                v = str(v)[:600]
            elif c == "ledger_ids":
                if isinstance(v, (tuple, list)):
                    v = ",".join(v)
                else:
                    v = str(v)
            else:
                v = str(v)
            v = v.replace("\t", " ").replace("\n", " ").replace("\r", " ")
            vals.append(v)
        out.append("\t".join(vals))
    _atomic_write(path, "\n".join(out) + "\n")


def _load_ledger_ids(path: str | None) -> set[str] | None:
    if not path:
        return None
    p = Path(path)
    if not p.exists():
        return set()
    ids = set()
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            ids.add(line)
    return ids


def cmd_update(args) -> int:
    inv = Path(args.inventory)
    docs = Path(args.docs)
    today = args.today or date.today().isoformat()
    ledger_ids = _load_ledger_ids(args.ledger_ids)
    current = extract_citations(docs)
    if not current:
        print("no citations found", file=sys.stderr)
        return 2

    existing_rows = []
    removed_rows = []
    removed_path = Path(str(inv) + ".removed.tsv")
    if inv.exists():
        existing_rows = read_inventory(inv)
    if removed_path.exists():
        removed_rows = read_inventory(removed_path)

    by_key = {r["key"]: r for r in existing_rows}
    removed_by_key = {r["key"]: r for r in removed_rows}

    current_keys = {c["key"] for c in current}
    out_rows = []
    counts = {"confirmed": 0, "unconfirmed": 0, "unsupported": 0, "nav": 0}

    for c in current:
        key = c["key"]
        base = None
        if key in by_key:
            base = dict(by_key[key])
        elif key in removed_by_key:
            base = dict(removed_by_key.pop(key))
        else:
            base = {
                "key": key, "page": c["page"], "url": c["url"], "claim": c["claim"],
                "status": "unconfirmed", "checked_on": "", "method": "", "evidence": "",
                "first_seen": today, "ledger_ids": (),
            }
        base["key"] = key
        base["page"] = c["page"]
        base["url"] = c["url"]
        base["claim"] = c["claim"]
        base["ledger_ids"] = tuple(c["ledger_ids"])
        ids = base["ledger_ids"]
        if ids and ledger_ids is not None and all(x in ledger_ids for x in ids) and base.get("status") == "unconfirmed":
            base["status"] = "confirmed"
            base["method"] = "ledger"
            base["evidence"] = "ledger " + ",".join(ids)
            base["checked_on"] = today
        if base.get("method") == "ledger":
            ok = bool(ids) and ledger_ids is not None and all(x in ledger_ids for x in ids)
            if not ok:
                base["status"] = "unconfirmed"
                base["method"] = ""
                base["evidence"] = ""
                base["checked_on"] = ""
        st = base.get("status", "unconfirmed")
        if st not in counts:
            st = "unconfirmed"
            base["status"] = st
        counts[st] += 1
        out_rows.append(base)

    new_removed = []
    for r in existing_rows:
        if r["key"] not in current_keys:
            new_removed.append(r)
    # keep removed rows that were not restored
    for r in removed_by_key.values():
        if r["key"] not in current_keys:
            new_removed.append(r)

    write_inventory(inv, out_rows)
    write_inventory(removed_path, new_removed)
    for k in ["confirmed", "unconfirmed", "unsupported", "nav"]:
        print(f"{k}\t{counts[k]}")
    return 0


def cmd_mark(args) -> int:
    inv = Path(args.inventory)
    today = args.today or date.today().isoformat()
    status = args.status
    method = args.method
    evidence = args.evidence
    keys = args.keys
    if status not in STATUSES:
        raise SystemExit(f"bad status: {status}")
    if method not in METHODS:
        raise SystemExit(f"bad method: {method}")
    if not evidence:
        print("evidence required", file=sys.stderr)
        return 2
    if not inv.exists():
        print(f"inventory not found: {inv}", file=sys.stderr)
        return 2
    rows = read_inventory(inv)
    by_key = {r["key"]: r for r in rows}
    unknown = [k for k in keys if k not in by_key]
    if unknown:
        print("unknown keys: " + ", ".join(unknown), file=sys.stderr)
        return 2
    for k in keys:
        r = by_key[k]
        r["status"] = status
        r["method"] = method
        r["evidence"] = evidence
        r["checked_on"] = today
    write_inventory(inv, rows)
    print(f"marked {len(keys)}")
    return 0


def cmd_todo(args) -> int:
    inv = Path(args.inventory)
    status = args.status
    rows = read_inventory(inv) if inv.exists() else []
    rows = [r for r in rows if r.get("status") == status]
    rows = sorted(rows, key=lambda r: (r["page"], r["url"], r["key"]))
    by_page = {}
    for r in rows:
        by_page.setdefault(r["page"], []).append(r)
    for page in sorted(by_page):
        print(f"## {page}")
        for r in by_page[page]:
            print(f"- [ ] {r['key']} {r['url']}")
            print(f"    {r['claim']}")
    return 0


def cmd_gate(args) -> int:
    inv = Path(args.inventory)
    docs = Path(args.docs)
    baseline_path = Path(args.baseline)
    ledger_ids = _load_ledger_ids(args.ledger_ids)
    if not inv.exists():
        print(f"missing inventory: {inv}", file=sys.stderr)
        return 2
    if not baseline_path.exists():
        print(f"missing baseline: {baseline_path}", file=sys.stderr)
        return 2
    baseline = set()
    for line in baseline_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            baseline.add(line)
    rows = read_inventory(inv)
    by_key = {r["key"]: r for r in rows}
    current = extract_citations(docs)
    if not current:
        print("no citations found", file=sys.stderr)
        return 2
    failures = []
    for c in current:
        key = c["key"]
        row = by_key.get(key)
        if row and row.get("status") == "unsupported":
            failures.append(c)
            continue
        if key in baseline:
            continue
        if row and row.get("status") in {"confirmed", "nav"}:
            continue
        ids = tuple(c.get("ledger_ids", ()))
        if ids and ledger_ids is not None and all(x in ledger_ids for x in ids):
            continue
        failures.append(c)
    for c in failures:
        claim = str(c["claim"]).replace("\t", " ").replace("\n", " ")
        print(f"{c['page']}\t{c['url']}\t{claim}")
    return 1 if failures else 0


def cmd_baseline(args) -> int:
    docs = Path(args.docs)
    out = Path(args.out)
    if out.exists():
        print(f"baseline exists: {out}", file=sys.stderr)
        return 2
    current = extract_citations(docs)
    keys = sorted({c["key"] for c in current})
    _atomic_write(out, "".join(k + "\n" for k in keys))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="citation_inventory")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_up = sub.add_parser("update")
    p_up.add_argument("--inventory", required=True)
    p_up.add_argument("--docs", required=True)
    p_up.add_argument("--ledger-ids")
    p_up.add_argument("--today")
    p_up.set_defaults(func=cmd_update)

    p_mk = sub.add_parser("mark")
    p_mk.add_argument("--inventory", required=True)
    p_mk.add_argument("--status", required=True, choices=sorted(STATUSES))
    p_mk.add_argument("--method", required=True, choices=sorted(METHODS))
    p_mk.add_argument("--evidence", required=True)
    p_mk.add_argument("--today")
    p_mk.add_argument("keys", nargs="+")
    p_mk.set_defaults(func=cmd_mark)

    p_td = sub.add_parser("todo")
    p_td.add_argument("--inventory", required=True)
    p_td.add_argument("--status", default="unconfirmed")
    p_td.set_defaults(func=cmd_todo)

    p_gt = sub.add_parser("gate")
    p_gt.add_argument("--inventory", required=True)
    p_gt.add_argument("--docs", required=True)
    p_gt.add_argument("--baseline", required=True)
    p_gt.add_argument("--ledger-ids")
    p_gt.set_defaults(func=cmd_gate)

    p_bl = sub.add_parser("baseline")
    p_bl.add_argument("--docs", required=True)
    p_bl.add_argument("--out", required=True)
    p_bl.set_defaults(func=cmd_baseline)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

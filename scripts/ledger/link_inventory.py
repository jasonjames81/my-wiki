from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

from scripts.ledger.check_links import _get, extract_urls

COLUMNS = ["url", "status", "checked_on", "method", "title", "pages", "first_seen", "note"]
STATUSES = {"ok", "doi_ok", "human_ok", "needs_check", "dead"}
METHODS = {"http", "doi", "doi-in-url", "human", ""}


def _clean(value: str) -> str:
    return value.replace("\t", " ").replace("\n", " ").replace("\r", " ")


def _parse_date(s: str) -> date:
    return datetime.strptime(s.strip(), "%Y-%m-%d").date()


def _today(today: str | None) -> date:
    if today:
        return _parse_date(today)
    return date.today()


def doi_of(url: str) -> tuple[str, str] | None:
    try:
        parsed = urllib.parse.urlsplit(url)
    except Exception:
        return None
    host = (parsed.hostname or "").lower()
    if host in {"doi.org", "dx.doi.org"}:
        doi = urllib.parse.unquote(parsed.path.lstrip("/"))
        if doi:
            return doi, "doi"
        return None
    if host == "www.aeaweb.org":
        qs = urllib.parse.parse_qs(parsed.query)
        for v in qs.get("id", []):
            if v.startswith("10."):
                return urllib.parse.unquote(v), "doi-in-url"
        return None
    if host in {"onlinelibrary.wiley.com", "journals.sagepub.com", "www.journals.uchicago.edu"}:
        path = urllib.parse.unquote(parsed.path)
        m = re_match_doi_path(path)
        if m:
            return m, "doi-in-url"
    return None


def re_match_doi_path(path: str) -> str | None:
    import re

    m = re.search(r"/doi/(?:abs/|full/|pdf/|epdf/)?(10\.[^\s?#]+)", path)
    if not m:
        return None
    doi = m.group(1)
    # strip trailing punctuation that is unlikely part of DOI in URL path segments? keep as-is per extraction
    return doi


def _get_json(url: str, timeout: float) -> dict | None:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; link-check)"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            try:
                body = e.read()
            except Exception:
                return None
        else:
            return None
    except Exception:
        return None
    try:
        data = json.loads(body.decode("utf-8"))
    except Exception:
        return None
    if isinstance(data, dict):
        return data
    return None


def _crossref_title(doi: str, timeout: float) -> str:
    url = "https://api.crossref.org/works/" + urllib.parse.quote(doi, safe="/")
    data = _get_json(url, timeout)
    if not data:
        return ""
    try:
        msg = data.get("message") or {}
        titles = msg.get("title") or []
        if titles and isinstance(titles[0], str):
            return _clean(titles[0])
    except Exception:
        return ""
    return ""


def check(url: str, timeout: float) -> tuple[str, str, str]:
    doi_info = doi_of(url)
    if doi_info:
        doi, method = doi_info
        handle_url = "https://doi.org/api/handles/" + urllib.parse.quote(doi, safe="/")
        data = _get_json(handle_url, timeout)
        if data is not None:
            rc = data.get("responseCode")
            if rc == 1:
                return "doi_ok", method, _crossref_title(doi, timeout)
            if rc == 100:
                return "dead", method, ""
            # any other code -> fall through to HTTP
        else:
            # JSON None -> fall through to HTTP
            pass
    status_code = _get(url, timeout)
    if 200 <= status_code <= 399:
        return "ok", "http", ""
    if status_code in {404, 410}:
        return "dead", "http", ""
    return "needs_check", "http", ""


def read_inventory(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines:
        return []
    header = lines[0].split("\t")
    if header != COLUMNS:
        missing = [c for c in COLUMNS if c not in header]
        if missing or header != COLUMNS:
            print(f"missing or invalid inventory columns: {header}", file=sys.stderr)
            raise SystemExit(2)
    rows: list[dict[str, str]] = []
    for line in lines[1:]:
        if line == "":
            continue
        parts = line.split("\t")
        if len(parts) != len(COLUMNS):
            print(f"invalid inventory row: {line}", file=sys.stderr)
            raise SystemExit(2)
        rows.append(dict(zip(COLUMNS, parts)))
    return rows


def write_inventory(path: Path, rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    sorted_rows = sorted(rows, key=lambda r: r.get("url", ""))
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=str(path.parent), delete=False, newline="\n"
    ) as tmp:
        tmp_path = Path(tmp.name)
        tmp.write("\t".join(COLUMNS) + "\n")
        for row in sorted_rows:
            vals = [_clean(str(row.get(c, ""))) for c in COLUMNS]
            tmp.write("\t".join(vals) + "\n")
    os.replace(tmp_path, path)


def _scan_docs(docs_dir: Path) -> dict[str, set[str]]:
    mapping: dict[str, set[str]] = {}
    files = [p for p in docs_dir.rglob("*") if p.is_file() and p.suffix in {".md", ".mdx"}]
    for path in files:
        try:
            rel = path.relative_to(docs_dir).as_posix()
        except Exception:
            rel = path.as_posix()
        urls = extract_urls([path])
        for url in urls:
            mapping.setdefault(url, set()).add(rel)
    return mapping


def cmd_update(args: argparse.Namespace) -> int:
    inventory_path = Path(args.inventory)
    docs_dir = Path(args.docs)
    today = _today(args.today)
    recheck_days = int(args.recheck_days)
    timeout = float(args.timeout)

    if inventory_path.exists():
        rows = read_inventory(inventory_path)
    else:
        rows = []
    by_url = {r["url"]: r for r in rows}

    current = _scan_docs(docs_dir)
    all_urls = set(by_url.keys()) | set(current.keys())

    for url in sorted(all_urls):
        pages = ",".join(sorted(current.get(url, set())))
        if url not in by_url:
            status, method, title = check(url, timeout)
            by_url[url] = {
                "url": url,
                "status": status,
                "checked_on": today.isoformat(),
                "method": method,
                "title": title,
                "pages": pages,
                "first_seen": today.isoformat(),
                "note": "",
            }
            continue

        row = by_url[url]
        row["pages"] = pages
        if row.get("status") == "human_ok" or (row.get("status") == "dead" and row.get("method") == "human"):
            continue
        status = row.get("status", "")
        should_check = False
        if status in {"needs_check", "dead"}:
            should_check = True
        elif status in {"ok", "doi_ok"}:
            try:
                checked_on = _parse_date(row.get("checked_on", ""))
                age = (today - checked_on).days
            except Exception:
                age = recheck_days + 1
            if age > recheck_days:
                should_check = True
        else:
            should_check = True
        if should_check:
            new_status, method, title = check(url, timeout)
            row["status"] = new_status
            row["method"] = method
            row["title"] = title
            row["checked_on"] = today.isoformat()

    out_rows = list(by_url.values())
    write_inventory(inventory_path, out_rows)
    counts = {s: 0 for s in ["ok", "doi_ok", "human_ok", "needs_check", "dead"]}
    for r in out_rows:
        s = r.get("status", "")
        if s in counts:
            counts[s] += 1
    for s in ["ok", "doi_ok", "human_ok", "needs_check", "dead"]:
        print(f"{s}\t{counts[s]}")
    return 0


def _load_urls_from_file(path: Path) -> list[str]:
    urls: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        urls.append(s)
    return urls


def cmd_mark(args: argparse.Namespace) -> int:
    inventory_path = Path(args.inventory)
    if not inventory_path.exists():
        print(f"inventory not found: {inventory_path}", file=sys.stderr)
        raise SystemExit(2)
    rows = read_inventory(inventory_path)
    by_url = {r["url"]: r for r in rows}

    urls: list[str] = list(args.urls or [])
    if args.file:
        urls.extend(_load_urls_from_file(Path(args.file)))
    if not urls:
        print("no URLs provided", file=sys.stderr)
        raise SystemExit(2)

    unknown = [u for u in urls if u not in by_url]
    if unknown:
        for u in unknown:
            print(u, file=sys.stderr)
        raise SystemExit(2)

    today = _today(args.today)
    status = args.status
    note = args.note if args.note is not None else None
    for u in urls:
        row = by_url[u]
        row["status"] = status
        row["method"] = "human"
        row["checked_on"] = today.isoformat()
        if note is not None:
            row["note"] = note
    write_inventory(inventory_path, list(by_url.values()))
    return 0


def cmd_todo(args: argparse.Namespace) -> int:
    inventory_path = Path(args.inventory)
    if not inventory_path.exists():
        print(f"inventory not found: {inventory_path}", file=sys.stderr)
        raise SystemExit(2)
    rows = read_inventory(inventory_path)
    skip: set[str] = set()
    if args.new_since:
        ns_path = Path(args.new_since)
        if not ns_path.exists():
            print(f"inventory not found: {ns_path}", file=sys.stderr)
            raise SystemExit(2)
        skip = {r["url"] for r in read_inventory(ns_path)}

    selected = [
        r
        for r in rows
        if r.get("status") in {"needs_check", "dead"}
        and r.get("pages", "").strip() != ""
        and r.get("url") not in skip
    ]
    groups: dict[str, list[dict[str, str]]] = {}
    for r in selected:
        pages = [p for p in r.get("pages", "").split(",") if p]
        if not pages:
            continue
        first = sorted(pages)[0]
        groups.setdefault(first, []).append(r)

    out_lines: list[str] = []
    for page in sorted(groups.keys()):
        out_lines.append(f"## {page}")
        for r in sorted(groups[page], key=lambda x: x.get("url", "")):
            line = f"- [ ] {r.get('status')} {r.get('url')}"
            title = r.get("title", "").strip()
            if title:
                line += f" ({title})"
            out_lines.append(line)
        out_lines.append("")
    sys.stdout.write("\n".join(out_lines).rstrip() + ("\n" if out_lines else ""))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Link inventory")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_update = sub.add_parser("update")
    p_update.add_argument("--inventory", required=True)
    p_update.add_argument("--docs", required=True)
    p_update.add_argument("--recheck-days", type=int, default=365)
    p_update.add_argument("--timeout", type=float, default=15.0)
    p_update.add_argument("--today")
    p_update.set_defaults(func=cmd_update)

    p_mark = sub.add_parser("mark")
    p_mark.add_argument("--inventory", required=True)
    p_mark.add_argument("--status", required=True, choices=["human_ok", "dead", "needs_check"])
    p_mark.add_argument("--note")
    p_mark.add_argument("--today")
    p_mark.add_argument("--file")
    p_mark.add_argument("urls", nargs="*")
    p_mark.set_defaults(func=cmd_mark)

    p_todo = sub.add_parser("todo")
    p_todo.add_argument("--inventory", required=True)
    p_todo.add_argument("--new-since")
    p_todo.set_defaults(func=cmd_todo)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())

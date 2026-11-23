from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import NamedTuple

import yaml


class LedgerError(Exception):
    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("\n".join(self.errors))


class Marker(NamedTuple):
    file: Path
    line: int
    ids: tuple[str, ...]


REQUIRED_KEYS = [
    "id",
    "topic",
    "claim",
    "target",
    "tier",
    "cite",
    "quote",
    "verified_in",
    "status",
    "missing",
    "effect",
    "population",
    "critique",
    "retraction_check",
    "notes",
]
ID_RE = re.compile(r"^[PMS]-\d{2}$")
TARGET_RE = re.compile(r"^[^/\s]+/[^#\s]+#[^\s]+$")
MARKER_RE = re.compile(r"\{/\*\s*L:([PMS]-\d{2}(?:,[PMS]-\d{2})*)\s*\*/\}")
ALLOWED_TIERS = {"T1", "T2", "T3", "T4"}
ALLOWED_VERIFIED_IN = {"full_text", "publisher_abstract", "none"}
ALLOWED_STATUS = {"VERIFIED", "PARTIAL", "CONTESTED", "DROPPED"}


def load_ledger(path: Path) -> list[dict]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    errors: list[str] = []
    if data is None:
        data = []
    if not isinstance(data, list):
        raise LedgerError([f"{path}: ledger must be a YAML list"])

    rows: list[dict] = []
    seen_ids: set[str] = set()
    for i, row in enumerate(data):
        prefix = f"row[{i}]"
        if not isinstance(row, dict):
            errors.append(f"{prefix}: must be a mapping")
            continue
        rows.append(row)
        for key in REQUIRED_KEYS:
            if key not in row:
                errors.append(f"{prefix}: missing required key '{key}'")

        rid = row.get("id")
        if isinstance(rid, str):
            if not ID_RE.match(rid):
                errors.append(f"{prefix}: invalid id '{rid}'")
            if rid in seen_ids:
                errors.append(f"{prefix}: duplicate id '{rid}'")
            seen_ids.add(rid)
            topic = row.get("topic")
            if isinstance(topic, str) and topic != rid.split("-")[0]:
                errors.append(f"{prefix}: topic '{topic}' must match id prefix for '{rid}'")
        else:
            errors.append(f"{prefix}: id must be a string")

        topic = row.get("topic")
        if not isinstance(topic, str) or topic not in {"P", "M", "S"}:
            errors.append(f"{prefix}: topic must be one of P/M/S")

        target = row.get("target")
        if not isinstance(target, str) or not target:
            errors.append(f"{prefix}: target must be a non-empty string")
        elif not TARGET_RE.match(target):
            errors.append(f"{prefix}: target '{target}' must match <section>/<page>#<anchor>")

        tier = row.get("tier")
        if tier not in ALLOWED_TIERS:
            errors.append(f"{prefix}: tier '{tier}' must be one of {sorted(ALLOWED_TIERS)}")

        verified_in = row.get("verified_in")
        if verified_in not in ALLOWED_VERIFIED_IN:
            errors.append(
                f"{prefix}: verified_in '{verified_in}' must be one of {sorted(ALLOWED_VERIFIED_IN)}"
            )

        status = row.get("status")
        if status not in ALLOWED_STATUS:
            errors.append(f"{prefix}: status '{status}' must be one of {sorted(ALLOWED_STATUS)}")

        cite = row.get("cite")
        if not isinstance(cite, dict):
            errors.append(f"{prefix}: cite must be a mapping")
        else:
            for k in ["authors", "year", "title", "venue", "doi", "url"]:
                if k not in cite:
                    errors.append(f"{prefix}: cite missing '{k}'")
            doi = cite.get("doi")
            url = cite.get("url")
            doi_ok = isinstance(doi, str) and doi.strip() != ""
            url_ok = isinstance(url, str) and url.strip() != ""
            if not (doi_ok or url_ok):
                errors.append(f"{prefix}: cite must have non-empty doi or url")

        for k in ["claim", "quote", "retraction_check", "missing", "effect", "population", "notes"]:
            if k in row and not isinstance(row[k], str):
                errors.append(f"{prefix}: '{k}' must be a string")

        critique = row.get("critique")
        if not isinstance(critique, list) or not all(isinstance(x, str) for x in critique):
            errors.append(f"{prefix}: critique must be a list of strings")

        if status in {"VERIFIED", "CONTESTED"}:
            if verified_in == "none":
                errors.append(f"{prefix}: {status} requires verified_in != 'none'")
            rc = row.get("retraction_check")
            if not isinstance(rc, str) or rc.strip() == "":
                errors.append(f"{prefix}: {status} requires non-empty retraction_check")
        if status == "PARTIAL":
            missing = row.get("missing")
            if not isinstance(missing, str) or missing.strip() == "":
                errors.append(f"{prefix}: PARTIAL requires non-empty missing")
        if status == "CONTESTED":
            if not isinstance(critique, list) or len(critique) == 0:
                errors.append(f"{prefix}: CONTESTED requires non-empty critique")

    if errors:
        raise LedgerError(errors)
    return rows


def scan_markers(docs_dir: Path) -> list[Marker]:
    markers: list[Marker] = []
    for path in sorted(docs_dir.rglob("*")):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except Exception:
            continue
        for m in MARKER_RE.finditer(text):
            line = text.count("\n", 0, m.start()) + 1
            ids = tuple(m.group(1).split(","))
            markers.append(Marker(file=path, line=line, ids=ids))
    return markers


def _row_cite_link(row: dict) -> str | None:
    cite = row.get("cite", {})
    if isinstance(cite, dict):
        doi = cite.get("doi")
        if isinstance(doi, str) and doi.strip():
            return doi.strip()
        url = cite.get("url")
        if isinstance(url, str) and url.strip():
            return url.strip()
    return None


def check(rows: list[dict], markers: list[Marker]) -> list[str]:
    errors: list[str] = []
    by_id = {r.get("id"): r for r in rows if isinstance(r.get("id"), str)}
    for marker in markers:
        marker_rows = []
        for rid in marker.ids:
            row = by_id.get(rid)
            if row is None:
                errors.append(f"{marker.file}:{marker.line}: unknown marker id '{rid}'")
                continue
            marker_rows.append(row)
            status = row.get("status")
            if status in {"PARTIAL", "DROPPED"}:
                errors.append(
                    f"{marker.file}:{marker.line}: marker references {status} row '{rid}'"
                )
            try:
                text = marker.file.read_text(encoding="utf-8")
            except Exception as e:
                errors.append(f"{marker.file}:{marker.line}: cannot read file: {e}")
                text = ""
            link = _row_cite_link(row)
            if link is None:
                errors.append(f"{marker.file}:{marker.line}: row '{rid}' has no cite doi/url")
            elif link not in text:
                errors.append(
                    f"{marker.file}:{marker.line}: row '{rid}' cite link '{link}' absent from file"
                )
        if marker_rows and all(r.get("tier") == "T4" for r in marker_rows):
            errors.append(
                f"{marker.file}:{marker.line}: marker has only T4 rows {list(marker.ids)}"
            )
    return errors


def partial_list(rows: list[dict]) -> str:
    lines: list[str] = []
    for row in rows:
        if row.get("status") != "PARTIAL":
            continue
        cite = row.get("cite", {})
        if isinstance(cite, dict):
            cite_str = (
                cite.get("title")
                or cite.get("doi")
                or cite.get("url")
                or ""
            )
        else:
            cite_str = ""
        lines.append(f"- [ ] {row.get('id')}: {cite_str} — {row.get('missing', '')}")
    return "\n".join(lines) + ("\n" if lines else "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate evidence ledger and markers")
    parser.add_argument("--ledger", required=True, type=Path)
    parser.add_argument("--docs", required=True, type=Path)
    parser.add_argument("--partial-list", action="store_true")
    args = parser.parse_args(argv)

    try:
        rows = load_ledger(args.ledger)
    except LedgerError as e:
        for msg in e.errors:
            print(msg, file=sys.stderr)
        return 1

    markers = scan_markers(args.docs)
    errors = check(rows, markers)
    if args.partial_list:
        sys.stdout.write(partial_list(rows))
    if errors:
        for msg in errors:
            print(msg, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

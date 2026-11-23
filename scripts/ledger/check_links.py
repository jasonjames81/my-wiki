from __future__ import annotations

import argparse
import re
import urllib.error
import urllib.request
from pathlib import Path

# URL may contain balanced parentheses, e.g. DOIs like 10.1016/s2215-0366(17)30159-1
MD_LINK_RE = re.compile(r"\]\((https?://(?:[^()\s]|\([^()\s]*\))+)\)")


def _get(url: str, timeout: float) -> int:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; link-check)"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", resp.getcode()))
    except urllib.error.HTTPError as e:
        return int(e.code)
    except urllib.error.URLError as e:
        if isinstance(e.reason, TimeoutError):
            return -1
        return 0
    except TimeoutError:
        return -1
    except Exception:
        return 0


def extract_urls(files: list[Path]) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except Exception:
            continue
        for m in MD_LINK_RE.finditer(text):
            url = m.group(1)
            if url not in seen:
                seen.add(url)
                urls.append(url)
    return urls


def check_links(files: list[Path], timeout: float = 15.0) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {"ok": [], "dead": [], "blocked": []}
    for url in extract_urls(files):
        status = _get(url, timeout)
        if status == 200:
            result["ok"].append(url)
        elif status in {404, 410} or status == 0:
            result["dead"].append(url)
        elif status in {401, 403, 429} or status == -1:
            result["blocked"].append(url)
        elif 200 <= status < 400:
            result["ok"].append(url)
        elif 400 <= status < 500:
            result["dead"].append(url)
        else:
            result["blocked"].append(url)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check markdown links")
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--timeout", type=float, default=15.0)
    args = parser.parse_args(argv)
    result = check_links(args.files, timeout=args.timeout)
    for k in ["ok", "dead", "blocked"]:
        for url in result[k]:
            print(f"{k}\t{url}")
    return 1 if result["dead"] else 0


if __name__ == "__main__":
    raise SystemExit(main())

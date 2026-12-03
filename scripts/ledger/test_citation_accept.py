"""Acceptance tests for citation_inventory.py and hooks/pre-push. Workers must not edit this file."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ledger import citation_inventory as ci

ROOT = Path(__file__).resolve().parents[2]
DAY = "2026-12-03"


def docs_with(tmp_path, body, name="a/p.mdx"):
    f = tmp_path / "docs" / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(body, encoding="utf-8")
    return tmp_path / "docs"


def cites(tmp_path, body):
    return ci.extract_citations(docs_with(tmp_path, body))


def test_each_link_gets_its_own_sentence(tmp_path):
    c = cites(
        tmp_path,
        "  First   one is plain. Second [A](https://a.org/x) holds. Third "
        "[B](https://b.org) too! See (Smith et al. 2020; U.S. data) [C](https://c.org).\n",
    )
    assert [(x["url"], x["claim"]) for x in c] == [
        ("https://a.org/x", "Second A holds."),
        ("https://b.org", "Third B too!"),
        ("https://c.org", "See (Smith et al. 2020; U.S. data) C."),
    ]
    assert {x["page"] for x in c} == {"a/p.mdx"}


def test_links_are_never_split(tmp_path):
    u = "https://doi.org/10.1016/0014-2921(95)00030-5"
    c = cites(tmp_path, f'Before. [Who? A [b]. "C! D" (2020)]({u}) shows it. After.\n')
    assert [(x["url"], x["claim"]) for x in c] == [
        (u, 'Who? A [b]. "C! D" (2020) shows it.')
    ]


def test_only_external_links_not_images(tmp_path):
    c = cites(
        tmp_path,
        "See [in](/x/y/), [m](mailto:a), [h](#z), ![i](https://i.org/a.png), [e](http://e.org).\n",
    )
    assert [x["url"] for x in c] == ["http://e.org"]


def test_closing_quotes_belong_to_their_sentence(tmp_path):
    c = cites(
        tmp_path,
        'He said "[A](https://a.org) is so." Then **[B](https://b.org) ran.** End “[C](https://c.org).” Z.\n',
    )
    assert [x["claim"] for x in c] == [
        'He said "A is so."',
        "Then **B ran.**",
        "End “C.”",
    ]


@pytest.mark.parametrize(
    "line,want",
    [
        (
            "One [A](https://a.org). {/* L:P-04 */} Two [B](https://b.org).",
            [("P-04",), ()],
        ),
        (
            "One [A](https://a.org).{/* L: M-01, SP-2 */} {/* L:X-9 */} Two [B](https://b.org).",
            [("M-01", "SP-2", "X-9"), ()],
        ),
        (
            "One {/* L:P-04 */} [A](https://a.org). Two [B](https://b.org). {/* L:Q-1 */}",
            [("P-04",), ("Q-1",)],
        ),
        ("One [A](https://a.org).\n{/* L:P-04 */}", [()]),
        (
            "One [A](https://a.org) {/* note. Not L */} x. {/* L:P-04 */}",
            [("P-04",)],
        ),
        ("| [A](https://a.org). c | [B](https://b.org) {/* L:T-1 */} |", [("T-1",)] * 2),
    ],
)
def test_ledger_markers(tmp_path, line, want):
    c = cites(tmp_path, line + "\n")
    assert [tuple(x["ledger_ids"]) for x in c] == want
    assert all("L:" not in x["claim"] for x in c)


def test_front_matter_rule_and_code(tmp_path):
    c = cites(
        tmp_path,
        "---\ntitle: '[T](https://t.org)'\n---\nA [A](https://a.org).\n\n---\n\nB [B](https://b.org).\n"
        "```\n[C](https://c.org)\n```\nD [D](https://d.org).\n",
    )
    assert [x["url"] for x in c] == ["https://a.org", "https://b.org", "https://d.org"]
    c = cites(tmp_path, "X [A](https://a.org).\n---\nB [B](https://b.org).\n---\n")
    assert len(c) == 2


def test_table_and_sources_lines_use_whole_line(tmp_path):
    u = "https://x.org/a(b)c"
    c = cites(tmp_path, f"| One. Two | [A]({u}) |\nSources: X. [B](https://b.org). Y.\n")
    assert [(x["url"], x["claim"]) for x in c] == [
        (u, "| One. Two | A |"),
        ("https://b.org", "Sources: X. B. Y."),
    ]


def test_key_uses_full_claim_and_ignores_markers_and_targets(tmp_path):
    long = "w " * 400
    a, b = cites(tmp_path, f"{long}a [A](https://a.org).\n{long}b [A](https://a.org).\n")
    assert a["key"] != b["key"]
    one = cites(tmp_path, "S [A](https://a.org), see [i](/x/).\n")[0]["key"]
    two = cites(tmp_path, "S  [A](https://a.org), see [i](/y/). {/* L:P-1 */}\n")[0]["key"]
    assert one == two
    assert len(cites(tmp_path, "S [A](https://a.org).\nS [A](https://a.org).\n")) == 1


# ---- commands -------------------------------------------------------------


class Env:
    def __init__(self, tmp_path):
        self.tmp, self.inv = tmp_path, tmp_path / "inv.tsv"
        self.removed = tmp_path / "inv.tsv.removed.tsv"
        self.base, self.ids = tmp_path / "base.txt", tmp_path / "ids.txt"
        self.base.write_text("")

    def run(self, *a):
        return ci.main([str(x) for x in a])

    def update(self, body, ids=None, day=DAY):
        d = docs_with(self.tmp, body)
        a = ["update", "--inventory", self.inv, "--docs", d, "--today", day]
        if ids is not None:
            self.ids.write_text("\n".join(ids) + "\n")
            a += ["--ledger-ids", self.ids]
        assert self.run(*a) == 0
        return self.rows()

    def rows(self, p=None):
        p = p or self.inv
        ls = p.read_text(encoding="utf-8").splitlines()
        h = ls[0].split("\t")
        return [dict(zip(h, x.split("\t"))) for x in ls[1:]]

    def mark(self, key, status="confirmed", method="source_text", ev="p. 3", day=DAY):
        return self.run(
            "mark", "--inventory", self.inv, "--status", status, "--method", method,
            "--evidence", ev, "--today", day, key,
        )  # fmt: skip

    def gate(self, ids=False):
        a = ["gate", "--inventory", self.inv, "--docs", self.tmp / "docs", "--baseline", self.base]
        return self.run(*a, *(["--ledger-ids", self.ids] if ids else []))


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def test_update_new_and_unchanged(env):
    (r,) = env.update("S [A](https://a.org).\n")
    assert list(r) == ci.COLUMNS
    assert (r["status"], r["first_seen"], r["checked_on"]) == ("unconfirmed", DAY, "")
    assert env.mark(r["key"]) == 0
    (r2,) = env.update("S [A](https://a.org).\n", day="2027-01-01")
    assert (r2["status"], r2["checked_on"], r2["method"], r2["evidence"], r2["first_seen"]) == (
        "confirmed", DAY, "source_text", "p. 3", DAY,
    )  # fmt: skip


def test_changed_sentence_moves_to_removed_and_comes_back(env):
    (r,) = env.update("S [A](https://a.org).\n")
    env.mark(r["key"])
    (n,) = env.update("S changed [A](https://a.org).\n", day="2027-01-01")
    assert n["status"] == "unconfirmed" and n["key"] != r["key"]
    assert [x["key"] for x in env.rows(env.removed)] == [r["key"]]
    (b,) = env.update("S [A](https://a.org).\n", day="2027-01-02")
    assert (b["key"], b["status"], b["checked_on"], b["method"], b["evidence"], b["first_seen"]) == (
        r["key"], "confirmed", DAY, "source_text", "p. 3", DAY,
    )  # fmt: skip
    assert [x["key"] for x in env.rows(env.removed)] == [n["key"]]


def test_removed_file_rewritten_when_empty(env):
    env.update("S [A](https://a.org).\nT [B](https://b.org).\n")
    env.update("S [A](https://a.org).\n")
    env.update("S [A](https://a.org).\nT [B](https://b.org).\n")
    assert env.rows(env.removed) == []


def test_ledger_confirmation_and_withdrawal(env):
    body = "S [A](https://a.org). {/* L:P-1, P-2 */}\n"
    assert env.update(body)[0]["status"] == "unconfirmed"
    assert env.update(body, ids=["P-1"])[0]["status"] == "unconfirmed"
    r = env.update(body, ids=["P-1", "P-2"], day="2027-01-01")[0]
    assert (r["status"], r["method"], r["checked_on"]) == ("confirmed", "ledger", "2027-01-01")
    assert env.update(body, ids=["P-1"])[0]["status"] == "unconfirmed"
    k = env.rows()[0]["key"]
    env.mark(k, method="human", ev="read it")
    assert env.update(body, ids=["P-1"])[0]["status"] == "confirmed"


def test_update_refuses_empty_docs(env):
    env.update("S [A](https://a.org).\n")
    d = docs_with(env.tmp, "nothing here\n")
    assert env.run("update", "--inventory", env.inv, "--docs", d) == 2
    assert len(env.rows()) == 1


def test_malformed_inventory_row_is_an_error(env):
    env.update("S [A](https://a.org).\n")
    env.inv.write_text(env.inv.read_text() + "broken\trow\n")
    with pytest.raises(SystemExit):
        env.update("S [A](https://a.org).\n")


def test_mark_rules(env):
    (r,) = env.update("S [A](https://a.org).\n")
    assert env.mark(r["key"], ev="") == 2
    assert env.mark("0" * 16) == 2
    with pytest.raises(SystemExit):
        env.mark(r["key"], method="guess")
    assert env.rows()[0]["status"] == "unconfirmed"


def test_todo_format(env, capsys):
    (r,) = env.update("S [A](https://a.org).\n")
    capsys.readouterr()
    env.run("todo", "--inventory", env.inv)
    assert capsys.readouterr().out.splitlines() == [
        "## a/p.mdx",
        f"- [ ] {r['key']} https://a.org",
        "    S A.",
    ]


def test_gate(env, capsys):
    (r,) = env.update("S [A](https://a.org). {/* L:P-1 */}\n")
    assert env.gate() == 1
    env.ids.write_text("P-1\n")
    assert env.gate(ids=True) == 0
    env.ids.write_text("P-2\n")
    assert env.gate(ids=True) == 1
    for s, want in [("nav", 0), ("unsupported", 1), ("confirmed", 0), ("unconfirmed", 1)]:
        env.mark(r["key"], status=s)
        assert env.gate() == want
    env.base.write_text(r["key"] + "\n")
    assert env.gate() == 0
    env.mark(r["key"], status="unsupported")
    assert env.gate() == 1, "an unsupported citation fails even when it is in the baseline"
    env.base.unlink()
    assert env.gate() == 2
    env.base.write_text("")
    docs_with(env.tmp, "none\n")
    assert env.gate() == 2


def test_baseline(env):
    (r,) = env.update("S [A](https://a.org).\n")
    out = env.tmp / "b.txt"
    assert env.run("baseline", "--docs", env.tmp / "docs", "--out", out) == 0
    assert out.read_text() == r["key"] + "\n"
    assert env.run("baseline", "--docs", env.tmp / "docs", "--out", out) == 2


# ---- the real hook ---------------------------------------------------------

ZERO = "0" * 40


class Repo:
    def __init__(self, tmp_path):
        self.d = tmp_path / "repo"
        self.r = self.d / ".research"
        self.r.mkdir(parents=True)
        (self.d / "scripts" / "ledger").mkdir(parents=True)
        for n in ("__init__.py", "check_links.py", "citation_inventory.py"):
            s = ROOT / "scripts/ledger" / n
            if s.exists():
                shutil.copy(s, self.d / "scripts/ledger" / n)
        if (ROOT / "scripts/__init__.py").exists():
            shutil.copy(ROOT / "scripts/__init__.py", self.d / "scripts/__init__.py")
        self.git("init", "-q", "-b", "main")
        self.good = self.commit("S [A](https://a.org).\n")
        self.inv, self.base = self.r / "citation-inventory.tsv", self.r / "citation-baseline.txt"
        self.base.write_text("")
        ci.main(["update", "--inventory", str(self.inv), "--docs", str(self.d / "src/content/docs")])
        self.key = self.inv.read_text().splitlines()[1].split("\t")[0]

    def git(self, *a):
        e = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid"}
        e |= {"GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        return subprocess.run(
            ["git", *a], cwd=self.d, env=os.environ | e, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, body):
        f = self.d / "src/content/docs/p.mdx"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(body)
        self.git("add", "src")
        self.git("-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "x")
        return self.git("rev-parse", "HEAD")

    def confirm(self):
        a = ["mark", "--inventory", str(self.inv), "--status", "confirmed"]
        assert ci.main([*a, "--method", "human", "--evidence", "e", self.key]) == 0

    def hook(self, *lines):
        env = os.environ | {"PYTHON": sys.executable}
        for k in ("CITATION_DIR", "PYTHONPATH"):
            env.pop(k, None)
        return subprocess.run(
            ["bash", str(ROOT / "scripts/hooks/pre-push"), "origin", "url"],
            cwd=self.d / "src", input="".join(x + "\n" for x in lines), env=env,
            capture_output=True, text=True, check=False,
        )  # fmt: skip

    def main(self, sha=None, remote=ZERO):
        return f"refs/heads/w {sha or self.good} refs/heads/main {remote}"


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


def test_hook_blocks_then_allows(repo):
    p = repo.hook(repo.main())
    assert p.returncode == 1 and "a.org" in p.stdout + p.stderr
    repo.confirm()
    assert repo.hook(repo.main()).returncode == 0
    assert repo.hook(repo.main(remote="1" * 40)).returncode == 0


def test_hook_checks_pushed_commit_not_working_tree(repo):
    repo.confirm()
    bad = repo.commit("New [B](https://b.org).\n")
    (repo.d / "src/content/docs/p.mdx").write_text("S [A](https://a.org).\n")
    assert repo.hook(repo.main(bad)).returncode == 1
    assert repo.hook(repo.main(repo.good)).returncode == 0


def test_hook_multiple_refs(repo):
    other = f"refs/heads/o {repo.good} refs/heads/o {ZERO}"
    delete = f"(delete) {ZERO} refs/heads/o {repo.good}"
    for extra in (other, delete):
        assert repo.hook(repo.main(), extra).returncode == 1
        assert repo.hook(extra, repo.main()).returncode == 1
        assert repo.hook(extra).returncode == 0
    bad = repo.commit("New [B](https://b.org).\n")
    repo.confirm()
    assert repo.hook(repo.main(bad), other).returncode == 1
    assert repo.hook(f"(delete) {ZERO} refs/heads/main {repo.good}").returncode == 0
    assert repo.hook().returncode == 0


def test_hook_fails_closed(repo):
    repo.confirm()
    assert repo.hook(repo.main("2" * 40)).returncode == 1
    repo.base.unlink()
    assert repo.hook(repo.main()).returncode == 1
    repo.base.write_text("")
    repo.inv.write_text("")
    assert repo.hook(repo.main()).returncode == 1


def test_hook_warns_when_never_installed(repo):
    repo.inv.unlink()
    p = repo.hook(repo.main())
    assert p.returncode == 0 and "WARNING" in p.stderr


def test_hook_no_docs_in_commit_blocks(repo):
    repo.confirm()
    repo.git("rm", "-rq", "src")
    repo.git("commit", "-q", "-m", "y")
    (repo.d / "src").mkdir(exist_ok=True)
    assert repo.hook(repo.main(repo.git("rev-parse", "HEAD"))).returncode == 1

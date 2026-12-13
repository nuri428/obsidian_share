"""The mcp-builder evaluation (evals/obsidian_mcp_eval.xml) stays answerable with the read-only tools.

Each answer is RE-DERIVED here through the MCP tools only, so the fixture vault, the question file and
the server cannot drift apart unnoticed.
"""

import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from tests.integration.test_mcp_server import Harness

EVALS = Path(__file__).resolve().parents[2] / "evals"


def load_vault() -> dict[str, str]:
    root = EVALS / "vault"
    return {p.relative_to(root).as_posix(): p.read_text(encoding="utf-8") for p in sorted(root.rglob("*.md"))}


def load_questions() -> list[tuple[str, str]]:
    return [(q.findtext("question").strip(), q.findtext("answer").strip()) for q in ET.parse(EVALS / "obsidian_mcp_eval.xml").getroot()]


@pytest.fixture
def agent(tmp_path):
    h = Harness(tmp_path, seed=load_vault())
    with h.client:
        token = h.token(scopes=("read",))
        yield h, token


def derive_answers(h: Harness, t: str) -> list[str]:
    read = lambda path: h.ok(t, "obsidian_read_note", path=path)
    role = lambda path: read(path)["frontmatter"]["role"]
    everything = h.ok(t, "obsidian_list_notes", limit=200)["notes"]
    answers: list[str] = []

    owner = re.search(r"\[\[People/([^\]]+)\]\]", read("Decisions/Database.md")["frontmatter"]["owner"]).group(1)
    answers.append(role(f"People/{owner}.md"))
    answers.append(str(h.ok(t, "obsidian_list_notes", tag="decision")["total"]))
    hosting = h.ok(t, "obsidian_search_notes", query="Monthly budget", visibility="private")["results"][0]["path"]
    answers.append(re.search(r"€[\d,]+", read(hosting)["content"]).group(0))
    counts = {n["path"]: len(read(n["path"])["backlinks"]) for n in everything}
    answers.append(Path(max(counts, key=counts.get)).stem)
    attendees = set(re.findall(r"\[\[People/([^\]]+)\]\]", read("Meetings/2026-03-02 Kickoff.md")["content"].split("Outcome")[0]))
    owners = {re.search(r"People/([^\]]+)", read(n["path"])["frontmatter"]["owner"]).group(1) for n in everything if n["path"].startswith("Decisions/")}
    answers.append((attendees - owners).pop())
    answers.append(re.search(r"(\d+)ms", read("Glossary/지연시간.md")["content"]).group(1))
    shared = [p for p in set(read(hosting)["outlinks"]) & set(read("Meetings/2026-03-16 Review.md")["outlinks"]) if p.startswith("Risks/")]
    answers.append(read(shared[0])["title"])
    answers.append(str(h.ok(t, "obsidian_list_notes", visibility="public")["total"]))
    review = read("Meetings/2026-03-16 Review.md")["content"]
    who = re.search(r"\[\[People/([^\]]+)\]\] drafts an exit plan by (\d{4}-\d{2}-\d{2})", review)
    answers.append(f"{who.group(1)}, {who.group(2)}")
    queue = h.ok(t, "obsidian_search_notes", query="NATS JetStream")["results"][0]["path"]
    answers.append(str(read(queue)["frontmatter"]["date"]))
    return answers


def test_every_evaluation_answer_is_reproducible_through_the_read_only_tools(agent):
    h, t = agent
    questions = load_questions()
    assert len(questions) == 10
    derived = derive_answers(h, t)
    for (question, expected), got in zip(questions, derived, strict=True):
        assert got == expected, f"{question}\n  expected {expected!r}, derived {got!r}"


def test_the_questions_are_read_only_and_independent(agent):
    h, t = agent
    before = h.git("rev-parse", "HEAD")
    derive_answers(h, t)
    assert h.git("rev-parse", "HEAD") == before and h.git("status", "--porcelain") == ""

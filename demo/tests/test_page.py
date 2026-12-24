"""What the page itself decides, run in Node: which matches are shown, and that replies are taken in the order of the questions."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PAGE = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text()
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="needs Node")


def run(*parts: str, script: str):
    """The named pieces of the page's script, with *script* after them, which prints JSON."""
    # A piece that opens a block runs to the line that closes it, any other is one line.
    found = [re.search(rf"(?ms)^{re.escape(p)}[^\n]*\{{\n.*?^\}}[);]*$", PAGE) or re.search(rf"(?m)^{re.escape(p)}.*$", PAGE) for p in parts]
    assert all(found), parts
    done = subprocess.run(["node", "-e", "\n".join(m[0] for m in found if m) + "\n" + script], capture_output=True, text=True, timeout=20, check=True)
    return json.loads(done.stdout)


PERSON, AGENT = {"iri": "schema:Person", "why": "same name"}, {"iri": "foaf:Person", "why": "same name"}


@pytest.mark.parametrize(("kept", "declined", "shown"), [
    ([], [], ["schema:Person", "foaf:Person"]),
    ([{"iri": "foaf:Person", "relation": "same"}], [], ["foaf:Person", "schema:Person"]),
    ([], ["Customer|schema:Person"], ["foaf:Person"]),
    ([{"iri": "my:own"}], ["Customer|schema:Person", "Customer|foaf:Person", "Other|my:own"], ["my:own"]),
])
def test_a_suggestion_is_shown_until_someone_turns_it_down(kept: list, declined: list, shown: list) -> None:
    ask = {"iri": "schema:worksFor", "ask": "yes"}
    got = run("function matchesOf(", script=f"console.log(JSON.stringify(matchesOf('Customer', {json.dumps([PERSON, AGENT, ask])}, {json.dumps(kept)}, new Set({json.dumps(declined)}))))")
    assert [x["iri"] for x in got] == shown


def test_a_slow_reply_cannot_undo_what_was_asked_after_it() -> None:
    script = """
const S = { nav: { declined: new Set() }, reuse: null }, $ = () => null, fill = () => {}, working = () => {}, failed = () => {}, seen = [];
const showReuse = () => seen.push(S.reuse.ontologies.length); let there = [];
const api = async (_, body) => { if (body.add) there = [...there, { iri: body.add, terms: [] }]; const now = there; await new Promise((r) => setTimeout(r, body.add ? 1 : 60)); return { ontologies: now }; };
(async () => { reuse({}); reuse({ add: "a" }); await reuse({ add: "b" }); console.log(JSON.stringify(seen)); })();"""
    assert run("let reuseTurn", "const inTurn", "const reuse = (", script=script) == [0, 1, 2]


def test_an_ontology_that_is_added_again_is_looked_at_afresh() -> None:
    script = """
const S = { nav: { declined: new Set(["T|a#x", "T|b#y"]) }, reuse: { ontologies: [{ iri: "a", terms: [{ iri: "a#x" }] }] } }, $ = () => null, fill = () => {}, working = () => {}, failed = () => {}, showReuse = () => {};
const api = async () => ({ ontologies: [] });
reuse({ remove: "a" }).then(() => console.log(JSON.stringify([...S.nav.declined])));"""
    assert run("let reuseTurn", "const inTurn", "const reuse = (", script=script) == ["T|b#y"]


@pytest.mark.parametrize(("took", "said"), [([], "Attaching b, table 2 of 3. This can take up to half a minute."), ([24000, 26000], "Attaching b, table 2 of 3. About 50 seconds to go."), ([90000], "Attaching b, table 2 of 3. About 3 minutes to go.")])
def test_attaching_says_how_far_along_it_is(took: list, said: str) -> None:
    tables = [{"name": "a", "attached": True}, {"name": "b", "attached": False}, {"name": "c", "attached": False}]
    assert run("function attaching(", script=f"console.log(JSON.stringify(attaching({json.dumps(tables)}, {took})))") == said


def test_nothing_is_counted_as_turned_down_for_having_been_shown() -> None:
    assert "nav.offered" not in PAGE and "offered: new Set" not in PAGE

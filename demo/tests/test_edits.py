"""Documents edited by hand: what is refused, what is kept, and what a mapping exposes."""

from __future__ import annotations

import pytest

from test_selection import choose, rows  # noqa: F401 - rows is a fixture
from test_server import server, shop  # noqa: F401 - shop is a fixture

import edits  # noqa: E402

LIB = "http://x/library"


@pytest.fixture
def drafted(rows, shop, monkeypatch: pytest.MonkeyPatch) -> dict:  # noqa: F811
    """A shop whose tables answer with the columns the catalog gives them."""
    known = {t: [c for c, _ in cs] for t, cs in __import__("test_server").SHOP.items()}

    def execute(sql: str, timeout_s: float | None = None):
        rows.append(sql)
        table = next((t for t in sorted(known, key=len, reverse=True) if f"{t}" in sql), None)
        if table is None:
            raise server.pyodbc.Error("42S02", "no such table")
        listed = sql.split("(SELECT ", 1)[-1].split(" FROM", 1)[0].split("\n", 1)[0] if "(SELECT " in sql else "*"
        return server.pd.DataFrame(columns=known[table] if "*" in listed else [c.strip().split(" AS ")[-1].strip('"') for c in listed.split(",")])

    monkeypatch.setattr(shop.db, "execute", execute, raising=False)
    choose(["Orders", "Customers"])
    return server.api_ontology({})


def edit(doc: str, text: str, form: str = "table") -> dict:
    return server.api_edit({"doc": doc, "text": text, "form": form})


def test_an_edit_is_used_until_it_is_taken_back(drafted) -> None:
    text = drafted["r2rml"]["queryTurtle"]
    after = edit("r2rml", text + "# mine\n", "query")
    assert after["edits"]["r2rml"]["text"].endswith("# mine\n") and not after["edits"]["r2rml"]["stale"]
    assert "mine" in server.api_edit_settle({"doc": "r2rml", "how": "difference"})["difference"]
    assert server.api_edit_settle({"doc": "r2rml", "how": "new"})["edits"] == {}
    assert edit("ontology", drafted["owl"]["turtle"])["edits"] == {}  # the same text is no edit


def test_a_newer_version_never_replaces_an_edit(drafted) -> None:
    edit("ontology", drafted["owl"]["turtle"].replace('rdfs:label "Orders"@en', 'rdfs:label "Purchases"@en'))
    choose(["Orders", "Customers", "Countries"])
    now = server.api_ontology({})
    assert now["edits"]["ontology"]["stale"] and "Purchases" in now["edits"]["ontology"]["text"] and "Purchases" not in now["owl"]["turtle"]
    merged = server.api_edit_settle({"doc": "ontology", "how": "merge"})
    assert merged["clashes"] == 0 and "Purchases" in merged["text"] and ":Countries a owl:Class" in merged["text"]
    assert not server.api_edit_settle({"doc": "ontology", "how": "keep"})["edits"]["ontology"]["stale"]


@pytest.mark.parametrize(("old", "new", "said"), [
    ('rr:column "OrderDate"', 'rr:column "OrderDat"', "Orders uses a column called OrderDat"), ("rr:tableName", "rr:tableNam", "needs either an rr:tableName or"),
    ("app.Orders", "app.Missing", "the source refused this"), ("{OrderID}", "1", "needs an rr:template with a column"), ("rr:TriplesMap ;", "rr:TriplesMap", "not valid Turtle")])
def test_a_mapping_that_cannot_work_is_refused_with_its_line(drafted, old: str, new: str, said: str) -> None:
    text = drafted["r2rml"]["turtle"]
    assert old in text
    with pytest.raises(server.ApiError, match=said) as caught:
        edit("r2rml", text.replace(old, new))
    line = int(caught.value.kind.removeprefix("line "))
    assert new.split("{")[0].strip(' ;"').split(" ")[-1].strip('"') in "\n".join(text.replace(old, new).splitlines()[max(0, line - 4):line + 1])
    assert server.api_ontology({})["edits"] == {}


def test_the_mapping_and_the_ontology_are_kept_in_step(drafted) -> None:
    text = drafted["r2rml"]["turtle"].replace("ont:Orders_order_date", "ont:Orders_placed")
    assert "Orders_placed, which the ontology does not describe" in edit("r2rml", text)["edits"]["r2rml"]["warnings"][0]
    more = drafted["owl"]["turtle"] + "\n:Orders_placed a owl:DatatypeProperty .\n"
    assert edit("ontology", more)["edits"]["r2rml"]["warnings"] == []


@pytest.mark.parametrize(("sql", "tables"), [
    ("SELECT a FROM D.d.A x JOIN \"D\".\"d\".\"B c\" y ON x.i = y.i WHERE a IN (SELECT i FROM D.d.C)", ["D.d.A", '"D"."d"."B c"', "D.d.C"]),
    ("WITH q AS (SELECT * FROM D.d.A) SELECT * FROM q", ["D.d.A"]), ("SELECT * FROM D.d.A UNION SELECT * FROM D.d.B", ["D.d.A", "D.d.B"])])
def test_every_table_a_query_reads_is_found(sql: str, tables: list[str]) -> None:
    assert sorted(edits.tables_in(sql, "tsql")) == sorted(tables)


@pytest.mark.parametrize("sql", ["SELECT * FROM f('/etc/passwd') t", "SELECT file_to_string('/etc/passwd') AS x", "SELECT FROM WHERE"])
def test_a_query_whose_tables_are_not_certain_is_refused(sql: str) -> None:
    with pytest.raises(edits.EditError):
        edits.tables_in(sql, "tsql")


def test_a_query_that_writes_is_refused(drafted) -> None:
    text = drafted["r2rml"]["queryTurtle"].replace("SELECT OrderID", "DELETE FROM app.Orders; SELECT OrderID")
    with pytest.raises(server.ApiError, match="The query of Orders cannot be used"):
        edit("r2rml", text, "query")


def test_cross_references_go_back_into_the_form(drafted, monkeypatch: pytest.MonkeyPatch) -> None:
    voc = b"@prefix owl: <http://www.w3.org/2002/07/owl#> . <http://voc.example/ns#Order> a owl:Class . <http://voc.example/ns#Customer> a owl:Class ."
    monkeypatch.setattr(server, "ONTOLOGIES", {"v": server.ontologies.load("http://voc.example/ns", lambda url: (voc, "text/turtle", url))})
    text = server.api_reuse_apply({"choices": {"Orders": [{"iri": "http://voc.example/ns#Order"}]}})["links"]["turtle"]
    after = edit("links", text.replace(":Orders rdfs:subClassOf", ":Orders owl:equivalentClass") + ":Customers rdfs:subClassOf <http://voc.example/ns#Customer> .\n")
    assert after["edits"] == {} and after["links"]["count"] == 2
    assert server.api_reuse({})["chosen"] == {"Orders": [{"iri": "http://voc.example/ns#Order", "relation": "same"}], "Customers": [{"iri": "http://voc.example/ns#Customer", "relation": "kind"}]}
    for wrong, said in ((":Orders rdfs:label \"x\" .", "Only statements that relate"), (":Orders rdfs:subClassOf <http://other.example/X> .", "No ontology added here")):
        with pytest.raises(server.ApiError, match=said):
            edit("links", text + wrong)


@pytest.mark.parametrize("text", [f"drop graph <x>\ncreate macro library <{LIB}> {{ }}", f"create macro library <{LIB}> {{ }} ; drop graph <x>", f"create macro library <{LIB}> {{ }}\nclear graph <x>",
                                  "create macro library <http://other/library> { }", f"create macro library <{LIB}> {{ {{ }}"])
def test_macro_rules_can_be_nothing_else(text: str) -> None:
    with pytest.raises(edits.EditError):
        edits.check_macros(text, LIB)


def test_macro_rules_may_mention_such_words_in_iris_and_comments() -> None:
    edits.check_macros(f"create macro library <{LIB}> {{\n  # drop this later; or not\n  defmacro <{LIB}#1> {{ ?s a <http://x/insert> }} {{ ?s a <http://x/delete;> }}\n}}\nask where {{ <nosuch> <nosuch> <nosuch> }}", LIB)


def test_a_merge_marks_only_what_both_changed() -> None:
    assert edits.merge("a\nb\nc\n", "a\nB\nc\n", "a\nb\nc\nd\n") == ("a\nB\nc\nd\n", 0)
    text, clashes = edits.merge("a\nb\n", "a\nX\n", "a\nY\n")
    assert clashes == 1
    with pytest.raises(edits.EditError, match="Two versions") as caught:
        edits.parse(text)
    assert caught.value.line == 2


def test_double_is_dropped_from_an_edited_mapping_for_virtuoso() -> None:
    text = '@prefix rr: <http://www.w3.org/ns/r2rml#> . @prefix xsd: <http://www.w3.org/2001/XMLSchema#> . [] rr:objectMap [ rr:column "a" ; rr:datatype xsd:double ] .'
    assert "double" not in edits.without_double(text) and edits.without_double("# as it was\n") == "# as it was\n"

"""Choosing tables and views, and what identifies the rows of those with no primary key."""

from __future__ import annotations

import sqlite3

import pytest
from rdflib import RDF, Graph, Namespace

from test_server import RR, graphs, server, shop  # noqa: F401 - shop is a fixture

import selection  # noqa: E402

ONT = Namespace("http://example.com/app/ontology#")


def named(*tables: str) -> list[dict[str, str]]:
    return [{"schema": "app", "name": t} for t in tables]


@pytest.fixture
def rows(shop, monkeypatch: pytest.MonkeyPatch) -> list[str]:  # noqa: F811
    """Gives the shop a real database behind OrderTotals and Refunds, a view with two columns. Returns the SQL that was run."""
    frame, data = server.pd.DataFrame, shop.data
    data["tables"] = server.pd.concat([data["tables"], frame([("app", "Refunds", "view")], columns=data["tables"].columns)], ignore_index=True)
    data["columns"] = server.pd.concat([data["columns"], frame([("app", "Refunds", c, "integer", None, n) for n, c in enumerate(("OrderID", "Line No"), 1)], columns=data["columns"].columns)], ignore_index=True)
    data["views"] = frame([("app", v, "") for v in ("OrderTotals", "Refunds")], columns=["table_schema", "table_name", "view_definition"])
    shop.full = data
    source, ran = sqlite3.connect(":memory:"), []
    source.executescript("""attach ':memory:' as app; create table app.OrderTotals (Total); insert into app.OrderTotals values (1), (2), (null);
        create table app.Refunds (OrderID, "Line No"); insert into app.Refunds values (1, 1), (1, 2), (2, 1);""")

    def execute(sql: str, timeout_s: float | None = None):
        ran.append(sql)
        return frame(source.execute(sql).fetchall())

    monkeypatch.setattr(shop.db, "execute", execute, raising=False)
    return ran


def choose(tables: list[str], **keys: list[str]) -> dict:
    return server.api_select({"tables": named(*tables), "keys": [{"schema": "app", "name": n, "columns": c} for n, c in keys.items()]})


def test_only_the_chosen_tables_are_in_both_documents(rows) -> None:
    chosen = choose(["Orders", "Customers"])
    ontology, mapping = graphs(server.api_ontology({}))
    assert set(ontology.subjects(RDF.type, server_owl("Class"))) == {ONT.Orders, ONT.Customers} == set(mapping.objects(None, RR["class"]))
    assert (None, RR.predicate, ONT.Orders_customers) in mapping
    assert chosen["counts"] == {"tables": 2, "views": 0, "columns": 6, "pks": 2, "fks": 1}
    assert server.api_extract({})["parts"]["tables"]["shape"][0] == 2


def test_the_preview_lists_everything_chosen(rows) -> None:
    choose([])
    for part in server.api_extract({})["parts"].values():
        assert len(part["rows"]) == part["shape"][0] and not part["truncated"]


def server_owl(name: str):
    return Namespace("http://www.w3.org/2002/07/owl#")[name]


def test_links_to_tables_left_out_are_named(rows) -> None:
    assert choose(["Shipments", "Orders"])["leftOut"] == [
        {"schema": "app", "name": "Customers", "by": ["Orders"]}, {"schema": "app", "name": "Order_Details", "by": ["Shipments"]}]
    assert choose([])["leftOut"] == []


def test_choosing_nothing_means_everything_again(rows) -> None:
    before = server.api_ontology({})["r2rml"]["turtle"]
    choose(["Orders"])
    assert server.api_ontology({})["r2rml"]["turtle"] != before
    assert choose([])["all"] and server.api_ontology({})["r2rml"]["turtle"] == before


@pytest.mark.parametrize("converter_fails", [False, True])
def test_a_view_is_mapped_once_its_rows_can_be_named(rows, monkeypatch: pytest.MonkeyPatch, converter_fails: bool) -> None:
    if converter_fails:
        monkeypatch.setattr(server, "ossie_documents", lambda *_: (_ for _ in ()).throw(RecursionError("loop")))
    assert {k["name"]: k["key"] for k in choose(["Orders", "Refunds"])["keyless"]} == {"Refunds": []}
    assert [s["table"] for s in server.api_ontology({})["r2rml"]["skipped"]] == ["app.Refunds"]
    (view,) = choose(["Orders", "Refunds"], Refunds=["OrderID", "Line No"])["keyless"]
    assert view["check"]["status"] == "unique"
    result = server.api_ontology({})
    ontology, mapping = graphs(result)
    assert result["r2rml"]["skipped"] == []
    assert 'http://example.com/app/Refunds/{OrderID}/{"Line No"}#this' in {str(t) for t in mapping.objects(None, RR.template)}
    if converter_fails:  # Ossie's converter states no key of several columns, declared or chosen
        assert (ONT.Refunds, server_owl("hasKey"), None) in ontology


def test_a_chosen_key_of_one_column_is_in_the_ontology(rows) -> None:
    choose(["OrderTotals"], OrderTotals=["Total"])
    assert (ONT.OrderTotals, server_owl("hasKey"), None) in graphs(server.api_ontology({}))[0]


def test_columns_that_repeat_are_not_taken_as_a_key(rows) -> None:
    (view,) = choose(["Refunds"], Refunds=["OrderID"])["keyless"]
    assert view["check"]["status"] == "duplicates" and view["key"] == ["OrderID"]
    assert server.api_ontology({})["r2rml"]["tables"] == 0


def test_rows_with_no_value_are_mentioned_and_the_key_is_used(rows) -> None:
    (view,) = choose(["OrderTotals"], OrderTotals=["Total"])["keyless"]
    assert view["check"]["status"] == "nulls"
    assert server.api_ontology({})["r2rml"]["tables"] == 1


def test_a_key_is_checked_once(rows) -> None:
    choose(["Refunds"], Refunds=["OrderID", "Line No"])
    ran = len(rows)
    choose(["Refunds", "Orders"], Refunds=["OrderID", "Line No"])
    assert ran == len(rows) == 2


def test_a_check_that_takes_too_long_is_reported_and_the_key_is_used(rows, shop, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    def slow(*_: object, **__: object):
        raise server.StatementTimeout(10.0)

    monkeypatch.setattr(shop.db, "execute", slow)
    (view,) = choose(["Refunds"], Refunds=["OrderID"])["keyless"]
    assert view["check"]["status"] == "unknown" and server.api_ontology({})["r2rml"]["tables"] == 1


@pytest.mark.parametrize(("tables", "keys", "said"), [(["Nope"], {}, "app.Nope is not among"), (["Orders"], {"Orders": ["OrderDate"]}, "primary key of its own"), (["Refunds"], {"Refunds": ["Nope"]}, "no column called Nope")])
def test_what_is_not_there_cannot_be_chosen(rows, tables: list[str], keys: dict, said: str) -> None:
    with pytest.raises(server.ApiError, match=said):
        choose(tables, **keys)


def test_a_schema_the_lookups_name_differently_is_found(rows, shop) -> None:  # noqa: F811
    assert selection.find(shop.full, "", "Orders") == ("app", "Orders")


def test_cross_references_go_with_their_tables(rows, monkeypatch: pytest.MonkeyPatch) -> None:
    text = b"@prefix owl: <http://www.w3.org/2002/07/owl#> . <http://voc.example/ns#Order> a owl:Class . <http://voc.example/ns#Customer> a owl:Class ."
    monkeypatch.setattr(server, "ONTOLOGIES", {"v": server.ontologies.load("http://voc.example/ns", lambda url: (text, "text/turtle", url))})
    server.api_reuse_apply({"choices": {t + "s": [{"iri": "http://voc.example/ns#" + t}] for t in ("Order", "Customer")}, "infer": True})
    assert choose(["Orders"])["dropped"] == ["Customers"]
    result = server.api_ontology({})
    assert result["infer"] and "ns#Order>" in result["links"]["turtle"] and "ns#Customer>" not in result["links"]["turtle"]
    Graph().parse(data=result["owl"]["turtle"])

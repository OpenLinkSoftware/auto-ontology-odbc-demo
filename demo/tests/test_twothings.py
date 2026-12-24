"""Tables whose rows describe a company and a person."""

from __future__ import annotations

import pytest
from rdflib import OWL, RDF, RDFS, Graph, Namespace, URIRef

from test_linked_data import PEOPLE, local, reader, table
from test_server import RR, joins, server, shop  # noqa: F401 - shop is a fixture

import ontologies  # noqa: E402
import r2rml  # noqa: E402
import twothings  # noqa: E402

ONT = Namespace("http://example.com/app/ontology#")
S = "http://schema.org/"


@pytest.fixture
def people() -> ontologies.Ontology:
    return ontologies.load("http://schema.org/terms", reader(PEOPLE))


def test_a_company_with_a_contact_is_two_things(people) -> None:
    (found,) = twothings.find([table("Customers", "company_name", "contact_name", "contact_title", "phone", "notes")], [people])
    assert (found.own, found.part, found.word) == ("organization", "person", "contact")
    assert found.moved == ("Customers_contact_name", "Customers_contact_title") and found.unsure == ("Customers_phone",)


def test_a_person_with_a_company_is_two_things_the_other_way_round(people) -> None:
    (found,) = twothings.find([table("Leads", "FirstName", "LastName", "CompanyName", "CompanyPhone")], [people])
    assert (found.own, found.part, found.moved) == ("person", "organization", ("Leads_CompanyName", "Leads_CompanyPhone"))


@pytest.mark.parametrize("columns", [("company_name", "phone"), ("last_name", "first_name", "title"), ("company_name", "contact_date"), ("order_date", "contact_name"), ("company_name", "manager_id"), ("company_name", "contacted")])
def test_tables_that_describe_one_thing_are_left_alone(people, columns: tuple[str, ...]) -> None:
    assert twothings.find([table("T", *columns)], [people]) == []


def test_nothing_is_asked_without_classes_for_both() -> None:
    other = ontologies.load("http://voc.example/ns", reader("@prefix owl: <http://www.w3.org/2002/07/owl#> . <http://voc.example/ns#Person> a owl:Class ."))
    assert twothings.find([table("Customers", "company_name", "contact_name")], [other]) == [] == twothings.find([table("Customers", "company_name", "contact_name")], [])


def test_the_two_are_told_apart_when_matching(people) -> None:
    maps = [table("Customers", "company_name", "contact_name", "contact_title", "phone")]
    (found,) = twothings.find(maps, [people])
    apart, _ = twothings.split(maps, "", found, list(found.moved))
    suggested, _ = ontologies.suggest(apart, [people])
    assert local(suggested) == {"Customers": "Organization", "Customers_company_name": "name", "Customers_phone": "telephone", "Customers_contact": "employee",
                                "CustomersContact": "Person", "CustomersContact_name": "name", "CustomersContact_title": "jobTitle"}
    assert suggested["Customers_contact"][0]["ask"] == "yes" and not any("ask" in s for own, several in suggested.items() if own != "Customers_contact" for s in several)


@pytest.fixture
def company(shop, people, monkeypatch: pytest.MonkeyPatch) -> list[str]:  # noqa: F811
    """The shop, whose Customers also have a contact. Returns the SQL that was run."""
    frame, data, ran = server.pd.DataFrame, shop.data, []
    data["columns"] = server.pd.concat([data["columns"], frame([("app", "Customers", c, "varchar", None, n) for n, c in enumerate(("ContactName", "ContactTitle", "Phone"), 4)], columns=data["columns"].columns)], ignore_index=True)
    shop.full = data
    monkeypatch.setattr(server, "ONTOLOGIES", {"s": people})

    def execute(sql: str, timeout_s: float | None = None):
        ran.append(sql)
        return frame([[91, 90]]) if "COUNT(" in sql and "HAVING" not in sql else frame() if "HAVING" in sql else frame([["Maria Anders", "Alfreds Futterkiste"]])

    monkeypatch.setattr(shop.db, "execute", execute, raising=False)
    return ran


def test_the_question_comes_with_a_real_row_and_asks_the_source_once(company) -> None:
    (asked,) = server.api_reuse({})["findings"]
    assert asked["state"] == "open" and asked["facts"] == {"rows": 91, "have": 90, "repeat": False, "example": {"part": "Maria Anders", "own": "Alfreds Futterkiste"}}
    ran = len(company)
    server.api_reuse({})
    assert len(company) == ran


@pytest.mark.parametrize("converter_fails", [False, True])
def test_a_split_is_in_both_documents(company, monkeypatch: pytest.MonkeyPatch, converter_fails: bool) -> None:
    if converter_fails:
        monkeypatch.setattr(server, "ossie_documents", lambda *_: (_ for _ in ()).throw(RecursionError("loop")))
    before = server.api_ontology({})
    result = server.api_split({"term": "Customers", "state": "split"})
    ontology, mapping = (Graph().parse(data=result[k]["turtle"]) for k in ("owl", "r2rml"))
    contact = ONT.CustomersContact
    assert (contact, RDF.type, OWL.Class) in ontology and (ONT.Customers_contact, RDFS.range, contact) in ontology
    own = {str(p).removeprefix(str(ONT)) for p in ontology.subjects(RDFS.domain, contact)}
    assert {p.lower().replace("_", "") for p in own} == {"customerscontactname", "customerscontacttitle"} and len(own) == 2
    assert not [p for p in ontology.subjects(RDFS.domain, ONT.Customers) if "ontactName" in str(p) or "ontact_name" in str(p)]
    assert joins(mapping, "Customers_contact") == {("CustomerID", "CustomerID")}
    (m,) = [m for m in mapping.subjects(RR.subjectMap, None) if mapping.value(mapping.value(m, RR.subjectMap), RR["class"]) == contact]
    assert str(mapping.value(mapping.value(m, RR.logicalTable), RR.sqlQuery)).strip().endswith("WHERE ContactName IS NOT NULL")
    assert result["r2rml"]["tables"] == before["r2rml"]["tables"] and result["owl"]["classes"] == before["owl"]["classes"] + 1
    assert server.api_split({"term": "Customers", "state": "open"})["owl"]["turtle"] == before["owl"]["turtle"]


def test_other_columns_can_go_with_the_contact_but_only_those_offered(company) -> None:
    result = server.api_split({"term": "Customers", "state": "split", "moved": ["Customers_contact_name", "Customers_phone"]})
    things = {t["term"]: t["values"] for t in result["things"]}
    assert things["CustomersContact"] == ["name", "phone"] and "contact_title" in things["Customers"]
    with pytest.raises(server.ApiError, match="Only the columns offered"):
        server.api_split({"term": "Customers", "state": "split", "moved": ["Customers_customer_id"]})
    with pytest.raises(server.ApiError, match="not a table with two things"):
        server.api_split({"term": "Orders", "state": "split"})


def test_matches_of_columns_that_moved_are_dropped_and_a_refusal_is_remembered(company) -> None:
    server.api_reuse_apply({"choices": {"Customers_contact_name": [{"iri": S + "name"}], "Customers": [{"iri": S + "Organization"}]}})
    server.api_split({"term": "Customers", "state": "split"})
    assert list(server.api_reuse({})["chosen"]) == ["Customers"]
    server.api_split({"term": "Customers", "state": "left"})
    assert [f["state"] for f in server.api_reuse({})["findings"]] == ["left"]


def test_a_split_lasts_through_a_new_choice_of_tables_and_can_be_undone_without_the_ontology(company, monkeypatch: pytest.MonkeyPatch) -> None:
    server.api_split({"term": "Customers", "state": "split"})
    server.api_select({"tables": [{"schema": "app", "name": n} for n in ("Customers", "Orders")]})
    assert "CustomersContact" in {t["term"] for t in server.api_ontology({})["things"]}
    monkeypatch.setattr(server, "ONTOLOGIES", {})
    assert [f["state"] for f in server.api_reuse({})["findings"]] == ["split"]
    assert "CustomersContact" not in {t["term"] for t in server.api_split({"term": "Customers", "state": "open"})["things"]}
    server.api_select({"tables": [{"schema": "app", "name": "Orders"}]})
    assert server.api_reuse({})["findings"] == []


def test_a_row_without_a_contact_makes_none() -> None:
    entry = r2rml.ClassMap("C", "t", ["ID"], [("C_n", "Order", "xsd:string")], present="Order")
    assert r2rml.select(entry, [entry], '"') == 'SELECT ID, "Order"\nFROM t\nWHERE "Order" IS NOT NULL'
    assert URIRef("http://www.w3.org/ns/r2rml#tableName") not in set(Graph().parse(data=r2rml.turtle([entry], "http://x/")).predicates())

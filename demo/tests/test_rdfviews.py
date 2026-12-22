"""Offline tests for rdfviews. The fixtures are real output of the three generators (the TBox, the
view script and the rewrite rules for four Demo tables); nothing here touches a server."""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest
from rdflib import OWL, RDF, RDFS, Graph, URIRef

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import rdfviews as rv  # noqa: E402

FIX = HERE / "fixtures"
TBOX = (FIX / "tbox.ttl").read_text()
ABOX = (FIX / "abox.sql").read_text()
RULES = (FIX / "rules.sql").read_text()
OSSIE = (FIX / "ossie_ontology.yaml").read_text()
NS = "http://localhost/schemas/odbcdemo/"
CONCEPT_NS = NS + "concepts/"


# ---- names ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "upper", "lower"), [
    ("Order_Details", "OrderDetails", "orderDetails"), ("customers_of", "CustomersOf", "customersOf"),
    ("WorkOfArt", "WorkOfArt", "workOfArt"), ("OrderID", "OrderId", "orderId"), ("customerid", "Customerid", "customerid"),
])
def test_camel_case(raw: str, upper: str, lower: str) -> None:
    assert rv.upper_camel(raw) == upper and rv.lower_camel(raw) == lower


def test_normalized_ignores_case_and_separators() -> None:
    assert rv.normalized("Order_Details") == rv.normalized("OrderDetails") == "orderdetails"


# ---- input validation --------------------------------------------------------------------------------------


def test_table_vector_quotes_only_validated_names() -> None:
    assert rv.table_vector(["Demo.demo.Customers", "Demo.demo.Order_Details"]) == "vector('Demo.demo.Customers', 'Demo.demo.Order_Details')"
    for bad in ["Demo.demo", "a.b.c.d", "Demo.demo.x'); DROP TABLE y; --", 'Demo.demo."x"', "Demo.demo.a;b"]:
        with pytest.raises(rv.RdfViewError):
            rv.table_vector([bad])
    with pytest.raises(rv.RdfViewError):
        rv.table_vector([])


@pytest.mark.parametrize("segment", ["Demo", "odbc_demo", "_x1"])
def test_good_segments(segment: str) -> None:
    assert rv.SEGMENT.match(segment)


@pytest.mark.parametrize("segment", ["1abc", "a/b", "a-b", "", "a b", "a'b"])
def test_bad_segments(segment: str) -> None:
    assert not rv.SEGMENT.match(segment)


def test_graph_iris_cannot_carry_quotes() -> None:
    assert rv.GRAPH_IRI.match("https://demo.openlinksw.com/schemas/Demo/")
    assert not rv.GRAPH_IRI.match("https://x/y'); DROP")


# ---- reading the generated artifacts --------------------------------------------------------------------------


def test_namespace_and_graph_are_read_from_the_generated_text() -> None:
    assert rv.tbox_namespace(TBOX, "odbcdemo") == NS
    assert rv.abox_graph_iri(ABOX, "https", "demo.openlinksw.com") == "http://demo.openlinksw.com/odbcdemo#"


def test_macro_expands_to_the_host_only_and_never_in_the_script() -> None:
    assert rv.expand_macro("http://^{URIQADefaultHost}^/x", "https", "h.example") == "http://h.example/x"  # the scheme stays as generated
    assert "^{URIQADefaultHost}^" in ABOX and "^{URIQADefaultHost}^" in RULES


def test_the_abox_effects_include_sql_views_and_grants_in_the_source_schema() -> None:
    e = rv.describe_abox(ABOX, "https", "demo.openlinksw.com")
    assert len(e["iriClasses"]) == 4 and len(e["quadMaps"]) == 5
    assert "Demo.demo.CustomersCount" in e["createdViews"] and "Demo.demo.odbcdemo__Total" in e["createdViews"]
    assert e["droppedViews"] == ["Demo.demo.odbcdemo__Total"]
    assert {g["to"] for g in e["grants"]} == {"SPARQL_SELECT"} and len(e["grants"]) == 5
    assert "Demo.demo.Orders" in e["mappedTables"]
    assert e["iriClasses"][0]["template"].startswith("http://demo.openlinksw.com/odbcdemo/customers/")


def test_generated_scripts_pass_the_placeholder_check() -> None:
    assert rv.check_scripts({"ontology": TBOX, "view script": ABOX, "rewrite rules": RULES}) == []


def test_placeholders_and_empty_arguments_are_caught() -> None:
    problems = rv.check_scripts({"a": "x {host} y", "b": "f(1, , 2)", "c": "  "})
    assert any("{host}" in p for p in problems) and any("empty argument" in p for p in problems) and any("empty script" in p for p in problems)


# ---- the review (skill step 3d) ----------------------------------------------------------------------------------


def test_review_flags_names_that_break_the_convention() -> None:
    r = rv.review_tbox(TBOX, NS)
    flagged = {n["name"]: n["suggested"] for n in r["naming"]}
    assert flagged["Order_Details"] == "OrderDetails" and flagged["customers_of"] == "customersOf" and flagged["has_orders"] == "hasOrders"
    assert "customerid" not in flagged  # lowercase passes the gate's own check
    assert r["counts"] == {"classes": 4, "datatypeProperties": 38, "objectProperties": 6}
    assert r["hasOntologyEntity"] and r["termsWithoutSkosLabels"] == 48


def test_named_thing_candidates_are_flagged_for_a_decision() -> None:
    names = {c["name"] for c in rv.review_tbox(TBOX, NS)["namedThingCandidates"]}
    assert {"country", "region", "city"} <= names and "orderid" not in names


def test_supplementary_annotations_close_the_skos_gap() -> None:
    turtle, count = rv.annotations_turtle(TBOX, NS)
    assert count == 48
    merged = TBOX + "\n" + turtle
    assert rv.review_tbox(merged, NS)["termsWithoutSkosLabels"] == 0
    g = Graph()
    g.parse(data=turtle, format="turtle")
    assert len(g) > 48 * 3 - 1


# ---- the concept ontology and its alignment -------------------------------------------------------------------------


@pytest.fixture(scope="module")
def concepts() -> dict:
    return rv.concept_ontology(OSSIE, CONCEPT_NS, "Demo", TBOX, NS)


def test_concept_terms_follow_the_naming_convention(concepts: dict) -> None:
    for row in concepts["terms"]:
        local = rv.local_name(row["iri"], CONCEPT_NS)
        assert (rv.CLASS_NAME if row["kind"] == "class" else rv.PROPERTY_NAME).match(local), local


def test_every_concept_term_carries_labels_and_a_defining_ontology(concepts: dict) -> None:
    g = Graph()
    g.parse(data=concepts["turtle"], format="turtle")
    terms = [URIRef(r["iri"]) for r in concepts["terms"]]
    for t in terms:
        for p in (rv.SKOS.prefLabel, rv.SKOS.definition, RDFS.label, RDFS.comment, RDFS.isDefinedBy):
            assert (t, p, None) in g, (t, p)
    assert (URIRef(CONCEPT_NS), RDF.type, OWL.Ontology) in g


def test_alignments_point_only_at_terms_the_generator_produced(concepts: dict) -> None:
    gen = Graph()
    gen.parse(data=TBOX, format="turtle")
    declared = set(gen.subjects(RDF.type, None))
    aligned = [r for r in concepts["terms"] if r["alignedTo"]]
    assert aligned and all(URIRef(r["alignedTo"]) in declared for r in aligned)
    classes = {r["iri"].rsplit("/", 1)[1]: r["alignedTo"] for r in concepts["terms"] if r["kind"] == "class" and r["alignedTo"]}
    assert classes == {"Customers": NS + "Customers", "Orders": NS + "Orders", "Products": NS + "Products"}


def test_value_properties_align_by_sub_property_and_links_by_equivalence(concepts: dict) -> None:
    g = Graph()
    g.parse(data=concepts["turtle"], format="turtle")
    company = URIRef(CONCEPT_NS + "customersCompanyName")
    assert (company, RDFS.subPropertyOf, URIRef(NS + "companyname")) in g
    has_customers = URIRef(CONCEPT_NS + "ordersCustomers")
    assert (has_customers, OWL.equivalentProperty, URIRef(NS + "has_customers")) in g


def test_unaligned_terms_are_reported_not_hidden(concepts: dict) -> None:
    assert any(u.startswith("class ") for u in concepts["unaligned"])  # concepts of tables not in the fixture


# ---- deploy and rollback against a recording fake -----------------------------------------------------------------------


class FakeDb:
    def __init__(self, samples: pd.DataFrame | None = None) -> None:
        self.samples, self.queries = samples, []

    def execute(self, sql: str, params: list | None = None) -> pd.DataFrame:
        self.queries.append(sql)
        return self.samples if self.samples is not None else pd.DataFrame()


class FakeRemote:
    def __init__(self, *, fail_script_containing: str | None = None, samples: pd.DataFrame | None = None) -> None:
        self.db, self.calls, self.fail = FakeDb(samples), [], fail_script_containing

    def load_turtle(self, turtle: str, graph: str) -> list[dict]:
        self.calls.append(("ttl", graph))
        return [{"state": "00000", "message": "OK"}]

    def run_script(self, script: str) -> list[dict]:
        self.calls.append(("script", script))
        if self.fail and self.fail in script:
            return [{"state": "00000", "message": "OK"}, {"state": "42000", "message": "SQ074: syntax error"}]
        return [{"state": "00000", "message": "OK"}]

    def generate(self, var: str, expression: str) -> str:
        self.calls.append(("generate", expression[:50]))
        return "[]" if "AUDIT" in expression else "DB.DBA.RDF_QUAD_URI;"


def make_plan(concepts_ttl: str = "x") -> rv.Plan:
    return rv.Plan(
        id="p1", segment="odbcdemo", tables=["Demo.demo.Customers"], protocol="https", host="demo.openlinksw.com", tbox=TBOX, abox=ABOX,
        rules=RULES, tbox_ns="https://demo.openlinksw.com/schemas/odbcdemo/", abox_graph="https://demo.openlinksw.com/odbcdemo#",
        annotations="@prefix : <#> .", concepts_ttl=concepts_ttl, drop_script="", review={}, effects={}, collisions=[], problems=[],
        concepts={"terms": [{"iri": "https://demo.openlinksw.com/schemas/odbcdemo/concepts/Customers", "kind": "class"}]},
    )


SAMPLES = pd.DataFrame([["https://demo.openlinksw.com/schemas/odbcdemo/Customers", "https://demo.openlinksw.com/odbcdemo/customers/CustomerID/ALFKI#this", 91]])


def test_deploy_runs_every_step_in_the_skills_order() -> None:
    remote = FakeRemote(samples=SAMPLES)
    result = rv.deploy(remote, make_plan(), check_http=lambda iri: {"iri": iri, "ok": True, "status": 200})
    assert result["deployed"] is True
    assert [s["name"] for s in result["steps"]] == [
        "Validate the generated scripts", "Load the generated ontology", "Load the SKOS annotations",
        "Load the concept ontology and its alignment", "Run the RDF View script", "Apply the Linked Data rewrite rules",
        "Audit the RDF metadata", "Sample entities with a live query", "Dereference sample IRIs over HTTP",
    ]
    kinds = [c[0] for c in remote.calls]
    assert kinds[:3] == ["ttl", "ttl", "ttl"] and kinds[3:5] == ["script", "script"]  # ontology graph first, then views, then rules
    assert result["verification"]["samples"][0]["count"] == 91
    assert len(result["verification"]["dereferenced"]) == 3  # sample entity, its type, a concept


def test_deploy_stops_at_the_first_failure_and_says_where() -> None:
    remote = FakeRemote(samples=SAMPLES, fail_script_containing="create iri class")
    result = rv.deploy(remote, make_plan(), check_http=lambda iri: {"ok": True})
    assert result["deployed"] is False
    names = [s["name"] for s in result["steps"]]
    assert names[-1] == "Run the RDF View script" and result["steps"][-1]["status"] == "failed"
    assert "SQ074" in result["steps"][-1]["detail"]
    assert not any(c[0] == "script" and "URLREWRITE" in c[1] for c in remote.calls)  # the rules never ran


def test_deploy_refuses_scripts_with_unresolved_placeholders() -> None:
    plan = make_plan()
    plan.problems = ["view script: unresolved placeholder {host}"]
    result = rv.deploy(FakeRemote(), plan)
    assert result["deployed"] is False and [s["status"] for s in result["steps"]] == ["failed"]


def test_a_dereference_gap_is_reported_as_a_gap_not_a_failure() -> None:
    result = rv.deploy(FakeRemote(samples=SAMPLES), make_plan(), check_http=lambda iri: {"iri": iri, "ok": False, "status": 404})
    assert result["deployed"] is True and result["steps"][-1]["status"] == "gap"


def test_rollback_drops_clears_and_removes_in_that_order_and_names_what_it_leaves() -> None:
    remote = FakeRemote()
    result = rv.rollback(remote, make_plan())
    assert [s["name"] for s in result["steps"]] == ["Drop the quad maps and IRI classes", "Clear the ontology graph", "Remove the virtual directories"]
    assert any("CLEAR GRAPH <https://demo.openlinksw.com/schemas/odbcdemo/>" in c[1] for c in remote.calls if c[0] == "script")
    assert "rewrite rule lists" in result["left"]


def test_dereference_asks_for_rdf_and_reports_what_came_back() -> None:
    seen = {}

    class Resp:
        status, headers = 200, {"Content-Type": "text/turtle"}
        def read(self, n: int) -> bytes: return b"@prefix a: <x> ."
        def geturl(self) -> str: return "https://h/describe"

    def fetch(request):  # type: ignore[no-untyped-def]
        seen["accept"] = request.get_header("Accept")
        return Resp()

    ok = rv.dereference("https://h/e#this", fetch=fetch)
    assert ok["ok"] and ok["contentType"] == "text/turtle" and "text/turtle" in seen["accept"]
    assert rv.dereference("https://h/e", fetch=lambda r: (_ for _ in ()).throw(OSError("refused")))["ok"] is False


def test_the_pattern_table_shows_the_iris_the_server_will_mint() -> None:
    plan = make_plan()
    plan.effects = rv.describe_abox(ABOX, "https", "demo.openlinksw.com")
    rows = {r["artifact"]: r["iri"] for r in rv.iri_patterns(plan)}
    assert rows["Server (describe links use this scheme)"] == "https://demo.openlinksw.com"
    assert rows["Knowledge graph (views)"] == "https://demo.openlinksw.com/odbcdemo#" or rows["Knowledge graph (views)"] == plan.abox_graph
    assert rows["Rewrite path: knowledge graph"] == "http://demo.openlinksw.com/odbcdemo"  # the generator's scheme, not the server's
    assert rows["Entity IRI template (first table)"].startswith("http://demo.openlinksw.com/odbcdemo/customers/")


def test_fix_rules_points_sparql_rules_at_the_slash_path_and_the_loaded_ontology_graph():
    raw = ("'/sparql?query=DESCRIBE+%%3Chttp%%3A//^{URIQADefaultHost}^%U%%3E+FROM+%%3Chttp%%3A//^{URIQADefaultHost}^/schemas/s1%%23%%3E&format=%U',\n"
           "'/describe/?url=http%%3A//^{URIQADefaultHost}^%U%%23this&graph=http%%3A//^{URIQADefaultHost}^/s1%%23&distinct=0',")
    out = rv.fix_rules(raw, "s1")
    assert "'/sparql/?query=" in out and "'/sparql?query=" not in out
    assert "/schemas/s1/%%3E" in out and "/schemas/s1%%23" not in out
    assert "/s1%%23&distinct=0" in out  # the view graph keeps its '#'

"""Reusing other ontologies, and publishing RDF Views. Nothing here reaches the network or a database."""

from __future__ import annotations

import copy
import re
import sys
from pathlib import Path

import pytest
from rdflib import OWL, RDF, RDFS, SKOS, Graph, Namespace, URIRef

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import linkeddata  # noqa: E402
import ontologies  # noqa: E402
import r2rml  # noqa: E402
import rules  # noqa: E402
import server  # noqa: E402

VOC = """@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> . @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> . @prefix v: <http://voc.example/ns#> . @prefix dc: <http://purl.org/dc/elements/1.1/> .
<http://voc.example/ns> a owl:Ontology ; rdfs:label "Ein Vokabular"@de, "A vocabulary"@en .
v:Thing a owl:Class . v:Request a owl:Class ; rdfs:subClassOf v:Thing .
v:Order a owl:Class ; rdfs:subClassOf v:Request, rdfs:Resource ; rdfs:label "Order"@en ; rdfs:comment "A  request\\n to buy."@en .
v:orderDate a rdf:Property, owl:DatatypeProperty . v:customer a owl:ObjectProperty . v:note a rdf:Property .
dc:title a rdf:Property . rdfs:Thing a rdfs:Class ."""
V = "http://voc.example/ns#"
RR = Namespace("http://www.w3.org/ns/r2rml#")
ONT = Namespace("http://localhost:8890/shop/ontology#")
BASE = "http://localhost:8890/shop/"


def reader(text: str = VOC, media: str = "text/turtle"):
    return lambda url: (text.encode(), media, url)


@pytest.fixture
def voc() -> ontologies.Ontology:
    return ontologies.load("http://voc.example/ns#", reader())


@pytest.fixture
def maps() -> list[r2rml.ClassMap]:
    return [
        r2rml.ClassMap("Orders", "Shop.app.Orders", ["ID"], [("Orders_order_date", "OrderDate", "xsd:date"), ("Orders_total", "Total", "xsd:double")],
                       [("Orders_customers", "Customers", [("CustomerID", "ID")])]),
        r2rml.ClassMap("Customers", "Shop.app.Customers", ["ID"], [("Customers_notes", "Notes", "xsd:string")]),
    ]


# --- ontologies ---------------------------------------------------------------------------------------------


def test_an_ontology_lists_its_own_terms_and_not_those_it_borrows(voc) -> None:
    assert voc.title == "A vocabulary"
    assert {t.iri.removeprefix(V): t.kind for t in voc.terms.values()} == {"Order": "class", "Request": "class", "Thing": "class", "orderDate": "datatype", "customer": "object", "note": "property"}
    assert voc.terms[V + "Order"].comment == "A request to buy."


def test_terms_behind_a_redirecting_address_are_found() -> None:
    assert V + "Order" in ontologies.load("http://purl.example/voc", reader()).terms


@pytest.mark.parametrize("iri", ["ftp://voc.example/ns", "file:///etc/passwd", "voc", "http://voc.example/a b", 'http://voc.example/"x'])
def test_only_web_addresses_are_read(iri: str) -> None:
    with pytest.raises(ontologies.OntologyError, match="web address"):
        ontologies.load(iri, lambda _: pytest.fail("read"))


@pytest.mark.parametrize(("text", "media", "said"), [("<html>", "text/html", "not RDF"), ("not turtle", "text/turtle", "not valid"), ("", "text/turtle", "declares no")])
def test_a_document_that_is_no_ontology_is_refused_with_the_reason(text: str, media: str, said: str) -> None:
    with pytest.raises(ontologies.OntologyError, match=said):
        ontologies.load("http://voc.example/ns", reader(text, media))


def test_a_redirect_cannot_leave_the_web() -> None:
    with pytest.raises(ontologies.OntologyError, match="not a web address"):
        ontologies._HttpOnly().redirect_request(None, None, 302, "", {}, "ftp://voc.example/x")


LISTED = b'{"foaf": "http://xmlns.com/foaf/0.1/", "schema": "http://schema.org/", "sdo": "http://schema.org/", "org": "http://www.w3.org/ns/org#", "bad": "javascript:x", "worse": "http://x/ y"}'


def prefixes(listed: bytes = LISTED) -> tuple[ontologies.Prefixes, list[str]]:
    asked: list[str] = []
    return ontologies.Prefixes(lambda url: asked.append(url) or (listed, "application/json", url)), asked


@pytest.mark.parametrize(("text", "iri"), [("foaf", "http://xmlns.com/foaf/0.1/"), (" FOAF: ", "http://xmlns.com/foaf/0.1/"), ("schema:Order", "http://schema.org/")])
def test_a_prefix_stands_for_its_iri(text: str, iri: str) -> None:
    known, asked = prefixes()
    assert known.resolve(text) == known.resolve(text) == iri
    assert asked == [ontologies.Prefixes.SOURCE]  # once, and without what was typed


def test_an_iri_needs_no_prefix_list() -> None:
    known, asked = prefixes()
    assert known.resolve("http://voc.example/ns#") == "http://voc.example/ns#" and known.of("http://schema.org/") == "" and asked == []


def test_an_unknown_prefix_is_refused_with_what_is_near_it() -> None:
    with pytest.raises(ontologies.OntologyError, match="no prefix called foef. Near it: foaf"):
        prefixes()[0].resolve("foef")


def test_prefixes_are_found_by_name_and_by_iri() -> None:
    known, _ = prefixes()
    assert [m["prefix"] for m in known.search("o")][0] == "org"
    assert [m["prefix"] for m in known.search("schema.org")] == ["schema", "sdo"]
    assert [m["prefix"] for m in known.search("http://xmlns.com/foaf/0.1/Person")] == ["foaf"]
    assert known.of("http://schema.org") == "schema" and known.search("bad") == [] == known.search(" ")


def test_an_unreachable_list_is_reported_and_not_asked_for_again_at_once() -> None:
    known, asked = prefixes(b"<html>")
    for _ in range(2):
        with pytest.raises(ontologies.OntologyError, match="Give the ontology's IRI instead"):
            known.resolve("foaf")
    assert len(asked) == 1


def test_suggestions_match_names_and_kinds(maps, voc) -> None:
    suggested, gaps = ontologies.suggest(maps, [voc])
    assert {own: [s["iri"] for s in several] for own, several in suggested.items()} == {
        "Orders": [V + "Order"], "Orders_order_date": [V + "orderDate"], "Orders_customers": [V + "customer"], "Customers_notes": [V + "note"]}
    assert gaps == {}


PEOPLE = """@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> . @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> . @prefix s: <http://schema.org/> .
s:Thing a rdfs:Class . s:Person a rdfs:Class ; rdfs:subClassOf s:Thing . s:Organization a rdfs:Class ; rdfs:subClassOf s:Thing . s:JobPosting a rdfs:Class .
s:title a rdf:Property ; s:domainIncludes s:JobPosting . s:jobTitle a rdf:Property ; s:domainIncludes s:Person . s:name a rdf:Property ; s:domainIncludes s:Thing .
s:familyName a rdf:Property ; s:domainIncludes s:Person . s:birthDate a rdf:Property ; s:domainIncludes s:Person .
s:telephone a rdf:Property ; s:domainIncludes s:Person, s:Organization . s:employee a rdf:Property ; s:domainIncludes s:Organization ."""


def table(term: str, *columns: str, links: tuple[str, ...] = ()) -> r2rml.ClassMap:
    return r2rml.ClassMap(term, term, ["ID"], [(f"{term}_{c}", c, "xsd:string") for c in columns], [(f"{term}_{to.lower()}", to, [("X", "ID")]) for to in links])


def local(suggested: dict) -> dict[str, str]:
    return {own: ontologies.local_name(several[0]["iri"]) for own, several in suggested.items()}


def test_what_the_rows_are_decides_which_properties_suit_them() -> None:
    people = ontologies.load("http://schema.org/terms", reader(PEOPLE))
    maps = [table("Employees", "last_name", "birth_date", "title", "home_phone"), table("Shippers", "company_name", "phone", links=("Employees",)), table("Orders", "title", links=("Employees",))]
    suggested, gaps = ontologies.suggest(maps, [people])
    assert local(suggested) == {"Employees": "Person", "Employees_last_name": "familyName", "Employees_birth_date": "birthDate", "Employees_title": "jobTitle", "Employees_home_phone": "telephone",
                                "Shippers": "Organization", "Shippers_company_name": "name", "Shippers_phone": "telephone", "Shippers_employees": "employee"}
    assert suggested["Employees"][0]["why"].startswith("it has last name, birth date")
    assert "title is for JobPosting" in gaps["Orders_title"][0] and "employee is for Organization" in gaps["Orders_employees"][0]


def test_each_ontology_may_have_its_own_match_and_a_misleading_name_is_explained() -> None:
    foaf = ontologies.load("http://xmlns.com/foaf/0.1/", reader("""@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> . @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
        @prefix f: <http://xmlns.com/foaf/0.1/> . f:Person a rdfs:Class . f:title a rdf:Property . f:lastName a rdf:Property ; rdfs:domain f:Person . f:name a rdf:Property ."""))
    people = ontologies.load("http://schema.org/terms", reader(PEOPLE))
    suggested, gaps = ontologies.suggest([table("Employees", "last_name", "birth_date", "title", "title_of_courtesy")], [people, foaf])
    assert [s["iri"] for s in suggested["Employees_last_name"]] == ["http://schema.org/familyName", "http://xmlns.com/foaf/0.1/lastName"]
    assert "means Mr, Mrs or Dr" in gaps["Employees_title"][0] and suggested["Employees_title_of_courtesy"] == [{"iri": "http://xmlns.com/foaf/0.1/title", "why": "same meaning"}]


def test_a_row_can_be_said_with_terms_of_several_ontologies(maps, voc) -> None:
    choices = {"Orders": [{"iri": V + "Order"}, {"iri": V + "Request"}, {"iri": V + "Order"}], "Customers_notes": [{"iri": V + "note"}]}
    links = ontologies.check(choices, maps, [voc])
    assert len(links) == 3  # the same one twice is one
    ontologies.map_shared(links, maps)
    mapping = Graph().parse(data=r2rml.turtle(maps, BASE))
    assert {URIRef(V + "Order"), URIRef(V + "Request")} < set(mapping.objects(None, RR["class"]))


@pytest.mark.parametrize(("own", "iri", "said"), [
    ("Orders", V + "orderDate", "is a class, but"), ("Orders_total", V + "customer", "for values, but"), ("Orders_customers", V + "orderDate", "for links, but"),
    ("Orders", "http://elsewhere.example/X", "No ontology added"), ("Nothing", V + "Order", "no term called"), ("Orders", V + 'Order> . <x', "No ontology added")])
def test_a_choice_that_cannot_work_is_refused(maps, voc, own: str, iri: str, said: str) -> None:
    with pytest.raises(ontologies.OntologyError, match=said):
        ontologies.check({own: [{"iri": iri}]}, maps, [voc])


@pytest.mark.parametrize(("own", "iri", "relation"), [("Orders", "Order", "inverse"), ("Orders_order_date", "orderDate", "inverse"), ("Orders", "Order", "wrong")])
def test_only_a_link_has_an_inverse(maps, voc, own: str, iri: str, relation: str) -> None:
    with pytest.raises(ontologies.OntologyError, match="cannot be related"):
        ontologies.check({own: [{"iri": V + iri, "relation": relation}]}, maps, [voc])


def chosen(maps, voc, **others: tuple[str, str]) -> list[ontologies.Link]:
    choices = ontologies.suggest(maps, [voc])[0]
    return ontologies.check(choices | {own: [{"iri": iri, "relation": relation}] for own, (iri, relation) in others.items()}, maps, [voc])


def test_reused_terms_are_in_the_ontology_and_the_mapping_beside_the_own_ones(maps, voc) -> None:
    links = chosen(maps, voc, Orders_total=(" ", "kind"))
    said = Graph().parse(data=ontologies.cross_references(links, maps, [voc], BASE))
    ontologies.map_shared(links, maps)
    assert (ONT.Orders, RDFS.subClassOf, URIRef(V + "Order")) in said
    assert (ONT.Orders_customers, RDFS.subPropertyOf, URIRef(V + "customer")) in said
    mapping = Graph().parse(data=r2rml.turtle(maps, BASE))
    assert set(mapping.objects(None, RR["class"])) == {ONT.Orders, ONT.Customers, URIRef(V + "Order")}
    for own, iri in (("Orders_order_date", "orderDate"), ("Orders_customers", "customer")):
        (place,) = mapping.subjects(RR.predicate, ONT[own])
        assert set(mapping.objects(place, RR.predicate)) == {ONT[own], URIRef(V + iri)}
    (total,) = mapping.subjects(RR.predicate, ONT.Orders_total)
    assert len(list(mapping.objects(total, RR.predicate))) == 1


def test_each_relation_is_said_in_its_own_words(maps, voc) -> None:
    links = chosen(maps, voc, Orders=(V + "Order", "same"), Orders_customers=(V + "customer", "inverse"), Customers_notes=(V + "note", "close"), Orders_order_date=(V + "orderDate", "same"))
    said = Graph().parse(data=ontologies.cross_references(links, maps, [voc], BASE))
    assert {(ONT.Orders, OWL.equivalentClass, URIRef(V + "Order")), (ONT.Orders_customers, OWL.inverseOf, URIRef(V + "customer")),
            (ONT.Customers_notes, SKOS.closeMatch, URIRef(V + "note")), (ONT.Orders_order_date, OWL.equivalentProperty, URIRef(V + "orderDate"))} <= set(said)
    ontologies.map_shared(links, maps)
    mapping = r2rml.turtle(maps, BASE)
    assert V + "Order>" in mapping and V + "orderDate>" in mapping
    assert V + "customer>" not in mapping and V + "note>" not in mapping  # a mapping cannot say the one, and must not say the other


def two(own_foaf: str = "", own_schema: str = "") -> list[ontologies.Ontology]:
    """Schema.org and FOAF in little, with what each says of the other."""
    head = "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> . @prefix owl: <http://www.w3.org/2002/07/owl#> . @prefix s: <http://schema.org/> . @prefix f: <http://xmlns.com/foaf/0.1/> . "
    return [ontologies.load("http://schema.org/terms", reader(head + 's:Thing a rdfs:Class . s:Person a rdfs:Class ; rdfs:label "A \\"Person\\""@en ; rdfs:subClassOf s:Thing . s:Organization a rdfs:Class . s:name a owl:DatatypeProperty . ' + own_schema)),
            ontologies.load("http://xmlns.com/foaf/0.1/", reader(head + "f:Agent a owl:Class . f:Person a owl:Class ; rdfs:subClassOf f:Agent . f:Organization a owl:Class . f:name a owl:DatatypeProperty . " + own_foaf))]


S_, F_ = "http://schema.org/", "http://xmlns.com/foaf/0.1/"
BOTH = {"Customer": [{"iri": S_ + "Person"}, {"iri": F_ + "Person"}], "CustomerCompany": [{"iri": S_ + "Organization"}, {"iri": F_ + "Organization"}]}


def said_of(choices: dict, known: list) -> tuple[Graph, str, list]:
    maps = [table("Customer", "fname"), table("CustomerCompany", "company")]
    links = ontologies.check(choices, maps, known)
    text = ontologies.cross_references(links, maps, known, BASE)
    return Graph().parse(data=text), text, rules.derive(links, maps, known, BASE)


@pytest.mark.parametrize("known", [two(own_foaf="f:Person owl:equivalentClass s:Person ."), two(own_schema="s:Person owl:equivalentClass f:Person .")])
def test_shared_classes_that_an_ontology_calls_equivalent_are_said_to_be(known: list) -> None:
    said, text, _ = said_of(BOTH, known)
    assert (URIRef(S_ + "Person"), OWL.equivalentClass, URIRef(F_ + "Person")) in said
    assert text.index("What the shared ontologies say") < text.index("Person> owl:equivalentClass") < text.index("Taken to be the same here")


def test_shared_classes_of_one_name_chosen_for_one_class_are_taken_to_be_the_same_and_that_is_noted() -> None:
    said, text, _ = said_of(BOTH, two(own_foaf="f:Person owl:equivalentClass s:Person ."))
    assert (URIRef(S_ + "Organization"), OWL.equivalentClass, URIRef(F_ + "Organization")) in said
    assert "Organization> owl:equivalentClass" in text.split("Taken to be the same here")[1] and "Person> owl:equivalentClass" not in text.split("Taken to be the same here")[1]
    apart, text, _ = said_of({"Customer": BOTH["Customer"][:1], "CustomerCompany": BOTH["CustomerCompany"][1:]}, two())
    assert not list(apart.triples((None, OWL.equivalentClass, None))) and "Taken" not in text


def test_every_shared_term_used_is_declared_with_where_it_comes_from() -> None:
    said, _, _ = said_of({**BOTH, "Customer_fname": [{"iri": S_ + "name", "relation": "close"}]}, two())
    for iri in (S_ + "Person", S_ + "Thing", F_ + "Agent", F_ + "Organization"):
        assert (URIRef(iri), RDF.type, OWL.Class) in said and said.value(URIRef(iri), RDFS.label) and said.value(URIRef(iri), RDFS.isDefinedBy)
    assert str(said.value(URIRef(S_ + "Person"), RDFS.label)) == 'A "Person"' and (URIRef(S_ + "name"), RDF.type, OWL.DatatypeProperty) in said


def test_rows_are_found_by_an_equivalent_that_was_not_chosen_itself() -> None:
    said, _, found = said_of({"Customer": [{"iri": F_ + "Person"}]}, two(own_foaf="f:Person owl:equivalentClass s:Person ."))
    assert {r.shared for r in found} == {F_ + "Person", F_ + "Agent", S_ + "Person", S_ + "Thing"}
    assert (URIRef(S_ + "Person"), RDF.type, OWL.Class) in said


# --- inference rules ----------------------------------------------------------------------------------------


@pytest.fixture
def derived(maps, voc) -> list[rules.Rule]:
    links = chosen(maps, voc, Orders_customers=(V + "customer", "inverse"), Customers_notes=(V + "note", "close"), Customers=(V + "Order", "kind"))
    return rules.derive(links, maps, [voc], BASE)


def test_rules_follow_the_hierarchy_and_gather_every_source(derived) -> None:
    by = {r.shared.removeprefix(V): r for r in derived}
    assert set(by) == {"Order", "Request", "Thing", "orderDate", "customer"}  # and nothing for the near match
    assert {s.own for s in by["Thing"].sources} == {str(ONT.Orders), str(ONT.Customers)}
    assert [s.inverse for s in by["customer"].sources] == [True] and by["customer"].sources[0].of == str(ONT.Orders)


def test_a_hierarchy_that_goes_in_circles_ends(maps) -> None:
    round_ = ontologies.load("http://voc.example/ns", reader(VOC + " v:Thing rdfs:subClassOf v:Order ."))
    links = ontologies.check({"Orders": [{"iri": V + "Order"}]}, maps, [round_])
    assert len(rules.derive(links, maps, [round_], BASE)) == 3


def test_a_table_without_a_key_has_no_rows_to_find(maps, voc) -> None:
    maps[1].key = []
    links = ontologies.check({"Customers": [{"iri": V + "Order"}], "Customers_notes": [{"iri": V + "note"}]}, maps, [voc])
    assert rules.derive(links, maps, [voc], BASE) == []


def test_macros_replace_the_shared_pattern(derived) -> None:
    text = rules.macros(derived, BASE + "library")
    assert text.count("defmacro") == len(derived) and text.count("union") == 3
    assert f"{{ ?s <{V}customer> ?v }}\n    {{ ?v <{ONT}Orders_customers> ?s }}" in text
    assert text.count("{") == text.count("}") and text.endswith("ask where { <nosuch> <nosuch> <nosuch> }")


@pytest.mark.parametrize(("form", "predicate"), [("spin", "http://spinrdf.org/sp#text"), ("shacl", "http://www.w3.org/ns/shacl#construct")])
def test_spin_and_shacl_say_the_same_in_queries_that_work(derived, form: str, predicate: str) -> None:
    said = Graph().parse(data=getattr(rules, form)(derived))
    data = Graph().parse(data=f"<urn:o> a <{ONT.Orders}> ; <{ONT.Orders_customers}> <urn:c> . <urn:c> a <{ONT.Customers}> .")
    out = Graph()
    for query in said.objects(None, URIRef(predicate)):
        out += data.query(str(query)).graph
    assert (URIRef("urn:c"), URIRef(V + "customer"), URIRef("urn:o")) in out
    assert (URIRef("urn:o"), RDF.type, URIRef(V + "Thing")) in out and (URIRef("urn:c"), RDF.type, URIRef(V + "Request")) in out
    assert len(list(said.subjects(URIRef(predicate), None))) == sum(len(r.sources) for r in derived)


def test_each_engine_is_only_asked_what_it_can_answer(derived) -> None:
    asked = {e: [t.shared for t in rules.trials(derived, e, "urn:g")] for e in ("macros", "spin", "shacl", "builtin")}
    assert len(asked["macros"]) == 3 and asked["shacl"] == asked["spin"]
    assert len(asked["spin"]) == 2 and "orderDate" in asked["spin"][1]
    assert all(f"?s a <{ONT}" in q for q in asked["spin"]) and not any("customer>" in q for q in asked["spin"])
    assert len(asked["builtin"]) == 1 and "customer" in asked["builtin"][0]


# --- publishing ---------------------------------------------------------------------------------------------


class Remote:
    """Stands in for a server: the graphs it holds, whether the quad map exists, and what was run."""

    def __init__(self, *, fails: str = "", folder_taken: bool = False, private: bool = True) -> None:
        self.graphs: dict[str, str] = {}
        self.quad_map, self.fails, self.folder_taken, self.private, self.ran = False, fails, folder_taken, private, []
        self.db = self
        self.lacks: set[str] = set()
        self.trial, self.trial_free = False, False
        self.libraries: set[str] = set()
        self.foreign = 0

    def _maybe_fail(self, what: str) -> None:
        self.ran.append(what)
        if self.fails and self.fails in what:
            raise linkeddata.LinkedDataError("the server said no")

    def execute(self, sql: str, *_: object):
        self._maybe_fail(sql)
        if "r2rml#version>" in sql:
            found = re.search(r'version> "(\w+)"', self.graphs.get(BASE + "r2rml#", ""))
            return server.pd.DataFrame([[found[1]]] if found else [])
        if "granted" in sql:
            return server.pd.DataFrame([["Shop.app.Orders"]] if "granted" in self.graphs.get(BASE + "r2rml#", "") else [])
        if "RULE_SET" in sql or "SHACL_RULES" in sql:
            if "SHACL_RULES" in sql:
                self.libraries.add(sql.split("'")[3])
            return server.pd.DataFrame()
        if "<nosuch>" in sql:
            if not any(f"<{x}>" in sql for x in self.libraries):
                raise RuntimeError("SP031: SPARQL compiler: Unknown SPARQL macro library")
            return server.pd.DataFrame([[0]])
        if V in sql:  # asked in shared terms: only a library that is there and named finds anything
            return server.pd.DataFrame([["a"], [None]] if any(f"macro-lib <{x}>" in sql for x in self.libraries) else [])
        if "DISTINCT" in sql:
            return server.pd.DataFrame([["a"]])
        if "?s a <" in sql:
            return server.pd.DataFrame([[BASE + "Orders/1#this"]] if self.quad_map else [])
        return server.pd.DataFrame()

    def scalar(self, sql: str, *_: object):
        self.ran.append(sql)
        if "STRSTARTS" in sql:
            return self.foreign
        if "__proc_exists" in sql:
            return None if any(x in sql for x in self.lacks) else 1
        if noted := re.search(r"r2rml#(ruleSet|macros|spin|shacl|terms)>", sql):
            return int(f"r2rml#{noted[1]}>" in self.graphs.get(BASE + "r2rml#", ""))
        if "UserMaps" in sql:
            return int(self.trial if linkeddata.quad_map_iri(linkeddata.Names(BASE[:-1] + "-trial/")) in sql else self.quad_map)
        if linkeddata.MARK in sql:
            return int(linkeddata.MARKED_BY in self.graphs.get(BASE + "r2rml#", ""))
        if "HTTP_PATH" in sql:
            return int(self.folder_taken)
        if "SYS_GRANTS" in sql:
            return int(not self.private)
        return 2 if sql.startswith("SELECT length") else "x"

    def text(self, expression: str) -> str:
        return f"create macro library <{BASE}rules#>" if "DEFSPIN" in expression else "create quad maps"

    def define(self, sparql: str) -> None:
        self._maybe_fail(sparql)
        name = re.search(r"(?i)library <([^>]+)>", sparql)
        if name:
            (self.libraries.discard if sparql.startswith("DROP") else self.libraries.add)(name[1])
        elif self.trial_free and not self.trial and not sparql.startswith("DROP"):
            self.trial = True
        elif self.trial and sparql.startswith("DROP"):
            self.trial = self.trial_free = False
        else:
            self.quad_map = not sparql.startswith("DROP")

    def load(self, turtle: str, graph: str) -> None:
        self._maybe_fail(f"load {graph}")
        self.graphs[graph] = self.graphs.get(graph, "") + turtle

    def triples(self, graph: str) -> int:
        return len(self.graphs.get(graph, ""))

    def clear(self, graph: str) -> None:
        self._maybe_fail(f"clear {graph}")
        self.graphs.pop(graph, None)


def plan(remote: Remote, base: str = BASE, rules: list | None = None) -> linkeddata.Plan:
    return linkeddata.prepare(remote, base=base, ontology_ttl="ontology", mapping_ttl="mapping", classes=["Orders"], tables=["Shop.app.Orders"], rules=rules)


@pytest.fixture(autouse=True)
def rewrite_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(linkeddata, "_rules", lambda remote, _: remote._maybe_fail("rules") or "2 virtual directories")


def answers(iri: str, accept: str) -> dict:
    if accept == "text/html":
        return {"status": 303, "location": "http://localhost:8890/describe/?uri=x", "body": ""}
    return {"status": 200, "location": "", "body": f"<{iri}> a <{ONT}Orders> ."}


@pytest.mark.parametrize("base", ["http://localhost:8890/", "http://localhost:8890/shop", "urn:shop:", "http://localhost/a'b/", "http://localhost/a>b/", "http://localhost/a b/", "http://localhost/a{b}/"])
def test_a_base_iri_that_cannot_be_served_or_quoted_is_refused(base: str) -> None:
    with pytest.raises(linkeddata.LinkedDataError, match="web address on this server"):
        linkeddata.Names(base)


def test_reviewing_leaves_nothing_behind() -> None:
    remote = Remote()
    assert plan(remote).private_tables == ["Shop.app.Orders"]
    assert remote.graphs == {} and not remote.quad_map


def test_publishing_and_removing() -> None:
    remote = Remote()
    result = linkeddata.publish(remote, plan(remote), open_tables=True, get=answers)
    assert result["published"] and all(s["status"] == "done" for s in result["steps"]) and all(c["ok"] for c in result["checks"])
    assert remote.quad_map and "GRANT SELECT ON Shop.app.Orders TO SPARQL_SELECT" in remote.ran
    assert plan(remote).collisions == ["RDF Views made by this demo are already published under this base IRI. Remove them first."]
    assert linkeddata.remove(remote, BASE)["removed"]
    assert remote.graphs == {} and not remote.quad_map and "REVOKE SELECT ON Shop.app.Orders FROM SPARQL_SELECT" in remote.ran


@pytest.mark.parametrize(("engine", "library"), [("macros", "library"), ("spin", "rules#"), ("shacl", "library")])
def test_rules_are_made_tried_and_removed(derived, engine: str, library: str) -> None:
    remote = Remote()
    result = linkeddata.publish(remote, plan(remote, rules=derived), open_tables=True, engine=engine, get=answers)
    assert result["published"] and all(s["status"] == "done" for s in result["steps"])
    assert remote.libraries == {BASE + library}
    assert result["trials"] and all((t["ok"], t["found"], t["expected"], t["without"]) == (True, 1, 1, 0) for t in result["trials"])
    assert linkeddata.remove(remote, BASE)["removed"]
    assert remote.libraries == set() and remote.graphs == {}


def test_rules_that_find_nothing_are_reported(derived, monkeypatch: pytest.MonkeyPatch) -> None:
    remote = Remote()
    monkeypatch.setattr(linkeddata, "_make_rules", lambda *_: "said it worked")
    result = linkeddata.publish(remote, plan(remote, rules=derived), open_tables=True, engine="macros", get=answers)
    assert result["published"] and result["steps"][-1]["status"] == "failed" and not any(t["ok"] for t in result["trials"])


def test_rules_that_cannot_be_made_undo_the_rest(derived) -> None:
    remote = Remote()
    ready = plan(remote, rules=derived)
    remote.fails = "create macro library"
    assert not linkeddata.publish(remote, ready, open_tables=True, engine="macros", get=answers)["published"]
    assert remote.graphs == {} and not remote.quad_map
    assert not [r for r in remote.ran if r.startswith("DROP SILENT SPIN")]  # dropping one that is not there can hang


def test_only_what_the_server_has_is_offered(derived) -> None:
    remote = Remote()
    remote.lacks = {"SHACL"}
    ready = plan(remote, rules=derived)
    assert ready.engines == ["macros", "spin", "builtin"] and plan(remote).engines == []
    assert linkeddata.unsupported(remote, ready.engines) == {"shacl": "This Virtuoso server does not have DB.DBA.SHACL_RULES_COMPILE_GRAPH."}
    remote.lacks = {"SHACL_RULES_COMPILE_GRAPH"}  # a build with the newer procedures only
    assert "newer SHACL procedures" in linkeddata.unsupported(remote, ready.engines)["shacl"]
    remote.lacks = {"SHACL"}
    with pytest.raises(linkeddata.LinkedDataError, match="cannot make rules of that kind"):
        linkeddata.publish(remote, ready, open_tables=True, engine="shacl")
    remote.lacks = {"R2RML_DEREF_RULES"}
    with pytest.raises(linkeddata.LinkedDataError, match="lacks DB.DBA.R2RML_DEREF_RULES"):
        plan(remote)


def test_no_library_is_dropped_that_was_not_made() -> None:
    remote = Remote()
    linkeddata.publish(remote, plan(remote), open_tables=True, get=answers)
    linkeddata.remove(remote, BASE)
    assert not [r for r in remote.ran if "SPIN LIBRARY" in r]


def test_a_new_version_replaces_the_old_one_once_it_has_been_tried() -> None:
    remote = Remote()
    linkeddata.publish(remote, plan(remote), open_tables=True, get=answers)
    newer = plan(remote)
    newer.ontology_ttl = "ontology, improved"
    names = newer.names
    assert linkeddata.published_version(remote, names) == plan(remote).fingerprint != newer.fingerprint
    remote.trial_free = True
    result = linkeddata.replace(remote, newer, open_tables=True, get=answers)
    assert result["published"] and result["steps"][0]["name"] == "Try the new version out" and all(s["status"] == "done" for s in result["steps"])
    assert remote.graphs[BASE + "ontology#"] == "ontology, improved" and linkeddata.published_version(remote, names) == newer.fingerprint
    assert not [g for g in remote.graphs if "-trial" in g]
    assert remote.ran.count("GRANT SELECT ON Shop.app.Orders TO SPARQL_SELECT") == 2  # taken back with the old one, given again for the new


def test_what_is_published_can_be_shown_as_it_is_on_the_server() -> None:
    remote = Remote()
    linkeddata.publish(remote, plan(remote), open_tables=True, get=answers)
    names = linkeddata.Names(BASE)
    seen = linkeddata.in_place(remote, names, [{"term": "Orders", "iri": BASE + "Orders/1#this"}])
    assert seen["quadMaps"] == "create quad maps" and seen["quadMap"] == linkeddata.quad_map_iri(names)
    assert seen["graphs"] == {"rows": BASE + "data#", "ontology": BASE + "ontology#", "mapping": BASE + "r2rml#"} and seen["entities"][0]["term"] == "Orders"


def test_a_version_virtuoso_refuses_leaves_the_old_one_alone() -> None:
    remote = Remote()
    linkeddata.publish(remote, plan(remote), open_tables=True, get=answers)
    newer, before = plan(remote), dict(remote.graphs)
    remote.trial_free, remote.fails = True, "create quad maps"
    result = linkeddata.replace(remote, newer, open_tables=True, get=answers)
    assert not result["published"] and result["kept"] and [s["status"] for s in result["steps"]] == ["failed"]
    assert remote.graphs == before and remote.quad_map


TRIAL = BASE[:-1] + "-trial/r2rml#"


def test_what_an_earlier_try_left_behind_does_not_block_the_next() -> None:
    remote = Remote()
    linkeddata.publish(remote, plan(remote), open_tables=True, get=answers)
    remote.graphs[TRIAL] = "left behind"
    remote.trial_free = True
    result = linkeddata.replace(remote, plan(remote), open_tables=True, get=answers)
    assert result["published"] and TRIAL not in remote.graphs


@pytest.mark.parametrize(("graphs", "foreign"), [({TRIAL: "x"}, 3), ({TRIAL: "x", BASE[:-1] + "-trial/ontology#": "y"}, 0)])
def test_what_someone_else_put_at_the_trial_address_is_left_alone(graphs: dict, foreign: int) -> None:
    remote = Remote()
    linkeddata.publish(remote, plan(remote), open_tables=True, get=answers)
    remote.graphs.update(graphs)
    remote.foreign, before = foreign, {**remote.graphs}
    result = linkeddata.replace(remote, plan(remote), open_tables=True, get=answers)
    assert result["kept"] and "another name" in result["steps"][0]["detail"] and remote.graphs == before


def test_a_trial_that_cannot_be_dropped_still_clears_its_mapping() -> None:
    remote = Remote()
    linkeddata.publish(remote, plan(remote), open_tables=True, get=answers)
    remote.trial_free, remote.fails = True, "DROP SILENT QUAD MAP"
    result = linkeddata.replace(remote, plan(remote), open_tables=True, get=answers)
    assert result["kept"] and TRIAL not in remote.graphs


def test_a_free_name_is_found_beside_the_one_in_use(monkeypatch: pytest.MonkeyPatch) -> None:
    used = {BASE[:-1] + "-2/", BASE[:-1] + "-3/"}
    monkeypatch.setattr(linkeddata, "_collisions", lambda _, names: ["taken"] if names.base in used else [])
    assert linkeddata.free_base(Remote(), BASE) == linkeddata.free_base(Remote(), BASE[:-1] + "-2/") == BASE[:-1] + "-4/"


def test_only_this_demos_own_can_be_replaced_and_new_public_tables_need_consent() -> None:
    remote = Remote()
    with pytest.raises(linkeddata.LinkedDataError, match="Nothing made by this demo"):
        linkeddata.replace(remote, plan(remote), open_tables=True)
    linkeddata.publish(remote, plan(remote), open_tables=True, get=answers)
    with pytest.raises(linkeddata.LinkedDataError, match="cannot read these tables"):
        linkeddata.replace(remote, plan(remote), open_tables=False)
    assert remote.quad_map


def test_making_tables_public_needs_consent() -> None:
    remote = Remote()
    with pytest.raises(linkeddata.LinkedDataError, match="cannot read these tables"):
        linkeddata.publish(remote, plan(remote), open_tables=False)
    assert remote.graphs == {}


def test_tables_already_public_are_neither_granted_nor_taken_back() -> None:
    remote = Remote(private=False)
    linkeddata.publish(remote, plan(remote), open_tables=False, get=answers)
    linkeddata.remove(remote, BASE)
    assert not [r for r in remote.ran if r.startswith(("GRANT", "REVOKE"))]


@pytest.mark.parametrize("fails", [f"load {BASE}ontology#", "create quad maps", "GRANT", "rules"])
def test_a_failure_is_reported_and_undone(fails: str) -> None:
    remote = Remote()
    ready = plan(remote)
    remote.fails = fails
    result = linkeddata.publish(remote, ready, open_tables=True, get=answers)
    assert not result["published"] and "the server said no" in [s["detail"] for s in result["steps"]]
    assert remote.graphs == {} and not remote.quad_map


def test_what_is_there_already_is_not_touched() -> None:
    remote = Remote(folder_taken=True)
    remote.graphs[BASE + "ontology#"] = "someone's"
    ready = plan(remote)
    assert len(ready.collisions) == 2
    with pytest.raises(linkeddata.LinkedDataError, match="already"):
        linkeddata.publish(remote, ready, open_tables=True)
    with pytest.raises(linkeddata.LinkedDataError, match="Nothing made by this demo"):
        linkeddata.remove(remote, BASE)
    assert remote.graphs == {BASE + "ontology#": "someone's"}


def test_an_unfinished_removal_can_be_tried_again() -> None:
    remote = Remote()
    linkeddata.publish(remote, plan(remote), open_tables=True, get=answers)
    remote.fails = "DROP SILENT"
    assert not linkeddata.remove(remote, BASE)["removed"]
    remote.fails = ""
    assert linkeddata.remove(remote, BASE)["removed"] and remote.graphs == {}


def test_a_compile_error_reported_as_a_row_is_raised() -> None:
    class Cursor:
        description = True

        def execute(self, _: str) -> None: ...
        def close(self) -> None: ...
        def fetchall(self) -> list:
            return [("00000", "fine\x00"), ("22023", "The datatype is not supported")]

    db = type("Db", (), {"conn": type("Conn", (), {"cursor": lambda _: Cursor()})()})()
    with pytest.raises(linkeddata.LinkedDataError, match="22023 The datatype is not supported"):
        linkeddata.Remote(db).define("x")


def test_the_quad_map_is_named_as_virtuoso_names_it() -> None:
    assert linkeddata.quad_map_iri(linkeddata.Names("http://localhost:8890/aodemo/")) == "urn:qm:0620f11fc920fd2781927404f814d73c2e597909"


@pytest.mark.parametrize(("status", "body", "ok"), [(404, "", False), (200, "<html>", False), (200, "<http://x> a <http://y> .", False)])
def test_an_iri_must_answer_about_itself(status: int, body: str, ok: bool) -> None:
    program, _ = linkeddata.check_iris([BASE + "Orders/1#this"], lambda *_: {"status": status, "location": "", "body": body})
    assert program["ok"] is ok


def test_floating_point_columns_keep_their_own_type_in_virtuoso(maps) -> None:
    before = copy.deepcopy(maps)
    text = r2rml.turtle(server._for_virtuoso(maps), BASE)
    assert "xsd:double" not in text and "xsd:date" in text
    assert maps == before


def test_publishing_is_for_virtuoso_only(monkeypatch: pytest.MonkeyPatch) -> None:
    session = server.Session()
    session.db = type("Db", (), {"dbms_name": "PostgreSQL"})()
    monkeypatch.setattr(server, "SESSION", session)
    for call in (server.api_views_plan, server.api_views_publish, server.api_views_remove):
        with pytest.raises(server.ApiError, match="Choose the server to make them in"):
            call({"base": BASE})

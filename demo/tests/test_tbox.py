"""Every term the demo mints is described, and says which ontology it is from."""

from __future__ import annotations

import pytest
from rdflib import OWL, RDF, RDFS, SKOS, Graph, Literal, Namespace, URIRef

from test_server import server, shop  # noqa: F401 - shop is a fixture

import linkeddata  # noqa: E402
import tbox  # noqa: E402

BASE = "http://example.com/app/"
NS = Namespace(BASE + "ontology#")
SCHEMA = Namespace("http://schema.org/")


@pytest.fixture(params=[False, True], ids=["ossie", "sketch"])
def graph(shop, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Graph:  # noqa: F811
    if request.param:
        monkeypatch.setattr(server, "ossie_documents", lambda *_: (_ for _ in ()).throw(RecursionError("loop")))
    return Graph().parse(data=server.api_ontology({})["owl"]["turtle"])


def test_every_term_is_finished(graph: Graph) -> None:
    ontology = URIRef(str(NS))
    terms = {t for kind in (OWL.Class, OWL.DatatypeProperty, OWL.ObjectProperty) for t in graph.subjects(RDF.type, kind)}
    assert len(terms) > 20 and tbox.unfinished(graph.serialize(format="turtle"), BASE) == {}
    for t in terms:
        label, comment = graph.value(t, RDFS.label), graph.value(t, RDFS.comment)
        assert graph.value(t, RDFS.isDefinedBy) == ontology and graph.value(t, SKOS.prefLabel) == label and graph.value(t, SKOS.definition) == comment
        assert len(list(graph.objects(t, RDFS.label))) == 1 and "_" not in label and "{" not in comment and len(comment) > 12


def test_the_ontology_and_its_document_are_two_things_with_names_of_their_own(graph: Graph) -> None:
    ontology, document = URIRef(str(NS)), URIRef(BASE + "ontology")
    assert set(graph.subjects(RDF.type, OWL.Ontology)) == {ontology} and set(graph.objects(document, RDF.type)) == {SCHEMA.CreativeWork}
    assert (document, SCHEMA.about, ontology) in graph
    for p in (SCHEMA.name, SCHEMA.description):
        assert graph.value(ontology, p) and graph.value(document, p) and graph.value(ontology, p) != graph.value(document, p)
    assert graph.value(ontology, RDFS.label) and graph.value(ontology, RDFS.comment)


def test_links_say_only_what_is_certain(graph: Graph) -> None:
    link = NS.Orders_customers if (NS.Orders_customers, None, None) in graph else NS.Orders_CustomerID
    assert {OWL.ObjectProperty, OWL.AsymmetricProperty, OWL.IrreflexiveProperty} <= set(graph.objects(link, RDF.type))
    own = """@prefix : <http://example.com/app/ontology#> . @prefix owl: <http://www.w3.org/2002/07/owl#> . @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .

:Staff a owl:Class ;
    rdfs:label "Staff"@en .

:Staff_boss a owl:ObjectProperty, owl:FunctionalProperty ;
    rdfs:domain :Staff ; rdfs:range :Staff ;
    rdfs:label "boss"@en ."""
    done = Graph().parse(data=tbox.complete(own, BASE, "x", []))
    assert set(done.objects(NS.Staff_boss, RDF.type)) == {OWL.ObjectProperty, OWL.FunctionalProperty}


@pytest.mark.parametrize(("name", "label"), [("CustomersContact", "customers contact"), ("ship_via", "ship via"), ("OrderID", "order ID"), ("Order_Details", "order details"), ("ISBN", "ISBN")])
def test_names_are_written_as_people_write_them(name: str, label: str) -> None:
    assert tbox.words(name) == label


def test_what_an_edited_ontology_lacks_is_said(shop) -> None:  # noqa: F811
    text = server.api_ontology({})["owl"]["turtle"] + "\n:Orders_extra a owl:DatatypeProperty ; rdfs:label \"extra\"@en .\n"
    (note, *_) = server.api_edit({"doc": "ontology", "text": text})["edits"]["ontology"]["warnings"]
    assert note == "Orders_extra lacks a description and a domain and a range and rdfs:isDefinedBy to the ontology."


def test_a_term_without_a_match_says_it_was_looked_at(shop, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    voc = b"@prefix owl: <http://www.w3.org/2002/07/owl#> . <http://voc.example/ns#Order> a owl:Class ."
    added = server.ontologies.load("http://voc.example/ns", lambda url: (voc, "text/turtle", url))
    added.prefix = "voc"
    monkeypatch.setattr(server, "ONTOLOGIES", {"v": added})
    result = server.api_reuse_apply({"choices": {"Orders": [{"iri": "http://voc.example/ns#Order"}]}})
    said = Graph().parse(data=result["links"]["turtle"])
    assert (NS.Customers, SKOS.editorialNote, Literal("Compared with voc: no shared term was chosen for this one.", lang="en")) in said and (NS.Orders, SKOS.editorialNote, None) not in said
    assert result["links"]["count"] == 1 and server.api_edit({"doc": "links", "text": result["links"]["turtle"]})["links"]["count"] == 1


def test_the_views_leave_room_for_the_terms_in_their_graph() -> None:
    assert linkeddata.shared_graph("create x as graph <g> option (exclusive) { }") == "create x as graph <g> { }"


def test_nothing_generated_has_a_blank_node(shop, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    voc = b"@prefix owl: <http://www.w3.org/2002/07/owl#> . <http://voc.example/ns#Order> a owl:Class . <http://voc.example/ns#who> a owl:ObjectProperty ."
    monkeypatch.setattr(server, "ONTOLOGIES", {"v": server.ontologies.load("http://voc.example/ns", lambda url: (voc, "text/turtle", url))})
    choices = {"Orders": [{"iri": "http://voc.example/ns#Order"}], "Orders_customers": [{"iri": "http://voc.example/ns#who", "relation": "inverse"}]}
    result = server.api_reuse_apply({"choices": choices, "infer": True})
    documents = {"ontology": result["owl"]["turtle"], "mapping": result["r2rml"]["turtle"], "by query": result["r2rml"]["queryTurtle"], "links": result["links"]["turtle"], "spin": result["rules"]["spin"], "shacl": result["rules"]["shacl"]}
    assert {name: tbox.blank_nodes(text) for name, text in documents.items()} == dict.fromkeys(documents, 0)
    assert all(len(Graph().parse(data=text)) > 2 for text in documents.values())


def test_a_key_is_a_list_whose_nodes_can_be_looked_up() -> None:
    own = """@prefix : <http://example.com/app/ontology#> . @prefix owl: <http://www.w3.org/2002/07/owl#> . @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .

:OrderDetails a owl:Class ;
    rdfs:label "OrderDetails"@en ;
    owl:hasKey ( :OrderDetails_orders :OrderDetails_line_no ) ."""
    done = Graph().parse(data=tbox.complete(own, BASE, "x", []))
    key = done.value(NS.OrderDetails, OWL.hasKey)
    assert key == NS["key-OrderDetails"] and list(done.items(key)) == [NS.OrderDetails_orders, NS.OrderDetails_line_no]
    for node in (key, done.value(key, RDF.rest)):
        assert done.value(node, RDFS.label) and done.value(node, RDFS.comment) and done.value(node, RDFS.isDefinedBy) == URIRef(str(NS))


def test_blank_nodes_in_an_edit_are_pointed_out(shop) -> None:  # noqa: F811
    text = server.api_ontology({})["owl"]["turtle"] + "\n:Orders rdfs:seeAlso [ rdfs:label \"x\" ] .\n"
    assert any("1 blank node," in w for w in server.api_edit({"doc": "ontology", "text": text})["edits"]["ontology"]["warnings"])

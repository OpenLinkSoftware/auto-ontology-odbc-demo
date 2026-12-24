"""Finishes a generated ontology, so that every term it mints is described and says where it comes from.

Each class and property gets a readable label, a description, rdfs:isDefinedBy, and the SKOS forms of the first
two; each property a domain and a range; each link what can be said of it for certain. The ontology is an
entity of its own at the namespace IRI, apart from the document that holds it. Nothing here talks to a server.
"""

from __future__ import annotations

import re
from typing import Any

from rdflib import OWL, RDF, RDFS, Graph, URIRef

import r2rml

PREFIXES = {"skos": "http://www.w3.org/2004/02/skos/core#", "schema": "http://schema.org/"}
# What the generators say when they have nothing to say.
_EMPTY = re.compile(r"^(\{|Business entity represented by|The \w+ described in rows of )")


def words(name: str) -> str:
    """CustomersContact and ship_via as people write them."""
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", name)).replace("_", " ")
    return " ".join(w if w.isupper() and len(w) > 1 else w.lower() for w in text.split())


def _title(name: str) -> str:
    text = words(name)
    return text[:1].upper() + text[1:]


def _lit(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"@en'


def _plain(table: str) -> str:
    return table.replace('"', "")


def _descriptions(maps: list[r2rml.ClassMap]) -> dict[str, tuple[str, str]]:
    """A label and a description for each term of the mapping, from what it stands for."""
    out = {}
    for m in maps:
        thing, table = words(m.term), _plain(m.table)
        out[m.term] = (_title(m.term), f"What a row of {table} describes in its {words(m.present)} and the columns beside it." if m.present else f"What a row of {table} describes.")
        for prop, column, _ in m.values:
            name = words(prop.removeprefix(m.term + "_"))
            out[prop] = (name, f"The {name} of {thing}, from the column {column} of {table}.")
        for prop, target, pairs in m.links:
            name, by = words(prop.removeprefix(m.term + "_")), " and ".join(dict.fromkeys(child for child, _ in pairs))
            how = f"found in the same row of {table}" if any(x.term == target and x.present for x in maps) else f"found by the foreign key {by} of {table}"
            out[prop] = (name, f"Links {thing} to {words(target)}, {how}.")
    return out


def complete(turtle: str, base: str, source: str, maps: list[r2rml.ClassMap]) -> str:
    """*turtle*, as the generators write it with one block for each term, with every term finished."""
    said = _descriptions(maps)
    graph = Graph().parse(data=turtle, format="turtle")
    ns, blocks = base + "ontology#", []
    for block in turtle.split("\n\n"):
        head = re.match(r"\s*:(\S+) a ([^;.]*?)( ;| \.)", block)
        if re.match(rf"\s*<{re.escape(base)}ontology> a owl:Ontology", block) or not (head or block.strip()):
            continue
        if not head or not re.search(r"owl:(Class|\w*Property)", head[2]):
            blocks.append(block)
            continue
        name, term = head[1], URIRef(ns + head[1])
        old = {p: str(graph.value(term, p) or "") for p in (RDFS.label, RDFS.comment)}
        label, comment = said.get(name, (words(old[RDFS.label] or name), old[RDFS.comment] or f"{_title(name)}."))
        if old[RDFS.comment] and not _EMPTY.match(old[RDFS.comment]):
            comment = old[RDFS.comment]
        kinds = head[2]
        domain, reach = graph.value(term, RDFS.domain), graph.value(term, RDFS.range)
        # A link between things of two kinds never leads back, nor to itself. Of one to its own kind nothing is certain.
        if (term, RDF.type, OWL.ObjectProperty) in graph and domain is not None and reach is not None and domain != reach:
            kinds += "".join(f", owl:{k}Property" for k in ("Asymmetric", "Irreflexive") if f"owl:{k}Property" not in kinds)
        body = block.replace(f":{name} a {head[2]}", f":{name} a {kinds}", 1).rstrip()
        body = re.sub(r'\s*;\s*rdfs:(label|comment) "(?:\\.|[^"\\])*"(@\w+)?', "", body).rstrip().removesuffix(".").rstrip()
        extra = [f"rdfs:label {_lit(label)}", f"rdfs:comment {_lit(comment)}", f"skos:prefLabel {_lit(label)}", f"skos:definition {_lit(comment)}", f"rdfs:isDefinedBy <{ns}>"]
        blocks.append(body + " ;\n    " + " ;\n    ".join(extra) + " .")
    names = ", ".join(_title(m.term) for m in maps[:8]) + (f" and {len(maps) - 8} more" if len(maps) > 8 else "")
    about = f"Describes what the rows of {source} are and how they are linked: {names}."
    head = (f'<{base}ontology> a schema:CreativeWork ;\n    schema:name {_lit(f"{source} Ontology Document")} ;\n'
            f'    schema:description {_lit(f"The document that holds the ontology of {source}, generated from its tables, keys and foreign keys by a translation in this demo.")} ;\n'
            f"    schema:about <{ns}> ; schema:hasPart <{ns}> .\n\n"
            f'<{ns}> a owl:Ontology ;\n    rdfs:label {_lit(f"{source} Ontology")} ;\n    rdfs:comment {_lit(about)} ;\n'
            f'    schema:name {_lit(f"{source} Ontology")} ;\n    schema:description {_lit(about)} .')
    prefixes = "".join(f"@prefix {p}: <{iri}> .\n" for p, iri in PREFIXES.items() if f"@prefix {p}:" not in turtle)
    first = blocks[0] if blocks and blocks[0].lstrip().startswith("@prefix") else ""
    return prefixes + "\n\n".join([*([first] if first else []), head, *blocks[1 if first else 0 :]]).rstrip() + "\n"


def unfinished(turtle: str, base: str) -> dict[str, list[str]]:
    """The ontology's own terms that lack something, with what: for one edited by hand, and to check the above."""
    graph, ns, out = Graph().parse(data=turtle, format="turtle"), base + "ontology#", {}
    ontologies = set(graph.subjects(RDF.type, OWL.Ontology))
    for kind in (OWL.Class, OWL.DatatypeProperty, OWL.ObjectProperty):
        for term in graph.subjects(RDF.type, kind):
            if not str(term).startswith(ns):
                continue
            wanted: dict[str, Any] = {"a label": RDFS.label, "a description": RDFS.comment}
            if kind != OWL.Class:
                wanted |= {"a domain": RDFS.domain, "a range": RDFS.range}
            lacks = [what for what, p in wanted.items() if (term, p, None) not in graph]
            if graph.value(term, RDFS.isDefinedBy) not in ontologies:
                lacks.append("rdfs:isDefinedBy to the ontology")
            if lacks:
                out[str(term).removeprefix(ns)] = lacks
    return out

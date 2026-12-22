"""RDF Views on a Linked Data server: prepare, review, deploy, verify and roll back.

The pipeline is the one the `linked-data-skills` skill defines, driven over ODBC with the
connector instead of an agent tool layer:

    generate TBox + RDF View (ABox) + rewrite rules      (no writes)
      -> modeling review, supplementary SKOS annotations, concept-ontology alignment
      -> user approval
      -> load TBox, annotations, alignment; run the ABox script; run the rewrite rules
      -> audit, sample entities, dereference check

How it talks to the server (all of it measured against a Virtuoso 8.3, none of it assumed):

* The ``OAI.DBA.*`` procedures are wrappers that refuse a session with no ``SPARQLUserId``
  (the HTTP layer sets it after authenticating). Over ODBC the session *is* authenticated by
  the SQL login, so the identity is set to that same user: nothing is impersonated.
* A bound parameter reaches the server as NVARCHAR; the procedures want a narrow string, so
  every parameter goes through ``charset_recode(?, '_WIDE_', 'UTF-8')``.
* A string result is described to ODBC as VARCHAR(2047) and truncated there, and a long
  parameter arrives as a BLOB handle. So long text is read as base64 chunks and sent in
  chunks assembled in a connection variable.
* ``OAI.DBA.EXECUTE_SQL_SCRIPT`` splits statements itself. Splitting on ``;`` + newline is
  wrong: a quad-map body contains both.

Nothing here talks to a server on import, and every function that does takes a ``Remote``,
so the deploy and rollback logic can be tested against a recording fake.
"""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

import yaml
from rdflib import OWL, RDF, RDFS, XSD, Graph, Literal, Namespace, URIRef

SKOS = Namespace("http://www.w3.org/2004/02/skos/core#")

SEGMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")  # the server's own check for iri_path_segment
NAME_PART = re.compile(r"^[A-Za-z0-9_$ .\-]{1,120}$")  # one part of a qualified name: no quotes or separators
GRAPH_IRI = re.compile(r"^https?://[A-Za-z0-9._~:/?#%+=&@!$*,;()\-]+$")
USER_NAME = re.compile(r"^[A-Za-z0-9_.@\-]{1,64}$")
MACRO = "^{URIQADefaultHost}^"  # a Virtuoso server-side macro: left exactly as generated

READ_CHUNK = 1200  # bytes per base64 chunk: 1,200 -> ~1,640 characters with line breaks, under 2,047
SEND_CHUNK = 1500  # characters per parameter chunk

CLASS_NAME = re.compile(r"^[A-Z][A-Za-z0-9]*$")
PROPERTY_NAME = re.compile(r"^[a-z][A-Za-z0-9]*$")
NAMED_THING_COLUMN = re.compile(
    r"(type|status|kind|category|code|region|country|city|department|channel|currency|unit|period|"
    r"source|system|team|owner|class|level|state|province|title|group)s?$",
    re.I,
)

VALUE_CONCEPTS = {
    "String": XSD.string, "Integer": XSD.integer, "Decimal": XSD.decimal, "Float": XSD.double,
    "Boolean": XSD.boolean, "Date": XSD.date, "DateTime": XSD.dateTime,
}


class RdfViewError(Exception):
    """A problem the page should show to the user as is."""


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------


def words(text: str) -> list[str]:
    return re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", re.sub(r"[_\-\s.]+", " ", text))


def upper_camel(text: str) -> str:
    return "".join(w[:1].upper() + w[1:].lower() for w in words(text)) or "Term"


def lower_camel(text: str) -> str:
    parts = words(text)
    if not parts:
        return "term"
    return parts[0].lower() + "".join(w[:1].upper() + w[1:].lower() for w in parts[1:])


def humanize(text: str) -> str:
    return " ".join(w.lower() for w in words(text)) or text


def normalized(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def local_name(iri: Any, namespace: str) -> str:
    text = str(iri)
    return text[len(namespace):] if text.startswith(namespace) else text


# ---------------------------------------------------------------------------
# Talking to the server
# ---------------------------------------------------------------------------


class Remote:
    """One authenticated session to a Virtuoso server, wrapping an ODBC connector."""

    def __init__(self, db: Any, user: str) -> None:
        if not USER_NAME.match(user or ""):
            raise RdfViewError("A user name is needed to act as on the server.")
        self.db, self.user = db, user
        # The session is already authenticated by the SQL login; this tells the OPAL wrappers who.
        self.db.execute("SELECT connection_set('SPARQLUserId', charset_recode(?, '_WIDE_', 'UTF-8'))", [user])

    def scalar(self, sql: str, params: list[Any] | None = None) -> Any:
        return self.db.execute(sql, params).iloc[0, 0]

    def stash(self, var: str, expression: str) -> None:
        """Evaluate *expression* once on the server and keep the result in a connection variable."""
        self.db.execute(f"SELECT connection_set('{var}', {expression})")

    def fetch_var(self, var: str) -> str:
        total = int(self.scalar(f"SELECT length(connection_get('{var}'))") or 0)
        parts = []
        for start in range(0, total, READ_CHUNK):
            raw = self.scalar(f"SELECT encode_base64(subseq(connection_get('{var}'), {start}, {min(start + READ_CHUNK, total)}))")
            parts.append(base64.b64decode(re.sub(r"\s+", "", str(raw))))
        data = b"".join(parts)
        if len(data) != total:
            raise RdfViewError(f"Read {len(data)} of {total} bytes of {var}.")
        return data.decode("utf-8")

    def put_var(self, var: str, text: str) -> None:
        self.db.execute(f"SELECT connection_set('{var}', '')")
        for i in range(0, len(text), SEND_CHUNK):
            self.db.execute(
                f"SELECT connection_set('{var}', concat(connection_get('{var}'), charset_recode(?, '_WIDE_', 'UTF-8')))",
                [text[i:i + SEND_CHUNK]],
            )

    def generate(self, var: str, expression: str) -> str:
        self.stash(var, expression)
        return self.fetch_var(var)

    def run_script(self, script: str) -> list[dict[str, Any]]:
        """Run a script through the server's own statement splitter; one result per statement."""
        self.put_var("odbcdemo_script", script)
        self.stash("odbcdemo_result", "OAI.DBA.EXECUTE_SQL_SCRIPT(connection_get('odbcdemo_script'))")
        results = json.loads(self.fetch_var("odbcdemo_result"))
        return [{"state": r.get("state"), "message": r.get("message")} for r in results]

    def load_turtle(self, turtle: str, graph: str) -> list[dict[str, Any]]:
        if not GRAPH_IRI.match(graph):
            raise RdfViewError(f"Not a usable graph IRI: {graph!r}")
        self.put_var("odbcdemo_ttl", turtle)
        return self.run_script(f"DB.DBA.TTLP(connection_get('odbcdemo_ttl'), '', '{graph}', 0);")


def table_vector(tables: list[str]) -> str:
    """A SQL ``vector('Qualifier.schema.table', ...)`` literal from validated three-part names."""
    out = []
    for name in tables:
        parts = name.split(".")
        if len(parts) != 3 or not all(NAME_PART.match(p) for p in parts):
            raise RdfViewError(f"Not a qualifier.schema.table name: {name!r}")
        out.append("'" + name + "'")
    if not out:
        raise RdfViewError("Choose at least one table.")
    return "vector(" + ", ".join(out) + ")"


def resolve_host(remote: Remote) -> dict[str, str]:
    """The server's own name for itself, which every IRI is built on (skill, step 2a)."""
    host = str(remote.scalar("SELECT cfg_item_value(virtuoso_ini_path(), 'URIQA', 'DefaultHost')") or "").strip()
    ssl = str(remote.scalar("SELECT cfg_item_value(virtuoso_ini_path(), 'HTTPServer', 'SSLPort')") or "").strip()
    if not host:
        raise RdfViewError("The server has no URIQA DefaultHost, so no IRI can be built for it.")
    if "://" in host:
        protocol, host = host.split("://", 1)
    else:
        protocol = "https" if ssl else "http"
    return {"protocol": protocol, "host": host.rstrip("/")}


def expand_macro(text: str, protocol: str, host: str) -> str:
    """What the server will mint: it substitutes the host for the macro and leaves the scheme as generated.

    (``protocol`` is the server's own scheme, used for describe links; it is not applied to generated IRIs.)
    """
    return text.replace(MACRO, host)


# ---------------------------------------------------------------------------
# Reading what the generators produced
# ---------------------------------------------------------------------------


def tbox_namespace(tbox: str, segment: str) -> str:
    match = re.search(rf"@prefix\s+{re.escape(segment)}:\s*<([^>]+)>", tbox)
    if not match:
        match = re.search(r"@prefix\s+\w+:\s*<([^>]*/schemas/[^>]+)>", tbox)
    if not match:
        raise RdfViewError("The generated ontology declares no namespace for this path segment.")
    return match.group(1)


def abox_graph_iri(abox: str, protocol: str, host: str) -> str:
    match = re.search(r'graph iri\s*\(\s*"([^"]+)"', abox)
    if not match:
        raise RdfViewError("The generated view script names no graph.")
    return expand_macro(match.group(1), protocol, host)


def describe_abox(abox: str, protocol: str, host: str) -> dict[str, Any]:
    """What the ABox script will do, read from its text (it is not parsed as SQL)."""
    iri_classes = [
        {"name": n, "template": expand_macro(t, protocol, host)}
        for n, t in re.findall(r'create iri class\s+(\S+)\s+"([^"]+)"', abox)
    ]
    quad_maps = [{"name": n, "graph": expand_macro(g, protocol, host)} for n, g in re.findall(r'create\s+(\S+)\s+as graph iri\s*\(\s*"([^"]+)"', abox)]
    views = [f"{a.strip(chr(34))}.{b}.{c}" for a, b, c in re.findall(r'create view\s+("[^"]+")\."([^"]+)"\."([^"]+)"', abox, re.I)]
    dropped = [f"{a.strip(chr(34))}.{b}.{c}" for a, b, c in re.findall(r'drop view\s+("[^"]+")\."([^"]+)"\."([^"]+)"', abox, re.I)]
    grants = re.findall(r'grant\s+(\w+)\s+on\s+("[^"]+"\."[^"]+"\."[^"]+")\s+to\s+(\w+)', abox, re.I)
    tables = sorted(set(re.findall(r'from\s+"([^"]+)"\."([^"]+)"\."([^"]+)"\s+as\s+\w+', abox, re.I)))
    return {
        "iriClasses": iri_classes,
        "quadMaps": quad_maps,
        "createdViews": views,
        "droppedViews": dropped,
        "grants": [{"privilege": p, "on": o.replace('"', ""), "to": t} for p, o, t in grants],
        "mappedTables": [".".join(t) for t in tables],
    }


def fix_rules(rules: str, segment: str) -> str:
    """Two faults found when the generated rules were applied to demo.openlinksw.com (2026-12-12).

    * Rules that rewrite to ``/sparql?query=`` lose the query: the server answers ``/sparql`` with a 301 to
      ``/sparql/`` that drops the query string, so Turtle requests got a 406. ``/sparql/?query=`` works.
    * The ontology rule describes from ``.../schemas/<segment>#``, but the ontology is loaded into the graph
      named by the namespace, ``.../schemas/<segment>/``, so ontology terms described as empty.
    """
    rules = rules.replace("'/sparql?query=", "'/sparql/?query=")
    return rules.replace(f"/schemas/{segment}%%23%%3E", f"/schemas/{segment}/%%3E")


def check_scripts(scripts: dict[str, str]) -> list[str]:
    """Skill step 4a: no unresolved placeholders, no empty arguments. ^{URIQADefaultHost}^ is not one."""
    problems = []
    placeholder = re.compile(r"\{(?:host|protocol|base-iri|iri_path_segment|qualifier|schema|table|graph)\}")
    for name, text in scripts.items():
        stripped = text.replace(MACRO, "")
        for m in placeholder.finditer(stripped):
            problems.append(f"{name}: unresolved placeholder {m.group(0)}")
        for m in re.finditer(r",\s*,", stripped):
            problems.append(f"{name}: empty argument near {stripped[max(0, m.start() - 30):m.end() + 10]!r}")
        if not text.strip():
            problems.append(f"{name}: empty script")
    return problems


def generated_terms(tbox: str, namespace: str) -> dict[str, Any]:
    g = Graph()
    g.parse(data=tbox, format="turtle")
    classes = sorted(str(s) for s in g.subjects(RDF.type, RDFS.Class) if str(s).startswith(namespace))
    datatype = sorted(str(s) for s in g.subjects(RDF.type, OWL.DatatypeProperty) if str(s).startswith(namespace))
    objects = sorted(str(s) for s in g.subjects(RDF.type, OWL.ObjectProperty) if str(s).startswith(namespace))
    return {"graph": g, "classes": classes, "datatype": datatype, "object": objects}


def review_tbox(tbox: str, namespace: str) -> dict[str, Any]:
    """Skill step 3d: naming, SKOS labels, and columns whose values may name a thing."""
    terms = generated_terms(tbox, namespace)
    g: Graph = terms["graph"]
    naming = []
    for iri in terms["classes"]:
        name = local_name(iri, namespace)
        if not CLASS_NAME.match(name):
            naming.append({"term": iri, "kind": "class", "name": name, "suggested": upper_camel(name)})
    for kind, key in (("datatype property", "datatype"), ("object property", "object")):
        for iri in terms[key]:
            name = local_name(iri, namespace)
            if not PROPERTY_NAME.match(name):
                naming.append({"term": iri, "kind": kind, "name": name, "suggested": lower_camel(name)})
    named_things = []
    for iri in terms["datatype"]:
        name = local_name(iri, namespace)
        ranges = {str(o) for o in g.objects(URIRef(iri), RDFS.range)}
        if NAMED_THING_COLUMN.search(name) and str(XSD.string) in ranges:
            domains = sorted(local_name(o, namespace) for o in g.objects(URIRef(iri), RDFS.domain))
            named_things.append({"term": iri, "name": name, "domains": domains})
    every = terms["classes"] + terms["datatype"] + terms["object"]
    without_skos = [t for t in every if not (URIRef(t), SKOS.prefLabel, None) in g or not (URIRef(t), SKOS.definition, None) in g]
    return {
        "counts": {"classes": len(terms["classes"]), "datatypeProperties": len(terms["datatype"]), "objectProperties": len(terms["object"])},
        "naming": naming,
        "namedThingCandidates": named_things,
        "termsWithoutSkosLabels": len(without_skos),
        "hasOntologyEntity": (URIRef(namespace), RDF.type, OWL.Ontology) in g,
    }


def _lit(text: str) -> str:
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def annotations_turtle(tbox: str, namespace: str) -> tuple[str, int]:
    """Supplementary rdfs:comment, skos:prefLabel and skos:definition for every generated term lacking them."""
    terms = generated_terms(tbox, namespace)
    g: Graph = terms["graph"]
    lines = [f"@prefix : <{namespace}> .", "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .",
             "@prefix skos: <http://www.w3.org/2004/02/skos/core#> .", ""]
    count = 0
    for kind, key in (("class", "classes"), ("datatype property", "datatype"), ("object property", "object")):
        for iri in terms[key]:
            ref = URIRef(iri)
            name = local_name(iri, namespace)
            label = next((str(o) for o in g.objects(ref, RDFS.label)), humanize(name))
            pref = humanize(name) if kind == "class" else label if not label.startswith("Relation to") else humanize(name)
            if kind == "class":
                text = f"A row of the relational table {label}, one entity per row."
            elif kind == "object property":
                text = f"{label}: a link between entities that a foreign key relates."
            else:
                domains = ", ".join(sorted(local_name(o, namespace) for o in g.objects(ref, RDFS.domain))) or "its table"
                text = f"The {humanize(name)} column of {domains}."
            missing = []
            if (ref, RDFS.comment, None) not in g:
                missing.append(f"rdfs:comment {_lit(text)}@en")
            if (ref, SKOS.prefLabel, None) not in g:
                missing.append(f"skos:prefLabel {_lit(pref)}@en")
            if (ref, SKOS.definition, None) not in g:
                missing.append(f"skos:definition {_lit(text)}@en")
            if missing:
                lines.append(f"<{iri}> " + " ;\n    ".join(missing) + " .")
                count += 1
    return "\n".join(lines) + "\n", count


# ---------------------------------------------------------------------------
# The concept ontology (from Auto-Ontology's Ossie ontology) and its alignment
# ---------------------------------------------------------------------------


def concept_ontology(ossie_ontology_yaml: str, concept_ns: str, label: str, tbox: str, tbox_ns: str) -> dict[str, Any]:
    """Turtle for the concept ontology with conforming names and annotations, aligned to the generated terms.

    Concepts become UpperCamelCase classes, relationships lowerCamelCase properties (concept + relationship,
    since the Ossie relationship names repeat across concepts). A concept aligns to a generated class by
    owl:equivalentClass when they stand for the same table; a value property aligns by rdfs:subPropertyOf to
    the generated column property of that table; a link aligns by owl:equivalentProperty when exactly one
    generated object property runs between the same two classes.
    """
    doc = yaml.safe_load(ossie_ontology_yaml)
    components = doc.get("ontology") or []
    terms = generated_terms(tbox, tbox_ns)
    g: Graph = terms["graph"]
    gen_class = {normalized(local_name(c, tbox_ns)): c for c in terms["classes"]}
    out = [
        f"@prefix : <{concept_ns}> .", "@prefix owl: <http://www.w3.org/2002/07/owl#> .",
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .", "@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .",
        "@prefix skos: <http://www.w3.org/2004/02/skos/core#> .", "",
        f"<{concept_ns}> a owl:Ontology ;", f"    rdfs:label {_lit('Business concepts of ' + label)}@en ;",
        f"    skos:prefLabel {_lit('Business concepts of ' + label)}@en ;",
        '    rdfs:comment "Concepts from the Auto-Ontology semantic model, aligned to the terms of the generated RDF View ontology."@en ;',
        '    skos:definition "Concepts from the Auto-Ontology semantic model, aligned to the terms of the generated RDF View ontology."@en .',
        "",
    ]
    rows: list[dict[str, Any]] = []
    unaligned: list[str] = []
    concept_iri = {c["concept"]: f"{concept_ns}{upper_camel(c['concept'])}" for c in components}
    aligned_class: dict[str, str] = {}
    for comp in components:
        cname = comp["concept"]
        iri = concept_iri[cname]
        pref = humanize(cname)
        text = comp.get("description") or f"The business concept {pref}."
        target = gen_class.get(normalized(cname))
        lines = [f"<{iri}> a owl:Class ;", f"    rdfs:isDefinedBy <{concept_ns}> ;", f"    rdfs:label {_lit(pref)}@en ;",
                 f"    skos:prefLabel {_lit(pref)}@en ;", f"    rdfs:comment {_lit(text)}@en ;", f"    skos:definition {_lit(text)}@en"]
        if target:
            lines[-1] += f" ;\n    owl:equivalentClass <{target}>"
            aligned_class[cname] = target
        else:
            unaligned.append(f"class {cname}")
        keys = [f"<{concept_ns}{lower_camel(cname)}{upper_camel(k)}>" for k in comp.get("identify_by") or []]
        if keys:
            lines[-1] += f" ;\n    owl:hasKey ( {' '.join(keys)} )"
        out.append("\n".join(lines) + " .\n")
        rows.append({"iri": iri, "kind": "class", "label": pref, "alignedTo": target, "naming": "ok"})
    for comp in components:
        cname = comp["concept"]
        domain = concept_iri[cname]
        for rel in comp.get("relationships") or []:
            role = (rel.get("roles") or [{}])[0].get("concept", "")
            iri = f"{concept_ns}{lower_camel(cname)}{upper_camel(rel['name'])}"
            pref = humanize(f"{cname} {rel['name']}")
            text = (rel.get("verbalizes") or [f"{cname} has {rel['name']}"])[0].replace("{", "").replace("}", "")
            multiplicity = rel.get("multiplicity", "ManyToOne")
            kinds, extra = [], ""
            if role in VALUE_CONCEPTS:
                kinds = ["owl:DatatypeProperty"]
                rng = f"xsd:{str(VALUE_CONCEPTS[role]).rsplit('#', 1)[-1]}"
                sub = None
                if cname in aligned_class:
                    for p in terms["datatype"]:
                        if normalized(local_name(p, tbox_ns)) == normalized(rel["name"]) and URIRef(aligned_class[cname]) in set(g.objects(URIRef(p), RDFS.domain)):
                            sub = p
                            break
                if sub:
                    extra = f" ;\n    rdfs:subPropertyOf <{sub}>"
                else:
                    unaligned.append(f"property {cname}.{rel['name']}")
            else:
                kinds = ["owl:ObjectProperty"] + (["owl:InverseFunctionalProperty"] if multiplicity == "OneToOne" else [])
                rng = f"<{concept_iri.get(role, concept_ns + upper_camel(role))}>"
                sub = None
                if cname in aligned_class and role in aligned_class:
                    candidates = [p for p in terms["object"]
                                  if URIRef(aligned_class[cname]) in set(g.objects(URIRef(p), RDFS.domain))
                                  and URIRef(aligned_class[role]) in set(g.objects(URIRef(p), RDFS.range))]
                    sub = candidates[0] if len(candidates) == 1 else None
                if sub:
                    extra = f" ;\n    owl:equivalentProperty <{sub}>"
                else:
                    unaligned.append(f"link {cname}.{rel['name']}")
            if multiplicity in ("ManyToOne", "OneToOne"):
                kinds.append("owl:FunctionalProperty")
            out.append(
                f"<{iri}> a {', '.join(kinds)} ;\n    rdfs:isDefinedBy <{concept_ns}> ;\n    rdfs:domain <{domain}> ; rdfs:range {rng} ;\n"
                f"    rdfs:label {_lit(pref)}@en ;\n    skos:prefLabel {_lit(pref)}@en ;\n"
                f"    rdfs:comment {_lit(text)}@en ;\n    skos:definition {_lit(text)}@en{extra} .\n"
            )
            rows.append({"iri": iri, "kind": "datatype property" if role in VALUE_CONCEPTS else "object property", "label": pref,
                         "alignedTo": sub, "naming": "ok"})
    turtle = "\n".join(out)
    check = Graph()
    check.parse(data=turtle, format="turtle")  # a parse error here is a bug in this module, not in the data
    return {
        "turtle": turtle,
        "terms": rows,
        "aligned": sum(1 for r in rows if r["alignedTo"]),
        "unaligned": unaligned,
        "triples": len(check),
    }


# ---------------------------------------------------------------------------
# Prepare: generation only, nothing is written
# ---------------------------------------------------------------------------


@dataclass
class Plan:
    id: str
    segment: str
    tables: list[str]
    protocol: str
    host: str
    tbox: str
    abox: str
    rules: str
    tbox_ns: str
    abox_graph: str
    annotations: str
    concepts_ttl: str
    drop_script: str
    review: dict[str, Any]
    effects: dict[str, Any]
    collisions: list[str]
    problems: list[str]
    concepts: dict[str, Any] = field(default_factory=dict)

    @property
    def concept_ns(self) -> str:
        return f"{self.tbox_ns}concepts/"


def find_collisions(remote: Remote, segment: str, tbox_ns: str, abox_graph: str, protocol: str, host: str) -> list[str]:
    """Skill step 2b: existing quad maps, graphs, rewrite rules and virtual hosts under this segment."""
    found: list[str] = []
    maps = remote.db.execute(
        'SPARQL DEFINE input:storage "" SELECT ?qm FROM <http://www.openlinksw.com/schemas/virtrdf#> '
        "WHERE { [] virtrdf:qsUserMaps ?maps . ?maps ?p ?qm . ?qm a virtrdf:QuadMap . }"
    )
    prefixes = (tbox_ns, f"{protocol}://{host}/schemas/{segment}")
    for qm in maps.iloc[:, 0]:
        if any(str(qm).startswith(p) for p in prefixes):
            found.append(f"quad map already exists: {qm}")
    for label, graph in (("ontology graph", tbox_ns), ("view graph", abox_graph)):
        if GRAPH_IRI.match(graph) and len(remote.db.execute(f"SPARQL SELECT ?s FROM <{graph}> WHERE {{ ?s ?p ?o }} LIMIT 1")):
            found.append(f"{label} already holds triples: {graph}")
    if int(remote.scalar("SELECT COUNT(*) FROM DB.DBA.URL_REWRITE_RULE_LIST WHERE URRL_LIST = ?", [f"{segment}_rule_list1"])):
        found.append(f"rewrite rule list already exists: {segment}_rule_list1")
    for path in (f"/{segment}", f"/schemas/{segment}"):
        if int(remote.scalar("SELECT COUNT(*) FROM DB.DBA.HTTP_PATH WHERE HP_LPATH = ?", [path])):
            found.append(f"virtual directory already defined: {path} (the rules script replaces it)")
    return found


def prepare(remote: Remote, *, plan_id: str, segment: str, tables: list[str], ossie_ontology_yaml: str | None, label: str) -> Plan:
    if not SEGMENT.match(segment or ""):
        raise RdfViewError("The IRI path segment must be a single identifier: letters, digits and underscores, not starting with a digit.")
    vector = table_vector(tables)
    where = resolve_host(remote)
    protocol, host = where["protocol"], where["host"]
    tbox = remote.generate("odbcdemo_tbox", f"OAI.DBA.RDFVIEW_ONTOLOGY_FROM_TABLES('{segment}', {vector}, 1)")
    abox = remote.generate("odbcdemo_abox", f"OAI.DBA.RDFVIEW_FROM_TABLES('{segment}', {vector}, 1)")
    rules = remote.generate("odbcdemo_rules", f"OAI.DBA.RDFVIEW_GENERATE_DATA_RULES('{segment}', 1)")
    tbox_ns = tbox_namespace(tbox, segment)
    rules = fix_rules(rules, segment)
    abox_graph = abox_graph_iri(abox, protocol, host)
    review = review_tbox(tbox, tbox_ns)
    annotations, annotated = annotations_turtle(tbox, tbox_ns)
    review["annotatedTerms"] = annotated
    concepts = concept_ontology(ossie_ontology_yaml, f"{tbox_ns}concepts/", label, tbox, tbox_ns) if ossie_ontology_yaml else {}
    drop_script = ""
    try:
        drop_script = remote.generate("odbcdemo_drop", f"OAI.DBA.RDFVIEW_DROP_SCRIPT('{abox_graph}')") if GRAPH_IRI.match(abox_graph) else ""
    except Exception:  # noqa: BLE001 - a preview of the rollback is a convenience
        pass
    return Plan(
        id=plan_id, segment=segment, tables=tables, protocol=protocol, host=host, tbox=tbox, abox=abox, rules=rules,
        tbox_ns=tbox_ns, abox_graph=abox_graph, annotations=annotations, concepts_ttl=concepts.get("turtle", ""),
        drop_script=drop_script, review=review, effects=describe_abox(abox, protocol, host),
        collisions=find_collisions(remote, segment, tbox_ns, abox_graph, protocol, host),
        problems=check_scripts({"ontology": tbox, "view script": abox, "rewrite rules": rules}), concepts=concepts,
    )


def iri_patterns(plan: Plan) -> list[dict[str, str]]:
    """Skill step 2c: the table the user confirms, with the generator's own IRIs filled in."""
    base = f"{plan.protocol}://{plan.host}"
    minted = expand_macro("http://" + MACRO, plan.protocol, plan.host)  # scheme as the generator wrote it
    entity = plan.effects["iriClasses"][0]["template"] if plan.effects["iriClasses"] else f"{minted}/{plan.segment}/<table>/<key>#this"
    return [
        {"artifact": "Server (describe links use this scheme)", "iri": base},
        {"artifact": "Knowledge graph (views)", "iri": plan.abox_graph},
        {"artifact": "Ontology namespace and graph", "iri": plan.tbox_ns},
        {"artifact": "Concept ontology namespace", "iri": plan.concept_ns},
        {"artifact": "Entity IRI template (first table)", "iri": entity},
        {"artifact": "Rewrite path: knowledge graph", "iri": f"{minted}/{plan.segment}"},
        {"artifact": "Rewrite path: ontology", "iri": f"{minted}/schemas/{plan.segment}"},
    ]


# ---------------------------------------------------------------------------
# Deploy, verify, roll back
# ---------------------------------------------------------------------------


def _failures(results: list[dict[str, Any]]) -> list[str]:
    return [f"statement {i + 1}: {r['state']} {r['message']}" for i, r in enumerate(results) if r.get("state") not in ("00000", None)]


def sample_entities(remote: Remote, plan: Plan) -> list[dict[str, Any]]:
    """Skill step 5: one entity per type, straight from a live query (nothing constructed)."""
    for graph in (plan.abox_graph, plan.abox_graph.rstrip("#")):  # the skill strips the '#'; try both
        if not GRAPH_IRI.match(graph):
            continue
        for limit in ("", " LIMIT 100"):
            query = (
                "SPARQL SELECT ?type (SAMPLE(?entity) AS ?sampleEntity) (COUNT(?entity) AS ?entityCount) "
                f"FROM <{graph}> WHERE {{ ?entity a ?type . FILTER (STRSTARTS(STR(?type), '{plan.tbox_ns}')) }}{limit} "
                "GROUP BY ?type ORDER BY DESC(?entityCount)"
            )
            try:
                frame = remote.db.execute(query)
            except Exception:  # noqa: BLE001 - SR324 transaction timeout: retry with LIMIT, as the skill says
                continue
            if len(frame):
                return [{"type": str(r[0]), "sample": str(r[1]), "count": int(r[2]), "graph": graph,
                         "describe": f"{plan.protocol}://{plan.host}/describe/?uri={r[1]}"} for r in frame.itertuples(index=False)]
    return []


def dereference(iri: str, *, fetch: Callable[[urllib.request.Request], Any] | None = None) -> dict[str, Any]:
    """Whether an IRI answers with RDF when asked for it, following redirects (a Linked Data compliance check)."""
    request = urllib.request.Request(iri, headers={"Accept": "text/turtle, application/rdf+xml;q=0.9", "User-Agent": "auto-ontology-odbc-demo"})
    try:
        response = (fetch or (lambda r: urllib.request.urlopen(r, timeout=20)))(request)
        body = response.read(200000)
        head = body[:5000]
        looks_like_rdf = b"@prefix" in head or b"<rdf:RDF" in head or b"<http" in head or b"<?xml" in head
        return {"iri": iri, "status": response.status, "finalUrl": response.geturl(), "contentType": response.headers.get("Content-Type", ""),
                "bytes": len(body), "ok": response.status == 200 and looks_like_rdf}
    except urllib.error.HTTPError as exc:
        return {"iri": iri, "status": exc.code, "ok": False, "error": str(exc.reason)}
    except Exception as exc:  # noqa: BLE001
        return {"iri": iri, "status": None, "ok": False, "error": str(exc)[:200]}


def deploy(remote: Remote, plan: Plan, *, check_http: Callable[[str], dict[str, Any]] = dereference) -> dict[str, Any]:
    """Skill step 4 and 5. Stops at the first failure and leaves the rollback to the user."""
    steps: list[dict[str, Any]] = []

    def run(name: str, action: Callable[[], Any]) -> bool:
        try:
            detail = action()
            steps.append({"name": name, "status": "ok", "detail": detail})
            return True
        except Exception as exc:  # noqa: BLE001
            steps.append({"name": name, "status": "failed", "detail": str(exc)[:600]})
            return False

    def scripted(results: list[dict[str, Any]], what: str) -> str:
        failed = _failures(results)
        if failed:
            raise RdfViewError("; ".join(failed[:4]))
        return f"{len(results)} statements ran in {what}"

    def check() -> str:
        if plan.problems:
            raise RdfViewError("; ".join(plan.problems[:4]))
        return "no unresolved placeholders or empty arguments"

    ok = run("Validate the generated scripts", check)
    ok = ok and run("Load the generated ontology", lambda: scripted(remote.load_turtle(plan.tbox, plan.tbox_ns), "the ontology graph"))
    ok = ok and run("Load the SKOS annotations", lambda: scripted(remote.load_turtle(plan.annotations, plan.tbox_ns), "the ontology graph"))
    if plan.concepts_ttl:
        ok = ok and run("Load the concept ontology and its alignment", lambda: scripted(remote.load_turtle(plan.concepts_ttl, plan.tbox_ns), "the ontology graph"))
    ok = ok and run("Run the RDF View script", lambda: scripted(remote.run_script(plan.abox), "the view script"))
    ok = ok and run("Apply the Linked Data rewrite rules", lambda: scripted(remote.run_script(plan.rules), "the rules script"))
    verification: dict[str, Any] = {}
    if ok:
        run("Audit the RDF metadata", lambda: remote.generate("odbcdemo_audit", "OAI.DBA.RDF_AUDIT_METADATA(1, 'json')")[:1500])
        samples: list[dict[str, Any]] = []

        def sampling() -> str:
            samples.extend(sample_entities(remote, plan))
            if not samples:
                raise RdfViewError("the query returned no entities")
            return f"{len(samples)} entity types found"

        run("Sample entities with a live query", sampling)
        verification["samples"] = samples
        targets = []
        if samples:
            targets = [samples[0]["sample"], samples[0]["type"]]
        concept = next((r["iri"] for r in plan.concepts.get("terms", []) if r["kind"] == "class"), None)
        if concept:
            targets.append(concept)
        verification["dereferenced"] = [check_http(t) for t in targets]
        steps.append({"name": "Dereference sample IRIs over HTTP", "status": "ok" if all(d.get("ok") for d in verification["dereferenced"]) else "gap",
                      "detail": f"{sum(1 for d in verification['dereferenced'] if d.get('ok'))} of {len(verification['dereferenced'])} answered with RDF"})
    return {"deployed": ok, "steps": steps, "verification": verification}


def rollback(remote: Remote, plan: Plan) -> dict[str, Any]:
    """Drop the views, clear the ontology graph, remove the two virtual directories.

    What it leaves, on purpose: the rewrite rule lists (harmless without their virtual directory) and the
    SQL views created in the source schema, which the drop script may or may not include.
    """
    steps: list[dict[str, Any]] = []

    def run(name: str, action: Callable[[], Any]) -> None:
        try:
            steps.append({"name": name, "status": "ok", "detail": action()})
        except Exception as exc:  # noqa: BLE001
            steps.append({"name": name, "status": "failed", "detail": str(exc)[:600]})

    def script(text: str) -> str:
        failed = _failures(remote.run_script(text))
        if failed:
            raise RdfViewError("; ".join(failed[:4]))
        return "done"

    if GRAPH_IRI.match(plan.abox_graph):
        run("Drop the quad maps and IRI classes", lambda: script(remote.generate("odbcdemo_drop", f"OAI.DBA.RDFVIEW_DROP_SCRIPT('{plan.abox_graph}')") or "SELECT 1;"))
    if GRAPH_IRI.match(plan.tbox_ns):
        run("Clear the ontology graph", lambda: script(f"SPARQL CLEAR GRAPH <{plan.tbox_ns}>;"))
    run("Remove the virtual directories", lambda: script(
        f"DB.DBA.VHOST_REMOVE (lpath=>'/{plan.segment}');\nDB.DBA.VHOST_REMOVE (lpath=>'/schemas/{plan.segment}');"))
    return {"steps": steps, "left": ["rewrite rule lists", "SQL views created in the source schema (check the drop script)"]}

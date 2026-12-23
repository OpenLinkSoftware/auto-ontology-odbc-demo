"""Other people's ontologies, read from their IRIs, for the demo's classes and properties to reuse.

The page names an ontology by IRI. It is fetched and parsed here, its classes and properties are listed, and
those whose names match one of the demo's own terms are suggested. Only what the user then applies is used.
"""

from __future__ import annotations

import difflib
import json
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import urldefrag, urlsplit

from rdflib import DCTERMS, OWL, RDF, RDFS, XSD, Graph, Literal, URIRef
from rdflib.namespace import DC, SKOS

import r2rml

MAX_BYTES = 20_000_000
TIMEOUT_S = 8  # for each address tried: a host may have one that never answers
# No JSON-LD: parsing it fetches whatever context the document names.
FORMATS = {
    "text/turtle": "turtle", "application/x-turtle": "turtle", "application/rdf+xml": "xml", "application/xml": "xml", "text/xml": "xml",
    "application/n-triples": "nt", "text/n3": "n3", "text/rdf+n3": "n3", "application/owl+xml": "xml",
}
ACCEPT = "text/turtle, application/rdf+xml;q=0.9, application/n-triples;q=0.8, text/n3;q=0.7"
# Namespaces that answer with a web page or JSON-LD, and where they publish Turtle.
DOCUMENTS = {
    "http://schema.org": "https://schema.org/version/latest/schemaorg-all-http.ttl",
    "https://schema.org": "https://schema.org/version/latest/schemaorg-all-https.ttl",
}
_BUILT_IN = tuple(str(ns) for ns in (RDF, RDFS, OWL, XSD))
_LANGUAGES = ("en", "", "en-us", "en-gb")


class OntologyError(Exception):
    """A problem the page should show as is."""


@dataclass(frozen=True)
class Term:
    iri: str
    kind: str  # "class", or of a property: "object", "datatype", "property" when the ontology does not say which
    label: str
    comment: str = ""
    above: tuple[str, ...] = ()  # the classes or properties it is directly a kind of


@dataclass(frozen=True)
class Link:
    """One cross-reference: how a term of the demo's ontology relates to a shared one."""

    own: str
    iri: str
    relation: str = "kind"


# relation: (for a class, for a property). "close" says something to a reader and nothing to a rule.
RELATIONS = {
    "kind": ("rdfs:subClassOf", "rdfs:subPropertyOf"),
    "same": ("owl:equivalentClass", "owl:equivalentProperty"),
    "inverse": (None, "owl:inverseOf"),
    "close": ("skos:closeMatch", "skos:closeMatch"),
}


@dataclass
class Ontology:
    iri: str
    title: str
    source: str  # where it was read from, after redirects
    terms: dict[str, Term] = field(default_factory=dict)
    prefix: str = ""

    def summary(self) -> dict[str, Any]:
        classes = sum(t.kind == "class" for t in self.terms.values())
        return {"iri": self.iri, "prefix": self.prefix, "title": self.title, "source": self.source, "classes": classes, "properties": len(self.terms) - classes}


# --- prefixes -----------------------------------------------------------------------------------------------


class Prefixes:
    """The names people use for namespaces, from prefix.cc: ``foaf`` for http://xmlns.com/foaf/0.1/, most used first.

    The whole list is fetched once and searched here, so what the user types is not sent anywhere. The site
    answers over plain http only.
    """

    SOURCE = "http://prefix.cc/popular/all.file.json"
    RETRY_S = 60  # after a failure, so that an unreachable site does not delay every look-up

    def __init__(self, read: Callable[[str], tuple[bytes, str, str]] | None = None) -> None:
        self._read, self._lock = read, threading.Lock()
        self._known: dict[str, str] = {}
        self._failed: tuple[float, str] | None = None

    def known(self) -> dict[str, str]:
        with self._lock:
            if self._known:
                return self._known
            if self._failed and time.monotonic() - self._failed[0] < self.RETRY_S:
                raise OntologyError(self._failed[1])
            try:
                listed = json.loads((self._read or fetch)(self.SOURCE)[0])
                self._known = {str(p).lower(): iri for p, iri in listed.items()
                               if isinstance(iri, str) and re.match(r"(?i)https?://[^/?#]+", iri) and not r2rml.BAD_IRI.search(iri)}
                if not self._known:
                    raise ValueError("it lists no prefixes")
            except (OntologyError, ValueError, AttributeError) as exc:
                self._failed = (time.monotonic(), f"Prefixes cannot be looked up now, as prefix.cc did not give its list ({exc}). Give the ontology's IRI instead.")
                raise OntologyError(self._failed[1]) from exc
            return self._known

    def of(self, iri: str) -> str:
        """The most used prefix of *iri*, if the list has been read and has one."""
        return next((p for p, known in self._known.items() if known.rstrip("/#") == iri.rstrip("/#")), "")

    def resolve(self, text: str) -> str:
        """The IRI that *text* means: itself if it is one, else that of a prefix, given as ``foaf``, ``foaf:`` or ``foaf:Person``."""
        text = text.strip()
        name = re.fullmatch(r"([A-Za-z][A-Za-z0-9_.-]*)(:(?!//).*)?", text)
        if not name:
            return text
        known, prefix = self.known(), name[1].lower()
        if prefix not in known:
            near = difflib.get_close_matches(prefix, known, 3, 0.75)
            raise OntologyError(f"prefix.cc has no prefix called {name[1]}." + (f" Near it: {', '.join(near)}." if near else "") + " You can also give the ontology's IRI.")
        return known[prefix]

    def search(self, text: str, limit: int = 12) -> list[dict[str, str]]:
        """Prefixes and IRIs that match *text*, the likeliest first."""
        text = text.strip().lower()
        if not text:
            return []
        bare = text.split(":", 1)[0] if "://" not in text else text
        def rank(prefix: str, iri: str) -> int | None:
            iri = iri.lower()
            if prefix == bare or iri.rstrip("/#") == text.rstrip("/#"):
                return 0
            if prefix.startswith(bare) or iri.startswith(text):
                return 1
            return 2 if text in iri or "://" in text and text.startswith(iri) else None
        found = [(r, n, p, iri) for n, (p, iri) in enumerate(self.known().items()) if (r := rank(p, iri)) is not None]
        return [{"prefix": p, "iri": iri} for _, _, p, iri in sorted(found)[:limit]]


# --- reading one ------------------------------------------------------------------------------------------


class _HttpOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        if urlsplit(newurl).scheme not in ("http", "https"):
            raise OntologyError(f"The address redirects to {newurl[:200]}, which is not a web address.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str) -> tuple[bytes, str, str]:
    """The document at *url*, its media type, and the address it came from in the end."""
    request = urllib.request.Request(url, headers={"Accept": ACCEPT, "User-Agent": "auto-ontology-odbc-demo"})
    try:
        with urllib.request.build_opener(_HttpOnly).open(request, timeout=TIMEOUT_S) as response:
            data = response.read(MAX_BYTES + 1)
            media, final = response.headers.get_content_type(), response.geturl()
    except urllib.error.HTTPError as exc:
        raise OntologyError(f"{url} answered {exc.code} {exc.reason}.") from exc
    except (OSError, ValueError) as exc:
        raise OntologyError(f"{url} could not be read: {getattr(exc, 'reason', exc)}") from exc
    if len(data) > MAX_BYTES:
        raise OntologyError(f"The document at {url} is larger than {MAX_BYTES // 1_000_000} MB.")
    return data, media, final


def _format(media: str, url: str) -> str | None:
    by_name = {".ttl": "turtle", ".rdf": "xml", ".owl": "xml", ".nt": "nt", ".n3": "n3"}
    return FORMATS.get(media) or next((f for end, f in by_name.items() if urlsplit(url).path.lower().endswith(end)), None)


def load(iri: str, read: Callable[[str], tuple[bytes, str, str]] = fetch) -> Ontology:
    """The ontology that *iri* identifies. Raises OntologyError."""
    iri = iri.strip()
    if r2rml.BAD_IRI.search(iri) or not re.match(r"(?i)https?://[^/?#]+", iri):
        raise OntologyError("Give the ontology's IRI as a web address, such as http://xmlns.com/foaf/0.1/.")
    document = urldefrag(iri).url
    data, media, source = read(DOCUMENTS.get(document.rstrip("/"), document))
    fmt = _format(media, source)
    if fmt is None:
        raise OntologyError(f"{source} answered with {media}, not RDF. Try the address of its Turtle or RDF/XML document.")
    graph = Graph()
    try:
        graph.parse(data=data, format=fmt, publicID=document)
    except Exception as exc:  # noqa: BLE001 - each parser has errors of its own
        raise OntologyError(f"The document at {source} is not valid {fmt}: {str(exc)[:200]}") from exc
    terms = _own(_terms(graph), document)
    if not terms:
        raise OntologyError(f"The document at {source} declares no classes or properties.")
    about = next((s for s in graph.subjects(RDF.type, OWL.Ontology) if isinstance(s, URIRef)), URIRef(document))
    title = _text(graph, about, DCTERMS.title, DC.title, RDFS.label) or urlsplit(document).netloc + urlsplit(document).path.rstrip("/")
    return Ontology(iri, title[:120], source, terms)


def _own(terms: dict[str, Term], document: str) -> dict[str, Term]:
    """The terms in the ontology's own namespace. Many documents also declare a few they borrow."""
    def namespace(iri: str) -> str:
        return iri[: len(iri) - len(re.split(r"[/#]", iri)[-1])]

    root = document.rstrip("/")
    spaces = [namespace(iri) for iri in terms]
    own = {n for n in spaces if n in (root + "/", root + "#")}
    if not own and spaces:  # known by another address than its terms, as behind a redirect
        own = {max(set(spaces), key=spaces.count)}
    return {iri: term for iri, term in terms.items() if namespace(iri) in own}


def _text(graph: Graph, subject: Any, *predicates: Any) -> str:
    """The first text in English, or in no language, under the first predicate that has one."""
    for predicate in predicates:
        found = {(o.language or "").lower(): str(o) for o in graph.objects(subject, predicate) if isinstance(o, Literal)}
        for language in _LANGUAGES:
            if language in found:
                return " ".join(found[language].split())
    return ""


def _terms(graph: Graph) -> dict[str, Term]:
    kinds: dict[str, str] = {}
    # Later rows win: owl:ObjectProperty says more than the rdf:Property it may also be.
    for of_type, kind in ((RDF.Property, "property"), (OWL.AnnotationProperty, "property"), (OWL.DatatypeProperty, "datatype"),
                          (OWL.ObjectProperty, "object"), (RDFS.Class, "class"), (OWL.Class, "class")):
        for s in graph.subjects(RDF.type, of_type):
            if isinstance(s, URIRef) and not str(s).startswith(_BUILT_IN) and not r2rml.BAD_IRI.search(str(s)):
                kinds[str(s)] = kind
    return {
        iri: Term(iri, kind, _text(graph, URIRef(iri), RDFS.label, SKOS.prefLabel) or local_name(iri),
                  _text(graph, URIRef(iri), RDFS.comment, SKOS.definition, DCTERMS.description)[:240],
                  tuple(sorted(str(o) for p in (RDFS.subClassOf, RDFS.subPropertyOf) for o in graph.objects(URIRef(iri), p) if isinstance(o, URIRef) and str(o) != iri)))
        for iri, kind in sorted(kinds.items())
    }


def local_name(iri: str) -> str:
    return re.split(r"[/#:]", iri.rstrip("/#"))[-1]


# --- matching the demo's own terms ------------------------------------------------------------------------


def _same(name: str) -> str:
    """Names compared as words: company_name, CompanyName and "company names" are the same."""
    words = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name).lower()
    parts = re.findall(r"[a-z0-9]+", words)
    if parts:
        last = parts[-1]
        if last.endswith("ies") and len(last) > 4:
            parts[-1] = last[:-3] + "y"
        elif re.search(r"(ss|x|ch|sh)es$", last):
            parts[-1] = last[:-2]
        elif last.endswith("s") and not last.endswith(("ss", "us", "is")):
            parts[-1] = last[:-1]
    return "".join(parts)


def targets(maps: list[r2rml.ClassMap]) -> list[dict[str, str]]:
    """The demo's terms that can take a reused one, in the order the mapping has them."""
    out = []
    for m in maps:
        out.append({"term": m.term, "kind": "class", "of": m.term, "name": m.term})
        for kind, names in (("datatype", [v[0] for v in m.values]), ("object", [link[0] for link in m.links])):
            out += [{"term": p, "kind": kind, "of": m.term, "name": p.removeprefix(m.term + "_")} for p in names]
    return out


def fits(kind: str, term: Term) -> bool:
    """Whether *term* can stand for one of the demo's terms of *kind*."""
    return term.kind == kind or (kind in ("object", "datatype") and term.kind == "property")


def suggest(maps: list[r2rml.ClassMap], ontologies: list[Ontology]) -> dict[str, str]:
    """For each of the demo's terms, a term with the same name. The first ontology added wins."""
    named: dict[str, list[Term]] = {}
    for ontology in ontologies:
        for term in ontology.terms.values():
            for name in dict.fromkeys((_same(local_name(term.iri)), _same(term.label))):
                named.setdefault(name, []).append(term)
    out = {}
    for target in targets(maps):
        match = next((t for t in named.get(_same(target["name"]), []) if fits(target["kind"], t)), None)
        if match:
            out[target["term"]] = match.iri
    return out


def check(choices: dict[str, Any], maps: list[r2rml.ClassMap], ontologies: list[Ontology]) -> list[Link]:
    """*choices*, own term to ``{"iri", "relation"}``, as cross-references. Raises OntologyError for one that cannot work."""
    known = {t["term"]: t["kind"] for t in targets(maps)}
    out = []
    for own, choice in choices.items():
        iri, relation = str(choice.get("iri") or "").strip(), choice.get("relation") or "kind"
        if not iri:
            continue
        if own not in known:
            raise OntologyError(f"The mapping has no term called {own}.")
        term = next((o.terms[iri] for o in ontologies if iri in o.terms), None)
        if term is None:
            raise OntologyError(f"No ontology added here declares {iri}.")
        if not fits(known[own], term):
            kinds = {"class": "a class", "object": "a property for links", "datatype": "a property for values", "property": "a property"}
            raise OntologyError(f"{own} is {kinds[known[own]]}, but {iri} is {kinds[term.kind]}.")
        if relation not in RELATIONS or (relation == "inverse" and known[own] != "object"):
            raise OntologyError(f"{own} cannot be related to {iri} that way: only a property for links has an inverse.")
        out.append(Link(own, iri, relation))
    return out


def map_shared(links: list[Link], maps: list[r2rml.ClassMap]) -> None:
    """Have *maps* say each row with the shared terms too, where a mapping can: an inverse and a near match cannot."""
    direct = {link.own: link.iri for link in links if link.relation in ("kind", "same")}
    for m in maps:
        m.classes += [direct[m.term]] if m.term in direct else []
        m.also.update({p: direct[p] for p in [*(v[0] for v in m.values), *(link[0] for link in m.links)] if p in direct})


def hierarchy(links: list[Link], ontologies: list[Ontology]) -> list[tuple[str, str, str]]:
    """What the shared ontologies say is above the terms linked to: (kind, lower, higher), as far up as they go."""
    terms = {iri: t for o in ontologies for iri, t in o.terms.items()}
    out, seen = [], set()
    todo = [link.iri for link in links if link.relation != "close"]
    while todo:
        iri = todo.pop(0)
        if iri in seen or iri not in terms:
            continue
        seen.add(iri)
        for higher in terms[iri].above:
            if higher in terms:
                out.append(("class" if terms[iri].kind == "class" else "property", iri, higher))
                todo.append(higher)
    return out


def cross_references(links: list[Link], maps: list[r2rml.ClassMap], ontologies: list[Ontology], base: str) -> str:
    """The TBox mapping: the demo's terms related to shared ones, with the part of their hierarchy that matters."""
    classes = {m.term for m in maps}
    lines = [
        f"@prefix : <{base}ontology#> .", "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .",
        "@prefix owl: <http://www.w3.org/2002/07/owl#> .", "@prefix skos: <http://www.w3.org/2004/02/skos/core#> .", "",
        "# This ontology's terms and the shared ones", *(f":{x.own} {RELATIONS[x.relation][x.own not in classes]} <{x.iri}> ." for x in links)]
    above = hierarchy(links, ontologies)
    if above:
        lines += ["", "# What the shared ontologies say about those terms",
                  *(f"<{low}> {RELATIONS['kind'][kind != 'class']} <{high}> ." for kind, low, high in above)]
    return "\n".join([*lines, ""])


def describe(ontologies: list[Ontology]) -> list[dict[str, Any]]:
    return [{**o.summary(), "terms": [asdict(t) for t in o.terms.values()]} for o in ontologies]

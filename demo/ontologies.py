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

import naming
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
_APPLIES = (RDFS.domain, URIRef("http://schema.org/domainIncludes"), URIRef("https://schema.org/domainIncludes"))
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
    applies: tuple[str, ...] = ()  # of a property: the classes it is for, if the ontology says
    same: tuple[str, ...] = ()  # the terms, of any ontology, that this one says are equivalent to it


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
                  tuple(sorted(str(o) for p in (RDFS.subClassOf, RDFS.subPropertyOf) for o in graph.objects(URIRef(iri), p) if isinstance(o, URIRef) and str(o) != iri)),
                  tuple(sorted({str(o) for p in _APPLIES for o in graph.objects(URIRef(iri), p) if isinstance(o, URIRef)})) if kind != "class" else (),
                  tuple(sorted({str(o) for p in (OWL.equivalentClass, OWL.equivalentProperty) for o in graph.objects(URIRef(iri), p) if isinstance(o, URIRef) and str(o) != iri})))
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


# Column names that mean a term called something else. Tried after the name itself, and only where the term applies.
ALIASES = {
    "phone": ("telephone",), "homephone": ("telephone", "phone"), "fax": ("faxNumber",), "title": ("jobTitle",),
    "titleofcourtesy": ("honorificPrefix", "title"), "firstname": ("givenName",), "lastname": ("familyName",), "fullname": ("name",), "companyname": ("name",), "company": ("name",), "organizationname": ("name",), "organization": ("name",),
}
# Terms whose name misleads, why, and the columns they do suit.
MISLEADING = {
    "http://xmlns.com/foaf/0.1/title": ("means Mr, Mrs or Dr, not a job", ("titleofcourtesy",)),
    "http://xmlns.com/foaf/0.1/phone": ("expects an address such as tel:+44-20-7946-0000, not a plain number", ()),
}


def suggest(maps: list[r2rml.ClassMap], ontologies: list[Ontology]) -> tuple[dict[str, list[dict[str, str]]], dict[str, list[str]]]:
    """For each of the demo's terms, at most one term of each ontology with the reason, and why others of like name do not suit.

    A name alone misleads: schema:title is the title of a job posting. So a property is suggested only for a class
    it applies to, and what a table's rows are is worked out first.
    """
    names: list[dict[str, list[Term]]] = []
    for ontology in ontologies:
        named: dict[str, list[Term]] = {}
        for term in ontology.terms.values():
            for name in dict.fromkeys((_same(local_name(term.iri)), _same(term.label))):
                named.setdefault(name, []).append(term)
        names.append(named)
    out: dict[str, list[dict[str, str]]] = {}
    gaps: dict[str, list[str]] = {}
    apart = {m.term: m.is_a for m in maps if m.is_a}
    for m in maps:
        own = targets([m])
        found = [_suggest_one(m, own, o, named, None, apart) for o, named in zip(ontologies, names)]
        # What one ontology shows the rows to be holds for the others too.
        told = next(((kind, o.prefix or o.title) for (kind, _, _), o in zip(found, ontologies) if kind), None)
        for (kind, matches, no), o, named in zip(found, ontologies, names):
            if kind is None and told:
                _, matches, no = _suggest_one(m, own, o, named, told, apart)
            for term, match in matches.items():
                out.setdefault(term, []).append(match)
            for term, why in no.items():
                gaps.setdefault(term, []).append(why)
    return out, gaps


def _suggest_one(m: r2rml.ClassMap, own: list[dict[str, str]], ontology: Ontology, named: dict[str, list[Term]],
                 told: tuple[Term, str] | None = None, apart: dict[str, str] | None = None) -> tuple[Term | None, dict[str, dict[str, str]], dict[str, str]]:
    """What the rows of *m* are in *ontology*, a match for each of its terms, and why there is none for others."""
    out: dict[str, dict[str, str]] = {}
    gaps: dict[str, str] = {}

    def above(iri: str) -> set[str]:
        seen, todo = set(), [iri]
        while todo:
            if (now := todo.pop()) not in seen and now in ontology.terms:
                seen.add(now)
                todo += ontology.terms[now].above
        return seen

    plain = naming.columns(m.term, [t["name"] for t in own if t["kind"] == "datatype"])

    def candidates(target: dict[str, str]) -> list[Term]:
        name, table = _same(target["name"]), _same(m.term)
        read = _same(plain[target["name"]]) if target["kind"] == "datatype" else name
        names = [name, *([name.removeprefix(table)] if target["kind"] != "class" else []), read, *(_same(a) for n in dict.fromkeys((name, read)) if target["kind"] == "datatype" for a in ALIASES.get(n, ()))]
        found = [t for n in dict.fromkeys(names) if n for t in named.get(n, []) if fits(target["kind"], t)]
        return list({t.iri: t for t in found}.values())

    def anything(term: Term) -> bool:
        """Whether it applies to whatever there is: no domain, or one with nothing above it that others are kinds of."""
        return not term.applies or any(d not in ontology.terms or local_name(d) == "Thing" for d in term.applies)

    columns = {t["term"]: (t, candidates(t)) for t in own if t["kind"] != "class"}
    kind = next((t for t in named.get(m.is_a, []) if t.kind == "class"), None) if m.is_a else None
    why = f"you said these are {'people' if m.is_a == 'person' else 'companies'}"
    if kind is None:
        kind, why = next(iter(candidates(own[0])), None), "same name"
    if kind is None:
        votes: dict[str, list[str]] = {}
        for t, terms in columns.values():
            for d in {d for term in terms if term.iri not in MISLEADING for d in term.applies if d in ontology.terms}:
                votes.setdefault(d, []).append(t["name"].replace("_", " "))
        ranked = sorted(votes.items(), key=lambda v: -len(v[1]))
        if ranked and len(ranked[0][1]) > 1 and (len(ranked) == 1 or len(ranked[1][1]) < len(ranked[0][1])):
            kind, why = ontology.terms[ranked[0][0]], "it has " + ", ".join(ranked[0][1][:3])
    says = [plain[t["name"]] for t, _ in columns.values() if t["kind"] == "datatype"]
    if kind is None and not {"first name", "last name"} & set(says) and any(re.match(r"(company|organization)\b", n) for n in says):
        kind, why = next((t for t in named.get("organization", []) if t.kind == "class"), None), "it has a company name"
    if kind is None and (usual := naming.usually(m.term)) in ("person", "organization"):
        kind, why = next((t for t in named.get(usual, []) if t.kind == "class"), None), f"the table is called {m.term}"
    if kind is None and told:
        kind, why = next((t for t in named.get(_same(local_name(told[0].iri)), []) if t.kind == "class"), None), f"the same as in {told[1]}"
    if kind is not None:
        out[m.term] = {"iri": kind.iri, "why": why}
    is_a = above(kind.iri) if kind else set()
    label = ontology.prefix or ontology.title
    for own_term, (target, terms) in columns.items():
        no = []
        if kind and _same(local_name(kind.iri)) == "person" and re.match(r"(company|organization)\b", plain.get(target["name"], "")):
            terms = [t for t in terms if _same(local_name(t.iri)) != "name"]  # the company's name is not the person's
        for term in terms:
            misleads, except_for = MISLEADING.get(term.iri, ("", ()))
            if misleads and _same(target["name"]) not in except_for:
                no.append(f"{label}:{local_name(term.iri)} {misleads}")
            elif anything(term) or is_a & set(term.applies):
                same = _same(local_name(term.iri)) == _same(target["name"]) or _same(term.label) == _same(target["name"])
                out[own_term] = {"iri": term.iri, "why": "same name" if same else "same meaning"}
                no = []
                break
            else:
                applies = " or ".join(local_name(d) for d in term.applies[:2])
                no.append(f"{label}:{local_name(term.iri)} is for {applies}" + (f", not {local_name(kind.iri)}" if kind else ""))
        if no:
            gaps[own_term] = no[0]
    # A contact may work for the company or not, and a person for the one their row names. That is asked, not assumed.
    for prop, to, _ in m.links:
        if kind and prop not in out and apart and m.is_a and to in apart:
            called, question = ("employee", "is this someone working for them?") if apart[to] == "person" else ("worksfor", "is this who they work for?")
            works = next((t for t in named.get(called, []) if fits("object", t) and is_a & set(t.applies)), None)
            if works:
                out[prop] = {"iri": works.iri, "why": "only if they work there", "ask": "yes", "question": question}
                gaps.pop(prop, None)
    return kind, out, gaps


def check(choices: dict[str, Any], maps: list[r2rml.ClassMap], ontologies: list[Ontology]) -> list[Link]:
    """*choices*, own term to a list of ``{"iri", "relation"}``, as cross-references. Raises OntologyError for one that cannot work."""
    known = {t["term"]: t["kind"] for t in targets(maps)}
    out = []
    for own, choice in ((own, choice) for own, several in choices.items() for choice in several):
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
        if not any(x.own == own and x.iri == iri for x in out):
            out.append(Link(own, iri, relation))
    return out


def map_shared(links: list[Link], maps: list[r2rml.ClassMap]) -> None:
    """Have *maps* say each row with the shared terms too, where a mapping can: an inverse and a near match cannot."""
    direct: dict[str, list[str]] = {}
    for link in links:
        if link.relation in ("kind", "same"):
            direct.setdefault(link.own, []).append(link.iri)
    for m in maps:
        m.classes += direct.get(m.term, [])
        m.also.update({p: direct[p] for p in [*(v[0] for v in m.values), *(link[0] for link in m.links)] if p in direct})


def _reached(links: list[Link], ontologies: list[Ontology]) -> tuple[dict[str, Term], dict[str, set[str]]]:
    """The shared terms that the cross-references lead to, upwards and to their equivalents, and which of all terms are said to be equivalent."""
    terms = {iri: t for o in ontologies for iri, t in o.terms.items()}
    same: dict[str, set[str]] = {}
    for iri, t in terms.items():
        for other in t.same:
            if other in terms and (terms[other].kind == "class") == (t.kind == "class"):  # it is enough that one of the two says it
                same.setdefault(iri, set()).add(other)
                same.setdefault(other, set()).add(iri)
    out: dict[str, Term] = {}
    todo = [link.iri for link in links if link.relation != "close"]
    while todo:
        iri = todo.pop(0)
        if iri not in out and iri in terms:
            out[iri] = terms[iri]
            todo += [*terms[iri].above, *sorted(same.get(iri, ()))]
    return out, same


def hierarchy(links: list[Link], ontologies: list[Ontology]) -> list[tuple[str, str, str]]:
    """What the shared ontologies say is above the terms linked to: (kind, lower, higher), as far up as they go."""
    reached, _ = _reached(links, ontologies)
    return [("class" if t.kind == "class" else "property", iri, higher) for iri, t in reached.items() for higher in t.above if higher in reached]


def equivalents(links: list[Link], ontologies: list[Ontology]) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """Which shared terms are one and the same, as (kind, one, other): those the ontologies say, and those taken to be.

    Two classes of one name, chosen for the same class of the demo's own, are taken to be the same where no ontology relates them,
    as schema:Organization and foaf:Organization are not. Only what is not already said, or follows from it, is added.
    """
    reached, same = _reached(links, ontologies)
    said = sorted({(("class" if reached[a].kind == "class" else "property"), *sorted((a, b))) for a in reached for b in same.get(a, ()) if b in reached})
    group = {iri: iri for iri in reached}

    def head(iri: str) -> str:
        while group[iri] != iri:
            iri = group[iri]
        return iri

    for _, a, b in said:
        group[head(a)] = head(b)
    taken = []
    first: dict[tuple[str, str], str] = {}
    for link in links:
        if link.relation in ("kind", "same") and link.iri in reached and reached[link.iri].kind == "class":
            one = first.setdefault((link.own, _same(local_name(link.iri))), link.iri)
            if head(one) != head(link.iri):
                group[head(one)] = head(link.iri)
                taken.append(("class", *sorted((one, link.iri))))
    return said, sorted(taken)


_DECLARED = {"class": "owl:Class", "object": "owl:ObjectProperty", "datatype": "owl:DatatypeProperty", "property": "rdf:Property"}


def _quoted(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ") + '"'


def cross_references(links: list[Link], maps: list[r2rml.ClassMap], ontologies: list[Ontology], base: str) -> str:
    """The TBox mapping: the demo's terms related to shared ones, with the part of their hierarchy that matters."""
    classes = {m.term for m in maps}
    lines = [
        f"@prefix : <{base}ontology#> .", "@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .", "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .",
        "@prefix owl: <http://www.w3.org/2002/07/owl#> .", "@prefix skos: <http://www.w3.org/2004/02/skos/core#> .", "",
        "# This ontology's terms and the shared ones", *(f":{x.own} {RELATIONS[x.relation][x.own not in classes]} <{x.iri}> ." for x in links)]
    above, (said, taken) = hierarchy(links, ontologies), equivalents(links, ontologies)
    if above or said:
        lines += ["", "# What the shared ontologies say about those terms",
                  *(f"<{low}> {RELATIONS['kind'][kind != 'class']} <{high}> ." for kind, low, high in above),
                  *(f"<{one}> {RELATIONS['same'][kind != 'class']} <{other}> ." for kind, one, other in said)]
    if taken:
        lines += ["", "# Taken to be the same here: they share a name and were chosen for one class, though no ontology relates them",
                  *(f"<{one}> {RELATIONS['same'][0]} <{other}> ." for _, one, other in taken)]
    reached, _ = _reached(links, ontologies)
    used = {**reached, **{x.iri: o.terms[x.iri] for x in links for o in ontologies if x.iri in o.terms}}  # a near match too
    if used:
        # So that this document can be read, and reasoned over, without fetching the others.
        source = {iri: o.iri for o in ontologies for iri in o.terms}
        lines += ["", "# The shared terms themselves, which their own ontologies define",
                  *(f"<{iri}> a {_DECLARED[t.kind]} ; rdfs:label {_quoted(t.label)}@en ; rdfs:isDefinedBy <{source[iri]}> ." for iri, t in sorted(used.items()))]
    linked = {x.own for x in links}
    alone = [t["term"] for t in targets(maps) if t["term"] not in linked]
    if alone and ontologies:
        # Said, so that a term with no match can be told from one that nobody looked at.
        checked = " and ".join(o.prefix or o.title.replace("\\", "").replace('"', "") for o in ontologies)
        lines += ["", "# Terms with no shared one", *(f':{own} skos:editorialNote "Compared with {checked}: no shared term was chosen for this one."@en .' for own in alone)]
    return "\n".join([*lines, ""])


def describe(ontologies: list[Ontology]) -> list[dict[str, Any]]:
    return [{**o.summary(), "terms": [asdict(t) for t in o.terms.values()]} for o in ontologies]

"""Inference rules from the cross-references: how to find rows by shared terms when the mapping has only the demo's own.

Each :class:`Rule` says where the things a shared term means are to be found. It can be written three ways:

* as Virtuoso macros, which replace a pattern with the shared term by one with the demo's own, wherever it stands;
* as SPIN rules, and as SHACL rules, the notations other tools share, which Virtuoso also compiles to a macro library.

All are applied as a query runs; none adds triples. Nothing here talks to a server.
"""

from __future__ import annotations

from dataclasses import dataclass

import r2rml
from ontologies import Link, Ontology, equivalents, hierarchy


@dataclass(frozen=True)
class Source:
    own: str  # the demo's term, a full IRI
    of: str  # the class whose rows have it, a full IRI
    inverse: bool = False


@dataclass(frozen=True)
class Rule:
    shared: str
    kind: str  # "class" or "property"
    sources: tuple[Source, ...]


def derive(links: list[Link], maps: list[r2rml.ClassMap], ontologies: list[Ontology], base: str) -> list[Rule]:
    """One rule for every shared term the cross-references reach, those above the ones named, and equivalent to them, included."""
    ns = base + "ontology#"
    of = {m.term: m.term for m in maps if m.key}
    of |= {p: m.term for m in maps if m.key for p in [*(v[0] for v in m.values), *(link[0] for link in m.links)]}
    above: dict[str, list[str]] = {}
    for _, low, high in hierarchy(links, ontologies):
        above.setdefault(low, []).append(high)
    for _, one, other in (pair for several in equivalents(links, ontologies) for pair in several):
        above.setdefault(one, []).append(other)
        above.setdefault(other, []).append(one)
    found: dict[tuple[str, str], dict[Source, None]] = {}
    for link in links:
        if link.relation == "close" or link.own not in of:
            continue
        source = Source(ns + link.own, ns + of[link.own], link.relation == "inverse")
        kind = "class" if of[link.own] == link.own else "property"
        todo, seen = [link.iri], set()
        while todo:
            iri = todo.pop()
            if iri not in seen:
                seen.add(iri)
                found.setdefault((kind, iri), {})[source] = None
                todo += above.get(iri, [])
    return [Rule(iri, kind, tuple(sources)) for (kind, iri), sources in sorted(found.items())]


def pattern(source: Source, kind: str, subject: str = "?s", value: str = "?v") -> str:
    if kind == "class":
        return f"{subject} a <{source.own}>"
    return f"{value} <{source.own}> {subject}" if source.inverse else f"{subject} <{source.own}> {value}"


# --- Virtuoso macros --------------------------------------------------------------------------------------


def macros(rules: list[Rule], library: str) -> str:
    """The statement that creates the library, one triple template to a shared term."""
    out = [f"create macro library <{library}> {{"]
    for n, rule in enumerate(rules, 1):
        head = f"?s a <{rule.shared}>" if rule.kind == "class" else f"?s <{rule.shared}> ?v"
        places = [f"{{ {pattern(source, rule.kind)} }}" for source in rule.sources]
        out.append(f"  defmacro <{library}#{n}> {{ {head} }}\n    " + (places[0] if len(places) == 1 else "{ " + "\n      union ".join(places) + " }"))
    # Virtuoso runs this query to try the library out, and wants no result from it.
    return "\n".join([*out, "}", "ask where { <nosuch> <nosuch> <nosuch> }"])


# --- SPIN and SHACL ---------------------------------------------------------------------------------------


def _constructs(rules: list[Rule]) -> dict[str, list[str]]:
    """By the class it is attached to, the CONSTRUCT of each rule: one triple each, which is all Virtuoso takes."""
    out: dict[str, list[str]] = {}
    for rule in rules:
        for source in rule.sources:
            if rule.kind == "class":
                head = f"?this a <{rule.shared}>"
                body = f"?this a <{source.own}>"
            else:
                head = f"?v <{rule.shared}> ?this" if source.inverse else f"?this <{rule.shared}> ?v"
                body = f"?this <{source.own}> ?v"
            out.setdefault(source.of, []).append(f"CONSTRUCT {{ {head} }} WHERE {{ {body} }}")
    return out


def _rule_iris(of: str, constructs: list[str]) -> list[str]:
    """An IRI for each rule of a class, in the graph of the rules: none is a blank node."""
    return [f"<{of.replace('ontology#', 'rules#')}-{n}>" for n in range(1, len(constructs) + 1)]


def spin(rules: list[Rule]) -> str:
    out = ["@prefix sp: <http://spinrdf.org/sp#> .", "@prefix spin: <http://spinrdf.org/spin#> .", "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .", ""]
    for of, constructs in _constructs(rules).items():
        iris = _rule_iris(of, constructs)
        out += [f"<{of}> a rdfs:Class ;\n    spin:rule " + " ,\n        ".join(iris) + " .\n", *(f'{iri} a sp:Construct ;\n    sp:text "{c}" .' for iri, c in zip(iris, constructs)), ""]
    return "\n".join(out)


def shacl(rules: list[Rule]) -> str:
    out = ["@prefix sh: <http://www.w3.org/ns/shacl#> .", ""]
    for of, constructs in _constructs(rules).items():
        iris = _rule_iris(of, constructs)
        out += [f"<{of}Shape> a sh:NodeShape ;\n    sh:targetClass <{of}> ;\n    sh:rule " + " ,\n        ".join(iris) + " .\n",
                *(f'{iri} a sh:SPARQLRule ;\n    sh:order {n} ;\n    sh:construct "{c}" .' for n, (iri, c) in enumerate(zip(iris, constructs), 1)), ""]
    return "\n".join(out)


# --- a query to try them with -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Trial:
    """A question in shared terms, and the same one in the demo's own terms, which says what the answer should be."""

    shared: str
    own: str


def trials(rules: list[Rule], engine: str, data: str) -> list[Trial]:
    """Up to three questions that *engine* should be able to answer."""
    out = []
    attached = engine in ("spin", "shacl")  # SHACL is compiled to SPIN rules, which apply only where the query names their class
    for kind in ("class", "property"):
        candidates = [r for r in rules if r.kind == kind]
        if attached:
            candidates = [r for r in candidates if any(not s.inverse for s in r.sources)]
        if engine == "builtin":
            candidates = [r for r in candidates if all(s.inverse for s in r.sources)]
        for rule in candidates[: 1 if kind == "class" else 2]:
            sources = rule.sources
            head = f"?s a <{rule.shared}>" if kind == "class" else f"?s <{rule.shared}> ?v"
            if attached:
                sources = tuple(s for s in sources if not s.inverse)[:1]
                head = f"?s a <{sources[0].of}> . {head}"
            own = " UNION ".join(f"{{ {pattern(s, kind)} }}" for s in sources)
            out.append(Trial(f"SELECT DISTINCT ?s\nFROM <{data}>\nWHERE {{ {head} }}", f"SELECT DISTINCT ?s FROM <{data}> WHERE {{ {own} }}"))
    return out

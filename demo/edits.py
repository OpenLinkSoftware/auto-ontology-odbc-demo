"""Documents edited by hand: checked before they are used, and never lost to a newly generated version.

An edit is kept with the generated text it started from. When the generator would now write something else, the
edit is out of step, and the page asks which to keep or merges the two. Nothing here talks to a database; what
only the source can say, such as which columns a query has, is asked through a function the caller gives.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable
from dataclasses import dataclass, field

import sqlglot
from rdflib import XSD, Graph, Literal, Namespace, URIRef
from sqlglot import exp

from ontologies import RELATIONS

RR = Namespace("http://www.w3.org/ns/r2rml#")
NAMES = {"ontology": "The ontology", "r2rml": "The mapping", "links": "The cross-references", "macros": "The macro rules", "spin": "The SPIN rules", "shacl": "The SHACL rules"}
MAX_CHARS = 2_000_000


class EditError(Exception):
    """Why an edit cannot be used, with the line if it is known."""

    def __init__(self, message: str, line: int | None = None) -> None:
        super().__init__(message)
        self.line = line


@dataclass
class Edit:
    text: str
    of: str  # the generated text it was made from
    form: str = ""  # of a mapping: which of the two generated ones
    terms: set[str] = field(default_factory=set)  # of a mapping: the classes and properties it uses
    warnings: list[str] = field(default_factory=list)


def parse(text: str) -> Graph:
    if len(text) > MAX_CHARS:
        raise EditError("This document is too large to edit here.")
    marker = next((n for n, line in enumerate(text.splitlines(), 1) if line.startswith((MINE, MIDDLE, THEIRS))), None)
    if marker:
        raise EditError("Two versions of the same lines are still here. Keep one and remove the marker lines.", marker)
    graph = Graph()
    try:
        graph.parse(data=text, format="turtle")
    except Exception as exc:  # noqa: BLE001 - the parser has several
        line = getattr(exc, "lines", None)
        why = str(getattr(exc, "_why", "") or exc).strip().splitlines()[0][:200]
        raise EditError(f"This is not valid Turtle: {why}.", line + 1 if isinstance(line, int) else None) from exc
    return graph


def line_of(text: str, *wanted: str) -> int | None:
    """The first line that has any of *wanted*, to point an error at."""
    return next((n for n, line in enumerate(text.splitlines(), 1) if any(w and w in line for w in wanted)), None)


# --- the mapping ------------------------------------------------------------------------------------------


@dataclass
class Mapping:
    """What a mapping does, read off the document itself and not off the form that first made it."""

    classes: list[str] = field(default_factory=list)  # full IRIs
    tables: list[str] = field(default_factory=list)  # whose rows it exposes, as SQL names them
    terms: set[str] = field(default_factory=set)
    warnings: list[str] = field(default_factory=list)


def _columns(template: str) -> list[str]:
    return [re.sub(r"\\(.)", r"\1", c) for c in re.findall(r"(?<!\\)\{((?:\\.|[^{}\\])*)\}", template)]


def _plain(name: str) -> str:
    return name[1:-1].replace('""', '"') if len(name) > 1 and name[0] == name[-1] == '"' else name


def tables_in(sql: str, dialect: str) -> list[str]:
    """The tables a query reads, so that making them public can be asked about. Raises EditError if that is not certain."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except sqlglot.errors.SqlglotError as exc:
        raise EditError("This query could not be read, so there is no telling which tables it would expose. Simplify it.") from exc
    own = {c.alias_or_name.casefold() for c in tree.find_all(exp.CTE)}
    found = [t for t in tree.find_all(exp.Table) if not (t.name and t.name.casefold() in own and not t.db)]
    if not found or tree.find(exp.UDTF, exp.Lateral) or any(not isinstance(t.this, exp.Identifier) for t in found) or tree.find(exp.Command):
        raise EditError("This query reads something other than named tables, so there is no telling what it would expose.")
    return list(dict.fromkeys(".".join(f'"{p.name}"' if p.args.get("quoted") else p.name for p in t.parts) for t in found))


def read_mapping(text: str, base: str, *, dialect: str, read_only: Callable[[str, str], tuple[bool, str]],
                 columns: Callable[[str], list[str]], virtuoso: bool) -> Mapping:
    """Check *text* as an R2RML mapping. *columns* gives those of a table or a query in brackets, or raises EditError."""
    graph, out = parse(text), Mapping()
    maps = [m for m in set(graph.subjects(RR.logicalTable, None)) if (m, RR.subjectMap, None) in graph or (m, RR.subject, None) in graph]
    if not maps:
        raise EditError("There is no mapping here: nothing has both an rr:logicalTable and an rr:subjectMap.")
    for m in sorted(maps, key=str):
        name = str(m).rsplit("#", 1)[-1].rsplit("/", 1)[-1]
        source = graph.value(m, RR.logicalTable)
        table, query = graph.value(source, RR.tableName), graph.value(source, RR.sqlQuery)
        if (table is None) == (query is None):
            raise EditError(f"{name} needs either an rr:tableName or an rr:sqlQuery.", line_of(text, f":{str(source).rsplit('#', 1)[-1]} a ") or line_of(text, f":{name} "))
        if query is not None:
            at = line_of(text, *[x.strip() for x in str(query).splitlines() if x.strip()][:1])
            ok, why = read_only(str(query), dialect)
            if not ok:
                raise EditError(f"The query of {name} cannot be used: {why}", at)
            try:
                exposed = tables_in(str(query), dialect)
                if virtuoso and any(t.count(".") < 2 for t in exposed):
                    raise EditError("name each table in full, such as Demo.demo.Orders.")
                out.tables += exposed
            except EditError as exc:
                raise EditError(f"{name}: {exc}", at) from exc
            reads = f"({str(query).strip().rstrip(';')})"
        else:
            at, reads = line_of(text, str(table).replace('"', '\\"')), str(table)
            out.tables.append(str(table))
        subject = graph.value(m, RR.subjectMap)
        template = graph.value(subject, RR.template)
        wanted = _columns(str(template or ""))
        if template is None or not wanted:
            raise EditError(f"The subject map of {name} needs an rr:template with a column in it, or its rows cannot be told apart.", line_of(text, str(template or f":{name} ")))
        if not str(template).startswith(base):
            out.warnings.append(f"The things of {name} are named outside {base}, so their addresses will not answer from this server.")
        out.classes += [str(c) for c in graph.objects(subject, RR["class"])]
        for po in graph.objects(m, RR.predicateObjectMap):
            out.terms |= {str(p) for p in graph.objects(po, RR.predicate)}
            for o in graph.objects(po, RR.objectMap):
                wanted += [str(c) for c in graph.objects(o, RR.column)] + [c for x in graph.objects(o, RR.template) for c in _columns(str(x))]
                wanted += [str(graph.value(j, RR.child)) for j in graph.objects(o, RR.joinCondition) if graph.value(j, RR.child)]
                parent = graph.value(o, RR.parentTriplesMap)
                if parent is not None and parent not in maps:
                    raise EditError(f"{name} links to {str(parent).rsplit('#', 1)[-1]}, which is not mapped here.", line_of(text, str(parent).rsplit("#", 1)[-1]))
                if virtuoso and graph.value(o, RR.template) is not None:
                    out.warnings.append(f"{name} writes a link as an rr:template, which Virtuoso may refuse. Use rr:parentTriplesMap with a join condition.")
        try:
            have = {c.casefold() for c in columns(reads)}
        except EditError as exc:
            raise EditError(f"{name}: {exc}", at) from exc
        for c in dict.fromkeys(_plain(w) for w in wanted):
            if c.casefold() not in have:
                raise EditError(f"{name} uses a column called {c}, which its {'query' if query is not None else 'table'} does not have.", line_of(text, f'"{c}"', f'{{{c}}}') or at)
    out.terms |= set(out.classes)
    out.classes, out.tables, out.warnings = (list(dict.fromkeys(x)) for x in (out.classes, out.tables, out.warnings))
    return out


def without_double(text: str) -> str:
    """*text* with no xsd:double datatypes, which Virtuoso refuses or turns into text. Untouched if it has none."""
    graph = parse(text)
    if (None, RR.datatype, XSD.double) not in graph:
        return text
    graph.remove((None, RR.datatype, XSD.double))
    return graph.serialize(format="turtle")


def retarget(text: str, names: dict[str, str], dialect: str) -> str:
    """*text* with each of the source's tables called what it is called in Virtuoso, in its queries too."""
    graph, known = parse(text), {k.replace('"', "").replace("`", "").replace("[", "").replace("]", "").casefold(): v for k, v in names.items()}

    def local(name: str) -> str:
        found = known.get(re.sub(r'["`\[\]]', "", name).casefold())
        if found is None:
            raise EditError(f"The mapping reads {name}, which is not among the tables attached to Virtuoso.")
        return found

    for s, _, table in list(graph.triples((None, RR.tableName, None))):
        graph.set((s, RR.tableName, Literal(local(str(table)))))
    for s, _, query in list(graph.triples((None, RR.sqlQuery, None))):
        try:
            tree = sqlglot.parse_one(str(query), read=dialect)
        except sqlglot.errors.SqlglotError as exc:
            raise EditError("A query of the edited mapping could not be put in Virtuoso's terms. Simplify it.") from exc
        own = {c.alias_or_name.casefold() for c in tree.find_all(exp.CTE)}
        for t in list(tree.find_all(exp.Table)):
            if t.name.casefold() in own and not t.db:
                continue
            new = exp.to_table(local(".".join(p.name for p in t.parts)), dialect="postgres")
            if t.alias:
                new.set("alias", exp.TableAlias(this=exp.to_identifier(t.alias)))
            t.replace(new)
        graph.set((s, RR.sqlQuery, Literal(tree.sql(dialect="postgres"))))
    return graph.serialize(format="turtle")


# --- the others -------------------------------------------------------------------------------------------


def undeclared(ontology: str, terms: set[str], base: str) -> list[str]:
    """Those of the mapping's own terms that the ontology says nothing about."""
    graph = parse(ontology)
    return sorted(t.removeprefix(base + "ontology#") for t in terms if t.startswith(base + "ontology#") and (URIRef(t), None, None) not in graph)


def read_links(text: str, base: str, generated: str) -> dict[str, list[dict[str, str]]]:
    """Cross-references read back into the choices they came from, so the form and the document stay one thing."""
    graph, said = parse(text), parse(generated)
    prefixes = dict(graph.namespaces()) | {p: URIRef(iri) for p, iri in (("rdfs", "http://www.w3.org/2000/01/rdf-schema#"), ("owl", "http://www.w3.org/2002/07/owl#"), ("skos", "http://www.w3.org/2004/02/skos/core#"))}
    relations = {URIRef(str(prefixes[p.split(":")[0]]) + p.split(":")[1]): name for name, pair in RELATIONS.items() for p in pair if p}
    out: dict[str, list[dict[str, str]]] = {}
    for s, p, o in graph:
        own = str(s).removeprefix(base + "ontology#")
        if own != str(s) and p in relations and isinstance(o, URIRef):
            out.setdefault(own, []).append({"iri": str(o), "relation": relations[p]})
        elif (s, p, o) not in said and p != URIRef("http://www.w3.org/2004/02/skos/core#editorialNote"):  # those are written anew
            raise EditError(f"Only statements that relate your own terms to shared ones are read here, not {_short(s)} {_short(p)} {_short(o)}. Put others in the ontology.",
                            line_of(text, str(s), _short(s)))
    return out


def _short(term: object) -> str:
    return '"' + str(term)[:40] + '"' if isinstance(term, Literal) else re.split(r"[/#]", str(term).rstrip("/#"))[-1]


_STATEMENT = re.compile(r"\b(insert|delete|clear|drop|load|alter|copy|move|add|exec|call|create|define)\b", re.I)


def check_macros(text: str, library: str) -> None:
    """One statement that makes the library, and nothing else: it is run as written."""
    if not re.match(rf"\s*create\s+macro\s+library\s+<{re.escape(library)}>\s*\{{", text, re.I):
        raise EditError(f"The rules must begin with: create macro library <{library}> {{", 1)
    bare = re.sub(r"<[^<>\s]*>", lambda m: "<>", text)
    bare = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', '""', bare)
    bare = re.sub(r"#[^\n]*", "", bare)
    body = re.sub(r"(?i)^\s*create\s+macro", lambda m: "\n" * m[0].count("\n"), bare)
    for n, line in enumerate(body.splitlines(), 1):
        if ";" in line or _STATEMENT.search(line):
            raise EditError("Only macro definitions can be written here, not other statements.", n)
    if body.count("{") != body.count("}"):
        raise EditError("The braces do not match.")


# --- keeping step with the generator ----------------------------------------------------------------------

MINE, MIDDLE, THEIRS = "<<<<<<< yours", "=======", ">>>>>>> newly generated"


def difference(old: str, new: str) -> str:
    return "\n".join(list(difflib.unified_diff(old.splitlines(), new.splitlines(), "newly generated", "yours", lineterm="", n=2)))


def merge(of: str, mine: str, new: str) -> tuple[str, int]:
    """*mine* with what changed between *of* and *new*, and in how many places both changed the same lines."""
    a, b, c = of.splitlines(), mine.splitlines(), new.splitlines()

    def kept(x: list[str]) -> dict[int, int]:
        return {i + k: j + k for i, j, n in difflib.SequenceMatcher(None, a, x, autojunk=False).get_matching_blocks() for k in range(n)}

    in_b, in_c = kept(b), kept(c)
    anchors = [-1, *(i for i in range(len(a)) if i in in_b and i in in_c), len(a)]
    out, clashes = [], 0
    for low, high in zip(anchors, anchors[1:]):
        def between(x: list[str], at: dict[int, int]) -> list[str]:
            return x[(at[low] + 1 if low >= 0 else 0) : (at[high] if high < len(a) else len(x))]

        was, ours, theirs = a[low + 1 : high], between(b, in_b), between(c, in_c)
        if ours == theirs or theirs == was:
            out += ours
        elif ours == was:
            out += theirs
        else:
            clashes += 1
            out += [MINE, *ours, MIDDLE, *theirs, THEIRS]
        if high < len(a):
            out.append(a[high])
    return "\n".join(out) + ("\n" if mine.endswith("\n") else ""), clashes

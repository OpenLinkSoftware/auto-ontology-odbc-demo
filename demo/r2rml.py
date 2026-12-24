"""Writes a W3C R2RML mapping (https://www.w3.org/TR/r2rml/) that uses the terms of the demo's RDF ontology.

The mapping is described by ``ClassMap`` records, which the two ontology generators in ``server.py`` fill in, so
the ontology and the mapping cannot name different terms. Nothing here talks to a database.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

BAD_IRI = re.compile(r"[\x00-\x20<>\"{}|\\^`]")

# Words a query cannot use bare as a column name. Quoting one that did not need it is harmless to a processor
# that follows the standard, so this errs towards common names.
# Common SQL words, and every one that Virtuoso 08.03 refuses as a bare table name, as tried: RETURNS and LANGUAGE among them.
_RESERVED = frozenset((
    "add after aggregate all alter and any array as asc attach authorization before begin best between bigint binary bitmap breakup by call cascade case "
    "cast char character check checkpoint close cluster coalesce collate column commit compress constraint continue convert corresponding count create "
    "cross cube current current_date current_time current_timestamp cursor date datetime decimal declare default delete desc distinct do double drop "
    "dynamic else elseif encoding end escape except execute exists exit external extract fetch float for foreign found from full function goto grant group "
    "grouping handler hash having identified identity if in index inner insert int integer intersect interval into is join key language left like limit log "
    "long loop max min modify module natural new nonincremental not null nullif numeric nvarchar of off offset old on open option or order outer over "
    "partition password percent persistent precision prefetch primary privileges procedure public purge quietcast real ref references rename replication "
    "return returns revoke right role rollback rollup schema select set sets shutdown snapshot soft some sparql specific sqlcode sqlexception sqlstate "
    "sqlwarning static sum sync table then ties time timestamp to top trigger under union unique update user using value values varbinary varchar view when "
    "whenever where while with without work xml xpath"
).split())


@dataclass
class ClassMap:
    """One table as a class: where its rows are, what identifies them, and what each column says."""

    term: str
    table: str  # as SQL on that engine names it
    key: list[str]
    values: list[tuple[str, str, str]] = field(default_factory=list)  # property, column, xsd datatype
    links: list[tuple[str, str, list[tuple[str, str]]]] = field(default_factory=list)  # property, class, (child, parent) columns
    classes: list[str] = field(default_factory=list)  # classes of other ontologies its rows also belong to
    also: dict[str, list[str]] = field(default_factory=dict)  # property to those of other ontologies it is also said with
    is_a: str = ""  # "person" or "organization" once the user has said so
    present: str = ""  # a column that must have a value for a row to be one of these


def base_iri(text: str) -> str:
    """A checked base IRI, ending so that names can follow it. Raises ValueError."""
    base = text.strip()
    if BAD_IRI.search(base) or not re.match(r"(?i)(https?://[^/?#]+|urn:[a-z0-9][a-z0-9-]+:.)", base):
        raise ValueError("The base IRI must be absolute, such as http://example.com/sales/, with no spaces, quotes or angle brackets.")
    return base if base[-1] in "/:" else base + "/"


def column_name(name: str, identifier_case: Any = None) -> str:
    """A column as R2RML wants it: a SQL identifier, quoted only if the engine would not read it bare.

    *identifier_case* is ODBC's SQL_IDENTIFIER_CASE: 1 when bare names are folded to upper case, 2 to lower.
    """
    folded = {1: name.upper(), 2: name.lower()}.get(identifier_case, name)
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name) and folded == name and name.lower() not in _RESERVED:
        return name
    return '"' + name.replace('"', '""') + '"'


def table_name(qualified: str, quote: str, identifier_case: Any = None) -> str:
    """A table's qualified SQL name with the quotes taken off the parts that do not need them.

    Both forms are valid R2RML, but some processors take a name with several quoted parts as one name.
    """
    if not quote.strip():
        return qualified
    q = re.escape(quote)

    def bare(match: re.Match[str]) -> str:
        return match[1] if column_name(match[1], identifier_case) == match[1] else match[0]

    return re.sub(f"{q}((?:[^{q}]|{q}{q})*){q}", bare, qualified)


def _text(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def _reference(column: str) -> str:
    """A column inside a template, where braces and backslashes are escaped."""
    return "{" + re.sub(r"([\\{}])", r"\\\1", column) + "}"


def select(entry: ClassMap, maps: list[ClassMap], quote: str, identifier_case: Any = None) -> str:
    """The query that reads what the mapping needs of one table, in the engine's own SQL.

    That is its key, its mapped columns and both ends of its joins: a column another table refers to is needed
    here even if this table's own map says nothing about it.
    """
    columns = [*entry.key, *(column for _, column, _ in entry.values)]
    mapped = {m.term for m in maps}
    columns += [child for _, target, pairs in entry.links if target in mapped for child, _ in pairs]
    columns += [parent for m in maps for _, target, pairs in m.links if target == entry.term for _, parent in pairs]
    q = quote.strip()
    names = [table_name(q + c.replace(q, q * 2) + q, q, identifier_case) if q else c for c in dict.fromkeys(columns)]
    text = f"SELECT {', '.join(names)}\nFROM {entry.table}"
    if entry.present:
        text += "\nWHERE " + (table_name(q + entry.present.replace(q, q * 2) + q, q, identifier_case) if q else entry.present) + " IS NOT NULL"
    return text


def _long_text(value: str) -> str:
    """Text over several lines, left as readable as Turtle allows."""
    escaped = value.replace("\\", "\\\\").replace('"""', '\\"\\"\\"')
    return '"""\n        ' + escaped.replace("\n", "\n        ") + '\n    """'


def turtle(maps: list[ClassMap], base: str, identifier_case: Any = None, *, queries: bool = False, quote: str = '"') -> str:
    """The mapping document. A map without a key has no way to name its rows, so callers leave those out.

    Rows come from each table by name (rr:tableName) or, with *queries*, from a SELECT on it (rr:sqlQuery).
    *quote* is the engine's own identifier quote, which only the queries use: R2RML's column names take '"'.
    """
    mapped = {m.term for m in maps}

    def predicate(m: ClassMap, prop: str) -> str:
        return ", ".join([f"rr:predicate ont:{prop}", *(f"<{iri}>" for iri in m.also.get(prop, []))])

    out = [
        "@prefix rr: <http://www.w3.org/ns/r2rml#> .",
        "@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .",
        f"@prefix ont: <{base}ontology#> .",
        f"@prefix map: <{base}r2rml#> .",
        "",
    ]
    for m in maps:
        # Every part has an IRI, so that each can be looked up and linked to: none is a blank node.
        rows = f"rr:sqlQuery {_long_text(select(m, maps, quote, identifier_case))}" if queries or m.present else f"rr:tableName {_text(m.table)}"
        kind = "rr:R2RMLView" if queries or m.present else "rr:BaseTableOrView"
        subject = f"{base}{m.term}/" + "/".join(_reference(column_name(k, identifier_case)) for k in m.key) + "#this"
        parts, said = [], []
        for prop, column, datatype in m.values:
            # Without rr:datatype a string column gives a plain literal, which is xsd:string, and others their own type.
            typed = "" if datatype in ("", "xsd:string") else f" ; rr:datatype {datatype}"
            node = f"map:{m.term}-{prop.removeprefix(m.term + '_')}"
            parts.append(node)
            said += [f"{node} a rr:PredicateObjectMap ; {predicate(m, prop)} ; rr:objectMap {node}-value .",
                     f"{node}-value a rr:ObjectMap ; rr:column {_text(column_name(column, identifier_case))}{typed} ."]
        for prop, target, columns in m.links:
            if target not in mapped:
                continue
            node = f"map:{m.term}-{prop.removeprefix(m.term + '_')}"
            joins = [f"{node}-join" + (f"-{n}" if n > 1 else "") for n in range(1, len(columns) + 1)]
            parts.append(node)
            said += [f"{node} a rr:PredicateObjectMap ; {predicate(m, prop)} ; rr:objectMap {node}-value .",
                     f"{node}-value a rr:RefObjectMap ; rr:parentTriplesMap map:{target} ; rr:joinCondition {', '.join(joins)} .",
                     *(f"{join} a rr:Join ; rr:child {_text(column_name(child, identifier_case))} ; rr:parent {_text(column_name(parent, identifier_case))} ."
                       for join, (child, parent) in zip(joins, columns))]
        head = [f"map:{m.term} a rr:TriplesMap", f"    rr:logicalTable map:{m.term}-rows", f"    rr:subjectMap map:{m.term}-subject"]
        if parts:
            head.append("    rr:predicateObjectMap " + " ,\n        ".join(parts))
        out += [" ;\n".join(head) + " .", "",
                f"map:{m.term}-rows a {kind} ; {rows} .",
                f"map:{m.term}-subject a rr:SubjectMap ; rr:template {_text(subject)} ; rr:class {', '.join([f'ont:{m.term}', *(f'<{c}>' for c in m.classes)])} .", *said, ""]
    return "\n".join(out)

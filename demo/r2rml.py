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
_RESERVED = frozenset(
    "all and any as asc between by case check column constraint create current_date current_time current_timestamp "
    "default delete desc distinct drop else end exists fetch for foreign from full grant group having in index inner "
    "insert into is join key left like limit not null of offset on option or order outer primary references right "
    "select set table then to top union unique update user using value values view when where with".split()
)


@dataclass
class ClassMap:
    """One table as a class: where its rows are, what identifies them, and what each column says."""

    term: str
    table: str  # as SQL on that engine names it
    key: list[str]
    values: list[tuple[str, str, str]] = field(default_factory=list)  # property, column, xsd datatype
    links: list[tuple[str, str, list[tuple[str, str]]]] = field(default_factory=list)  # property, class, (child, parent) columns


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


def turtle(maps: list[ClassMap], base: str, identifier_case: Any = None) -> str:
    """The mapping document. A map without a key has no way to name its rows, so callers leave those out."""
    mapped = {m.term for m in maps}
    out = [
        "@prefix rr: <http://www.w3.org/ns/r2rml#> .",
        "@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .",
        f"@prefix ont: <{base}ontology#> .",
        f"@prefix map: <{base}r2rml#> .",
        "",
    ]
    for m in maps:
        subject = f"{base}{m.term}/" + "/".join(_reference(column_name(k, identifier_case)) for k in m.key) + "#this"
        parts = [
            f"map:{m.term} a rr:TriplesMap",
            f"    rr:logicalTable [ rr:tableName {_text(m.table)} ]",
            f"    rr:subjectMap [ rr:template {_text(subject)} ; rr:class ont:{m.term} ]",
        ]
        for prop, column, datatype in m.values:
            # Without rr:datatype a string column gives a plain literal, which is xsd:string.
            typed = "" if datatype == "xsd:string" else f" ; rr:datatype {datatype}"
            parts.append(f"    rr:predicateObjectMap [ rr:predicate ont:{prop} ; rr:objectMap [ rr:column {_text(column_name(column, identifier_case))}{typed} ] ]")
        for prop, target, columns in m.links:
            if target not in mapped:
                continue
            joins = " ; ".join(
                f"rr:joinCondition [ rr:child {_text(column_name(child, identifier_case))} ; rr:parent {_text(column_name(parent, identifier_case))} ]"
                for child, parent in columns
            )
            parts.append(f"    rr:predicateObjectMap [ rr:predicate ont:{prop} ; rr:objectMap [ rr:parentTriplesMap map:{target} ; {joins} ] ]")
        out += [" ;\n".join(parts) + " .", ""]
    return "\n".join(out)

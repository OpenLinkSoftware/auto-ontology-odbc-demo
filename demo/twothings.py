"""Tables whose rows describe two things: a company, and the person to contact there.

One class cannot say both. Such tables are spotted by their column names, because the data cannot show it: the
contact depends on the key just as the company does. A split gives the second thing a class, and an IRI made from
the row's own key, so two people of one name are never taken for the same. Nothing here talks to a database.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import naming
import r2rml
from ontologies import Ontology

# The words that begin the columns of each kind of thing, and what one of those columns must be for there to be a thing.
ROLES = {"person": ("contact", "person", "owner", "manager", "representative"), "organization": ("company", "organization", "organisation", "employer")}
NAMING = {"name", "first name", "last name", "full name", ""}
# Columns that either of the two could have.
SHARED = re.compile(r"\b(phone|telephone|mobile|fax|e ?mail|address|street|city|region|state|postal|zip|country|home ?page|web ?site|url)\b")


@dataclass(frozen=True)
class Finding:
    term: str  # the class of the table
    own: str  # what a row is by itself: "person" or "organization"
    own_word: str  # as the columns call it
    part: str  # what else it describes
    word: str
    moved: tuple[str, ...]  # properties of the second thing
    naming: str  # the one of them that names it
    own_naming: str
    unsure: tuple[str, ...]


def _words(name: str) -> str:
    return " ".join(re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name).replace("_", " ").lower().split())


def find(maps: list[r2rml.ClassMap], ontologies: list[Ontology]) -> list[Finding]:
    """The tables that seem to describe two things, if an ontology added here has classes for both."""
    if not any({"person", "organization"} <= {t.label.lower() for t in o.terms.values() if t.kind == "class"} for o in ontologies):
        return []
    out = []
    for m in maps:
        if not m.key or m.is_a:
            continue
        read = naming.columns(m.term, [p.removeprefix(m.term + "_") for p, *_ in m.values])
        names = {p: read[p.removeprefix(m.term + "_")] for p, column, _ in m.values if column not in m.key}
        groups: dict[str, tuple[str, dict[str, str]]] = {}
        for kind, roles in ROLES.items():
            for role in roles:
                mine = {p: n[len(role):].strip() for p, n in names.items() if n == role or n.startswith(role + " ")}
                if any(rest in NAMING for rest in mine.values()) and kind not in groups:
                    groups[kind] = (role, mine)
        usual, plain = naming.usually(m.term), [p for p, n in names.items() if n == "name"]
        own_names = [p for p, n in names.items() if n in ("first name", "last name", "full name")] or (plain if usual == "person" else [])
        if len(groups) == 2:
            # Which one a row is by itself: a person if it has a person's name of its own, else the company.
            own = "person" if own_names or usual == "person" else "organization"
        elif own_names and "organization" in groups:
            own = "person"
        elif plain and "person" in groups and usual in ("organization", "either"):  # a supplier's name, and who to contact there
            own, own_names = "organization", plain
        else:
            continue
        part = "organization" if own == "person" else "person"
        word, mine = groups[part]
        names_it = next(p for p, rest in mine.items() if rest in NAMING)
        own_word = groups[own][0] if own in groups else "person" if own == "person" else "company"
        own_naming = next((p for p, rest in groups[own][1].items() if rest in NAMING), "") if own in groups else own_names[0]
        out.append(Finding(m.term, own, own_word, part, word, tuple(mine), names_it, own_naming,
                           tuple(p for p, n in names.items() if p not in mine and SHARED.search(n))))
    return out


def part_term(term: str, word: str, taken: set[str]) -> str:
    name = term + word.capitalize()
    while name in taken:
        name += "_"
    return name


def split(maps: list[r2rml.ClassMap], turtle: str, finding: Finding, moved: list[str]) -> tuple[list[r2rml.ClassMap], str]:
    """*maps* and the ontology with the second thing apart: its columns moved to a class of its own, linked from the row's."""
    out = list(maps)
    at, m = next((n, m) for n, m in enumerate(out) if m.term == finding.term)
    new = part_term(m.term, finding.word, {x.term for x in maps})
    renamed: dict[str, str] = {}
    values = []
    for prop, column, datatype in m.values:
        if prop in moved:
            rest = prop.removeprefix(m.term + "_")
            short = re.sub(rf"(?i)^{finding.word}_?(?=.)", "", rest) or rest
            renamed[prop] = f"{new}_{short}"
            values.append((renamed[prop], column, datatype))
    link = f"{m.term}_{finding.word}"
    while link in {p for p, *_ in [*m.values, *m.links]} - set(moved):
        link += "_"
    names_it = next(column for prop, column, _ in m.values if prop == finding.naming)
    out[at] = r2rml.ClassMap(m.term, m.table, m.key, [v for v in m.values if v[0] not in moved], [*m.links, (link, new, [(k, k) for k in m.key])], is_a=finding.own)
    out.insert(at + 1, r2rml.ClassMap(new, m.table, m.key, values, is_a=finding.part, present=names_it))

    blocks, moved_blocks = [], []
    for block in turtle.split("\n\n"):
        prop = re.match(r"\s*:(\S+) a ", block)
        if prop and prop[1] in renamed:
            block = block.replace(f":{prop[1]} a ", f":{renamed[prop[1]]} a ", 1).replace(f"rdfs:domain :{m.term} ", f"rdfs:domain :{new} ", 1)
            moved_blocks.append(re.sub(r'rdfs:label "[^"]*"', f'rdfs:label "{renamed[prop[1]].removeprefix(new + "_")}"', block, count=1))
        else:
            blocks.append(block)
    said = [f':{new} a owl:Class ;\n    rdfs:label "{new}"@en ;\n    rdfs:comment "The {finding.word} described in rows of {m.term}"@en .', *moved_blocks,
            f':{link} a owl:ObjectProperty, owl:FunctionalProperty ;\n    rdfs:domain :{m.term} ; rdfs:range :{new} ;\n    rdfs:label "{finding.word}"@en .']
    return out, "\n\n".join([*blocks, *said]) + "\n"


def describe(finding: Finding, **more: Any) -> dict[str, Any]:
    def short(prop: str) -> str:
        return _words(prop.removeprefix(finding.term + "_"))

    return {"term": finding.term, "own": finding.own, "ownWord": finding.own_word, "part": finding.part, "word": finding.word,
            "moved": [{"term": p, "name": short(p)} for p in finding.moved], "unsure": [{"term": p, "name": short(p)} for p in finding.unsure], **more}

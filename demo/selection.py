"""Which tables and views go into the ontology, and what identifies the rows of those with no primary key.

Ingestion reads a whole schema. The selection is made from what it read, before anything is generated, so every
later step sees only what was chosen: the ingest preview, both ontologies, the mapping and what is published.
A key the user chose is added where the catalog keeps the declared ones. Nothing here talks to a database.
"""

from __future__ import annotations

from typing import Any

import pandas as pd

Name = tuple[str, str]  # schema, table


class SelectionError(Exception):
    """A problem the page should show as is."""


def names(data: dict[str, Any]) -> list[Name]:
    return [(t.table_schema, t.table_name) for t in data["tables"].itertuples(index=False)]


def find(data: dict[str, Any], schema: str, name: str) -> Name:
    """The table as ingestion names it. The lookups may give a source's only schema another name, or none."""
    every = names(data)
    if (schema, name) in every:
        return schema, name
    alike = [n for n in every if n[1] == name]
    if len(alike) != 1:
        raise SelectionError(f"{schema + '.' if schema else ''}{name} is not among the tables and views that were read.")
    return alike[0]


def declared(data: dict[str, Any]) -> set[Name]:
    return {(k.table_schema, k.table_name) for k in data["pks"].itertuples(index=False)}


def columns(data: dict[str, Any], table: Name) -> list[dict[str, str]]:
    c = data["columns"]
    mine = c[(c["table_schema"] == table[0]) & (c["table_name"] == table[1])].sort_values("ordinal_position")
    return [{"name": r.column_name, "type": r.data_type} for r in mine.itertuples(index=False)]


def check_key(data: dict[str, Any], table: Name, key: list[str]) -> None:
    if table in declared(data):
        raise SelectionError(f"{table[1]} has a primary key of its own.")
    known = {c["name"] for c in columns(data, table)}
    for column in key:
        if column not in known:
            raise SelectionError(f"{table[1]} has no column called {column}.")


def apply(data: dict[str, Any], picked: set[Name], keys: dict[Name, list[str]]) -> dict[str, Any]:
    """*data* with only the tables in *picked*, or all if there are none, and the chosen *keys* beside the declared ones."""
    out = dict(data)

    def keep(frame: pd.DataFrame, schema: str = "table_schema", name: str = "table_name") -> pd.DataFrame:
        if not picked or not len(frame):
            return frame
        return frame[[pair in picked for pair in zip(frame[schema], frame[name])]].reset_index(drop=True)

    for part in ("tables", "columns", "views", "pks", "fks"):
        if data.get(part) is not None:
            out[part] = keep(data[part])
    out["fks"] = keep(out["fks"], "referenced_schema", "referenced_table")
    chosen = [{"table_schema": t[0], "table_name": t[1], "column_name": c, "ordinal_position": n}
              for t, key in keys.items() if not picked or t in picked for n, c in enumerate(key, 1)]
    if chosen:
        added = pd.DataFrame(chosen).reindex(columns=out["pks"].columns)
        out["pks"] = pd.concat([out["pks"], added], ignore_index=True) if len(out["pks"]) else added
    return out


def left_out(data: dict[str, Any], picked: set[Name]) -> list[dict[str, Any]]:
    """The tables that chosen ones refer to but that were not chosen, so the links to them are missing."""
    every, missing = set(names(data)), {}
    for f in data["fks"].itertuples(index=False):
        child, parent = (f.table_schema, f.table_name), (f.referenced_schema, f.referenced_table)
        if child in picked and parent not in picked and parent in every:
            missing.setdefault(parent, {})[child[1]] = None
    return [{"schema": t[0], "name": t[1], "by": list(by)} for t, by in missing.items()]


def keyless(data: dict[str, Any], picked: set[Name]) -> list[dict[str, Any]]:
    """The chosen tables and views with no primary key, which need one chosen for their rows to be mapped."""
    have = declared(data)
    return [{"schema": t.table_schema, "name": t.table_name, "view": t.table_type != "base table", "columns": columns(data, (t.table_schema, t.table_name))}
            for t in data["tables"].itertuples(index=False)
            if (t.table_schema, t.table_name) not in have and (not picked or (t.table_schema, t.table_name) in picked)]

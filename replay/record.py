#!/usr/bin/env python3
"""Records a run of the demo into recording.json, for the view-only replay.

It talks only to the local demo server (default http://127.0.0.1:8765) and holds no credentials: the server reads
the stored local credential itself when the form says useStored. Run it after connecting the demo to a source.

  python3 record.py [--server http://127.0.0.1:8765] [--dsn NAME] [--catalog Demo] [--plan-file held_plan.json]

Order matters: the held RDF Views plan is read FIRST, because connecting again discards it.
"""
import argparse
import json
import pathlib
import urllib.request

ap = argparse.ArgumentParser()
ap.add_argument("--server", default="http://127.0.0.1:8765")
ap.add_argument("--dsn", default="LocalVirtuoso")
ap.add_argument("--catalog", default="Demo")
ap.add_argument("--plan-file", default="")
ap.add_argument("--out", default=str(pathlib.Path(__file__).with_name("recording.json")))
a = ap.parse_args()


def call(path, body=None):
    if body is None:
        req = urllib.request.Request(a.server + path)
    else:
        req = urllib.request.Request(a.server + path, json.dumps(body).encode(), {"Content-Type": "application/json", "X-Requested-With": "odbc-demo"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.load(r)


def safe(path, body):
    try:
        return call(path, body)
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}


rec = {}
held = call("/api/rdfviews/plan", {})
if not held.get("plan") and a.plan_file:
    held = json.loads(pathlib.Path(a.plan_file).read_text())
rec["plan"] = held.get("plan")
rec["env"] = call("/api/env")
form = {"kind": "dsn", "dsn": a.dsn, "filedsn": "", "driver": "", "attributes": "", "user": "", "password": "", "useStored": True}
rec["catalogs"] = call("/api/catalogs", {"form": form})
rec["connect"] = call("/api/connect", {"form": form, "catalog": a.catalog, "schemas": []})
rec["tables"] = call("/api/tables", {})
rec["table"] = {}
queries = {rec["connect"].get("sampleSql", "")}
for t in rec["tables"]["tables"]:
    d = call("/api/table", {"schema": t["schema"], "name": t["name"]})
    rec["table"]["%s.%s" % (t["schema"], t["name"])] = d
    if d.get("sampleSql"):
        queries.add(d["sampleSql"])
d = rec["env"]["defaults"]
rec["query"] = {}
for sql in sorted(q for q in queries if q):
    rec["query"][sql.strip()] = safe("/api/query", {"sql": sql, "timeout": d.get("timeout", 20), "limit": d.get("limit", 100)})
rec["extract"] = call("/api/extract", {})
rec["ontology"] = call("/api/ontology", {})
pathlib.Path(a.out).write_text(json.dumps(rec))
print("recorded:", {k: (len(v) if hasattr(v, "__len__") else 1) for k, v in rec.items()})

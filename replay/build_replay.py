#!/usr/bin/env python3
"""Builds the view-only replay: the demo's own page, with its /api calls answered from a sanitized recording.

  python3 build_replay.py [--recording recording.json] [--page ../demo/static/index.html] [--out FILE]

Nothing in the output talks to a server. Connect, Prepare and Deploy replay what was recorded; Roll back was never run
on a live server and says so.
"""
import argparse
import json
import pathlib
import re

HERE = pathlib.Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--recording", default=str(HERE / "recording.json"))
ap.add_argument("--page", default=str(HERE.parent / "demo" / "static" / "index.html"))
ap.add_argument("--out", default=str(HERE / "dist" / "auto-ontology-odbc-demo-replay.html"))
a = ap.parse_args()

rec = json.loads(pathlib.Path(a.recording).read_text())

# ---- sanitize: nothing from the recording machine --------------------------------------------------------
DSN = "RecordedVirtuoso"
env = rec["env"]
env["driverManager"].pop("pyodbc_file", None)
env["dsns"] = [{"name": DSN, "driver": "OpenLink Virtuoso ODBC Driver (Unicode)", "scope": "user", "address": "localhost:1111", "local": True, "virtuoso": True}]
env["drivers"] = ["OpenLink Virtuoso ODBC Driver (Unicode)"]
env.setdefault("dialects", [])
env["policy"] = {"allowedDrivers": env["drivers"], "filedsnDirs": [], "dsnAttributes": ["WideAsUTF16"]}
env["storedCredential"] = False
env["defaults"].update({"dsn": DSN, "useStored": False})
text = json.dumps(rec)
text = text.replace("LocalVirtuoso", DSN)
rec = json.loads(text)

# ---- the recorded deployment to demo.openlinksw.com: exactly what the page reported ---------------------
rec["deploy"] = {
    "deployed": False,
    "steps": [
        {"name": "This is a replay", "status": "gap", "detail": "Nothing was sent anywhere. This is the deployment to demo.openlinksw.com as it happened."},
        {"name": "Validate the generated scripts", "status": "ok", "detail": "no unresolved placeholders or empty arguments"},
        {"name": "Load the generated ontology", "status": "ok", "detail": "1 statements ran in the ontology graph"},
        {"name": "Load the SKOS annotations", "status": "ok", "detail": "1 statements ran in the ontology graph"},
        {"name": "Load the concept ontology and its alignment", "status": "ok", "detail": "1 statements ran in the ontology graph"},
        {"name": "Run the RDF View script", "status": "failed", "detail": "statement 20: 42S02 SQ025: The target name is a table"},
    ],
    "verification": {},
}

payload = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
for bad in ("/Users/", "kidehen", "LocalVirtuoso", "Local Virtuoso", "Keychain", "uriburner.com:1113"):
    if bad in payload:
        raise SystemExit("recording still holds %r; refusing to build" % bad)
payload = payload.replace("</", "<\\/").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")

SHIM = r"""<script>
/* View-only replay: the page's /api calls are answered from a recording. Nothing is sent to any server. */
(() => {
  const REC = %PAYLOAD%;
  const norm = (s) => String(s || "").replace(/\s+/g, " ").trim().toLowerCase();
  const queries = new Map(Object.entries(REC.query).map(([k, v]) => [norm(k), v]));
  const reply = (obj, status = 200) => new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json" } });
  const fail = (msg, kind = "Replay", status = 400) => reply({ error: msg, kind }, status);
  const NOT_RECORDED = "This is a replay of a recorded run, so only what was recorded is available: the sample query of each table and the ones listed under the SQL box. Run the demo yourself to try your own SQL.";
  window.fetch = async (path, init) => {
    if (typeof path !== "string" || !path.startsWith("/api/")) return Promise.reject(new Error("blocked in the replay: " + path));
    let body = {};
    try { body = init && init.body ? JSON.parse(init.body) : {}; } catch (_) {}
    await new Promise((r) => setTimeout(r, 160));   // a little latency so the busy states are visible
    switch (path) {
      case "/api/env": return reply(REC.env);
      case "/api/catalogs": return reply(REC.catalogs);
      case "/api/connect": return reply(REC.connect);
      // The object lookups, answered from the one catalog recorded.
      case "/api/open": return reply({ url: REC.connect.url, dbms: REC.connect.dbms, dialect: REC.connect.dialect, catalogs: REC.catalogs.catalogs, home: REC.connect.catalog, user: "" });
      case "/api/schemas": return body.catalog === REC.connect.catalog ? reply({ schemas: REC.connect.schemasAvailable, none: false }) : fail(NOT_RECORDED);
      case "/api/objects": {
        if (body.procedures) return fail("Procedures were not recorded.");
        const of = (table) => REC.tables.tables.filter((t) => (body.schema === "%" || t.schema === body.schema) && (t.type === "base table") === table)
          .map((t) => ({ catalog: REC.connect.catalog, schema: t.schema, name: t.name }));
        return reply({ tables: of(true), views: of(false), hidden: 0 });
      }
      case "/api/object": {
        const t = REC.table[body.schema + "." + body.name]; if (!t) return fail(NOT_RECORDED);
        const rows = (list) => ({ rows: list });
        return reply({ qualified: t.qualified, sampleSql: t.sampleSql,
          structure: rows(t.columns.map((c, i) => ({ "#": i + 1, Column: c.name, Type: c.type, Null: c.nullable === false ? "NOT NULL" : c.nullable ? "yes" : "?" }))),
          primaryKeys: rows(t.columns.filter((c) => c.pk).map((c, i) => ({ "#": i + 1, Column: c.name }))),
          foreignKeys: rows(t.columns.filter((c) => c.fk).map((c) => ({ Column: c.name, References: c.fk }))),
          referencedBy: rows(t.referencedBy.map((r) => ({ "Referenced by": r }))) });
      }
      case "/api/definition": { const t = REC.table[body.schema + "." + body.name]; return reply({ definition: t ? t.viewDefinition : null }); }
      case "/api/tables": return reply(REC.tables);
      case "/api/table": { const t = REC.table[body.schema + "." + body.name]; return t ? reply(t) : fail(NOT_RECORDED); }
      case "/api/query": { const q = queries.get(norm(body.sql)); return q ? reply(q) : fail(NOT_RECORDED); }
      case "/api/extract": return reply(REC.extract);
      case "/api/ontology": return reply(REC.ontology);
      case "/api/rdfviews/plan": return reply({ plan: REC.plan, deployed: false });
      case "/api/rdfviews/prepare": return reply(REC.plan);
      case "/api/rdfviews/deploy": return reply(REC.deploy);
      case "/api/rdfviews/rollback": return fail("Roll back was never run against a live server, so there is no recording of it.");
      default: return fail("Not available in the replay: " + path);
    }
  };
  document.addEventListener("DOMContentLoaded", () => {
    const sql = document.getElementById("sql"); if (!sql) return;
    const note = document.getElementById("sqlDialectNote");
    const ex = [...queries.keys()].length;
    if (note) note.title = ex + " recorded queries";
  });
})();
</script>"""

BANNER = """<div id="replayBanner" role="note" style="position:sticky;top:0;z-index:50;background:#fff7e6;color:#5b3a00;border-bottom:2px solid #f0b429;padding:10px 16px;font:500 14px/1.45 Inter,system-ui,sans-serif">
<b>View-only replay of a recorded run.</b> Nothing on this page connects to a database or a server, and nothing you type is sent anywhere.
Connect, Prepare and Deploy replay what was recorded: the Demo catalog of a local Virtuoso, and the deployment to demo.openlinksw.com as it happened,
which stopped at a failed step. To try your own data sources, run the demo yourself. Part of the collection <a href="auto-ontology-odbc-connector-what-why-how-claude_sonnet_5_5-1.html" target="_blank" rel="noopener noreferrer">Any database with an ODBC driver can now feed Auto-Ontology</a>.</div>"""

page = pathlib.Path(a.page).read_text()
i = page.index("<script>")
page = page[:i] + SHIM.replace("%PAYLOAD%", payload) + "\n" + page[i:]
page = page.replace("<body>", "<body>\n" + BANNER, 1)
page = re.sub(r"<title>[^<]*</title>", "<title>Auto-Ontology on ODBC: demo (view-only replay)</title>", page, count=1)
out = pathlib.Path(a.out)
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(page)
print("wrote", out, round(len(page) / 1024), "KB;", len(rec["table"]), "tables;", len(rec["query"]), "recorded queries")

# Auto-Ontology ODBC demo

A local web app that drives the `odbc://` connector for [Auto-Ontology](https://github.com/NVIDIA/auto-ontology)
end to end: connect through any ODBC DSN or driver, browse the catalog, run read-only SQL, preview the ingest, draft an
ontology (Ossie and RDF), and generate and deploy RDF Views to a Linked Data server.

It is a stdlib HTTP server bound to `127.0.0.1:8765` with one static page. It needs Auto-Ontology's ODBC connector (in
its `main` branch since [#1029](https://github.com/NVIDIA/auto-ontology/pull/1029), as the `odbc` extra), an ODBC driver manager (unixODBC or iODBC), and your DBMS's ODBC driver.
The connector itself, and its documentation, are in that repository; this repository holds only the demo.

> **Status.** Prepare (no writes) was run end to end against a local Virtuoso. Deploy was run once against a public
> Virtuoso server and stopped part way (see "Status of testing" below); Roll back has never been run against a live
> server. Treat Deploy and Roll back as unproven, and read every script on the page before deploying.

## Setup

1. Get the connector: clone [Auto-Ontology](https://github.com/NVIDIA/auto-ontology), install it with the `odbc` extra
   (`uv sync --extra odbc`), and note the path of that environment's `python`.
2. Optional, macOS with iODBC: build a pyodbc linked against iODBC with `PY=<that python> scripts/build_pyodbc_iodbc.sh`
   and point `IODBC_PYODBC` at its output.
3. Run it:

   ```bash
   ODBC_DEMO_PYTHON=<that python> PORT=8765 ./demo/run_iodbc.sh     # then open http://localhost:8765/
   ```

   `run_iodbc.sh` sets `ODBC_APP_UNICODE_TYPE=utf16`, the iODBC driver-manager setting the connector deliberately does not
   configure, and the connection policy below. Edit it for unixODBC.
4. Optional: to offer a locally stored DBA password for sources on localhost, set `ODBC_DEMO_KEYCHAIN_SERVICE` to the
   name of a macOS Keychain item (account = your user name). It is off by default, is read on the server, never reaches
   the page, and is never used for another host.

Tests: `<that python> -m pytest demo/tests -q`.

### Connection policy

The connector only connects through what its deployment approves. A plain DSN always works; the rest is refused unless
listed in these environment variables, which are read when the demo starts:

| Variable | Approves | `run_iodbc.sh` default |
|---|---|---|
| `ODBC_ALLOWED_DRIVERS` | Drivers for direct (DSN-less) connections, by registered name, comma-separated | `OpenLink Virtuoso ODBC Driver (Unicode)` |
| `ODBC_DSN_ATTRIBUTES` | Attributes a DSN or File DSN connection may add, comma-separated | `WideAsUTF16` |
| `ODBC_FILEDSN_DIRS` | Folders File DSNs may be read from | none |

Setting a variable replaces its default, and setting it to an empty string approves nothing. *Generate RDF Views* connects
to its destination with a driver unless you pick a DSN there, so it needs that driver approved. List only attributes that
cannot redirect a connection: approving `Host` or `Server` would let a DSN's stored password be sent to another machine.
The page shows what is approved. For example:

```bash
ODBC_FILEDSN_DIRS="$HOME/dsn" ODBC_ALLOWED_DRIVERS="OpenLink Virtuoso ODBC Driver (Unicode),PostgreSQL Unicode" \
  ODBC_DEMO_PYTHON=<that python> ./demo/run_iodbc.sh
```

## Interactive demo (iODBC)

The app in `demo/` is a stdlib HTTP server bound to `127.0.0.1:8765`, with one static page.
See Setup above for how to start it.

- **Connect** by User or System DSN, File DSN or a direct driver connection. A DSN whose driver holds the login on its server
  (OpenLink Multi-Tier) needs no user or password.
- **Objects.** Choose a catalog (qualifier) and the schemas in it are looked up; choose a
  schema and its tables, views and procedures are. `%`, ODBC's wildcard, means all at any
  level, and the Object box takes part of a name or a pattern such as `Order%`. A part the
  source does not have (catalogs on Oracle, schemas on SQLite) is left out. An object shows
  its structure, keys, sample rows and, for a view, its text where the engine offers it; a
  procedure shows its parameters. Choosing `%` for the schema on a large database such as
  Oracle can time out.
- **SQL, Ingest preview.** SQL is read-only (checked with sqlglot and a statement guard).
  The ingest preview and the draft ontology read the catalog and schema chosen, through the
  connector's `extract_tabular_db_data`. On Oracle through OpenLink Multi-Tier that times out
  until [#1254](https://github.com/NVIDIA/auto-ontology/pull/1254) is in the connector; the
  lookups and SQL do not depend on it.
- **Draft ontology** has two views. *1 · Ossie Ontology* is what Auto-Ontology stores
  (relational rows in its PostgreSQL database, exchanged as Ossie YAML). *2 · RDF
  Ontology* is **not** stored by Auto-Ontology: the demo generates it on demand, as an
  enhancement, by translating the Ossie ontology. If that fails it falls back to a
  sketch derived from the ODBC catalog and says so.
- The Ossie documents come from the real converter, run over a native document built
  from the ODBC catalog with placeholder terms. Tables whose primary key includes a
  foreign-key column (for example `Order_Details`) get no terms, because the converter
  recurses on them; the page says which.

## View-only replay

`replay/record.py` records a run of the demo server into `recording.json`, and `replay/build_replay.py` builds a single
page from it that replays the run without connecting to anything. Recordings hold data from the source they were made
against, so they are not in this repository; check a built page before sharing it.

## Generate RDF Views (demo)

On the RDF view, *Generate RDF Views* runs the Virtuoso RDF Views pipeline against a
destination server chosen in the page (demo.openlinksw.com, vec.demo.openlinksw.com or
another host). The connection is SQL over ODBC with a user and password typed into the
page and held in memory for the session. The optional stored local credential (see Setup) is only used for
sources that resolve to localhost, and is never sent to the page.

1. **Prepare (no writes).** The server's own generators (`OAI.DBA.RDFVIEW_ONTOLOGY_FROM_TABLES`,
   `RDFVIEW_FROM_TABLES`, `RDFVIEW_GENERATE_DATA_RULES`) produce the ontology, the view
   script and the rewrite rules. The page shows the IRI patterns, collisions, what
   deploying would change, a modeling review, and each script exactly as it will run.
   IRIs use the server's own `URIQA DefaultHost`; the scheme stays as generated.
2. **Deploy (gated).** Disabled until both approvals are ticked and the destination
   host is typed; the server re-checks the plan id, host and approvals. Order: ontology
   graph, SKOS annotations, RDF concept ontology with alignment, view script, rewrite
   rules, audit, entity sample, dereference check. It stops at the first failure.
3. **Roll back** runs the drop script, clears the graph and removes the two virtual
   directories. It leaves the rewrite-rule lists and the SQL views the view script
   created in the source schema.

The generators need the HTTP layer's identity, so over plain ODBC the page sets it
with `connection_set('SPARQLUserId', ...)` from the typed SQL user. Results longer
than 2047 characters are read back as base64 chunks and long scripts are sent in
chunks, because of how the driver describes string results and long parameters.

What is not automated: discovery of and alignment to external vocabularies, OWL
characteristics beyond functional and key, and converting columns that name a thing
into object properties (the page lists candidates). SKOS labels are generated
mechanically. `RDFVIEW_SYNC_TO_PHYSICAL_STORE` is not called. Generated names such as
`Order_Details` or `has_customers` break UpperCamelCase/lowerCamelCase and are deployed
as generated; the concept ontology uses conforming names.

**Status of testing.** Prepare was run end to end against a local Virtuoso (14
`Demo.demo` tables, segment `odbcdemo`: no collisions; 15 quad maps, 19 IRI classes,
15 SQL views; 108 concept terms, 100 aligned). Deploy was then run from the page
against demo.openlinksw.com (through an SSH tunnel to the SQL port, as the user) on
2026-12-12, for the same 14 tables and segment `odbcdemo`. It **stopped part way**:
the ontology, SKOS annotations and concept ontology loaded (2,207 triples in
`http://demo.openlinksw.com/schemas/odbcdemo/`), and the view script ran far enough to
create the quad maps and IRI classes (the view graph `http://demo.openlinksw.com/odbcdemo#`
then returned 64,386 triples across 16 types) and the SQL view `Demo.demo.odbcdemo__Total`,
but the page reported `statement 20: 42S02 SQ025: The target name is a table` and
skipped the later steps. The cause was not established; the failing statement looks to be
`drop view "Demo"."demo"."odbcdemo__Total"`, which the generated script issues before
creating the view, and the server's script runner continued past it. The deploy code still
treats any failed statement as a stop, so it will report the same failure on a first run.
The rewrite rules were then applied separately, on top of that partial deploy, from the
generated rules script. Two faults in the generated rules were found and corrected (the
page now applies the same corrections, `fix_rules`):
- Rules that rewrite to `/sparql?query=` lose the query, because the server answers
  `/sparql` with a 301 to `/sparql/` that drops the query string; Turtle requests got a 406.
  `/sparql/?query=` works.
- The ontology rule described from `.../schemas/<segment>#`, but the ontology is loaded
  into `.../schemas/<segment>/`, so ontology terms described as empty.
After the corrected rules, entity IRIs (customers, orders, products) and an ontology term
returned 200 for `text/turtle` and `application/rdf+xml` directly, and for `text/html` by a
303 to the describe page. That check was done with curl, not through the page's own
dereference step, which has not been run against this server. Roll back has not been run
against a live server. The page's Prepare was not run against this server before the
deploy; read-only checks through isql were (host `demo.openlinksw.com`, no SSL port, 14 tables,
no collisions, 14 classes and 19 IRI classes from the generators). Through a tunnel,
enter `localhost` and the tunnel port as host and port; the minted IRIs use the server's
`DefaultHost`, and the host to type for the deploy confirmation is that name.

## Usage examples: from ODBC tables to a Linked Data deployment

These follow the run made against demo.openlinksw.com on 2026-12-12 (14 `Demo.demo`
tables, IRI path segment `odbcdemo`). Read "Status of testing" above first: that deploy
stopped part way, and the rewrite rules were applied separately.

**1. Connect the source and look at the ontology.**

```bash
ODBC_DEMO_PYTHON=<python> PORT=8765 ./demo/run_iodbc.sh   # then open http://localhost:8765/
```

Choose a DSN (or a File DSN or a direct driver connection), load the catalogs, pick the
qualifier (`Demo`) and connect. *Draft ontology* → *2 · RDF Ontology* shows the RDF ontology
generated from the Ossie ontology; *Generate RDF Views* opens the deployment panel.

**2. Prepare against the destination (writes nothing).** Reaching a server only through
an SSH tunnel to its SQL port:

```bash
ssh -N -L 21118:localhost:21118 demo.openlinksw.com
```

In the panel set host `localhost`, port `21118`, catalog `Demo`, an IRI path segment
(`odbcdemo`), your SQL user, type the password, tick the tables and press *Prepare*.
Check the IRI table, the collision list and "What deploying will change" before going on.
The same checks can be made read-only with `isql localhost:21118 <user>` (server
identity, `SELECT cfg_item_value(virtuoso_ini_path(), 'URIQA', 'DefaultHost')`, that the
tables exist, that no `/odbcdemo` virtual directory, rewrite rule, quad map or graph
exists).

**3. Deploy.** Tick both approvals, type the destination host (the server's
`DefaultHost`, not `localhost`) and press *Deploy*. Review each step's result; the deploy
stops at the first failed step. If it does, inspect what was applied before retrying or
rolling back (see Status of testing).

**4. Explore the generated graph with SPARQL.** Types in the view graph with a sample
entity and a count each (HTML results; the CSV form is below):

http://demo.openlinksw.com/sparql/?default-graph-uri=&query=SELECT%20%3Ftype%20%28SAMPLE%28%3Fentity%29%20AS%20%3FsampleEntity%29%20%28COUNT%28%3Fentity%29%20AS%20%3FentityCount%29%0AFROM%20%3Chttp%3A%2F%2Fdemo.openlinksw.com%2Fodbcdemo%23%3E%0AWHERE%20%7B%20%3Fentity%20a%20%3Ftype%20%7D%0AGROUP%20BY%20%3Ftype%0AORDER%20BY%20DESC%28%3FentityCount%29&format=text%2Fhtml&timeout=30000

CSV: http://demo.openlinksw.com/sparql/?default-graph-uri=&query=SELECT%20%3Ftype%20%28SAMPLE%28%3Fentity%29%20AS%20%3FsampleEntity%29%20%28COUNT%28%3Fentity%29%20AS%20%3FentityCount%29%0AFROM%20%3Chttp%3A%2F%2Fdemo.openlinksw.com%2Fodbcdemo%23%3E%0AWHERE%20%7B%20%3Fentity%20a%20%3Ftype%20%7D%0AGROUP%20BY%20%3Ftype%0AORDER%20BY%20DESC%28%3FentityCount%29&format=text%2Fcsv&timeout=30000

```sparql
SELECT ?type (SAMPLE(?entity) AS ?sampleEntity) (COUNT(?entity) AS ?entityCount)
FROM <http://demo.openlinksw.com/odbcdemo#>
WHERE { ?entity a ?type }
GROUP BY ?type
ORDER BY DESC(?entityCount)
```

Build the URL for another server or graph by URL-encoding the query into
`http(s)://<host>/sparql/?query=...&format=text%2Fhtml`. Use `/sparql/` with the trailing
slash: `/sparql` is answered with a 301 to `/sparql/` that drops the query string.

**5. Dereference the IRIs.** Entity and ontology IRIs are served through the rewrite rules
by content negotiation (use the IRI without its `#this` fragment, as a client does):

```bash
curl -s -L -H "Accept: text/turtle" \
  http://demo.openlinksw.com/odbcdemo/customers/CustomerID/ALFKI
curl -s -L -H "Accept: application/rdf+xml" \
  http://demo.openlinksw.com/odbcdemo/orders/OrderID/10643
curl -s -L -H "Accept: text/turtle" \
  http://demo.openlinksw.com/schemas/odbcdemo/Customers
```

`text/html` is redirected (303) to the server's describe page. On 2026-12-12 these
returned 200 for Turtle and RDF/XML after the rule corrections described above.

**6. Roll back** removes the quad maps and IRI classes, clears the ontology graph and
removes the two virtual directories. It leaves the rewrite-rule lists, and the SQL views
the view script created in the source schema (`Demo.demo.odbcdemo__Total`). Rollback has not
been run against a live server.

## License

Copyright 2026 OpenLink Software. Licensed under the [Apache License, Version 2.0](LICENSE).

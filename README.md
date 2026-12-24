# Auto-Ontology ODBC demo

A local web app that drives the `odbc://` connector for [Auto-Ontology](https://github.com/NVIDIA/auto-ontology)
end to end: connect through any ODBC DSN or driver, browse the catalog, run read-only SQL, preview the ingest, draft an
ontology (Ossie and RDF), and write an R2RML mapping from the tables to it.

It is a stdlib HTTP server bound to `127.0.0.1:8765` with one static page. It needs Auto-Ontology's ODBC connector (in
its `main` branch since [#1029](https://github.com/NVIDIA/auto-ontology/pull/1029), as the `odbc` extra), an ODBC driver manager (unixODBC or iODBC), and your DBMS's ODBC driver.
The connector itself, and its documentation, are in that repository; this repository holds only the demo.

## Setup

1. Get the connector: clone [Auto-Ontology](https://github.com/NVIDIA/auto-ontology), install it with the `odbc` extra
   (`uv sync --extra odbc`), and note the path of that environment's `python`. Add rdflib, which the demo uses to read
   ontologies: `uv pip install --python <that python> "rdflib>=7"`.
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

Setting a variable replaces its default, and setting it to an empty string approves nothing. List only attributes that
cannot redirect a connection: approving `Host` or `Server` would let a DSN's stored password be sent to another machine.
The page shows what is approved. For example:

```bash
ODBC_FILEDSN_DIRS="$HOME/dsn" ODBC_ALLOWED_DRIVERS="OpenLink Virtuoso ODBC Driver (Unicode),PostgreSQL Unicode" \
  ODBC_DEMO_PYTHON=<that python> ./demo/run_iodbc.sh
```

## Interactive demo (iODBC)

The page is one path of five steps: **Connect, Choose, Draft, Cross-reference, Publish**, whatever
database the tables are in. Each has one main button, and any step can be returned to. **Detail**, at the top right, sets how much is shown:

| Level | Shows |
|---|---|
| Guided | One plain question at a time, with real rows and a summary of what the data describes |
| Detailed | Also the matches and their reasons, SQL, the ingest preview, the documents and inference choices |
| Technical | Also driver settings, the quad maps, what is and is not stored, and editing (see below) |

The level changes what is shown, never what is done, and is remembered. A card can be opened in full at any level. Whatever
needs a decision, such as making tables public, is shown at every level.

**Some sources are asked differently** (`demo/sources.py`). ODBC's catalog functions always come first; these are exceptions for faults and
costs that were met. The schema chosen is asked for by name, as listing everything takes minutes on SQL Server and may never end on Oracle
(with "% (all)", Oracle's own schemas are left out). Where a driver fails, the engine answers in SQL: SQLite for columns (OpenLink's 9.0 driver),
MySQL for the keys and columns of tables whose names need quotes, and PostgreSQL for long view definitions, in pieces. Tables and columns named like
one of Virtuoso's own words, such as `returns`, are quoted in the mapping.

**Cancel anything that takes too long** by clicking its throbber, the turning ring with a cross in it. Reading stops at once where the ODBC
driver can cut a statement short. Where it cannot, the work stops before its next statement, and the page stops waiting after five
seconds. Informix's driver, for one, may let a single heavy query run to its end. Virtuoso's is never asked, because 08.03's ends the whole
process if a statement is cancelled from another thread. Publishing and attaching stop between steps: what had been made is
removed again, and tables attached so far stay and can be detached. Once an earlier version is being taken down, or a removal or repair
has begun, it is too late, and the page says so.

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
- **Choosing tables and views.** Tick them in the list of objects; **Tick all listed** takes everything the Object box
  matches, such as `Order%`. With none ticked, all are used. The choice covers the ingest preview, both ontologies, the
  mapping and what is published. **What goes in**, above the preview and the ontology, names the tables that chosen ones refer
  to but you left out, and can add them.
- **Looking at what you ticked.** **Object**, **SQL**, or both together, open on the ticked items, with a bar to switch between
  them. Those that foreign keys link also get one joined query for each linked group. It follows links from a table to those it
  refers to, never back, so no row is repeated by another table's; a second table that refers to the same one is left on its
  own. Links are looked up for the first 20 items.
- **Views, and tables without a primary key.** Under **What goes in**, choose the columns that identify a row. The demo asks
  the source whether they do: columns whose values repeat are refused, and rows with no value there are left out. A check
  that takes over 10 seconds is given up, and the page says so. A key seen to be unique today is not guaranteed to stay so.
- **SQL, Ingest preview.** SQL is read-only (checked with sqlglot and a statement guard).
  The ingest preview and the draft ontology read the catalog and schema chosen, through the
  connector's `extract_tabular_db_data`. On Oracle through OpenLink Multi-Tier that times out
  until [#1254](https://github.com/NVIDIA/auto-ontology/pull/1254) is in the connector; the
  lookups and SQL do not depend on it.
- **Ingest stages not run.** After reading the catalog, ingestion writes it to a relational and vector store. Auto-Ontology
  currently uses PostgreSQL with pgvector. Virtuoso, reached through ODBC, could fill the same role with its
  [native vector index](https://www.openlinksw.com/virtuoso/docs/vector-index/), live at
  [vec.demo.openlinksw.com](https://vec.demo.openlinksw.com/sparql). A Virtuoso vector store for Auto-Ontology is on
  [a branch of OpenLink's fork](https://github.com/OpenLinkSoftware/auto-ontology/tree/feat/virtuoso-vector-store), not in
  Auto-Ontology itself.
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

## The ontology's terms

Every class and property the demo makes has a readable label, a description that names the table and column it comes from,
`skos:prefLabel` and `skos:definition` beside them, and `rdfs:isDefinedBy` the ontology. Properties have a domain and a range, and a
link between two different kinds of thing is declared asymmetric and irreflexive. The ontology (`<base>ontology#`) is an entity
apart from the document that holds it (`<base>ontology`), each with a name of its own. With shared ontologies added, a term that has
no match in them says that it was compared.

Nothing the demo generates has a blank node: the parts of the mapping, the rules, and the lists behind `owl:hasKey` all have IRIs, so each
can be looked up and linked to. An edited document that has some is pointed out.

What still wants a person: a column whose value names a thing, such as `Country`, is a plain value here and not a link to one.

## R2RML mapping

The RDF Ontology tab has two documents: the ontology, and an [R2RML](https://www.w3.org/TR/r2rml/) mapping, the W3C's
language for describing relational tables as RDF. The mapping ties the tables of the chosen catalog and schema to the
ontology's own terms, so any R2RML processor that can reach the database can produce or query the data as RDF. The demo
does not load them anywhere by itself; for Virtuoso it can, when asked (see "RDF Views in Virtuoso").

- **Base IRI.** Both documents name everything under one address. It starts as a placeholder at `example.com`, and moves to
  a folder on the Virtuoso server once that is known, which can then serve it. Set your own before publishing. A row of `Orders` becomes `<base>Orders/10248#this`, and a term `<base>ontology#Orders`.
- **Table or SQL query.** R2RML can bind a class to a table by name (`rr:tableName`) or to a query (`rr:sqlQuery`), and the
  page writes either. The two say the same thing about the same rows. The queries select the columns the mapping uses, in
  the database's own SQL, and are a starting point for filtering, joining or computing: keep the column names the mapping
  refers to.
- **What is mapped.** Every table with a primary key: its class, its columns with their datatypes, and its foreign keys as
  joins. Tables whose key includes a foreign key, such as `Order_Details`, which the Ossie converter cannot take, are added
  to the ontology by the same naming rules.
- **What is not.** Tables and views without a primary key, unless you choose the columns that identify their rows, and columns the ontology has no
  property for (long text and binary types). The page lists both.
- **Foreign keys of several columns.** ODBC results here do not say which columns belong together. Columns that together
  cover the whole primary key of the table they refer to are joined as one key, others one by one.

**Tested** by running the mapping of the SQLite Chinook database through [Morph-KGC](https://github.com/morph-kgc/morph-kgc),
an independent R2RML processor: every table gave one
instance per row, and every mapped column one value per non-null cell. The table and SQL query bindings gave identical
triples. For Virtuoso, SQL Server, Oracle, PostgreSQL and Informix the mapping was checked against the catalog and the
ontology, but not run through a processor. There the generated queries were run through ODBC instead: all of them returned
the columns the mapping needs on Virtuoso, SQL Server, Oracle and PostgreSQL. On Informix 11 of 12 did;
the other reads a long text column on which the driver lost its connection. Three of the 11 read `MONEY` columns, which
needs [#1254](https://github.com/NVIDIA/auto-ontology/pull/1254) in the connector. No MySQL mapping has been tested.

## Cross-referencing shared ontologies

The **Cross-reference** step takes an ontology's prefix, such as `foaf`, or its IRI,
such as `http://xmlns.com/foaf/0.1/`. Matches from [prefix.cc](http://prefix.cc/) are shown as you type, by prefix or by part of the
IRI. The demo fetches that site's list once and searches it locally, so what you type is not sent there; an IRI works without
it. The demo server reads the ontology (Turtle, RDF/XML, N3 or N-Triples, over http or https), lists its
classes and properties, and suggests matches, at most one in each ontology for a term. Nothing is used until you press **Use
these** or go on to the next step. **Cross-references**, among the documents under Draft, then shows the result as RDF.

A shared name is not enough for a suggestion. The demo first works out what a table's rows are, from its name or its columns:
`last_name`, `first_name` and `birth_date` make a row of `Employees` a `schema:Person`. It then suggests only properties the
ontology says apply to that class, so `title` becomes `schema:jobTitle` and not `schema:title`, which is for job postings. A
short list covers names that mislead without the ontology saying so, such as `foaf:title` (Mr, Mrs, Dr). Where a term of like
name does not suit, the reason is given.

| Your term... | Class | Property | Used for inference |
|---|---|---|---|
| is a kind of | `rdfs:subClassOf` | `rdfs:subPropertyOf` | yes |
| is the same as | `owl:equivalentClass` | `owl:equivalentProperty` | yes |
| is the inverse of (links only) | | `owl:inverseOf` | yes |
| is close to | `skos:closeMatch` | `skos:closeMatch` | no |

The demo checks that an ontology you added declares the term, and that it is of the right kind. Whether it *means* the same is
for you to judge; a shared name is only a hint.

The cross-references also say how the shared terms relate to each other. Where an ontology states that one of its classes or properties is
equivalent to one of another that is loaded, as Schema.org and FOAF both do for `Person`, that is repeated. Two classes of the same name that
were chosen for one class, but that no ontology relates, such as `schema:Organization` and `foaf:Organization`, are taken to be equivalent, under a
comment that says so; to avoid it, use only one of them. Each shared term is declared, with its label and where it is defined, so that the
document can be reasoned over by itself. The inference rules follow equivalents too.

### Tables that describe two things

Each row of `Customers` is a company and a person to contact there, and one class cannot be both. With an ontology added that has
classes for people and organizations, such as FOAF or Schema.org, the step points such tables out and shows a real row. It goes by
column names (`ContactName` beside `CompanyName`), as the data cannot show it. The names are first read as plain words, so it works
the same for any source: Informix's `fname`, `lname` and `company`, run-together names such as `contactname`, and names with a code in
front such as TPC-H's `C_NAME` all count. The suggested matches use the same reading, so `lname` is offered `schema:familyName`. The table's
name helps where the columns do not say enough: a supplier's `name` is a company's. Nothing changes unless you choose **Keep them as two**. Without an
answer, **Next** stops once to ask, for all such tables together, as their contacts would otherwise go unmatched. If split:

- The contact's columns move to a class of its own, `:CustomersContact`, linked by `:Customers_contact`. At the Detailed level you can
  move others with them, such as `Phone`; otherwise they stay with the company.
- A contact is named from the row's own key, `CustomersContact/ALFKI#this`. Two rows with the same contact name are kept as two
  people. Rows without one get none.
- Whether the contact works for the company (`schema:employee`), or the person for the one named (`schema:worksFor`), is asked, not
  assumed.

It works the other way too, for people whose rows name their company. It appears in the RDF ontology, mapping, rules and RDF Views; the
Ossie documents keep one term for a table.

Rows can then be found by the shared terms in one of two ways:

- **Write both terms in the R2RML mapping.** `:Orders` rows are also `schema:Order` rows. Standard R2RML, for any source and
  every query. It cannot express an inverse, and does not include what the shared ontology says is above a term.
- **Keep the mapping to your own terms, and infer the shared ones.** **Inference rules** shows the rules made from the
  cross-references, as Virtuoso macros, SPIN or SHACL. They follow inverses and the shared ontology's hierarchy, so an Order is
  found as a `schema:Thing` too.

## Editing by hand

At the Technical level, under **The documents**, the ontology, the R2RML mapping, the cross-references and the inference rules can
be edited, or replaced with a file. An edit is checked first, and an error names its line and leaves your text in place:

- **Mapping.** Every table, query and column must exist in the source, each `rr:sqlQuery` must be a single `SELECT`, and Virtuoso is
  asked to compile it without creating anything. A query must name tables in full (`Demo.demo.Orders`) on Virtuoso. The tables that
  publishing would expose are read from the edited mapping itself, so the warning about public data stays right; a query whose
  tables cannot be told is refused.
- **Cross-references** go back into the matches of the Cross-reference step. Comments are not kept.
- **Macro rules** may hold only macro definitions. SPIN and SHACL are checked for valid Turtle, and compiled when you publish.
- **Ontology.** Terms the mapping uses but the ontology does not describe are pointed out.

An edit is never overwritten. If you then choose other tables or another base IRI, and the demo would write the document
differently, it says so at every level and waits for you to keep yours, take the new one or merge the two. Edits last until you
connect again; download what you want to keep. The Ossie documents and the quad maps cannot be edited: Virtuoso makes the quad maps
from the mapping.

## RDF Views in Virtuoso

**Publish the RDF Views** turns the mapping into RDF Views (quad maps) in a Virtuoso server. Rows stay in their tables and are
read live. The source may be that server itself, or any other database that it can reach; see the next section.

1. **Review.** Virtuoso compiles the mapping and the page shows the quad maps, the three graphs that would be added, and any
   table the public SPARQL account cannot read yet. Nothing has been changed at this point.
2. **Publish.** Loads the mapping and the ontology, creates the quad maps, and adds the virtual directories and rewrite
   rules that make every IRI answer. If a step fails, what was made is removed again.
3. **Check.** One row and one ontology term are fetched over HTTP: a program must get RDF that describes them, and a browser
   a `303` to a page about them. If inference rules were made, up to three questions in shared terms are asked too, with and
   without the rules, and compared with the same questions in your own terms.
4. **Replace, or keep both.** If an earlier version is published at the same base IRI, the page says whether it is up to date and
   offers two ways on. **Replace the published view** names the view and its quad map, lets you save its definition, and needs a tick.
   **Keep it, and publish this one under another name** takes a new name, which gives a new base IRI, and leaves the old one as it is.
   When replacing, the new quad maps are first created under another name and dropped again; only if Virtuoso takes them
   is the old version removed and the new one published. In between, for some seconds, the IRIs do not answer.
5. **Look closer.** **Show the technical details** opens a panel with the published views as they are on the server, what was done, and
   how the IRIs answered; the same link closes it. It starts closed at the Guided level and open at the others.
6. **Remove.** Takes away everything publishing made, and only that. It works in a later session too, given the base IRI.

- **The terms are described beside the rows.** The ontology goes into its own graph and into the graph of the views, because a page
  about a row links to its class in that same graph. For this the quad maps are made without Virtuoso's `option (exclusive)`, which
  hides stored triples in a view's graph.
- **Virtuoso's record of its views is checked** before and after publishing, replacing and removing, with its own audit
  (`RDF_AUDIT_METADATA`, level 1). If the record is damaged, as a crash can leave it, every quad map statement fails, so nothing is
  changed and the page offers a repair. When only left-over pieces are damaged, which no quad map leads to, the repair copies them to a graph
  `urn:auto-ontology-odbc-demo:metadata-copy:…` and takes them out; Virtuoso 08.03.3335 mends those at none of its audit levels. Otherwise
  Virtuoso's own repair, level 2, is offered, after a backup. **Check Virtuoso's metadata**, in the technical details, does the check alone.
- **It can make data public.** The tables must be readable by the SPARQL account, so anyone who can reach the server's
  `/sparql` can then read them. The page lists the tables and asks first. Removing takes back only what was granted here.
- **The base IRI must be on that server,** with a folder of its own. Existing graphs and virtual directories are never
  overwritten.
- **What it needs.** A DBA account, and a Virtuoso build with `DB.DBA.R2RML_DEREF_RULES`. Tables of other databases are
  attached to Virtuoso first, as described below.
- **Attached tables that Virtuoso takes to be empty are refused.** Virtuoso 08.03.3335 can crash, taking the whole server down, when views
  of a table in another database are joined and it has 0 or 1 rows recorded for that table. The check is made on review and again on
  publishing. It goes by what Virtuoso has recorded, not what the table holds: for SQLite it records 0 for every table, so tables
  attached from SQLite cannot be published for now. Leave them out, or copy them into Virtuoso. Views that are already published are not
  touched, but the page says so and offers to remove them. A Virtuoso view that itself reads such a table is not noticed.
- **Left behind on removal:** the IRI and literal classes that Virtuoso names by content (`r2rml:virt02-…`), since other
  views may share them.

### Tables in another database

The views are always made in Virtuoso, so if the tables are in Informix, PostgreSQL, SQL Server or any other ODBC source, the Publish
step first asks which Virtuoso server to use. It starts with the local one if its credential is stored. Then
**Generate the RDF Views** attaches the tables that server does not have yet, one at a time, and goes on to the review, as for Virtuoso's own.

- **The DSN must exist on Virtuoso's machine,** under the same name, as that server makes the connection. The page says so if it
  does not. A source opened by a File DSN or a direct driver connection cannot be published.
- **Virtuoso keeps the login,** because it reads the rows whenever it is asked. The page says which login before you agree. The
  stored local credential is never passed on to another server.
- **Tables you attached before are used as they are,** if they have the columns the mapping needs. New ones are called
  `<dsn>.<schema>.<table>`; a name already in use is left alone.
- **The mapping to download is still the source's.** Only the copy Virtuoso compiles has the attached tables' names, in its
  queries too.
- **Detaching.** At the Detailed level, **Detach the tables this demo attached** takes away the links and the login the demo added,
  and never what was there before. It works in a later session too. Tables that published views read are kept.
  Nothing changes in the source.

Attaching takes about four seconds a table on Informix, and 25 on a remote SQL Server. Tested from Virtuoso 08.03.3335 with Informix (customers, orders, items and states).
Tables from SQLite can be attached, but see above for why they are not published.

### Inference rules

With cross-references in use, the review offers the kinds of rules this server has, and lists the others greyed out with the reason. They are applied as a query runs; no
triples are added. What each can do over RDF Views, on 08.03.3335:

| Kind | Made with | Over RDF Views |
|---|---|---|
| Macro library | `create macro library` | Everything: classes, properties, inverses and hierarchy |
| Macro library from SPIN | `SPARQL_SPIN_GRAPH_TO_DEFSPIN` | Classes, properties and hierarchy, but only if the query also names your own class. No inverses |
| Macro library from SHACL | `SHACL_RULES_COMPILE_GRAPH` | As from SPIN, which Virtuoso compiles it to. This build does not have it; see below |
| Built-in | `RDFS_RULE_SET` | Inverses only. Over stored triples it follows the rest too |

A query has to name the rules, or it finds nothing by the shared terms:

```sparql
define input:macro-lib <http://localhost:8890/sales/library>
SELECT ?s FROM <http://localhost:8890/sales/data#> WHERE { ?s a <http://schema.org/Order> }
```

**SHACL** was tested on Virtuoso 07.20.3243 (19 December 2026), with rules this demo generated and a few stored triples. They
compiled, and answered exactly as the same rules do as SPIN: classes, properties and hierarchy when the query names your own
class, and no inverses. SHACL over RDF Views is not tested, as that server lacks the R2RML procedures publishing needs. On a
server with graph-level security, the account needs write access to the graph `<library IRI>:spin`, or compiling is refused.

After removal, Virtuoso keeps the compiled library in memory until it restarts. Only a query that names it is affected.

The library is `library` under the base IRI, or `rules#` if it came from SPIN. For the built-in rules, use
`define input:inference '<base IRI>rules'`. A macro replaces the shared term by yours, so in the same query, triples that
use the shared term itself, in other graphs, are not found.

### Tests

**Tested** on Virtuoso 08.03.3335 with its `Demo` database, using Schema.org and FOAF terms: all 14 tables gave one entity
per row, queries that use only the shared terms returned live rows, by the mapping and by each kind of rule within the limits above, and publishing, removing and publishing again left other
RDF Views and permissions as they were. Two of its views, by columns chosen for each, also gave one entity per row.

## License

Copyright 2026 OpenLink Software. Licensed under the [Apache License, Version 2.0](LICENSE).

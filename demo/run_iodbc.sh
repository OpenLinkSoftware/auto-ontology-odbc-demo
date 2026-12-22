#!/bin/zsh
# Start the demo on pyodbc built against iODBC.framework (see ../scripts/build_pyodbc_iodbc.sh).
#
# ODBC_APP_UNICODE_TYPE=utf16 is the iODBC driver-manager setting that tells it its
# application (pyodbc) speaks UTF-16; the connector itself sets no encodings. The same
# setting can live in the [ODBC] section of odbcinst.ini instead.
HERE="${0:A:h}"; ROOT="${HERE:h}"
export PYTHONPATH="${IODBC_PYODBC:-$HERE/.pyodbc-iodbc}"
export ODBC_APP_UNICODE_TYPE="${ODBC_APP_UNICODE_TYPE:-utf16}"
# What the connector may be pointed at (see "Connection policy" in the README). Without these it
# refuses direct driver connections, File DSNs and extra attributes on a DSN. The defaults cover the
# Virtuoso driver the page offers and the one attribute it needs; set a variable to replace its
# default, or to an empty string to approve nothing. File DSNs have no default folder.
export ODBC_ALLOWED_DRIVERS="${ODBC_ALLOWED_DRIVERS-OpenLink Virtuoso ODBC Driver (Unicode)}"
export ODBC_DSN_ATTRIBUTES="${ODBC_DSN_ATTRIBUTES-WideAsUTF16}"
export ODBC_FILEDSN_DIRS="${ODBC_FILEDSN_DIRS-}"
PYTHON="${ODBC_DEMO_PYTHON:?Set ODBC_DEMO_PYTHON to the python of an environment with auto-ontology[odbc] installed}"
exec "$PYTHON" "$HERE/server.py" --port "${PORT:-8765}"

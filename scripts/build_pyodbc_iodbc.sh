#!/bin/zsh
# Build a pyodbc linked against iODBC.framework (not Homebrew's unixODBC) into $OUT.
# pyodbc's macOS build asks `odbc_config` for flags, so a stand-in reports iODBC's.
# -DSQL_OV_ODBC3_80: iODBC 3.52's headers predate ODBC 3.8; pyodbc only uses the
# constant if a caller opts into odbcversion="3.8".
# $OUT defaults to the folder demo/run_iodbc.sh reads.
# Use:  PYTHONPATH="$OUT" <python> ...     (shadows the unixODBC-linked pyodbc)
set -eu
ROOT="${0:A:h:h}"
OUT="${OUT:-$ROOT/demo/.pyodbc-iodbc}"; SRC="${SRC:-$TMPDIR/pyodbc-src}"; VER=5.5.0
PY="${PY:?Set PY to the python of the environment the demo will run in}"

mkdir -p "$SRC" "$TMPDIR/fakebin"
[ -d "$SRC/pyodbc-$VER" ] || {
  URL=$(curl -sS https://pypi.org/pypi/pyodbc/$VER/json | python3 -c "import sys,json; print([u['url'] for u in json.load(sys.stdin)['urls'] if u['packagetype']=='sdist'][0])")
  curl -sSL -o "$SRC/src.tgz" "$URL" && tar -xzf "$SRC/src.tgz" -C "$SRC"
}
printf '#!/bin/sh\necho "-F/Library/Frameworks -I/Library/Frameworks/iODBC.framework/Headers -DSQL_OV_ODBC3_80=380UL"\necho "-F/Library/Frameworks -framework iODBC"\n' > "$TMPDIR/fakebin/odbc_config"
chmod +x "$TMPDIR/fakebin/odbc_config"
PATH="$TMPDIR/fakebin:$PATH" uv pip install --python "$PY" --target "$OUT" --no-deps --no-binary pyodbc --reinstall "$SRC/pyodbc-$VER"
otool -L "$OUT"/pyodbc*.so | grep -i odbc     # expect: iODBC.framework, not libodbc.2.dylib
PYTHONPATH="$OUT" "$PY" -c "import pyodbc; print('SQLWCHAR_SIZE =', pyodbc.SQLWCHAR_SIZE, '(4 = wchar_t, iODBC)')"

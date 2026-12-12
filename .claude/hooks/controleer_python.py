#!/usr/bin/env python3
"""Hook: controleert na elke wijziging of een .py-bestand nog geldige Python is.
Eén typfout en het dashboard op de Pi start niet meer, dus dit vangen we meteen af."""
import json
import py_compile
import sys

data = json.load(sys.stdin)
pad = data.get("tool_input", {}).get("file_path", "")
if not pad.endswith(".py"):
    sys.exit(0)
try:
    py_compile.compile(pad, doraise=True)
except py_compile.PyCompileError as fout:
    print(f"Python-fout in {pad}:\n{fout.msg}\nHerstel dit eerst: zo start het dashboard niet.", file=sys.stderr)
    sys.exit(2)
sys.exit(0)

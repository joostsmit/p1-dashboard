#!/usr/bin/env python3
"""Hook: blokkeert het aanpassen of committen van privébestanden (config.json en *.db)."""
import json
import os
import re
import sys

data = json.load(sys.stdin)
tool = data.get("tool_name", "")
invoer = data.get("tool_input", {})


def prive(pad):
    naam = os.path.basename(pad or "")
    return naam == "config.json" or naam.endswith(".db")


def stop(reden):
    print(reden, file=sys.stderr)
    sys.exit(2)  # exit 2 = blokkeren, de reden gaat terug naar Claude


if tool in ("Edit", "Write", "MultiEdit"):
    if prive(invoer.get("file_path")):
        stop("Geblokkeerd: config.json en .db-bestanden zijn privé (instellingen en meetdata). "
             "Pas config.voorbeeld.json aan, of vraag Joost om het zelf te doen.")

elif tool == "Bash":
    cmd = invoer.get("command", "")
    if re.search(r"\bgit\s+add\b", cmd) and re.search(r"(-f\b|--force|config\.json|\.db\b)", cmd):
        stop("Geblokkeerd: config.json en .db-bestanden mogen nooit in git.")

sys.exit(0)

"""Emit a JSON request for envswap.py on stdout, so secrets travel over a pipe and never argv.
Usage: python3 envread.py <path to .env> [KEY] [KEY=VALUE] [--unset KEY] ...
  KEY          copy KEY's current value from <path>
  KEY=VALUE    literal (non-secret) value
  --unset KEY  remove KEY on the receiving side"""

import json
import sys

path, args = sys.argv[1], sys.argv[2:]
env = {}
with open(path, encoding="utf-8") as fh:
    for line in fh:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            k, v = s.split("=", 1)
            env[k.strip()] = v.strip()
req = {"set": {}, "unset": []}
it = iter(args)
for a in it:
    if a == "--unset":
        req["unset"].append(next(it))
    elif "=" in a:
        k, v = a.split("=", 1)
        req["set"][k] = v
    else:
        assert a in env, f"missing key in {path}: {a}"
        req["set"][a] = env[a]
json.dump(req, sys.stdout)

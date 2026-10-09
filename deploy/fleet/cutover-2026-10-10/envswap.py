"""Edit a .env in place: JSON on stdin {"set": {K: V}, "unset": [K]}. Keeps every other line and order.
Usage: python3 envswap.py <path to .env>    (values travel on stdin only, never argv)"""

import json
import os
import sys
import tempfile

path = sys.argv[1]
req = json.load(sys.stdin)
sets, unsets = dict(req.get("set") or {}), set(req.get("unset") or [])
with open(path, encoding="utf-8") as fh:
    lines = fh.read().splitlines()
out, seen = [], set()
for line in lines:
    s = line.strip()
    if s and not s.startswith("#") and "=" in s:
        k = s.split("=", 1)[0].strip()
        if k in unsets:
            continue
        if k in sets:
            out.append(f"{k}={sets[k]}")
            seen.add(k)
            continue
    out.append(line)
for k, v in sets.items():
    if k not in seen:
        out.append(f"{k}={v}")
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".env.tmp")
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    fh.write("\n".join(out) + "\n")
os.chmod(tmp, 0o600)
os.replace(tmp, path)
print(f"{path}: set {sorted(sets)} unset {sorted(k for k in unsets)}")

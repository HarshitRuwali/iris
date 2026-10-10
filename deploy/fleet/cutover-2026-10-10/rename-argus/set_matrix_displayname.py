#!/usr/bin/env python3
"""Lint fixes after the run; logic unchanged.
Set the display name of the Matrix account in ~/.hermes/.env (MATRIX_HOMESERVER,
MATRIX_ACCESS_TOKEN, MATRIX_USER_ID). Reads .env itself; prints no secret.
Usage: set_matrix_displayname.py "Argus (worker)" """

import json
import os
import sys
import urllib.parse
import urllib.request

env = {}
with open(os.path.expanduser("~/.hermes/.env")) as env_file:
    for line in env_file:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k] = v.strip().strip("'\"")
base = env["MATRIX_HOMESERVER"].rstrip("/")
uid = env["MATRIX_USER_ID"]
url = f"{base}/_matrix/client/v3/profile/{urllib.parse.quote(uid, safe='')}/displayname"
ua = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def call(method, body=None, auth=False):
    h = {"User-Agent": ua, "Accept": "application/json"}
    if body is not None:
        h["Content-Type"] = "application/json"
    if auth:
        h["Authorization"] = "Bearer " + env["MATRIX_ACCESS_TOKEN"]
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        headers=h,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code} {e.reason} for {method}", file=sys.stderr)
        return e.code, e.read().decode()[:200]


print("user:", uid)
print("before:", call("GET")[1])
st, body = call("PUT", {"displayname": sys.argv[1]}, auth=True)
print("PUT:", st, body[:200])
print("after:", call("GET")[1])

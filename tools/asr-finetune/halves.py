#!/usr/bin/env python3
"""Split a bench work directory into two halves by a hash of the clip id, so that settings are
chosen on one half and reported on the other.

  python3 -I tools/asr-finetune/halves.py <bench dir> <out dir>      writes <out>/A and <out>/B

Each half is a bench work directory (manifest.jsonl, silver.jsonl, root.txt and the hyp/*.jsonl
files restricted to its clips), so `bench.py score --out <out>/A ...` scores that half alone.
Hypothesis files made later are cut the same way with --refresh. The split is stable: a clip's
half depends only on its id. Private data: the output stays beside the bench directory.
"""

import argparse
import hashlib
import json
import os
import pathlib
import shutil
import sys


def half(clip_id):
    """'A' or 'B' for a clip id."""
    return (
        "A"
        if int(hashlib.sha256(clip_id.encode()).hexdigest()[:8], 16) % 2 == 0
        else "B"
    )


def cut(src, dest, name, which):
    rows = [
        json.loads(x) for x in pathlib.Path(src).read_text().splitlines() if x.strip()
    ]
    kept = [r for r in rows if half(r["id"]) == which]
    path = dest / name
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text("".join(json.dumps(r) + "\n" for r in kept))
    os.chmod(path, 0o600)
    return len(kept)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("bench")
    ap.add_argument("out")
    ap.add_argument(
        "--refresh",
        action="store_true",
        help="only cut hyp files that are missing in a half",
    )
    a = ap.parse_args(argv)
    src, out = pathlib.Path(a.bench), pathlib.Path(a.out)
    for which in "AB":
        dest = out / which
        dest.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not a.refresh:
            shutil.copyfile(src / "root.txt", dest / "root.txt")
            for name in ("manifest.jsonl", "silver.jsonl"):
                n = cut(src / name, dest, name, which)
            print(f"{which}: {n} clips")
        for h in sorted((src / "hyp").glob("*.jsonl")):
            if h.name.endswith(".meta.jsonl") or (
                a.refresh and (dest / "hyp" / h.name).exists()
            ):
                continue
            cut(h, dest, f"hyp/{h.name}", which)
    return 0


if __name__ == "__main__":
    sys.exit(main())

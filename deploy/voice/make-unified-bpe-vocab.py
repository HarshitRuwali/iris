#!/usr/bin/env python3
"""Generate the BPE vocabulary the listener's "Iris" hotword is encoded with for Parakeet Unified.

Reads the SentencePiece `tokenizer.model` out of the pinned `.nemo` archive of
`nvidia/parakeet-unified-en-0.6b` by HTTP range reads (the archive is a 2 GB tar; only its
headers and the tokenizer member are fetched), writes `<piece>\\t<score>` per piece, and checks
that piece `i` is the token with id `i` in the model's `tokens.txt` for every id except the
last, the transducer's blank. Same method as sherpa-onnx v1.13.8 `scripts/nemo/generate_bpe_vocab.py`
(`id_to_piece` and `get_score` of each id), without the sentencepiece or NeMo packages: the
protobuf is read here. Standard library only.

    python3 deploy/voice/make-unified-bpe-vocab.py --tokens <model dir>/tokens.txt \\
        --out services/iris-listen/data/parakeet-unified-en-0.6b.bpe.vocab

`--check FILE` regenerates and compares with FILE instead of writing it (exit 1 on a
difference). The output must have the sha256 pinned below; a different one means the pinned
revision, the method or the model changed, and the committed vocabulary must be re-checked
against `tokens.txt` before the pin is moved. See docs/voice-loop.md, "Parakeet Unified".
"""

import argparse
import hashlib
import struct
import sys
import urllib.request

REPO = "nvidia/parakeet-unified-en-0.6b"
REVISION = "fe53cd885760c96b6a5f51a0bfd362cb4584a98b"  # fe53cd8
NEMO = "parakeet-unified-en-0.6b.nemo"
URL = f"https://huggingface.co/{REPO}/resolve/{REVISION}/{NEMO}"
# sha256 of the vocabulary this script writes for that revision
EXPECTED_SHA256 = "5b8cc3e6f5ed1a6642fe2fe0aed8708927fe43bc03c154a5e8c51b51b242204f"
PIECES = 1024  # tokens.txt has these ids plus the blank at id 1024


def fetch_range(url, start, length):
    """`length` bytes of `url` from `start` (an HTTP range read; redirects are followed)."""
    req = urllib.request.Request(
        url, headers={"Range": f"bytes={start}-{start + length - 1}"}
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        if resp.status != 206:
            raise SystemExit(f"{url}: expected a 206 range reply, got {resp.status}")
        data = resp.read()
    if len(data) != length:
        raise SystemExit(f"{url}: asked for {length} bytes at {start}, got {len(data)}")
    return data


MAX_MEMBERS = 100_000  # a bound on the tar walk; a .nemo holds a dozen members


def nul_text(raw):
    """`raw` up to its first NUL, decoded."""
    return raw.split(b"\0", 1)[0].decode()


def tar_headers(read):
    """(name, kind, data offset, size) of each tar member, from its 512-byte header (ustar)."""
    pos = 0
    for _ in range(MAX_MEMBERS):
        head = read(pos, 512)
        if head == b"\0" * 512:
            return
        name = nul_text(head[:100])
        prefix = nul_text(head[345:500])
        size = int(nul_text(head[124:136]).strip() or "0", 8)
        yield (
            (f"{prefix}/{name}" if prefix else name),
            chr(head[156] or 48),
            pos + 512,
            size,
        )
        pos += 512 + (size + 511) // 512 * 512
    raise SystemExit(f"more than {MAX_MEMBERS} tar members")


def pax_path(text):
    """The `path=` record of a pax extended header, or None."""
    for line in text.split("\n"):
        _, _, record = line.partition(" ")
        if record.startswith("path="):
            return record[5:]
    return None


def tar_files(read):
    """(name, data offset, size) of each regular file, with GNU long names and pax paths applied."""
    longname = None
    for name, kind, at, size in tar_headers(read):
        if kind == "L":
            longname = nul_text(read(at, size))
        elif kind == "x":
            longname = pax_path(read(at, size).decode())
        elif kind == "0":
            yield longname or name, at, size
            longname = None
        else:
            longname = None


def tar_member(read, wanted):
    """The bytes of the tar member whose name ends with `wanted`; `read(start, n)` reads the archive.

    Walks the headers and skips every other member's data. Exactly one member must match.
    """
    found = [f for f in tar_files(read) if f[0].endswith(wanted)]
    if len(found) != 1:
        raise SystemExit(
            f"expected one member ending in {wanted}, found {[f[0] for f in found]}"
        )
    _, at, size = found[0]
    return read(at, size)


def varint(buf, i):
    """The protobuf varint at `buf[i]` and the index after it."""
    n = 0
    for shift in range(0, 70, 7):
        b = buf[i]
        i += 1
        n |= (b & 0x7F) << shift
        if b < 0x80:
            return n, i
    raise SystemExit("a protobuf varint longer than 10 bytes")


def fields(buf):
    """(field number, wire type, value) for each field of a protobuf message."""
    i = 0
    while i < len(buf):
        key, i = varint(buf, i)
        num, wire = key >> 3, key & 7
        if wire == 0:
            val, i = varint(buf, i)
        elif wire == 1:
            val, i = buf[i : i + 8], i + 8
        elif wire == 2:
            n, i = varint(buf, i)
            val, i = buf[i : i + n], i + n
        elif wire == 5:
            val, i = buf[i : i + 4], i + 4
        else:
            raise SystemExit(f"unsupported protobuf wire type {wire}")
        yield num, wire, val


def sentencepiece_piece(raw):
    """(piece, score) of one SentencePiece message (`piece` is field 1, `score` field 2)."""
    piece, score = "", 0.0
    for num, wire, val in fields(raw):
        if num == 1 and wire == 2:
            piece = val.decode()
        elif num == 2 and wire == 5:
            score = struct.unpack("<f", val)[0]
    return piece, score


def sentencepiece_pieces(model):
    """[(piece, score)] of a SentencePiece ModelProto in id order (`pieces` is field 1)."""
    return [
        sentencepiece_piece(val)
        for num, wire, val in fields(model)
        if num == 1 and wire == 2
    ]


def render(pieces):
    """The vocabulary file text: `<piece>\\t<score>` per id, the score as Python prints a float."""
    return "".join(f"{p}\t{s}\n" for p, s in pieces)


def load_tokens(tokens_path):
    """{id: token} read from a sherpa-onnx `tokens.txt` (`<token> <id>` per line)."""
    toks = {}
    with open(tokens_path, encoding="utf-8") as f:
        for line in f:
            tok, _, ident = line.rstrip("\n").rpartition(" ")
            toks[int(ident)] = tok
    return toks


def check_tokens(pieces, toks, name):
    """Exit unless piece `i` is token `i` of `toks` (read from `name`) for ids 0 to PIECES - 1."""
    if len(pieces) != PIECES:
        raise SystemExit(f"{len(pieces)} pieces, expected {PIECES}")
    if len(toks) != PIECES + 1:
        raise SystemExit(
            f"{name} has {len(toks)} tokens, expected {PIECES + 1} (blank last)"
        )
    bad = [i for i, (p, _) in enumerate(pieces) if toks.get(i) != p]
    if bad:
        raise SystemExit(f"{len(bad)} pieces differ from {name}, first ids {bad[:5]}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "--tokens",
        required=True,
        help="tokens.txt of the Unified sherpa-onnx model directory",
    )
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--out", help="write the vocabulary here")
    group.add_argument(
        "--check", metavar="FILE", help="compare the regenerated vocabulary with FILE"
    )
    ap.add_argument(
        "--url",
        default=URL,
        help="the .nemo archive to range-read (default: the pinned revision)",
    )
    args = ap.parse_args()

    model = tar_member(lambda s, n: fetch_range(args.url, s, n), "tokenizer.model")
    pieces = sentencepiece_pieces(model)
    check_tokens(pieces, load_tokens(args.tokens), args.tokens)
    text = render(pieces).encode()
    digest = hashlib.sha256(text).hexdigest()
    if args.url == URL and digest != EXPECTED_SHA256:
        raise SystemExit(
            f"vocabulary sha256 {digest} is not the pinned {EXPECTED_SHA256}"
        )
    if args.check:
        with open(args.check, "rb") as f:
            same = f.read() == text
        print(f"{args.check}: {'identical' if same else 'DIFFERENT'} (sha256 {digest})")
        sys.exit(0 if same else 1)
    with open(args.out, "wb") as f:
        f.write(text)
    print(
        f"wrote {args.out}: {len(pieces)} pieces equal tokens.txt ids 0 to {PIECES - 1}, sha256 {digest}"
    )


if __name__ == "__main__":
    main()

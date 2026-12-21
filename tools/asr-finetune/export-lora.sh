#!/usr/bin/env bash
# Export checkpoints of a ft.py lora/train run to sherpa-onnx int8 on the GPU host, on CPU (the GPU
# stays with llama-server): export-lora.sh <run> <checkpoint tag>... , for example
#   export-lora.sh lora1 a-s300 a-s600
# Expects what run-lora.sh does, plus export_onnx.py (sherpa-onnx, pinned) in $W. Writes
# $W/out/<run>/export-<tag>/{encoder,decoder,joiner}.int8.onnx and tokens.txt. The fp32
# intermediates (about 5 GB) stay in a tmpfs; only the int8 files reach the disk.
set -uo pipefail
W=${W:-$HOME/build/iris-asr-ft}
RUN=$1
shift
for tag in "$@"; do
  dest=$W/out/$RUN/export-$tag
  mkdir -p "$dest"
  docker run --rm --name "iris-asr-ft-export-$tag" --tmpfs /exp:size=9g -v "$W:/w" python:3.11 bash -c "
    /w/venv/bin/python /w/ft.py export --model /w/model/parakeet-unified-en-0.6b.nemo --delta /w/out/$RUN/$tag.pt \
      --export-script /w/export_onnx.py --out-dir /exp &&
    cp /exp/encoder.int8.onnx /exp/decoder.int8.onnx /exp/joiner.int8.onnx /exp/tokens.txt /w/out/$RUN/export-$tag/" \
    >"$W/out/$RUN/export-$tag.log" 2>&1
  if [ -s "$dest/encoder.int8.onnx" ]; then echo "exported $tag"; else echo "FAILED export $tag (see $W/out/$RUN/export-$tag.log)"; fi
done

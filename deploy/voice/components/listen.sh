# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# The listener: iris-listen, the wake data it reads and its unit. Sourced by deploy/voice/install.sh;
# the format is in deploy/voice/components/README.md.
summary="iris-listen binary, its keyword, hotword and BPE vocabulary files, iris-listen.service"
cargo=(iris-listen)
# Recordings of the owner's voice live under the data dir: private to this user.
dirs=("0700 data" "0700 data/voice-samples" "0700 data/wake-misses")
files=(
  "0755 @target/release/iris-listen bin/iris-listen"
  "0644 services/iris-listen/data/keywords-iris.txt data/keywords-iris.txt"
  "0644 services/iris-listen/data/hotwords-iris.txt data/hotwords-iris.txt"
  "0644 services/iris-listen/data/parakeet-unified-en-0.6b.bpe.vocab data/parakeet-unified-en-0.6b.bpe.vocab"
  "0644 services/iris-listen/data/parakeet-tdt-0.6b-v3.bpe.vocab data/parakeet-tdt-0.6b-v3.bpe.vocab"
  "0644 deploy/voice/iris-listen.service units/iris-listen.service"
)
restart=(iris-listen.service)

# The sha256 of each model tarball is the one GitHub lists for the release and is also written in
# docs/voice/wake.md (a test compares them).
kws_sha256="68447f4fbc67e70eee3a93961f36e81e98f47aef73ce7e7ca00885c6cd3616a6"
asr_sha256="99f63605b3a85a54c250c0869670a687b7d6598a47bf2421515e1f839a76e150"

# listen_facts: the model names and paths the unit owns (Environment=M, VAD_MODEL, BPE_VOCAB and the
# model names in ExecStart), read from the repository's copy of the unit so nothing is written twice.
listen_facts() {
  local unit=deploy/voice/iris-listen.service
  models_dir="$(sed -n "s|^Environment=M=%h|$HOME|p" "$unit")"
  vad_model="$(sed -n "s|^Environment=VAD_MODEL=%h|$HOME|p" "$unit")"
  kws_name="$(grep -o 'sherpa-onnx-kws-[A-Za-z0-9._-]*' "$unit" | head -1)"
  kws_url="https://github.com/k2-fsa/sherpa-onnx/releases/download/kws-models/$kws_name.tar.bz2"
  asr_name="$(grep '^ExecStart=' "$unit" | grep -o 'sherpa-onnx-nemo-parakeet-[A-Za-z0-9._-]*' | tail -1)"
  asr_url="https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/$asr_name.tar.bz2"
  bpe_vocab="$(sed -n 's|^Environment=BPE_VOCAB=%h/.local/share/iris/||p' "$unit")"
}

# The models are separate downloads and the listener exits at start without them, so say so before
# anything is installed or restarted. The hotword vocabulary has to be installed: the listener
# starts without hotwords when it is missing, which silently drops the name recall, so a unit whose
# BPE_VOCAB is not committed (services/iris-listen/data, written by deploy/voice/make-unified-bpe-vocab.py)
# stops the run.
pre() {
  listen_facts
  if [ -n "$vad_model" ] && [ ! -f "$vad_model" ]; then
    echo "warning: $vad_model is missing; iris-listen will not start without it."
    echo "  curl -L -o $vad_model https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx"
    echo
  fi
  if [ -n "$models_dir" ] && [ -n "$kws_name" ] && [ ! -d "$models_dir/$kws_name" ]; then
    echo "warning: $models_dir/$kws_name is missing; iris-listen will not start without it."
    echo "  (download steps are under 'Next steps' below)"
    echo
  fi
  if [ -z "$bpe_vocab" ] || [ ! -f "services/iris-listen/data/$bpe_vocab" ]; then
    echo "error: the unit's BPE_VOCAB (${bpe_vocab:-not set}) is not in services/iris-listen/data; run deploy/voice/make-unified-bpe-vocab.py" >&2
    return 1
  fi
  if [ -n "$models_dir" ] && [ -n "$asr_name" ] && [ ! -d "$models_dir/$asr_name" ]; then
    echo "warning: $models_dir/$asr_name is missing; iris-listen will not start without it."
    echo "  (download steps are under 'Next steps' below)"
    echo
  fi
}

next_steps() {
  listen_facts
  cat <<NEXT
  The speech models are read from $models_dir (Environment=M in
  iris-listen.service): Parakeet Unified ($asr_name), silero_vad.onnx for VAD_MODEL and the
  keyword spotter $kws_name. Override the directory with:
  systemctl --user edit iris-listen
  deploy/voice/fetch-models.sh downloads and checks every model that is missing. By hand:
  The recogniser, if it is not there yet (official sherpa-onnx release, checked against its sha256):
    curl -L -o /tmp/$asr_name.tar.bz2 $asr_url
    echo "$asr_sha256  /tmp/$asr_name.tar.bz2" | sha256sum -c -
    tar -xjf /tmp/$asr_name.tar.bz2 -C $models_dir
  The spotter, if it is not there yet (official sherpa-onnx release, checked against its sha256):
    curl -L -o /tmp/$kws_name.tar.bz2 $kws_url
    echo "$kws_sha256  /tmp/$kws_name.tar.bz2" | sha256sum -c -
    tar -xjf /tmp/$kws_name.tar.bz2 -C $models_dir
  Hotword boosting and KWS_MODE=shadow are on in the unit; see "Wake detection" in
  docs/voice/wake.md for what to read in the journal and when to switch to enforce.
  Start it (once; the EMEET firmware hangs on rapid stream open/close, never restart it twice
  in a row): systemctl --user enable --now iris-listen
  Check the listener end to end (plays nothing, temporary spool only):
    deploy/voice/smoke-test.sh <tts-bin> <kokoro-model-dir>
NEXT
}

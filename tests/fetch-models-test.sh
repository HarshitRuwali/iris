#!/usr/bin/env bash
# deploy/voice/fetch-models.sh against a fake curl and a table of its own: a model is
# downloaded, checked and installed; one that is there is left alone; a download that does
# not match its sha256 installs nothing and leaves no file behind; --dry-run downloads
# nothing; `voice` leaves the extra models out. Then the real table: its checksums are the
# ones the installer prints, and it holds every model the units name. No network.
set -u
cd "$(dirname "$0")/.." || exit 1
script=${FETCH_MODELS:-deploy/voice/fetch-models.sh}
fails=0
bad() { echo "FAIL: $*"; fails=$((fails + 1)); }

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/remote/asr" "$tmp/remote/extra" "$tmp/bin" "$tmp/pack/model-a"
echo "weights" >"$tmp/pack/model-a/model.onnx"
tar -cjf "$tmp/remote/asr/model-a.tar.bz2" -C "$tmp/pack" model-a
echo "vad" >"$tmp/remote/asr/vad.onnx"
echo "speaker" >"$tmp/remote/extra/speaker.onnx"
sha() { sha256sum "$1" | cut -d' ' -f1; }
wrong=$(printf 'x' | sha256sum | cut -d' ' -f1)
table() { # $1: the sha256 of the vad row
  printf '# a comment\n\n'
  printf 'a\tvoice\tmodel-a\ttar\tasr/model-a.tar.bz2\t%s\t1\tmodel a\n' "$(sha "$tmp/remote/asr/model-a.tar.bz2")"
  printf 'vad\tvoice\tvad.onnx\tfile\tasr/vad.onnx\t%s\t1\tthe vad\n' "$1"
  printf 'speaker\textra\tspeaker.onnx\tfile\textra/speaker.onnx\t%s\t1\tspeaker\n' "$(sha "$tmp/remote/extra/speaker.onnx")"
}
table "$(sha "$tmp/remote/asr/vad.onnx")" >"$tmp/good.tsv"
table "$wrong" >"$tmp/bad.tsv"
# The fake curl: `-o FILE URL` copies the file the URL names under $FAKE_REMOTE and logs the URL.
cat >"$tmp/bin/curl" <<'CURL'
#!/usr/bin/env bash
out="" url=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out=$2; shift ;;
    http*) url=$1 ;;
  esac
  shift
done
echo "$url" >>"$FAKE_LOG"
url=${url#http://fake/}
url=${url#https://fake/}
cp "$FAKE_REMOTE/$url" "$out"
CURL
chmod +x "$tmp/bin/curl"
run() { # $1: table, then the script's arguments
  local manifest=$1
  shift
  PATH="$tmp/bin:$PATH" FAKE_REMOTE="$tmp/remote" FAKE_LOG="$tmp/log" IRIS_MODELS_URL=http://fake \
    IRIS_MODELS_MANIFEST="$manifest" bash "$script" "$@"
}
downloads() { [ -f "$tmp/log" ] && wc -l <"$tmp/log" || echo 0; }

# --dry-run downloads nothing and creates nothing.
out=$(run "$tmp/good.tsv" --dry-run --dir "$tmp/m1" all) || bad "--dry-run exited non-zero"
[ "$(downloads)" -eq 0 ] || bad "--dry-run downloaded"
[ ! -e "$tmp/m1" ] || bad "--dry-run created the model directory"
case "$out" in *"would get  a:"*"would get  speaker:"*) ;; *) bad "--dry-run did not name the models: $out" ;; esac

# The default is the voice models: the extra one stays out.
out=$(run "$tmp/good.tsv" --dir "$tmp/m1") || bad "the default run exited non-zero: $out"
[ -f "$tmp/m1/model-a/model.onnx" ] || bad "the tar model was not unpacked"
[ "$(cat "$tmp/m1/vad.onnx" 2>/dev/null)" = vad ] || bad "the file model was not installed"
[ ! -e "$tmp/m1/speaker.onnx" ] || bad "the default run installed an extra model"
[ "$(downloads)" -eq 2 ] || bad "the default run made $(downloads) downloads, not 2"
[ -z "$(find "$tmp/m1" -name '.fetch-*')" ] || bad "a temporary file was left behind"

# A second run downloads nothing; `all` adds the extra model only.
out=$(run "$tmp/good.tsv" --dir "$tmp/m1" all) || bad "the second run exited non-zero"
[ "$(downloads)" -eq 3 ] || bad "the second run downloaded what was there ($(downloads) downloads in all)"
case "$out" in *"present    a "*"present    vad "*"installed  speaker "*) ;; *) bad "the second run printed: $out" ;; esac

# A download that does not match its sha256 installs nothing and leaves nothing behind.
if out=$(run "$tmp/bad.tsv" --dir "$tmp/m2" vad 2>&1); then bad "a wrong sha256 was accepted"; fi
case "$out" in *"does not match its sha256"*) ;; *) bad "a wrong sha256 was not named: $out" ;; esac
[ ! -e "$tmp/m2/vad.onnx" ] || bad "a file with a wrong sha256 was installed"
[ -z "$(find "$tmp/m2" -type f 2>/dev/null)" ] || bad "a wrong download left a file behind"

# An unknown name is a usage error before anything is downloaded.
before=$(downloads)
run "$tmp/good.tsv" --dir "$tmp/m3" nosuch >/dev/null 2>&1
[ $? -eq 2 ] || bad "an unknown model did not exit 2"
[ "$(downloads)" -eq "$before" ] || bad "an unknown model still downloaded"

# --list names every model and its state.
out=$(run "$tmp/good.tsv" --list --dir "$tmp/m1")
case "$out" in *"a "*installed*"speaker "*installed*) ;; *) bad "--list printed: $out" ;; esac

# A row whose path is a full URL is fetched from that URL, not from the base.
echo "hosted elsewhere" >"$tmp/remote/extra/elsewhere.onnx"
printf 'elsewhere\textra\telsewhere.onnx\tfile\thttps://fake/extra/elsewhere.onnx\t%s\t1\tfull url\n' "$(sha "$tmp/remote/extra/elsewhere.onnx")" >"$tmp/url.tsv"
before=$(downloads)
IRIS_MODELS_URL=http://not-this-base run "$tmp/url.tsv" --dir "$tmp/m4" elsewhere >/dev/null 2>&1 || bad "a full URL row failed"
[ "$(cat "$tmp/m4/elsewhere.onnx" 2>/dev/null)" = "hosted elsewhere" ] || bad "a full URL row was not installed"
[ "$(tail -1 "$tmp/log")" = "https://fake/extra/elsewhere.onnx" ] || bad "a full URL row used a base: $(tail -1 "$tmp/log")"
[ "$(downloads)" -eq $((before + 1)) ] || bad "a full URL row made the wrong number of downloads"

# A full URL that is not https is refused before any download.
sed 's|https://fake/|http://fake/|' "$tmp/url.tsv" >"$tmp/http.tsv"
before=$(downloads)
if out=$(run "$tmp/http.tsv" --dir "$tmp/m5" elsewhere 2>&1); then bad "an http full URL was accepted"; fi
case "$out" in *"must be https"*) ;; *) bad "an http full URL was not named: $out" ;; esac
[ "$(downloads)" -eq "$before" ] || bad "an http full URL still downloaded"

# The real table: the checksums the installer prints, and every model the units name.
real=deploy/voice/models.tsv
for var in kws_sha256 asr_sha256; do
  value=$(sed -n "s/^$var=\"\\([0-9a-f]\\{64\\}\\)\"\$/\\1/p" deploy/voice/components/listen.sh)
  if [ -z "$value" ] || ! grep -qF "$value" "$real"; then
    bad "$real does not hold the $var of deploy/voice/components/listen.sh"
  fi
done
markers=$(grep -vE '^(#|$)' "$real" | cut -f3)
while read -r name; do
  case "$name" in *tdt-0.6b-v3*) continue ;; esac # the rollback recogniser is not a download of a new install
  printf '%s\n' "$markers" | grep -qxF "$name" || bad "$real has no row for $name, which a unit names"
done < <(grep -ohE 'sherpa-onnx-(kws|nemo-parakeet)-[A-Za-z0-9._-]*|kokoro-multi-lang-[A-Za-z0-9_]*|silero_vad\.onnx|nemo_en_speakerverification_speakernet\.onnx' \
  deploy/voice/iris-listen.service deploy/voice/iris-tts.service deploy/voice/iris-voiceprint.service | sort -u)
grep -vE '^(#|$)' "$real" | awk -F'\t' 'NF != 8 || $6 !~ /^[0-9a-f]{64}$/ || ($2 != "voice" && $2 != "extra") || ($4 != "tar" && $4 != "file") {bad = 1} END {exit bad}' ||
  bad "$real has a row that is not eight columns with a need, a kind and a sha256"

[ "$fails" -eq 0 ] && echo "fetch-models ok"
exit $((fails > 0))

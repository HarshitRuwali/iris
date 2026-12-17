#!/usr/bin/env bash
# Prints the PipeWire drop-in that puts WebRTC AEC3 in front of the listener, without touching the
# playback path. It installs nothing and changes nothing: read it, then (when the offline
# numbers say it helps) save it as ~/.config/pipewire/pipewire.conf.d/60-iris-echo-cancel.conf.
#
#   pipewire-conf.sh [SOURCE SINK]      defaults: $SRC and $IRIS_SINK (from ~/.config/iris/env)
#
# The module reads the monitor of SINK as the echo reference ("monitor.mode"), so the music,
# Iris's own voice and every other stream the speaker plays are cancelled, and no stream is
# re-routed: the speaker keeps being fed by the same sink as now. It adds one source,
# `iris-mic-aec`; the listener is pointed at it by setting `SRC=iris-mic-aec` in the env file,
# a later and separate change. Noise suppression, gain control, the high-pass filter and the
# voice detector are off: only the echo is removed.
set -euo pipefail
src="${1:-${SRC:-}}"
sink="${2:-${IRIS_SINK:-}}"
if [[ -z $src || -z $sink ]]; then
  echo "usage: pipewire-conf.sh SOURCE SINK (or set SRC and IRIS_SINK)" >&2
  exit 2
fi
cat <<CONF
# Echo cancellation for the desk microphone (WebRTC AEC3), reference = monitor of the speaker sink.
context.modules = [
  { name = libpipewire-module-echo-cancel
    args = {
      library.name = aec/libspa-aec-webrtc
      monitor.mode = true
      node.latency = 480/16000
      aec.args = {
        webrtc.gain_control = false
        webrtc.noise_suppression = false
        webrtc.high_pass_filter = false
        webrtc.voice_detection = false
        webrtc.extended_filter = true
        webrtc.delay_agnostic = true
      }
      audio.rate = 16000
      audio.channels = 1
      audio.position = [ MONO ]
      capture.props = {
        node.name = "iris-aec-capture"
        node.passive = true
        target.object = "$src"
      }
      source.props = {
        node.name = "iris-mic-aec"
        node.description = "Iris microphone (echo cancelled)"
      }
      sink.props = {
        node.name = "iris-aec-reference"
        node.passive = true
        target.object = "$sink"
      }
      playback.props = {
        node.name = "iris-aec-playback"
        node.passive = true
      }
    }
  }
]
CONF

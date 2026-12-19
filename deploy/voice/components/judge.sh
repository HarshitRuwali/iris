# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# iris-judge, the wake-free listening judge, its daily report and their units. Sourced by
# deploy/voice/install.sh; the format is in deploy/voice/components/README.md.
#
# The judge's log (log.jsonl) and the relay's outcomes (outcomes.jsonl) live in data/judge,
# which is private to this user and is data, not part of the install: nothing here overwrites it.
summary="iris-judge (wake-free listening: a local model judges talk the wake rule ignored), its daily report service and timer (installed, never enabled)"
dirs=("0700 data/judge")
files=(
  "0755 services/iris-judge/iris_judge.py bin/iris-judge"
  "0644 services/iris-judge/judge-cases.jsonl data/judge-cases.jsonl"
  "0644 deploy/voice/iris-judge.service units/iris-judge.service"
  "0644 deploy/voice/iris-judge-report.service units/iris-judge-report.service"
  "0644 deploy/voice/iris-judge-report.timer units/iris-judge-report.timer"
)
restart=(iris-judge.service)

next_steps() {
  cat <<'NEXT'
  Wake-free listening (see docs/voice/wake-free.md):
    echo 'IRIS_JUDGE_URL=<the model server'"'"'s chat completions URL>' >> ~/.config/iris/env
    systemctl --user enable --now iris-judge.service iris-judge-report.timer
    (off at any time: echo off > ~/.config/iris/judge-mode)
    iris-judge bench     (scores the prompt on the installed cases, ~/.local/share/iris/judge-cases.jsonl)
NEXT
}

# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# The Hermes skills: every file of every folder under hermes/skills/ except the tests, to
# $HERMES_HOME/skills/<skill>/ (a skill or a file added later is covered by the glob). A skill that
# belongs to a Hermes job (hermes/jobs/<skill>/install.sh) is installed by that job's own installer.
# Sourced by deploy/voice/install.sh; the format is in deploy/voice/components/README.md.
summary="every Hermes skill under hermes/skills/ in \$HERMES_HOME/skills/"
for skill_dir in hermes/skills/*/; do
  skill="$(basename "$skill_dir")"
  [ -e "hermes/jobs/$skill/install.sh" ] && continue
  while IFS= read -r f; do
    skill_mode=0644
    [ -x "$f" ] && skill_mode=0755
    files+=("$skill_mode $f hermes/skills/$skill/${f#"$skill_dir"}")
  done < <(find "$skill_dir" -type f ! -name 'test_*.py' ! -path '*/__pycache__/*' | sort)
done
# bg_task.py loads the work mark's rules from beside itself: the relay's own copy of the file.
files+=("0644 services/iris-voice-relay/iris_work.py hermes/skills/iris-background/iris_work.py")
unset skill_dir skill skill_mode f

next_steps() {
  cat <<'NEXT'
  Hermes reads a skill from its folder on the next session; nothing to enable.
  The T3 Code skill needs the t3code MCP server signed in (docs/hermes-t3code.md).
  The iris-google skill needs the iris-google command signed in (skills/iris-setup-google).
NEXT
}

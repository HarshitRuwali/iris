"""Source: the desk speaker turned silent, or audible again.

Every tick asks the speaker module the relay uses (iris_speaker.diagnose: the sink's mute and
volume in PipeWire, and the card's own playback switch, volume and soft-mixer rule through
libasound) whether replies can be heard. The answer is one of:

  silent   nothing can be heard now: one notice, with the reason and the one-line fix, and one
           more ("audible again") when it is heard again;
  risk     audible now, but a card with a bogus dB range has no soft-mixer rule, so any sink
           volume under 100 % would silence it: one notice, worded as a risk, never as silent,
           until it is fixed;
  ok       nothing to say;
  unknown  no wpctl, no card, no libasound: changes nothing.

The state is `speaker.silent` and `speaker.risk` in notify-state.json, so a speaker that stays
as it is says nothing on the next pass. The notices are not speakable: a silent speaker cannot
say them, so they go to Matrix. Read only: it never changes the volume.
"""

from iris_notify_core import Notice

KIND = "speaker"


def collect(cfg, deps, state):
    st = state.section("speaker")
    verdict, why = deps.speaker()
    if verdict not in ("ok", "silent", "risk"):
        return []  # unknown, or an answer this version does not know: change nothing
    silent, risk = verdict == "silent", verdict == "risk"
    was_silent, was_risk = st.get("silent"), st.get("risk", False)
    st["silent"], st["risk"] = silent, risk
    notices = []
    if silent and was_silent is not True:
        notices.append(Notice(KIND, f"Speaker silent: {why}", key="silent"))
    elif was_silent is True and not silent:
        notices.append(Notice(KIND, "Speaker audible again.", key="audible"))
    if risk and not was_risk:
        notices.append(
            Notice(KIND, f"Speaker at risk of going silent: {why}", key="risk")
        )
    return notices

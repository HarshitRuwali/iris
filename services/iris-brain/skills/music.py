"""The player. The relay owns the player (Soloist, Spotify, playerctl, the volume ducking
the listener does), so this skill returns the relay's own command, an intent, and the
relay's handler runs it: one code path for "pause" whether a pattern or the router chose it.
"Play X" and "play songs by Y" search Spotify in that handler, and it hands the request to
the agent when nothing matches."""

from ..core import Decline, Result

NAME = "music"
DESCRIPTION = (
    "Music player: play (optionally a track and artist, or just an artist), pause, "
    "resume, next, previous, what is playing, volume up or down, a volume level, mute, "
    "unmute. Not playlists or albums."
)
SIMPLE = (
    "pause",
    "resume",
    "next",
    "previous",
    "now_playing",
    "volume_up",
    "volume_down",
    "mute",
    "unmute",
)
ARGS = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["play", "set_volume", *SIMPLE]},
        "track": {"type": "string", "minLength": 1, "maxLength": 100},
        "artist": {"type": "string", "minLength": 1, "maxLength": 100},
        "level": {"type": "integer", "minimum": 0, "maximum": 100},
    },
    "required": ["action"],
}


def intent(name, **args):
    return {"name": name, "args": args}


def run(args, ctx):
    action = args["action"]
    track, artist = args.get("track", ""), args.get("artist", "")
    if action == "set_volume":
        if "level" not in args:
            raise Decline()
        found = intent("set_volume", n=str(args["level"]))
    elif action == "play" and track:
        found = intent("play_named", q=f"{track} {artist}".strip())
    elif action == "play" and artist:
        found = intent("play_artist", q=artist)
    elif action == "play":
        found = intent("play_music")
    else:
        found = intent(action)
    return Result("", focus="music", intent=found)

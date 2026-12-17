"""No relay test may reach the desk speaker, the room, Hermes, the music player or the
iris state directory.

Call `guard_speaker()` before the relay module is loaded (the relay reads its settings from
the environment when it is imported). It creates a directory holding stub `pw-play`,
`hermes`, `iris-matrix-send`, `iris-tts`, `soloist`, `playerctl` and `wpctl` commands that do nothing, print nothing and
exit 0, puts it first on PATH, and sets the relay's environment so that whatever a test
forgets to fake runs a stub or fails at once instead of touching the real thing:

  PATH, IRIS_MATRIX_SEND, IRIS_TTS_BIN, SOLOIST_BIN  the stubs (no sound, no Matrix post, no
                                              synthesiser, no Spotify, no `playerctl`
                                              command to a running player)
  IRIS_TTS_SOCKET                              a socket that does not exist
  IRIS_LAMP_STATE                              a file in that directory that does not exist
                                              (no focus from the real lamp's last command)
  IRIS_DATA_DIR                                a fresh temporary directory (spool, notes,
                                              clips and the room id are not the live ones)
  IRIS_BG_DIR                                  a directory inside it (the background-job
                                              records are not the live ones)
  IRIS_DIALOG_FILE                             a file inside it (the conversation export
                                              is not the live iris-judge's input)
  HERMES_API                                   http://127.0.0.1:9/ (nothing listens on port
                                              9, so a forgotten fake never reaches Hermes)
  HERMES_ENV_FILE                              a file that does not exist (the API key
                                              cannot be read, so no request carries it)
  IRIS_MEMORY_URL                              empty (no test reaches the memory service)
  IRIS_VOICEPRINT_SOCKET                       "off" (the voiceprint gate never asks the live
                                              scorer; the gate tests set their own scorer)
  IRIS_REPAIR_LOG_DIR, CORPUS_PAUSE_FILE       a folder and a file inside the data directory
                                              (the repairs store is not the live one, and
                                              the live corpus pause file is not read)
  IRIS_WAIT_CLIPS                              "0": no clip while a run works, its default
                                              pinned; the clip tests turn it on
  IRIS_PARALLEL_HERMES                         "0": the fast tier starts no held Hermes run
                                              beside it (on by default, which would put a
                                              run in front of every fast-tier test that
                                              counts the Hermes calls); the held-run tests
                                              turn it on
  IRIS_WARM_SESSION, IRIS_VOICE_REASONING      "0" and empty: the relay's behaviour from
                                              before the warm desk session and the
                                              reasoning effort (whose default, low, adds
                                              model_options to every body), which the
                                              older tests assert; the warm session is on
                                              by default, so this pin is what keeps those
                                              tests on the per-request sessions.
                                              test_warm_session.py turns them on
  IRIS_MUSIC_LINE                              "0": no player command is run to word the
                                              music line of a request (on by default, which
                                              would run `soloist ctl` in front of every
                                              test with a forbidden runner); the music-line
                                              tests turn it on
  IRIS_BRIDGE_LINE                             "0": the fast tier's prompt has no bridge
                                              paragraph and no line is said while a run
                                              works (on by default); test_bridge.py turns
                                              it on

Tests keep faking players, synthesisers and the Hermes API for their own assertions (and
their sandboxes point the spool, the notes and IRIS_BG_DIR at their own temporary
directories); this is the floor under them. `guarded()` reports whether the stubs, HERMES_API,
HERMES_ENV_FILE, IRIS_VOICEPRINT_SOCKET and IRIS_DATA_DIR are still the guard's.

Why: on 2026-10-19 a streaming test let a run idle past WORKING_AFTER_S with a real Voice,
and `play_working` played the real "on it" clips through the EMEET at the desk, dozens of
times during mutation runs of the suite.
"""

import atexit
import os
import pathlib
import shutil
import tempfile

STUBS = (
    "pw-play",
    "hermes",
    "iris-matrix-send",
    "iris-tts",
    "soloist",
    "playerctl",
    "wpctl",
)
DEAD_API = "http://127.0.0.1:9/"  # the discard port: nothing listens there


def guard_speaker():
    """Install the stubs and the settings; returns the stub directory."""
    stubs = pathlib.Path(tempfile.mkdtemp(prefix="iris-test-speaker-"))
    data = pathlib.Path(tempfile.mkdtemp(prefix="iris-test-data-"))
    for name in STUBS:
        stub = stubs / name
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
    os.environ["PATH"] = f"{stubs}{os.pathsep}{os.environ.get('PATH', '')}"
    os.environ["IRIS_MATRIX_SEND"] = str(stubs / "iris-matrix-send")
    os.environ["IRIS_TTS_BIN"] = str(stubs / "iris-tts")
    os.environ["SOLOIST_BIN"] = str(stubs / "soloist")
    os.environ["IRIS_TTS_SOCKET"] = str(stubs / "no-such-tts.sock")
    os.environ["IRIS_DATA_DIR"] = str(data)
    os.environ["IRIS_BG_DIR"] = str(data / "background")
    os.environ["IRIS_DIALOG_FILE"] = str(data / "dialog.json")  # not the judge's
    os.environ["IRIS_LAMP_STATE"] = str(data / "lamp-state.json")  # not the live lamp's
    os.environ["IRIS_REPAIR_LOG_DIR"] = str(data / "repairs")
    os.environ["CORPUS_PAUSE_FILE"] = str(data / "corpus-paused")
    os.environ["HERMES_API"] = DEAD_API
    os.environ["HERMES_ENV_FILE"] = str(stubs / "no-such.env")
    os.environ["IRIS_MEMORY_URL"] = ""
    os.environ["IRIS_VOICEPRINT_SOCKET"] = "off"
    os.environ["IRIS_WAIT_CLIPS"] = "0"
    os.environ["IRIS_PARALLEL_HERMES"] = "0"
    os.environ["IRIS_WARM_SESSION"] = "0"
    os.environ["IRIS_BRIDGE_LINE"] = "0"
    os.environ["IRIS_MUSIC_LINE"] = "0"
    os.environ["IRIS_VOICE_REASONING"] = ""
    atexit.register(shutil.rmtree, stubs, True)
    atexit.register(shutil.rmtree, data, True)
    return stubs


def is_stub(name):
    """True when `name` on PATH is one of the guard's stubs."""
    found = shutil.which(name)
    if not found:
        return False
    return pathlib.Path(found).read_bytes()[:64].strip() == b"#!/bin/sh\nexit 0"


def guarded():
    """True when every stub is the command on PATH and the environment is the guard's."""
    data = pathlib.Path(os.environ.get("IRIS_DATA_DIR", "/"))
    return (
        all(is_stub(name) for name in STUBS)
        and os.environ.get("HERMES_API") == DEAD_API
        and os.environ.get("IRIS_MEMORY_URL") == ""
        and os.environ.get("IRIS_VOICEPRINT_SOCKET") == "off"
        and not pathlib.Path(os.environ.get("HERMES_ENV_FILE", "/")).exists()
        and data.name.startswith("iris-test-data-")
    )

# The voice loop

Iris at the desk: the owner speaks, Iris answers out loud and in a Matrix room. It runs
on the box as three systemd user services (the speech server, the listener and the relay)
and uses Hermes as the brain. This is the working loop that was set up on 2026-10-13/14;
the code here is its home in the repo.

## Pages

- [behaviour.md](behaviour.md): Hybrid mode, the Friday rule, the yes/no rules and the rules that were set for the loop.
- [stop-hold.md](stop-hold.md): Stop and hold: what "stop" kills (runs, tools, queued speech, approvals, background jobs) and how "wait" pauses a reply; the relay's side of the `.barge` contract.
- [wake.md](wake.md): Wake detection: the transcript, hotwords, the keyword spotter, sound-alikes, missed wakes and recording sessions.
- [wake-free.md](wake-free.md): Wake-free listening: a plain rule and a local model look at talk the wake rule ignored, the modes, settings, log and benchmark.
- [fast-path.md](fast-path.md): The local fast path: intents the relay answers without Hermes, spoken-word aliases, follow-ups and focus.
- [fast-tier.md](fast-tier.md): The fast tier, the held Hermes run, a weak wake in a busy room and the warm desk session.
- [pieces.md](pieces.md): The programs and files that make up the loop.
- [data-flow.md](data-flow.md): Data flow from speech to reply, early close and the spool directory.
- [relay-switch.md](relay-switch.md): Switching the relay to its Rust version and back: what that version lacks, the steps, the automatic return after a crash loop, and why two relays can never share a spool.
- [turn.md](turn.md): Semantic end of turn: a small model that says when a request is finished, so the listener need not wait out its fixed timers; off by default, and why.
- [memory.md](memory.md): Memory: what the relay asks Iris's memory and when.
- [morning-brief.md](morning-brief.md): The weekday morning brief.
- [presence.md](presence.md): Presence: home or away from the phone and his voice, the overrides and what changes when he leaves.
- [notifications.md](notifications.md): Notifications: meeting heads-ups, T3 results, alerts and summaries, spoken at home and posted to Matrix when away.
- [background-jobs.md](background-jobs.md): Background jobs for work that would hold a voice turn open.
- [work-room.md](work-room.md): The work room and the work mark.
- [matrix-sends.md](matrix-sends.md): Everything that posts to Matrix and how it goes through the gateway.
- [music.md](music.md): Music on the Spotify Connect speaker, and ducking it.
- [echo-cancel.md](echo-cancel.md): Recording the speaker and the microphone together while music plays, and scoring an echo canceller offline.
- [lamp.md](lamp.md): The desk lamp.
- [voiceprint-gate.md](voiceprint-gate.md): The voiceprint gate: a request that is not his voice is dropped before anything runs, in a busy room, for a sound-alike wake, and for a name that stands first or last.
- [call-mode.md](call-mode.md): Call mode: nothing is spoken and no wake is taken while he is on a phone call.
- [brain.md](brain.md): iris-brain: native skills and a router that answer requests without an agent, off unless `IRIS_BRAIN=1`.
- [phone.md](phone.md): The phone and watch endpoint: push-to-talk requests over the tailnet, device tokens and the HTTP API.
- [dashboard.md](dashboard.md): The owner's web dashboard: status, stats, logs and a few controls over the tailnet.
- [corpus-and-eval.md](corpus-and-eval.md): Evaluating a change by numbers, the speech corpus and reading takes.
- [config/index.md](config/index.md): Configuration: one page per program.
- [config/iris-listen.md](config/iris-listen.md): Environment variables of iris-listen.
- [config/iris-voice-relay.md](config/iris-voice-relay.md): Environment variables of iris-voice-relay.
- [config/iris-tts.md](config/iris-tts.md): The iris-tts server and its socket protocol.
- [config/iris-notify.md](config/iris-notify.md): Environment variables of iris-notify.
- [install.md](install.md): The agent behind the relay (Hermes or iris-claude-runs), Hermes configuration and the install steps.
- [deploy-check.md](deploy-check.md): The deploy check: an end-to-end check of the running loop after a deploy.
- [autodeploy.md](autodeploy.md): Auto-deploy: how a merge to master becomes a deploy, the gates, rollback and pause.
- [probe.md](probe.md): The probe: questions asked of Iris as a person would, scored, with a nightly scorecard in Matrix.
- [operations.md](operations.md): What is kept, the latency lines, troubleshooting and known limits.
- [development.md](development.md): Running the voice loop's tests, and watching the relay with `iris-relay`.

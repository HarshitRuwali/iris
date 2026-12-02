# iris-voice-relay

Python relay (stdlib only). Takes sessions from the spool, answers plain commands locally,
starts Hermes runs for requests, speaks replies sentence by sentence while Hermes is still
writing them (through `iris-tts`), posts handled sessions to the Matrix room, handles yes/no
questions, and drops sessions that carry no wake phrase and are neither a media command nor an
answer. `phrases/` holds the texts of the acknowledgement and progress clips, and
`aliases.json` the spoken-word corrections the fast path applies (a link to the one file in
`libs/iris-intents/data/`, which the Rust grammar embeds).

- Environment variables: [docs/voice/config/iris-voice-relay.md](../../docs/voice/config/iris-voice-relay.md)
- Data flow from speech to reply: [docs/voice/data-flow.md](../../docs/voice/data-flow.md)
- The local fast path and the fast tier: [docs/voice/fast-path.md](../../docs/voice/fast-path.md), [docs/voice/fast-tier.md](../../docs/voice/fast-tier.md)
- The phone and watch endpoint (`iris_phone.py`, started by the relay): [docs/voice/phone.md](../../docs/voice/phone.md)
- The black-box scenarios that run this relay as a process, the same ones the Rust relay will have to pass (a change to the relay's behaviour updates a scenario in the same change): [docs/voice/development.md](../../docs/voice/development.md#the-relay-scenarios)

# Site settings

Nothing in this repo names a particular owner's machines, accounts, organisation or place.
Each such value is a setting on the machine that runs Iris. This page lists them in one
place and links to the page that owns each one; the defaults and the full behaviour are
stated there, not here. `tests/site-details-test.py` fails when a site value is written into
a tracked file.

Addresses in the docs and tests are placeholders: `100.64.0.x` for tailnet addresses,
`*.example.ts.net` for tailnet names, `deskbox`, `devbox` and `gpubox` for machines,
`example.org` for domains, `AA:BB:CC:00:00:01` for a hardware address, `owner` for the
account that runs Iris.

## In `~/.config/iris/env`

The units of the voice loop load this file (`EnvironmentFile=`). The template is
`deploy/voice/iris.env.example`.

| Setting | What it names | Without it | Owned by |
|---|---|---|---|
| `SRC`, `IRIS_SINK` | The microphone and the speaker, as PipeWire node names | The default source and sink; no acknowledgement clip | [Listener settings](voice/config/iris-listen.md), [Relay settings](voice/config/iris-voice-relay.md) |
| `IRIS_OWNER_TARGET` | The owner channel: where things meant for the owner go (notices, reports, background-job results), chosen in `iris-setup-site` | `matrix`: the voice notes room, else the home room | [Matrix sends](voice/matrix-sends.md#other-channels-push-and-any-gateway-platform) |
| `IRIS_WEATHER_LATLON`, `IRIS_PLACE` | The place, for the weather and the sunset | No weather report | [Morning brief](voice/morning-brief.md), [Presence](voice/presence.md) |
| `IRIS_LAMP_MAC` | The lamp's Bluetooth address | Lamp commands stop with a message | [Lamp](voice/lamp.md) |
| `IRIS_PRESENCE_PHONE` | The phone's tailnet name | Presence does nothing | [Presence](voice/presence.md) |
| `IRIS_DEPLOY_CHECKOUT` | The deploy checkout `iris-autodeploy` installs from | `iris-autodeploy` stops with a message | [Auto-deploy](voice/autodeploy.md#setup) |
| `IRIS_FAST_URL` | The fast tier's model server | A model server on the same machine is assumed | [Relay settings](voice/config/iris-voice-relay.md) |
| `IRIS_MEMORY_URL` | The memory service the relay searches | No search | [Relay settings](voice/config/iris-voice-relay.md) |
| `IRIS_MEMORY_SEMANTIC_URL`, `IRIS_MEMORY_MODEL_URL` | The memory service and the model server of `iris-memory` | No semantic search; a model server on the same machine is assumed | [iris-memory](../services/iris-memory/README.md#configuration) |

A program that is not started by one of those units (the `iris-memory` MCP server inside
Hermes, a command run by hand) gets the same settings from its own environment.

## Files the owner keeps

| File | What it holds | Without it | Owned by |
|---|---|---|---|
| `~/.config/iris/work-terms` | One term per line: names that always mean work (an organisation, a T3 environment label) | No term always means work; only the generated list applies | [Work room](voice/work-room.md) |
| `~/.config/iris/t3-aliases.json` | The owner's project names as speech recognition writes them, hotwords and work terms | Only the shipped example table | [t3-digest](../hermes/jobs/t3-digest/README.md#spoken-names) |
| `~/.config/iris/t3-links` | The linked T3 machines whose access `t3-links-renew` keeps alive | Only Hermes's own T3 sign-in is renewed | [Hermes and T3 Code](hermes-t3code.md) |
| `~/.config/iris/machines.md` | What each linked machine is for and what is never done on one, read by the `t3-code` skill | The skill picks a machine from the T3 project lists alone | `hermes/skills/t3-code/SKILL.md` |

## Elsewhere

| Setting | What it names | Owned by |
|---|---|---|
| `IRIS_MAIL_LLM_BASE_URL` (or `llm.base_url`) | The model server the mail job uses | [iris-mail](../hermes/jobs/iris-mail/README.md#model-and-budget) |
| `T3_DIGEST_URL` | T3's MCP endpoint, when Hermes has no recorded sign-in to take it from | [t3-digest](../hermes/jobs/t3-digest/README.md#how-it-reaches-t3) |
| `BOX_SSH`, `BOX_HOME` | The desk box as the fail-over script reaches it | [deploy/fleet](../deploy/fleet/README.md#fleet_failoversh) |
| `IRIS_CHECK_A2A_URL`, `IRIS_CHECK_QUEUE_URL`, `IRIS_CHECK_MEMORY_URL`, `IRIS_CHECK_MATRIX_URL`, `IRIS_CHECK_T3_URL` | The endpoints the reachability check calls | [tests/hosts](../tests/hosts/README.md) |

Timers run in the machine's local time. A machine whose clock is in another zone pins one
with a drop-in, see [hermes-autoupdate](../deploy/fleet/hermes-autoupdate/README.md).

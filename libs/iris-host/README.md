# iris-host

What more than one Iris program asks of the machine it runs on.

| Module | What it is |
|---|---|
| `clock` | local time through the C library's `localtime_r` and `mktime`, calendar arithmetic |
| `isodate` | `datetime.fromisoformat` as epoch seconds |
| `announce` | the announce file the relay speaks (the same bytes as `iris_morning.write_announce`) |
| `command` | run a program with a deadline and its input on stdin |
| `speaker` | is the desk speaker silent: PipeWire through `wpctl`, the card through libasound (loaded at run time, read only) |
| `latency` | the relay's `latency:` journal lines and their percentiles |
| `work` | the work terms, matched as whole words (the relay's rules) |

`speaker`, `latency` and `work` mirror the relay's Python modules `iris_speaker`, `iris_latency`
and `iris_work`, which the Python programs still load: a rule changed in one is changed in both.

//! The text of `iris-lamp help`, also printed for a command line with no command and after
//! an unknown command.

pub const USAGE: &str = r##"iris-lamp: voice and shell control of the desk RGB floor lamp over Bluetooth LE.

Usage: iris-lamp <command> [args]       (iris-lamp help prints this list)

  on | off | toggle
  preset NAME            a look from PRESETS ("warm" is the default; "default" is an alias)
  brightness N|up|down   0 to 100; up and down move by 20
  color R G B | NAME     a raw colour (0 to 255 each) or a look by name
  party [NAME|off]       a firmware mode from PARTY_MODES; "off" returns to the last look
  music [SENSITIVITY]    the lamp's own microphone drives it (0 to 100, default 90)
  status | list          the last commanded state (the lamp cannot report), the names
  daemon                 hold the connection and serve the unix socket (the systemd unit)"##;

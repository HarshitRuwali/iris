# Iris on the iPhone and Apple Watch

Talk-to-Iris apps. On the iPhone the orb works both ways: tap it, talk, tap again to send,
or hold it while you talk and let go to send. The recording goes to the voice relay's phone
endpoint on the desk box. When Iris's reply ends in a question, the app listens for the
answer by itself and sends it when you stop talking (a setting makes it listen after every
reply), except after a "Yes or no?" question: that answer needs a press, and the box refuses
a yes or no that did not come from one. A tap while she speaks cuts her off and listens. Follow-ups keep their context on
the box: each phone request gets the last 15 minutes of conversation (desk and phone), and
a yes or no to her question goes back into the same Hermes session. The watch app records
on a tap, sends on the next and hands the recording to the iPhone app, which asks the box
for it. The reply
comes back as text and as audio in Iris's own voice. The endpoint, its tokens and its API
are described in [Phone and watch](../../docs/voice/phone.md).

## What is here

- `Iris/`: the iPhone app (SwiftUI, iOS 18 or later). It records 16 kHz mono 16-bit WAV,
  the format the box takes, so it never converts its own recordings. The box URL is kept
  in the app's settings and the device token in the Keychain.
- `IrisWatch/`: the watch app (watchOS 11 or later). The watch has no Tailscale, so it
  records AAC (at most 15 s, so a WatchConnectivity message stays under about 64 KB) and
  sends it to the iPhone app.
- `IrisWidgets/`: the widget extension (in the iPhone app): the "Talk to Iris" widget for
  the Home Screen and the Lock Screen, and the "Talk to Iris" control for Control Center,
  the Lock Screen controls and the Action Button.
- `Intents/`: `TalkIntent`, the one action behind the widget, the control and the app
  shortcut. It opens the app and toggles listening: the first press starts it, the next
  one sends (a tap on the big button sends too). Compiled into the app and the extension.
- `Shared/`: the reply types and the watch limits, compiled into both apps.
- `Config/`: `Iris.xcconfig` (placeholder signing values, includes the untracked
  `Local.xcconfig`) and `Local.xcconfig.example`.
- `Iris.xcodeproj`: one project, three targets; the iPhone app embeds the watch app and the
  widget extension. The source folders are synchronised groups, so a new Swift file needs
  no project edit. The shared schemes are in `xcshareddata/`.

## Building

The apps build only on a Mac with Xcode. Builds run on the MacBook Pro first (the Air is
the fallback), and only when the owner asks. A compile check with no signing:

```sh
xcodebuild -project Iris.xcodeproj -scheme Iris -destination 'generic/platform=iOS Simulator' \
  -derivedDataPath build/dd CODE_SIGNING_ALLOWED=NO build
xcodebuild -project Iris.xcodeproj -scheme IrisWatch -destination 'generic/platform=watchOS Simulator' \
  -derivedDataPath build/dd CODE_SIGNING_ALLOWED=NO build
```

## On the phone and the watch

The apps are signed with a free personal team: the profiles last 7 days and there are no
push notifications.

1. In Xcode, Settings, Accounts: sign in with the Apple ID. Open `Iris.xcodeproj`; both
   targets take their bundle id and team from `Config/Local.xcconfig`, which git ignores:
   copy `Config/Local.xcconfig.example` to it and set `IRIS_BUNDLE_ID` (a personal team
   needs a bundle id nobody else has registered) and `DEVELOPMENT_TEAM` (your Apple team
   id). The watch app and the widget extension take `<IRIS_BUNDLE_ID>.watchkitapp` and
   `<IRIS_BUNDLE_ID>.widgets`, and the watch app's companion id follows
   `IRIS_BUNDLE_ID`. Without the file the project builds with the placeholder
   `com.example.iris` and no team (the unsigned compile check above).
2. Connect the iPhone, turn on Developer Mode on it (and on the watch), choose the iPhone
   as the run destination and run the `Iris` scheme. The watch app installs with it. Use
   the cable: over Wi-Fi, Tailscale on the phone can block Xcode's device connection
   (CoreDeviceError 4016). The first run copies the phone's OS symbols, which takes a
   few minutes once.
3. On the box, make the device's token: `iris-phone add iphone`.
4. In the app's settings: the URL `https://<the box's tailnet name>/iris` (the field starts
   with a placeholder; only https is accepted) and the token, then Save and test. The Tailscale app must be connected.
5. Every 7 days, run from Xcode again to renew the profile.

## Starting Iris without opening the app

All of these run "Talk to Iris": the app opens listening, and the same press again sends.

- Action Button: Settings, Action Button, Controls, then "Talk to Iris" (or Shortcut, Iris,
  "Talk to Iris").
- Home Screen: touch and hold an empty spot, Edit, Add Widget, Iris.
- Lock Screen: touch and hold the Lock Screen, Customize, Lock Screen, then the widget
  row (round or rectangular "Talk to Iris"), or replace one of the two bottom controls.
- Control Center: Edit, Add a Control, Iris.
- Siri: "Talk to Iris" or "Ask Iris".

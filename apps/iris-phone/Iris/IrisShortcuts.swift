import AppIntents

/// The app shortcut: "Talk to Iris" in Siri, Spotlight and the Shortcuts app, and a choice
/// for the Action Button (Settings, Action Button, Shortcut).
struct IrisShortcuts: AppShortcutsProvider {
    static var appShortcuts: [AppShortcut] {
        AppShortcut(
            intent: TalkIntent(),
            phrases: ["Talk to \(.applicationName)", "Ask \(.applicationName)"],
            shortTitle: "Talk to Iris",
            systemImageName: "mic.fill"
        )
    }
}

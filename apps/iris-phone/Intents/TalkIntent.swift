import AppIntents

/// "Talk to Iris": opens the app and toggles listening (start, or stop and send). The
/// widgets, the control (Control Center, Lock Screen, the Action Button) and the app
/// shortcut all run this one intent. It is compiled into the app and the widget extension;
/// `openAppWhenRun` makes the system run it in the app, where TalkRequests reaches the
/// AppModel.
struct TalkIntent: AppIntent {
    static let title: LocalizedStringResource = "Talk to Iris"
    static let description = IntentDescription("Opens Iris and starts listening; run it again to send.")
    static let openAppWhenRun = true

    @MainActor
    func perform() async throws -> some IntentResult {
        TalkRequests.request()
        return .result()
    }
}

/// Hands a TalkIntent to the app's AppModel. A request that comes before the model exists
/// (the intent launched the app) waits until the model registers.
@MainActor
enum TalkRequests {
    private static var handler: (() -> Void)?
    private static var pending = false

    static func request() {
        if let handler {
            handler()
        } else {
            pending = true
        }
    }

    static func register(_ newHandler: @escaping () -> Void) {
        handler = newHandler
        if pending {
            pending = false
            newHandler()
        }
    }
}

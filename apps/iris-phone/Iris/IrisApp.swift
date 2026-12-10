import SwiftUI

@main
struct IrisApp: App {
    @StateObject private var model = AppModel()

    init() {
        Recorder.removeLeftovers()
        WatchBridge.shared.activate()
    }

    var body: some Scene {
        WindowGroup {
            ContentView()
                .environmentObject(model)
        }
    }
}

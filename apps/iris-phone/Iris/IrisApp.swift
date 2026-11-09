import SwiftUI

@main
struct IrisApp: App {
    @StateObject private var model = AppModel()

    init() {
        WatchBridge.shared.activate()
    }

    var body: some Scene {
        WindowGroup {
            ContentView()
                .environmentObject(model)
        }
    }
}

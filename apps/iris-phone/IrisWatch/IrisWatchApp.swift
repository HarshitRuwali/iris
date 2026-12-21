import SwiftUI

@main
struct IrisWatchApp: App {
    @StateObject private var model = WatchModel()

    var body: some Scene {
        WindowGroup {
            WatchView().environmentObject(model)
        }
    }
}

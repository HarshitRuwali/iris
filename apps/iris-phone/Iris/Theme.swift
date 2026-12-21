import SwiftUI

/// Colours shared by the screens.
enum Theme {
    static let background = LinearGradient(
        colors: [Color(red: 0.03, green: 0.04, blue: 0.10), Color(red: 0.08, green: 0.05, blue: 0.17)],
        startPoint: .top, endPoint: .bottom)
    static let you = LinearGradient(
        colors: [Color(red: 0.42, green: 0.36, blue: 0.98), Color(red: 0.62, green: 0.32, blue: 0.95)],
        startPoint: .topLeading, endPoint: .bottomTrailing)

    static func orbColors(_ phase: AppModel.Phase) -> [Color] {
        switch phase {
        case .idle: return [.indigo, .purple, .cyan, .indigo]
        case .listening: return [.pink, .orange, .red, .pink]
        case .thinking: return [.blue, .cyan, .indigo, .blue]
        case .speaking: return [.teal, .mint, .cyan, .teal]
        }
    }
}

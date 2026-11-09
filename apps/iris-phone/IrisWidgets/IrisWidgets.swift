import AppIntents
import SwiftUI
import WidgetKit

/// The widget extension: the "Talk to Iris" widget (Home Screen and Lock Screen) and the
/// "Talk to Iris" control (Control Center, Lock Screen, Action Button). Both run TalkIntent,
/// which opens the app and toggles listening.
@main
struct IrisWidgets: WidgetBundle {
    var body: some Widget {
        TalkWidget()
        TalkControl()
    }
}

struct TalkEntry: TimelineEntry {
    let date: Date
}

/// The widget never changes, so its timeline is one entry.
struct TalkProvider: TimelineProvider {
    func placeholder(in context: Context) -> TalkEntry { TalkEntry(date: .now) }

    func getSnapshot(in context: Context, completion: @escaping (TalkEntry) -> Void) {
        completion(TalkEntry(date: .now))
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<TalkEntry>) -> Void) {
        completion(Timeline(entries: [TalkEntry(date: .now)], policy: .never))
    }
}

struct TalkWidgetView: View {
    @Environment(\.widgetFamily) private var family

    var body: some View {
        Button(intent: TalkIntent()) { label }
            .buttonStyle(.plain)
            .containerBackground(.fill.tertiary, for: .widget)
    }

    @ViewBuilder private var label: some View {
        switch family {
        case .accessoryCircular:
            ZStack {
                AccessoryWidgetBackground()
                Image(systemName: "mic.fill").font(.title2)
            }
            .widgetAccentable()
        case .accessoryRectangular:
            Label("Talk to Iris", systemImage: "mic.fill")
                .font(.headline)
                .widgetAccentable()
        default:
            VStack(spacing: 8) {
                Image(systemName: "mic.circle.fill")
                    .font(.system(size: 56))
                    .foregroundStyle(.tint)
                Text("Talk to Iris").font(.headline)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }
}

struct TalkWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "IrisTalk", provider: TalkProvider()) { _ in
            TalkWidgetView()
        }
        .configurationDisplayName("Talk to Iris")
        .description("Opens Iris listening. Tap again in the app to send.")
        .supportedFamilies([.systemSmall, .accessoryCircular, .accessoryRectangular])
    }
}

/// For Control Center, the Lock Screen controls and the Action Button: press to start
/// listening, press again to send.
struct TalkControl: ControlWidget {
    var body: some ControlWidgetConfiguration {
        StaticControlConfiguration(kind: "com.harshitruwali.iris.talk") {
            ControlWidgetButton(action: TalkIntent()) {
                Label("Talk to Iris", systemImage: "mic.fill")
            }
        }
        .displayName("Talk to Iris")
        .description("Press to start listening, press again to send.")
    }
}

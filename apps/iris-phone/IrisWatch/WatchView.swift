import SwiftUI

struct WatchView: View {
    @EnvironmentObject private var model: WatchModel

    var body: some View {
        ScrollView {
            VStack(spacing: 10) {
                Button { Task { await model.tapped() } } label: { orb }
                    .buttonStyle(.plain)
                    .disabled(model.phase == .waiting)
                    .accessibilityLabel(caption)
                Text(caption)
                    .font(.footnote.weight(.medium))
                    .foregroundStyle(.secondary)
                if let error = model.error {
                    Text(error).font(.footnote).foregroundStyle(.red).multilineTextAlignment(.center)
                }
                if !model.heard.isEmpty {
                    Text(model.heard)
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                        .frame(maxWidth: .infinity, alignment: .trailing)
                }
                if !model.reply.isEmpty {
                    Text(model.reply)
                        .padding(10)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(.white.opacity(0.1), in: RoundedRectangle(cornerRadius: 14))
                }
            }
            .padding(.horizontal, 4)
        }
    }

    private var orb: some View {
        TimelineView(.animation) { context in
            let t = context.date.timeIntervalSinceReferenceDate
            ZStack {
                Circle()
                    .fill(AngularGradient(colors: colors, center: .center,
                                          angle: .degrees(t * (model.phase == .waiting ? 240 : 40))))
                    .shadow(color: colors[0].opacity(0.6), radius: model.phase == .recording ? 14 : 8)
                Image(systemName: icon)
                    .font(.system(size: 28, weight: .semibold))
                    .foregroundStyle(.white)
            }
            .frame(width: 86, height: 86)
            .scaleEffect(model.phase == .recording ? 1 + 0.04 * sin(t * 6) : 1)
        }
    }

    private var colors: [Color] {
        switch model.phase {
        case .idle: return [.indigo, .purple, .cyan, .indigo]
        case .recording: return [.pink, .orange, .red, .pink]
        case .waiting: return [.blue, .cyan, .indigo, .blue]
        }
    }

    private var icon: String {
        switch model.phase {
        case .idle: return "mic.fill"
        case .recording: return "waveform"
        case .waiting: return "ellipsis"
        }
    }

    private var caption: String {
        switch model.phase {
        case .idle: return "Tap to talk"
        case .recording: return "Tap to send"
        case .waiting: return "Thinking"
        }
    }
}

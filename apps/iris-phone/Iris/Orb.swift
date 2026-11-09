import SwiftUI

/// The talk button: a slowly turning gradient orb. Its rings follow `level` (his voice while
/// listening, hers while speaking); it breathes when idle and spins fast while thinking.
struct Orb: View {
    let phase: AppModel.Phase
    let level: Double

    var body: some View {
        TimelineView(.animation) { context in
            let t = context.date.timeIntervalSinceReferenceDate
            let pulse = phase == .idle ? 0.06 * (1 + sin(t * 1.6)) : level
            ZStack {
                ForEach(0..<3, id: \.self) { i in
                    Circle()
                        .stroke(LinearGradient(colors: Theme.orbColors(phase), startPoint: .top,
                                               endPoint: .bottom),
                                lineWidth: 1.5)
                        .opacity(0.45 - Double(i) * 0.13)
                        .scaleEffect(1.08 + pulse * 0.32 * Double(i + 1))
                }
                Circle()
                    .fill(AngularGradient(colors: Theme.orbColors(phase), center: .center,
                                          angle: .degrees(t * speed)))
                    .overlay(Circle().fill(.white.opacity(0.10)).blur(radius: 18).offset(y: -22))
                    .shadow(color: Theme.orbColors(phase)[0].opacity(0.55), radius: 22 + pulse * 40)
                    .scaleEffect(1 + pulse * 0.06)
                Image(systemName: icon)
                    .font(.system(size: 38, weight: .semibold))
                    .foregroundStyle(.white)
                    .symbolEffect(.variableColor.iterative, isActive: phase == .thinking)
                    .contentTransition(.symbolEffect(.replace))
            }
            .frame(width: 128, height: 128)
        }
        .frame(width: 230, height: 230)
        .animation(.easeInOut(duration: 0.25), value: phase)
    }

    private var speed: Double {
        switch phase {
        case .idle: return 20
        case .listening: return 60
        case .thinking: return 240
        case .speaking: return 45
        }
    }

    private var icon: String {
        switch phase {
        case .idle: return "mic.fill"
        case .listening: return "waveform"
        case .thinking: return "ellipsis"
        case .speaking: return "speaker.wave.2.fill"
        }
    }
}

import SwiftUI

struct ContentView: View {
    @EnvironmentObject private var model: AppModel
    @GestureState private var pressing = false
    @State private var typing = false
    @State private var typed = ""
    @State private var showSettings = false
    @FocusState private var fieldFocused: Bool

    private let suggestions = [
        "How's the homelab?", "Set a timer for 10 minutes", "What's on today?", "Play my daylist",
    ]

    var body: some View {
        ZStack {
            Theme.background.ignoresSafeArea()
            VStack(spacing: 0) {
                header
                if model.exchanges.isEmpty && model.phase != .thinking {
                    welcome
                } else {
                    conversation
                }
                if let error = model.error { errorBanner(error) }
                controls
            }
        }
        .preferredColorScheme(.dark)
        .sheet(isPresented: $showSettings) { SettingsView() }
        .sensoryFeedback(trigger: model.phase) { old, new in
            switch (old, new) {
            case (_, .listening): return .start
            case (.listening, .thinking): return .stop
            default: return nil
            }
        }
        .sensoryFeedback(.error, trigger: model.error)
    }

    // MARK: - Pieces

    private var header: some View {
        HStack {
            Text("Iris")
                .font(.system(.title2, design: .rounded).weight(.semibold))
                .foregroundStyle(.white)
            Spacer()
            Button { showSettings = true } label: {
                Image(systemName: "gearshape.fill")
                    .font(.title3)
                    .foregroundStyle(.white.opacity(0.7))
                    .padding(10)
                    .background(.white.opacity(0.08), in: Circle())
            }
            .accessibilityLabel("Settings")
        }
        .padding(.horizontal, 20)
        .padding(.top, 8)
    }

    private var welcome: some View {
        VStack(spacing: 14) {
            Spacer()
            Text("Hi, I'm Iris")
                .font(.system(size: 34, weight: .bold, design: .rounded))
                .foregroundStyle(.white)
            Text("Tap the orb and talk, or hold it while you speak.")
                .font(.callout)
                .foregroundStyle(.white.opacity(0.6))
                .multilineTextAlignment(.center)
            FlowRow(items: suggestions) { s in
                Button { model.send(text: s) } label: {
                    Text(s)
                        .font(.subheadline)
                        .foregroundStyle(.white.opacity(0.9))
                        .padding(.horizontal, 14)
                        .padding(.vertical, 8)
                        .background(.white.opacity(0.08), in: Capsule())
                        .overlay(Capsule().stroke(.white.opacity(0.12)))
                }
            }
            .padding(.top, 8)
            Spacer()
        }
        .padding(.horizontal, 24)
    }

    private var conversation: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(spacing: 14) {
                    ForEach(model.exchanges) { ex in
                        Bubble(text: ex.you.isEmpty ? "(nothing heard)" : ex.you, mine: true)
                        Bubble(text: ex.iris, mine: false, path: ex.path,
                               onReplay: ex.audio == nil ? nil : { model.replay(ex) })
                            .id(ex.id)
                    }
                    if model.phase == .thinking {
                        TypingBubble().id("typing")
                    }
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 12)
            }
            .scrollIndicators(.hidden)
            .onChange(of: model.exchanges.count) {
                if let last = model.exchanges.last?.id {
                    withAnimation { proxy.scrollTo(last, anchor: .bottom) }
                }
            }
            .onChange(of: model.phase) {
                if model.phase == .thinking { withAnimation { proxy.scrollTo("typing", anchor: .bottom) } }
            }
        }
    }

    private func errorBanner(_ text: String) -> some View {
        Label(text, systemImage: "exclamationmark.triangle.fill")
            .font(.footnote)
            .foregroundStyle(.white)
            .padding(.horizontal, 14)
            .padding(.vertical, 10)
            .background(.red.opacity(0.25), in: RoundedRectangle(cornerRadius: 14))
            .padding(.horizontal, 20)
            .transition(.move(edge: .bottom).combined(with: .opacity))
    }

    private var controls: some View {
        VStack(spacing: 6) {
            if typing { inputField }
            Orb(phase: model.phase, level: model.level)
                .contentShape(Circle())
                // pressing is true for the whole touch and resets on release or cancel
                .gesture(DragGesture(minimumDistance: 0).updating($pressing) { _, s, _ in s = true })
                .onChange(of: pressing) { _, down in
                    if down { model.pressDown() } else { model.pressUp() }
                }
                .accessibilityLabel(status)
                .accessibilityAddTraits(.isButton)
            HStack {
                Spacer().frame(width: 44)
                Spacer()
                Text(status)
                    .font(.subheadline.weight(.medium))
                    .foregroundStyle(.white.opacity(0.75))
                    .contentTransition(.opacity)
                    .animation(.easeInOut, value: status)
                Spacer()
                Button {
                    withAnimation(.spring) { typing.toggle() }
                    fieldFocused = typing
                } label: {
                    Image(systemName: typing ? "keyboard.chevron.compact.down" : "keyboard")
                        .foregroundStyle(.white.opacity(0.7))
                        .frame(width: 44, height: 44)
                }
                .accessibilityLabel(typing ? "Hide keyboard" : "Type instead")
            }
            .padding(.horizontal, 16)
        }
        .padding(.bottom, 8)
    }

    private var inputField: some View {
        HStack(spacing: 10) {
            TextField("Message Iris", text: $typed, axis: .vertical)
                .lineLimit(1...4)
                .focused($fieldFocused)
                .submitLabel(.send)
                .onSubmit(sendTyped)
                .foregroundStyle(.white)
                .padding(.horizontal, 16)
                .padding(.vertical, 10)
                .background(.white.opacity(0.08), in: RoundedRectangle(cornerRadius: 20))
            Button(action: sendTyped) {
                Image(systemName: "arrow.up.circle.fill")
                    .font(.system(size: 32))
                    .foregroundStyle(typed.isEmpty ? AnyShapeStyle(Color.white.opacity(0.3)) : AnyShapeStyle(Theme.you))
            }
            .disabled(typed.isEmpty)
        }
        .padding(.horizontal, 16)
        .transition(.move(edge: .bottom).combined(with: .opacity))
    }

    private var status: String {
        switch model.phase {
        case .idle: return "Tap or hold to talk"
        case .listening:
            if model.followingUp { return "Listening for your reply" }
            return model.holding ? "Listening, let go to send" : "Listening, tap to send"
        case .thinking: return "Thinking"
        case .speaking: return "Tap to interrupt"
        }
    }

    private func sendTyped() {
        let text = typed
        typed = ""
        model.send(text: text)
    }
}

/// One message. Iris's side shows which part of her answered and, when there is audio, a
/// button to hear it again.
struct Bubble: View {
    let text: String
    let mine: Bool
    var path: String?
    var onReplay: (() -> Void)?

    var body: some View {
        HStack(alignment: .bottom) {
            if mine { Spacer(minLength: 48) }
            VStack(alignment: .leading, spacing: 6) {
                Text(text)
                    .foregroundStyle(.white)
                    .textSelection(.enabled)
                if !mine { footer }
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 10)
            .background {
                if mine {
                    RoundedRectangle(cornerRadius: 20).fill(Theme.you)
                } else {
                    RoundedRectangle(cornerRadius: 20).fill(.white.opacity(0.08))
                        .overlay(RoundedRectangle(cornerRadius: 20).stroke(.white.opacity(0.08)))
                }
            }
            if !mine { Spacer(minLength: 48) }
        }
    }

    private var footer: some View {
        HStack(spacing: 10) {
            if let path, let info = Self.paths[path] {
                Label(info.name, systemImage: info.icon)
                    .font(.caption2)
                    .foregroundStyle(.white.opacity(0.45))
            }
            if let onReplay {
                Button(action: onReplay) {
                    Image(systemName: "play.circle.fill").foregroundStyle(.white.opacity(0.6))
                }
                .accessibilityLabel("Play again")
            }
        }
    }

    static let paths: [String: (icon: String, name: String)] = [
        "local": ("bolt.fill", "on the box"),
        "fast": ("hare.fill", "fast"),
        "hermes": ("sparkles", "Hermes"),
    ]
}

/// Three dots while Iris thinks.
struct TypingBubble: View {
    var body: some View {
        HStack {
            TimelineView(.animation) { context in
                let t = context.date.timeIntervalSinceReferenceDate
                HStack(spacing: 6) {
                    ForEach(0..<3, id: \.self) { i in
                        Circle()
                            .fill(.white.opacity(0.7))
                            .frame(width: 7, height: 7)
                            .scaleEffect(0.6 + 0.4 * (1 + sin(t * 5 - Double(i) * 0.7)) / 2)
                    }
                }
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 14)
            .background(.white.opacity(0.08), in: RoundedRectangle(cornerRadius: 20))
            Spacer()
        }
    }
}

/// Wraps its items onto as many centred rows as they need.
struct FlowRow<Item: Hashable, Content: View>: View {
    let items: [Item]
    let content: (Item) -> Content

    init(items: [Item], @ViewBuilder content: @escaping (Item) -> Content) {
        self.items = items
        self.content = content
    }

    var body: some View {
        FlowLayout(spacing: 8) {
            ForEach(items, id: \.self) { content($0) }
        }
    }
}

struct FlowLayout: Layout {
    var spacing: CGFloat

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        let rows = rows(width: proposal.width ?? .infinity, subviews: subviews)
        let height = rows.map(\.height).reduce(0, +) + spacing * CGFloat(max(rows.count - 1, 0))
        return CGSize(width: proposal.width ?? rows.map(\.width).max() ?? 0, height: height)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        var y = bounds.minY
        for row in rows(width: bounds.width, subviews: subviews) {
            var x = bounds.minX + (bounds.width - row.width) / 2
            for i in row.indices {
                let size = subviews[i].sizeThatFits(.unspecified)
                subviews[i].place(at: CGPoint(x: x, y: y), proposal: ProposedViewSize(size))
                x += size.width + spacing
            }
            y += row.height + spacing
        }
    }

    private struct Row { var indices: [Int] = []; var width: CGFloat = 0; var height: CGFloat = 0 }

    private func rows(width: CGFloat, subviews: Subviews) -> [Row] {
        var rows = [Row()]
        for (i, view) in subviews.enumerated() {
            let size = view.sizeThatFits(.unspecified)
            let extra = rows[rows.count - 1].indices.isEmpty ? 0 : spacing
            if rows[rows.count - 1].width + extra + size.width > width, !rows[rows.count - 1].indices.isEmpty {
                rows.append(Row())
            }
            let gap = rows[rows.count - 1].indices.isEmpty ? 0 : spacing
            rows[rows.count - 1].indices.append(i)
            rows[rows.count - 1].width += gap + size.width
            rows[rows.count - 1].height = max(rows[rows.count - 1].height, size.height)
        }
        return rows
    }
}

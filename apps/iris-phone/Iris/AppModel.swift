import AVFoundation
import Foundation

/// One request and its reply, newest last.
struct Exchange: Identifiable {
    let id = UUID()
    var you: String
    var iris: String
    var path: String
    var audio: Data?
}

/// The talk loop. The orb works both ways: a quick tap starts listening and the next tap
/// sends; a press held past `tapMax` sends when it is let go. After a reply that asks
/// something (or after every reply, with the setting on) the app listens for the answer on
/// its own and sends when he stops talking. A tap while Iris speaks cuts her off and
/// listens.
@MainActor
final class AppModel: ObservableObject {
    enum Phase: Equatable { case idle, listening, thinking, speaking }

    /// A press shorter than this is a tap (listening stays on until the next tap).
    static let tapMax: TimeInterval = 0.35
    /// Follow-up listening: speech is louder than this (dBFS, average power; approximate,
    /// the phone's own gain control moves it), silence after speech this long sends, and
    /// nothing said for `followUpWait` ends it quietly.
    static let speechDB: Float = -38
    static let endSilence: TimeInterval = 1.0
    static let followUpWait: TimeInterval = 6

    @Published private(set) var phase: Phase = .idle
    @Published private(set) var exchanges: [Exchange] = []
    @Published private(set) var level: Double = 0
    @Published private(set) var holding = false
    @Published private(set) var followingUp = false
    @Published var error: String?

    private let recorder = Recorder()
    private let speaker = Speaker()
    private var meter: Timer?
    private var pressStarted = false
    private var pressDownAt = Date.distantPast
    private var listenStarted = Date.distantPast
    private var heardSpeech = false
    private var silenceSince: Date?

    init() {
        // the widgets, the control and the Action Button toggle listening (TalkIntent)
        TalkRequests.register { [weak self] in self?.toggle() }
        speaker.onFinish = { [weak self] in self?.finishedSpeaking() }
    }

    // MARK: - Input

    /// A finger came down on the orb.
    func pressDown() {
        switch phase {
        case .idle, .speaking:
            pressStarted = true
            pressDownAt = Date()
            holding = true
            listen(followUp: false)
        case .listening, .thinking:
            pressStarted = false  // a second tap: its release sends
        }
    }

    /// The finger came up (or the gesture was cancelled).
    func pressUp() {
        holding = false
        guard phase == .listening else { return }
        if pressStarted, Date().timeIntervalSince(pressDownAt) < Self.tapMax {
            return  // a tap: keep listening until the next tap
        }
        send()
    }

    /// The Action Button, a widget or "Talk to Iris": start listening, or send.
    func toggle() {
        switch phase {
        case .idle, .speaking: listen(followUp: false)
        case .listening: send()
        case .thinking: break
        }
    }

    func send(text: String) {
        let text = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty, phase == .idle || phase == .speaking else { return }
        speaker.stop()
        ask { try await $0.ask(text: text) }
    }

    func replay(_ exchange: Exchange) {
        guard phase == .idle || phase == .speaking, let audio = exchange.audio else { return }
        speak(audio, reply: nil)
    }

    // MARK: - Listening

    private func listen(followUp: Bool) {
        speaker.stop()
        error = nil
        followingUp = followUp
        heardSpeech = false
        silenceSince = nil
        listenStarted = Date()
        phase = .listening
        Task { await startRecorder() }
    }

    private func startRecorder() async {
        guard await Recorder.permission() else {
            stopListening()
            error = "Microphone access is off. Turn it on in Settings, Iris."
            return
        }
        guard phase == .listening else { return }  // sent or cancelled while asking
        do {
            try recorder.start()
            startMeter()
        } catch {
            stopListening()
            self.error = "Could not start recording."
        }
    }

    private func send() {
        let wav = recorder.stop()
        stopMeter()
        followingUp = false
        guard let wav, wav.count >= Recorder.minBytes else {
            phase = .idle
            error = IrisError.tooShort.errorDescription
            return
        }
        ask { try await $0.ask(wav: wav) }
    }

    private func stopListening() {
        _ = recorder.stop()
        stopMeter()
        followingUp = false
        phase = .idle
    }

    private func startMeter() {
        meter?.invalidate()
        meter = Timer.scheduledTimer(withTimeInterval: 0.05, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.tick() }
        }
    }

    private func stopMeter() {
        meter?.invalidate()
        meter = nil
        level = 0
    }

    private func tick() {
        if phase == .speaking {
            level = Self.normalized(speaker.power())
            return
        }
        guard phase == .listening, let db = recorder.power() else { return }
        level = Self.normalized(db)
        if followingUp { endpoint(db) }
    }

    /// Follow-up listening ends by itself: on silence after speech it sends, and when
    /// nothing is said it stops quietly.
    private func endpoint(_ db: Float) {
        let now = Date()
        if db > Self.speechDB {
            heardSpeech = true
            silenceSince = nil
        } else if heardSpeech {
            let since = silenceSince ?? now
            silenceSince = since
            if now.timeIntervalSince(since) >= Self.endSilence { send() }
        } else if now.timeIntervalSince(listenStarted) >= Self.followUpWait {
            stopListening()
        }
    }

    static func normalized(_ db: Float?) -> Double {
        guard let db else { return 0 }
        return Double(max(0, min(1, (db + 50) / 45)))
    }

    // MARK: - Asking and speaking

    private func ask(_ call: @escaping (IrisClient) async throws -> AskReply) {
        phase = .thinking
        Task {
            do {
                let reply = try await call(try Settings.client())
                let audio = reply.audioData
                exchanges.append(Exchange(you: reply.transcript, iris: reply.reply,
                                          path: reply.path, audio: audio))
                if let audio {
                    speak(audio, reply: reply.reply)
                } else {
                    finishedSpeaking(reply: reply.reply)
                }
            } catch {
                self.error = error.localizedDescription
                phase = .idle
            }
        }
    }

    private var lastReply: String?

    private func speak(_ audio: Data, reply: String?) {
        lastReply = reply
        guard speaker.play(audio) else {
            finishedSpeaking(reply: reply)
            return
        }
        phase = .speaking
        startMeter()
    }

    private func finishedSpeaking() {
        finishedSpeaking(reply: lastReply)
    }

    /// After a reply: listen for the answer when Iris asked something, or always with the
    /// setting on; a replayed reply (`reply` nil) never opens listening.
    private func finishedSpeaking(reply: String?) {
        stopMeter()
        lastReply = nil
        guard phase == .speaking || phase == .thinking else { return }
        let asked = reply?.trimmingCharacters(in: .whitespacesAndNewlines).hasSuffix("?") ?? false
        if reply != nil, asked || Settings.followUpAlways {
            listen(followUp: true)
        } else {
            phase = .idle
        }
    }
}

import AVFoundation
import Foundation
import WatchConnectivity

/// Tap to record (AAC, at most WatchLimits.maxSeconds), tap again to send through the
/// iPhone, then show and play the reply.
@MainActor
final class WatchModel: ObservableObject {
    enum Phase { case idle, recording, waiting }

    @Published var phase: Phase = .idle
    @Published var heard = ""
    @Published var reply = ""
    @Published var error: String?

    private let link = PhoneLink()
    private var recorder: AVAudioRecorder?
    private var file: URL?
    private var player: AVAudioPlayer?

    init() { link.activate() }

    func tapped() async {
        switch phase {
        case .idle: await start()
        case .recording: await finish()
        case .waiting: break
        }
    }

    private func start() async {
        error = nil
        player?.stop()
        guard await AVAudioApplication.requestRecordPermission() else {
            error = "Microphone access is off."
            return
        }
        do {
            let session = AVAudioSession.sharedInstance()
            try session.setCategory(.playAndRecord, mode: .default)
            try session.setActive(true)
            let url = FileManager.default.temporaryDirectory
                .appendingPathComponent("iris-\(UUID().uuidString).m4a")
            let rec = try AVAudioRecorder(url: url, settings: [
                AVFormatIDKey: kAudioFormatMPEG4AAC,
                AVSampleRateKey: WatchLimits.sampleRate,
                AVNumberOfChannelsKey: 1,
                AVEncoderBitRateKey: WatchLimits.bitRate,
            ])
            guard rec.record(forDuration: WatchLimits.maxSeconds) else { throw PhoneLink.Failure.record }
            recorder = rec
            file = url
            phase = .recording
        } catch {
            self.error = "Could not start recording."
        }
    }

    private func finish() async {
        recorder?.stop()
        recorder = nil
        guard let url = file else { phase = .idle; return }
        file = nil
        let data = try? Data(contentsOf: url)
        try? FileManager.default.removeItem(at: url)
        guard let data, data.count <= WatchLimits.maxBytes else {
            phase = .idle
            error = "That recording was too long."
            return
        }
        phase = .waiting
        defer { phase = .idle }
        do {
            let answer = try await link.ask(data)
            if let err = answer.error { error = err; return }
            heard = answer.transcript
            reply = answer.reply
            play(answer.audio)
        } catch {
            self.error = error.localizedDescription
        }
    }

    private func play(_ aac: Data?) {
        guard let aac else { return }
        try? AVAudioSession.sharedInstance().setCategory(.playback, mode: .spokenAudio)
        try? AVAudioSession.sharedInstance().setActive(true)
        player = try? AVAudioPlayer(data: aac)
        player?.play()
    }
}

/// The watch's side of WatchConnectivity: one message per recording, answered by the
/// iPhone app (WatchBridge) with a JSON WatchReply.
final class PhoneLink: NSObject, WCSessionDelegate {
    enum Failure: LocalizedError {
        case unreachable, record, badReply
        var errorDescription: String? {
            switch self {
            case .unreachable: return "The iPhone is not reachable."
            case .record: return "Could not record."
            case .badReply: return "The iPhone sent no reply."
            }
        }
    }

    func activate() {
        guard WCSession.isSupported() else { return }
        WCSession.default.delegate = self
        WCSession.default.activate()
    }

    func ask(_ m4a: Data) async throws -> WatchReply {
        let session = WCSession.default
        guard session.activationState == .activated, session.isReachable else {
            throw Failure.unreachable
        }
        return try await withCheckedThrowingContinuation { cont in
            session.sendMessageData(m4a, replyHandler: { data in
                if let reply = try? JSONDecoder().decode(WatchReply.self, from: data) {
                    cont.resume(returning: reply)
                } else {
                    cont.resume(throwing: Failure.badReply)
                }
            }, errorHandler: { cont.resume(throwing: $0) })
        }
    }

    func session(_ session: WCSession, activationDidCompleteWith state: WCSessionActivationState,
                 error: Error?) {}
}

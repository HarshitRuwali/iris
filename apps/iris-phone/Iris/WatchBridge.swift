import Foundation
import UIKit
import WatchConnectivity

/// The watch has no Tailscale, so it hands its recording (AAC, at most 15 s) to this app,
/// which converts it to the box's WAV, asks the box and answers the watch with the reply
/// text and the reply audio as AAC. The watch's message can wake this app in the
/// background; a background task keeps it alive for the box's answer.
final class WatchBridge: NSObject, WCSessionDelegate {
    static let shared = WatchBridge()

    func activate() {
        guard WCSession.isSupported() else { return }
        WCSession.default.delegate = self
        WCSession.default.activate()
    }

    func session(_ session: WCSession, didReceiveMessageData messageData: Data,
                 replyHandler: @escaping (Data) -> Void) {
        Task { @MainActor in
            let once = ReplyOnce(replyHandler)
            let work = Task { await Self.answer(messageData) }
            // iOS gives a background app about 30 s; a Hermes answer can take longer. On
            // expiry the request is cancelled and the watch told; the box still posts the
            // exchange to the voice notes room when it ends.
            let bg = UIApplication.shared.beginBackgroundTask(withName: "iris-watch") {
                work.cancel()
                once.send(WatchReply(error: Self.expired))
            }
            once.send(await work.value)
            UIApplication.shared.endBackgroundTask(bg)
        }
    }

    static let expired = "The iPhone ran out of background time; the answer goes to the voice notes room."

    static func answer(_ m4a: Data) async -> WatchReply {
        do {
            let wav = try AudioConvert.wav16k(from: m4a)
            let ask = try await Settings.client().ask(wav: wav, press: true)
            var out = WatchReply(transcript: ask.transcript, reply: ask.reply, spoken: ask.spoken)
            out.audio = ask.audioData.flatMap { try? AudioConvert.aac(fromWAV: $0) }
            return out
        } catch {
            return WatchReply(error: error.localizedDescription)
        }
    }

    /// The reply as the watch receives it, within the WatchConnectivity size limit: the
    /// audio goes first when it does not fit (JSON carries it as base64), then long text
    /// is cut.
    static func encode(_ reply: WatchReply) -> Data {
        var r = reply
        let encoder = JSONEncoder()
        if let d = try? encoder.encode(r), d.count <= WatchLimits.maxBytes { return d }
        r.audio = nil
        if let d = try? encoder.encode(r), d.count <= WatchLimits.maxBytes { return d }
        r.transcript = String(r.transcript.prefix(1_000))
        r.reply = String(r.reply.prefix(4_000))
        return (try? encoder.encode(r)) ?? Data()
    }

    func session(_ session: WCSession, activationDidCompleteWith state: WCSessionActivationState,
                 error: Error?) {}
    func sessionDidBecomeInactive(_ session: WCSession) {}
    func sessionDidDeactivate(_ session: WCSession) { WCSession.default.activate() }
}

/// Calls a WatchConnectivity reply handler at most once, whichever of the answer and the
/// background-time expiry comes first. Used on the main actor only.
@MainActor
private final class ReplyOnce {
    private var handler: ((Data) -> Void)?

    init(_ handler: @escaping (Data) -> Void) { self.handler = handler }

    func send(_ reply: WatchReply) {
        guard let h = handler else { return }
        handler = nil
        h(WatchBridge.encode(reply))
    }
}

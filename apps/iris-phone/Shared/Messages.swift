import Foundation

/// The JSON `POST /v1/ask` returns (docs/voice-loop.md, "Phone and watch").
struct AskReply: Codable, Equatable {
    var transcript: String
    var reply: String
    var spoken: String
    var path: String
    /// Base64 WAV of the spoken part in Iris's voice, or nil when speech failed.
    var audio: String?
    var ms: Double?
    /// A "Yes or no?" question of Iris's waits for the answer. The app never listens on its
    /// own after such a reply, so the answer is always a press. Absent from older boxes.
    var asksYesNo: Bool?

    enum CodingKeys: String, CodingKey {
        case transcript, reply, spoken, path, audio, ms
        case asksYesNo = "asks_yes_no"
    }

    var audioData: Data? { audio.flatMap { Data(base64Encoded: $0) } }
}

/// What the iPhone sends back to the watch for one recording.
struct WatchReply: Codable {
    var transcript: String = ""
    var reply: String = ""
    var spoken: String = ""
    var error: String?
    /// The spoken part as AAC (m4a), small enough for WatchConnectivity, or nil.
    var audio: Data?
}

/// Limits of the watch path: a WatchConnectivity message stays under about 64 KB, so the
/// watch records at most 15 s of low-rate AAC.
enum WatchLimits {
    static let maxSeconds: TimeInterval = 15
    static let maxBytes = 60_000
    static let sampleRate: Double = 16_000
    static let bitRate = 24_000
}

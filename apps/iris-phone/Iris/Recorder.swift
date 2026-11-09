import AVFoundation

/// Push-to-talk recording straight into the format the box takes: 16 kHz mono 16-bit WAV.
/// The file lives in the app's temporary folder only until it is read back.
final class Recorder {
    /// One second under the box's 60 s limit, so a recorder that overshoots still fits.
    static let maxSeconds: TimeInterval = 59
    /// Under this many bytes (the WAV header and about 0.2 s) a press was a tap, not speech.
    static let minBytes = 44 + 6_400

    private var recorder: AVAudioRecorder?
    private var file: URL?

    static func permission() async -> Bool {
        await AVAudioApplication.requestRecordPermission()
    }

    func start() throws {
        _ = stop()  // never two recorders, never a temp file left behind
        Session.activate()
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("iris-\(UUID().uuidString).wav")
        let settings: [String: Any] = [
            AVFormatIDKey: kAudioFormatLinearPCM,
            AVSampleRateKey: 16_000,
            AVNumberOfChannelsKey: 1,
            AVLinearPCMBitDepthKey: 16,
            AVLinearPCMIsFloatKey: false,
            AVLinearPCMIsBigEndianKey: false,
        ]
        let rec = try AVAudioRecorder(url: url, settings: settings)
        rec.isMeteringEnabled = true
        guard rec.record(forDuration: Self.maxSeconds) else {
            throw IrisError.badReply
        }
        recorder = rec
        file = url
    }

    /// The input level now, in dBFS (average power), or nil when not recording.
    func power() -> Float? {
        guard let rec = recorder, rec.isRecording else { return nil }
        rec.updateMeters()
        return rec.averagePower(forChannel: 0)
    }

    /// The finished recording, nil when there is none; the file is deleted.
    func stop() -> Data? {
        recorder?.stop()
        recorder = nil
        guard let url = file else { return nil }
        file = nil
        defer { try? FileManager.default.removeItem(at: url) }
        return try? Data(contentsOf: url)
    }
}

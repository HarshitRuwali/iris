import AVFoundation

/// Plays a reply and reports when it ends; its level drives the orb while Iris speaks.
final class Speaker: NSObject, AVAudioPlayerDelegate {
    var onFinish: (@MainActor () -> Void)?
    private var player: AVAudioPlayer?

    /// False when the audio cannot be played.
    func play(_ audio: Data) -> Bool {
        stop()
        Session.activate()
        guard let p = try? AVAudioPlayer(data: audio) else { return false }
        p.delegate = self
        p.isMeteringEnabled = true
        player = p
        return p.play()
    }

    /// Stops without reporting an end: the caller moves on itself.
    func stop() {
        player?.delegate = nil
        player?.stop()
        player = nil
    }

    func power() -> Float? {
        guard let p = player, p.isPlaying else { return nil }
        p.updateMeters()
        return p.averagePower(forChannel: 0)
    }

    func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        let done = onFinish
        Task { @MainActor in done?() }
    }
}

/// One audio session for the whole loop: record and play through the speaker, so a
/// follow-up can start listening right after a reply without a route change.
enum Session {
    static func activate() {
        let s = AVAudioSession.sharedInstance()
        try? s.setCategory(.playAndRecord, mode: .default,
                           options: [.defaultToSpeaker, .allowBluetoothA2DP])
        try? s.setActive(true)
    }
}

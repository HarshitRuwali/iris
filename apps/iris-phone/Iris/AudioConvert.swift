import AVFoundation

/// Conversions for the watch path: the watch's AAC to the box's 16 kHz WAV, and the reply
/// WAV to AAC small enough to send back over WatchConnectivity.
enum AudioConvert {
    enum Failure: Error { case format, convert }

    /// Any file AVAudioFile reads (the watch's m4a) as 16 kHz mono 16-bit WAV bytes.
    static func wav16k(from data: Data, ext: String = "m4a") throws -> Data {
        let url = try scratch(data, ext: ext)
        defer { try? FileManager.default.removeItem(at: url) }
        let file = try AVAudioFile(forReading: url)
        guard let target = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16_000,
                                         channels: 1, interleaved: true),
              let converter = AVAudioConverter(from: file.processingFormat, to: target),
              let input = AVAudioPCMBuffer(pcmFormat: file.processingFormat,
                                           frameCapacity: AVAudioFrameCount(file.length))
        else { throw Failure.format }
        try file.read(into: input)
        let ratio = 16_000 / file.processingFormat.sampleRate
        let capacity = AVAudioFrameCount(Double(input.frameLength) * ratio) + 4_096
        guard let output = AVAudioPCMBuffer(pcmFormat: target, frameCapacity: capacity) else {
            throw Failure.format
        }
        var fed = false
        var error: NSError?
        let status = converter.convert(to: output, error: &error) { _, state in
            if fed {
                state.pointee = .endOfStream
                return nil
            }
            fed = true
            state.pointee = .haveData
            return input
        }
        guard status != .error, let samples = output.int16ChannelData else { throw Failure.convert }
        let pcm = Data(bytes: samples[0], count: Int(output.frameLength) * 2)
        return wav(pcm: pcm, rate: 16_000)
    }

    /// The reply WAV as mono AAC at the same sample rate (about 3 KB a second).
    static func aac(fromWAV data: Data) throws -> Data {
        let src = try scratch(data, ext: "wav")
        let dst = FileManager.default.temporaryDirectory
            .appendingPathComponent("iris-\(UUID().uuidString).m4a")
        defer {
            try? FileManager.default.removeItem(at: src)
            try? FileManager.default.removeItem(at: dst)
        }
        let input = try AVAudioFile(forReading: src)
        guard let buffer = AVAudioPCMBuffer(pcmFormat: input.processingFormat,
                                            frameCapacity: AVAudioFrameCount(input.length))
        else { throw Failure.format }
        try input.read(into: buffer)
        do {
            let out = try AVAudioFile(forWriting: dst, settings: [
                AVFormatIDKey: kAudioFormatMPEG4AAC,
                AVSampleRateKey: input.processingFormat.sampleRate,
                AVNumberOfChannelsKey: 1,
                AVEncoderBitRateKey: WatchLimits.bitRate,
            ], commonFormat: input.processingFormat.commonFormat,
               interleaved: input.processingFormat.isInterleaved)
            try out.write(from: buffer)
        }  // the file is closed (and its header written) when `out` goes away
        return try Data(contentsOf: dst)
    }

    /// A canonical 44-byte RIFF header in front of little-endian 16-bit mono PCM.
    static func wav(pcm: Data, rate: Int) -> Data {
        var d = Data()
        func put(_ s: String) { d.append(contentsOf: Array(s.utf8)) }
        func u32(_ v: Int) { withUnsafeBytes(of: UInt32(v).littleEndian) { d.append(contentsOf: $0) } }
        func u16(_ v: Int) { withUnsafeBytes(of: UInt16(v).littleEndian) { d.append(contentsOf: $0) } }
        put("RIFF"); u32(36 + pcm.count); put("WAVE")
        put("fmt "); u32(16); u16(1); u16(1); u32(rate); u32(rate * 2); u16(2); u16(16)
        put("data"); u32(pcm.count)
        d.append(pcm)
        return d
    }

    private static func scratch(_ data: Data, ext: String) throws -> URL {
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("iris-\(UUID().uuidString).\(ext)")
        try data.write(to: url)
        return url
    }
}

import Foundation

enum IrisError: LocalizedError {
    case notConfigured
    case http(Int, String)
    case badReply
    case tooShort

    var errorDescription: String? {
        switch self {
        case .notConfigured: return "Set the box URL (https) and the device token in Settings."
        case let .http(code, msg):
            switch code {
            case 401: return "The box refused the token (401). Check it in Settings."
            case 503: return "Speech to text is not running on the box (503)."
            default: return "The box answered \(code)\(msg.isEmpty ? "" : ": \(msg)")."
            }
        case .badReply: return "The box sent something that is not a reply."
        case .tooShort: return "That was too short to hear."
        }
    }
}

/// The phone endpoint of the voice relay: `GET /v1/ping` and `POST /v1/ask` under the base
/// URL (https://<box>/iris on the tailnet).
struct IrisClient {
    var baseURL: URL
    var token: String
    var session: URLSession = .shared

    /// The device name the box knows this token as.
    func ping() async throws -> String {
        var req = request("v1/ping")
        req.timeoutInterval = 10
        let (data, resp) = try await session.data(for: req)
        try check(data, resp)
        let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any]
        return obj?["device"] as? String ?? "?"
    }

    /// A recording: 16 kHz mono 16-bit WAV. `press` is true only when a person started it
    /// (a press, a tap, the Action Button, the watch); a recording the app started by
    /// itself after a reply is never one, and the box does not take its yes or no as the
    /// answer to a "Yes or no?" question.
    func ask(wav: Data, press: Bool) async throws -> AskReply {
        var req = request("v1/ask", query: press ? [URLQueryItem(name: "press", value: "1")] : [])
        req.httpMethod = "POST"
        req.setValue("audio/wav", forHTTPHeaderField: "Content-Type")
        let (data, resp) = try await session.upload(for: req, from: wav)
        try check(data, resp)
        return try decode(data)
    }

    /// Typed text, the same path as a recording after speech to text.
    func ask(text: String) async throws -> AskReply {
        var req = request("v1/ask")
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let body = try JSONSerialization.data(withJSONObject: ["text": text, "audio": true, "press": true])
        let (data, resp) = try await session.upload(for: req, from: body)
        try check(data, resp)
        return try decode(data)
    }

    private func request(_ path: String, query: [URLQueryItem] = []) -> URLRequest {
        var url = baseURL.appendingPathComponent(path)
        if !query.isEmpty, var parts = URLComponents(url: url, resolvingAgainstBaseURL: false) {
            parts.queryItems = query
            url = parts.url ?? url
        }
        var req = URLRequest(url: url)
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        // a Hermes run gets up to 120 s on the box before it answers "still working"
        req.timeoutInterval = 150
        return req
    }

    private func check(_ data: Data, _ resp: URLResponse) throws {
        guard let http = resp as? HTTPURLResponse else { throw IrisError.badReply }
        guard http.statusCode == 200 else {
            let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
            throw IrisError.http(http.statusCode, obj?["error"] as? String ?? "")
        }
    }

    private func decode(_ data: Data) throws -> AskReply {
        do { return try JSONDecoder().decode(AskReply.self, from: data) } catch { throw IrisError.badReply }
    }
}

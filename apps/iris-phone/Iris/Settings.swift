import Foundation
import Security

/// Where the box is and the device token. The token lives in the Keychain (readable after
/// the first unlock, so a watch request works while the phone is locked); the URL in
/// UserDefaults.
enum Settings {
    static let defaultURL = "https://skullsaints.tail23173d.ts.net/iris"
    private static let urlKey = "baseURL"
    private static let service = "iris.phone.token"

    static var baseURL: String {
        get { UserDefaults.standard.string(forKey: urlKey) ?? defaultURL }
        set { UserDefaults.standard.set(newValue, forKey: urlKey) }
    }

    /// Listen for a follow-up after every reply, not only after a question.
    static var followUpAlways: Bool {
        get { UserDefaults.standard.bool(forKey: "followUpAlways") }
        set { UserDefaults.standard.set(newValue, forKey: "followUpAlways") }
    }

    static var token: String {
        get { readToken() ?? "" }
        set { saveToken(newValue) }
    }

    static func client() throws -> IrisClient {
        guard let url = URL(string: baseURL), url.scheme == "https" || url.scheme == "http",
              !token.isEmpty
        else { throw IrisError.notConfigured }
        return IrisClient(baseURL: url, token: token)
    }

    private static func readToken() -> String? {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne,
        ]
        var out: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &out) == errSecSuccess,
              let data = out as? Data
        else { return nil }
        return String(data: data, encoding: .utf8)
    }

    private static func saveToken(_ token: String) {
        let base: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
        ]
        SecItemDelete(base as CFDictionary)
        let trimmed = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        var add = base
        add[kSecValueData as String] = Data(trimmed.utf8)
        add[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        SecItemAdd(add as CFDictionary, nil)
    }
}

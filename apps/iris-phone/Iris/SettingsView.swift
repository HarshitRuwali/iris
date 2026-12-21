import SwiftUI

/// The box URL, the device token from `iris-phone add <name>` on the box, and follow-ups.
struct SettingsView: View {
    @Environment(\.dismiss) private var dismiss
    @State private var url = Settings.baseURL
    @State private var token = Settings.token
    @State private var followUpAlways = Settings.followUpAlways
    @State private var check: Check = .none

    enum Check: Equatable { case none, testing, ok(String), failed(String) }

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    TextField("https://.../iris", text: $url)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .keyboardType(.URL)
                    SecureField("Device token", text: $token)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    Button { Task { await saveAndTest() } } label: {
                        HStack {
                            Text("Save and test")
                            Spacer()
                            checkView
                        }
                    }
                    .disabled(check == .testing)
                } header: {
                    Text("Desk box")
                } footer: {
                    Text("Make the token on the box with iris-phone add <name>. The phone reaches the box over Tailscale, so keep the Tailscale app connected.")
                }
                Section {
                    Toggle("Listen after every reply", isOn: $followUpAlways)
                } header: {
                    Text("Conversation")
                } footer: {
                    Text("Iris always listens for your answer when she asks you something. With this on she also listens after every other reply, and sends when you stop talking.")
                }
                Section("Talk without opening the app") {
                    Label("Action Button: Settings, Action Button, Controls, Talk to Iris", systemImage: "button.horizontal.top.press")
                    Label("Widgets: Home Screen or Lock Screen, Add Widget, Iris", systemImage: "square.grid.2x2")
                    Label("Siri: \u{201C}Talk to Iris\u{201D}", systemImage: "waveform")
                }
                .font(.footnote)
                .foregroundStyle(.secondary)
            }
            .navigationTitle("Settings")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { if save() { dismiss() } }
                }
            }
        }
        .preferredColorScheme(.dark)
    }

    @ViewBuilder private var checkView: some View {
        switch check {
        case .none: EmptyView()
        case .testing: ProgressView()
        case let .ok(device):
            Label("Connected as \(device)", systemImage: "checkmark.circle.fill")
                .labelStyle(.titleAndIcon).font(.footnote).foregroundStyle(.green)
        case let .failed(why):
            Label(why, systemImage: "xmark.octagon.fill")
                .labelStyle(.titleAndIcon).font(.footnote).foregroundStyle(.red)
                .lineLimit(2)
        }
    }

    /// False (and the reason shown) when the Keychain refused the token.
    private func save() -> Bool {
        Settings.baseURL = url.trimmingCharacters(in: .whitespacesAndNewlines)
        Settings.followUpAlways = followUpAlways
        let status = Settings.storeToken(token)
        guard status == errSecSuccess else {
            check = .failed("The token was not saved (Keychain error \(status)).")
            return false
        }
        return true
    }

    private func saveAndTest() async {
        guard save() else { return }
        check = .testing
        do {
            check = .ok(try await Settings.client().ping())
        } catch {
            check = .failed(error.localizedDescription)
        }
    }
}

import Security
import SwiftUI

/// Settings → Claude: the Anthropic API key Ask Claude uses. It lives in the login Keychain
/// (service "Video Finder", account "anthropic-api-key"); the engine reads it with
/// /usr/bin/security at each ask, so setting or removing it needs no restart.
struct ClaudeKeyView: View {
    @State private var saved = ClaudeKey.exists()
    @State private var draft = ""
    @State private var replacing = false
    @State private var error: String?

    var body: some View {
        Section("Claude") {
            if saved && !replacing {
                HStack {
                    Label("Key saved ✓", systemImage: "key.fill").foregroundStyle(.green)
                    Spacer()
                    Button("Replace…") { replacing = true; draft = "" }
                    Button("Remove", role: .destructive) { remove() }
                }
            } else {
                HStack {
                    SecureField("Anthropic API key (sk-ant-…)", text: $draft)
                        .textFieldStyle(.roundedBorder)
                        .onSubmit(save)
                    Button("Save", action: save)
                        .disabled(draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                    if replacing {
                        Button("Cancel") { replacing = false; draft = "" }
                    }
                }
            }
            if let error {
                Text(error).font(.system(size: 11)).foregroundStyle(.red)
            }
            HStack(spacing: 4) {
                Text("Ask Claude (from the iPhone) searches with Claude Haiku, a fraction of a cent per question. Get a key at")
                Link("console.anthropic.com", destination: URL(string: "https://console.anthropic.com/settings/keys")!)
            }
            .font(.system(size: 11)).foregroundStyle(.secondary)
        }
    }

    private func save() {
        let key = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !key.isEmpty else { return }
        if let message = ClaudeKey.save(key) {
            error = message
        } else {
            error = nil
            saved = true
            replacing = false
        }
        draft = ""
    }

    private func remove() {
        ClaudeKey.remove()
        saved = ClaudeKey.exists()
        error = saved ? "Couldn't remove the key from the Keychain." : nil
    }
}

/// The Keychain item. Never logged or shown back.
enum ClaudeKey {
    static let service = "Video Finder"
    static let account = "anthropic-api-key"

    private static var query: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: service,
         kSecAttrAccount as String: account]
    }

    static func exists() -> Bool {
        var q = query
        q[kSecReturnAttributes as String] = true
        return SecItemCopyMatching(q as CFDictionary, nil) == errSecSuccess
    }

    /// Saves (or replaces) the key; returns an error message, or nil.
    static func save(_ key: String) -> String? {
        SecItemDelete(query as CFDictionary)
        var item = query
        item[kSecValueData as String] = Data(key.utf8)
        item[kSecAttrLabel as String] = "Video Finder: Anthropic API key"
        // The engine reads it with /usr/bin/security: trust that tool too, so asking doesn't
        // pop up a Keychain prompt each time.
        if let access = trustedAccess() {
            item[kSecAttrAccess as String] = access
        }
        let status = SecItemAdd(item as CFDictionary, nil)
        return status == errSecSuccess ? nil
            : "Couldn't save the key in the Keychain (\(SecCopyErrorMessageString(status, nil) as String? ?? "error \(status)"))."
    }

    static func remove() {
        SecItemDelete(query as CFDictionary)
    }

    private static func trustedAccess() -> SecAccess? {
        var me: SecTrustedApplication?
        var tool: SecTrustedApplication?
        guard SecTrustedApplicationCreateFromPath(nil, &me) == errSecSuccess,
              SecTrustedApplicationCreateFromPath("/usr/bin/security", &tool) == errSecSuccess,
              let me, let tool else { return nil }
        var access: SecAccess?
        let status = SecAccessCreate("Video Finder: Anthropic API key" as CFString, [me, tool] as CFArray, &access)
        return status == errSecSuccess ? access : nil
    }
}

import AppKit
import Foundation
import RecordingCore
import Security
import SwiftUI

/// Uploader keys in the login Keychain, one per server and account.
struct KeychainUploaderCredentials: UploaderCredentialStore {
    let service = (Bundle.main.bundleIdentifier ?? "cz.fpy.cognis.companion") + ".recordings-uploader"

    private func query(_ scope: RecordingScope) -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
         kSecAttrAccount as String: RecordingStore.scopeKey(scope)]
    }

    func credential(for scope: RecordingScope) throws -> UploaderCredential? {
        var query = query(scope)
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var item: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &item)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess, let data = item as? Data else { throw KeychainError(status: status) }
        return try JSONDecoder().decode(UploaderCredential.self, from: data)
    }

    func save(_ credential: UploaderCredential, for scope: RecordingScope) throws {
        try remove(for: scope)
        var item = query(scope)
        item[kSecValueData as String] = try JSONEncoder().encode(credential)
        item[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        item[kSecAttrLabel as String] = "Cognis recording uploader (\(scope.account))"
        let status = SecItemAdd(item as CFDictionary, nil)
        guard status == errSecSuccess else { throw KeychainError(status: status) }
    }

    func remove(for scope: RecordingScope) throws {
        let status = SecItemDelete(query(scope) as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else { throw KeychainError(status: status) }
    }

    struct KeychainError: Error, CustomStringConvertible {
        var status: OSStatus
        var description: String { "Keychain error \(status)" }
    }
}

/// Native sign-in (mode=native, MFA supported) spent once for this Mac's uploader key (D13).
@MainActor
final class UploaderSignIn {
    enum Step: Equatable { case password, code(challenge: String), done }
    enum SignInError: Error, CustomStringConvertible {
        case message(String)
        var description: String { if case .message(let text) = self { return text }; return "" }
    }

    let scope: RecordingScope
    private let transport: RecordingTransport
    private let credentials: UploaderCredentialStore
    let deviceID: String

    init(scope: RecordingScope, transport: RecordingTransport, credentials: UploaderCredentialStore,
         deviceID: String = UploaderSignIn.installationDeviceID()) {
        self.scope = scope
        self.transport = transport
        self.credentials = credentials
        self.deviceID = deviceID
    }

    /// Stable per installation; a repeated exchange from this Mac replaces its earlier key.
    static func installationDeviceID(_ defaults: UserDefaults = .standard) -> String {
        if let existing = defaults.string(forKey: "recordingUploaderDeviceID") { return existing }
        let created = UUID().uuidString
        defaults.set(created, forKey: "recordingUploaderDeviceID")
        return created
    }

    func login(password: String) async throws -> Step {
        try await finish(post("/api/auth/login", ["email": scope.account, "password": password, "mode": "native"], bearer: nil))
    }

    func verify(code: String, challenge: String) async throws -> Step {
        try await finish(post("/api/auth/mfa/verify", ["challenge_token": challenge, "code": code], bearer: nil))
    }

    private func finish(_ response: [String: Any]) async throws -> Step {
        switch response["status"] as? String {
        case "mfa_required":
            return .code(challenge: response["challenge_token"] as? String ?? "")
        case "mfa_setup_required":
            throw SignInError.message("This account must set up two-factor authentication. Set it up in Cognis, then sign in here.")
        case "authenticated":
            guard let token = response["token"] as? String, let refresh = response["refresh_token"] as? String,
                  let user = response["user"] as? [String: Any],
                  (user["email"] as? String)?.lowercased() == scope.account else {
                throw SignInError.message("Signed in to a different account than the one open in Cognis.")
            }
            let key = try await post("/api/v1/recordings/uploader-credentials",
                                     ["refresh_token": refresh, "device_id": deviceID,
                                      "device_name": Host.current().localizedName ?? "Mac"], bearer: token)
            guard let keyID = key["key_id"] as? String, let apiKey = key["api_key"] as? String else {
                throw SignInError.message("Cognis returned no uploader key. Sign in again.")
            }
            try credentials.save(UploaderCredential(keyID: keyID, apiKey: apiKey), for: scope)
            return .done
        default:
            throw SignInError.message("Unexpected sign-in response.")
        }
    }

    private func post(_ path: String, _ body: [String: Any], bearer: String?) async throws -> [String: Any] {
        guard let url = URL(string: scope.serverOrigin)?.appendingPathComponent(String(path.dropFirst())) else {
            throw SignInError.message("Invalid server address.")
        }
        var headers = ["Content-Type": "application/json"]
        if let bearer { headers["Authorization"] = "Bearer " + bearer }
        let result: HTTPResult
        do {
            result = try await transport.send("POST", url: url, headers: headers,
                                              body: try JSONSerialization.data(withJSONObject: body))
        } catch {
            throw SignInError.message("Cognis is not reachable.")
        }
        let object = (try? JSONSerialization.jsonObject(with: result.body)) as? [String: Any] ?? [:]
        guard (200..<300).contains(result.status) else {
            let detail = (object["error"] as? [String: Any])?["message"] as? String ?? object["detail"] as? String
            throw SignInError.message(result.status == 401 ? "The password or code is not correct." : detail ?? "Sign-in failed (HTTP \(result.status)).")
        }
        return object
    }
}

struct UploaderSignInView: View {
    let account: String
    let server: String
    let signIn: UploaderSignIn
    let finished: (Bool) -> Void
    @State private var password = ""
    @State private var code = ""
    @State private var step = UploaderSignIn.Step.password
    @State private var error: String?
    @State private var busy = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Sign in to upload recordings").font(.headline)
            Text("This Mac gets its own key that can only upload recordings. It is listed under Settings → Account → API keys, where you can revoke it.")
                .font(.footnote).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            LabeledContent("Server", value: server)
            LabeledContent("Account", value: account)
            switch step {
            case .password: SecureField("Password", text: $password).onSubmit(submit)
            case .code: TextField("Authentication code", text: $code).onSubmit(submit)
            case .done: EmptyView()
            }
            if let error { Text(error).foregroundStyle(.red).fixedSize(horizontal: false, vertical: true) }
            HStack {
                Spacer()
                Button("Cancel") { finished(false) }.keyboardShortcut(.cancelAction)
                Button("Sign In", action: submit).keyboardShortcut(.defaultAction).disabled(busy)
            }
        }
        .padding(18)
        .frame(width: 400)
    }

    private func submit() {
        busy = true
        error = nil
        Task { @MainActor in
            defer { busy = false }
            do {
                switch step {
                case .password: step = try await signIn.login(password: password)
                case .code(let challenge): step = try await signIn.verify(code: code, challenge: challenge)
                case .done: break
                }
                password = ""
                if step == .done { finished(true) }
            } catch {
                self.error = "\(error)"
            }
        }
    }
}

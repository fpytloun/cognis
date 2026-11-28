import CryptoKit
import Foundation

/// The device's uploader key for one scope (D13). Stored in the Keychain by the app.
public struct UploaderCredential: Codable, Equatable, Sendable {
    public var keyID: String
    public var apiKey: String
    public init(keyID: String, apiKey: String) { self.keyID = keyID; self.apiKey = apiKey }
}

public protocol UploaderCredentialStore: Sendable {
    func credential(for scope: RecordingScope) throws -> UploaderCredential?
    func save(_ credential: UploaderCredential, for scope: RecordingScope) throws
    func remove(for scope: RecordingScope) throws
}

public struct HTTPResult: Sendable {
    public var status: Int
    public var body: Data
    public init(status: Int, body: Data) { self.status = status; self.body = body }
}

/// One HTTP exchange; throws only when no response arrived.
public protocol RecordingTransport: Sendable {
    func send(_ method: String, url: URL, headers: [String: String], body: Data?) async throws -> HTTPResult
}

/// Cookie-free and redirect-free: a native sign-in or upload body is never replayed to another
/// address than the recording's server. A redirect surfaces as its 3xx status.
public struct URLSessionTransport: RecordingTransport {
    private let session: URLSession

    public init() {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.httpCookieAcceptPolicy = .never
        configuration.httpShouldSetCookies = false
        configuration.urlCache = nil
        session = URLSession(configuration: configuration, delegate: NoRedirects(), delegateQueue: nil)
    }

    private final class NoRedirects: NSObject, URLSessionTaskDelegate {
        func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                        newRequest request: URLRequest) async -> URLRequest? { nil }
    }

    public func send(_ method: String, url: URL, headers: [String: String], body: Data?) async throws -> HTTPResult {
        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 120)
        request.httpMethod = method
        headers.forEach { request.setValue($1, forHTTPHeaderField: $0) }
        let (data, response) = try await session.upload(for: request, from: body ?? Data())
        return HTTPResult(status: (response as? HTTPURLResponse)?.statusCode ?? 0, body: data)
    }
}

/// Outcome of one upload attempt for one recording.
public enum UploadOutcome: Equatable, Sendable {
    case uploaded(recordingID: String)
    /// No credential, or the server rejected it (revoked key).
    case needsSignIn
    /// The server refused this upload; retrying the same request will not help.
    case refused(String)
    /// No answer, a 5xx or a 429: try again later with the same request.
    case retryLater(String)
}

private struct UploadSession: Decodable {
    var segment_id: String
    var sequence: Int
    var state: String
    var part_size: Int
    var part_count: Int
    var received_parts: [Int]
}

private struct CreatedRecording: Decodable {
    var recording_id: String
    var status: String
    var uploads: [UploadSession]
}

private struct ErrorBody: Decodable {
    struct Detail: Decodable { var code: String?; var message: String? }
    var error: Detail?
    var detail: String?
}

/// Sends one recording with the persisted job. Every step is a retry-safe request: create is
/// idempotent on `client_recording_id`, stored parts are skipped, and complete and finalize
/// return the current state when repeated.
public struct RecordingUploader: Sendable {
    let transport: RecordingTransport
    public init(transport: RecordingTransport) { self.transport = transport }

    public func upload(_ manifest: RecordingManifest, audio: URL, credential: UploaderCredential,
                       progress: @Sendable (Int, Int) -> Void = { _, _ in }) async -> (UploadOutcome, recordingID: String?) {
        guard let job = manifest.upload, let base = URL(string: manifest.scope.serverOrigin) else {
            return (.refused("The upload job is missing"), nil)
        }
        let auth = ["X-API-Key": credential.apiKey]
        let json = auth.merging(["Content-Type": "application/json"]) { $1 }
        func url(_ path: String) -> URL { base.appendingPathComponent("api/v1/recordings" + path) }
        var recordingID: String?
        do {
            let created = try await call("POST", url(""), json, job.createBody, expect: [200, 201], as: CreatedRecording.self)
            recordingID = created.recording_id
            if created.status != "awaiting_audio" { return (.uploaded(recordingID: created.recording_id), recordingID) }
            let base = "/" + created.recording_id
            var session = created.uploads.first { $0.sequence == 0 }
            // Declaring again is idempotent and is the only way to resume an initiation that
            // stalled on the server (a live claim answers 409 and is retried later).
            if session == nil || session?.state == "initiating" {
                session = try await call("POST", url(base + "/segments"), json, job.segmentBody, expect: [200, 201], as: UploadSession.self)
            }
            guard var segment = session else { return (.refused("No upload session"), recordingID) }
            if segment.state == "failed" { return (.refused("The server rejected the audio"), recordingID) }
            if segment.state == "initiating" { return (.retryLater("Upload is being created"), recordingID) }
            if segment.state == "uploading" {
                let handle = try FileHandle(forReadingFrom: audio)
                defer { try? handle.close() }
                let received = Set(segment.received_parts)
                for number in 1...max(1, segment.part_count) where !received.contains(number) {
                    try handle.seek(toOffset: UInt64((number - 1) * segment.part_size))
                    let part = try handle.read(upToCount: segment.part_size) ?? Data()
                    let digest = SHA256.hash(data: part).map { String(format: "%02x", $0) }.joined()
                    _ = try await call("PUT", url(base + "/segments/\(segment.segment_id)/parts/\(number)"),
                                       auth.merging(["X-Cognis-Part-SHA256": digest, "Content-Type": "application/octet-stream"]) { $1 },
                                       part, expect: [200], as: UploadSession.self)
                    progress(number, segment.part_count)
                }
                segment = try await call("POST", url(base + "/segments/\(segment.segment_id)/complete"), auth, nil,
                                         expect: [200], as: UploadSession.self)
                if segment.state == "failed" { return (.refused("The server rejected the audio"), recordingID) }
            }
            _ = try await call("POST", url(base + "/finalize"), json, Data("{}".utf8), expect: [200], as: CreatedRecording.self)
            return (.uploaded(recordingID: created.recording_id), recordingID)
        } catch let failure as UploadFailure {
            return (failure.outcome, recordingID)
        } catch {
            return (.retryLater(error.localizedDescription), recordingID)
        }
    }

    private struct UploadFailure: Error { var outcome: UploadOutcome }

    private func call<T: Decodable>(_ method: String, _ url: URL, _ headers: [String: String], _ body: Data?,
                                    expect: Set<Int>, as type: T.Type) async throws -> T {
        let result: HTTPResult
        do { result = try await transport.send(method, url: url, headers: headers, body: body) }
        catch { throw UploadFailure(outcome: .retryLater("Cognis is not reachable")) }
        if expect.contains(result.status) {
            do { return try JSONDecoder().decode(T.self, from: result.body) }
            catch { throw UploadFailure(outcome: .retryLater("Unexpected response")) }
        }
        let message = (try? JSONDecoder().decode(ErrorBody.self, from: result.body)).flatMap { $0.error?.message ?? $0.detail }
            ?? "HTTP \(result.status)"
        switch result.status {
        case 401: throw UploadFailure(outcome: .needsSignIn)
        case 408, 409, 425, 429, 500...599: throw UploadFailure(outcome: .retryLater(message))
        default: throw UploadFailure(outcome: .refused(message))
        }
    }
}

/// Exponential backoff for automatic retries: 30 s doubling up to 30 minutes.
public func uploadRetryDelay(attempt: Int) -> TimeInterval {
    min(30 * pow(2, Double(max(0, attempt - 1))), 30 * 60)
}

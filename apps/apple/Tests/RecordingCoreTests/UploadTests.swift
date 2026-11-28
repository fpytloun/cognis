import CryptoKit
import XCTest
@testable import RecordingCore

/// In-memory stand-in for the controller's recording upload API, keyed by API key.
final class FakeServer: RecordingTransport, @unchecked Sendable {
    struct Stored { var id: String; var status = "awaiting_audio"; var declared: [String: Any]?; var parts: [Int: Data] = [:]; var completed = false }
    let lock = NSLock()
    var validKeys: Set<String> = ["cognis_good"]
    var recordings: [String: Stored] = [:] // by client_recording_id
    var failNext: String?                   // path suffix whose next request gets no response
    var partWrites = 0
    /// The declared segment reports `initiating` until it is declared again.
    var stalledInitiation = false
    /// Runs (unlocked) before each finalize request reaches the server.
    var beforeFinalize: (@Sendable () async -> Void)?
    var requests: [(String, String, String?)] = []
    let partSize = 1_000

    func send(_ method: String, url: URL, headers: [String: String], body: Data?) async throws -> HTTPResult {
        if url.path.hasSuffix("/finalize"), let hook = lock.withLock({ beforeFinalize }) { await hook() }
        return try lock.withLock { try handle(method, url.path, headers, body ?? Data()) }
    }

    private func json(_ status: Int, _ object: Any) -> HTTPResult {
        HTTPResult(status: status, body: try! JSONSerialization.data(withJSONObject: object))
    }

    private func view(_ stored: Stored) -> [String: Any] {
        var uploads: [[String: Any]] = []
        if let declared = stored.declared {
            let count = max(1, ((declared["size_bytes"] as! Int) + partSize - 1) / partSize)
            uploads = [["segment_id": "art_" + String(repeating: "5", count: 32), "sequence": 0,
                        "state": stored.completed ? "completed" : stalledInitiation ? "initiating" : "uploading",
                        "part_size": partSize,
                        "part_count": count, "received_parts": stored.parts.keys.sorted()]]
        }
        return ["recording_id": stored.id, "client_recording_id": "x", "status": stored.status, "uploads": uploads]
    }

    private func handle(_ method: String, _ path: String, _ headers: [String: String], _ body: Data) throws -> HTTPResult {
        requests.append((method, path, headers["X-API-Key"]))
        if let fail = failNext, path.hasSuffix(fail) { failNext = nil; throw URLError(.networkConnectionLost) }
        guard let key = headers["X-API-Key"], validKeys.contains(key) else {
            return json(401, ["error": ["code": "unauthorized", "message": "Invalid API key"]])
        }
        let parts = path.split(separator: "/").map(String.init) // api v1 recordings <id> ...
        if method == "POST", parts.count == 3 {
            let create = try JSONSerialization.jsonObject(with: body) as! [String: Any]
            let client = create["client_recording_id"] as! String
            let stored = recordings[client]
                ?? Stored(id: "art_" + String(repeating: ["a", "b", "c", "d"][recordings.count % 4], count: 32))
            recordings[client] = stored
            return json(201, view(stored))
        }
        guard let client = recordings.first(where: { $0.value.id == parts[3] })?.key else { return json(404, [:]) }
        var stored = recordings[client]!
        defer { recordings[client] = stored }
        switch (method, parts.count, parts.last!) {
        case ("POST", 5, "segments"):
            stalledInitiation = false
            stored.declared = try JSONSerialization.jsonObject(with: body) as? [String: Any]
            return json(201, (view(stored)["uploads"] as! [[String: Any]])[0])
        case ("PUT", 8, _):
            let digest = SHA256.hash(data: body).map { String(format: "%02x", $0) }.joined()
            guard digest == headers["X-Cognis-Part-SHA256"] else { return json(422, ["error": ["message": "digest"]]) }
            partWrites += 1
            stored.parts[Int(parts[7])!] = body
            return json(200, (view(stored)["uploads"] as! [[String: Any]])[0])
        case ("POST", 7, "complete"):
            let bytes = stored.parts.keys.sorted().reduce(Data()) { $0 + stored.parts[$1]! }
            let expected = stored.declared?["sha256"] as? String
            guard SHA256.hash(data: bytes).map({ String(format: "%02x", $0) }).joined() == expected else {
                return json(422, ["error": ["message": "Audio digest mismatch"]])
            }
            stored.completed = true
            return json(200, (view(stored)["uploads"] as! [[String: Any]])[0])
        case ("POST", 5, "finalize"):
            guard stored.completed else { return json(409, ["error": ["message": "Upload all segments first"]]) }
            stored.status = "queued"
            return json(200, view(stored))
        default:
            return json(403, ["error": ["message": "Recording uploader key"]])
        }
    }

    func uploadedBytes(_ client: String) -> Data {
        lock.withLock { recordings[client].map { s in s.parts.keys.sorted().reduce(Data()) { $0 + s.parts[$1]! } } ?? Data() }
    }
}

final class MemoryCredentials: UploaderCredentialStore, @unchecked Sendable {
    var values: [RecordingScope: UploaderCredential] = [:]
    func credential(for scope: RecordingScope) throws -> UploaderCredential? { values[scope] }
    func save(_ credential: UploaderCredential, for scope: RecordingScope) throws { values[scope] = credential }
    func remove(for scope: RecordingScope) throws { values[scope] = nil }
}

final class TestClock: @unchecked Sendable { var now = Date(timeIntervalSince1970: 1_800_000_000) }

@MainActor
final class UploadTests: XCTestCase {
    var root: URL!
    let scope = RecordingScope(serverOrigin: "https://cognis.example", account: "filip@example.com")
    let server = FakeServer()
    let credentials = MemoryCredentials()
    let clock = TestClock()
    var audio = Data()

    override func setUp() async throws {
        root = FileManager.default.temporaryDirectory.appendingPathComponent("recording-upload-" + UUID().uuidString)
        audio = Data((0..<2_500).map { UInt8($0 % 251) })
    }

    override func tearDown() async throws { try? FileManager.default.removeItem(at: root) }

    /// A stopped recording with exported audio, sent from review.
    private func queued(_ coordinator: RecordingCoordinator, scope: RecordingScope? = nil) throws -> RecordingManifest {
        var manifest = RecordingManifest(scope: scope ?? self.scope, startedAt: clock.now)
        manifest.state = .review
        manifest.tracks = [RecordingTrackInfo(track: .microphone, deviceName: nil, available: true)]
        manifest.chunks = [RecordingChunk(track: .microphone, file: "mic-00001.m4a", startFrame: 0, frames: 48_000, sampleRate: 48_000)]
        manifest.export = ExportedAudio(file: "recording.m4a", sizeBytes: Int64(audio.count),
                                        sha256: SHA256.hash(data: audio).map { String(format: "%02x", $0) }.joined(), durationMs: 1_000)
        try coordinator.store.save(manifest)
        try audio.write(to: coordinator.store.file(manifest, "recording.m4a"))
        coordinator.reload()
        try coordinator.send(manifest.id, title: "Standup", reviewed: manifest.context, sendAppActivity: true, sendCalendarEvent: true,
                             sendLocation: true, clientVersion: "1.0")
        return manifest
    }

    private func coordinator() -> RecordingCoordinator {
        RecordingCoordinator(store: RecordingStore(root: root), makeSources: { _ in [] }, now: { [clock] in clock.now })
    }

    private func state(_ coordinator: RecordingCoordinator, _ id: String) -> RecordingManifest {
        coordinator.store.loadAll().manifests.first { $0.id == id }!
    }

    func testQueuedRecordingIsUploadedWithTheDeviceKeyAndLinksToTheLibrary() async throws {
        credentials.values[scope] = UploaderCredential(keyID: "k1", apiKey: "cognis_good")
        let recorder = coordinator()
        let manifest = try queued(recorder)
        await recorder.processUploads(uploader: RecordingUploader(transport: server), credentials: credentials)
        let sent = state(recorder, manifest.id)
        XCTAssertEqual(sent.state, .uploaded)
        XCTAssertEqual(sent.upload?.confirmedAt, clock.now)
        XCTAssertEqual(sent.libraryPath, "/library/artifact/art_" + String(repeating: "a", count: 32))
        XCTAssertEqual(server.uploadedBytes(manifest.id), audio)
        XCTAssertEqual(Set(server.requests.map(\.2)), ["cognis_good"])
        XCTAssertEqual(server.recordings[manifest.id]?.status, "queued")
    }

    func testALostResponseIsRetriedLaterWithoutResendingStoredParts() async throws {
        credentials.values[scope] = UploaderCredential(keyID: "k1", apiKey: "cognis_good")
        let recorder = coordinator()
        let manifest = try queued(recorder)
        server.failNext = "/finalize"
        let uploader = RecordingUploader(transport: server)
        let next = await recorder.processUploads(uploader: uploader, credentials: credentials)
        var current = state(recorder, manifest.id)
        XCTAssertEqual(current.state, .queued)
        XCTAssertEqual(current.upload?.attempts, 1)
        XCTAssertEqual(next, clock.now.addingTimeInterval(30))

        // Not yet due: nothing is sent.
        let before = server.requests.count
        await recorder.processUploads(uploader: uploader, credentials: credentials)
        XCTAssertEqual(server.requests.count, before)

        clock.now.addTimeInterval(31)
        await recorder.processUploads(uploader: uploader, credentials: credentials)
        current = state(recorder, manifest.id)
        XCTAssertEqual(current.state, .uploaded)
        XCTAssertEqual(server.partWrites, 3) // 2 500 bytes in 1 000-byte parts, each sent once
        XCTAssertEqual(server.recordings.count, 1)
    }

    func testARevokedKeyWaitsForSignInAndResumesAfterIt() async throws {
        credentials.values[scope] = UploaderCredential(keyID: "k1", apiKey: "cognis_revoked")
        let recorder = coordinator()
        let manifest = try queued(recorder)
        await recorder.processUploads(uploader: RecordingUploader(transport: server), credentials: credentials)
        XCTAssertEqual(state(recorder, manifest.id).state, .waitingForSignIn)
        XCTAssertNil(credentials.values[scope])

        credentials.values[scope] = UploaderCredential(keyID: "k2", apiKey: "cognis_good")
        recorder.signedIn(scope)
        XCTAssertEqual(state(recorder, manifest.id).state, .queued)
        await recorder.processUploads(uploader: RecordingUploader(transport: server), credentials: credentials)
        XCTAssertEqual(state(recorder, manifest.id).state, .uploaded)
    }

    func testARecordingIsNeverSentWithAnotherAccountsKey() async throws {
        credentials.values[scope] = UploaderCredential(keyID: "k1", apiKey: "cognis_good")
        let recorder = coordinator()
        let other = RecordingScope(serverOrigin: scope.serverOrigin, account: "eva@example.com")
        let manifest = try queued(recorder, scope: other)
        await recorder.processUploads(uploader: RecordingUploader(transport: server), credentials: credentials)
        XCTAssertEqual(state(recorder, manifest.id).state, .waitingForSignIn)
        XCTAssertTrue(server.requests.isEmpty)
    }

    func testARefusedUploadFailsVisiblyAndCanBeRetried() async throws {
        credentials.values[scope] = UploaderCredential(keyID: "k1", apiKey: "cognis_good")
        let recorder = coordinator()
        let manifest = try queued(recorder)
        try Data(audio.reversed()).write(to: recorder.store.file(manifest, "recording.m4a")) // bytes no longer match the declaration
        await recorder.processUploads(uploader: RecordingUploader(transport: server), credentials: credentials)
        let failed = state(recorder, manifest.id)
        XCTAssertEqual(failed.state, .failed)
        XCTAssertEqual(failed.upload?.lastError, "Audio digest mismatch")
        try recorder.retry(manifest.id)
        XCTAssertEqual(state(recorder, manifest.id).state, .queued)
    }

    func testUploadedRecordingsAreRemovedAfterSevenDays() async throws {
        credentials.values[scope] = UploaderCredential(keyID: "k1", apiKey: "cognis_good")
        let recorder = coordinator()
        let manifest = try queued(recorder)
        let unsent = try queued(recorder)
        try recorder.update(unsent.id) { $0.state = .review; $0.upload = nil }
        await recorder.processUploads(uploader: RecordingUploader(transport: server), credentials: credentials)
        XCTAssertEqual(state(recorder, manifest.id).state, .uploaded)

        clock.now.addTimeInterval(6 * 24 * 3600)
        try recorder.launch()
        XCTAssertEqual(Set(recorder.recordings.map(\.id)), [manifest.id, unsent.id])
        clock.now.addTimeInterval(24 * 3600)
        try recorder.launch()
        XCTAssertEqual(recorder.recordings.map(\.id), [unsent.id]) // unsent audio is never removed automatically
        XCTAssertFalse(FileManager.default.fileExists(atPath: recorder.store.directory(manifest).path))
    }

    func testWorkQueuedDuringATransferIsSentAndTheRecordingInFlightCannotBeDiscarded() async throws {
        credentials.values[scope] = UploaderCredential(keyID: "k1", apiKey: "cognis_good")
        let recorder = coordinator()
        let first = try queued(recorder)
        let uploader = RecordingUploader(transport: server)
        let second = UnsafeBox<RecordingManifest?>(nil)
        let refused = UnsafeBox(false)
        let test = UnsafeBox(self)
        let credentials = self.credentials
        server.beforeFinalize = {
            await MainActor.run {
                guard second.value == nil else { return }
                refused.value = (try? recorder.discard(first.id)) == nil
                second.value = try? test.value.queued(recorder)
                // The queue's own wake-up while it is busy.
                Task { @MainActor in await recorder.processUploads(uploader: uploader, credentials: credentials) }
            }
        }
        let next = await recorder.processUploads(uploader: uploader, credentials: credentials)
        XCTAssertTrue(refused.value)
        XCTAssertEqual(state(recorder, first.id).state, .uploaded)
        XCTAssertEqual(state(recorder, try XCTUnwrap(second.value).id).state, .uploaded)
        XCTAssertNil(next)
    }

    func testA401AfterSignInDuringTheAttemptIsSentAgainWithTheNewKey() async throws {
        credentials.values[scope] = UploaderCredential(keyID: "k1", apiKey: "cognis_good")
        let recorder = coordinator()
        let manifest = try queued(recorder)
        let (server, credentials, scope) = (self.server, self.credentials, self.scope)
        server.beforeFinalize = {
            server.lock.withLock { server.validKeys = ["cognis_new"] }
            credentials.values[scope] = UploaderCredential(keyID: "k2", apiKey: "cognis_new")
        }
        await recorder.processUploads(uploader: RecordingUploader(transport: server), credentials: credentials)
        XCTAssertEqual(state(recorder, manifest.id).state, .uploaded)
        XCTAssertEqual(credentials.values[scope]?.keyID, "k2")
        XCTAssertEqual(server.requests.last?.2, "cognis_new")
    }

    func testAStalledInitiationIsDeclaredAgain() async throws {
        credentials.values[scope] = UploaderCredential(keyID: "k1", apiKey: "cognis_good")
        let recorder = coordinator()
        let manifest = try queued(recorder)
        // An earlier attempt declared the segment, but the server never finished creating it.
        server.recordings[manifest.id] = FakeServer.Stored(id: "art_" + String(repeating: "e", count: 32),
                                                          declared: try JSONSerialization.jsonObject(
                                                              with: XCTUnwrap(state(recorder, manifest.id).upload).segmentBody) as? [String: Any])
        server.stalledInitiation = true
        await recorder.processUploads(uploader: RecordingUploader(transport: server), credentials: credentials)
        XCTAssertEqual(state(recorder, manifest.id).state, .uploaded)
        XCTAssertEqual(server.uploadedBytes(manifest.id), audio)
    }
}

final class UnsafeBox<T>: @unchecked Sendable {
    var value: T
    init(_ value: T) { self.value = value }
}

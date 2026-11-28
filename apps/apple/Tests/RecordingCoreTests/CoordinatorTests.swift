import XCTest
@testable import RecordingCore

@MainActor
final class CoordinatorTests: XCTestCase {
    var root: URL!
    var sources: [FakeSource] = []
    let scope = RecordingScope(serverOrigin: "https://cognis.example", account: "filip@example.com")

    override func setUp() async throws {
        root = FileManager.default.temporaryDirectory.appendingPathComponent("recording-coordinator-" + UUID().uuidString)
    }

    override func tearDown() async throws {
        try? FileManager.default.removeItem(at: root)
    }

    private func coordinator() -> RecordingCoordinator {
        RecordingCoordinator(store: RecordingStore(root: root)) { [unowned self] _ in
            sources = [FakeSource(.microphone), FakeSource(.system)]
            return sources
        }
    }

    private func feed(_ seconds: Double) {
        let origin = hostClockSeconds()
        for source in sources {
            source.play(origin: origin, from: 0, seconds: seconds, nominalRate: 48_000, actualRate: 48_000, burst: 0...seconds)
        }
    }

    func testStartNeedsASignedInScope() throws {
        let recorder = coordinator()
        XCTAssertFalse(recorder.canStart)
        try recorder.start()
        XCTAssertNil(recorder.active)
        recorder.scope = scope
        XCTAssertTrue(recorder.canStart)
    }

    func testStopExportsForReviewAndASecondRecordingCanStart() throws {
        let recorder = coordinator()
        recorder.scope = scope
        try recorder.start()
        XCTAssertFalse(recorder.canStart)
        feed(2)
        let stopped = try XCTUnwrap(try recorder.stop())
        XCTAssertEqual(stopped.state, .review)
        let export = try XCTUnwrap(stopped.export)
        XCTAssertTrue(FileManager.default.fileExists(atPath: recorder.store.file(stopped, export.file).path))
        XCTAssertEqual(recorder.recordings.map(\.id), [stopped.id])
        try recorder.start()
        XCTAssertEqual(recorder.recordings.count, 2)
        try recorder.discard(stopped.id)
        XCTAssertEqual(recorder.recordings.map(\.id), [recorder.active?.id])
    }

    func testSleepPausesAndWakeResumesWithASleepGap() throws {
        let recorder = coordinator()
        recorder.scope = scope
        try recorder.start()
        feed(1)
        recorder.systemWillSleep()
        XCTAssertEqual(recorder.active?.state, .paused)
        recorder.systemDidWake()
        XCTAssertEqual(recorder.active?.state, .recording)
        XCTAssertEqual(recorder.active?.gaps.map(\.reason), [.sleep])
        // A user pause is not undone by a wake.
        try recorder.pause()
        recorder.systemDidWake()
        XCTAssertEqual(recorder.active?.state, .paused)
    }

    func testLaunchRecoversAnUnfinishedRecordingForReview() throws {
        let crashed = coordinator()
        crashed.scope = scope
        try crashed.start()
        let id = try XCTUnwrap(crashed.active?.id)
        feed(12) // one finalized chunk; the second is open when the app dies
        _ = crashed.active
        // A capture that died before its first chunk leaves nothing worth keeping.
        let empty = coordinator()
        empty.scope = RecordingScope(serverOrigin: scope.serverOrigin, account: "other@example.com")
        try empty.start()

        let next = coordinator()
        XCTAssertEqual(try next.launch().map(\.id), [id])
        XCTAssertEqual(next.recordings.first?.state, .interrupted)
        let reviewed = try XCTUnwrap(try next.review(id))
        XCTAssertEqual(reviewed.state, .review)
        XCTAssertNotNil(reviewed.export)
    }

    func testRecordingsOfAnotherAccountLiveInTheirOwnDirectory() throws {
        let store = RecordingStore(root: root)
        let mine = RecordingManifest(scope: scope, startedAt: Date())
        let theirs = RecordingManifest(scope: RecordingScope(serverOrigin: scope.serverOrigin, account: "other@example.com"),
                                       startedAt: Date())
        XCTAssertNotEqual(store.directory(mine).deletingLastPathComponent(), store.directory(theirs).deletingLastPathComponent())
        XCTAssertEqual(RecordingScope(serverOrigin: "https://a", account: "Filip@Example.com"),
                       RecordingScope(serverOrigin: "https://a", account: "filip@example.com"))
    }
}

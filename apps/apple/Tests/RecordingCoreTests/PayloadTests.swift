import XCTest
@testable import RecordingCore

final class PayloadTests: XCTestCase {
    private func manifest() -> RecordingManifest {
        var manifest = RecordingManifest(id: "0f3c9a7e5b2d4c18a6e1f0b9c8d7e6f5",
                                         scope: RecordingScope(serverOrigin: "https://cognis.example", account: "filip@example.com"),
                                         startedAt: Date(timeIntervalSince1970: 1_800_000_000), timezone: "Europe/Prague")
        manifest.endedAt = Date(timeIntervalSince1970: 1_800_000_065)
        manifest.tracks = [RecordingTrackInfo(track: .microphone, deviceName: "MacBook Pro Microphone", available: true),
                           RecordingTrackInfo(track: .system, deviceName: "System audio", available: false)]
        manifest.chunks = [RecordingChunk(track: .microphone, file: "mic-00001.m4a", startFrame: 0, frames: 2_880_000, sampleRate: 48_000)]
        manifest.gaps = [RecordingGapEntry(atMs: 30_000, durationMs: 5_000, reason: .sleep)]
        manifest.export = ExportedAudio(file: "recording.m4a", sizeBytes: 480_000, sha256: String(repeating: "ab", count: 32), durationMs: 60_000)
        manifest.context.appActivity = [AppActivityEntry(startMs: 0, endMs: 60_000, bundleID: "us.zoom.xos", appName: "zoom.us")]
        manifest.context.calendarEvent = CalendarContext(title: "Board", startsAt: nil, endsAt: nil, organizer: "a@example.com",
                                                         attendees: [.init(name: "Eva", email: "eva@example.com")], meetingURL: nil)
        manifest.context.location = LocationContext(name: "Prague", latitude: 50.08, longitude: 14.43, accuracyM: 100)
        return manifest
    }

    private func object(_ data: Data) throws -> [String: Any] {
        try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    func testCreateBodyDescribesOnlyRecordedTracksAndKeptContext() throws {
        var recording = manifest()
        recording.title = "  Board meeting "
        recording.context.sendLocation = false
        let job = try UploadPayload.job(for: recording, clientVersion: "1.4.0")
        let create = try object(job.createBody)
        XCTAssertEqual(create["client_recording_id"] as? String, "0f3c9a7e5b2d4c18a6e1f0b9c8d7e6f5")
        XCTAssertEqual(create["source_client"] as? String, "macos")
        XCTAssertEqual(create["title"] as? String, "Board meeting")
        XCTAssertEqual(create["duration_ms"] as? Int, 60_000)
        XCTAssertEqual(create["started_at"] as? String, "2027-01-15T08:00:00.000Z")
        XCTAssertEqual(create["timezone"] as? String, "Europe/Prague")
        let tracks = try XCTUnwrap(create["tracks"] as? [[String: Any]])
        XCTAssertEqual(tracks.count, 1)
        XCTAssertEqual(tracks[0]["track_id"] as? String, "mic")
        XCTAssertEqual(tracks[0]["kind"] as? String, "microphone")
        XCTAssertEqual(tracks[0]["channel_index"] as? Int, 0)
        XCTAssertEqual((create["gaps"] as? [[String: Any]])?.first?["reason"] as? String, "sleep")
        XCTAssertNotNil(create["app_activity"])
        XCTAssertEqual((create["calendar_event"] as? [String: Any])?["title"] as? String, "Board")
        XCTAssertNil(create["location"])

        let segment = try object(job.segmentBody)
        XCTAssertEqual(segment["mime_type"] as? String, "audio/mp4")
        XCTAssertEqual(segment["size_bytes"] as? Int, 480_000)
        XCTAssertEqual(segment["sequence"] as? Int, 0)
    }

    func testTheSameManifestAlwaysProducesTheSameBytes() throws {
        XCTAssertEqual(try UploadPayload.job(for: manifest(), clientVersion: nil),
                       try UploadPayload.job(for: manifest(), clientVersion: nil))
    }

    func testElapsedText() {
        XCTAssertEqual(RecorderText.elapsed(ms: 65_400), "1:05")
        XCTAssertEqual(RecorderText.elapsed(ms: 3_726_000), "1:02:06")
    }
}

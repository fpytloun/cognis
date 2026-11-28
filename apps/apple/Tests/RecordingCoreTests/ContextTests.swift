import XCTest
@testable import RecordingCore

final class ContextTests: XCTestCase {
    private let now = Date(timeIntervalSince1970: 1_800_000_000)

    private func event(_ title: String, start: Double, end: Double, attendees: Int = 0, allDay: Bool = false) -> CalendarCandidate {
        CalendarCandidate(context: CalendarContext(
            title: title, startsAt: now.addingTimeInterval(start * 60), endsAt: now.addingTimeInterval(end * 60),
            organizer: nil, attendees: (0..<attendees).map { .init(name: "P\($0)", email: nil) }, meetingURL: nil),
            isAllDay: allDay)
    }

    func testCalendarPrefersARunningMeetingWithAttendees() {
        let chosen = ContextSelection.calendarEvent([
            event("Holiday", start: -600, end: 600, allDay: true),
            event("Focus block", start: -30, end: 60),
            event("Board", start: -5, end: 55, attendees: 4),
            event("Yesterday", start: -1500, end: -1440, attendees: 3),
        ], at: now)
        XCTAssertEqual(chosen?.title, "Board")
    }

    func testCalendarAcceptsAMeetingStartingSoonButNotLater() {
        XCTAssertEqual(ContextSelection.calendarEvent([event("Standup", start: 8, end: 23)], at: now)?.title, "Standup")
        XCTAssertNil(ContextSelection.calendarEvent([event("Lunch", start: 45, end: 90)], at: now))
        XCTAssertNil(ContextSelection.calendarEvent([event("Ended", start: -60, end: 0)], at: now))
    }

    func testLocationIsCoarse() {
        let place = ContextSelection.coarse(latitude: 50.087_451, longitude: 14.421_254, accuracyM: 35, name: "Prague")
        XCTAssertEqual(place, LocationContext(name: "Prague", latitude: 50.09, longitude: 14.42, accuracyM: 1_000))
    }

    func testAppActivityTimelineOnTheRecordingClock() {
        var timeline = AppActivityTimeline()
        timeline.activate(bundleID: "us.zoom.xos", appName: "zoom.us", positionMs: 0)
        timeline.activate(bundleID: "us.zoom.xos", appName: "zoom.us", positionMs: 5_000) // same app: no new entry
        timeline.activate(bundleID: "com.apple.Safari", appName: "Safari", positionMs: 60_000)
        timeline.activate(bundleID: "com.apple.Notes", appName: "Notes", positionMs: 60_000) // replaced while paused
        timeline.close(at: 90_000)
        XCTAssertEqual(timeline.entries, [
            AppActivityEntry(startMs: 0, endMs: 60_000, bundleID: "us.zoom.xos", appName: "zoom.us"),
            AppActivityEntry(startMs: 60_000, endMs: 90_000, bundleID: "com.apple.Notes", appName: "Notes"),
        ])
    }
}

@MainActor
final class CoordinatorContextTests: XCTestCase {
    func testActivityAndOptInContextReachTheUploadPayload() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("recording-context-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        var sources: [FakeSource] = []
        let recorder = RecordingCoordinator(store: RecordingStore(root: root)) { _ in
            sources = [FakeSource(.microphone)]
            return sources
        }
        recorder.scope = RecordingScope(serverOrigin: "https://cognis.example", account: "filip@example.com")
        try recorder.start(frontmostBundleID: "us.zoom.xos", frontmostName: "zoom.us")
        let id = try XCTUnwrap(recorder.active?.id)
        recorder.attachContext(id, calendar: CalendarContext(title: "Board", startsAt: nil, endsAt: nil, organizer: nil,
                                                             attendees: [], meetingURL: nil),
                               location: nil)
        sources[0].play(origin: hostClockSeconds(), from: 0, seconds: 1, nominalRate: 48_000, actualRate: 48_000, burst: 0...1)
        recorder.appActivated(bundleID: "com.apple.Notes", appName: "Notes")
        let stopped = try XCTUnwrap(try recorder.stop())
        XCTAssertEqual(stopped.context.appActivity.map(\.bundleID), ["us.zoom.xos", "com.apple.Notes"])
        XCTAssertEqual(stopped.context.calendarEvent?.title, "Board")

        // Context that arrives after stop is not added behind the review.
        recorder.attachContext(id, calendar: nil, location: LocationContext(name: "Late", latitude: 1, longitude: 1, accuracyM: 1_000))
        XCTAssertNil(recorder.recordings.first?.context.location)
        try recorder.send(id, title: "", reviewed: stopped.context, sendAppActivity: false, sendCalendarEvent: true,
                          sendLocation: true, clientVersion: nil)
        let body = try XCTUnwrap(recorder.recordings.first?.upload?.createBody)
        let create = try XCTUnwrap(try JSONSerialization.jsonObject(with: body) as? [String: Any])
        XCTAssertNil(create["app_activity"])  // left out in review
        XCTAssertNil(create["title"])         // empty: Cognis suggests one
        XCTAssertNil(create["location"])
        XCTAssertEqual((create["calendar_event"] as? [String: Any])?["title"] as? String, "Board")
    }

    func testWakeWithoutAnyInputKeepsTheRecordingPaused() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("recording-wake-" + UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        var sources: [FakeSource] = []
        let recorder = RecordingCoordinator(store: RecordingStore(root: root)) { _ in
            sources = [FakeSource(.microphone)]
            return sources
        }
        var failures: [Error] = []
        recorder.onCaptureFailure = { failures.append($0) }
        recorder.scope = RecordingScope(serverOrigin: "https://cognis.example", account: "filip@example.com")
        try recorder.start()
        sources[0].play(origin: hostClockSeconds(), from: 0, seconds: 1, nominalRate: 48_000, actualRate: 48_000, burst: 0...1)
        recorder.systemWillSleep()
        sources[0].failure = .deviceFailed(.microphone, "gone")
        recorder.systemDidWake()
        XCTAssertEqual(recorder.active?.state, .paused)
        XCTAssertEqual(failures.map { $0 as? CaptureError }, [.noTrack])
        XCTAssertTrue(recorder.active?.gaps.isEmpty ?? false) // the sleep pause is still open
        let stopped = try XCTUnwrap(try recorder.stop())
        XCTAssertEqual(stopped.gaps.map(\.reason), [.sleep])
        XCTAssertGreaterThan(stopped.durationMs, 900)
    }
}

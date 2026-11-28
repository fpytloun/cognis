import Foundation

/// Server profile and account a recording belongs to. Uploads use only this identity.
public struct RecordingScope: Codable, Hashable, Sendable {
    public var serverOrigin: String
    public var account: String
    public init(serverOrigin: String, account: String) {
        self.serverOrigin = serverOrigin
        self.account = account.lowercased()
    }
}

public enum RecordingTrackID: String, Codable, CaseIterable, Sendable {
    case microphone = "mic"
    case system

    /// Channel in the exported stereo file: 0 microphone, 1 system audio.
    public var channel: Int { self == .microphone ? 0 : 1 }
}

/// Local lifecycle. Discarding deletes the recording directory.
public enum RecordingState: String, Codable, Sendable {
    case recording, paused
    /// The app ended while recording; finalized chunks are kept.
    case interrupted
    /// Stopped and exported, waiting for Send or Discard.
    case review
    /// Send was chosen; the upload job is persisted.
    case queued
    /// The server rejected the credential; waits for sign-in to this scope.
    case waitingForSignIn
    /// The server refused the upload; the user can retry or discard.
    case failed
    /// The server confirmed the upload; local audio is kept for the retention period.
    case uploaded

    public var isCapturing: Bool { self == .recording || self == .paused }
}

public struct RecordingChunk: Codable, Equatable, Sendable {
    public var track: RecordingTrackID
    public var file: String
    /// Position of the first frame on the track's timeline.
    public var startFrame: Int64
    public var frames: Int64
    public var sampleRate: Double
}

public struct RecordingGapEntry: Codable, Equatable, Sendable {
    public enum Reason: String, Codable, Sendable { case interrupted, sleep, paused }
    public var atMs: Int
    public var durationMs: Int
    public var reason: Reason
}

public struct AppActivityEntry: Codable, Equatable, Sendable {
    public var startMs: Int
    public var endMs: Int
    public var bundleID: String?
    public var appName: String?
}

public struct CalendarContext: Codable, Equatable, Sendable {
    public struct Attendee: Codable, Equatable, Sendable {
        public var name: String?
        public var email: String?
        public init(name: String?, email: String?) { self.name = name; self.email = email }
    }
    public var title: String?
    public var startsAt: Date?
    public var endsAt: Date?
    public var organizer: String?
    public var attendees: [Attendee]
    public var meetingURL: String?
    public init(title: String?, startsAt: Date?, endsAt: Date?, organizer: String?,
                attendees: [Attendee], meetingURL: String?) {
        self.title = title; self.startsAt = startsAt; self.endsAt = endsAt
        self.organizer = organizer; self.attendees = attendees; self.meetingURL = meetingURL
    }
}

public struct LocationContext: Codable, Equatable, Sendable {
    public var name: String?
    public var latitude: Double?
    public var longitude: Double?
    public var accuracyM: Double?
    public init(name: String?, latitude: Double?, longitude: Double?, accuracyM: Double?) {
        self.name = name; self.latitude = latitude; self.longitude = longitude; self.accuracyM = accuracyM
    }
}

/// Context captured during recording. Each part is sent only if the user keeps it in review.
public struct RecordingContext: Codable, Equatable, Sendable {
    public var appActivity: [AppActivityEntry] = []
    public var calendarEvent: CalendarContext?
    public var location: LocationContext?
    public var sendAppActivity = true
    public var sendCalendarEvent = true
    public var sendLocation = true
    public init() {}
}

public struct ExportedAudio: Codable, Equatable, Sendable {
    public var file: String
    public var sizeBytes: Int64
    public var sha256: String
    public var durationMs: Int
}

/// The persisted upload job. `createBody` and the declaration are fixed when Send is
/// chosen, because the server accepts a retry only with the same payload.
public struct UploadJob: Codable, Equatable, Sendable {
    public var createBody: Data
    public var segmentBody: Data
    public var recordingID: String?
    public var segmentID: String?
    public var attempts = 0
    public var nextAttemptAt: Date?
    public var lastError: String?
    public var confirmedAt: Date?
    public init(createBody: Data, segmentBody: Data) {
        self.createBody = createBody
        self.segmentBody = segmentBody
    }
}

public struct RecordingTrackInfo: Codable, Equatable, Sendable {
    public var track: RecordingTrackID
    public var deviceName: String?
    /// False when its permission was denied or capture failed; the other track continues.
    public var available: Bool
}

/// Versioned on-disk description of one recording.
public struct RecordingManifest: Codable, Equatable, Sendable {
    public static let currentVersion = 1

    public var version = RecordingManifest.currentVersion
    /// Also the server's `client_recording_id`.
    public var id: String
    public var scope: RecordingScope
    public var state: RecordingState
    public var startedAt: Date
    public var endedAt: Date?
    public var durationMs = 0
    public var title: String?
    public var timezone: String?
    public var tracks: [RecordingTrackInfo] = []
    public var chunks: [RecordingChunk] = []
    public var gaps: [RecordingGapEntry] = []
    public var context = RecordingContext()
    public var export: ExportedAudio?
    public var upload: UploadJob?

    public init(id: String = UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased(),
                scope: RecordingScope, startedAt: Date, timezone: String? = TimeZone.current.identifier) {
        self.id = id
        self.scope = scope
        self.state = .recording
        self.startedAt = startedAt
        self.timezone = timezone
    }

    /// Path of the recording in the web app; valid once the server created it.
    public var libraryPath: String? { upload?.recordingID.map { "/library/artifact/\($0)" } }
}

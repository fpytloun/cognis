import Foundation

/// What the server is told about a macOS recording (`RecordingCreate` and one segment).
/// Built once when Send is chosen; a retry must send exactly the same bytes.
public enum UploadPayload {
    public static let mimeType = "audio/mp4"

    public static func job(for manifest: RecordingManifest, clientVersion: String?) throws -> UploadJob {
        guard let export = manifest.export else { throw PayloadError.notExported }
        let iso = ISO8601DateFormatter()
        iso.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        let recorded = Set(manifest.chunks.map(\.track))
        var create: [String: Any] = [
            "client_recording_id": manifest.id,
            "source_client": "macos",
            "started_at": iso.string(from: manifest.startedAt),
            "ended_at": iso.string(from: manifest.endedAt ?? manifest.startedAt.addingTimeInterval(Double(export.durationMs) / 1000)),
            "duration_ms": export.durationMs,
            "tracks": manifest.tracks.filter { recorded.contains($0.track) }.map { track -> [String: Any] in
                var value: [String: Any] = ["track_id": track.track.rawValue,
                                            "kind": track.track == .microphone ? "microphone" : "system",
                                            "channel_index": track.track.channel]
                if let name = track.deviceName { value["device_name"] = String(name.prefix(200)) }
                return value
            },
            "gaps": manifest.gaps.map { ["at_ms": $0.atMs, "duration_ms": $0.durationMs, "reason": $0.reason.rawValue] },
        ]
        if let title = manifest.title?.trimmingCharacters(in: .whitespacesAndNewlines), !title.isEmpty {
            create["title"] = String(title.prefix(300))
        }
        if let clientVersion { create["client_version"] = String(clientVersion.prefix(64)) }
        if let timezone = manifest.timezone { create["timezone"] = timezone }
        let context = manifest.context
        if context.sendAppActivity, !context.appActivity.isEmpty {
            create["app_activity"] = context.appActivity.prefix(2_000).map { entry -> [String: Any] in
                var value: [String: Any] = ["start_ms": entry.startMs, "end_ms": entry.endMs]
                if let bundle = entry.bundleID { value["bundle_id"] = String(bundle.prefix(200)) }
                if let name = entry.appName { value["app_name"] = String(name.prefix(200)) }
                return value
            }
        }
        if context.sendCalendarEvent, let event = context.calendarEvent {
            var value: [String: Any] = ["attendees": event.attendees.prefix(100).map { attendee -> [String: Any] in
                var item: [String: Any] = [:]
                if let name = attendee.name { item["name"] = String(name.prefix(200)) }
                if let email = attendee.email { item["email"] = String(email.prefix(320)) }
                return item
            }]
            if let title = event.title { value["title"] = String(title.prefix(300)) }
            if let starts = event.startsAt { value["starts_at"] = iso.string(from: starts) }
            if let ends = event.endsAt { value["ends_at"] = iso.string(from: ends) }
            if let organizer = event.organizer { value["organizer"] = String(organizer.prefix(320)) }
            if let url = event.meetingURL, url.count <= 2_048 { value["meeting_url"] = url }
            create["calendar_event"] = value
        }
        if context.sendLocation, let location = context.location {
            var value: [String: Any] = [:]
            if let name = location.name { value["name"] = String(name.prefix(300)) }
            if let latitude = location.latitude { value["latitude"] = latitude }
            if let longitude = location.longitude { value["longitude"] = longitude }
            if let accuracy = location.accuracyM { value["accuracy_m"] = accuracy }
            create["location"] = value
        }
        let segment: [String: Any] = [
            "sequence": 0, "offset_ms": 0, "duration_ms": export.durationMs, "mime_type": mimeType,
            "size_bytes": export.sizeBytes, "sha256": export.sha256,
        ]
        return UploadJob(createBody: try JSONSerialization.data(withJSONObject: create, options: [.sortedKeys]),
                         segmentBody: try JSONSerialization.data(withJSONObject: segment, options: [.sortedKeys]))
    }

    public enum PayloadError: Error { case notExported }
}

public enum RecorderText {
    /// `m:ss` below an hour, `h:mm:ss` above.
    public static func elapsed(ms: Int) -> String {
        let seconds = max(0, ms / 1000)
        let (h, m, s) = (seconds / 3600, seconds / 60 % 60, seconds % 60)
        return h > 0 ? String(format: "%d:%02d:%02d", h, m, s) : String(format: "%d:%02d", m, s)
    }

    public static func state(_ manifest: RecordingManifest) -> String {
        switch manifest.state {
        case .recording: "Recording"
        case .paused: "Paused"
        case .interrupted: "Interrupted — review saved audio"
        case .review: "Not sent"
        case .queued: manifest.upload?.lastError.map { "Uploading — retrying (\($0))" } ?? "Uploading"
        case .waitingForSignIn: "Waiting for sign-in"
        case .failed: "Upload failed" + (manifest.upload?.lastError.map { ": \($0)" } ?? "")
        case .uploaded: "Sent"
        }
    }
}

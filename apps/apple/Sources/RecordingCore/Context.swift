import Foundation

/// Foreground application timeline on the recording clock. Best effort: switches while
/// paused or asleep are attributed to the moment recording continues.
public struct AppActivityTimeline: Equatable, Sendable {
    public private(set) var entries: [AppActivityEntry] = []

    public init(entries: [AppActivityEntry] = []) { self.entries = entries }

    /// A different app became frontmost at `positionMs`.
    public mutating func activate(bundleID: String?, appName: String?, positionMs: Int) {
        if let last = entries.last, last.bundleID == bundleID { return }
        close(at: positionMs)
        // An app replaced at the same instant (while paused) left no time on the recording.
        if let last = entries.last, last.startMs == positionMs { entries.removeLast() }
        entries.append(AppActivityEntry(startMs: positionMs, endMs: positionMs, bundleID: bundleID, appName: appName))
    }

    /// Ends the open entry at `positionMs` (stop, or the next activation).
    public mutating func close(at positionMs: Int) {
        guard let index = entries.indices.last else { return }
        entries[index].endMs = max(entries[index].startMs, positionMs)
    }
}

/// A calendar event as read from the calendar store, before it is chosen.
public struct CalendarCandidate: Equatable, Sendable {
    public var context: CalendarContext
    public var isAllDay: Bool
    public init(context: CalendarContext, isAllDay: Bool) {
        self.context = context
        self.isAllDay = isAllDay
    }
}

public enum ContextSelection {
    /// The event the recording most likely belongs to: a timed event running at `date`, or
    /// starting within 10 minutes; among those the one with attendees, then the latest start.
    public static func calendarEvent(_ candidates: [CalendarCandidate], at date: Date) -> CalendarContext? {
        let soon = date.addingTimeInterval(10 * 60)
        return candidates
            .filter { !$0.isAllDay }
            .filter { candidate in
                guard let start = candidate.context.startsAt, let end = candidate.context.endsAt else { return false }
                return start <= soon && end > date
            }
            .max { lhs, rhs in
                let left = (!lhs.context.attendees.isEmpty, lhs.context.startsAt ?? .distantPast)
                let right = (!rhs.context.attendees.isEmpty, rhs.context.startsAt ?? .distantPast)
                return left.0 != right.0 ? !left.0 : left.1 < right.1
            }?.context
    }

    /// Coarse location: coordinates rounded to 0.01° (about 1 km) and accuracy no finer than 1 km.
    public static func coarse(latitude: Double, longitude: Double, accuracyM: Double, name: String?) -> LocationContext {
        func round2(_ value: Double) -> Double { (value * 100).rounded() / 100 }
        return LocationContext(name: name, latitude: round2(latitude), longitude: round2(longitude),
                               accuracyM: max(1_000, accuracyM))
    }
}

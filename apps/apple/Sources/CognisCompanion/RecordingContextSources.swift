import CoreLocation
import EventKit
import Foundation
import RecordingCore
import SwiftUI

/// Opt-in calendar and location context. Both are off until the user turns them on; turning
/// one on asks for its permission then, never when a recording starts. A denied or failed
/// lookup leaves the recording without that context and never blocks it.
@MainActor
final class RecordingContextSources: ObservableObject {
    static let calendarKey = "recordingCalendarContext"
    static let locationKey = "recordingLocationContext"

    @Published var calendarEnabled: Bool { didSet { defaults.set(calendarEnabled, forKey: Self.calendarKey) } }
    @Published var locationEnabled: Bool { didSet { defaults.set(locationEnabled, forKey: Self.locationKey) } }
    @Published var calendarNote: String?
    @Published var locationNote: String?

    private let defaults: UserDefaults
    private let events = EKEventStore()
    private let location = LocationLookup()

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        calendarEnabled = defaults.bool(forKey: Self.calendarKey)
        locationEnabled = defaults.bool(forKey: Self.locationKey)
    }

    func setCalendar(_ enabled: Bool) {
        guard enabled else { calendarEnabled = false; calendarNote = nil; return }
        // The completion-handler form keeps the non-Sendable store on the main actor; the async
        // form is rejected by the Swift 6.1 compiler that release CI uses. EventKit calls the
        // handler on its own queue, so it is explicitly @Sendable (nonisolated) on every
        // toolchain and only hops to the main actor inside the task.
        events.requestFullAccessToEvents { @Sendable granted, _ in
            Task { @MainActor in
                self.calendarEnabled = granted
                self.calendarNote = granted ? nil : "Calendar access is off. Allow Cognis in System Settings → Privacy & Security → Calendars."
            }
        }
    }

    func setLocation(_ enabled: Bool) {
        guard enabled else { locationEnabled = false; locationNote = nil; return }
        Task { @MainActor in
            let granted = await location.authorize()
            locationEnabled = granted
            locationNote = granted ? nil : "Location access is off. Allow Cognis in System Settings → Privacy & Security → Location Services."
        }
    }

    /// Context for a recording that started at `date`.
    func collect(at date: Date) async -> (CalendarContext?, LocationContext?) {
        var calendar: CalendarContext?
        if calendarEnabled, EKEventStore.authorizationStatus(for: .event) == .fullAccess {
            let predicate = events.predicateForEvents(withStart: date.addingTimeInterval(-12 * 3600),
                                                      end: date.addingTimeInterval(12 * 3600), calendars: nil)
            let candidates = events.events(matching: predicate).map { event in
                CalendarCandidate(context: CalendarContext(
                    title: event.title, startsAt: event.startDate, endsAt: event.endDate,
                    organizer: event.organizer?.name,
                    attendees: (event.attendees ?? []).map { attendee in
                        let email = attendee.url.scheme == "mailto" ? attendee.url.absoluteString.replacingOccurrences(of: "mailto:", with: "") : nil
                        return .init(name: attendee.name, email: email)
                    },
                    meetingURL: event.url?.absoluteString), isAllDay: event.isAllDay)
            }
            calendar = ContextSelection.calendarEvent(candidates, at: date)
        }
        let place = locationEnabled ? await location.current() : nil
        return (calendar, place)
    }
}

/// One coarse location fix with a short timeout.
@MainActor
final class LocationLookup: NSObject, CLLocationManagerDelegate {
    private let manager = CLLocationManager()
    private var authorization: CheckedContinuation<Bool, Never>?
    private var fix: CheckedContinuation<CLLocation?, Never>?

    override init() {
        super.init()
        manager.delegate = self
        manager.desiredAccuracy = kCLLocationAccuracyKilometer
    }

    private var granted: Bool {
        [.authorizedAlways, .authorized].contains(manager.authorizationStatus)
    }

    func authorize() async -> Bool {
        guard manager.authorizationStatus == .notDetermined else { return granted }
        return await withCheckedContinuation { continuation in
            authorization = continuation
            manager.requestWhenInUseAuthorization()
        }
    }

    func current() async -> LocationContext? {
        guard granted, fix == nil else { return nil }
        let location: CLLocation? = await withCheckedContinuation { continuation in
            fix = continuation
            manager.requestLocation()
            Task { @MainActor [weak self] in
                try? await Task.sleep(for: .seconds(15))
                self?.finish(nil)
            }
        }
        guard let location else { return nil }
        let name = try? await CLGeocoder().reverseGeocodeLocation(location).first?.locality
        return ContextSelection.coarse(latitude: location.coordinate.latitude, longitude: location.coordinate.longitude,
                                       accuracyM: location.horizontalAccuracy, name: name ?? nil)
    }

    private func finish(_ location: CLLocation?) {
        fix?.resume(returning: location)
        fix = nil
    }

    nonisolated func locationManagerDidChangeAuthorization(_ manager: CLLocationManager) {
        let status = manager.authorizationStatus
        MainActor.assumeIsolated {
            guard status != .notDetermined else { return }
            authorization?.resume(returning: granted)
            authorization = nil
        }
    }

    nonisolated func locationManager(_ manager: CLLocationManager, didUpdateLocations locations: [CLLocation]) {
        let last = locations.last
        MainActor.assumeIsolated { finish(last) }
    }

    nonisolated func locationManager(_ manager: CLLocationManager, didFailWithError error: Error) {
        MainActor.assumeIsolated { finish(nil) }
    }
}

struct RecordingContextSettingsView: View {
    @ObservedObject var sources: RecordingContextSources

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Toggle("Add the current calendar event and attendees",
                   isOn: Binding(get: { sources.calendarEnabled }, set: { sources.setCalendar($0) }))
            if let note = sources.calendarNote { Text(note).font(.footnote).foregroundStyle(.orange) }
            Toggle("Add my approximate location",
                   isOn: Binding(get: { sources.locationEnabled }, set: { sources.setLocation($0) }))
            if let note = sources.locationNote { Text(note).font(.footnote).foregroundStyle(.orange) }
            Text("Context is shown in review before sending, and you can leave each part out.")
                .font(.footnote).foregroundStyle(.secondary)
        }
    }
}

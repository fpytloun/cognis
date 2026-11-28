import AVFoundation
import RecordingCore
import SwiftUI

/// Observable mirror of the coordinator for the SwiftUI windows.
@MainActor
final class RecorderModel: ObservableObject {
    @Published var recordings: [RecordingManifest] = []
    @Published var activeID: String?
    @Published var uploadingID: String?
    @Published var uploaderAccount: String?
    @Published var canSignIn = false
}

struct RecordingsListView: View {
    @ObservedObject var model: RecorderModel
    let review: (String) -> Void
    let retry: (String) -> Void
    let discard: (RecordingManifest) -> Void
    let openLibrary: (String) -> Void
    let signIn: () -> Void
    let context: AnyView

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                if let account = model.uploaderAccount {
                    Label("Uploads as \(account)", systemImage: "checkmark.seal").foregroundStyle(.secondary)
                } else {
                    Label("Sign in to upload recordings from this Mac", systemImage: "person.crop.circle.badge.exclamationmark")
                        .foregroundStyle(.secondary)
                }
                Spacer()
                if model.canSignIn {
                    Button(model.uploaderAccount == nil ? "Sign In…" : "Sign In Again…", action: signIn)
                }
            }
            .padding(12)
            Divider()
            if model.recordings.isEmpty {
                Text("No recordings on this Mac. Start one from the menu bar.")
                    .foregroundStyle(.secondary).frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                List(model.recordings, id: \.id) { recording in
                    row(recording)
                }
            }
            Divider()
            context.padding(12)
            Text("Sent recordings stay on this Mac for 7 days, then the local copy is removed.")
                .font(.footnote).foregroundStyle(.secondary).padding([.horizontal, .bottom], 12)
        }
        .frame(minWidth: 520, minHeight: 360)
    }

    @ViewBuilder private func row(_ recording: RecordingManifest) -> some View {
        HStack(alignment: .firstTextBaseline) {
            VStack(alignment: .leading, spacing: 2) {
                Text(recording.title?.isEmpty == false ? recording.title! : recording.startedAt.formatted(date: .abbreviated, time: .shortened))
                    .font(.headline)
                Text("\(RecorderText.elapsed(ms: recording.durationMs)) · \(RecorderText.state(recording))")
                    .font(.subheadline).foregroundStyle(recording.state == .failed ? .red : .secondary)
            }
            Spacer()
            if recording.id != model.activeID {
                switch recording.state {
                case .interrupted, .review: Button("Review…") { review(recording.id) }
                case .failed: Button("Retry") { retry(recording.id) }
                case .waitingForSignIn: Button("Sign In…", action: signIn).disabled(!model.canSignIn)
                default: EmptyView()
                }
                if let path = recording.libraryPath, recording.state == .uploaded {
                    Button("Open in Library") { openLibrary(path) }
                }
                Button(recording.state == .uploaded ? "Remove" : "Discard…", role: .destructive) { discard(recording) }
                    .disabled(recording.id == model.uploadingID)
            }
        }
        .padding(.vertical, 4)
    }
}

struct ReviewView: View {
    let recording: RecordingManifest
    let audioURL: URL?
    let send: (_ title: String, _ apps: Bool, _ calendar: Bool, _ location: Bool) -> Void
    let discard: () -> Void
    @State private var title: String
    @State private var apps = true
    @State private var calendar = true
    @State private var location = true
    @StateObject private var player = ReviewPlayer()

    init(recording: RecordingManifest, audioURL: URL?,
         send: @escaping (String, Bool, Bool, Bool) -> Void, discard: @escaping () -> Void) {
        self.recording = recording
        self.audioURL = audioURL
        self.send = send
        self.discard = discard
        _title = State(initialValue: recording.title ?? recording.context.calendarEvent?.title ?? "")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            TextField("Title (optional — Cognis suggests one)", text: $title).textFieldStyle(.roundedBorder)
            HStack {
                Button { player.toggle(audioURL) } label: {
                    Image(systemName: player.playing ? "pause.fill" : "play.fill").frame(width: 18)
                }
                .disabled(audioURL == nil)
                .accessibilityLabel(player.playing ? "Pause" : "Play")
                ProgressView(value: player.progress)
                Text(RecorderText.elapsed(ms: recording.durationMs)).monospacedDigit().foregroundStyle(.secondary)
            }
            ForEach(recording.tracks.filter { !$0.available }, id: \.track) { track in
                Label(track.track == .microphone ? "The microphone was not recorded." : "System audio was not recorded.",
                      systemImage: "exclamationmark.triangle").foregroundStyle(.orange)
            }
            if !recording.gaps.isEmpty {
                Text("\(recording.gaps.count) pause\(recording.gaps.count == 1 ? "" : "s") (paused, sleep or interruption) are left out of the audio.")
                    .font(.footnote).foregroundStyle(.secondary)
            }
            GroupBox("Sent to Cognis") {
                VStack(alignment: .leading, spacing: 6) {
                    Text("The audio (microphone and system audio as separate channels), the title, the time and the pauses.")
                        .font(.footnote).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                    if !recording.context.appActivity.isEmpty {
                        Toggle("Apps in the foreground (\(Set(recording.context.appActivity.compactMap(\.appName)).count))", isOn: $apps)
                    }
                    if let event = recording.context.calendarEvent {
                        Toggle("Calendar event: \(event.title ?? "Untitled") (\(event.attendees.count) attendees)", isOn: $calendar)
                    }
                    if let place = recording.context.location {
                        Toggle("Location: \(place.name ?? "approximate coordinates")", isOn: $location)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            HStack {
                Button("Discard…", role: .destructive, action: discard)
                Spacer()
                Button("Send") { player.stop(); send(title, apps, calendar, location) }
                    .keyboardShortcut(.defaultAction)
            }
        }
        .padding(18)
        .frame(width: 460)
        .onDisappear { player.stop() }
    }
}

@MainActor
final class ReviewPlayer: ObservableObject {
    @Published var playing = false
    @Published var progress = 0.0
    private var player: AVAudioPlayer?
    private var timer: Timer?

    func toggle(_ url: URL?) {
        if playing { player?.pause(); playing = false; timer?.invalidate(); return }
        if player == nil, let url { player = try? AVAudioPlayer(contentsOf: url) }
        guard let player, player.play() else { return }
        playing = true
        timer = Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated {
                guard let self, let player = self.player else { return }
                self.progress = player.duration > 0 ? player.currentTime / player.duration : 0
                if !player.isPlaying { self.playing = false; self.timer?.invalidate() }
            }
        }
    }

    func stop() {
        player?.stop()
        timer?.invalidate()
        playing = false
    }
}

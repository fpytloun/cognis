import AppKit
import AVFoundation
import CompanionContract
import RecordingCore
import SwiftUI

/// Native surfaces of the recorder. The coordinator owns the recordings; this connects it to
/// the system (sleep, account changes), the tray and the review and list windows.
@MainActor
final class RecorderController: NSObject, NSWindowDelegate {
    let coordinator: RecordingCoordinator
    let model = RecorderModel()
    /// Rebuilds the status menu (owned by the app delegate).
    var rebuildMenu: (() -> Void)?
    /// Opens an exact web route, such as `/library/artifact/<id>`, in the main window.
    var openRoute: ((String) -> Void)?
    weak var statusItem: NSStatusItem? { didSet { renderStatus() } }
    private var observers: [NSObjectProtocol] = []
    private var timer: Timer?
    private var elapsedItem: NSMenuItem?
    private var listWindow: NSWindow?
    private var reviewWindows: [String: NSWindow] = [:]
    private var contextSettings: AnyView = AnyView(EmptyView())
    private let credentials: UploaderCredentialStore = KeychainUploaderCredentials()
    private let transport = URLSessionTransport()
    private var uploadTimer: Timer?
    private var signInWindow: NSWindow?
    let context = RecordingContextSources()

    init(coordinator: RecordingCoordinator) {
        self.coordinator = coordinator
        super.init()
        let center = NSWorkspace.shared.notificationCenter
        observers.append(center.addObserver(forName: NSWorkspace.willSleepNotification, object: nil, queue: .main) {
            [weak self] _ in MainActor.assumeIsolated { self?.coordinator.systemWillSleep() }
        })
        observers.append(center.addObserver(forName: NSWorkspace.didWakeNotification, object: nil, queue: .main) {
            [weak self] _ in MainActor.assumeIsolated {
                self?.coordinator.systemDidWake()
                self?.scheduleUploads()
            }
        })
        coordinator.onChange = { [weak self] in self?.changed() }
        coordinator.onQueued = { [weak self] in self?.scheduleUploads() }
        contextSettings = AnyView(RecordingContextSettingsView(sources: context))
        observers.append(center.addObserver(forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: .main) {
            [weak self] note in
            let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
            let (bundle, name) = (app?.bundleIdentifier, app?.localizedName)
            MainActor.assumeIsolated { self?.coordinator.appActivated(bundleID: bundle, appName: name) }
        })
        coordinator.onCaptureFailure = { [weak self] error in
            guard let self else { return }
            if self.coordinator.active != nil {
                self.alert("Recording paused", "\(error) The audio saved so far is kept. Resume when the input is available, or stop the recording.")
            } else {
                self.alert("Recording stopped", "\(error) The audio saved so far is kept; review it from Recordings.")
            }
        }
        do {
            let recovered = try coordinator.launch()
            if !recovered.isEmpty { NSLog("Cognis recorder: %d interrupted recording(s) recovered", recovered.count) }
        } catch {
            NSLog("Cognis recorder: launch recovery failed: %@", "\(error)")
        }
        signIn = { [weak self] in self?.showSignIn() }
        scheduleUploads()
    }

    // MARK: - Uploads

    /// Runs the queue now and again at the earliest retry time.
    func scheduleUploads() {
        uploadTimer?.invalidate()
        uploadTimer = nil
        Task { @MainActor [weak self] in
            guard let self else { return }
            let next = await self.coordinator.processUploads(uploader: RecordingUploader(transport: self.transport),
                                                             credentials: self.credentials)
            self.updateAccountState()
            guard let next else { return }
            self.uploadTimer = Timer.scheduledTimer(withTimeInterval: max(1, next.timeIntervalSinceNow), repeats: false) {
                [weak self] _ in MainActor.assumeIsolated { self?.scheduleUploads() }
            }
        }
    }

    private func updateAccountState() {
        let scope = coordinator.scope
        model.canSignIn = scope != nil
        model.uploaderAccount = scope.flatMap { (try? credentials.credential(for: $0)) != nil ? $0.account : nil }
    }

    private func showSignIn() {
        guard let scope = coordinator.scope else {
            return alert("Sign in to Cognis first", "Open Cognis and sign in; recordings upload to the account that is open there.")
        }
        if let signInWindow {
            if signInScope == scope { NSApp.activate(); return signInWindow.makeKeyAndOrderFront(nil) }
            closeSignIn()
        }
        let flow = UploaderSignIn(scope: scope, transport: transport, credentials: credentials)
        let view = UploaderSignInView(account: scope.account, server: scope.serverOrigin, signIn: flow) { [weak self] success in
            guard let self else { return }
            if self.signInScope == scope { self.closeSignIn() }
            if success { self.coordinator.signedIn(scope) }
            self.updateAccountState()
        }
        let window = NSWindow(contentViewController: NSHostingController(rootView: view))
        window.title = "Sign In to Upload"
        window.isReleasedWhenClosed = false
        window.delegate = self
        signInWindow = window
        signInScope = scope
        NSApp.activate()
        window.center()
        window.makeKeyAndOrderFront(nil)
    }

    private var signInScope: RecordingScope?

    private func closeSignIn() {
        let window = signInWindow
        signInWindow = nil
        signInScope = nil
        window?.close()
    }

    /// Recordings for the server and account the web app reports as signed in.
    func setAccount(_ account: String?, profile: ServerProfile?) {
        let scope = account.flatMap { account in profile.map { RecordingScope(serverOrigin: $0.origin.absoluteString, account: account) } }
        // A sign-in started for another server or account must not post there any more.
        if signInScope != nil, signInScope != scope { closeSignIn() }
        guard let scope else { coordinator.scope = nil; updateAccountState(); return }
        coordinator.scope = scope
        updateAccountState()
        scheduleUploads()
    }

    func terminate() {
        coordinator.stopForQuit()
        timer?.invalidate()
        uploadTimer?.invalidate()
        observers.forEach(NSWorkspace.shared.notificationCenter.removeObserver)
        observers.removeAll()
    }

    static func storeRoot() -> URL {
        let support = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        // The bundle identifier separates the standard, preview and acceptance apps.
        return support.appendingPathComponent(Bundle.main.bundleIdentifier ?? "cz.fpy.cognis.companion", isDirectory: true)
            .appendingPathComponent("Recordings", isDirectory: true)
    }

    // MARK: - Tray

    func menuItems() -> [NSMenuItem] {
        var items: [NSMenuItem] = []
        func add(_ title: String, _ action: Selector?, enabled: Bool = true) -> NSMenuItem {
            let item = NSMenuItem(title: title, action: action, keyEquivalent: "")
            item.target = self
            item.isEnabled = enabled && action != nil
            items.append(item)
            return item
        }
        if let active = coordinator.active {
            let item = add(elapsedTitle(active), nil)
            item.image = NSImage(systemSymbolName: active.state == .paused ? "pause.circle.fill" : "record.circle.fill",
                                 accessibilityDescription: nil)
            elapsedItem = item
            _ = active.state == .paused ? add("Resume Recording", #selector(resume)) : add("Pause Recording", #selector(pause))
            _ = add("Stop Recording…", #selector(stop))
        } else {
            elapsedItem = nil
            _ = add(coordinator.canStart ? "Start Recording" : "Start Recording (sign in to Cognis first)",
                    #selector(start), enabled: coordinator.canStart)
        }
        let waiting = visibleRecordings.filter { [.interrupted, .review, .failed, .waitingForSignIn].contains($0.state) }.count
        _ = add(waiting > 0 ? "Recordings (\(waiting) need attention)…" : "Recordings…", #selector(showRecordings))
        items.append(.separator())
        return items
    }

    private func elapsedTitle(_ manifest: RecordingManifest) -> String {
        (manifest.state == .paused ? "Paused " : "Recording ") + RecorderText.elapsed(ms: coordinator.activePositionMs)
    }

    private func changed() {
        model.recordings = visibleRecordings
        model.uploadingID = coordinator.uploadingID
        model.activeID = coordinator.active?.id
        renderStatus()
        rebuildMenu?()
    }

    private func renderStatus() {
        guard let statusItem, let button = statusItem.button else { return }
        statusItem.length = coordinator.active == nil ? NSStatusItem.squareLength : NSStatusItem.variableLength
        let active = coordinator.active
        if let active {
            button.title = " " + RecorderText.elapsed(ms: coordinator.activePositionMs)
            button.imagePosition = .imageLeading
            button.contentTintColor = active.state == .paused ? .systemOrange : .systemRed
            button.setAccessibilityLabel(elapsedTitle(active))
            if timer == nil {
                timer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in
                    MainActor.assumeIsolated { self?.tick() }
                }
            }
        } else {
            button.title = ""
            button.imagePosition = .imageOnly
            button.contentTintColor = nil
            button.setAccessibilityLabel(nil)
            timer?.invalidate()
            timer = nil
        }
    }

    private func tick() {
        guard let active = coordinator.active else { return renderStatus() }
        statusItem?.button?.title = " " + RecorderText.elapsed(ms: coordinator.activePositionMs)
        elapsedItem?.title = elapsedTitle(active)
    }

    @objc private func start() {
        Task { @MainActor in
            if AVCaptureDevice.authorizationStatus(for: .audio) == .notDetermined {
                _ = await AVCaptureDevice.requestAccess(for: .audio)
            }
            do {
                // The menu bar click does not activate Cognis, so this is the app the user was in.
                let front = NSWorkspace.shared.frontmostApplication
                let failed = try coordinator.start(frontmostBundleID: front?.bundleIdentifier, frontmostName: front?.localizedName)
                if let id = coordinator.active?.id, let started = coordinator.active?.startedAt {
                    Task { @MainActor [weak self] in
                        guard let self else { return }
                        let (calendar, location) = await self.context.collect(at: started)
                        self.coordinator.attachContext(id, calendar: calendar, location: location)
                    }
                }
                guard !failed.isEmpty else { return }
                let alert = NSAlert()
                alert.messageText = failed.count == 1 && failed[0] == .permissionDenied(.microphone)
                    ? "Recording without the microphone" : "Recording only part of the audio"
                alert.informativeText = failed.map(\.description).joined(separator: "\n\n")
                    + "\n\nContinue with the remaining track, or stop and discard this recording?"
                alert.addButton(withTitle: "Continue")
                alert.addButton(withTitle: "Stop and Discard")
                NSApp.activate()
                if alert.runModal() == .alertSecondButtonReturn, let id = coordinator.active?.id {
                    coordinator.stopForQuit()
                    try? coordinator.discard(id)
                }
            } catch {
                alert("Recording could not start", "\(error)")
            }
        }
    }

    @objc private func pause() { perform { try coordinator.pause() } }

    @objc private func resume() {
        perform {
            let failed = try coordinator.resume()
            if !failed.isEmpty { alert("Part of the audio stopped", failed.map(\.description).joined(separator: "\n\n")) }
        }
    }

    @objc private func stop() {
        perform {
            if let stopped = try coordinator.stop() { showReview(stopped) }
        }
    }

    // MARK: - Windows

    @objc func showRecordings() {
        if listWindow == nil {
            let view = RecordingsListView(
                model: model,
                review: { [weak self] id in self?.review(id) },
                retry: { [weak self] id in self?.perform { try self?.coordinator.retry(id) } },
                discard: { [weak self] recording in self?.confirmDiscard(recording) },
                openLibrary: { [weak self] path in self?.openRoute?(path) },
                signIn: { [weak self] in self?.signIn?() },
                context: contextSettings)
            let window = NSWindow(contentViewController: NSHostingController(rootView: view))
            window.title = "Recordings"
            window.setContentSize(NSSize(width: 600, height: 440))
            window.isReleasedWhenClosed = false
            window.delegate = self
            listWindow = window
        }
        changed()
        NSApp.activate()
        listWindow?.makeKeyAndOrderFront(nil)
    }

    /// Opt-in context settings shown in the list window (calendar, location).
    func setContextSettings<V: View>(_ view: V) { contextSettings = AnyView(view) }
    /// Starts the native sign-in for uploads; set by the upload integration.
    var signIn: (() -> Void)?

    private func review(_ id: String) {
        perform {
            if let manifest = try coordinator.review(id) { showReview(manifest) }
        }
    }

    /// Only the signed-in account's recordings: row actions (sign-in, Library) act on that
    /// account. Other accounts' recordings keep uploading with their own key.
    private var visibleRecordings: [RecordingManifest] {
        guard let scope = coordinator.scope else { return [] }
        return coordinator.recordings.filter { $0.scope == scope }
    }

    private func showReview(_ manifest: RecordingManifest) {
        if let window = reviewWindows[manifest.id] {
            NSApp.activate()
            return window.makeKeyAndOrderFront(nil)
        }
        let id = manifest.id
        let audio = manifest.export.map { coordinator.store.file(manifest, $0.file) }
        let view = ReviewView(recording: manifest, audioURL: audio, send: { [weak self] title, apps, calendar, location in
            guard let self else { return }
            self.perform {
                try self.coordinator.send(id, title: title, reviewed: manifest.context,
                                          sendAppActivity: apps, sendCalendarEvent: calendar,
                                          sendLocation: location, clientVersion: Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String)
            }
            self.reviewWindows.removeValue(forKey: id)?.close()
        }, discard: { [weak self] in
            guard let self, let manifest = self.coordinator.recordings.first(where: { $0.id == id }) else { return }
            if self.confirmDiscard(manifest) { self.reviewWindows.removeValue(forKey: id)?.close() }
        })
        let window = NSWindow(contentViewController: NSHostingController(rootView: view))
        window.title = "Review Recording"
        window.isReleasedWhenClosed = false
        window.delegate = self
        reviewWindows[id] = window
        NSApp.activate()
        window.center()
        window.makeKeyAndOrderFront(nil)
    }

    @discardableResult
    private func confirmDiscard(_ recording: RecordingManifest) -> Bool {
        let alert = NSAlert()
        if recording.state == .uploaded {
            alert.messageText = "Remove the local copy?"
            alert.informativeText = "The recording stays in Cognis."
            alert.addButton(withTitle: "Remove")
        } else {
            alert.messageText = "Discard this recording?"
            // Once Send was chosen an upload may have reached Cognis, recorded ID or not.
            alert.informativeText = recording.upload != nil
                ? "The audio on this Mac is deleted. Part of it may already be in Cognis; check Library."
                : "The audio on this Mac is deleted. It was not sent to Cognis."
            alert.addButton(withTitle: "Discard")
        }
        alert.addButton(withTitle: "Cancel")
        NSApp.activate()
        guard alert.runModal() == .alertFirstButtonReturn else { return false }
        perform { try coordinator.discard(recording.id) }
        return true
    }

    func windowWillClose(_ notification: Notification) {
        guard let window = notification.object as? NSWindow else { return }
        if window === listWindow { return }
        if window === signInWindow { signInWindow = nil; signInScope = nil; return }
        if let id = reviewWindows.first(where: { $0.value === window })?.key { reviewWindows.removeValue(forKey: id) }
    }

    func perform(_ action: () throws -> Void) {
        do { try action() } catch { alert("Recording", "\(error)") }
    }

    func alert(_ title: String, _ message: String) {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = message
        NSApp.activate()
        alert.runModal()
    }
}

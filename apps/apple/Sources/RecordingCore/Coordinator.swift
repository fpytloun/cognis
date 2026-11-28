import Foundation

/// Owns local recordings independently of any web view: capture, durable storage and review.
/// Constructed and retained by the app delegate; every UI surface reads from here.
@MainActor
public final class RecordingCoordinator {
    public let store: RecordingStore
    public private(set) var recordings: [RecordingManifest] = []
    /// Manifests that exist on disk but could not be read; never deleted automatically.
    public private(set) var unreadable: [URL] = []
    /// Server profile and account currently signed in to the web app; nil disables Start.
    public var scope: RecordingScope? { didSet { if scope != oldValue { onChange?() } } }
    public var onChange: (() -> Void)?
    /// Capture stopped on its own (disk full, device failure); the recording is interrupted.
    public var onCaptureFailure: ((Error) -> Void)?

    private let makeSources: (RecordingScope) -> [CaptureSource]
    private let now: () -> Date
    private var session: RecordingSession?
    private var pausedBySleep = false
    private var activity = AppActivityTimeline()

    public init(store: RecordingStore, makeSources: @escaping (RecordingScope) -> [CaptureSource],
                now: @escaping () -> Date = Date.init) {
        self.store = store
        self.makeSources = makeSources
        self.now = now
    }

    /// At app launch: interrupted captures are recovered and expired uploads are removed.
    @discardableResult
    public func launch() throws -> [RecordingManifest] {
        let recovered = try store.recover()
        try store.purgeExpired(now: now())
        reload()
        return recovered
    }

    public func reload() {
        let loaded = store.loadAll()
        recordings = loaded.manifests
        unreadable = loaded.unreadable
        onChange?()
    }

    public var active: RecordingManifest? { session?.manifest }
    public var activePositionMs: Int { session?.positionMs ?? 0 }
    public var canStart: Bool { scope != nil && session == nil }

    /// Starts a recording. Returns the tracks that could not start; the caller lets the user
    /// continue with the remaining track or discard.
    @discardableResult
    public func start(frontmostBundleID: String? = nil, frontmostName: String? = nil) throws -> [CaptureError] {
        guard let scope, session == nil else { return [] }
        let started = RecordingSession(store: store, manifest: RecordingManifest(scope: scope, startedAt: now()),
                                       sources: makeSources(scope))
        started.onFailure = { [weak self] error in
            Task { @MainActor in self?.captureFailed(error) }
        }
        let errors: [CaptureError]
        do {
            errors = try started.start()
        } catch {
            try? store.delete(started.manifest)
            throw error
        }
        session = started
        activity = AppActivityTimeline()
        if frontmostBundleID != nil || frontmostName != nil {
            appActivated(bundleID: frontmostBundleID, appName: frontmostName)
        }
        reload()
        return errors
    }

    /// Another app became frontmost during the active recording.
    public func appActivated(bundleID: String?, appName: String?) {
        guard let session else { return }
        activity.activate(bundleID: bundleID, appName: appName, positionMs: session.positionMs)
        let entries = activity.entries
        try? session.update { $0.context.appActivity = entries }
    }

    /// Opt-in context gathered after start; nil values leave the recording without it.
    /// Only while that recording is still capturing: once it is stopped, review shows a fixed
    /// context and nothing may be added behind it.
    public func attachContext(_ id: String, calendar: CalendarContext?, location: LocationContext?) {
        guard calendar != nil || location != nil, let session, session.manifest.id == id else { return }
        try? session.update { manifest in
            if let calendar { manifest.context.calendarEvent = calendar }
            if let location { manifest.context.location = location }
        }
        reload()
    }

    private func closeActivity(_ session: RecordingSession) {
        guard !activity.entries.isEmpty else { return }
        activity.close(at: session.positionMs)
        let entries = activity.entries
        try? session.update { $0.context.appActivity = entries }
    }

    public func pause() throws {
        try session?.pause()
        pausedBySleep = false
        reload()
    }

    @discardableResult
    public func resume() throws -> [CaptureError] {
        pausedBySleep = false
        let errors = try session?.resume() ?? []
        reload()
        return errors
    }

    public func systemWillSleep() {
        guard session?.manifest.state == .recording else { return }
        try? session?.pause(reason: .sleep)
        pausedBySleep = true
        reload()
    }

    public func systemDidWake() {
        guard pausedBySleep else { return }
        do {
            try resume()
        } catch {
            // No input came back: the recording stays paused with its audio kept.
            reload()
            onCaptureFailure?(error)
        }
    }

    /// Stops the active recording and exports it for review.
    @discardableResult
    public func stop() throws -> RecordingManifest? {
        guard let session else { return nil }
        self.session = nil
        pausedBySleep = false
        closeActivity(session)
        let stopped = try session.stop()
        defer { reload() }
        return try exportForReview(stopped)
    }

    /// At quit: finalize the open chunks quickly; the export happens when the user reviews it.
    public func stopForQuit() {
        guard let session else { return }
        self.session = nil
        closeActivity(session)
        _ = try? session.stop()
    }

    /// Prepares a stopped or interrupted recording for the review window.
    public func review(_ id: String) throws -> RecordingManifest? {
        guard let manifest = recordings.first(where: { $0.id == id }) else { return nil }
        guard manifest.state == .interrupted || (manifest.state == .review && manifest.export == nil) else { return manifest }
        defer { reload() }
        var stopped = manifest
        stopped.state = .review
        return try exportForReview(stopped)
    }

    /// Fixes title and context choices into a persisted upload job. The upload queue sends it;
    /// from here on the payload no longer changes, so a retry is the same request.
    /// `reviewed` is the context the review window showed; anything else is never sent.
    public func send(_ id: String, title: String?, reviewed: RecordingContext, sendAppActivity: Bool,
                     sendCalendarEvent: Bool, sendLocation: Bool, clientVersion: String?) throws {
        guard var manifest = recordings.first(where: { $0.id == id }), manifest.state == .review else { return }
        manifest.context = reviewed
        manifest.title = title
        manifest.context.sendAppActivity = sendAppActivity
        manifest.context.sendCalendarEvent = sendCalendarEvent
        manifest.context.sendLocation = sendLocation
        manifest.upload = try UploadPayload.job(for: manifest, clientVersion: clientVersion)
        manifest.state = .queued
        try store.save(manifest)
        reload()
        onQueued?()
    }

    /// After a refused upload: try the same job again.
    public func retry(_ id: String) throws {
        guard var manifest = recordings.first(where: { $0.id == id }),
              [.failed, .waitingForSignIn].contains(manifest.state), manifest.upload != nil else { return }
        manifest.state = .queued
        manifest.upload?.attempts = 0
        manifest.upload?.nextAttemptAt = nil
        manifest.upload?.lastError = nil
        try store.save(manifest)
        tried.remove(id)
        reload()
        onQueued?()
    }

    /// Called when a job becomes ready to send.
    public var onQueued: (() -> Void)?

    /// Upload progress of the recording being sent: (sent parts, total parts).
    public private(set) var uploadProgress: [String: (Int, Int)] = [:]
    /// The recording being sent right now; it cannot be discarded until the attempt settles.
    public private(set) var uploadingID: String?
    private var uploading = false
    private var rescan = false
    /// Jobs already attempted in the running pass; Retry and sign-in make a job eligible again.
    private var tried: Set<String> = []

    /// Sends every due queued recording, one at a time, and records each outcome. A recording
    /// is sent only with the credential of its own scope. Work queued during a transfer is
    /// picked up before returning. Returns the earliest next retry.
    @discardableResult
    public func processUploads(uploader: RecordingUploader, credentials: UploaderCredentialStore) async -> Date? {
        guard !uploading else { rescan = true; return nil }
        uploading = true
        defer { uploading = false }
        try? store.purgeExpired(now: now())
        tried = []
        repeat {
            rescan = false
            // The stored manifests, so a discard or retry made during the last transfer counts.
            reload()
            for candidate in recordings where candidate.state == .queued && !tried.contains(candidate.id) {
                if let next = candidate.upload?.nextAttemptAt, next > now() { continue }
                tried.insert(candidate.id)
                await uploadOne(candidate, uploader: uploader, credentials: credentials)
                rescan = true
            }
        } while rescan
        reload()
        return recordings.filter { $0.state == .queued }.compactMap { $0.upload?.nextAttemptAt }.min()
    }

    private func uploadOne(_ listed: RecordingManifest, uploader: RecordingUploader,
                           credentials: UploaderCredentialStore) async {
        guard let candidate = store.loadAll().manifests.first(where: { $0.id == listed.id }),
              candidate.state == .queued else { return }
        do {
            guard let credential = try? credentials.credential(for: candidate.scope) else {
                try? persist(candidate.id) { $0.state = .waitingForSignIn }
                return
            }
            let audio = candidate.export.map { store.file(candidate, $0.file) }
            guard let audio else {
                try? persist(candidate.id) { $0.state = .failed; $0.upload?.lastError = "The exported audio is missing" }
                return
            }
            let id = candidate.id
            uploadingID = id
            onChange?()
            defer { uploadingID = nil }
            let (outcome, recordingID) = await uploader.upload(candidate, audio: audio, credential: credential) { sent, total in
                Task { @MainActor [weak self] in
                    self?.uploadProgress[id] = (sent, total)
                    self?.onChange?()
                }
            }
            uploadProgress[id] = nil
            let at = now()
            // A 401 for a key that was replaced during the attempt: send again with the new one.
            let current = try? credentials.credential(for: candidate.scope)
            let replaced = outcome == .needsSignIn && current != nil && current?.keyID != credential.keyID
            if replaced { tried.remove(id) }
            try? persist(id) { manifest in
                if let recordingID { manifest.upload?.recordingID = recordingID }
                switch outcome {
                case .uploaded:
                    manifest.state = .uploaded
                    manifest.upload?.confirmedAt = at
                    manifest.upload?.lastError = nil
                case .needsSignIn:
                    manifest.state = replaced ? .queued : .waitingForSignIn
                case .refused(let message):
                    manifest.state = .failed
                    manifest.upload?.lastError = message
                case .retryLater(let message):
                    let attempts = (manifest.upload?.attempts ?? 0) + 1
                    manifest.upload?.attempts = attempts
                    manifest.upload?.lastError = message
                    manifest.upload?.nextAttemptAt = at.addingTimeInterval(uploadRetryDelay(attempt: attempts))
                }
            }
            // Only the key this attempt used; a replacement saved meanwhile stays.
            if outcome == .needsSignIn, !replaced, current?.keyID == credential.keyID {
                try? credentials.remove(for: candidate.scope)
            }
        }
    }

    /// After a new uploader key: recordings of that scope waiting for sign-in are queued again.
    public func signedIn(_ scope: RecordingScope) {
        // The stored state: a pass in progress may have just moved a job to waiting.
        for manifest in store.loadAll().manifests where manifest.scope == scope && manifest.state == .waitingForSignIn {
            try? persist(manifest.id) { $0.state = .queued; $0.upload?.nextAttemptAt = nil }
            tried.remove(manifest.id)
        }
        reload()
        onQueued?()
    }

    /// Reads the stored manifest (not the in-memory copy) so concurrent changes are kept.
    private func persist(_ id: String, _ change: (inout RecordingManifest) -> Void) throws {
        guard var manifest = store.loadAll().manifests.first(where: { $0.id == id }) else { return }
        change(&manifest)
        try store.save(manifest)
    }

    public func discard(_ id: String) throws {
        guard session?.manifest.id != id, let manifest = recordings.first(where: { $0.id == id }) else { return }
        guard uploadingID != id else { throw DiscardError.uploading }
        try store.delete(manifest)
        reload()
    }

    /// Persists a change to a stored (not capturing) recording.
    public func update(_ id: String, _ change: (inout RecordingManifest) -> Void) throws {
        if let session, session.manifest.id == id {
            try session.update(change)
        } else if var manifest = recordings.first(where: { $0.id == id }) {
            change(&manifest)
            try store.save(manifest)
        }
        reload()
    }

    private func exportForReview(_ manifest: RecordingManifest) throws -> RecordingManifest {
        var stopped = manifest
        stopped.export = try RecordingExporter.export(stopped, store: store)
        stopped.durationMs = stopped.export?.durationMs ?? stopped.durationMs
        stopped.state = .review
        try store.save(stopped)
        return stopped
    }

    public enum DiscardError: Error, CustomStringConvertible {
        case uploading
        public var description: String { "This recording is being sent. Discard it after the upload attempt ends." }
    }

    private func captureFailed(_ error: Error) {
        session = nil
        reload()
        onCaptureFailure?(error)
    }
}

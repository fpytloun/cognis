@preconcurrency import AVFoundation
import Foundation

/// Host clock in seconds. `mach_absolute_time` stops while the Mac sleeps.
public func hostClockSeconds() -> Double {
    var info = mach_timebase_info_data_t()
    mach_timebase_info(&info)
    return Double(mach_absolute_time()) * Double(info.numer) / Double(info.denom) / 1_000_000_000
}

/// One running capture: places both tracks on a shared timeline and writes short finalized
/// chunks, persisting the manifest after each one. All state lives on `queue`.
public final class RecordingSession: @unchecked Sendable {
    public typealias Failure = @Sendable (Error) -> Void

    private let store: RecordingStore
    private let sources: [CaptureSource]
    private let chunkSeconds: Double
    private let hostNow: @Sendable () -> Double
    private let now: @Sendable () -> Date
    private let queue = DispatchQueue(label: "cz.fpy.cognis.recording.session")
    private var state: RecordingManifest
    private var clock: RecordingClock?
    private var timelines: [RecordingTrackID: TrackTimeline] = [:]
    private var writers: [RecordingTrackID: ChunkWriter] = [:]
    private var running: Set<RecordingTrackID> = []
    private var chunkIndex = 0
    private var pausedAt: (date: Date, positionMs: Int, reason: RecordingGapEntry.Reason)?
    private var failed = false
    public var onFailure: Failure?

    public init(store: RecordingStore, manifest: RecordingManifest, sources: [CaptureSource],
                chunkSeconds: Double = 10, hostNow: @escaping @Sendable () -> Double = hostClockSeconds,
                now: @escaping @Sendable () -> Date = Date.init) {
        self.store = store
        self.state = manifest
        self.sources = sources
        self.chunkSeconds = chunkSeconds
        self.hostNow = hostNow
        self.now = now
    }

    public var manifest: RecordingManifest { queue.sync { state } }

    /// Current recording position in milliseconds (paused time excluded).
    public var positionMs: Int {
        queue.sync {
            guard let clock else { return 0 }
            if let pausedAt { return pausedAt.positionMs }
            return Int(((clock.position(hostSeconds: hostNow()) ?? 0) * 1000).rounded())
        }
    }

    /// Starts every source. Tracks that cannot start are reported and marked unavailable;
    /// the recording continues with the rest. Throws when no track starts.
    @discardableResult
    public func start() throws -> [CaptureError] {
        try queue.sync {
            clock = RecordingClock(originHostSeconds: hostNow())
            let errors = startSources()
            state.tracks = sources.map {
                RecordingTrackInfo(track: $0.track, deviceName: $0.deviceName, available: running.contains($0.track))
            }
            guard !running.isEmpty else {
                clock = nil
                throw CaptureError.noTrack
            }
            state.state = .recording
            try store.save(state)
            return errors
        }
    }

    public func pause(reason: RecordingGapEntry.Reason = .paused) throws {
        try queue.sync {
            guard state.state == .recording, var clock else { return }
            let position = clock.position(hostSeconds: hostNow()) ?? 0
            clock.pause(hostSeconds: hostNow())
            self.clock = clock
            stopSources()
            try closeChunks()
            pausedAt = (now(), Int((position * 1000).rounded()), reason)
            state.state = .paused
            try store.save(state)
        }
    }

    /// Resumes after a pause or sleep and records the gap. Returns tracks that failed to restart.
    @discardableResult
    public func resume() throws -> [CaptureError] {
        try queue.sync {
            guard state.state == .paused, let pausedClock = clock, let paused = pausedAt else { return [] }
            let pausedState = state
            // A failed resume leaves everything as it was: still paused, the pause still open,
            // and no time from the attempt counted as recorded.
            func restore() {
                stopSources()
                clock = pausedClock
                state = pausedState
                pausedAt = paused
            }
            var resumed = pausedClock
            resumed.resume(hostSeconds: hostNow())
            clock = resumed
            let duration = max(0, Int((now().timeIntervalSince(paused.date) * 1000).rounded()))
            state.gaps.append(RecordingGapEntry(atMs: paused.positionMs, durationMs: duration, reason: paused.reason))
            pausedAt = nil
            let errors = startSources()
            guard !running.isEmpty else {
                restore()
                throw CaptureError.noTrack
            }
            for index in state.tracks.indices where !running.contains(state.tracks[index].track) {
                state.tracks[index].available = false
            }
            state.state = .recording
            do {
                try store.save(state)
            } catch {
                restore()
                throw error
            }
            return errors
        }
    }

    /// Stops capture, finalizes the last chunks and leaves the recording ready for export.
    public func stop() throws -> RecordingManifest {
        try queue.sync {
            stopSources()
            try closeChunks()
            if let paused = pausedAt {
                state.gaps.append(RecordingGapEntry(atMs: paused.positionMs,
                    durationMs: max(0, Int((now().timeIntervalSince(paused.date) * 1000).rounded())), reason: paused.reason))
                pausedAt = nil
            }
            state.durationMs = RecordingStore.durationMs(state.chunks)
            state.endedAt = now()
            state.state = .review
            try store.save(state)
            return state
        }
    }

    /// Applies a metadata change (title, context) and persists it.
    public func update(_ change: (inout RecordingManifest) -> Void) throws {
        try queue.sync {
            change(&state)
            try store.save(state)
        }
    }

    // MARK: - Capture

    private func startSources() -> [CaptureError] {
        var errors: [CaptureError] = []
        for source in sources {
            let track = source.track
            do {
                try source.start { [weak self] buffer, host in
                    self?.queue.async { self?.receive(track, buffer, host) }
                }
                running.insert(track)
            } catch let error as CaptureError {
                errors.append(error)
            } catch {
                errors.append(.deviceFailed(track, "\(error)"))
            }
        }
        return errors
    }

    private func stopSources() {
        for source in sources where running.contains(source.track) { source.stop() }
        running.removeAll()
    }

    private func receive(_ track: RecordingTrackID, _ buffer: AVAudioPCMBuffer, _ host: Double) {
        guard !failed, state.state == .recording, running.contains(track),
              let position = clock?.position(hostSeconds: host) else { return }
        do {
            let rate = buffer.format.sampleRate
            if let timeline = timelines[track], timeline.sampleRate != rate {
                // The device changed its rate: close the chunk and continue at the new rate.
                if let writer = writers.removeValue(forKey: track) { state.chunks.append(writer.close()) }
                timelines[track] = TrackTimeline(sampleRate: rate, startFrame: Int64((position * rate).rounded()))
            }
            var timeline = timelines[track] ?? TrackTimeline(sampleRate: rate)
            let chunkStart = timeline.framesWritten
            let placement = timeline.place(position: position, frames: Int(buffer.frameLength))
            let writer = try writers[track] ?? openWriter(track, startFrame: chunkStart, rate: rate)
            writers[track] = writer
            timelines[track] = timeline
            try writer.writeSilence(placement.silenceBefore)
            try writer.write(buffer, from: placement.dropFromStart)
            if Double(writer.frames) >= chunkSeconds * rate {
                state.chunks.append(writers.removeValue(forKey: track)!.close())
                state.durationMs = RecordingStore.durationMs(state.chunks)
                try store.save(state)
            }
        } catch {
            failed = true
            stopSources()
            state.state = .interrupted
            try? store.save(state)
            onFailure?(error)
        }
    }

    private func openWriter(_ track: RecordingTrackID, startFrame: Int64, rate: Double) throws -> ChunkWriter {
        chunkIndex += 1
        return try ChunkWriter(track: track, directory: store.chunksDirectory(state), index: chunkIndex,
                               startFrame: startFrame, sampleRate: rate)
    }

    private func closeChunks() throws {
        for track in RecordingTrackID.allCases {
            if let writer = writers.removeValue(forKey: track) { state.chunks.append(writer.close()) }
        }
        state.durationMs = RecordingStore.durationMs(state.chunks)
    }
}

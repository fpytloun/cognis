import Foundation

/// Maps host time to recording time. Paused stretches are cut out of the recording;
/// sleep is not, because the host clock (`mach_absolute_time`) stops while asleep.
public struct RecordingClock: Equatable, Sendable {
    public let originHostSeconds: Double
    private var pausedSeconds: Double = 0
    private var pausedAt: Double?

    public init(originHostSeconds: Double) { self.originHostSeconds = originHostSeconds }

    public var isPaused: Bool { pausedAt != nil }

    /// Recording seconds at a host time; nil while paused (such audio is dropped).
    public func position(hostSeconds: Double) -> Double? {
        if let pausedAt, hostSeconds >= pausedAt { return nil }
        return hostSeconds - originHostSeconds - pausedSeconds
    }

    public mutating func pause(hostSeconds: Double) {
        if pausedAt == nil { pausedAt = hostSeconds }
    }

    /// Resumes and returns the paused duration in seconds.
    @discardableResult
    public mutating func resume(hostSeconds: Double) -> Double {
        guard let start = pausedAt else { return 0 }
        let paused = max(0, hostSeconds - start)
        pausedSeconds += paused
        pausedAt = nil
        return paused
    }
}

/// Places one track's buffers on the shared recording timeline.
///
/// Each track has its own device clock. Counting samples alone lets the tracks drift
/// apart (−46.5 ppm, 168 ms per hour on olorin's USB DAC), so every buffer is checked
/// against its recording-time position. Small errors are left alone to avoid audible
/// edits; an error beyond the tolerance is corrected with silence or a trim.
public struct TrackTimeline: Equatable, Sendable {
    public let sampleRate: Double
    public let toleranceFrames: Int64
    public private(set) var framesWritten: Int64 = 0

    public struct Placement: Equatable, Sendable {
        /// Silent frames to write before the buffer.
        public var silenceBefore: Int64
        /// Frames to skip at the start of the buffer.
        public var dropFromStart: Int
    }

    /// `startFrame` continues a track whose device changed its sample rate mid-recording.
    public init(sampleRate: Double, toleranceSeconds: Double = 0.02, startFrame: Int64 = 0) {
        self.sampleRate = sampleRate
        toleranceFrames = Int64((toleranceSeconds * sampleRate).rounded())
        framesWritten = startFrame
    }

    /// Placement of a buffer of `frames` whose first frame was captured at `position` seconds.
    public mutating func place(position: Double, frames: Int) -> Placement {
        let expected = Int64((max(0, position) * sampleRate).rounded())
        let error = expected - framesWritten
        var placement = Placement(silenceBefore: 0, dropFromStart: 0)
        if error > toleranceFrames {
            placement.silenceBefore = error
        } else if -error > toleranceFrames {
            placement.dropFromStart = Int(min(Int64(frames), -error))
        }
        framesWritten += placement.silenceBefore + Int64(frames - placement.dropFromStart)
        return placement
    }
}

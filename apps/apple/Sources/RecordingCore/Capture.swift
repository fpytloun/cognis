@preconcurrency import AVFoundation
import Foundation

/// One audio input of a recording. Implementations deliver mono Float32 buffers with the
/// host time (seconds, `mach_absolute_time` based) of their first frame.
public protocol CaptureSource: AnyObject, Sendable {
    var track: RecordingTrackID { get }
    var deviceName: String? { get }
    /// Starts delivery; throws when the permission is missing or the device cannot start.
    func start(deliver: @escaping @Sendable (AVAudioPCMBuffer, Double) -> Void) throws
    func stop()
}

public enum CaptureError: Error, Equatable, CustomStringConvertible {
    case permissionDenied(RecordingTrackID)
    case deviceFailed(RecordingTrackID, String)
    case noTrack

    public var description: String {
        switch self {
        case .permissionDenied(.microphone): "Microphone access is off. Allow Cognis in System Settings → Privacy & Security → Microphone."
        case .permissionDenied(.system): "System audio recording is off. Allow Cognis in System Settings → Privacy & Security → Screen & System Audio Recording."
        case .deviceFailed(let track, let reason): "The \(track == .microphone ? "microphone" : "system audio") could not start: \(reason)"
        case .noTrack: "Neither the microphone nor system audio could be recorded."
        }
    }
}

/// Mono Float32 format used between capture and storage.
public func monoFormat(sampleRate: Double) -> AVAudioFormat {
    AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: sampleRate, channels: 1, interleaved: false)!
}

/// Writes one finalized AAC chunk. The file is readable only after `close()`; a chunk that
/// was open when the app died is unreadable and is removed by recovery.
final class ChunkWriter {
    let track: RecordingTrackID
    let name: String
    let startFrame: Int64
    let format: AVAudioFormat
    private let file: AVAudioFile
    private(set) var frames: Int64 = 0

    init(track: RecordingTrackID, directory: URL, index: Int, startFrame: Int64, sampleRate: Double) throws {
        self.track = track
        self.startFrame = startFrame
        name = "\(track.rawValue)-\(String(format: "%05d", index)).m4a"
        format = monoFormat(sampleRate: sampleRate)
        file = try AVAudioFile(forWriting: directory.appendingPathComponent(name), settings: [
            AVFormatIDKey: kAudioFormatMPEG4AAC, AVSampleRateKey: sampleRate,
            AVNumberOfChannelsKey: 1, AVEncoderBitRateKey: 64_000,
        ], commonFormat: .pcmFormatFloat32, interleaved: false)
    }

    func write(_ buffer: AVAudioPCMBuffer, from start: Int = 0) throws {
        let count = Int(buffer.frameLength) - start
        guard count > 0 else { return }
        if start == 0 {
            try file.write(from: buffer)
        } else {
            guard let slice = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(count)),
                  let source = buffer.floatChannelData?[0], let target = slice.floatChannelData?[0] else { return }
            slice.frameLength = AVAudioFrameCount(count)
            target.update(from: source + start, count: count)
            try file.write(from: slice)
        }
        frames += Int64(count)
    }

    func writeSilence(_ count: Int64) throws {
        var remaining = count
        while remaining > 0 {
            let size = AVAudioFrameCount(min(remaining, 48_000))
            guard let silence = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: size) else { return }
            silence.frameLength = size
            if let data = silence.floatChannelData?[0] { data.initialize(repeating: 0, count: Int(size)) }
            try file.write(from: silence)
            frames += Int64(size)
            remaining -= Int64(size)
        }
    }

    func close() -> RecordingChunk {
        file.close()
        return RecordingChunk(track: track, file: name, startFrame: startFrame, frames: frames, sampleRate: format.sampleRate)
    }
}

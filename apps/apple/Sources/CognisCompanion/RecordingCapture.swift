@preconcurrency import AVFoundation
import CoreAudio
import Foundation
import RecordingCore

private let hostTimebase: Double = {
    var info = mach_timebase_info_data_t()
    mach_timebase_info(&info)
    return Double(info.numer) / Double(info.denom) / 1_000_000_000
}()

/// Copies channel 0 (or the mean of all channels) into an owned mono buffer.
private func ownedMono(_ list: UnsafePointer<AudioBufferList>, format: AVAudioFormat, frames: Int, downmix: Bool)
    -> AVAudioPCMBuffer? {
    guard frames > 0,
          let mono = AVAudioPCMBuffer(pcmFormat: monoFormat(sampleRate: format.sampleRate), frameCapacity: AVAudioFrameCount(frames)),
          let target = mono.floatChannelData?[0] else { return nil }
    mono.frameLength = AVAudioFrameCount(frames)
    target.initialize(repeating: 0, count: frames)
    let buffers = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: list))
    let channels = Int(format.channelCount)
    if format.isInterleaved, let data = buffers.first?.mData?.assumingMemoryBound(to: Float.self) {
        let used = downmix ? channels : 1
        for frame in 0..<frames {
            var sum: Float = 0
            for channel in 0..<used { sum += data[frame * channels + channel] }
            target[frame] = sum / Float(used)
        }
    } else {
        let used = downmix ? buffers.count : min(1, buffers.count)
        for buffer in buffers.prefix(used) {
            guard let data = buffer.mData?.assumingMemoryBound(to: Float.self) else { continue }
            for frame in 0..<frames { target[frame] += data[frame] / Float(used) }
        }
    }
    return mono
}

/// Microphone through AVAudioEngine with voice processing (echo cancellation), so speaker
/// audio picked up without headphones is attenuated on the microphone track.
/// Runtime behavior needs the Microphone permission and is verified by the phase 0 runbook.
final class MicrophoneCaptureSource: CaptureSource, @unchecked Sendable {
    let track = RecordingTrackID.microphone
    var deviceName: String? { AVCaptureDevice.default(for: .audio)?.localizedName }
    private let lock = NSLock()
    private var engine: AVAudioEngine?
    private var configurationObserver: NSObjectProtocol?
    private var deliver: (@Sendable (AVAudioPCMBuffer, Double) -> Void)?

    func start(deliver: @escaping @Sendable (AVAudioPCMBuffer, Double) -> Void) throws {
        guard AVCaptureDevice.authorizationStatus(for: .audio) == .authorized else {
            throw CaptureError.permissionDenied(.microphone)
        }
        lock.lock(); self.deliver = deliver; lock.unlock()
        try startEngine()
    }

    private func startEngine() throws {
        let engine = AVAudioEngine()
        let input = engine.inputNode
        // Without voice processing the recording still works, only with more echo.
        try? input.setVoiceProcessingEnabled(true)
        if input.isVoiceProcessingEnabled {
            input.voiceProcessingOtherAudioDuckingConfiguration = .init(enableAdvancedDucking: false, duckingLevel: .min)
        }
        let format = input.outputFormat(forBus: 0)
        input.installTap(onBus: 0, bufferSize: 4_096, format: format) { [weak self] buffer, when in
            guard let self, let mono = ownedMono(buffer.audioBufferList, format: format,
                                                  frames: Int(buffer.frameLength), downmix: false) else { return }
            self.lock.lock(); let deliver = self.deliver; self.lock.unlock()
            deliver?(mono, Double(when.hostTime) * hostTimebase)
        }
        do {
            try engine.start()
        } catch {
            input.removeTap(onBus: 0)
            throw CaptureError.deviceFailed(.microphone, error.localizedDescription)
        }
        // A changed input device or format stops the engine; restart on the new device.
        configurationObserver = NotificationCenter.default.addObserver(
            forName: .AVAudioEngineConfigurationChange, object: engine, queue: nil) { [weak self] _ in
            guard let self else { return }
            self.teardown()
            try? self.startEngine()
        }
        lock.lock(); self.engine = engine; lock.unlock()
    }

    private func teardown() {
        lock.lock(); let engine = self.engine; self.engine = nil; lock.unlock()
        if let configurationObserver { NotificationCenter.default.removeObserver(configurationObserver) }
        configurationObserver = nil
        engine?.inputNode.removeTap(onBus: 0)
        engine?.stop()
    }

    func stop() {
        lock.lock(); deliver = nil; lock.unlock()
        teardown()
    }
}

/// System audio through an unmuted global Core Audio process tap in a private aggregate
/// device. macOS shows the System Audio Recording prompt at the first start; there is no
/// public API to read that permission beforehand.
final class SystemAudioCaptureSource: CaptureSource, @unchecked Sendable {
    let track = RecordingTrackID.system
    private(set) var deviceName: String? = "System audio"
    private var tapID = AudioObjectID(kAudioObjectUnknown)
    private var aggregateID = AudioObjectID(kAudioObjectUnknown)
    private var procID: AudioDeviceIOProcID?

    func start(deliver: @escaping @Sendable (AVAudioPCMBuffer, Double) -> Void) throws {
        let description = CATapDescription(stereoGlobalTapButExcludeProcesses: [])
        description.uuid = UUID()
        description.muteBehavior = .unmuted
        description.isPrivate = true
        description.name = "Cognis recording"
        var status = AudioHardwareCreateProcessTap(description, &tapID)
        guard status == noErr else { throw failure("tap", status) }
        let output = Self.defaultOutputUID()
        let aggregate: [String: Any] = [
            kAudioAggregateDeviceNameKey: "Cognis recording",
            kAudioAggregateDeviceUIDKey: "cz.fpy.cognis.recording." + UUID().uuidString,
            kAudioAggregateDeviceMainSubDeviceKey: output,
            kAudioAggregateDeviceIsPrivateKey: true,
            kAudioAggregateDeviceIsStackedKey: false,
            kAudioAggregateDeviceTapAutoStartKey: true,
            kAudioAggregateDeviceSubDeviceListKey: [[kAudioSubDeviceUIDKey: output]],
            kAudioAggregateDeviceTapListKey: [[kAudioSubTapDriftCompensationKey: true,
                                               kAudioSubTapUIDKey: description.uuid.uuidString]],
        ]
        status = AudioHardwareCreateAggregateDevice(aggregate as CFDictionary, &aggregateID)
        guard status == noErr else { stop(); throw failure("aggregate device", status) }
        var address = AudioObjectPropertyAddress(mSelector: kAudioTapPropertyFormat,
            mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
        var asbd = AudioStreamBasicDescription()
        var size = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        status = AudioObjectGetPropertyData(tapID, &address, 0, nil, &size, &asbd)
        guard status == noErr, let format = AVAudioFormat(streamDescription: &asbd) else { stop(); throw failure("tap format", status) }
        let bytesPerFrame = Int(asbd.mBytesPerFrame)
        status = AudioDeviceCreateIOProcIDWithBlock(&procID, aggregateID, nil) { _, inData, inTime, _, _ in
            let bytes = Int(inData.pointee.mBuffers.mDataByteSize)
            guard bytesPerFrame > 0,
                  let mono = ownedMono(inData, format: format, frames: bytes / bytesPerFrame, downmix: true) else { return }
            deliver(mono, Double(inTime.pointee.mHostTime) * hostTimebase)
        }
        guard status == noErr, let procID else { stop(); throw failure("IO", status) }
        status = AudioDeviceStart(aggregateID, procID)
        guard status == noErr else { stop(); throw failure("start", status) }
    }

    func stop() {
        if let procID, aggregateID != kAudioObjectUnknown {
            AudioDeviceStop(aggregateID, procID)
            AudioDeviceDestroyIOProcID(aggregateID, procID)
        }
        procID = nil
        if aggregateID != kAudioObjectUnknown { AudioHardwareDestroyAggregateDevice(aggregateID) }
        if tapID != kAudioObjectUnknown { AudioHardwareDestroyProcessTap(tapID) }
        aggregateID = AudioObjectID(kAudioObjectUnknown)
        tapID = AudioObjectID(kAudioObjectUnknown)
    }

    private func failure(_ stage: String, _ status: OSStatus) -> CaptureError {
        .deviceFailed(.system, "\(stage) failed (\(status))")
    }

    private static func defaultOutputUID() -> String {
        var address = AudioObjectPropertyAddress(mSelector: kAudioHardwarePropertyDefaultSystemOutputDevice,
            mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
        var device = AudioObjectID(kAudioObjectUnknown)
        var size = UInt32(MemoryLayout<AudioObjectID>.size)
        AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &address, 0, nil, &size, &device)
        address.mSelector = kAudioDevicePropertyDeviceUID
        var uid: CFString?
        size = UInt32(MemoryLayout<CFString?>.size)
        _ = withUnsafeMutablePointer(to: &uid) { AudioObjectGetPropertyData(device, &address, 0, nil, &size, $0) }
        return (uid as String?) ?? ""
    }
}

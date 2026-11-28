// Phase 0 recording spike. Prints one JSON object per line.
//
//   RecordingSpike probe              no permission needed: devices, clock domains, API presence
//   RecordingSpike clock [seconds]    no permission needed: output-device clock rate vs host clock
//   RecordingSpike capture [seconds] [--no-vp] [--out DIR]
//                                     needs System Audio Recording + Microphone: unmuted process tap
//                                     and the microphone (voice processing on by default) into two
//                                     M4A files, with host-time drift, gaps, sleep and device events
import AppKit
import AVFoundation
import CoreAudio
import Foundation
import RecordingCore

nonisolated(unsafe) let output = FileHandle.standardOutput
let outputLock = NSLock()

func emit(_ event: String, _ fields: [String: Any] = [:]) {
    var object = fields
    object["event"] = event
    object["t"] = Date().timeIntervalSince1970
    guard let data = try? JSONSerialization.data(withJSONObject: object, options: [.sortedKeys]) else { return }
    outputLock.lock(); output.write(data + Data("\n".utf8)); outputLock.unlock()
}

let timebase: Double = {
    var info = mach_timebase_info_data_t()
    mach_timebase_info(&info)
    return Double(info.numer) / Double(info.denom) / 1_000_000_000
}()
func hostSeconds(_ hostTime: UInt64) -> Double { Double(hostTime) * timebase }

// MARK: Core Audio property helpers

func read<T>(_ object: AudioObjectID, _ selector: AudioObjectPropertySelector,
             scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal, _ initial: T) -> (OSStatus, T) {
    var address = AudioObjectPropertyAddress(mSelector: selector, mScope: scope, mElement: kAudioObjectPropertyElementMain)
    var value = initial
    var size = UInt32(MemoryLayout<T>.size)
    let status = withUnsafeMutablePointer(to: &value) { AudioObjectGetPropertyData(object, &address, 0, nil, &size, $0) }
    return (status, value)
}

func readString(_ object: AudioObjectID, _ selector: AudioObjectPropertySelector) -> String? {
    let (status, value): (OSStatus, CFString?) = read(object, selector, nil as CFString?)
    return status == noErr ? value as String? : nil
}

func readArray(_ object: AudioObjectID, _ selector: AudioObjectPropertySelector) -> [AudioObjectID] {
    var address = AudioObjectPropertyAddress(mSelector: selector, mScope: kAudioObjectPropertyScopeGlobal,
                                             mElement: kAudioObjectPropertyElementMain)
    var size: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(object, &address, 0, nil, &size) == noErr, size > 0 else { return [] }
    var ids = [AudioObjectID](repeating: 0, count: Int(size) / MemoryLayout<AudioObjectID>.size)
    guard AudioObjectGetPropertyData(object, &address, 0, nil, &size, &ids) == noErr else { return [] }
    return ids
}

func defaultDevice(_ selector: AudioObjectPropertySelector) -> AudioObjectID {
    read(AudioObjectID(kAudioObjectSystemObject), selector, AudioObjectID(kAudioObjectUnknown)).1
}

func describe(_ device: AudioObjectID) -> [String: Any] {
    var transport: UInt32 = 0
    transport = read(device, kAudioDevicePropertyTransportType, transport).1
    let fourCC = String(bytes: withUnsafeBytes(of: transport.bigEndian, Array.init), encoding: .ascii) ?? "?"
    return [
        "id": device,
        "name": readString(device, kAudioObjectPropertyName) ?? "?",
        "uid": readString(device, kAudioDevicePropertyDeviceUID) ?? "?",
        "nominal_rate": read(device, kAudioDevicePropertyNominalSampleRate, Float64(0)).1,
        "clock_domain": read(device, kAudioDevicePropertyClockDomain, UInt32(0)).1,
        "transport": fourCC,
        "safety_offset_in": read(device, kAudioDevicePropertySafetyOffset, scope: kAudioObjectPropertyScopeInput, UInt32(0)).1,
        "latency_in": read(device, kAudioDevicePropertyLatency, scope: kAudioObjectPropertyScopeInput, UInt32(0)).1,
    ]
}

// MARK: probe

func probe() {
    let os = ProcessInfo.processInfo.operatingSystemVersion
    emit("os", ["version": "\(os.majorVersion).\(os.minorVersion).\(os.patchVersion)",
                "bundle": Bundle.main.bundleIdentifier ?? "(unbundled)"])
    let input = defaultDevice(kAudioHardwarePropertyDefaultInputDevice)
    let out = defaultDevice(kAudioHardwarePropertyDefaultSystemOutputDevice)
    emit("default_input", describe(input))
    emit("default_output", describe(out))
    let inDomain = read(input, kAudioDevicePropertyClockDomain, UInt32(0)).1
    let outDomain = read(out, kAudioDevicePropertyClockDomain, UInt32(0)).1
    emit("clock_domains", ["same": inDomain != 0 && inDomain == outDomain, "input": inDomain, "output": outDomain])
    emit("process_objects", ["count": readArray(AudioObjectID(kAudioObjectSystemObject),
                                                 kAudioHardwarePropertyProcessObjectList).count])
    // Read-only status: never requests authorization.
    let mic = AVCaptureDevice.authorizationStatus(for: .audio)
    emit("permission", ["microphone": ["notDetermined", "restricted", "denied", "authorized"][mic.rawValue],
                        "system_audio": "no public preflight API; first tap IO shows the prompt"])
    emit("api", ["CATapDescription": NSClassFromString("CATapDescription") != nil,
                 "AudioHardwareCreateProcessTap": dlsym(UnsafeMutableRawPointer(bitPattern: -2), "AudioHardwareCreateProcessTap") != nil,
                 "voice_processing": true])
    emit("frontmost_app", ["bundle": NSWorkspace.shared.frontmostApplication?.bundleIdentifier ?? "?"])
}

// MARK: clock

/// Observes an IOProc on the default output device (rendering silence, no permission) and fits
/// its sample clock against the host clock.
func clock(seconds: Double) {
    let device = defaultDevice(kAudioHardwarePropertyDefaultSystemOutputDevice)
    let nominal = read(device, kAudioDevicePropertyNominalSampleRate, Float64(0)).1
    let lock = NSLock()
    var points: [ClockObservation] = []
    var procID: AudioDeviceIOProcID?
    let queue = DispatchQueue(label: "spike.clock")
    var status = AudioDeviceCreateIOProcIDWithBlock(&procID, device, queue) { _, _, _, outData, outTime in
        let time = outTime.pointee
        guard time.mFlags.contains([.sampleTimeValid, .hostTimeValid]) else { return }
        lock.lock(); points.append(ClockObservation(hostSeconds: hostSeconds(time.mHostTime), sampleTime: time.mSampleTime)); lock.unlock()
        for buffer in UnsafeMutableAudioBufferListPointer(outData) { if let data = buffer.mData { memset(data, 0, Int(buffer.mDataByteSize)) } }
    }
    guard status == noErr, let procID else { return emit("error", ["stage": "ioproc", "status": status]) }
    status = AudioDeviceStart(device, procID)
    guard status == noErr else { return emit("error", ["stage": "start", "status": status]) }
    RunLoop.main.run(until: Date().addingTimeInterval(seconds))
    AudioDeviceStop(device, procID)
    AudioDeviceDestroyIOProcID(device, procID)
    lock.lock(); let observed = points; lock.unlock()
    guard let fit = ClockRateEstimate.fit(observed) else { return emit("error", ["stage": "fit", "points": observed.count]) }
    let cycles = zip(observed.dropFirst(), observed).map { $0.sampleTime - $1.sampleTime }
    emit("clock", ["device": readString(device, kAudioObjectPropertyName) ?? "?", "nominal": nominal,
                   "measured": fit.samplesPerSecond, "ppm": fit.ppm(nominal: nominal),
                   "cycles": fit.observations, "span_s": fit.spanSeconds,
                   "discontinuities": cycles.filter { $0 != cycles.first }.count])
}

// MARK: capture (permission-gated)

final class TrackWriter {
    let name: String
    let file: AVAudioFile
    let queue: DispatchQueue
    var points: [ClockObservation] = []
    var frames: Int64 = 0
    var lastEnd: Double?
    var gaps = 0
    init(name: String, url: URL, format: AVAudioFormat) throws {
        self.name = name
        queue = DispatchQueue(label: "spike.writer." + name)
        file = try AVAudioFile(forWriting: url, settings: [
            AVFormatIDKey: kAudioFormatMPEG4AAC, AVSampleRateKey: format.sampleRate,
            AVNumberOfChannelsKey: format.channelCount, AVEncoderBitRateKey: 64_000 * Int(format.channelCount),
        ], commonFormat: .pcmFormatFloat32, interleaved: false)
    }
    /// Called off the realtime thread with a private copy of the buffer.
    func append(_ buffer: AVAudioPCMBuffer, hostTime: UInt64, sampleTime: Double) {
        queue.async { [self] in
            let start = hostSeconds(hostTime)
            if let lastEnd, start - lastEnd > 0.05 { gaps += 1; emit("gap", ["track": name, "seconds": start - lastEnd]) }
            lastEnd = start + Double(buffer.frameLength) / buffer.format.sampleRate
            points.append(ClockObservation(hostSeconds: start, sampleTime: sampleTime))
            frames += Int64(buffer.frameLength)
            do { try file.write(from: buffer) } catch { emit("error", ["stage": "write", "track": name, "error": "\(error)"]) }
        }
    }
    func summary() -> [String: Any] {
        queue.sync {
            let fit = ClockRateEstimate.fit(points)
            return ["track": name, "frames": frames, "seconds": Double(frames) / file.processingFormat.sampleRate,
                    "gaps": gaps, "first_host_s": points.first?.hostSeconds ?? 0,
                    "ppm": fit.map { $0.ppm(nominal: file.processingFormat.sampleRate) } ?? 0]
        }
    }
}

func copy(_ list: UnsafePointer<AudioBufferList>, format: AVAudioFormat, frames: UInt32) -> AVAudioPCMBuffer? {
    guard let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frames) else { return nil }
    buffer.frameLength = frames
    let source = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: list))
    let target = UnsafeMutableAudioBufferListPointer(buffer.mutableAudioBufferList)
    for (from, to) in zip(source, target) {
        guard let src = from.mData, let dst = to.mData else { continue }
        memcpy(dst, src, Int(min(from.mDataByteSize, to.mDataByteSize)))
    }
    return buffer
}

func capture(seconds: Double, voiceProcessing: Bool, directory: URL) throws {
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    let center = NSWorkspace.shared.notificationCenter
    var observers: [NSObjectProtocol] = []
    for (name, label) in [(NSWorkspace.willSleepNotification, "sleep"), (NSWorkspace.didWakeNotification, "wake"),
                          (NSWorkspace.didActivateApplicationNotification, "app_activated")] {
        observers.append(center.addObserver(forName: name, object: nil, queue: .main) { note in
            let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
            emit(label, ["bundle": app?.bundleIdentifier ?? "", "host_s": hostSeconds(mach_absolute_time())])
        })
    }
    var deviceAddress = AudioObjectPropertyAddress(mSelector: kAudioHardwarePropertyDefaultInputDevice,
        mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
    AudioObjectAddPropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject), &deviceAddress, .main) { _, _ in
        emit("device_changed", ["input": describe(defaultDevice(kAudioHardwarePropertyDefaultInputDevice))])
    }

    // System audio: global unmuted tap excluding nobody, inside a private aggregate device.
    let tapDescription = CATapDescription(stereoGlobalTapButExcludeProcesses: [])
    tapDescription.uuid = UUID()
    tapDescription.muteBehavior = .unmuted
    tapDescription.isPrivate = true
    tapDescription.name = "Cognis recording spike"
    var tapID = AudioObjectID(kAudioObjectUnknown)
    var status = AudioHardwareCreateProcessTap(tapDescription, &tapID)
    emit("tap_created", ["status": status, "id": tapID])
    guard status == noErr else { return }
    defer { AudioHardwareDestroyProcessTap(tapID) }
    let outputDevice = defaultDevice(kAudioHardwarePropertyDefaultSystemOutputDevice)
    let outputUID = readString(outputDevice, kAudioDevicePropertyDeviceUID) ?? ""
    let aggregate: [String: Any] = [
        kAudioAggregateDeviceNameKey: "Cognis recording spike",
        kAudioAggregateDeviceUIDKey: UUID().uuidString,
        kAudioAggregateDeviceMainSubDeviceKey: outputUID,
        kAudioAggregateDeviceIsPrivateKey: true,
        kAudioAggregateDeviceIsStackedKey: false,
        kAudioAggregateDeviceTapAutoStartKey: true,
        kAudioAggregateDeviceSubDeviceListKey: [[kAudioSubDeviceUIDKey: outputUID]],
        kAudioAggregateDeviceTapListKey: [[kAudioSubTapDriftCompensationKey: true,
                                           kAudioSubTapUIDKey: tapDescription.uuid.uuidString]],
    ]
    var aggregateID = AudioObjectID(kAudioObjectUnknown)
    status = AudioHardwareCreateAggregateDevice(aggregate as CFDictionary, &aggregateID)
    emit("aggregate_created", ["status": status, "id": aggregateID])
    guard status == noErr else { return }
    defer { AudioHardwareDestroyAggregateDevice(aggregateID) }
    var tapFormat = read(tapID, kAudioTapPropertyFormat, AudioStreamBasicDescription()).1
    guard let systemFormat = AVAudioFormat(streamDescription: &tapFormat) else { return emit("error", ["stage": "tap_format"]) }
    emit("tap_format", ["rate": systemFormat.sampleRate, "channels": systemFormat.channelCount])
    let system = try TrackWriter(name: "system", url: directory.appendingPathComponent("system.m4a"), format: systemFormat)
    var peakSystem: Float = 0
    var procID: AudioDeviceIOProcID?
    status = AudioDeviceCreateIOProcIDWithBlock(&procID, aggregateID, nil) { _, inData, inTime, _, _ in
        let frames = UInt32(inData.pointee.mBuffers.mDataByteSize) / UInt32(MemoryLayout<Float>.size)
            / max(1, UInt32(systemFormat.isInterleaved ? systemFormat.channelCount : 1))
        guard frames > 0, let buffer = copy(inData, format: systemFormat, frames: frames) else { return }
        if let channel = buffer.floatChannelData?[0] { for i in 0..<Int(frames) { peakSystem = max(peakSystem, abs(channel[i])) } }
        system.append(buffer, hostTime: inTime.pointee.mHostTime, sampleTime: inTime.pointee.mSampleTime)
    }
    guard status == noErr, let procID else { return emit("error", ["stage": "tap_ioproc", "status": status]) }

    // Microphone: AVAudioEngine input with optional voice processing (echo cancellation).
    let engine = AVAudioEngine()
    let input = engine.inputNode
    if voiceProcessing {
        do {
            try input.setVoiceProcessingEnabled(true)
            input.voiceProcessingOtherAudioDuckingConfiguration = .init(enableAdvancedDucking: false, duckingLevel: .min)
            emit("voice_processing", ["enabled": input.isVoiceProcessingEnabled])
        } catch { emit("voice_processing", ["enabled": false, "error": "\(error)"]) }
    }
    let micFormat = input.outputFormat(forBus: 0)
    emit("mic_format", ["rate": micFormat.sampleRate, "channels": micFormat.channelCount])
    let monoFormat = AVAudioFormat(standardFormatWithSampleRate: micFormat.sampleRate, channels: 1)!
    let mic = try TrackWriter(name: "mic", url: directory.appendingPathComponent("mic.m4a"), format: monoFormat)
    var micSample = 0.0
    input.installTap(onBus: 0, bufferSize: 4096, format: micFormat) { buffer, when in
        // Voice processing can expose several channels; channel 0 is the processed voice.
        guard let mono = AVAudioPCMBuffer(pcmFormat: monoFormat, frameCapacity: buffer.frameLength),
              let src = buffer.floatChannelData?[0], let dst = mono.floatChannelData?[0] else { return }
        mono.frameLength = buffer.frameLength
        memcpy(dst, src, Int(buffer.frameLength) * MemoryLayout<Float>.size)
        mic.append(mono, hostTime: when.hostTime, sampleTime: micSample)
        micSample += Double(buffer.frameLength)
    }
    try engine.start()
    status = AudioDeviceStart(aggregateID, procID)
    emit("started", ["tap_status": status, "host_s": hostSeconds(mach_absolute_time())])
    RunLoop.main.run(until: Date().addingTimeInterval(seconds))
    AudioDeviceStop(aggregateID, procID)
    AudioDeviceDestroyIOProcID(aggregateID, procID)
    engine.stop()
    input.removeTap(onBus: 0)
    observers.forEach(center.removeObserver)
    let summaries = [system.summary(), mic.summary()]
    summaries.forEach { emit("track", $0) }
    let offset = (summaries[0]["first_host_s"] as? Double ?? 0) - (summaries[1]["first_host_s"] as? Double ?? 0)
    emit("summary", ["system_peak": peakSystem, "start_offset_s": offset, "out": directory.path,
                     "note": "system_peak 0 with audio playing means the tap delivered silence (permission missing)"])
}

let args = Array(CommandLine.arguments.dropFirst())
let seconds = args.dropFirst().first.flatMap(Double.init) ?? 10
switch args.first ?? "probe" {
case "probe": probe()
case "clock": clock(seconds: seconds)
case "capture":
    let out = args.firstIndex(of: "--out").map { URL(fileURLWithPath: args[$0 + 1]) }
        ?? FileManager.default.temporaryDirectory.appendingPathComponent("cognis-recording-spike")
    do { try capture(seconds: seconds, voiceProcessing: !args.contains("--no-vp"), directory: out) }
    catch { emit("error", ["stage": "capture", "error": "\(error)"]) }
default: emit("error", ["usage": "probe | clock [seconds] | capture [seconds] [--no-vp] [--out DIR]"])
}

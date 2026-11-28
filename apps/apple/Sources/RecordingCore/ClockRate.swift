import Foundation

/// One observation of a device clock: its sample position at a host time (seconds).
public struct ClockObservation: Equatable, Sendable {
    public var hostSeconds: Double
    public var sampleTime: Double
    public init(hostSeconds: Double, sampleTime: Double) {
        self.hostSeconds = hostSeconds
        self.sampleTime = sampleTime
    }
}

/// Least-squares estimate of a device's actual sample rate against the host clock.
public struct ClockRateEstimate: Equatable, Sendable {
    public var samplesPerSecond: Double
    public var observations: Int
    public var spanSeconds: Double

    /// Deviation from the nominal rate in parts per million (positive = device runs fast).
    public func ppm(nominal: Double) -> Double { (samplesPerSecond / nominal - 1) * 1_000_000 }

    /// Fit `sampleTime = a + rate * hostSeconds`; nil with fewer than two distinct host times.
    public static func fit(_ points: [ClockObservation]) -> ClockRateEstimate? {
        guard points.count >= 2 else { return nil }
        let n = Double(points.count)
        let meanX = points.reduce(0) { $0 + $1.hostSeconds } / n
        let meanY = points.reduce(0) { $0 + $1.sampleTime } / n
        var sxx = 0.0, sxy = 0.0
        for point in points {
            let dx = point.hostSeconds - meanX
            sxx += dx * dx
            sxy += dx * (point.sampleTime - meanY)
        }
        guard sxx > 0 else { return nil }
        let span = (points.map(\.hostSeconds).max() ?? 0) - (points.map(\.hostSeconds).min() ?? 0)
        return ClockRateEstimate(samplesPerSecond: sxy / sxx, observations: points.count, spanSeconds: span)
    }
}

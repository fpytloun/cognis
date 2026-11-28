import XCTest
@testable import RecordingCore

final class ClockRateTests: XCTestCase {
    func testFitRecoversADeviceRunning50ppmFast() throws {
        // 48 kHz nominal, device actually at 48 002.4 Hz, 512-frame cycles with host jitter.
        let actual = 48_000 * 1.00005
        let points = (0..<2_000).map { cycle -> ClockObservation in
            let sample = Double(cycle * 512)
            let jitter = cycle.isMultiple(of: 2) ? 0.00002 : -0.00002
            return ClockObservation(hostSeconds: 100 + sample / actual + jitter, sampleTime: sample)
        }
        let fit = try XCTUnwrap(ClockRateEstimate.fit(points))
        XCTAssertEqual(fit.ppm(nominal: 48_000), 50, accuracy: 0.5)
        XCTAssertEqual(fit.spanSeconds, 1_023_488 / actual, accuracy: 0.001)
    }

    func testFitNeedsTwoDistinctHostTimes() {
        XCTAssertNil(ClockRateEstimate.fit([ClockObservation(hostSeconds: 1, sampleTime: 0)]))
        XCTAssertNil(ClockRateEstimate.fit([ClockObservation(hostSeconds: 1, sampleTime: 0),
                                            ClockObservation(hostSeconds: 1, sampleTime: 512)]))
    }
}

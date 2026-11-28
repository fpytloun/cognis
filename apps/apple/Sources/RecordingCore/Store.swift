import CryptoKit
import Foundation

/// Recordings on disk: `<root>/<scope key>/<recording id>/manifest.json`, `chunks/`, `export.m4a`.
public final class RecordingStore: @unchecked Sendable {
    public static let retention: TimeInterval = 7 * 24 * 60 * 60

    public let root: URL
    private let lock = NSLock()
    private let files = FileManager.default

    public init(root: URL) { self.root = root }

    public static func scopeKey(_ scope: RecordingScope) -> String {
        let digest = SHA256.hash(data: Data((scope.serverOrigin + "\n" + scope.account).utf8))
        return digest.prefix(8).map { String(format: "%02x", $0) }.joined()
    }

    public func directory(_ manifest: RecordingManifest) -> URL {
        root.appendingPathComponent(Self.scopeKey(manifest.scope), isDirectory: true)
            .appendingPathComponent(manifest.id, isDirectory: true)
    }

    public func chunksDirectory(_ manifest: RecordingManifest) -> URL {
        directory(manifest).appendingPathComponent("chunks", isDirectory: true)
    }

    public func file(_ manifest: RecordingManifest, _ name: String) -> URL {
        directory(manifest).appendingPathComponent(name)
    }

    public func save(_ manifest: RecordingManifest) throws {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .prettyPrinted]
        encoder.dateEncodingStrategy = .iso8601
        let data = try encoder.encode(manifest)
        lock.lock(); defer { lock.unlock() }
        try files.createDirectory(at: chunksDirectory(manifest), withIntermediateDirectories: true)
        try data.write(to: file(manifest, "manifest.json"), options: .atomic)
    }

    public struct LoadResult: Sendable {
        public var manifests: [RecordingManifest]
        /// Manifests that could not be read; they are left on disk untouched.
        public var unreadable: [URL]
    }

    public func loadAll() -> LoadResult {
        lock.lock(); defer { lock.unlock() }
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        var result = LoadResult(manifests: [], unreadable: [])
        let scopes = (try? files.contentsOfDirectory(at: root, includingPropertiesForKeys: nil)) ?? []
        for scope in scopes {
            for directory in (try? files.contentsOfDirectory(at: scope, includingPropertiesForKeys: nil)) ?? [] {
                let url = directory.appendingPathComponent("manifest.json")
                guard files.fileExists(atPath: url.path) else { continue }
                if let data = try? Data(contentsOf: url),
                   let manifest = try? decoder.decode(RecordingManifest.self, from: data),
                   manifest.version == RecordingManifest.currentVersion {
                    result.manifests.append(manifest)
                } else {
                    result.unreadable.append(url)
                }
            }
        }
        result.manifests.sort { $0.startedAt > $1.startedAt }
        return result
    }

    /// After a crash or forced quit: a recording that was capturing becomes interrupted,
    /// keeps every finalized chunk and loses the chunk that was still being written.
    public func recover() throws -> [RecordingManifest] {
        var recovered: [RecordingManifest] = []
        for var manifest in loadAll().manifests where manifest.state.isCapturing {
            guard !manifest.chunks.isEmpty else {
                try delete(manifest) // died before its first chunk was finalized
                continue
            }
            manifest.state = .interrupted
            let kept = Set(manifest.chunks.map(\.file))
            let chunks = chunksDirectory(manifest)
            for name in (try? files.contentsOfDirectory(atPath: chunks.path)) ?? [] where !kept.contains(name) {
                try files.removeItem(at: chunks.appendingPathComponent(name))
            }
            manifest.durationMs = Self.durationMs(manifest.chunks)
            manifest.endedAt = manifest.startedAt.addingTimeInterval(Double(manifest.durationMs) / 1000)
            try save(manifest)
            recovered.append(manifest)
        }
        return recovered
    }

    public func delete(_ manifest: RecordingManifest) throws {
        lock.lock(); defer { lock.unlock() }
        let url = directory(manifest)
        if files.fileExists(atPath: url.path) { try files.removeItem(at: url) }
    }

    /// Removes uploaded recordings whose upload was confirmed more than `retention` ago.
    @discardableResult
    public func purgeExpired(now: Date, retention: TimeInterval = RecordingStore.retention) throws -> [String] {
        var removed: [String] = []
        for manifest in loadAll().manifests where manifest.state == .uploaded {
            guard let confirmed = manifest.upload?.confirmedAt, now.timeIntervalSince(confirmed) >= retention else { continue }
            try delete(manifest)
            removed.append(manifest.id)
        }
        return removed
    }

    /// Length of the longest track, from its finalized chunks.
    public static func durationMs(_ chunks: [RecordingChunk]) -> Int {
        let ends = chunks.map { Double($0.startFrame + $0.frames) / $0.sampleRate }
        return Int(((ends.max() ?? 0) * 1000).rounded())
    }
}

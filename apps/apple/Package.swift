// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "CognisCompanion",
    platforms: [.macOS(.v15)],
    products: [.executable(name: "CognisCompanion", targets: ["CognisCompanion"])],
    dependencies: [.package(url: "https://github.com/sparkle-project/Sparkle", exact: "2.9.3")],
    targets: [
        .target(name: "CompanionContract"),
        // Platform-neutral recording logic: timeline, manifest, recovery, upload queue.
        .target(name: "RecordingCore"),
        .executableTarget(name: "CognisCompanion", dependencies: [
            "CompanionContract", "RecordingCore", .product(name: "Sparkle", package: "Sparkle")
        ], linkerSettings: [.unsafeFlags(["-Xlinker", "-rpath", "-Xlinker", "@executable_path/../Frameworks"])]),
        // Phase 0 capture probe; never packaged into the app bundle.
        .executableTarget(name: "RecordingSpike", dependencies: ["RecordingCore"]),
        .testTarget(name: "CompanionContractTests", dependencies: ["CompanionContract"]),
        .testTarget(name: "RecordingCoreTests", dependencies: ["RecordingCore"]),
        .testTarget(name: "CompanionWebKitTests", dependencies: ["CognisCompanion", "CompanionContract", "RecordingCore"])
    ]
)

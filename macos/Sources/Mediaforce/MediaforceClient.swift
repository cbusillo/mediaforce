import AppKit
import Foundation

struct CleanupFolder: Decodable, Sendable {
    let fileCount: Int
    var waitingReason: String?
    let totalSizeBytes: Int64
    // The latest deletion since Mediaforce started, as the server is doing it; nil when there has been none.
    var deletion: BackupDeletion?
}

struct BackupDeletion: Decodable, Sendable, Equatable {
    enum State: String, Decodable, Sendable {
        case running, finished, failed
    }

    struct SkippedFile: Decodable, Sendable, Equatable {
        let file: String
        let reason: String
    }

    let state: State
    let totalCount: Int?
    let deletedCount: Int
    let freedBytes: Int64
    let keptCount: Int
    let skippedFiles: [SkippedFile]?
    let failedFile: String?
    let failureReason: String?
}

struct CleanupResult: Decodable, Sendable {
    let ok: Bool
    var message: String?
}

struct LibraryReadInProgress: Error {}

struct SummaryRevision: Decodable, Equatable, Sendable {
    let instance: String
    let revision: Int
}

private struct SummaryChange: Decodable {
    let instance: String
    let topic: String
    let revision: Int
    let revisions: [String: Int]?
}

struct AppSummary: Decodable, Sendable {
    let instance: String
    let revision: Int
    let facts: MainWindowFacts

    var version: SummaryRevision { SummaryRevision(instance: instance, revision: revision) }
}

struct MediaforceClient: Sendable {
    static let factsTimeout: TimeInterval = 30
    static let samplePreparationTimeout: TimeInterval = 300
    static let computerActionTimeout: TimeInterval = 600
    // Deleting answers when the last backup is gone; the page follows the deletion's progress meanwhile.
    static let deleteBackupsTimeout: TimeInterval = 3600

    let baseURL: URL
    var session: URLSession = .shared
    var renderLoads: RenderLoads?

    func facts() async throws -> MainWindowFacts {
        var request = URLRequest(url: baseURL.appending(path: "api/app/main-window"))
        request.timeoutInterval = Self.factsTimeout
        return try await decode(MainWindowFacts.self, from: request)
    }

    func summary(reconcile: Bool) async throws -> AppSummary {
        let url = baseURL.appending(path: "api/app/summary")
        var request = URLRequest(url: reconcile ? url.appending(queryItems: [URLQueryItem(name: "reconcile", value: "true")]) : url)
        request.timeoutInterval = Self.factsTimeout
        return try await decode(AppSummary.self, from: request)
    }

    @MainActor
    func summaryChanges(receive: (SummaryRevision?) -> Void) async throws {
        var request = URLRequest(url: baseURL.appending(path: "api/app/changes"))
        request.timeoutInterval = Self.factsTimeout
        request.setValue("text/event-stream", forHTTPHeaderField: "Accept")
        let (bytes, response) = try await session.bytes(for: request)
        try Self.requireSuccess(response)
        guard response.mimeType == "text/event-stream" else { throw URLError(.cannotParseResponse) }
        var connected = false
        for try await line in bytes.lines {
            try Task.checkCancellation()
            if line.hasPrefix("data: ") {
                let event = try JSONDecoder.mediaforce.decode(SummaryChange.self, from: Data(line.dropFirst(6).utf8))
                if !connected {
                    guard let revision = event.revisions?["summary"] else { throw URLError(.cannotParseResponse) }
                    connected = true
                    receive(SummaryRevision(instance: event.instance, revision: revision))
                } else if event.topic == "summary" {
                    receive(SummaryRevision(instance: event.instance, revision: event.revision))
                }
            } else if line.hasPrefix(":") {
                receive(nil)
            }
        }
    }

    func activity() async throws -> ActivityFacts {
        var request = URLRequest(url: baseURL.appending(path: "api/app/activity"))
        request.timeoutInterval = Self.factsTimeout
        return try await decode(ActivityFacts.self, from: request)
    }

    func tvShows() async throws -> TVShowsFacts {
        var request = URLRequest(url: baseURL.appending(path: "api/app/tv-shows"))
        request.timeoutInterval = Self.factsTimeout
        return try await decode(TVShowsFacts.self, from: request)
    }

    func movies() async throws -> MoviesFacts {
        var request = URLRequest(url: baseURL.appending(path: "api/app/movies"))
        request.timeoutInterval = Self.factsTimeout
        return try await decode(MoviesFacts.self, from: request)
    }

    func otherMedia() async throws -> OtherMediaFacts {
        var request = URLRequest(url: baseURL.appending(path: "api/app/other"))
        request.timeoutInterval = Self.factsTimeout
        return try await decode(OtherMediaFacts.self, from: request)
    }

    func poster(titlePrefix: String) async -> NSImage? {
        guard !Task.isCancelled else { return nil }
        let url = baseURL.appending(path: "api/app/posters").appending(path: titlePrefix)
        await renderLoads?.begin(url.path)
        let result = try? await session.data(from: url)
        await renderLoads?.finish(url.path)
        guard let (data, response) = result,
              (response as? HTTPURLResponse)?.statusCode == 200 else {
            return nil
        }
        return NSImage(data: data)
    }

    func sample(_ prefix: String) async throws -> SampleFacts {
        var request = URLRequest(url: samplePath(prefix))
        request.timeoutInterval = Self.factsTimeout
        return try await decode(SampleFacts.self, from: request)
    }

    func approveSample(_ prefix: String, confirm: [String], draftHash: String, scope: String = "season") async throws -> SampleActionResult {
        try await sampleAction(prefix, "approve", body: ["confirm": confirm, "reviewed_draft_hash": draftHash, "approval_scope": scope])
    }

    /// Makes the sample at the chosen size, balance and, for a 4K season, height; nil leaves each as the season has it.
    func makeSample(_ prefix: String, size: String?, balance: String?, keepFullHeight: Bool? = nil) async throws -> SampleActionResult {
        try await sampleAction(prefix, "make", body: [
            "size": size ?? NSNull(), "balance": balance ?? NSNull(), "keep_full_height": keepFullHeight ?? NSNull(),
        ], timeout: Self.samplePreparationTimeout)
    }

    func compressSeason(_ prefix: String) async throws -> SampleActionResult {
        try await sampleAction(prefix, "compress", body: [:])
    }

    func reviewMedia(_ path: String) -> URL {
        baseURL.appending(path: path)
    }

    /// Runs one of a computer's fixes. Setting a computer up or starting it can take minutes, so these wait longer.
    func computerAction(_ action: ComputerAction, _ hostKey: String, password: String? = nil) async throws -> HostActionResult {
        let path = switch action {
        case .checkAgain: "api/hosts/retry-connection"
        case .start: "api/hosts/start"
        case .setUp: "api/hosts/prepare"
        case .trustAgain: "api/hosts/reset-trust"
        }
        var body = ["host_key": hostKey]
        if let password { body["remote_password"] = password }
        let data = try await post(path, body: JSONEncoder().encode(body), timeout: Self.computerActionTimeout)
        return try JSONDecoder.mediaforce.decode(HostActionResult.self, from: data)
    }

    func pause() async throws {
        _ = try await post("api/encode-queue/pause")
    }

    func resume() async throws {
        _ = try await post("api/encode-queue/resume")
    }

    func completed() async throws -> SpaceSavedFacts.Completed {
        var request = URLRequest(url: baseURL.appending(path: "api/completed"))
        request.timeoutInterval = Self.factsTimeout
        return try await decode(SpaceSavedFacts.Completed.self, from: request)
    }

    func cleanupFolder() async throws -> CleanupFolder {
        var request = URLRequest(url: baseURL.appending(path: "api/archive-cleanup"))
        request.timeoutInterval = Self.factsTimeout
        return try await decode(CleanupFolder.self, from: request)
    }

    func deleteCleanupFolder() async throws -> CleanupResult {
        let data = try await post("api/archive-cleanup/clear", body: Data("{}".utf8), timeout: Self.deleteBackupsTimeout)
        return try JSONDecoder.mediaforce.decode(CleanupResult.self, from: data)
    }

    func librarySettings() async throws -> LibrarySettingsFacts {
        var request = URLRequest(url: baseURL.appending(path: "api/app/settings/library"))
        request.timeoutInterval = Self.factsTimeout
        return try await decode(LibrarySettingsFacts.self, from: request)
    }

    func saveLibrarySettings(_ save: LibrarySettingsSave) async throws -> LibrarySettingsSaveResult {
        try await saveSettings("api/app/settings/library", save, as: LibrarySettingsSaveResult.self)
    }

    func computerSettings() async throws -> ComputerSettingsFacts {
        var request = URLRequest(url: baseURL.appending(path: "api/app/settings/computers"))
        request.timeoutInterval = Self.factsTimeout
        return try await decode(ComputerSettingsFacts.self, from: request)
    }

    func saveComputerSettings(_ save: ComputerSettingsSave) async throws -> ComputerSettingsSaveResult {
        try await saveSettings("api/app/settings/computers", save, as: ComputerSettingsSaveResult.self)
    }

    func metadataSettings() async throws -> MetadataSettingsFacts {
        var request = URLRequest(url: baseURL.appending(path: "api/app/settings/metadata"))
        request.timeoutInterval = Self.factsTimeout
        return try await decode(MetadataSettingsFacts.self, from: request)
    }

    func saveMetadataSettings(_ save: MetadataSettingsSave) async throws -> MetadataSettingsSaveResult {
        try await saveSettings("api/app/settings/metadata", save, as: MetadataSettingsSaveResult.self)
    }

    func metadataConnections() async throws -> MetadataConnections {
        var request = URLRequest(url: baseURL.appending(path: "api/app/settings/metadata/connections"))
        request.timeoutInterval = Self.factsTimeout
        return try await decode(MetadataConnections.self, from: request)
    }

    func saveServiceKey(_ save: ServiceKeySave) async throws -> MetadataSettingsSaveResult {
        try await saveSettings("api/app/settings/metadata/key", save, as: MetadataSettingsSaveResult.self)
    }

    func compressionSettings() async throws -> CompressionSettingsFacts {
        var request = URLRequest(url: baseURL.appending(path: "api/app/settings/compression"))
        request.timeoutInterval = Self.factsTimeout
        return try await decode(CompressionSettingsFacts.self, from: request)
    }

    func saveCompressionSettings(_ save: CompressionSettingsSave) async throws -> CompressionSettingsSaveResult {
        try await saveSettings("api/app/settings/compression", save, as: CompressionSettingsSaveResult.self)
    }

    func decideGenreSound(_ enabled: Bool) async throws -> Bool {
        let body = try JSONSerialization.data(withJSONObject: ["enabled": enabled])
        let data = try await post("api/app/sound/reality-and-talk", body: body)
        return try JSONDecoder.mediaforce.decode(ItemActionResult.self, from: data).ok
    }

    func libraryTypePreview(key: String, type: String) async throws -> LibraryTypePreview {
        let body = try JSONSerialization.data(withJSONObject: ["key": key, "library_type": type])
        let data = try await post("api/settings/library-type-preview", body: body)
        return try JSONDecoder.mediaforce.decode(LibraryTypePreviewResult.self, from: data).preview
    }

    /// A Settings section save answers 400 with a refusal code the app words, so both 200 and 400 decode.
    private func saveSettings<Body: Encodable, Result: Decodable>(
        _ path: String, _ save: Body, as type: Result.Type
    ) async throws -> Result {
        var request = URLRequest(url: baseURL.appending(path: path))
        request.httpMethod = "POST"
        request.httpBody = try JSONEncoder.mediaforce.encode(save)
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let (data, response) = try await session.data(for: request)
        guard [200, 400].contains((response as? HTTPURLResponse)?.statusCode) else {
            throw URLError(.badServerResponse)
        }
        return try JSONDecoder.mediaforce.decode(type, from: data)
    }

    private func samplePath(_ prefix: String) -> URL {
        baseURL.appending(path: "api/app/samples").appending(path: prefix)
    }

    private func sampleAction(_ prefix: String, _ action: String, body: [String: Any], timeout: TimeInterval? = nil) async throws -> SampleActionResult {
        var request = URLRequest(url: samplePath(prefix).appending(path: action))
        if let timeout { request.timeoutInterval = timeout }
        request.httpMethod = "POST"
        request.httpBody = try JSONSerialization.data(withJSONObject: body)
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let (data, response) = try await session.data(for: request)
        guard [200, 409].contains((response as? HTTPURLResponse)?.statusCode) else {
            throw URLError(.badServerResponse)
        }
        return try JSONDecoder.mediaforce.decode(SampleActionResult.self, from: data)
    }

    private func post(_ path: String, body: Data? = nil, timeout: TimeInterval? = nil) async throws -> Data {
        var request = URLRequest(url: baseURL.appending(path: path))
        request.httpMethod = "POST"
        if let timeout { request.timeoutInterval = timeout }
        if let body {
            request.httpBody = body
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        let (data, response) = try await session.data(for: request)
        try Self.requireSuccess(response)
        return data
    }

    func decode<Value: Decodable>(_ type: Value.Type, from request: URLRequest) async throws -> Value {
        try Task.checkCancellation()
        let path = request.url?.path ?? ""
        await renderLoads?.begin(path)
        do {
            let (data, response) = try await session.data(for: request)
            if (type == MainWindowFacts.self || type == AppSummary.self), (response as? HTTPURLResponse)?.statusCode == 503 {
                throw LibraryReadInProgress()
            }
            try Self.requireSuccess(response)
            let value = try JSONDecoder.mediaforce.decode(type, from: data)
            await renderLoads?.finish(path)
            return value
        } catch {
            await renderLoads?.finish(path, failure: String(describing: error))
            throw error
        }
    }

    private static func requireSuccess(_ response: URLResponse) throws {
        guard let status = (response as? HTTPURLResponse)?.statusCode, (200..<300).contains(status) else {
            throw URLError(.badServerResponse)
        }
    }
}

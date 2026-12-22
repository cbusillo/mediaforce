import AppKit
import os
import XCTest
@testable import Mediaforce

@MainActor
final class RenderTests: XCTestCase {
    func testOriginalReviewAndItsWaitingNoticeRender() async throws {
        let retained = ProcessInfo.processInfo.environment["MEDIAFORCE_ORIGINAL_RENDER_OUTPUT"]
        let directory = retained ?? FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString).path
        defer { if retained == nil { try? FileManager.default.removeItem(atPath: directory) } }
        let options = try RenderOptions(arguments: [directory, "--server", "http://mediaforce.invalid", "--page", "needs-you", "--page", "originals"])
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [OriginalReviewRenderServer.self]
        let session = URLSession(configuration: configuration)
        defer { session.invalidateAndCancel() }
        let rendered = try await RenderCommand.run(options, session: session)
        XCTAssertFalse(try XCTUnwrap(rendered["originals"]).isEmpty)
        XCTAssertFalse(try XCTUnwrap(rendered["needs-you"]).isEmpty)
    }

    func testAFinishedMovieNotificationOpensItsFile() throws {
        let facts = try JSONDecoder.mediaforce.decode(MainWindowFacts.self, from: Data(RenderFixtureServer.busierDay.utf8))
        let movie = try XCTUnwrap(facts.finishedLately.first { $0.mediaType == "movie" })
        let notices = Attention.review(facts, remembered: AttentionMemory()).notices
        XCTAssertTrue(notices.contains { $0.opens == .item(movie.prefix) })
    }

    func testMainPagesRenderWithFixtureDataInBothAppearances() async throws {
        let retained = ProcessInfo.processInfo.environment["MEDIAFORCE_RENDER_OUTPUT"]
        let directory = retained ?? FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString).path
        defer { if retained == nil { try? FileManager.default.removeItem(atPath: directory) } }
        let options = try RenderOptions(arguments: [directory, "--server", "http://mediaforce.invalid"])
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [RenderFixtureServer.self]
        let session = URLSession(configuration: configuration)
        defer { session.invalidateAndCancel() }
        let rendered = try await RenderCommand.run(options, session: session)
        let files = try FileManager.default.contentsOfDirectory(at: options.output, includingPropertiesForKeys: nil)
            .filter { $0.pathExtension == "png" }
        XCTAssertEqual(Set(files.map(\.lastPathComponent)), Set(rendered.values.flatMap { $0 }.map(\.lastPathComponent)))
        XCTAssertTrue(Set(RenderCommand.mainPages).isSubset(of: Set(rendered.keys)))
        for file in files {
            let bitmap = try XCTUnwrap(NSBitmapImageRep(data: Data(contentsOf: file)), file.path)
            if !file.lastPathComponent.contains("settings_") {
                XCTAssertGreaterThanOrEqual(bitmap.pixelsWide, Int(options.size.width))
            }
            XCTAssertGreaterThanOrEqual(bitmap.pixelsHigh, Int(options.size.height))
            var colors: Set<String> = []
            for y in stride(from: 0, to: bitmap.pixelsHigh, by: 7) {
                for x in stride(from: 0, to: bitmap.pixelsWide, by: 7) {
                    colors.insert(try XCTUnwrap(bitmap.colorAt(x: x, y: y)).description)
                }
            }
            XCTAssertGreaterThan(colors.count, 20, "Blank page: \(file.lastPathComponent)")
            if file.lastPathComponent.hasSuffix("light.png") {
                let dark = file.deletingLastPathComponent().appendingPathComponent(file.lastPathComponent.replacingOccurrences(of: "light.png", with: "dark.png"))
                let darkBitmap = try XCTUnwrap(NSBitmapImageRep(data: Data(contentsOf: dark)))
                XCTAssertGreaterThan(try backgroundBrightness(bitmap), try backgroundBrightness(darkBitmap))
            }
        }
        try await keepNothingWaitingPage(in: directory)
    }

    // Copied beside the main pages after they are checked, because a render needs its own empty directory.
    private func keepNothingWaitingPage(in directory: String) async throws {
        let scratch = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: scratch) }
        let options = try RenderOptions(arguments: [scratch.path, "--server", "http://mediaforce.invalid", "--page", "needs-you"])
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [NothingWaitingRenderServer.self]
        let session = URLSession(configuration: configuration)
        defer { session.invalidateAndCancel() }
        let pages = try await RenderCommand.run(options, session: session)
        let rendered = try XCTUnwrap(pages["needs-you"])
        XCTAssertEqual(rendered.count, 2)
        for file in rendered {
            let name = "nothing-waiting-" + file.lastPathComponent
            try FileManager.default.copyItem(at: file, to: URL(fileURLWithPath: directory).appendingPathComponent(name))
        }
    }

    func testActivityRendersTheLiveRunningFacts() async throws {
        let retained = ProcessInfo.processInfo.environment["MEDIAFORCE_ACTIVITY_RENDER_OUTPUT"]
        let directory = retained ?? FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString).path
        defer { if retained == nil { try? FileManager.default.removeItem(atPath: directory) } }
        let options = try RenderOptions(arguments: [directory, "--server", "http://mediaforce.invalid", "--page", "activity"])
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [ActivityRenderServer.self]
        let session = URLSession(configuration: configuration)
        defer { session.invalidateAndCancel() }
        let rendered = try await RenderCommand.run(options, session: session)
        XCTAssertEqual(rendered["activity"]?.count, 2)
    }

    func testTheMenuShowsThePosterOfWhatItIsCompressing() async throws {
        let retained = ProcessInfo.processInfo.environment["MEDIAFORCE_MENU_RENDER_OUTPUT"]
        let directory = retained ?? FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString).path
        defer { if retained == nil { try? FileManager.default.removeItem(atPath: directory) } }
        let options = try RenderOptions(arguments: [directory, "--server", "http://mediaforce.invalid", "--page", "menu"])
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [CompressingRenderServer.self]
        let session = URLSession(configuration: configuration)
        defer { session.invalidateAndCancel() }
        CompressingRenderServer.requested.withLock { $0 = [] }
        let rendered = try await RenderCommand.run(options, session: session)
        XCTAssertFalse(try XCTUnwrap(rendered["menu"]).isEmpty)
        XCTAssertTrue(CompressingRenderServer.requested.withLock { $0.contains("/api/app/posters/\(CompressingRenderServer.show)") })
        XCTAssertFalse(CompressingRenderServer.requested.withLock { $0.contains("/api/app/facts/savings") })
    }

    func testBlockedFilesAndKeptOriginalsRenderOnNativePages() async throws {
        let retained = ProcessInfo.processInfo.environment["MEDIAFORCE_BLOCKED_RENDER_OUTPUT"]
        let directory = retained ?? FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString).path
        defer { if retained == nil { try? FileManager.default.removeItem(atPath: directory) } }
        let pages = ["sample:tv/Lucifer/Season 2", "item:tv/Lucifer/Season 2"]
        let options = try RenderOptions(arguments: [directory, "--server", "http://mediaforce.invalid"] + pages.flatMap { ["--page", $0] })
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [BlockedFilesRenderServer.self]
        let session = URLSession(configuration: configuration)
        defer { session.invalidateAndCancel() }
        let rendered = try await RenderCommand.run(options, session: session)
        for page in pages { XCTAssertFalse(try XCTUnwrap(rendered[page]).isEmpty) }
    }

    private func backgroundBrightness(_ bitmap: NSBitmapImageRep) throws -> CGFloat {
        let color = try XCTUnwrap(bitmap.colorAt(x: bitmap.pixelsWide - 8, y: bitmap.pixelsHigh / 2)?.usingColorSpace(.sRGB))
        return color.redComponent + color.greenComponent + color.blueComponent
    }

    func testOptionalMissingFactsStillRenderTheirPages() async throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: directory) }
        let pages = ["item:tv/Lucifer/Season 2", "item:tv/Lucifer", "settings:computers"]
        let options = try RenderOptions(arguments: [directory.path, "--server", "http://mediaforce.invalid"] + pages.flatMap { ["--page", $0] })
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [MissingOptionalRenderServer.self]
        let session = URLSession(configuration: configuration)
        defer { session.invalidateAndCancel() }
        let rendered = try await RenderCommand.run(options, session: session)
        for page in pages { XCTAssertFalse(try XCTUnwrap(rendered[page]).isEmpty) }
    }

    func testExistingOutputIsPreservedInsteadOfMixedWithNewCaptures() async throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let old = directory.appendingPathComponent("old-light.png")
        let previous = Data("previous capture".utf8)
        try previous.write(to: old)
        do {
            try await RenderCommand.run(RenderOptions(arguments: [directory.path]))
            XCTFail("Existing evidence was mixed with a new run")
        } catch is RenderFailure {}
        XCTAssertEqual(try Data(contentsOf: old), previous)
    }

    func testInvalidRenderArgumentsFailBeforeLoading() {
        for arguments in [[], ["output", "--page"], ["output", "--width", "nan"], ["output", "--server", "file:///tmp"]] {
            XCTAssertThrowsError(try RenderOptions(arguments: arguments))
        }
    }

    func testAnUnreadablePageCannotBeReportedAsRendered() async throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: directory) }
        let options = try RenderOptions(arguments: [directory.path, "--server", "http://mediaforce.invalid", "--page", "activity"])
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [BrokenRenderServer.self]
        let session = URLSession(configuration: configuration)
        defer { session.invalidateAndCancel() }
        do {
            try await RenderCommand.run(options, session: session)
            XCTFail("Unreadable page succeeded")
        } catch is RenderFailure {}
        XCTAssertFalse(FileManager.default.fileExists(atPath: directory.appendingPathComponent("1-activity-light.png").path))
    }
}

class RenderFixtureServer: URLProtocol, @unchecked Sendable {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        guard request.httpMethod == "GET" else {
            client?.urlProtocol(self, didFailWithError: RenderFailure("Rendering attempted a write"))
            return
        }
        let path = request.url!.path
        let body = path.hasPrefix("/api/app/posters/")
            ? StandInPoster.png(String(path.dropFirst("/api/app/posters/".count)))
            : payload(path).map {
                let value = path.hasPrefix("/api/app/facts/sample/") || path.hasPrefix("/api/app/facts/item/") ? Self.topic($0) : $0
                return Self.librarySized(path, Data(value.utf8))
            }
        let response = HTTPURLResponse(url: request.url!, statusCode: body == nil ? 404 : 200,
                                       httpVersion: nil, headerFields: nil)!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: body ?? Data())
        client?.urlProtocolDidFinishLoading(self)
    }

    private static func librarySized(_ path: String, _ body: Data) -> Data {
        let catalog: [String: (String, Int, String, String)] = [
            "/api/app/facts/library-tv": ("shows", 240, "show_prefix", "show"),
            "/api/app/facts/library-movies": ("items", 1400, "prefix", "title"),
            "/api/app/facts/library-other": ("items", 120, "prefix", "title"),
        ]
        guard let (key, count, prefixKey, nameKey) = catalog[path],
              var reply = try? JSONSerialization.jsonObject(with: body) as? [String: Any],
              var payload = reply["facts"] as? [String: Any],
              let rows = payload[key] as? [[String: Any]], let template = rows.first else { return body }
        payload[key] = rows + (1...count).map { index in
            let prefix = "fixture/Title \(index)"
            var row = template
            row[prefixKey] = prefix
            row[nameKey] = "Title \(index)"
            row["bytes"] = 100_000 + index
            if let seasons = row["seasons"] as? [[String: Any]] {
                row["seasons"] = (1...5).map { season in
                    seasons[0].merging(["prefix": "\(prefix)/Season \(season)", "season": season]) { _, value in value }
                }
            }
            return row
        }
        reply["facts"] = payload
        return (try? JSONSerialization.data(withJSONObject: reply)) ?? body
    }

    func payload(_ path: String) -> String? {
        switch path {
        case "/api/app/facts/library":
            var facts = try! JSONSerialization.jsonObject(with: Data(Self.busierDay.utf8)) as! [String: Any]
            facts["approved_not_started"] = (facts["samples"] as? [String: Any])?["approved_not_started"]
            facts = facts.filter { ["library", "approved_not_started", "biggest_not_started", "events"].contains($0.key) }
            return Self.topic(String(decoding: try! JSONSerialization.data(withJSONObject: facts), as: UTF8.self))
        case "/api/app/facts/kinds", "/api/app/facts/library-tv", "/api/app/facts/library-movies", "/api/app/facts/library-other":
            return payload(String(path.split(separator: "/").last!)).map { Self.topic($0) }
        case "/api/app/summary":
            return payload("summary").map { #"{"instance":"render","revision":1,"facts":\#($0)}"# }
        case "summary": return Self.busierDay
        case "/api/app/facts/savings": return Self.topic(Self.busierDay)
        case "/api/app/facts/cleanup": return Self.topic(#"{"file_count":12,"total_size_bytes":53000000000,"folders":[]}"#)
        case "/api/app/facts/backup-deletion": return Self.topic(#"{"deletion":null}"#)
        case "kinds": return """
            {"kinds": [{"kind": "cartoon", "one_time": true, "seasons": 1, "waiting_bytes": 1000,
                        "shows": [], "settings": [], "season_approved_shows": ["movies/Orbit (2026)"], "approval": null, "sample_season": null},
                       {"kind": "live_action", "one_time": false, "seasons": 41, "waiting_bytes": 684000000000,
                        "shows": [{"prefix": "tv/Futurama", "seasons": 7, "waiting_bytes": 90000000000, "sample_season": "tv/Futurama/Season 5"},
                                  {"prefix": "tv/Lucifer", "seasons": 6, "waiting_bytes": 200000000000, "sample_season": "tv/Lucifer/Season 2"},
                                  {"prefix": "tv/ER", "seasons": 15, "waiting_bytes": 324000000000, "sample_season": "tv/ER/Season 1"},
                                  {"prefix": "tv/Dollhouse", "seasons": 2, "waiting_bytes": 30000000000, "sample_season": "tv/Dollhouse/Season 1"},
                                  {"prefix": "tv/Fringe", "seasons": 5, "waiting_bytes": 20000000000, "sample_season": "tv/Fringe/Season 1"},
                                  {"prefix": "tv/Angel", "seasons": 5, "waiting_bytes": 20000000000, "sample_season": "tv/Angel/Season 1"}],
                        "settings": [], "approval": null, "sample_season": "tv/Futurama/Season 5"}], "left_out": []}
            """
        case "library-tv": return """
            {"shows": [{"show_prefix": "tv/Lucifer", "show": "Lucifer", "season_count": 1, "episode_count": 16,
                        "bytes": 60000000000, "estimated_saved_bytes": 50000000000, "seasons": [{"prefix": "tv/Lucifer/Season 2", "season": 2,
                        "episode_count": 16, "bytes": 60000000000, "needs_you": true, "state": "ready_to_compare"}]}]}
            """
        case "/api/app/facts/item/movies/Example": return Self.extrasOnlyMovie
        case "/api/app/facts/sample/movies/Example": return SampleTests.facts(state: "extras_only", action: nil)
        case "library-movies": return """
            {"items": [{"prefix": "movies/Example", "title": "Example", "file_count": 1, "bytes": 10000000000, "estimated_saved_bytes": 6000000000, "state": "extras_only", "needs_you": true},
                        {"prefix":"movies/Orbit", "title":"Orbit", "file_count":1, "bytes":2000, "state":"ready"}]}
            """
        case "library-other": return """
            {"items": [{"prefix": "other/Example", "title": "Example", "file_count": 1, "bytes": 1000, "estimated_saved_bytes": 400, "state": "ready"}], "truncated": false}
            """
        case "/api/app/facts/computers": return #"{"instance":"fixture","revision":1,"facts":\#(ComputerFixTests.payload)}"#
        case "/api/app/facts/forecast": return #"{"instance":"fixture","revision":1,"facts":\#(ActivityTests.payload)}"#
        case "/api/app/facts/running": return #"{"instance":"fixture","revision":1,"facts":\#(ComputerFixTests.running)}"#
        case "/api/app/settings/library": return SettingsTests.serverFacts
        case "/api/app/settings/computers": return SettingsTests.computerFacts
        case "/api/app/settings/metadata": return SettingsTests.metadataFacts
        case "/api/app/settings/metadata/connections": return SettingsTests.metadataConnections
        case "/api/app/settings/compression": return SettingsTests.compressionFacts
        case "/api/app/facts/sample/tv/Lucifer/Season 2": return Self.missingClips
        case let path where path.hasPrefix("/api/app/facts/sample/"): return SampleTests.facts()
        case let path where path.hasPrefix("/api/app/facts/item/"):
            return item(String(path.dropFirst("/api/app/facts/item/".count)))
        default: return nil
        }
    }

    static func topic(_ json: String, revision: Int = 1) -> String {
        #"{"instance":"fixture","revision":\#(revision),"facts":\#(json)}"#
    }

    static let extrasOnlyMovie = """
        {"prefix":"movies/Example","domain":"movie","kind":"movie_title","title":"Example","missing_movie":"extras_only","leave_as_is":false,
         "files":[{"library_item_id":3,"rel_path":"movies/Example/Example Bonus.mkv","name":"Example Bonus.mkv","stage":"held",
                   "bytes":6000000000,"held_reason":"movie_extra","extra_fingerprint":"bonus-file","original_backup":false}]}
        """

    static let missingClips: String = {
        var sample = try! JSONSerialization.jsonObject(with: Data(SampleTests.facts(state: "needs_help", action: "make_sample").utf8)) as! [String: Any]
        sample["moments"] = []
        sample["failure"] = "missing_clips"
        sample["coverage_summary"] = "Tested 1 of 16 episodes. The sample covers every known season, video format and resolution in this group."
        return String(decoding: try! JSONSerialization.data(withJSONObject: sample), as: UTF8.self)
    }()

    // The shared sample facts on a busier day, using only reasons the app already has.
    static let busierDay: String = {
        var facts = try! JSONSerialization.jsonObject(with: Data(MainWindowTests.facts.utf8)) as! [String: Any]
        var work = facts["work"] as! [String: Any]
        work["kinds_needing_you"] = [["kind": "live_action", "sample_season": "tv/Futurama/Season 5",
                                      "sample_status": "completed", "sample_ready": true, "one_time": false,
                                      "settings_available": false, "sample_start_prefix": NSNull()]]
        facts["work"] = work
        facts["library"] = [
            "tv": ["show_count": 1, "season_count": 1, "episode_count": 16, "total_bytes": 60000000000, "original_bytes": 60000000000],
            "movies": ["title_count": 1, "total_bytes": 10000000000, "original_bytes": 10000000000],
            "other": ["item_count": 1, "total_bytes": 1000, "original_bytes": 1000]
        ]
        facts["computers"] = [
            ["key": "mini", "name": "M1 mini", "platform": "macos", "state": "not_ready", "needs_you": false, "running_count": 0],
            ["key": "studio", "name": "M4 Studio", "platform": "macos", "state": "busy", "needs_you": false, "running_count": 1]
        ]
        var samples = facts["samples"] as! [String: Any]
        var waiting = samples["waiting_on_you"] as! [[String: Any]]
        waiting.append(["prefix": "tv/ER/Season 1", "show_prefix": "tv/ER", "show": "ER", "season_folder": "Season 1",
                        "season": 1, "state": "needs_help", "action": "choose_size", "failure": "bound_exhausted"])
        waiting.append(["prefix": "tv/Futurama/Season 4", "show_prefix": "tv/Futurama", "show": "Futurama",
                        "season_folder": "Season 4", "season": 4, "state": "ready_to_compare", "action": "review_sample",
                        "failure": NSNull()])
        samples["waiting_on_you"] = waiting
        samples["approved_not_started"] = [["prefix": "tv/Lucifer/Season 1", "show_prefix": "tv/Lucifer", "show": "Lucifer",
                                            "season": 1, "state": "ready_to_make"],
                                           ["prefix": "movies/Cloudbreak", "show_prefix": "movies/Cloudbreak",
                                            "show": "Cloudbreak", "state": "ready_to_make"]]
        facts["samples"] = samples
        var finished = facts["recently_finished_seasons"] as! [[String: Any]]
        finished.insert(["prefix": "movies/Night Sky/Feature.mkv", "show_prefix": "movies/Night Sky", "show": "Night Sky",
                         "media_type": "movie", "episode_count": 0, "kept_original_count": 0, "bytes_saved": 2480000000,
                         "finished_at": "2026-10-23T04:14:18+00:00"], at: 0)
        facts["recently_finished"] = finished
        var biggest = facts["biggest_not_started"] as! [[String: Any]]
        biggest[0]["waiting_sample_prefix"] = "tv/ER/Season 1"
        biggest.append(["show_prefix": "movies/After Midnight", "show": "After Midnight", "media_type": "movie",
                        "bytes": 84000000000, "episode_count": 0, "season_count": 0])
        biggest.append(["show_prefix": "other/Coast.mkv", "show": "Coast", "media_type": "other",
                        "bytes": 12000000000, "episode_count": 0, "season_count": 0])
        facts["biggest_not_started"] = biggest
        return String(decoding: try! JSONSerialization.data(withJSONObject: facts), as: UTF8.self)
    }()

    private func item(_ prefix: String) -> String {
        let kind = prefix == "tv/Lucifer" ? "tv_series" : prefix.hasPrefix("movies/") ? "movie" : prefix.hasPrefix("other/") ? "other" : "tv_season"
        return """
        {"prefix": "\(prefix)", "domain": "\(prefix.split(separator: "/").first!)", "kind": "\(kind)",
         "title": "Example", "show": "Lucifer", "show_prefix": "tv/Lucifer", "season": 2,
         "season_folder": "Season 2", "parent_prefix": "tv/Lucifer",
         "files": [{"library_item_id": 1, "rel_path": "\(prefix)/Example.mkv", "name": "Example.mkv", "episode": 1,
                    "stage": "published", "bytes": 1000, "original_bytes": 2000, "original_backup": true}]}
        """
    }

    override func stopLoading() {}
}

private final class ActivityRenderServer: RenderFixtureServer, @unchecked Sendable {
    override func payload(_ path: String) -> String? {
        path == "/api/app/facts/running"
            ? #"{"instance":"fixture","revision":1,"facts":\#(ActivityTests.running)}"#
            : super.payload(path)
    }
}

private final class NothingWaitingRenderServer: RenderFixtureServer, @unchecked Sendable {
    override func payload(_ path: String) -> String? {
        guard path == "summary", let original = super.payload(path),
              var facts = try? JSONSerialization.jsonObject(with: Data(original.utf8)) as? [String: Any],
              var work = facts["work"] as? [String: Any],
              var samples = facts["samples"] as? [String: Any],
              let computers = facts["computers"] as? [[String: Any]] else { return super.payload(path) }
        work["kinds_needing_you"] = []
        facts["work"] = work
        samples["waiting_on_you"] = []
        facts["samples"] = samples
        facts["computers"] = computers.map { $0.merging(["needs_you": false]) { _, new in new } }
        facts["original_backups"] = ["count": 0, "bytes": 0]
        return (try? JSONSerialization.data(withJSONObject: facts)).map { String(decoding: $0, as: UTF8.self) }
    }
}

private final class CompressingRenderServer: RenderFixtureServer, @unchecked Sendable {
    static let show = "tv/Futurama"
    static let requested = OSAllocatedUnfairLock<[String]>(initialState: [])

    override func startLoading() {
        Self.requested.withLock { $0.append(request.url!.path) }
        super.startLoading()
    }

    override func payload(_ path: String) -> String? {
        guard path == "summary", let original = super.payload(path),
              var facts = try? JSONSerialization.jsonObject(with: Data(original.utf8)) as? [String: Any],
              var work = facts["work"] as? [String: Any] else { return super.payload(path) }
        work["stop_reasons"] = []
        work["running_count"] = 1
        work["running_seasons"] = [["prefix": "\(Self.show)/Season 3", "show_prefix": Self.show, "show": "Futurama",
                                    "season_folder": "Season 3", "season": 3]]
        facts["work"] = work
        return (try? JSONSerialization.data(withJSONObject: facts)).map { String(decoding: $0, as: UTF8.self) }
    }
}

private final class OriginalReviewRenderServer: RenderFixtureServer, @unchecked Sendable {
    override func payload(_ path: String) -> String? {
        guard path == "summary", let original = super.payload(path),
              var facts = try? JSONSerialization.jsonObject(with: Data(original.utf8)) as? [String: Any],
              let preview = try? originalApprovalFixture() else { return super.payload(path) }
        facts["original_previews"] = [["preview_id": preview.previewId, "manifest_hash": preview.manifestHash,
                                       "canonical_json": preview.canonicalJson, "challenge": preview.challenge]]
        return (try? JSONSerialization.data(withJSONObject: facts)).map { String(decoding: $0, as: UTF8.self) }
    }
}

private final class BrokenRenderServer: RenderFixtureServer, @unchecked Sendable {
    override func payload(_ path: String) -> String? {
        path == "/api/app/facts/forecast" ? "unreadable" : super.payload(path)
    }
}

private final class MissingOptionalRenderServer: RenderFixtureServer, @unchecked Sendable {
    override func payload(_ path: String) -> String? {
        path.hasPrefix("/api/app/facts/sample/") || ["/api/app/facts/kinds", "/api/app/facts/library", "/api/app/facts/library-tv", "/api/app/facts/computers"].contains(path)
            ? nil : super.payload(path)
    }
}

private final class BlockedFilesRenderServer: RenderFixtureServer, @unchecked Sendable {
    override func payload(_ path: String) -> String? {
        if path.hasPrefix("/api/app/facts/sample/") {
            return SampleTests.facts(state: "needs_help", action: "review_files", choices: "[]")
        }
        guard let original = super.payload(path), path.hasPrefix("/api/app/facts/item/"),
              var item = try? JSONSerialization.jsonObject(with: Data(original.utf8)) as? [String: Any] else {
            return super.payload(path)
        }
        item["files"] = [
            ["library_item_id": 1, "name": "Lucifer.S02E01.mkv", "rel_path": "tv/Lucifer/Season 2/Lucifer.S02E01.mkv",
             "episode": 1, "stage": "kept_original", "kept_reason": "check_failed", "bytes": 900000000, "original_backup": false],
            ["library_item_id": 2, "name": "Lucifer.S02E02.mkv", "rel_path": "tv/Lucifer/Season 2/Lucifer.S02E02.mkv",
             "episode": 2, "stage": "needs_you", "validation": "size_held", "bytes": 900000000, "original_backup": false],
            ["library_item_id": 3, "name": "Lucifer.S02E03.mkv", "rel_path": "tv/Lucifer/Season 2/Lucifer.S02E03.mkv",
             "episode": 3, "stage": "needs_you", "wait_reason": ["code": "containment_unproven", "computer": "Attic Mini"],
             "bytes": 900000000, "original_backup": false],
            ["library_item_id": 13, "name": "Lucifer.S02E13.mkv", "rel_path": "tv/Lucifer/Season 2/Lucifer.S02E13.mkv",
             "episode": 13, "stage": "needs_you", "bytes": 900000000, "original_backup": false,
             "wait_reason": ["code": "no_quality_safe_candidate"], "replace_fingerprint": "fixture",
             "picture_check": ["state": "damaged", "stops_at": 3514, "duration": 5525]],
        ]
        return (try? JSONSerialization.data(withJSONObject: item)).map { String(decoding: $0, as: UTF8.self) }
    }
}

// Drawn stand-in artwork so rendered pages show posters instead of grey boxes. Not real show art.
private enum StandInPoster {
    private struct Look {
        let top: NSColor
        let bottom: NSColor
        let glow: NSColor
        let font: String
        let title: NSColor
    }

    private static func look(_ show: String) -> Look {
        switch show {
        case "Lucifer":
            Look(top: NSColor(srgbRed: 0.07, green: 0.03, blue: 0.05, alpha: 1), bottom: NSColor(srgbRed: 0.45, green: 0.05, blue: 0.09, alpha: 1),
                 glow: NSColor(srgbRed: 0.98, green: 0.45, blue: 0.22, alpha: 0.85), font: "Didot-Bold", title: .white)
        case "Futurama":
            Look(top: NSColor(srgbRed: 0.05, green: 0.16, blue: 0.33, alpha: 1), bottom: NSColor(srgbRed: 0.10, green: 0.55, blue: 0.60, alpha: 1),
                 glow: NSColor(srgbRed: 0.98, green: 0.72, blue: 0.25, alpha: 1), font: "ArialRoundedMTBold",
                 title: NSColor(srgbRed: 1, green: 0.86, blue: 0.30, alpha: 1))
        case "ER":
            Look(top: NSColor(srgbRed: 0.04, green: 0.13, blue: 0.14, alpha: 1), bottom: NSColor(srgbRed: 0.16, green: 0.45, blue: 0.42, alpha: 1),
                 glow: NSColor(srgbRed: 0.85, green: 0.96, blue: 0.95, alpha: 0.7), font: "HelveticaNeue-CondensedBlack", title: .white)
        default:
            Look(top: NSColor(srgbRed: 0.12, green: 0.12, blue: 0.16, alpha: 1), bottom: NSColor(srgbRed: 0.35, green: 0.33, blue: 0.45, alpha: 1),
                 glow: NSColor(srgbRed: 0.9, green: 0.85, blue: 0.75, alpha: 0.7), font: "AvenirNext-Heavy", title: .white)
        }
    }

    static func png(_ titlePrefix: String) -> Data? {
        let show = titlePrefix.removingPercentEncoding?.split(separator: "/").last.map(String.init) ?? titlePrefix
        let look = look(show)
        let size = NSSize(width: 420, height: 590)
        guard let bitmap = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: Int(size.width), pixelsHigh: Int(size.height),
                                            bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
                                            colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0),
              let context = NSGraphicsContext(bitmapImageRep: bitmap) else { return nil }
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = context
        let bounds = NSRect(origin: .zero, size: size)
        NSGradient(starting: look.bottom, ending: look.top)?.draw(in: bounds, angle: 90)
        let glow = NSGradient(colors: [look.glow, look.glow.withAlphaComponent(0)])
        switch show {
        case "Futurama":
            glow?.draw(in: NSBezierPath(ovalIn: NSRect(x: 40, y: 150, width: 340, height: 340)), relativeCenterPosition: NSPoint(x: -0.3, y: 0.3))
            look.glow.withAlphaComponent(0.55).setStroke()
            let ring = NSBezierPath(ovalIn: NSRect(x: -10, y: 270, width: 440, height: 90))
            ring.lineWidth = 7
            ring.stroke()
        case "ER":
            for (index, y) in stride(from: 120.0, to: 460, by: 58).enumerated() {
                look.glow.withAlphaComponent(0.10 + 0.06 * Double(index)).setFill()
                NSBezierPath(rect: NSRect(x: 0, y: y, width: size.width, height: 10)).fill()
            }
            NSColor(srgbRed: 0.85, green: 0.12, blue: 0.14, alpha: 0.9).setFill()
            NSBezierPath(rect: NSRect(x: 180, y: 250, width: 60, height: 170)).fill()
            NSBezierPath(rect: NSRect(x: 125, y: 305, width: 170, height: 60)).fill()
        default:
            glow?.draw(in: NSBezierPath(ovalIn: NSRect(x: -40, y: 90, width: 500, height: 380)), relativeCenterPosition: NSPoint(x: 0, y: -0.35))
            NSColor.black.withAlphaComponent(0.9).setFill()
            let skyline: [(Double, Double)] = [(0, 150), (34, 210), (70, 170), (96, 280), (128, 190), (160, 240), (196, 330),
                                               (226, 200), (262, 260), (300, 180), (330, 230), (366, 160), (396, 200)]
            for (x, height) in skyline {
                NSBezierPath(rect: NSRect(x: x, y: 0, width: 36, height: height)).fill()
            }
            look.glow.withAlphaComponent(0.6).setFill()
            for (x, height) in skyline where height > 200 {
                for row in stride(from: 40.0, to: height - 20, by: 26) {
                    NSBezierPath(rect: NSRect(x: x + 10, y: row, width: 5, height: 8)).fill()
                    NSBezierPath(rect: NSRect(x: x + 22, y: row + 10, width: 5, height: 8)).fill()
                }
            }
        }
        let font = NSFont(name: look.font, size: show.count <= 3 ? 120 : 58) ?? .systemFont(ofSize: 58, weight: .heavy)
        let style = NSMutableParagraphStyle()
        style.alignment = .center
        let shadow = NSShadow()
        shadow.shadowColor = NSColor.black.withAlphaComponent(0.5)
        shadow.shadowBlurRadius = 8
        let title = NSAttributedString(string: show, attributes: [.font: font, .foregroundColor: look.title,
                                                                  .paragraphStyle: style, .shadow: shadow, .kern: 1.5])
        let height = title.boundingRect(with: NSSize(width: size.width - 40, height: 400), options: .usesLineFragmentOrigin).height
        title.draw(with: NSRect(x: 20, y: size.height - 50 - height, width: size.width - 40, height: height), options: .usesLineFragmentOrigin)
        NSGraphicsContext.restoreGraphicsState()
        return bitmap.representation(using: .png, properties: [:])
    }
}

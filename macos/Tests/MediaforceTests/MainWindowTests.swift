import Foundation
import os
import XCTest
@testable import Mediaforce

final class StubServer: URLProtocol, @unchecked Sendable {
    nonisolated(unsafe) static var respond: (@Sendable (URLRequest) throws -> HTTPURLResponse)?
    nonisolated(unsafe) static var body = Data("{}".utf8)
    nonisolated(unsafe) static var heldRequest: (path: String, start: @Sendable (StubServer) -> Void)?

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        if let held = Self.heldRequest, request.url?.path == held.path {
            Self.heldRequest = nil
            held.start(self)
            return
        }
        do {
            guard let respond = Self.respond else { throw URLError(.cannotConnectToHost) }
            client?.urlProtocol(self, didReceive: try respond(request), cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: Self.body)
            client?.urlProtocolDidFinishLoading(self)
        } catch {
            client?.urlProtocol(self, didFailWithError: error)
        }
    }

    func finish(body: Data) {
        let response = HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: body)
        client?.urlProtocolDidFinishLoading(self)
    }

    static func holdNext(_ path: String) -> AsyncStream<@Sendable (Data) -> Void> {
        let (held, continuation) = AsyncStream<@Sendable (Data) -> Void>.makeStream()
        heldRequest = (path, { request in
            continuation.yield { body in request.finish(body: body) }
            continuation.finish()
        })
        return held
    }

    override func stopLoading() {}
}


final class MainWindowTests: XCTestCase {
    static let facts = """
    {
      "schema_version": 1, "observed_at": "2026-10-24T12:00:00+00:00",
      "work": {"state": "stopped", "paused_by_owner": false, "stop_reasons": ["storage_unavailable"],
               "running_count": 0, "waiting_count": 3, "storage": []},
      "library": {"tv": {"show_count": 2, "season_count": 3, "episode_count": 30, "total_bytes": 9000, "original_bytes": 8000},
                  "movies": {"title_count": 1, "total_bytes": 10, "original_bytes": 10},
                  "other": {"item_count": 0, "total_bytes": 0, "original_bytes": 0}},
      "space_saved": {"bytes": 1680000000000, "item_count": 180, "episode_count": 180, "season_count": 54},
      "recently_finished_seasons": [{"prefix": "tv/Futurama/Season 3", "show_prefix": "tv/Futurama", "show": "Futurama",
                                     "season_folder": "Season 3", "season": 3, "episode_count": 15, "kept_original_count": 0,
                                     "bytes_saved": 4234111127, "finished_at": "2026-10-22T04:14:18+00:00"}],
      "biggest_not_started": [{"show_prefix": "tv/ER", "show": "ER", "bytes": 324683591396, "episode_count": 331,
                               "season_count": 15, "waiting_sample_prefix": null}],
      "samples": {"waiting_on_you": [{"prefix": "tv/Lucifer/Season 2", "show_prefix": "tv/Lucifer", "show": "Lucifer",
                                      "season_folder": "Season 2", "season": 2, "state": "needs_help",
                                      "action": "make_sample", "failure": "missing_clips"}],
                  "approved_not_started": []},
      "computers": [{"key": "mini", "name": "M1 mini", "platform": "macos", "state": "password_needed", "needs_you": true,
                     "running_count": 0, "schedule_opens_at": null, "cooldown_until": null}],
      "events": [{"id": 7, "kind": "promotion_completed", "at": "2026-10-22T04:14:18+00:00",
                  "rel_path": "tv/Futurama/Season 3/Futurama.S03E08.mkv",
                  "season": {"prefix": "tv/Futurama/Season 3", "show_prefix": "tv/Futurama", "show": "Futurama",
                             "season_folder": "Season 3", "season": 3},
                  "bytes_saved": 661000000}],
      "last_change": null,
      "original_backups": {"count": 46, "bytes": 20273378835},
      "kept_original": {"kept": [], "kept_item_count": 2, "held": []}
    }
    """

    func testAnOlderServerResponseStillLoadsAfterRollback() throws {
        let baseline = try JSONDecoder.mediaforce.decode(MainWindowFacts.self, from: Data(Self.facts.utf8))
        var value = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(Self.facts.utf8)) as? [String: Any])
        var computers = try XCTUnwrap(value["computers"] as? [[String: Any]])
        computers[0].removeValue(forKey: "needs_you")
        value["computers"] = computers
        let legacy = try JSONDecoder.mediaforce.decode(MainWindowFacts.self, from: JSONSerialization.data(withJSONObject: value))
        XCTAssertEqual(legacy.computers.first?.state, baseline.computers.first?.state)
        XCTAssertTrue(legacy.work.seasonsNeedingYou.isEmpty)
    }

    func testFactsDecodeFromServerShape() throws {
        let facts = try JSONDecoder.mediaforce.decode(MainWindowFacts.self, from: Data(Self.facts.utf8))
        XCTAssertEqual(facts.work.stopReasons, ["storage_unavailable"])
        XCTAssertFalse(facts.work.checksPaused)
        XCTAssertEqual(facts.recentlyFinishedSeasons.first?.season, 3)
        XCTAssertEqual(facts.samples.waitingOnYou.first?.action, "make_sample")
        XCTAssertEqual(facts.keptOriginal.keptItemCount, 2)
        XCTAssertNil(facts.lastChange)
    }

    func testSizesUseDecimalUnitsAtTheDesignsPrecision() {
        XCTAssertEqual(Words.size(1_680_000_000_000), "1.68 TB")
        XCTAssertEqual(Words.size(324_683_591_396), "325 GB")
        XCTAssertEqual(Words.size(661_000_000), "661 MB")
    }

    func testOriginalCheckWindowWaitIsShownWithOtherWorkReasons() throws {
        var payload = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(Self.facts.utf8)) as? [String: Any])
        var work = try XCTUnwrap(payload["work"] as? [String: Any])
        let reason = "New originals wait for the named computer."
        work["original_check_wait_reasons"] = [reason]
        payload["work"] = work
        let facts = try JSONDecoder.mediaforce.decode(MainWindowFacts.self, from: JSONSerialization.data(withJSONObject: payload))
        XCTAssertEqual(facts.work.originalCheckWaitReasons, [reason])
        XCTAssertTrue(try XCTUnwrap(Words.workExplanation(facts)).contains(reason))
    }

    func testEveryReasonWorkIsStoppedIsSaid() throws {
        let json = MainWindowTests.facts.replacingOccurrences(of: #""paused_by_owner": false"#, with: #""paused_by_owner": true"#)
        let facts = try JSONDecoder.mediaforce.decode(MainWindowFacts.self, from: Data(json.utf8))
        let explanation = try XCTUnwrap(Words.workExplanation(facts))
        XCTAssertTrue(explanation.contains("resume"))
        XCTAssertTrue(explanation.contains("storage"))
    }

    func testSizeFailuresExplainThemselves() {
        XCTAssertNotNil(Words.sampleFailure("bound_exhausted"))
        XCTAssertNil(Words.sampleFailure("a code the app does not know"))
    }

    func testEpisodeEventsNameTheEpisodeOnce() throws {
        var payload = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(Self.facts.utf8)) as? [String: Any])
        payload["approved_not_started"] = []
        let library = try JSONDecoder.mediaforce.decode(LibraryFacts.self, from: JSONSerialization.data(withJSONObject: payload))
        XCTAssertEqual(Words.eventSentence(library.events[0]), "Futurama S03E08 replaced. Saved 661 MB.")
    }
}

final class MediaforceClientActionTests: XCTestCase {
    nonisolated(unsafe) static var requests: [URLRequest] = []

    private func client() -> MediaforceClient {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [StubServer.self]
        StubServer.respond = { request in
            MediaforceClientActionTests.requests.append(request)
            return HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!
        }
        return MediaforceClient(baseURL: ServerConnection.localServer, session: URLSession(configuration: configuration))
    }

    override func setUp() {
        super.setUp()
        Self.requests = []
    }

    override func tearDown() {
        StubServer.respond = nil
        StubServer.heldRequest = nil
        super.tearDown()
    }

    func testEachActionIsItsOwnRequestAndDeletingSendsItsJSON() async throws {
        let client = client()
        try await client.pause()
        try await client.resume()
        StubServer.body = Data(#"{"ok": true, "removed_count": 3, "removed_size_bytes": 3000000000, "preserved_count": 1}"#.utf8)
        let deleted = try await client.deleteCleanupFolder()
        StubServer.body = Data("{}".utf8)

        XCTAssertEqual(Self.requests.map(\.httpMethod), ["POST", "POST", "POST"])
        XCTAssertEqual(Set(Self.requests.compactMap(\.url)).count, 3)
        XCTAssertEqual(Self.requests[2].value(forHTTPHeaderField: "Content-Type"), "application/json")
        XCTAssertTrue(deleted.ok)
    }

    @MainActor
    func testADeleteThatFailedPartwayIsShownOnThePageNotAsUnanswered() async {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [StubServer.self]
        StubServer.respond = { request in
            let status = request.url?.path == "/api/archive-cleanup/clear" ? 500 : 200
            return HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!
        }
        StubServer.body = Data(#"""
        {"instance":"engine","revision":1,"facts":{"deletion":{"state":"failed","total_count":3,"deleted_count":1,
         "freed_bytes":10,"kept_count":0,"failed_file":"tv/Show/Episode 2.mkv","failure_reason":"Permission denied"}}}
        """#.utf8)
        let model = MainWindowModel(client: MediaforceClient(baseURL: ServerConnection.localServer, session: URLSession(configuration: configuration)))
        await model.deleteBackups()
        StubServer.body = Data("{}".utf8)
        XCTAssertEqual(model.backupDeletion.facts?.deletion?.failedFile, "tv/Show/Episode 2.mkv")
        XCTAssertNil(model.notice)
    }

    @MainActor
    func testADeleteRefusedWhilePublishingSaysNothingWasDeleted() async {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [StubServer.self]
        StubServer.respond = { request in
            HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!
        }
        StubServer.body = Data(#"{"ok": false, "removed_count": 0, "removed_size_bytes": 0}"#.utf8)
        let model = MainWindowModel(client: MediaforceClient(baseURL: ServerConnection.localServer, session: URLSession(configuration: configuration)))
        await model.deleteBackups()
        StubServer.body = Data("{}".utf8)
        XCTAssertEqual(model.notice?.title, ActionNotice.publishing.title)
    }

    func testAFailedAnswerThrows() async {
        let client = client()
        StubServer.respond = { request in
            HTTPURLResponse(url: request.url!, statusCode: 500, httpVersion: nil, headerFields: nil)!
        }
        do {
            try await client.pause()
            XCTFail("a failed answer must throw")
        } catch {}
    }

    func testAMissingPosterIsNoImage() async {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [StubServer.self]
        StubServer.respond = { request in
            HTTPURLResponse(url: request.url!, statusCode: 404, httpVersion: nil, headerFields: nil)!
        }
        let client = MediaforceClient(baseURL: ServerConnection.localServer, session: URLSession(configuration: configuration))
        let image = await client.poster(titlePrefix: "tv/Unknown")
        XCTAssertNil(image)
    }
}

@MainActor
final class MainWindowModelTests: XCTestCase {
    private func model(_ respond: @escaping @Sendable (URLRequest) throws -> (Int, Data)) -> MainWindowModel {
        StubServer.respond = { request in
            let (status, body) = try respond(request)
            StubServer.body = body
            return HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!
        }
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [StubServer.self]
        return MainWindowModel(client: MediaforceClient(baseURL: ServerConnection.localServer, session: URLSession(configuration: configuration)))
    }

    override func tearDown() {
        StubServer.respond = nil
        StubServer.heldRequest = nil
        StubServer.body = Data("{}".utf8)
        super.tearDown()
    }

    func testSavingsCardShowsTheNameSuppliedForTheComputer() throws {
        let name = "Upstairs encoder"
        let machine = try ComputerFixTests.machine(#"{"name":"\#(name)"}"#)
        let details = SavingsDetails(history: SavingsHistory(weeks: [], wins: []), saved: machine.done.all.bytesSaved,
                                     movies: .init(titleCount: 0, totalBytes: 0, originalBytes: 0), machines: [machine])
        XCTAssertTrue(details.computerDetail(machine).hasPrefix(name))
        XCTAssertEqual(details.computerHelp(machine).components(separatedBy: .newlines).first, name)
    }

    func testRefreshUpdatesTheTotalAndSeasonForTheSameOpenLibrary() async throws {
        let model = model { _ in (200, Data(#"{"instance":"engine","revision":1,"facts":\#(MainWindowTests.facts)}"#.utf8)) }
        let season = try JSONDecoder.mediaforce.decode(TVShowsFacts.Season.self, from: Data("""
        {"prefix":"tv/Show/Season 3","season":3,"episode_count":2,"bytes":30}
        """.utf8))
        let row = MediaRow(id: "tv/Show", name: "Show", kind: .tv, detail: "", bytes: 30, saved: nil,
                           state: .inProgress, seasons: [season])
        var payload = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(MainWindowTests.facts.utf8)) as? [String: Any])
        for (saved, complete) in [(40, false), (70, true)] {
            payload["space_saved"] = ["bytes": saved, "item_count": 2, "episode_count": 2, "season_count": complete ? 1 : 0,
                                      "history": ["weeks": [["start": "2026-10-19", "bytes": saved]], "wins": [],
                                                  "published_sizes": [season.prefix: ["saved": saved, "finished_season": complete]]]]
            let answer = try JSONSerialization.data(withJSONObject: ["instance": "engine", "revision": saved, "facts": payload])
            StubServer.respond = { request in
                StubServer.body = answer
                return HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!
            }
            model.receiveChanges(AppChange(instance: "engine", topic: "savings", revision: saved, revisions: nil))
            await model.savings.refresh(model.client, reconcile: false, retry: false).value
            let facts = try XCTUnwrap(model.savings.facts)
            let history = try XCTUnwrap(facts.spaceSaved.history)
            let library = SavingsLibrary(rows: [row], sizes: try XCTUnwrap(history.publishedSizes))
            let show = try XCTUnwrap(library.shows.first { $0.id == row.id })
            XCTAssertEqual(show.saved, Int64(saved))
            XCTAssertEqual(show.finished, complete ? 1 : 0)
            XCTAssertEqual(SavingsCurve(history: history, observed: .now).points.last?.total, facts.spaceSaved.bytes)
        }
    }

    func testOpeningSpaceSavedReconcilesAnAlreadyLoadedCleanupFolder() async {
        let freshRead = expectation(description: "live cleanup refresh on opening Space Saved")
        let model = model { request in
            let fresh = request.url?.query == "reconcile=true"
            if fresh { freshRead.fulfill() }
            let count = fresh ? 2 : 1
            return (200, Data(#"{"instance":"engine","revision":\#(count),"facts":{"file_count":\#(count),"total_size_bytes":20}}"#.utf8))
        }
        await model.cleanup.refresh(model.client, reconcile: false, retry: false).value
        XCTAssertEqual(model.cleanup.facts?.fileCount, 1)
        let page = Task { await model.follow(model.cleanup, reconcile: true) }
        defer { page.cancel() }
        await fulfillment(of: [freshRead], timeout: 5)
        await model.cleanup.refresh(model.client, reconcile: false, retry: false).value
        XCTAssertEqual(model.cleanup.facts?.fileCount, 2)
    }

    func testASlowCleanupReconciliationCollectsThePendingBuildOnRetry() async {
        let model = model { request in
            if request.url?.query == "reconcile=true" { return (503, Data()) }
            return (200, Data(#"{"instance":"engine","revision":2,"facts":{"file_count":1,"total_size_bytes":20}}"#.utf8))
        }
        let ready = expectation(description: "the pending build arrives on a plain read")
        let reading = model.cleanup.refresh(model.client, reconcile: true, retry: true, applied: { facts in
            XCTAssertEqual(facts.fileCount, 1)
            ready.fulfill()
        })
        defer { reading.cancel() }
        await fulfillment(of: [ready], timeout: 5)
    }

    func testDeletingBackupsReturnsWithTheNewCleanupCount() async {
        let model = model { request in
            switch request.url?.path {
            case "/api/archive-cleanup/clear":
                return (200, Data(#"{"ok":true}"#.utf8))
            case "/api/app/facts/cleanup":
                let count = request.url?.query == "reconcile=true" ? 0 : 1
                return (200, Data(#"{"instance":"engine","revision":\#(2 - count),"facts":{"file_count":\#(count),"total_size_bytes":0}}"#.utf8))
            case "/api/app/facts/backup-deletion":
                return (200, Data(#"{"instance":"engine","revision":2,"facts":{"deletion":null}}"#.utf8))
            default:
                return (404, Data())
            }
        }
        await model.cleanup.refresh(model.client, reconcile: false, retry: false).value
        XCTAssertEqual(model.cleanup.facts?.fileCount, 1)
        await model.deleteBackups()
        XCTAssertEqual(model.cleanup.facts?.fileCount, 0)
    }

    func testSummaryMakesTheServerReachableAndReachesTheListenerWithoutAWindowRead() async {
        var heard: MainWindowFacts?
        let model = model { request in
            guard request.url?.path == "/api/app/summary" else { return (404, Data()) }
            return (200, Data(#"{"instance":"engine","revision":1,"facts":\#(MainWindowTests.facts)}"#.utf8))
        }
        model.onSummary = { heard = $0 }
        await model.refreshSummary()
        XCTAssertEqual(model.connection, .reachable)
        XCTAssertNil(model.savings.facts)
        XCTAssertEqual(heard?.originalBackups.count, 46)
    }

    func testACompletedSummaryRemainsVisibleWhileTheNewestRevisionRetries() async throws {
        let retryStarted = expectation(description: "new revision read")
        let delivered = expectation(description: "retried summary delivered")
        let model = model { _ in
            retryStarted.fulfill()
            return (503, Data())
        }
        var observed: [Int] = []
        model.onSummary = { facts in
            observed.append(facts.originalBackups.count)
            if facts.originalBackups.count == 46 { delivered.fulfill() }
        }
        let held = StubServer.holdNext("/api/app/summary")
        model.receiveSummaryRevision(SummaryRevision(instance: "engine", revision: 1), reconnect: false)
        for await finish in held {
            model.receiveSummaryRevision(SummaryRevision(instance: "engine", revision: 2), reconnect: false)
            let older = MainWindowTests.facts.replacingOccurrences(of: #""count": 46"#, with: #""count": 45"#)
            finish(Data(#"{"instance":"engine","revision":1,"facts":\#(older)}"#.utf8))
            await fulfillment(of: [retryStarted], timeout: 3)
            StubServer.respond = { request in
                StubServer.body = Data(#"{"instance":"engine","revision":2,"facts":\#(MainWindowTests.facts)}"#.utf8)
                return HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!
            }
        }
        await fulfillment(of: [delivered], timeout: 5)
        XCTAssertEqual(observed, [45, 46])
    }

    func testVisibleLibraryReadersShareAReadAndFollowChanges() async throws {
        let path = "/api/app/facts/library-tv"
        let requests = OSAllocatedUnfairLock(initialState: [String]())
        let revision = OSAllocatedUnfairLock(initialState: 1)
        let model = model { request in
            let route = request.url!.path
            requests.withLock { $0.append(route) }
            guard route == path else { return (404, Data()) }
            let current = revision.withLock { $0 }
            let facts = #"{"shows":[{"show_prefix":"tv/Show","show":"Show","season_count":0,"episode_count":0,"bytes":\#(current),"seasons":[]}]}"#
            return (200, Data(RenderFixtureServer.topic(facts, revision: current).utf8))
        }
        let tv = try XCTUnwrap(model.titles[.tv])
        model.receiveChanges(.init(instance: "fixture", topic: tv.name, revision: 1, revisions: nil))
        XCTAssertTrue(requests.withLock { $0.isEmpty })
        let library = Task { await MediaListing(model: model, kind: .tv).follow() }
        let show = Task { await model.follow(tv) }
        defer { library.cancel(); show.cancel() }

        for _ in 0..<20 where tv.facts == nil { try await Task.sleep(for: .milliseconds(20)) }
        XCTAssertEqual(tv.facts?.shows?.first?.bytes, 1)
        XCTAssertEqual(requests.withLock { $0 }, [path])

        revision.withLock { $0 = 2 }
        model.receiveChanges(.init(instance: "fixture", topic: tv.name, revision: 2, revisions: nil))
        for _ in 0..<20 where tv.facts?.shows?.first?.bytes != 2 { try await Task.sleep(for: .milliseconds(20)) }
        XCTAssertEqual(tv.facts?.shows?.first?.bytes, 2)
        XCTAssertEqual(requests.withLock { $0 }, [path, path])
    }

    func testDetailsFollowTheirOwnRevisionsAndShareReadsAcrossPages() async throws {
        let prefix = "tv/Show/Season 1"
        let requests = OSAllocatedUnfairLock(initialState: [String]())
        let revision = OSAllocatedUnfairLock(initialState: 1)
        let model = model { request in
            let path = request.url!.path
            requests.withLock { $0.append(path) }
            let current = revision.withLock { $0 }
            let payload: String
            switch path {
            case "/api/app/facts/item/\(prefix)":
                let state = current == 1 ? "checking" : "damaged"
                payload = #"{"prefix":"\#(prefix)","domain":"tv","kind":"tv_season","title":"Show","files":[{"library_item_id":1,"rel_path":"Show.mkv","name":"Show","stage":"needs_you","picture_check":{"state":"\#(state)"},"bytes":100,"original_backup":false}]}"#
            case "/api/app/facts/sample/\(prefix)":
                payload = SampleTests.facts(state: current == 1 ? "preparing_sample" : "ready_to_compare")
            default: return (404, Data())
            }
            return (200, Data(RenderFixtureServer.topic(payload, revision: current).utf8))
        }

        let item = model.item(prefix)
        let sample = model.sample(prefix)
        let title = Task { await model.follow(item) }
        let comparison = Task { await model.follow(sample) }
        let needsYou = Task {
            async let files: Void = model.follow(model.item(prefix))
            async let samples: Void = model.follow(model.sample(prefix))
            _ = await (files, samples)
        }
        defer { title.cancel(); comparison.cancel(); needsYou.cancel() }

        for _ in 0..<50 where item.facts == nil || sample.facts == nil { try await Task.sleep(for: .milliseconds(20)) }
        XCTAssertEqual(item.facts?.files.first?.pictureCheck?.state, "checking")
        XCTAssertEqual(sample.facts?.state, "preparing_sample")
        XCTAssertEqual(requests.withLock { $0.count }, 2)

        revision.withLock { $0 = 2 }
        model.receiveChanges(.init(instance: "fixture", topic: item.name, revision: 2, revisions: nil))
        for _ in 0..<50 where item.facts?.files.first?.pictureCheck?.state != "damaged" { try await Task.sleep(for: .milliseconds(20)) }
        XCTAssertEqual(model.items[prefix]?.facts?.files.first?.pictureCheck?.state, "damaged")
        XCTAssertEqual(sample.facts?.state, "preparing_sample")
        XCTAssertEqual(requests.withLock { $0.count }, 3)

        model.receiveChanges(.init(instance: "fixture", topic: sample.name, revision: 2, revisions: nil))
        for _ in 0..<50 where sample.facts?.state != "ready_to_compare" { try await Task.sleep(for: .milliseconds(20)) }
        XCTAssertEqual(model.samples[prefix]?.facts?.state, "ready_to_compare")
        XCTAssertEqual(requests.withLock { $0.count }, 4)
    }

    func testBackupLookupReportsASlowReadInsteadOfUsingTheOldBackup() async throws {
        let prefix = "tv/Show/Season 1"
        let slow = OSAllocatedUnfairLock(initialState: false)
        let model = model { _ in
            if slow.withLock({ $0 }) { return (503, Data()) }
            let facts = #"{"prefix":"\#(prefix)","domain":"tv","kind":"tv_season","title":"Show","files":[{"library_item_id":1,"rel_path":"Show.mkv","name":"Show","stage":"published","bytes":100,"original_backup":true}]}"#
            return (200, Data(RenderFixtureServer.topic(facts).utf8))
        }
        let store = model.item(prefix)
        let initial = try await store.readFresh(model.client)
        XCTAssertEqual(initial.files.first?.originalBackup, true)
        slow.withLock { $0 = true }
        do {
            _ = try await store.readFresh(model.client)
            XCTFail("The last backup should not stand in for a fresh answer.")
        } catch {
            XCTAssertEqual(store.facts?.files.first?.originalBackup, true)
        }
    }

    func testKindsRetainVisibleFactsUntilAnActionRefreshSucceeds() async {
        let fixture = #"{"kinds":[],"left_out":[{"season":"tv/Old/Season 1","kind":"unmeasured","waiting_bytes":1}]}"#
        let model = model { _ in (200, Data(RenderFixtureServer.topic(fixture).utf8)) }
        await model.refreshKinds().value
        XCTAssertEqual(model.kinds?.leftOut.count, 1)
        StubServer.respond = { request in
            HTTPURLResponse(url: request.url!, statusCode: 500, httpVersion: nil, headerFields: nil)!
        }
        await model.refreshKinds().value
        XCTAssertTrue(model.kindFacts.failed)
        XCTAssertEqual(model.kinds?.leftOut.count, 1)

        let newer = RenderFixtureServer.topic(#"{"kinds":[],"left_out":[]}"#, revision: 2)
        StubServer.respond = { request in
            StubServer.body = Data(newer.utf8)
            return HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!
        }
        await model.refreshKinds().value
        XCTAssertFalse(model.kindFacts.failed)
        XCTAssertEqual(model.kinds?.leftOut.count, 0)
    }

    func testServerErrorsAndUnreadableRepliesAreFailing() async {
        let erroring = model { _ in (500, Data()) }
        await erroring.refreshSummary()
        XCTAssertEqual(erroring.connection, .failing)
        XCTAssertEqual(erroring.problem?.kind, .errorReply)
        let garbled = model { _ in (200, Data("not facts".utf8)) }
        await garbled.refreshSummary()
        XCTAssertEqual(garbled.connection, .failing)
        XCTAssertEqual(garbled.problem?.kind, .unreadableReply)
    }

    func testAFailedActionTellsTheOwner() async {
        let model = model { _ in (500, Data()) }
        await model.perform { try await $0.pause() }
        XCTAssertEqual(model.notice?.title, ActionNotice.unanswered.title)
    }

    func testSlowRefreshKeepsTheLastFactsAndReportsTheWait() async {
        let model = model { _ in (200, Data(#"{"instance":"engine","revision":1,"facts":\#(MainWindowTests.facts)}"#.utf8)) }
        await model.refreshSummary()
        let heard = model.lastHeard
        StubServer.respond = { _ in throw URLError(.timedOut) }
        await model.refreshSummary()
        XCTAssertEqual(model.connection, .slow)
        XCTAssertEqual(model.lastHeard, heard)
        XCTAssertNotNil(model.summary)
    }

    func testABusyLibraryReportsTheReasonAndRecoversOnTheNextCheck() async {
        let model = model { _ in (503, Data()) }
        await model.refreshSummary()
        XCTAssertEqual(model.connection, .slow)
        XCTAssertEqual(model.problem?.kind, .readingLibrary)
        StubServer.respond = { request in
            StubServer.body = Data(#"{"instance":"engine","revision":1,"facts":\#(MainWindowTests.facts)}"#.utf8)
            return HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!
        }
        await model.refreshSummary()
        XCTAssertEqual(model.connection, .reachable)
        XCTAssertNil(model.problem)
    }

    func testARefusedConnectionIsUnreachable() async {
        let model = model { _ in throw URLError(.cannotConnectToHost) }
        await model.refreshSummary()
        XCTAssertEqual(model.connection, .unreachable)
        XCTAssertEqual(model.problem?.kind, .noAnswer)
        XCTAssertNil(model.savings.facts)
    }
}

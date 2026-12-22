import SwiftUI
import XCTest
@testable import Mediaforce

final class LibraryTests: XCTestCase {
    @MainActor
    func testPosterButtonsAnnounceEachTitleOnceWithItsDetails() async throws {
        let loads = RenderLoads()
        let (client, session) = Self.client(renderLoads: loads)
        defer { session.invalidateAndCancel(); PartialLibraryServer.mode = .populated }
        PartialLibraryServer.mode = .complete
        let listing = MediaListing(model: MainWindowModel(client: client))
        await listing.refresh()
        let rows = listing.rows
        let posters = PosterStore(client: client)
        let finished = rows.map { row in
            MainWindowFacts.FinishedSeason(prefix: row.id, showPrefix: row.id, show: row.name, season: row.kind == .tv ? 2 : nil,
                                           episodeCount: 1, keptOriginalCount: 0, bytesSaved: 2_000_000_000,
                                           finishedAt: "2026-11-30T12:00:00Z", mediaType: row.kind == .movies ? "movie" : row.kind.rawValue)
        }
        let shelves = MediaShelves(rows: rows, posters: posters, open: { _ in }, showOnly: { _ in })
        let host = NSHostingView(rootView: VStack {
            FinishedShelf(items: finished, posters: posters) { _ in }
            HStack { ForEach(rows, content: shelves.posterButton) }
        }.environment(\.accessibilityEnabled, true))
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 800, height: 1000),
                              styleMask: [.borderless], backing: .buffered, defer: false)
        window.contentView = host
        window.displayIfNeeded()
        host.layoutSubtreeIfNeeded()

        func buttonLabels(_ element: AnyObject) -> [String] {
            if element.accessibilityRole?() == .button {
                return [element.accessibilityLabel?() ?? element.accessibilityTitle?() ?? ""]
            }
            let children = element.accessibilityChildren?() ?? []
            return children.flatMap { buttonLabels($0 as AnyObject) }
        }
        let labels = buttonLabels(host)
        try await loads.wait(for: Set(rows.map { "/api/app/posters/" + $0.id }))
        XCTAssertEqual(Set(rows.map(\.kind)), [.tv, .movies, .other])
        for (row, item) in zip(rows, finished) {
            let cards = labels.filter { $0.hasPrefix(row.name + ", ") }
            XCTAssertEqual(cards.count, 2, "\(row.name): \(labels)")
            for label in cards {
                XCTAssertEqual(label.components(separatedBy: row.name).count, 2, label)
            }
            let size = row.savedBytes > 0 ? row.savedBytes : row.bytes
            XCTAssertTrue(cards.contains { $0.contains(Words.size(size)) })
            XCTAssertTrue(cards.contains { $0.contains(Words.season(row.name, item.season)) &&
                $0.contains(Words.finishedSaved(item)) && $0.contains(Words.day(item.finishedAt)) })
        }
    }

    @MainActor
    func testUnmeasuredRowsKeepTheirTitlesKindsAndStates() async throws {
        let (client, session) = Self.client()
        defer { session.invalidateAndCancel(); PartialLibraryServer.mode = .populated }
        PartialLibraryServer.mode = .complete
        let items = try JSONDecoder.mediaforce.decode(KindsFacts.self, from: Data("""
        {"kinds": [], "left_out": [
          {"season": "films/Example", "media_type": "movie", "waiting_bytes": 60},
          {"season": "tv/Example/Season 1", "media_type": "tv", "waiting_bytes": 50}]}
        """.utf8)).leftOut
        let scope = MediaPage.Scope.unmeasured(items)
        let listing = MediaListing(model: MainWindowModel(client: client), kind: scope.kind)
        await listing.refresh()
        let library = listing.rows
        let rows = scope.rows(in: library)
        XCTAssertEqual(rows.map(\.id), items.map(\.prefix))
        XCTAssertEqual(rows.map(\.kind), [.movies, .tv])
        XCTAssertEqual(rows.map(\.name), ["A movie", "A show, Season 1"])
        XCTAssertEqual(rows.map(\.posterPrefix), [nil, "tv/Example"])
        XCTAssertEqual(MediaRow.unmeasured(items, library: []).map(\.kind), rows.map(\.kind))
        XCTAssertEqual(rows.map(\.state), [.readyToCompress, .needsYou])
        let legacy = items.map { KindsFacts.UnmeasuredItem(prefix: $0.prefix, mediaType: nil, waitingBytes: $0.waitingBytes) }
        for titles in [library, []] {
            XCTAssertEqual(MediaRow.unmeasured(legacy, library: titles).map(\.kind), rows.map(\.kind))
        }
    }

    @MainActor
    func testRingDescribesOnlyTheLibrariesItDraws() async throws {
        let (client, session) = Self.client()
        defer { session.invalidateAndCancel(); PartialLibraryServer.mode = .populated }
        PartialLibraryServer.mode = .complete
        let listing = MediaListing(model: MainWindowModel(client: client))
        await listing.refresh()
        let rows = listing.rows
        let library = SavingsLibrary(rows: rows, sizes: [:])
        let movies = try XCTUnwrap(library.groups.first { $0.unit == .movie })
        XCTAssertEqual(movies.slices.map(\.id), ["films/Example"])
        XCTAssertEqual(library.shows.map(\.id), ["tv/Example"])
        XCTAssertFalse(library.groups.flatMap(\.slices).contains { $0.id == "other/Example" })
        let overview = library.ringDescription(selected: nil)
        for group in library.groups { XCTAssertTrue(overview.contains(group.unit.ringDescription)) }
        let movieLibrary = SavingsLibrary(rows: MediaKind.movies.rows(in: rows), sizes: [:])
        let movieLegend = movieLibrary.ringDescription(selected: nil)
        XCTAssertTrue(movieLegend.contains(movies.unit.ringDescription))
        XCTAssertFalse(movieLegend.contains(SavingsGroup.SliceUnit.season.ringDescription))
        XCTAssertTrue(library.ringDescription(selected: library.shows.first).contains("A show"))
    }

    @MainActor
    func testSavingsUseAllThreeServerEstimatesAndKeepMissingCoverageHonest() async {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [PartialLibraryServer.self]
        let session = URLSession(configuration: config)
        defer { session.invalidateAndCancel(); PartialLibraryServer.mode = .populated }
        let client = MediaforceClient(baseURL: URL(string: "http://mediaforce.invalid")!, session: session)
        let listing = MediaListing(model: MainWindowModel(client: client))
        XCTAssertNil(listing.estimatedTotalSavedBytes(savedSoFar: 10))

        PartialLibraryServer.mode = .complete
        await listing.refresh()
        XCTAssertEqual(listing.estimatedTotalSavedBytes(savedSoFar: 10), 160)
        XCTAssertFalse(listing.estimateIsPartial)
        let complete = Self.estimateValue(listing)

        PartialLibraryServer.mode = .partial
        await listing.refresh()
        XCTAssertEqual(listing.estimatedTotalSavedBytes(savedSoFar: 10), 140)
        XCTAssertTrue(listing.estimateIsPartial)
        let partial = Self.estimateValue(listing)
        XCTAssertTrue(partial.contains(Words.size(140)))
        XCTAssertNotEqual(
            partial.replacingOccurrences(of: Words.size(140), with: ""),
            complete.replacingOccurrences(of: Words.size(160), with: ""),
            "A partial total must read differently from a complete one"
        )

        PartialLibraryServer.mode = .truncated
        await listing.refresh()
        XCTAssertEqual(listing.estimatedTotalSavedBytes(savedSoFar: 10), 140)
        XCTAssertTrue(listing.estimateIsPartial)
        XCTAssertTrue(listing.truncated)

        PartialLibraryServer.mode = .failing
        await listing.refresh()
        XCTAssertEqual(listing.estimatedTotalSavedBytes(savedSoFar: 10), 140)
        XCTAssertTrue(listing.estimateIsPartial)

        PartialLibraryServer.mode = .empty
        await listing.refresh()
        XCTAssertEqual(listing.estimatedTotalSavedBytes(savedSoFar: 10), 10)
        XCTAssertFalse(listing.estimateIsPartial)
        XCTAssertEqual(
            Self.estimateValue(listing).replacingOccurrences(of: Words.size(10), with: ""),
            complete.replacingOccurrences(of: Words.size(160), with: "")
        )
    }

    @MainActor
    private static func estimateValue(_ listing: MediaListing) -> String {
        Words.estimatedTotalSavingsValue(listing.estimatedTotalSavedBytes(savedSoFar: 10), partial: listing.estimateIsPartial)
    }

    @MainActor
    func testOneLibrarysListTotalsItsOwnEstimatesAndSaysWhenSomeAreMissing() async throws {
        let (client, session) = Self.client()
        defer { session.invalidateAndCancel(); PartialLibraryServer.mode = .populated }
        let listing = MediaListing(model: MainWindowModel(client: client), kind: .movies)

        PartialLibraryServer.mode = .complete
        await listing.refresh()
        XCTAssertEqual(listing.estimatedSavedBytes, 30)
        XCTAssertFalse(listing.estimateIsPartial, "Every movie has an estimate, so the Movies total is complete")

        PartialLibraryServer.mode = .populated
        await listing.refresh()
        XCTAssertNil(listing.estimatedSavedBytes, "A movie with no estimate leaves the Movies total unknown")
        XCTAssertTrue(listing.estimateIsPartial)
        XCTAssertEqual(Words.canSave(try XCTUnwrap(listing.rows.first)), Words.notKnownYet)
    }

    @MainActor
    func testVRAnd3DIsNeitherWaitingWorkNorAMissingEstimate() async throws {
        let (client, session) = Self.client()
        defer { session.invalidateAndCancel(); PartialLibraryServer.mode = .populated }
        PartialLibraryServer.mode = .viewOnlyOther
        let listing = MediaListing(model: MainWindowModel(client: client))
        await listing.refresh()
        XCTAssertEqual(listing.rows.filter { $0.kind == .other }.map(\.state), [.cannotCompressYet])
        XCTAssertFalse(listing.rows.contains { $0.kind == .other && $0.state == .readyToCompress })
        XCTAssertFalse(listing.estimateIsPartial, "Files Mediaforce can't compress yet need no estimate")
        XCTAssertEqual(listing.estimatedTotalSavedBytes(savedSoFar: 10), 140)

        let vr = MediaListing(model: listing.model, kind: .other)
        await vr.refresh()
        XCTAssertFalse(vr.canCompressAny, "VR & 3D shows no Can save total rather than a zero")
        XCTAssertEqual(Words.canSave(try XCTUnwrap(vr.rows.first)), "")
    }

    @MainActor
    private static func client(renderLoads: RenderLoads? = nil) -> (MediaforceClient, URLSession) {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [PartialLibraryServer.self]
        let session = URLSession(configuration: config)
        return (MediaforceClient(baseURL: URL(string: "http://mediaforce.invalid")!, session: session, renderLoads: renderLoads), session)
    }

    @MainActor
    func testCombinedLibraryKeepsMoviesWhenAnotherLibraryFails() async {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [PartialLibraryServer.self]
        let session = URLSession(configuration: config)
        defer { session.invalidateAndCancel() }
        let client = MediaforceClient(baseURL: URL(string: "http://mediaforce.invalid")!, session: session)
        let listing = MediaListing(model: MainWindowModel(client: client))
        await listing.refresh()
        XCTAssertEqual(listing.unavailable, [.tv])
        XCTAssertFalse(listing.hasLoaded(.tv))
        XCTAssertTrue(listing.hasLoaded(.movies))
        XCTAssertEqual(listing.rows.map(\.kind), [.movies])
        XCTAssertNil(listing.estimatedTotalSavedBytes(savedSoFar: 10))
        XCTAssertTrue(listing.estimateIsPartial)
    }

    @MainActor
    func testFailedRefreshRetainsRowsUntilASuccessfulEmptyResponse() async {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [PartialLibraryServer.self]
        let session = URLSession(configuration: config)
        defer { session.invalidateAndCancel(); PartialLibraryServer.mode = .populated }
        let client = MediaforceClient(baseURL: URL(string: "http://mediaforce.invalid")!, session: session)
        let listing = MediaListing(model: MainWindowModel(client: client), kind: .movies)
        await listing.refresh()
        let previous = listing.rows.map(\.id)
        XCTAssertFalse(previous.isEmpty)
        PartialLibraryServer.mode = .failing
        await listing.refresh()
        XCTAssertEqual(listing.rows.map(\.id), previous)
        XCTAssertEqual(listing.unavailable, [.movies])
        XCTAssertTrue(listing.hasLoaded(.movies))
        PartialLibraryServer.mode = .empty
        await listing.refresh()
        XCTAssertTrue(listing.rows.isEmpty)
        XCTAssertTrue(listing.unavailable.isEmpty)
        XCTAssertTrue(listing.hasLoaded(.movies))
    }

}

private final class PartialLibraryServer: URLProtocol, @unchecked Sendable {
    enum Mode { case populated, failing, empty, complete, partial, truncated, viewOnlyOther }
    nonisolated(unsafe) static var mode = Mode.populated
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        let body: String
        switch request.url?.path {
        case "/api/app/facts/library-tv" where Self.mode == .empty:
            body = "{\"shows\": []}"
        case "/api/app/facts/library-tv" where [.complete, .partial, .truncated, .viewOnlyOther].contains(Self.mode):
            body = """
            {"shows": [{"show_prefix": "tv/Example", "show": "A show", "season_count": 1, "episode_count": 1,
                        "bytes": 150, "estimated_saved_bytes": 100, "seasons": [{"prefix": "tv/Example/Season 1", "season": 1, "episode_count": 1, "bytes": 150, "needs_you": true}]}]}
            """
        case "/api/app/facts/library-movies":
            if Self.mode == .failing {
                client?.urlProtocol(self, didFailWithError: URLError(.cannotConnectToHost))
                return
            }
            if Self.mode == .empty {
                body = "{\"items\": []}"
                break
            }
            let estimate = Self.mode == .populated ? "null" : "30"
            body = """
            {"items": [{"prefix": "films/Example", "title": "A movie", "file_count": 1,
                         "bytes": 70, "state": "ready", "estimated_saved_bytes": \(estimate)}]}
            """
        case "/api/app/facts/library-other" where [.complete, .partial].contains(Self.mode):
            body = """
            {"items": [{"prefix": "other/Example", "title": "A folder", "file_count": 1,
                        "bytes": 50, "state": "ready", "estimated_saved_bytes": \(Self.mode == .partial ? "null" : "20")}], "truncated": false}
            """
        case "/api/app/facts/library-other" where Self.mode == .truncated: body = "{\"items\": [], \"truncated\": true}"
        case "/api/app/facts/library-other" where Self.mode == .viewOnlyOther:
            body = """
            {"items": [{"prefix": "other/VR", "title": "A VR folder", "file_count": 3,
                        "bytes": 90, "state": "view_only", "estimated_saved_bytes": null}], "truncated": false}
            """
        case "/api/app/facts/library-other": body = "{\"items\": [], \"truncated\": false}"
        default:
            client?.urlProtocol(self, didFailWithError: URLError(.cannotConnectToHost))
            return
        }
        let response = HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data(RenderFixtureServer.topic(body).utf8))
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}


@MainActor
extension MediaListing {
    func refresh() async {
        for kind in (kind == .everything ? MediaKind.libraries : [kind]) {
            await model.titles[kind]?.refresh(model.client, reconcile: false, retry: false).value
        }
    }
}

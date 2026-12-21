import Foundation
import XCTest
@testable import Mediaforce

@MainActor
final class StopFileTests: XCTestCase {
    nonisolated(unsafe) static var requests: [URLRequest] = []

    nonisolated private static let stillRunning = ActivityTests.running
    nonisolated private static let waitingAgain = ActivityTests.running
        .replacingOccurrences(of: #""run":"2026-10-31T14:00:00+00:00""#, with: #""run":"2026-10-31T14:05:00+00:00""#)

    private func model(_ respond: @escaping @Sendable (URLRequest) -> (Int, String)) -> MainWindowModel {
        Self.requests = []
        StubServer.respond = { request in
            StopFileTests.requests.append(request)
            let (status, body) = respond(request)
            StubServer.body = Data(body.utf8)
            return HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!
        }
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [StubServer.self]
        let model = MainWindowModel(client: MediaforceClient(baseURL: ServerConnection.localServer, session: URLSession(configuration: configuration)))
        return model
    }

    override func tearDown() {
        StubServer.respond = nil
        StubServer.body = Data("{}".utf8)
        super.tearDown()
    }

    nonisolated private static func body(_ request: URLRequest) -> [String: String]? {
        if let body = request.httpBody { return try? JSONDecoder().decode([String: String].self, from: body) }
        guard let stream = request.httpBodyStream else { return nil }
        stream.open()
        defer { stream.close() }
        var data = Data()
        var buffer = [UInt8](repeating: 0, count: 1024)
        while stream.hasBytesAvailable {
            let count = stream.read(&buffer, maxLength: buffer.count)
            guard count > 0 else { break }
            data.append(buffer, count: count)
        }
        return try? JSONDecoder().decode([String: String].self, from: data)
    }

    private var stopRequests: [URLRequest] { Self.requests.filter { $0.httpMethod == "POST" } }
    private var runningReads: Int { Self.requests.filter { $0.url?.path == "/api/app/facts/running" }.count }

    func testStopNamesTheOneRunAndStaysStoppingUntilTheStreamReportsItStopped() async throws {
        let model = model { request in
            switch request.url?.path {
            case "/api/encode-queue/running/job-4/stop": (200, #"{"ok": true}"#)
            case "/api/app/facts/running":
                StopFileTests.requests.filter { $0.url?.path == "/api/app/facts/running" }.count < 2
                    ? (200, #"{"instance":"fixture","revision":1,"facts":\#(StopFileTests.stillRunning)}"#)
                    : (200, #"{"instance":"fixture","revision":2,"facts":\#(StopFileTests.waitingAgain)}"#)
            default: (200, MainWindowTests.facts)
            }
        }

        await model.stop("job-4", run: "2026-10-31T14:00:00+00:00")

        XCTAssertEqual(stopRequests.map(\.url?.path), ["/api/encode-queue/running/job-4/stop"])
        let body = try XCTUnwrap(stopRequests.first.flatMap(StopFileTests.body))
        XCTAssertEqual(body["run"], "2026-10-31T14:00:00+00:00")
        XCTAssertEqual(runningReads, 1)
        XCTAssertEqual(model.stopping, ["job-4"])
        model.receiveChanges(AppChange(instance: "fixture", topic: "running", revision: 2, revisions: nil))
        for _ in 0..<100 where model.stopping.contains("job-4") {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertEqual(runningReads, 2)
        XCTAssertEqual(model.stopping, [])
        XCTAssertNil(model.notice)
        XCTAssertEqual(model.running.facts?.on("mini").first?.run, "2026-10-31T14:05:00+00:00")
    }

    func testComputerReadersShareOneReadAndIgnoreAnUnopenedForecast() async throws {
        let model = model { request in
            guard request.url?.path == "/api/app/facts/computers" else { return (500, "") }
            let revision = StopFileTests.requests.count
            return (200, #"{"instance":"fixture","revision":\#(revision),"facts":\#(ComputerFixTests.payload)}"#)
        }
        let list = Task { await model.follow(model.computers) }
        let totals = Task { await model.follow(model.computers) }
        defer {
            list.cancel()
            totals.cancel()
        }
        for _ in 0..<100 where model.computers.facts == nil { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertNotNil(model.computers.facts)
        XCTAssertEqual(Self.requests.map(\.url?.path), ["/api/app/facts/computers"])

        model.receiveChanges(AppChange(instance: "fixture", topic: "forecast", revision: 2, revisions: nil))
        let previous = model.computers.lastHeard
        model.receiveChanges(AppChange(instance: "fixture", topic: "computers", revision: 2, revisions: nil))
        for _ in 0..<100 where model.computers.lastHeard == previous { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertNotEqual(model.computers.lastHeard, previous)
        XCTAssertEqual(Self.requests.map(\.url?.path), Array(repeating: "/api/app/facts/computers", count: 2))

        list.cancel()
        totals.cancel()
        await list.value
        await totals.value
        model.receiveChanges(AppChange(instance: "fixture", topic: "computers", revision: 3, revisions: nil))
        model.receiveChanges(AppChange(instance: "next-engine", topic: "computers", revision: 1, revisions: ["computers": 1]))
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertEqual(Self.requests.count, 2)
    }

    func testEachRefusalSaysWhyNothingWasStopped() async {
        for (code, message) in [("not_running", "That file isn't running anymore."),
                                ("started_again", "That file already started again."),
                                ("finishing", "That file is already finishing.")] {
            let model = model { request in
                request.httpMethod == "POST" ? (409, #"{"ok": false, "code": "\#(code)"}"#) : (200, MainWindowTests.facts)
            }

            await model.stop("job-4", run: "2026-10-31T14:00:00+00:00")

            XCTAssertEqual(model.notice?.message, message, code)
            XCTAssertEqual(model.stopping, [])
            XCTAssertEqual(runningReads, 0)
        }
    }

    func testAStopWithNoAnswerSaysSo() async {
        let model = model { _ in (500, "") }

        await model.stop("job-4", run: "2026-10-31T14:00:00+00:00")

        XCTAssertEqual(model.notice?.title, ActionNotice.unanswered.title)
        XCTAssertEqual(model.stopping, [])
    }

    func testOnlyAFileHalfDoneOrMoreAsksFirst() {
        XCTAssertFalse(StopFileButton.asksFirst(nil))
        XCTAssertFalse(StopFileButton.asksFirst(0.49))
        XCTAssertTrue(StopFileButton.asksFirst(0.5))
    }

    func testARunningFileOnAComputerCarriesTheJobItsStopNames() throws {
        let running = #"{"id": "job-9", "run": "2026-11-13T17:00:00+00:00", "prefix": "tv/Show/Season 1", "show_prefix": "tv/Show", "show": "Show", "season": 1, "episode": 4}"#
        let finished = #"{"prefix": "tv/Show/Season 1", "show_prefix": "tv/Show", "show": "Show", "season": 1, "episode": 3}"#
        let file = try JSONDecoder.mediaforce.decode(ComputersFacts.File.self, from: Data(running.utf8))
        XCTAssertEqual([file.job, file.run], ["job-9", "2026-11-13T17:00:00+00:00"])
        XCTAssertNil(try JSONDecoder.mediaforce.decode(ComputersFacts.File.self, from: Data(finished.utf8)).job)
    }
}

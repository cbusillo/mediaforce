import Foundation
import XCTest
@testable import Mediaforce

final class SampleTests: XCTestCase {
    static func facts(state: String = "ready_to_compare", action: String? = "review_sample", choices: String = #"[{"key": "smaller", "target_bytes": 220300000}]"#) -> String {
        """
        {"prefix": "tv/Lucifer/Season 2", "show_prefix": "tv/Lucifer", "show": "Lucifer", "season_folder": "Season 2",
         "season": 2, "state": "\(state)", "action": \(action.map { "\"\($0)\"" } ?? "null"), "failure": null,
         "moments": [{"at_seconds": 600.0, "original": {"url": "/review-media/Lucifer S2/source.mp4", "moment_bytes": 9000000},
                      "sample": {"url": "/review-media/Lucifer S2/preview.mp4", "moment_bytes": 700000}}],
         "episode_bytes": 3853264012, "estimated_episode_bytes": 296440462, "season_bytes": 60000000000,
         "season_episode_count": 16, "goal_bytes": 293736333, "size_status": "over_target", "draft_hash": "draft-1",
         "balance_choices": [{"key": "reference", "label": "Preserve the reference", "detail": "Keep detail within the goal.", "selected": false}, {"key": "balanced", "label": "Balance size and detail", "detail": "Use a balanced sample.", "selected": true}], "size_choices": \(choices)}
        """
    }

    private func decode(_ json: String) throws -> SampleFacts {
        try JSONDecoder.mediaforce.decode(SampleFacts.self, from: Data(json.utf8))
    }

    func testFactsDecodeFromServerShape() throws {
        let facts = try decode(Self.facts())
        XCTAssertEqual(facts.moments.first?.sample.momentBytes, 700_000)
        XCTAssertEqual(facts.sizeChoices.map(\.key), ["smaller"])
        XCTAssertEqual(facts.balanceChoices.map(\.label), ["Preserve the reference", "Balance size and detail"])
        XCTAssertEqual(facts.balanceChoices.first(where: \.selected)?.key, "balanced")
        XCTAssertEqual(facts.estimatedSavedBytes, 60_000_000_000 - 296_440_462 * 16)
        XCTAssertFalse(facts.isInProgress)
        XCTAssertTrue(facts.canChooseBalance)
    }

    func testPlaybackOnlyClipsKeepPlayingWithoutASizeLabel() throws {
        let old = Self.facts().replacingOccurrences(of: "moment_bytes", with: "size_bytes")
        let moment = try XCTUnwrap(decode(old).moments.first)
        XCTAssertNil(Words.clipSize(moment.original))
        XCTAssertNil(Words.clipSize(moment.sample))
    }

    func testAKindsFirstSampleQuestionReadsAsThatQuestionOnTheSeasonsSample() throws {
        let following = try decode(Self.facts(state: "waiting_for_kind", action: nil))
        let asked = try decode(Self.facts(state: "waiting_for_kind", action: "choose_size"))
        XCTAssertEqual(asked.actions, [.chooseSize])
        XCTAssertNotEqual(Words.sampleHeadline(asked), Words.sampleHeadline(following))
        let blocked = try decode(Self.facts(state: "waiting_for_kind", action: "make_sample"))
        XCTAssertEqual(blocked.actions.first, .makeSample)
        XCTAssertNotEqual(Words.sampleHeadline(blocked), Words.sampleHeadline(following))
        XCTAssertNotEqual(Words.workAction(.chooseSize), Words.workAction(.openSample))
    }

    func testServerPreparationKeepsTheSamplePageWatchingAfterTheRequestTimesOut() throws {
        let facts = try decode(Self.facts(state: "preparing_sample", action: nil))
        XCTAssertTrue(facts.isInProgress)
        XCTAssertFalse(facts.actions.contains(.makeSample))
        XCTAssertEqual(Words.sampleHeadline(facts), Words.preparingSample)
    }

    func testEachStateShowsOnlyItsActions() throws {
        XCTAssertEqual(try decode(Self.facts()).actions, [.approve, .makeAgain, .tryAnotherSize])
        XCTAssertEqual(try decode(Self.facts(state: "needs_help", action: "retry_sample", choices: "[]")).actions, [.makeSample])
        XCTAssertEqual(try decode(Self.facts(state: "needs_help", action: "choose_size")).actions, [.chooseSize])
        XCTAssertEqual(try decode(Self.facts(state: "making_test", action: nil)).actions, [.openSample])
        XCTAssertFalse(try decode(Self.facts(state: "making_test", action: nil)).canChooseBalance)
        XCTAssertEqual(try decode(Self.facts(state: "sample_waiting", action: nil)).actions, [.openSample])
        XCTAssertEqual(try decode(Self.facts(state: "making_season", action: nil)).actions, [])
        XCTAssertTrue(try decode(Self.facts(state: "sample_waiting", action: nil)).isInProgress)
        XCTAssertTrue(try decode(Self.facts(state: "making_season", action: nil)).isInProgress)
        XCTAssertFalse(try decode(Self.facts(state: "finished", action: nil)).isInProgress)
        XCTAssertEqual(try decode(Self.facts(state: "ready_to_make", action: "queue_encode")).actions, [.startCompressing])
        let laterStages: [(String, String?, SampleFacts.Action)] = [
            ("needs_help", "review_files", .reviewFiles), ("needs_help", "retry_encode", .retryUnfinished), ("ready_to_check", "validate_outputs", .checkFiles),
            ("ready_to_finish", "promote_outputs", .replaceOriginals), ("motion_held", "decide_motion", .decideMotion),
        ]
        let noNativeStep: [(String, String?)] = [
            ("finish_blocked", nil), ("ready_to_check", nil), ("ready_to_finish", nil), ("needs_help", "check_computer"),
        ]
        let makeSampleHeadline = Words.sampleHeadline(try decode(Self.facts(state: "needs_help", action: "make_sample")))
        for (state, action, expected) in laterStages.map({ ($0.0, $0.1, [$0.2]) }) + noNativeStep.map({ ($0.0, $0.1, []) }) {
            let facts = try decode(Self.facts(state: state, action: action))
            XCTAssertEqual(facts.actions, expected, state)
            XCTAssertNotEqual(Words.sampleHeadline(facts), makeSampleHeadline, state)
            if let first = expected.first { XCTAssertTrue(SampleFacts.seasonPageActions.contains(first)) }
        }
    }

    func testCoverageDescribesOnlyASavedSampleWhileNotMakingAnother() throws {
        let summary = "Tested 1 of 106 files. Not yet tested: Season 3, H.264 video."
        let data = Data(Self.facts().utf8)
        var payload = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        payload["coverage_summary"] = summary
        let recorded = try JSONDecoder.mediaforce.decode(SampleFacts.self, from: JSONSerialization.data(withJSONObject: payload))
        XCTAssertEqual(Words.sampleCoverage(recorded), summary)
        XCTAssertEqual(Words.sampleCoverage(try decode(Self.facts())), Words.sampleCoverageUnknown)
        payload["coverage_summary"] = NSNull()
        let unrecorded = try JSONDecoder.mediaforce.decode(SampleFacts.self, from: JSONSerialization.data(withJSONObject: payload))
        XCTAssertEqual(Words.sampleCoverage(unrecorded), Words.sampleCoverageUnknown)
        for state in SampleFacts.sampleMakingStates {
            payload["state"] = state
            let running = try JSONDecoder.mediaforce.decode(SampleFacts.self, from: JSONSerialization.data(withJSONObject: payload))
            XCTAssertNil(Words.sampleCoverage(running))
        }
        payload["state"] = "needs_test"
        payload["draft_hash"] = NSNull()
        let notMade = try JSONDecoder.mediaforce.decode(SampleFacts.self, from: JSONSerialization.data(withJSONObject: payload))
        XCTAssertNil(Words.sampleCoverage(notMade))
    }

    func testWaitingSampleShowsTheStorageReasonOnItsOwnAndKindPages() throws {
        let reason = "Waiting for shared storage."
        var payload = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(Self.facts(state: "sample_waiting", action: nil).utf8)) as? [String: Any])
        payload["wait_detail"] = reason
        let facts = try JSONDecoder.mediaforce.decode(SampleFacts.self, from: JSONSerialization.data(withJSONObject: payload))
        XCTAssertEqual(Words.sampleHeadline(facts), reason)
        XCTAssertTrue(Words.sampleHeadline(facts, namesSeason: true, now: Date()).contains(reason))
    }

    func testBlockedMeasuringShowsItsSavedReasonWithoutApprovalActions() throws {
        var payload = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(Self.facts(state: "waiting_for_measurement", action: nil).utf8)) as? [String: Any])
        payload["wait_detail"] = "Measuring is blocked. The original measurements disagree."
        let facts = try JSONDecoder.mediaforce.decode(SampleFacts.self, from: JSONSerialization.data(withJSONObject: payload))
        XCTAssertEqual(Words.sampleHeadline(facts), facts.waitDetail)
        XCTAssertTrue(facts.actions.isEmpty)
    }

    func testAnApprovalHoldsOnlyForTheSampleTheOwnerWatched() throws {
        let watched = try decode(Self.facts())
        let approval = SampleApproval(reviewedDraftHash: try XCTUnwrap(watched.draftHash))
        XCTAssertTrue(approval.stillReviewed(watched))
        let replaced = try decode(Self.facts().replacingOccurrences(of: #""draft-1""#, with: #""draft-2""#))
        XCTAssertFalse(approval.stillReviewed(replaced))
        XCTAssertFalse(approval.stillReviewed(nil))
    }

    func testKindApprovalNamesItsScopeAndExpiresWhenRepresentationChanges() throws {
        let scopedJSON = Self.facts().replacingOccurrences(of: #""draft_hash""#, with: #""approval_kind": "live_action", "draft_hash""#)
        let scoped = try decode(scopedJSON)
        let kind = try XCTUnwrap(scoped.approvalKind)
        let approval = SampleApproval(reviewedDraftHash: "draft-1", scope: kind)
        XCTAssertTrue(approval.stillReviewed(scoped))
        let noLongerRepresentative = try decode(Self.facts())
        XCTAssertFalse(approval.stillReviewed(noLongerRepresentative))
        XCTAssertEqual(approval.changeNotice(noLongerRepresentative), .approvalScopeChanged)
        XCTAssertNotEqual(Words.sampleApproval(scope: kind), Words.sampleApproval(scope: "season"))
        XCTAssertTrue(Words.sampleApproval(scope: kind).contains(Words.kindName(kind)))
        XCTAssertNotEqual(Words.sampleHeadline(scoped), Words.sampleHeadline(try decode(Self.facts())))
        XCTAssertTrue(SampleApproval(reviewedDraftHash: "draft-1").stillReviewed(scoped))
    }

    func testEveryStateHasItsOwnHeadlineAndOnlyKnownGuardsAsk() throws {
        let states = ["waiting_for_measurement", "making_test", "sample_waiting", "ready_to_compare", "needs_test", "ready_to_make", "making_season", "finished"]
        let headlines = try states.map { Words.sampleHeadline(try decode(Self.facts(state: $0))) }
        XCTAssertEqual(Set(headlines).count, states.count)
        XCTAssertFalse(headlines.contains(Words.sampleHeadline(try decode(Self.facts(state: "a state the app does not know")))))
        XCTAssertNotNil(Words.sampleConfirmation("confirm_high_impact"))
        XCTAssertNotNil(Words.sampleConfirmation("confirm_size_tradeoff"))
        XCTAssertNil(Words.sampleConfirmation("refused"))
    }

    func testAKindsPageNamesTheSeasonAndARunningSampleSaysWhenItShouldBeReady() throws {
        let running = try decode(Self.facts(state: "making_test", action: nil).replacingOccurrences(
            of: #""size_choices""#, with: #""ready_in_seconds": 1500, "size_choices""#))
        let now = try XCTUnwrap(ISO8601DateFormatter().date(from: "2026-10-26T23:07:00Z"))
        let named = Words.sampleHeadline(running, namesSeason: true, now: now)
        XCTAssertTrue(named.contains("Lucifer") && named.contains("Season 2"))
        // Ready in 25 minutes, rounded up to the next five.
        let readyBy = try XCTUnwrap(ISO8601DateFormatter().date(from: "2026-10-26T23:35:00Z"))
        XCTAssertTrue(named.hasSuffix("\(readyBy.formatted(date: .omitted, time: .shortened))."), named)
        XCTAssertTrue(Words.sampleHeadline(running, namesSeason: false, now: now).contains(readyBy.formatted(date: .omitted, time: .shortened)))
        // Without enough finished samples to tell, there is no time.
        let unknown = try decode(Self.facts(state: "making_test", action: nil))
        XCTAssertFalse(Words.sampleHeadline(unknown, namesSeason: true, now: now).contains("Ready"))
        let ready = try decode(Self.facts())
        XCTAssertNotEqual(Words.sampleHeadline(ready, namesSeason: true, now: now), Words.sampleHeadline(ready))
        XCTAssertTrue(Words.sampleHeadline(ready, namesSeason: true, now: now).contains("Lucifer"))
    }

    func testMomentTimesReadAsClockTimes() {
        XCTAssertEqual(Words.momentTime(605), "10:05")
    }
}

final class SampleClientTests: XCTestCase {
    nonisolated(unsafe) static var requests: [URLRequest] = []

    private func client(status: Int, body: String) -> MediaforceClient {
        StubServer.body = Data(body.utf8)
        StubServer.respond = { request in
            SampleClientTests.requests.append(request)
            return HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!
        }
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [StubServer.self]
        return MediaforceClient(baseURL: ServerConnection.localServer, session: URLSession(configuration: configuration))
    }

    override func setUp() {
        super.setUp()
        Self.requests = []
    }

    override func tearDown() {
        StubServer.respond = nil
        StubServer.body = Data("{}".utf8)
        super.tearDown()
    }

    func testExtraRemovalPreviewsTheSelectedFileAndAddBesideUsesItsOwnAction() async throws {
        let movie = try JSONDecoder.mediaforce.decode(ItemFacts.self, from: Data(RenderFixtureServer.extrasOnlyMovie.utf8))
        let file = try XCTUnwrap(movie.files.first)
        let service = client(status: 200, body: #"{"ok":true}"#)
        _ = try await service.answer(.replaceDamaged(nil), in: movie.prefix, for: file)
        let preview = try XCTUnwrap(StubServerBody.json(try XCTUnwrap(Self.requests.last)))
        XCTAssertEqual(preview["preview"] as? Bool, true)
        XCTAssertEqual(preview["confirmed"] as? Bool, false)
        XCTAssertEqual(preview["remove_extra"] as? Bool, true)
        XCTAssertEqual(preview["fingerprint"] as? String, try XCTUnwrap(file.extraFingerprint))
        _ = try await service.answer(.addBeside, in: movie.prefix, for: file)
        let beside = try XCTUnwrap(Self.requests.last)
        XCTAssertNotEqual(beside.url, Self.requests.first?.url)
        XCTAssertEqual(StubServerBody.json(beside)?["search_only"] as? Bool, false)
        _ = try await service.answer(.searchMovie, in: movie.prefix, for: file)
        let search = try XCTUnwrap(Self.requests.last)
        XCTAssertEqual(search.url, beside.url)
        XCTAssertEqual(StubServerBody.json(search)?["search_only"] as? Bool, true)
    }

    func testARefusedApprovalIsAnAnswerNotAFailure() async throws {
        let result = try await client(status: 409, body: #"{"ok": false, "code": "confirm_size_tradeoff"}"#)
            .approveSample("tv/Lucifer/Season 2", confirm: ["high_impact"], draftHash: "draft-1", scope: "live_action")
        XCTAssertEqual(result.code, "confirm_size_tradeoff")
        let request = try XCTUnwrap(Self.requests.first)
        XCTAssertEqual(request.httpMethod, "POST")
        XCTAssertEqual(request.url?.path(percentEncoded: false), "/api/app/samples/tv/Lucifer/Season 2/approve")
        let sent = try XCTUnwrap(StubServerBody.json(request))
        XCTAssertEqual(sent["confirm"] as? [String], ["high_impact"])
        XCTAssertEqual(sent["reviewed_draft_hash"] as? String, "draft-1")
        XCTAssertEqual(sent["approval_scope"] as? String, "live_action")
    }

    func testSamplePageShowsWhyMakingApprovingOrCompressingStopped() {
        let reason = "The file is being checked. Try again when the check finishes."
        var choices = SampleChoices()
        let refused = SampleActionResult(ok: false, code: "refused", compressing: nil, message: reason, kindCode: nil, reason: nil)
        XCTAssertEqual(choices.made(refused, facts: nil)?.message, reason)
        XCTAssertEqual(choices.compressed(refused, facts: nil)?.message, reason)
        let saved = SampleActionResult(ok: true, code: nil, compressing: false, message: reason, kindCode: nil, reason: nil)
        XCTAssertEqual(choices.compressed(saved, facts: nil)?.message, reason)
    }

    func testAChangedKindAfterSavingNamesThePartialApprovalEvenIfCompressionStarted() throws {
        for (compressing, reason) in [(true, "free_space_reserve"), (false, "free_space_reserve"), (false, "confirm_compression_goal")] {
            let body = """
                {"ok": true, "compressing": \(compressing), "reason": "\(reason)", "kind_code": "sample_changed"}
                """
            let result = try JSONDecoder.mediaforce.decode(SampleActionResult.self, from: Data(body.utf8))
            let notice = try XCTUnwrap(Words.sampleResult(result))
            XCTAssertTrue(notice.message.hasPrefix(Words.kindRefusal("sample_changed")))
            XCTAssertNotEqual(notice.title, ActionNotice.sampleRefused.title)
            if !compressing {
                let queueNotice = result.needsChoice ? ActionNotice.compressNeedsChoice : .approvedNotCompressing
                XCTAssertTrue(notice.message.contains(queueNotice.message))
            }
        }
    }

    func testOnlyAReasonThatNeedsAChoiceIsSaidAsOne() async throws {
        let needsChoice = try await client(status: 200, body: #"{"ok": true, "compressing": false, "reason": "confirm_compression_goal"}"#)
            .compressSeason("tv/Lucifer/Season 2")
        XCTAssertTrue(needsChoice.needsChoice)
        let waiting = try await client(status: 200, body: #"{"ok": true, "compressing": false, "reason": "free_space_reserve"}"#)
            .compressSeason("tv/Lucifer/Season 2")
        XCTAssertFalse(waiting.needsChoice)
    }

    @MainActor
    func testPreparingASampleIsVisibleUntilTheServerAnswers() async {
        let prefix = "tv/Example/Season 1"
        let model = MainWindowModel(client: client(status: 200, body: #"{"ok":true}"#))
        let started = expectation(description: "Make reached the server")
        let reply = DispatchSemaphore(value: 0)
        StubServer.respond = { request in
            started.fulfill()
            guard reply.wait(timeout: .now() + 5) == .success else { throw URLError(.timedOut) }
            return HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!
        }
        let making = Task { await model.makeSample(prefix) }
        await fulfillment(of: [started], timeout: 5)
        XCTAssertTrue(model.preparingSamples.contains(prefix))
        reply.signal()
        let result = await making.value
        XCTAssertEqual(result?.ok, true)
        XCTAssertFalse(model.preparingSamples.contains(prefix))
    }

    @MainActor
    func testSamplePreparationShowsTheRefusalAndDistinguishesAnUnconfirmedTimeout() async {
        let reason = "The sample computer is outside its work window."
        let model = MainWindowModel(client: client(status: 409, body: #"{"ok":false,"code":"refused","message":"\#(reason)"}"#))
        let refused = await model.makeSample("tv/Example/Season 1")
        XCTAssertNil(refused)
        XCTAssertEqual(model.notice?.message, reason)
        StubServer.respond = { _ in throw URLError(.timedOut) }
        let unanswered = await model.makeSample("tv/Example/Season 1")
        XCTAssertNil(unanswered)
        XCTAssertEqual(model.notice, .sampleStartTimedOut)
        XCTAssertTrue(model.preparingSamples.isEmpty)
    }

    func testAServerErrorOnAnActionThrows() async {
        do {
            _ = try await client(status: 500, body: "").makeSample("tv/Lucifer/Season 2", size: nil, balance: "balanced")
            XCTFail("a server error must throw")
        } catch {}
    }

    func testMakingASampleSendsTheChosenSizeBalanceAndHeight() async throws {
        _ = try await client(status: 200, body: #"{"ok": true}"#)
            .makeSample("tv/Lucifer/Season 2", size: "smaller", balance: "reference", keepFullHeight: true)
        let sent = try XCTUnwrap(StubServerBody.json(try XCTUnwrap(Self.requests.first)))
        XCTAssertEqual(sent["size"] as? String, "smaller")
        XCTAssertEqual(sent["balance"] as? String, "reference")
        XCTAssertEqual(sent["keep_full_height"] as? Bool, true)
    }

    func testA4KSeasonSendsOnlyAHeightTheOwnerChangedAndForgetsItOnceMade() throws {
        func decode(_ json: String) throws -> SampleFacts { try JSONDecoder.mediaforce.decode(SampleFacts.self, from: Data(json.utf8)) }
        let fourK = try decode(SampleTests.facts().replacingOccurrences(
            of: #""draft_hash""#, with: #""picture": {"source_height": 2160, "limit": 1080, "keeps_full_height": false}, "draft_hash""#))
        var choices = SampleChoices()
        XCTAssertNil(choices.picture(in: fourK))
        choices.keepFullHeight = false
        XCTAssertNil(choices.picture(in: fourK))
        choices.keepFullHeight = true
        XCTAssertEqual(choices.picture(in: fourK), true)
        XCTAssertNil(choices.picture(in: try decode(SampleTests.facts())))
        _ = choices.made(SampleActionResult(ok: true, code: nil, compressing: nil, kindCode: nil, reason: nil), facts: fourK)
        XCTAssertNil(choices.picture(in: fourK))
    }

    func testSizeConfirmationsOpenChoicesAndUnchangedFailedRetriesKeepTheirRequest() async throws {
        let facts = try JSONDecoder.mediaforce.decode(SampleFacts.self, from: Data(SampleTests.facts().utf8))
        for reason in SampleActionResult.choiceReasons {
            let response = "{\"ok\": true, \"compressing\": false, \"reason\": \"\(reason)\"}"
            let client = client(status: 200, body: response)
            let result = try await client.compressSeason(facts.prefix)
            var choices = SampleChoices()
            XCTAssertEqual(choices.compressed(result, facts: facts), .compressNeedsChoice)
            XCTAssertTrue(choices.askingSize)
            choices.selectedBalance = "reference"
            let size = try XCTUnwrap(facts.sizeChoices.first).key
            let made = try await self.client(status: 200, body: #"{"ok": true}"#)
                .makeSample(facts.prefix, size: size, balance: choices.balance(in: facts))
            let request = try XCTUnwrap(StubServerBody.json(try XCTUnwrap(Self.requests.last)))
            XCTAssertEqual(request["size"] as? String, size)
            XCTAssertNil(choices.made(made, facts: facts))
            XCTAssertFalse(choices.askingSize)
            XCTAssertNil(choices.selectedBalance)
        }
        let unselected = try JSONDecoder.mediaforce.decode(SampleFacts.self, from: Data(SampleTests.facts()
            .replacingOccurrences(of: #""selected": true"#, with: #""selected": false"#).utf8))
        XCTAssertEqual(SampleChoices(selectedBalance: "balanced").balance(in: unselected), "balanced")
        var choices = SampleChoices(selectedBalance: facts.balanceChoices.first(where: \.selected)?.key)
        _ = try await client(status: 200, body: #"{"ok": true}"#)
            .makeSample(facts.prefix, size: nil, balance: choices.balance(in: facts))
        let retry = try XCTUnwrap(StubServerBody.json(try XCTUnwrap(Self.requests.last)))
        XCTAssertTrue(retry["size"] is NSNull)
        XCTAssertTrue(retry["balance"] is NSNull)
        let refused = try JSONDecoder.mediaforce.decode(SampleActionResult.self, from: Data(#"{"ok": false, "code": "choose_size"}"#.utf8))
        XCTAssertNil(choices.made(refused, facts: facts))
        XCTAssertTrue(choices.askingSize)
        XCTAssertNotNil(choices.selectedBalance)
    }

    func testReviewClipsLoadFromTheServer() {
        let url = client(status: 200, body: "{}").reviewMedia("/review-media/Lucifer S2/preview.mp4")
        XCTAssertEqual(url, ServerConnection.localServer.appending(path: "review-media/Lucifer S2/preview.mp4"))
    }
}

enum StubServerBody {
    static func json(_ request: URLRequest) -> [String: Any]? {
        guard let data = request.httpBody ?? request.httpBodyStream.map(read) else { return nil }
        return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
    }

    private static func read(_ stream: InputStream) -> Data {
        stream.open()
        defer { stream.close() }
        var data = Data()
        var buffer = [UInt8](repeating: 0, count: 4096)
        while stream.hasBytesAvailable {
            let count = stream.read(&buffer, maxLength: buffer.count)
            guard count > 0 else { break }
            data.append(buffer, count: count)
        }
        return data
    }
}

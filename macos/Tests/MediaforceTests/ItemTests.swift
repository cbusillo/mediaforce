import Foundation
import XCTest
@testable import Mediaforce

final class ItemTests: XCTestCase {
    private func facts(_ files: [String], sound: String = "null", airing: String = "null") throws -> ItemFacts {
        let json = #"""
        {"prefix": "tv/Futurama/Season 2", "domain": "tv", "kind": "tv_season", "title": "Futurama · Season 2",
         "show": "Futurama", "show_prefix": "tv/Futurama", "season": 2, "season_folder": "Season 2",
         "parent_prefix": "tv/Futurama", "files": [\#(files.joined(separator: ","))],
         "sound": \#(sound), "still_airing": \#(airing)}
        """#
        return try JSONDecoder.mediaforce.decode(ItemFacts.self, from: Data(json.utf8))
    }

    private func file(_ id: Int, stage: String, bytes: Int64, original: Int64? = nil, backup: Bool = false,
                      validation: String? = nil, kept: String? = nil, question: String = "null",
                      waitReason: String = "null", additionalWaitReasons: String = "[]", held: String = "null", heldReason: String? = nil) -> String {
        let quoted = { (value: String?) in value.map { #""\#($0)""# } ?? "null" }
        return #"""
        {"library_item_id": \#(id), "rel_path": "tv/Futurama/Season 2/Futurama.S02E0\#(id).mkv",
         "name": "Futurama.S02E0\#(id).mkv", "episode": \#(id), "stage": "\#(stage)", "validation": \#(quoted(validation)),
         "wait_reason": \#(waitReason), "additional_wait_reasons": \#(additionalWaitReasons),
         "kept_reason": \#(quoted(kept)), "held_reason": \#(quoted(heldReason)), "percent_complete": null, "size_question": \#(question),
         "bytes": \#(bytes), "original_bytes": \#(original.map(String.init) ?? "null"), "original_backup": \#(backup),
         "held_copy": \#(held)}
        """#
    }

    func testTheSummaryCountsWhatIsDoneKeptAndWaiting() throws {
        let season = try facts([
            file(1, stage: "published", bytes: 135, original: 271, backup: true),
            file(2, stage: "published", bytes: 136, original: 270),
            file(3, stage: "kept_original", bytes: 500, kept: "put_back"),
            file(7, stage: "needs_you", bytes: 232, validation: "failed"),
        ])

        XCTAssertEqual(Words.itemTitle(season), "Season 2")
        XCTAssertEqual(Words.itemSummary(season), "2 episodes compressed, 1 kept original, 1 waiting for you.")
        XCTAssertEqual(season.originalBytes, 271 + 270 + 500 + 232)
        XCTAssertEqual(season.waiting.map(\.libraryItemId), [7])
    }

    func testAnUnverifiedOriginalWithoutAComparisonDoesNotOpenAnEmptyPlayer() throws {
        let season = try facts([
            file(1, stage: "needs_you", bytes: 500, waitReason: #"{"code":"no_quality_safe_candidate"}"#),
            file(2, stage: "published", bytes: 200, original: 500),
        ])
        XCTAssertFalse(season.files[0].opensPlayerAutomatically)
        XCTAssertTrue(season.files[1].opensPlayerAutomatically)
    }

    @MainActor
    func testSizeSearchOffersALargerGoalOnlyForTheIdentifiedHealthyFile() throws {
        let season = try facts([file(14, stage: "needs_you", bytes: 500, waitReason: #"{"code":"no_quality_safe_candidate","size_search_job":"job-14","larger_goal_bytes":350}"#)])
        var episode = season.files[0]
        episode.replaceFingerprint = "original"
        episode.pictureCheck = .init(state: "checked", stopsAt: nil, duration: nil)
        let healthy = NeedsYouItem.fileAsk(episode, season: season.prefix)
        guard case .file(.keepOriginal, _, _) = healthy.answers.first?.action,
              case .file(.allowLarger, _, let retry) = healthy.answers.last?.action else {
            return XCTFail("A healthy file should offer keeping the original or a larger goal.")
        }
        XCTAssertEqual(retry.relPath, episode.relPath)
        episode.pictureCheck = nil
        XCTAssertEqual(NeedsYouItem.fileAsk(episode, season: season.prefix).answers.map(\.title), healthy.answers.map(\.title))
        let job = episode.waitReason?.sizeSearchJob
        episode.waitReason?.sizeSearchJob = nil
        XCTAssertFalse(episode.canAnswerSizeSearch)
        episode.waitReason?.sizeSearchJob = job
        episode.pictureCheck = .init(state: "unavailable", stopsAt: nil, duration: nil)
        let unchecked = NeedsYouItem.fileAsk(episode, season: season.prefix)
        XCTAssertEqual(unchecked.answers.map(\.title), healthy.answers.map(\.title))
        XCTAssertNotEqual(unchecked.line, healthy.line)
        episode.pictureCheck = .init(state: "damaged", stopsAt: 25, duration: 60)
        let broken = NeedsYouItem.fileAsk(episode, season: season.prefix)
        XCTAssertEqual(broken.answers.map(\.title), [Words.replacementAction(nil)])
        XCTAssertTrue(broken.line.contains("appears to be broken"))
    }

    @MainActor
    func testReturnedDamagedFileOpensReplacementFromNeedsYouWithoutPlayback() throws {
        let season = try facts([file(13, stage: "needs_you", bytes: 500)])
        var damaged = season.files[0]
        damaged.replaceFingerprint = "original"
        damaged.pictureCheck = .init(state: "checking", stopsAt: nil, duration: nil)
        XCTAssertTrue(damaged.canPlayOriginal)
        XCTAssertFalse(damaged.leadsWithReplacement)
        damaged.pictureCheck = nil
        damaged.replacement = "returned_damaged"
        XCTAssertFalse(damaged.canPlayOriginal)
        let ask = NeedsYouItem.fileAsk(damaged, season: season.prefix)
        XCTAssertNil(ask.look)
        guard case .open(.item(season.prefix, file: damaged.id)) = ask.answers.first?.action else {
            return XCTFail("Needs you should open the selected damaged file.")
        }
        XCTAssertEqual(ask.answers.first?.title, "Replace…")
    }

    func testEachFileSaysWhyInPlainWords() throws {
        let season = try facts([
            file(3, stage: "kept_original", bytes: 500, kept: "put_back"),
            file(7, stage: "needs_you", bytes: 232, validation: "failed"),
        ])

        XCTAssertEqual(Words.fileState(season.files[0]), "Kept original: you put the original back")
        XCTAssertEqual(Words.fileState(season.files[1]), "Didn't pass its check")
        XCTAssertTrue(Words.waitingReason(season.files[1]).hasPrefix("The compressed copy didn't pass its check"))
    }

    func testAutomaticallyKeptOriginalsSayWhyWithoutAskingForAnotherDecision() throws {
        let reasons = ["check_failed", "over_size"]
        let season = try facts(reasons.enumerated().map { index, reason in
            file(index + 1, stage: "kept_original", bytes: 500, validation: "failed", kept: reason)
        })

        XCTAssertTrue(season.waiting.isEmpty)
        for (file, reason) in zip(season.files, reasons) {
            XCTAssertNotEqual(Words.keptReason("motion_\(reason)"), Words.keptReason(""))
            XCTAssertTrue(Words.fileState(file).contains(Words.keptReason("motion_\(reason)")))
        }
    }

    func testReviewFilesSelectsAWaitingFileWhileKeepingAnExplicitSelection() throws {
        let season = try facts([
            file(1, stage: "published", bytes: 100, original: 700, backup: true),
            file(2, stage: "kept_original", bytes: 500, kept: "check_failed"),
            file(3, stage: "needs_you", bytes: 900, validation: "size_held"),
        ])

        XCTAssertEqual(season.selectedFile(nil)?.id, season.waiting.first?.id)
        XCTAssertEqual(season.selectedFile(1)?.id, 1)
        XCTAssertEqual(season.selectedFile(999)?.id, season.waiting.first?.id)
        let finished = try facts([file(1, stage: "published", bytes: 100, original: 700, backup: true)])
        XCTAssertEqual(finished.selectedFile(nil)?.id, finished.files.first?.id)
    }

    func testAHeldCopyPlaysAgainstTheFileAsItIsUntilItIsGone() throws {
        let season = try facts([
            file(1, stage: "needs_you", bytes: 3_500_000_000, validation: "size_held", held: #"{"bytes": 162000000, "present": true}"#),
            file(2, stage: "needs_you", bytes: 3_500_000_000, validation: "size_held", held: #"{"bytes": 162000000, "present": false}"#),
            file(3, stage: "published", bytes: 100, original: 700, backup: true),
            file(4, stage: "waiting", bytes: 900),
        ])
        let sides = season.files.map(\.playerSides)

        XCTAssertEqual(sides.map(\.shown), [.compressed, .original, .compressed, .original])
        XCTAssertEqual(sides.map(\.comparedWith), [.original, nil, .original, nil])
        XCTAssertTrue(Words.playerCaption(season.files[0], comparing: true).contains(Words.size(162_000_000)))
    }

    func testAnAutomaticRetryDoesNotOfferAnEmptyFileReview() throws {
        let retrying = try facts([file(1, stage: "waiting", bytes: 900, validation: "failed")])
        let waiting = try facts([file(1, stage: "needs_you", bytes: 900, validation: "size_held")])
        let actions: [SampleFacts.Action] = [.reviewFiles, .retryUnfinished]

        XCTAssertEqual(retrying.workActions(actions), [.retryUnfinished])
        XCTAssertEqual(waiting.workActions(actions), actions)
    }

    func testMovieQueueKeepsTheRefusalVisibleWhileWaitingForAComputer() throws {
        let approved = try JSONDecoder.mediaforce.decode(SampleFacts.self, from: Data(SampleTests.facts(state: "ready_to_make").utf8))
        let message = "Not enough free space."
        let busy = ItemFacts.MovieQueue(waits: ["computer_capacity"], refusal: nil)
        let refused = ItemFacts.MovieQueue(waits: busy.waits, refusal: .init(code: nil, message: message, measurable: nil))
        let status = Words.movieQueueStatus(approved, queue: refused)
        XCTAssertTrue(status.contains(message))
        XCTAssertTrue(status.contains(Words.movieQueueStatus(approved, queue: busy)))
        let storageWaits = [true, false].map { measured in
            Words.movieQueueStatus(approved, queue: .init(waits: [], refusal: .init(code: "free_space_reserve", message: nil, measurable: measured)))
        }
        XCTAssertNotEqual(storageWaits.first, storageWaits.last)
    }

    func testMoviePageDistinguishesExcludedFilesAndSizeLimits() throws {
        let page = try facts([
            file(1, stage: "held", bytes: 1),
            file(2, stage: "held", bytes: 1, heldReason: "movie_extra"),
            file(3, stage: "held", bytes: 1, heldReason: "movie_uncertain"),
            file(4, stage: "needs_you", bytes: 1, waitReason: #"{"code":"settings_block"}"#),
            file(5, stage: "needs_you", bytes: 1, waitReason: #"{"code":"target_lower_bound_exceeds_source_relative_cap"}"#),
            file(6, stage: "needs_you", bytes: 1, waitReason: #"{"code":"source_relative_cap_consumed_by_non_video_budget"}"#),
        ])
        XCTAssertEqual(Set(page.files.prefix(3).map(Words.fileState)).count, 3)
        XCTAssertEqual(Set(page.waiting.map(Words.waitingReason)).count, 3)
    }

    func testEachWaitSaysWhyInPlainWords() throws {
        let notMadeAgain = { (blockers: String) in #"{"code": "not_made_again", "blockers": [\#(blockers)]}"# }
        let season = try facts([
            file(1, stage: "needs_you", bytes: 1),
            file(2, stage: "needs_you", bytes: 1, waitReason: #"{"code": "something_new"}"#),
            file(3, stage: "needs_you", bytes: 1, waitReason: #"{"code": "stopped"}"#),
            file(4, stage: "needs_you", bytes: 1, waitReason: #"{"code": "storage_io"}"#),
            file(5, stage: "needs_you", bytes: 1, waitReason: #"{"code": "restart_stopped", "computer": "Attic Mini"}"#),
            file(6, stage: "needs_you", bytes: 1, waitReason: notMadeAgain("")),
            file(7, stage: "needs_you", bytes: 1, waitReason: notMadeAgain(#""approval_missing""#)),
            file(8, stage: "needs_you", bytes: 1, waitReason: notMadeAgain(#""original_unreachable""#)),
            file(9, stage: "needs_you", bytes: 1, waitReason: notMadeAgain(#""approval_missing", "original_unreachable""#)),
        ])
        let label = season.files.map(Words.fileState)
        let reason = season.files.map(Words.waitingReason)

        XCTAssertFalse((label + reason).contains(where: \.isEmpty))
        // A reason this app does not know yet reads like a file with no reason at all.
        XCTAssertEqual(label[1], label[0])
        XCTAssertEqual(reason[1], reason[0])
        for known in 2...5 {
            XCTAssertNotEqual(label[known], label[0])
            XCTAssertNotEqual(reason[known], reason[0])
        }
        XCTAssertNotEqual(reason[2], reason[3])
        XCTAssertTrue(reason[4].contains("Attic Mini"))
        // Each blocker shows in the sentence, so two blockers read unlike either one alone or none.
        XCTAssertEqual(Set(reason[5...8]).count, 4)
    }

    func testAFileHeldForAnUnconfirmedStopNamesTheComputerToCheck() throws {
        let computer = "Attic Mini"
        let season = try facts([
            file(1, stage: "needs_you", bytes: 1, waitReason: #"{"code": "needs_review"}"#),
            file(2, stage: "needs_you", bytes: 1, waitReason: #"{"code": "containment_unproven", "computer": "\#(computer)"}"#),
            file(3, stage: "needs_you", bytes: 1, waitReason: #"{"code": "unknown"}"#),
        ])
        let reason = season.files.map(Words.waitingReason)

        XCTAssertTrue(reason[1].contains(computer))
        XCTAssertNotEqual(Words.fileState(season.files[1]), Words.fileState(season.files[0]))
        XCTAssertEqual(Set(reason).count, 3)
    }

    func testOnlyTheFileHeldForAnUnconfirmedStopCanBeTriedAgainAfterAWarningNamingItsComputer() throws {
        let computer = "Attic Mini"
        let season = try facts([
            file(1, stage: "needs_you", bytes: 1, waitReason: #"{"code": "needs_review"}"#),
            file(2, stage: "needs_you", bytes: 1, waitReason: #"{"code": "containment_unproven", "computer": "\#(computer)"}"#),
            file(3, stage: "needs_you", bytes: 1, waitReason: #"{"code": "restart_stopped", "computer": "\#(computer)"}"#),
            file(4, stage: "needs_you", bytes: 1, waitReason: #"{"code": "containment_unproven"}"#),
            file(5, stage: "needs_you", bytes: 1, validation: "size_held", waitReason: #"{"code": "needs_review"}"#,
                 additionalWaitReasons: #"[{"code": "containment_unproven", "computer": "\#(computer)"}]"#),
        ])

        XCTAssertEqual(season.files.filter(\.heldForUnconfirmedStop).map(\.libraryItemId), [2, 4, 5])
        XCTAssertTrue(Words.releaseHoldWarning(season.files[4]).contains(computer))
        let held = season.files[1]
        XCTAssertTrue(Words.releaseHoldWarning(held).contains(computer))
        XCTAssertTrue(Words.releaseHoldQuestion(held).contains(Words.fileName(held)))
        XCTAssertTrue(Words.releaseHoldButton(held).contains(Words.fileName(held)))
        XCTAssertNotEqual(Words.releaseHoldWarning(season.files[3]), Words.releaseHoldWarning(held))
        XCTAssertNotEqual(Words.actionRefusal("not_held", nil), Words.actionRefusal(nil, nil))
    }

    func testStoppedPublishingSaysWhyItNeedsAttention() throws {
        let season = try facts([
            file(1, stage: "needs_you", bytes: 100, waitReason: #"{"code": "publish_failed"}"#),
            file(2, stage: "needs_you", bytes: 100, waitReason: #"{"code": "publish_unsafe"}"#),
            file(3, stage: "needs_you", bytes: 100),
        ])

        XCTAssertEqual(season.waiting.map(\.libraryItemId), [1, 2, 3])
        XCTAssertEqual(Set(season.files.map(Words.fileState)).count, 3)
        XCTAssertEqual(Set(season.files.map(Words.waitingReason)).count, 3)
    }

    func testScheduledWorkWaitsWithoutAskingForAttention() throws {
        let season = try facts([
            file(1, stage: "waiting", bytes: 100, waitReason: #"{"code": "controller_work_window"}"#),
            file(2, stage: "waiting", bytes: 100,
                 additionalWaitReasons: #"[{"code": "controller_work_disabled"}]"#),
        ])

        XCTAssertEqual(season.waiting.map(\.libraryItemId), [2])
        XCTAssertFalse(season.files[0].needsYou)
        XCTAssertNotEqual(Words.fileState(season.files[0]), Words.fileState(season.files[1]))
        XCTAssertFalse(Words.waitingReason(season.files[0]).isEmpty)
    }

    func testASizeQuestionNamesBothSizes() throws {
        let question = #"{"job_id": "job-7", "rel_path": "x", "goal_bytes": 300000000, "smallest_quality_safe_bytes": 420000000, "reason": "quality_needs_more"}"#
        let season = try facts([file(7, stage: "needs_you", bytes: 900, question: question)])
        let waiting = try XCTUnwrap(season.waiting.first)

        XCTAssertEqual(waiting.sizeQuestion?.jobId, "job-7")
        XCTAssertEqual(Words.fileState(waiting), "Needs more than its size goal")
        XCTAssertEqual(Words.waitingReason(waiting), "To look right it needs 420 MB, more than its 300 MB goal.")
        XCTAssertEqual(Words.allowLarger(try XCTUnwrap(waiting.sizeQuestion)), "Allow 420 MB")
    }

    func testAdditionalHoldsKeepCurrentWorkAndSizeChoicesVisible() throws {
        let computer = "Review Mini"
        let oldHold = #"[{"code": "restart_stopped", "computer": "\#(computer)"}]"#
        let question = #"{"job_id": "current-question", "rel_path": "x", "goal_bytes": 300000000, "smallest_quality_safe_bytes": 420000000}"#
        let baseline = try facts([
            file(1, stage: "compressing", bytes: 900),
            file(2, stage: "needs_you", bytes: 900, question: question),
        ])
        let held = try facts([
            file(1, stage: "compressing", bytes: 900, additionalWaitReasons: oldHold),
            file(2, stage: "needs_you", bytes: 900, question: question, additionalWaitReasons: oldHold),
        ])

        XCTAssertEqual(held.waiting.map(\.libraryItemId), held.files.map(\.libraryItemId))
        XCTAssertEqual(Words.fileState(held.files[0]), Words.fileState(baseline.files[0]))
        XCTAssertEqual(held.files[1].sizeQuestion?.jobId, baseline.files[1].sizeQuestion?.jobId)
        XCTAssertTrue(Words.waitingReason(held.files[0]).contains(computer))
        XCTAssertTrue(Words.waitingReason(held.files[1]).contains(Words.waitingReason(baseline.files[1])))
        XCTAssertTrue(Words.waitingReason(held.files[1]).contains(computer))
    }

    func testTheShowChoicesDecodeForTheSettingsSection() throws {
        let season = try facts(
            [file(1, stage: "published", bytes: 1)],
            sound: #"{"show_prefix": "tv/Futurama", "current": "speech_stereo", "options": ["keep_surround", "speech_stereo"]}"#,
            airing: #"{"series_prefix": "tv/Futurama", "mode": "auto", "airing": false}"#
        )

        XCTAssertEqual(season.sound?.options.map(Words.soundName), ["Film", "Speech-heavy"])
        let airing = try XCTUnwrap(season.stillAiring)
        XCTAssertEqual(airing.seriesPrefix, "tv/Futurama")
        XCTAssertEqual(airing.airing, false)
    }

    func testANotificationOpensThePageItIsAbout() {
        for place in [Place.item("tv/Futurama/Season 2"), .sample("tv/The Expanse/Season 3"), .library, .spaceSaved, .computer("mini"), .computer(nil)] {
            XCTAssertEqual(Place(notificationValue: place.notificationValue), place)
        }
        // Notifications sent before Computers moved into Settings still open the Computers page.
        XCTAssertEqual(Place(notificationValue: "computers"), .computer(nil))
        XCTAssertNil(Place(notificationValue: "web:/folders/tv"))
    }
}

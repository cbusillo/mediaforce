import Foundation

enum Words {
    static let needsYou = "Needs you"
    static let updateRolledBack = "Mediaforce went back to the previous version after the update failed its checks."
    static let updated = "Mediaforce updated itself between files and is running again."
    static let updateWaitingForQuietTime = "Mediaforce installs this update between files."
    static let updateServerUnavailable = "Mediaforce can't update because its background service isn't set up on this Mac."
    static let checkForUpdates = "Check for Updates…"
    static let upToDate = "You're up to date."

    static func updateWillInstall(version: String) -> String {
        "Mediaforce \(version) will install between files."
    }

    static func updateCheckFailed(_ problem: String) -> String {
        "Mediaforce couldn't check for updates. \(problem)"
    }

    static func updateNeedsYou(_ problem: String) -> String {
        "Mediaforce couldn't finish an update on its own and needs you: \(problem)"
    }

    static func updateKeepsFailing(version: String?, _ problem: String) -> String {
        let reason = problem.hasSuffix(".") ? String(problem.dropLast()) : problem
        return "\(version.map { "Mediaforce \($0)" } ?? "An update") couldn't get ready to install: \(reason). It keeps trying."
    }

    static func updateFailedBefore(build: String) -> String {
        "Version \(build) didn't start correctly on this Mac, so Mediaforce went back to the earlier version and waits for a newer one."
    }
    static let library = "Library"
    static let activity = "Activity"

    static func folderName(_ prefix: String) -> String {
        prefix.split(separator: "/").last.map(String.init) ?? prefix
    }

    static func sampleTitle(_ season: String) -> String {
        "\(sample): \(season)"
    }

    static func backTitle(_ place: Place) -> String {
        switch place {
        case .library: library
        case .mediaKind(let kind, _): kind == .everything ? library : mediaKind(kind)
        case .activity: activity
        case .needsYou: needsYou
        case .spaceSaved, .originalBackups: spaceSaved
        case .media: "Browse all"
        case .kind(let code): kindName(code)
        case .notMeasured: notMeasuredTitle
        case .item(let prefix, _): folderName(prefix)
        case .sample(let prefix): sampleTitle(folderName(prefix))
        case .computer: computers
        }
    }

    static func libraryReadFailure(_ kind: MediaKind, hasPrevious: Bool) -> String {
        let state = hasPrevious ? "list may be out of date" : "didn't load"
        return "\(mediaKind(kind)) \(state). Retrying."
    }

    static func size(_ bytes: Int64) -> String {
        let value = Double(bytes)
        if value >= 1e12 { return (value / 1e12).formatted(.number.precision(.fractionLength(2))) + " TB" }
        if value >= 1e9 { return (value / 1e9).formatted(.number.precision(.fractionLength(0))) + " GB" }
        if value >= 1e6 { return (value / 1e6).formatted(.number.precision(.fractionLength(0))) + " MB" }
        return (value / 1e3).formatted(.number.precision(.fractionLength(0))) + " KB"
    }

    static func season(_ show: String, _ season: Int?) -> String {
        guard let season else { return show }
        return "\(show), Season \(season)"
    }

    /// A season's page title and subtitle: the season, then its show. A show sampled whole is named alone.
    static func seasonTitle(_ show: String, _ season: Int?) -> (season: String, show: String) {
        guard let season else { return (show, "") }
        return ("Season \(season)", show)
    }

    static func computerState(_ code: String) -> String {
        switch code {
        case "ready": "Ready"
        case "busy": "Compressing"
        case "finishing_file": "Finishing this file, then waiting for its work window"
        case "schedule_disabled": "Work is turned off for this computer"
        case "checking": "Checking this computer"
        case "outside_schedule": "Waiting for its work window"
        case "too_little_time": "Not enough time left in this window for the waiting files"
        case "cooling_down": "Resting after repeated failures"
        case "not_encoding": "Makes samples only"
        case "controller_storage_unavailable": "Waiting for shared storage"
        case "controller_media_access": "Check access to the media folder"
        case "storage_unreachable": "Can't reach shared storage"
        case "password_needed": "Needs its password once"
        case "away": "Away. Picks up work when it returns"
        case "reconnecting": "Reconnecting automatically"
        case "unreachable_long": "Has been off the network for a long time"
        case "recovery_required": "Needs its storage checked"
        case "unreachable": "Can't reach it. Is it on and awake?"
        case "remote_login_off": "Needs Remote Login turned on"
        case "identity_changed": "Its identity changed"
        case "new_name": "Needs to be confirmed"
        case "not_found": "Can't find it on the network"
        case "no_address": "Has no address"
        case "python_missing": "Needs Python 3"
        case "unreadable_reply": "Its reply couldn't be read"
        default: "Not ready"
        }
    }

    static let computerNotHeardFrom = "Not checked yet"
    static let details = "Details"
    static let checkAgain = "Check Again"
    static let startMediaforce = "Start Mediaforce"
    static let restartMediaforce = "Restart Mediaforce"
    static let restartQuestion = "Restart Mediaforce?"
    static let restartMessage = "Anything being compressed or sampled right now is interrupted."
    static let settingsDidNotLoad = "Mediaforce is running, but these settings didn't load."

    static func serverHeadline(_ situation: ServerSituation) -> String {
        switch situation {
        case .slow: "Waiting for Mediaforce"
        case .checking: "Looking for Mediaforce on this Mac…"
        case .notSetUp: "Mediaforce isn't set up on this Mac"
        case .notRunning: "Mediaforce isn't running"
        case .inTrouble: "Mediaforce is having trouble"
        }
    }

    static func serverSentence(_ situation: ServerSituation) -> String {
        switch situation {
        case .slow: "Your library is taking longer than usual to load."
        case .checking: "This only takes a moment."
        case .notSetUp: "Mediaforce itself runs in the background on the Mac that holds your library. Open this app on that Mac."
        case .notRunning: "It usually starts when you log in. Start it now, and this window fills in as soon as it answers."
        case .inTrouble: "It answered, but not properly, so this window can't show your library. It often clears by itself; if not, restarting it usually helps."
        }
    }

    static func serverLastHeard(_ situation: ServerSituation, _ lastHeard: Date?) -> String {
        if situation == .notSetUp { return "This Mac has never been set up to run Mediaforce." }
        guard let lastHeard else { return "Checking again every 30 seconds." }
        let day = Calendar.current.isDateInToday(lastHeard) ? "today" : lastHeard.formatted(date: .abbreviated, time: .omitted)
        return "Last heard from Mediaforce \(day) at \(lastHeard.formatted(date: .omitted, time: .shortened)). Checking again every 30 seconds."
    }

    /// What failed and when, for the Details disclosure.
    static func serverDetails(problem: ServerProblem?, refusal: String?) -> String {
        var lines: [String] = []
        if let problem {
            let what = switch problem.kind {
            case .readingLibrary: "Mediaforce was still reading your library"
            case .noAnswer: "Mediaforce didn't answer"
            case .errorReply: "Mediaforce answered with an error"
            case .unreadableReply: "Mediaforce's answer couldn't be read, which can happen when the app and Mediaforce are different versions"
            }
            lines.append("\(what) at \(problem.at.formatted(date: .omitted, time: .standard)).")
        }
        if let refusal {
            lines.append("macOS refused to start it: \(refusal.isEmpty ? "no reason given" : refusal)")
        }
        return lines.isEmpty ? "Nothing more is known yet." : lines.joined(separator: "\n")
    }
    static let openInSettings = "Open in Settings › Computers"
    static let accountPassword = "Account password"
    static let workWindowsItem = "Work windows"

    static func accountPasswordPrompt(_ name: String) -> String {
        "Password for \(name.isEmpty ? "this computer" : name)"
    }

    static func computerAction(_ action: ComputerAction, needsPassword: Bool) -> String {
        switch action {
        case .checkAgain: "Check Again"
        case .start: "Start It"
        case .setUp: needsPassword ? "Set Up" : "Set Up Again"
        case .trustAgain: "Trust It Again"
        }
    }

    /// What to do about a computer's state, in plain words; nil when there is nothing to do.
    static func computerFixHelp(_ state: String) -> String? {
        switch state {
        case "unreachable": "Make sure it is on and awake, then check again. Start It wakes it when Mediaforce knows how."
        case "not_found", "new_name": "Mediaforce checks it again and says what it finds."
        case "storage_unreachable": "Set it up again to reconnect it to the shared storage. Nothing on it is removed."
        case "unreadable_reply", "python_missing": "Set it up again. Mediaforce puts back what it needs there."
        case "password_needed": "Enter its account password once. Mediaforce uses it to set the computer up and doesn't keep it."
        case "identity_changed": "Its identity changed, which happens after a reinstall. If this is the same computer, trust it again."
        case "remote_login_off": "On that Mac, turn on Remote Login in System Settings › General › Sharing, then check again."
        case "no_address": "Give it an address below and save."
        case "cooling_down": "It failed several times in a row. Mediaforce tries it again by itself after a rest."
        default: nil
        }
    }

    static func sampleState(_ sample: MainWindowFacts.Sample) -> String {
        seasonState(sample.state, sample.action)
    }

    static func seasonState(_ state: String?, _ action: String?) -> String {
        switch (state, action) {
        case ("ready_to_compare", _): "Sample ready"
        case ("needs_help", "choose_size"): "Needs a size decision"
        case ("needs_help", "retry_encode"): "Compressing stopped"
        case ("needs_help", "check_computer"): "Needs a computer checked"
        case ("needs_help", "review_files"): "Some files need you"
        case ("needs_help", _): "Sample needs making again"
        case ("ready_to_make", _): "Approved"
        case ("needs_test", _): "Needs sample"
        case ("waiting_for_measurement", _): "Waiting for measuring"
        case ("waiting_for_kind", _): "Waiting for its kind"
        case ("sample_waiting", _): "Sample waiting"
        case ("making_test", _): "Making sample"
        case ("making_season", _): "Compressing"
        case ("motion_held", "decide_motion"): "Needs a motion decision"
        case ("motion_held", _): "Stays original"
        case ("ready_to_check", _): "Ready to check"
        case ("finish_blocked", _): "Not ready to replace"
        case ("ready_to_finish", _): "Ready to replace"
        case ("finished", _): "Finished"
        case ("no_work", _): "Nothing to compress"
        default: "Waiting"
        }
    }

    static func sampleAction(_ action: String?) -> String? {
        switch action {
        case "review_sample": watchSample
        case "make_sample", "retry_sample": makeSample
        case "choose_size": chooseSize
        default: nil
        }
    }

    static let chooseSize = "Choose size"

    static func eventKind(_ kind: String) -> String {
        switch kind {
        case "promotion_completed": "replaced"
        case "validation_completed": "checked"
        case "encoding_completed": "compressed"
        case "encoding_failed": "couldn't be compressed"
        case "encoding_stopped": "stopped"
        default: "changed"
        }
    }
}

extension Words {
    static func workHeadline(_ facts: MainWindowFacts) -> String {
        let work = facts.work
        if work.pausedByOwner { return "Paused" }
        if work.stopReasons.contains("storage_unavailable") { return "Paused: this Mac can't see the media library" }
        if work.stopReasons.contains("no_computer_ready") { return "Waiting for a computer" }
        if work.runningCount > 0 { return "Compressing" }
        if work.waitingCount > 0 { return "Waiting to start" }
        if !work.originalCheckWaitReasons.isEmpty { return "Waiting to check new originals" }
        if work.checksPaused { return checksPausedHeadline }
        return Attention.waitingOnYou(facts) > 0 ? "Waiting for you" : "All caught up"
    }

    static func workExplanation(_ facts: MainWindowFacts) -> String? {
        let work = facts.work
        var sentences: [String] = []
        if work.pausedByOwner {
            sentences.append("Nothing new starts until you resume. Work already running finishes first.")
        }
        if work.checksPaused {
            let whose = work.pausedCheckSeasons.count == 1 ? "Its" : "Their"
            sentences.append("\(checksPaused(work)) \(whose) files wait until you resume.")
        }
        if work.stopReasons.contains("storage_unavailable") {
            sentences.append(work.pausedByOwner
                ? "Shared storage isn't connected either; Mediaforce keeps checking by itself."
                : "Shared storage isn't connected, so nothing is being compressed. Mediaforce keeps checking by itself and carries on when it's back.")
        }
        if work.stopReasons.contains("no_computer_ready") {
            sentences.append("Work is waiting and no computer can take it right now. See Computers for why.")
        }
        sentences.append(contentsOf: work.originalCheckWaitReasons)
        if work.runningCount == 0, work.waitingCount == 0, !facts.samples.waitingOnYou.isEmpty {
            sentences.append("Nothing is being compressed.")
        }
        let waiting = Attention.waitingOnYou(facts)
        if waiting > 0 {
            sentences.append("\(needsYouCount(waiting)) in Needs you.")
        }
        return sentences.isEmpty ? nil : sentences.joined(separator: " ")
    }

    /// The button that goes with a waiting item, named for where it opens.
    static func waitingAction(_ place: Place?) -> String {
        switch place {
        case .kind: "Review kind"
        case .sample: "Open sample"
        case .computer: "Open computer"
        case .spaceSaved: "Review original backups"
        default: "Open"
        }
    }

    static func staleNotice(_ connection: ServerState, lastHeard: Date?) -> String {
        let since = lastHeard.map { " Showing what it reported at \($0.formatted(date: .omitted, time: .shortened))." } ?? ""
        if connection == .slow { return "Mediaforce is taking longer than usual to answer.\(since)" }
        return connection == .failing
            ? "Mediaforce isn't answering properly.\(since)"
            : "Can't reach Mediaforce on this Mac.\(since)"
    }

    private static let noSmallerSize = "Mediaforce couldn’t find a smaller size that keeps the picture looking right."
    private static let fileAppearsBroken = "The original file appears to be broken."

    static func sampleFailure(_ code: String?) -> String? {
        switch code {
        case "arithmetic_infeasible", "bound_exhausted", "quality_conflict":
            "It can't reach the size goal at good quality."
        case "goal_too_small": "The size goal is too small for this sample."
        case "size_under_target", "size_over_target", "size_unverified": "The sample came out the wrong size."
        case "no_access": "Mediaforce couldn't open the source files."
        case "sample_budget_unusable": "These settings leave no usable video size for a comparison. Review the size and sound settings before making another sample."
        case "no_quality_safe_candidate": noSmallerSize
        case "missing_clips": "Mediaforce couldn’t make a playable comparison. Check the original or the size goal before trying again."
        case "restarted": "It was interrupted by a restart."
        case "stopped": "It was stopped."
        case "containment_unproven":
            "Mediaforce couldn't confirm a computer finished the picture check. Once it's idle, try that file again."
        default: recordedStop(code)
        }
    }

    /// Why a run stopped, as the run recorded it; the same sentence on the file and on its season.
    private static func recordedStop(_ code: String?) -> String? {
        switch code {
        case "unknown": "It stopped on an error Mediaforce didn't recognize, even after several tries."
        case "controller_database_busy": "Mediaforce was too busy to keep track of it, so it stopped."
        case "storage_io": "It had trouble reading or writing the media files."
        case "controller_storage_unavailable", "controller_media_access": "Mediaforce couldn't reach the storage it's on."
        case "host_unavailable": "The computer compressing it became unavailable."
        case "ssh_transport": "Mediaforce couldn't connect to the computer compressing it."
        case "host_configuration": "The computer compressing it has a setup problem."
        case "host_scratch": "The computer compressing it had trouble with its work folder."
        case "stale_lease": "The computer compressing it stopped reporting in."
        case "worker_restart": "Mediaforce restarted while compressing it."
        case "remote_quality_timeout": "Checking its picture took too long on a computer."
        case "unreadable_output": "The compressed copy couldn't be read."
        case "output_not_visible": "This Mac couldn't see the finished copy."
        case "target_size_needs_review": "The finished copy didn't pass the size check."
        default: nil
        }
    }

    static func waitingReason(_ sample: MainWindowFacts.Sample, _ facts: MainWindowFacts) -> String? {
        var reasons = facts.keptOriginal.held.first(where: { $0.prefix == sample.prefix })?.reasons.map(holdReason) ?? []
        let work = facts.work
        if work.pausedByOwner { reasons.append("until you resume") }
        if work.stopReasons.contains("storage_unavailable") { reasons.append("until storage is back") }
        if work.stopReasons.contains("no_computer_ready") { reasons.append("for a free computer") }
        return reasons.isEmpty ? nil : "Waits: " + reasons.joined(separator: ", ")
    }

    static func event(_ event: MainWindowFacts.Event) -> String {
        if let name = event.displayName { return "\(name) \(eventKind(event.kind))" }
        if let show = event.season?.show, let episode = episodeCode(event.relPath) {
            return "\(show) \(episode) \(eventKind(event.kind))"
        }
        let subject = event.season.map { season($0.show, $0.season) } ?? fileName(event.relPath)
        return "\(subject) \(eventKind(event.kind))"
    }

    static func eventSentence(_ event: MainWindowFacts.Event) -> String {
        let saved = event.bytesSaved.map { " Saved \(size($0))." } ?? ""
        return "\(self.event(event)).\(saved)"
    }

    static func moment(_ iso: String) -> String {
        guard let date = parse(iso) else { return "" }
        return date.formatted(.dateTime.month(.abbreviated).day().hour().minute())
    }

    static func day(_ iso: String?) -> String {
        guard let iso, let date = parse(iso) else { return "" }
        return date.formatted(.dateTime.month(.abbreviated).day())
    }

    static func computerSymbol(_ computer: MainWindowFacts.Computer) -> String {
        let name = (computer.name ?? "").lowercased()
        if computer.platform == "linux" || name.contains("linux") { return "server.rack" }
        if name.contains("mbp") || name.contains("macbook") { return "laptopcomputer" }
        if name.contains("mini") { return "macmini" }
        if name.contains("studio") { return "macstudio" }
        return "desktopcomputer"
    }

    private static func parse(_ iso: String) -> Date? {
        try? Date(iso, strategy: .iso8601)
    }

    static func fileName(_ relPath: String) -> String {
        URL(fileURLWithPath: relPath).deletingPathExtension().lastPathComponent
    }

    private static func episodeCode(_ relPath: String) -> String? {
        guard let match = relPath.firstMatch(of: /[Ss]\d{1,2}[Ee]\d{1,3}/) else { return nil }
        return String(match.output).uppercased()
    }
}

extension Words {
    static func pauseHelp(_ work: MainWindowFacts.Work) -> String {
        if work.stopReasons.contains("storage_unavailable") {
            return "Work is stopped until shared storage is back, then it carries on by itself. Pause to keep it stopped even then."
        }
        return "Stop starting new work on every computer. Work already running finishes first."
    }
}

extension Words {
    static func count(_ count: Int, _ noun: String) -> String {
        "\(count.formatted()) \(noun)\(count == 1 ? "" : "s")"
    }

    static func keptReason(_ code: String) -> String {
        switch code {
        case "motion_mixed": "mixed film and video motion"
        case "motion_partly_interlaced": "partly interlaced"
        case "motion_unclear": "motion pattern unclear"
        case "motion_title": "you chose to leave this title as it is"
        case "motion_put_back": "you put the original back"
        case "motion_check_failed": "its compressed copy kept failing its check"
        case "motion_over_size": "its compressed copy came out over the size you allow"
        default: "kept by you"
        }
    }

    static func finishedNotice(_ season: MainWindowFacts.FinishedSeason, keptReasons: [String]) -> String {
        if season.kind != .tv {
            return season.keptEntirelyOriginal ? "The file was kept original." : "\(size(season.bytesSaved)) saved."
        }
        if season.keptEntirelyOriginal {
            var reasons: [String] = []
            for reason in keptReasons.map(keptReason) where !reasons.contains(reason) {
                reasons.append(reason)
            }
            guard !reasons.isEmpty else { return "Every episode was kept original." }
            return "Every episode was kept original: \(reasons.joined(separator: ", "))."
        }
        let kept = season.keptOriginalCount > 0 ? " \(count(season.keptOriginalCount, "episode")) kept original." : ""
        return "\(count(season.episodeCount, "episode")) compressed, checked and replaced.\(kept) \(size(season.bytesSaved)) saved."
    }

    static func finishedSaved(_ season: MainWindowFacts.FinishedSeason) -> String {
        season.keptEntirelyOriginal ? keptOriginal : "\(size(season.bytesSaved)) saved"
    }

    static func finishedSummary(_ season: MainWindowFacts.FinishedSeason) -> String {
        let name = Words.season(season.show, season.season)
        if season.kind != .tv { return "\(name): \(finishedSaved(season))" }
        if season.keptEntirelyOriginal { return "\(name): every episode kept original" }
        let kept = season.keptOriginalCount > 0 ? ", \(season.keptOriginalCount) kept original" : ""
        return "\(name): \(count(season.episodeCount, "episode")) replaced\(kept), \(size(season.bytesSaved)) saved"
    }

    static let keptOriginal = "Kept original"

    static func holdReason(_ code: String) -> String {
        switch code {
        case "current_season": "still airing"
        case "recent_acquisition": "added recently"
        case "content_age_unknown": "age not known yet"
        case "season_identity_conflict": "season number doesn't match"
        case "motion_pattern": "waiting for a motion decision"
        default: "waiting"
        }
    }
}

extension Words {
    static let watchSample = "Watch sample"
    static let watchApprovedSample = "Watch approved sample"
    static let approveOnlySeason = "Approve this sample only"

    static func sampleApproval(scope: String) -> String {
        scope == "season" ? approveSample : "Approve \(kindName(scope))"
    }

    static func sampleResult(_ result: SampleActionResult) -> ActionNotice? {
        if let code = result.kindCode {
            var notice = ActionNotice.kindNotExtended(code)
            if result.compressing != true {
                let queue = (result.needsChoice ? ActionNotice.compressNeedsChoice : .approvedNotCompressing).explained(by: result.message)
                notice = ActionNotice(title: notice.title, message: notice.message + " " + queue.message)
            }
            return notice
        }
        if result.compressing == true { return nil }
        return (result.needsChoice ? ActionNotice.compressNeedsChoice : .approvedNotCompressing).explained(by: result.message)
    }

    static let approveSample = "Approve and start compressing"
    static let preparingSample = "Preparing the sample…"
    static let sampleDidNotStart = "The sample didn't start"
    static let makeSampleAgain = "Make sample again"
    static let makeSample = "Make sample"
    static let sampleBalance = "Next sample"
    static let startCompressing = "Start compressing"
    static let tryAnotherSize = "Try another size"
    static let chooseSizeHeadline = "Choose a size"
    static let openItem = "Open"
    static let cancel = "Cancel"
    static let resume = "Resume"
    /// The bar across every page: the owner's pause when there is one, otherwise the paused original-file checks.
    static func pausedBar(_ work: MainWindowFacts.Work?) -> String {
        guard let work, !work.pausedByOwner, work.checksPaused else { return "Mediaforce is paused. Nothing new starts." }
        return checksPaused(work)
    }
    static let checksPausedHeadline = "Original-file checks are paused"

    /// The paused original-file checks, naming the first season or title whose files wait on them.
    static func checksPaused(_ work: MainWindowFacts.Work) -> String {
        guard let first = work.pausedCheckSeasons.first else { return "\(checksPausedHeadline)." }
        let more = work.pausedCheckSeasons.count - 1
        return "\(checksPausedHeadline) for \(season(first.show, first.season))\(more > 0 ? " and \(more) more" : "")."
    }
    static let appName = "Mediaforce"
    static let openMediaforce = "Open Mediaforce"
    static let settingsEllipsis = "Settings…"
    static let resumeHelp = "Resume compression and original-file checks."
    static let menuNotConnected = "Mediaforce isn't answering. Open it to see why."

    /// The line under the menu bar switch: what Mediaforce is doing, or why it isn't.
    static func menuStatus(_ facts: MainWindowFacts) -> String {
        let work = facts.work
        if work.pausedByOwner { return "Paused" }
        if work.stopReasons.contains("storage_unavailable") { return "This Mac can't see the media library" }
        if work.stopReasons.contains("no_computer_ready") { return "Waiting for a computer" }
        if work.runningCount > 0 {
            guard let first = work.runningSeasons.first else { return "Compressing" }
            let name = season(first.show, first.season)
            let more = work.runningSeasons.count - 1
            return more > 0 ? "Compressing \(name) and \(more) more" : "Compressing \(name)"
        }
        if work.waitingCount > 0 { return "Waiting to start" }
        if work.checksPaused { return checksPausedHeadline }
        return Attention.waitingOnYou(facts) > 0 ? waitingForYou : "Up to date"
    }
    static let reviewFileNotice = "Review this file to choose what happens next."
    static let tryAgain = "Try Again"
    static let compareNoBackup = "No original backup is available to compare."
    static let compareUnanswered = "Mediaforce didn't answer, so the comparison can't play yet."
    static let spaceSaved = "Space saved"

    static func showOnly(_ group: LibraryStateGroup) -> String {
        "Show only \(libraryState(group).lowercased())"
    }
    static let deleteBackups = "Delete Original Backups…"
    static let deleteAllBackups = "Delete all original backups"
    static let deleteBackupsQuestion = "Delete everything in the Cleanup folder?"
    static let deleteBackupsHelp = "Delete everything in the Cleanup folder. Mediaforce shows what is there and asks first."

    static func savedSoFar(_ bytes: Int64) -> String { "\(size(bytes)) saved so far" }
    static let savedSoFarLabel = "Saved so far"
    static let estimatedTotalSavings = "Estimated total savings"
    static let estimatedTotalSavingsHelp = "Space saved so far plus Mediaforce's estimate for everything still original that it can compress. \"At least\" means some estimates are not available yet, so the total may be higher."
    static let canSave = "Can save"
    static let canSaveHelp = "Mediaforce's estimate for everything here still original that it can compress. \"At least\" means some estimates are not available yet, so the total may be higher."

    static func estimatedTotalSavingsValue(_ bytes: Int64?, partial: Bool) -> String {
        guard let bytes else { return notKnownYet }
        return partial ? "At least \(size(bytes))" : "About \(size(bytes))"
    }

    static func compareFile(_ seasonPrefix: String, _ file: ItemFacts.File) -> String {
        let folders = seasonPrefix.split(separator: "/").dropFirst().joined(separator: ", ")
        return file.episode == nil ? fileName(file) : "\(folders), \(fileName(file))"
    }

    static func showBackups(_ backups: Int, _ bytes: Int64) -> String {
        "\(count(backups, "original backup")), \(size(bytes))"
    }

    static func deleteBackupsLine(_ count: Int, _ bytes: Int64) -> String {
        "Delete \(Words.count(count, "original backup")) to get back \(size(bytes))."
    }

    static func deletingBackups(_ deletion: BackupDeletion?) -> String {
        guard let deletion, let total = deletion.totalCount else { return "Deleting original backups…" }
        return "Deleting \(count(total, "original backup"))… \(deletion.deletedCount) of \(total), \(size(deletion.freedBytes)) back so far"
    }

    static func backupDeletionResult(_ deletion: BackupDeletion) -> String {
        let summary = deletion.state == .failed ? backupsNotDeleted(deletion) : backupsDeleted(deletion)
        let skipped = (deletion.skippedFiles ?? []).map { "Skipped \($0.file): \($0.reason)" }
        return ([summary] + skipped).joined(separator: "\n")
    }

    private static func backupsDeleted(_ deletion: BackupDeletion) -> String {
        let kept = deletion.keptCount > 0 ? " Kept \(count(deletion.keptCount, "original")) that files still being finished need." : ""
        return "Deleted \(count(deletion.deletedCount, "original backup")), \(size(deletion.freedBytes)) back.\(kept)"
    }

    private static func backupsNotDeleted(_ deletion: BackupDeletion) -> String {
        let reason = deletion.failureReason ?? "Mediaforce didn't say why"
        guard let file = deletion.failedFile else { return "Couldn't delete the original backups: \(reason)." }
        let sofar = deletion.totalCount.map { " \(deletion.deletedCount) of \($0) were deleted, \(size(deletion.freedBytes)) back; the rest are still there." } ?? ""
        return "Couldn't delete \(file): \(reason). Mediaforce stopped there.\(sofar)"
    }

    static func deleteBackupsDetail(_ folder: CleanupFolder) -> String {
        "\(count(folder.fileCount, "file")), \(size(folder.totalSizeBytes)). Mediaforce keeps any original a file still being finished needs. The replaced files stay in your library. This cannot be undone."
    }
    static let original = "Original"
    static let sample = "Sample"
    static let play = "Play"
    static let pause = "Pause"
    static let hear = "Hear"
    static let momentChoice = "Moment"
    static let sampleCoverageUnknown = "Coverage was not recorded for this sample."

    static func sampleCoverage(_ facts: SampleFacts) -> String? {
        guard facts.draftHash != nil, !SampleFacts.sampleMakingStates.contains(facts.state ?? "") else { return nil }
        return facts.coverageSummary ?? sampleCoverageUnknown
    }

    /// The sample's headline; a kind's page names the season, since its title names the kind.
    static func sampleHeadline(_ facts: SampleFacts, namesSeason: Bool, now: Date) -> String {
        let ready = facts.readyInSeconds.map { " Ready by about \(readyBy(now.addingTimeInterval(TimeInterval($0))))." } ?? ""
        guard namesSeason else { return sampleHeadline(facts) + (facts.state == "making_test" ? ready : "") }
        let name = season(facts.show, facts.season)
        return switch (facts.state, facts.action) {
        case ("making_test", _): "Making a sample of \(name).\(ready)"
        case ("sample_waiting", _): facts.waitDetail.map { "\(name): \($0)" } ?? "The \(name) sample waits for a free computer."
        case ("ready_to_compare", _): "The \(name) sample is ready. Watch it next to the original."
        default: "\(name): \(sampleHeadline(facts))"
        }
    }

    // Rounded up to five minutes, since it is an estimate.
    static func readyBy(_ date: Date) -> String {
        let minutes = (date.timeIntervalSinceReferenceDate / 300).rounded(.up) * 300
        return Date(timeIntervalSinceReferenceDate: minutes).formatted(date: .omitted, time: .shortened)
    }

    static func sampleHeadline(_ facts: SampleFacts) -> String {
        switch (facts.state, facts.action) {
        case ("preparing_sample", _): preparingSample
        case ("making_test", _): "Making the sample now."
        case ("sample_waiting", _): facts.waitDetail ?? "The sample waits for a free computer."
        case ("ready_to_compare", _): facts.approvalKind.map {
            "Watch the sample. Approving it sets the look for all \(kindName($0).lowercased())."
        } ?? "The sample is ready. Watch it next to the original."
        case ("needs_help", "choose_size"): "The sample can't reach the size goal at good quality. Choose another size."
        case ("needs_help", "retry_encode"): "Queue the stopped files with the current settings. Files waiting for a size choice stay out."
        case ("needs_help", "check_computer"): "A file is on hold until a computer is checked."
        case ("needs_help", "review_files"): "Some files need your attention."
        case ("needs_help", _): "The sample needs making again."
        case (_, "choose_size"): "Choose a size for the first sample."
        case ("needs_test", _), ("waiting_for_kind", "make_sample"): "No sample has been made yet."
        case ("waiting_for_measurement", _): facts.waitDetail ?? "The originals need measuring before a look can be chosen."
        case ("waiting_for_kind", _): "Waiting for a look for this kind of content."
        case ("ready_to_make", _): "Approved. Waiting to start compressing."
        case ("making_season", _): "Compressing now."
        case ("motion_held", "decide_motion"): "Some files need a decision about their motion pattern."
        case ("motion_held", _): "The remaining files stay original because their motion can't be converted safely."
        case ("ready_to_check", _): "The compressed files are ready for their safety check."
        case ("finish_blocked", _): "Some compressed files aren't ready to replace their originals yet."
        case ("ready_to_finish", _): "The compressed files passed their checks and can replace the originals."
        case ("finished", _): "Finished."
        default: "Nothing needs you here right now."
        }
    }

    static func sizeChoice(_ choice: SampleFacts.SizeChoice) -> String {
        let name = switch choice.key {
        case "recommended": "Recommended"
        case "smaller": "Save more space"
        case "roomier": "Keep more detail"
        case "confirm_normalized": "Scale with runtime"
        case "confirm_absolute": "Keep this size"
        default: "Size goal"
        }
        return "\(name), \(size(choice.targetBytes)) per file"
    }

    static func clipSize(_ clip: SampleFacts.Clip, estimated: Bool = false) -> String? {
        guard let bytes = clip.momentBytes, bytes > 0 else { return nil }
        return estimated ? "about \(size(bytes)) for this clip" : "\(size(bytes)) for this clip"
    }

    static func momentTime(_ seconds: Double) -> String {
        Duration.seconds(seconds).formatted(.time(pattern: seconds >= 3600 ? .hourMinuteSecond : .minuteSecond))
    }

    static func sampleFacts(_ facts: SampleFacts) -> [(label: String, value: String)] {
        [
            ("Original file size", facts.episodeBytes > 0 ? size(facts.episodeBytes) : "Not known"),
            ("Estimated after", facts.estimatedEpisodeBytes > 0 ? "About \(size(facts.estimatedEpisodeBytes))" : "No estimate yet"),
            ("Estimated space saved", facts.estimatedSavedBytes.map { "About \(size($0)) from \(count(facts.seasonEpisodeCount, "file"))" } ?? "No estimate yet"),
            ("Size goal", facts.goalBytes > 0 ? "\(size(facts.goalBytes)) per file" : "Not set"),
        ]
    }

    static func sampleConfirmation(_ code: String) -> (title: String, message: String)? {
        switch code {
        case "confirm_high_impact": (
            "This sample changed important picture settings.",
            "The sample you watched shows those changes. Approve it only if the picture and sound still feel right."
        )
        case "confirm_size_tradeoff": (
            "This sample missed your size goal.",
            "The finished files may be larger or smaller than the goal. The estimate on this page is the size you would accept."
        )
        default: nil
        }
    }
}

extension ActionNotice {
    static func kindNotExtended(_ code: String) -> ActionNotice {
        ActionNotice(title: "Sample approved for this title only", message: Words.kindRefusal(code))
    }

    static let sampleStartTimedOut = ActionNotice(
        title: "The sample request is taking longer than expected",
        message: "Mediaforce may still start the sample. Check its progress before trying again."
    )

    func explained(by reason: String?) -> ActionNotice {
        guard let reason, !reason.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return self }
        return ActionNotice(title: title, message: reason)
    }

    static let sampleRefused = ActionNotice(title: Words.sampleDidNotStart, message: "Review the sample settings, then try Make sample again.")
    static let approvalRefused = ActionNotice(title: "The sample wasn’t approved", message: "Review the current sample, then try approving it again.")
    static let compressionRefused = ActionNotice(title: "Compression didn’t start", message: "Check Activity, then try Start compressing again.")

    static let approvedNotCompressing = ActionNotice(
        title: "Compressing didn't start",
        message: "The sample is approved, but compression hasn't started. Press Start compressing to try again."
    )

    static let approvalScopeChanged = ActionNotice(
        title: "This sample no longer decides the kind",
        message: "Approve this sample only, or open the kind to review its current choice. Nothing was approved."
    )

    static let sampleChanged = ActionNotice(
        title: "The sample changed",
        message: "A new sample replaced the one you watched, so nothing was approved. Watch the new sample first."
    )

    static let compressNeedsChoice = ActionNotice(
        title: "Compressing needs a choice first",
        message: "The sample is approved, but compression did not start. Choose a size for a fresh sample on the sample page."
    )

}

extension Words {
    static let tvShows = "TV shows"
    static let showColumn = "Show"
    static let seasonsColumn = "Seasons"
    static let sizeColumn = "Size"
    static let stateColumn = "State"
    static let searchShows = "Search shows or seasons"
    static let allStates = "All"
    static let noMatchingShows = "No shows match."
    static let chooseShow = "Choose a show to see its seasons."
    static let notKnownYet = "Not known yet"
    static let cannotCompressVRYet = "Mediaforce can't compress VR and 3D video yet, so it leaves these files as they are."

    /// A list row's share of what its list can save: blank where there is nothing to estimate.
    static func canSave(_ row: MediaRow) -> String {
        if row.state == .cannotCompressYet || (row.estimateKnown && row.savedBytes == 0) { return "" }
        return row.estimateKnown ? "About \(size(row.savedBytes))" : notKnownYet
    }

    static func libraryState(_ group: LibraryStateGroup) -> String {
        switch group {
        case .needsYou: "Needs you"
        case .inProgress: "In progress"
        case .readyToCompress: "Ready to compress"
        case .noActiveWork: "No active work"
        case .cannotCompressYet: "Can't compress yet"
        }
    }

    static func seasonName(_ season: TVShowsFacts.Season) -> String {
        season.season.map { "Season \($0)" } ?? season.folder
    }

    static func tvSeasonState(_ season: TVShowsFacts.Season) -> String {
        if ["waiting_for_measurement", "sample_waiting"].contains(season.state), let detail = season.waitDetail { return detail }
        if season.needsYou, !["ready_to_compare", "needs_help"].contains(season.state), season.action != "decide_motion" {
            return "\(seasonState(season.state, season.action)). Some files need you."
        }
        if season.checksOnly { return "Approved. Motion-pattern checks run first." }
        return seasonState(season.state, season.action)
    }

    static func seasonButton(_ season: TVShowsFacts.Season) -> String {
        guard season.opensSample else { return openItem }
        return season.action == "queue_encode" ? startCompressing : sampleAction(season.action) ?? sample
    }

    static func looseFiles(_ files: TVShowsFacts.LooseFiles) -> String {
        let one = files.episodeCount == 1
        let verb = one ? "isn't" : "aren't"
        let them = one ? "it" : "them"
        let episodes = "\(count(files.episodeCount, "episode")) (\(size(files.bytes)))"
        return "\(episodes) \(verb) in a season folder. Mediaforce works season by season, so move \(them) into a Season folder to compress \(them)."
    }

    static func shown(_ shown: Int, of total: Int, _ noun: String) -> String {
        shown == total ? count(total, noun) : "\(shown.formatted()) of \(count(total, noun))"
    }
}

extension Words {
    static let movies = "Movies"
    static let titleColumn = "Title"
    static let filesColumn = "Files"
    static let searchMovies = "Search movies"
    static let noMatchingMovies = "No movies match."
    static let chooseMovie = "Choose a movie to see more about it."

    static let removeAndReplace = "Remove and replace…"
    static let addBeside = "Add beside"
    static let onlyExtras = "This folder has only extras. The movie is missing."
    static let movieRequested = "Waiting for Radarr to find the movie."

    static func movieState(_ code: String, _ action: String? = nil) -> String {
        switch code {
        case "view_only": "View only"
        case "finished": "Finished"
        case "cannot_start": "Can't start"
        case "extras_only": onlyExtras
        case "movie_requested": movieRequested
        case "needs_file_choice": "Needs a file choice"
        case "needs_motion_choice": "Needs a motion decision"
        case "needs_attention": "Needs attention"
        case "compressing": "Compressing"
        case "ready": "Ready to compress"
        default: seasonState(code, action)
        }
    }

}

extension Words {
    static let nameColumn = "Name"
    static let otherMediaTruncated = "This list shows only part of this library. The rest is too big to list here."
}

extension Words {
    static let librariesTab = "Libraries"
    static let librariesSection = "Libraries"
    static let workingSpaceSection = "Working space"
    static let libraryName = "Name"
    static let unnamedLibrary = "New library"
    static let libraryFolder = "Folder"
    static let libraryType = "Kind"
    static let plexPath = "Path reported by Plex"
    static let plexPathHelp = "Leave blank when Plex reports the same path Mediaforce uses."

    static func plexPathSummary(_ path: String) -> String {
        path.trimmingCharacters(in: .whitespaces).isEmpty ? "Plex: uses this folder" : "Plex: its own path"
    }

    static let addLibrary = "Add Library"
    static let removeLibrary = "Remove"
    static let chooseFolder = "Choose…"
    static let workingFolder = "Working folder"
    static let workingFolderHelp = "Compressed files are made here before they replace originals. Original backups wait in its Cleanup folder."
    static let lookForNewFiles = "Look for new files every"
    static let hours = "hours"
    static let lookForNewFilesHelp = "0 turns automatic checks off."
    static let saveSettings = "Save"
    static let revertSettings = "Revert"
    static let settingsSaved = "Saved."
    static let noLibraries = "No libraries yet."
    static let keepCurrentKind = "Keep current kind"
    static let changeKind = "Change kind"
    static let keepLibrary = "Keep library"
    static let removeFromMediaforce = "Remove from Mediaforce"

    static func libraryKind(_ code: String) -> String {
        switch code {
        case "tv": "TV shows"
        case "movie": "Movies"
        case "spatial": "3D and VR"
        case "other": "Other"
        default: "Unknown"
        }
    }

    static func changeKindTitle(_ preview: LibraryTypePreview) -> String {
        "Change this library from \(libraryKind(preview.fromType)) to \(libraryKind(preview.toType))?"
    }

    static func changeKindMessage(_ preview: LibraryTypePreview) -> String {
        "This changes how \(count(preview.itemCount, "scanned item")) are grouped. After you save, the library is view only until you review it, and a fresh scan applies the new grouping. Saved compression choices are kept but no longer apply. No media files move or are deleted."
    }

    static func removeLibraryTitle(_ name: String) -> String {
        "Remove \(name.isEmpty ? "this library" : name)?"
    }

    static let removeLibraryMessage = "Mediaforce stops scanning this folder after you save. Files stay where they are and are never deleted."

    static func librarySaveRefused(_ code: String?) -> String {
        switch code {
        case "working_folder_missing": "Choose a working folder."
        case "working_folder_not_absolute": "The working folder must be a full path, starting with /."
        case "refresh_interval_invalid": "How often to look for new files must be between 0 and 8760 hours."
        case "library_incomplete": "Each library needs a folder."
        case "library_name_too_long": "Library names must be 80 characters or fewer."
        case "library_folder_not_absolute": "Each library folder must be a full path, starting with /."
        case "library_folder_duplicate": "Two libraries use the same folder. Each library needs its own."
        case "library_folders_overlap": "One library's folder is inside another's. Library folders can't contain each other."
        case "library_contains_working_folder": "The working folder can't be inside a library folder or contain one."
        case "library_type_unsupported": "Choose a kind for each library."
        case "library_type_unconfirmed": "A library's kind changed without its preview being confirmed. Choose the kind again."
        case "no_libraries": "Keep at least one library."
        case "plex_path_relative": "A path reported by Plex must be a full path, starting with /."
        case "plex_path_duplicate": "Two libraries use the same path reported by Plex. Each library needs its own."
        default: "Mediaforce couldn't save these settings. Check the libraries and folders."
        }
    }
}

extension ActionNotice {
    static let previewUnavailable = ActionNotice(
        title: "Kind not changed",
        message: "Mediaforce couldn't check what changing this library's kind would do, so the kind stays as it was."
    )

    static let settingsChangedElsewhere = ActionNotice(
        title: "Settings not saved",
        message: "These settings changed somewhere else while this window was open. It now shows them as saved; make your changes again."
    )

    static func settingsNotSaved(_ code: String?) -> ActionNotice {
        ActionNotice(title: "Settings not saved", message: Words.librarySaveRefused(code))
    }
}

extension Words {
    static let computersTab = "Computers"
    static let computers = "Computers"
    static let noComputers = "No computers yet. Mediaforce works on this Mac only."
    static let addComputer = "Add Computer"
    static let removeComputer = "Remove"
    static let unnamedComputer = "New computer"
    static let computerName = "Name"
    static let computerAddress = "Address"
    static let computerAddressHelp = "How Mediaforce reaches this computer, such as studio.local or name@studio.local."
    static let computerCanDo = "Can"
    static let computerLibraries = "Works on"
    static let computerLibrariesHelp = "Turn every library on to include libraries you add later."
    static let computerPriority = "Priority"
    static let computerPriorityHelp = "When more than one computer is free, the higher number gets work first."
    static let wakeAddress = "Wake address"
    static let wakeAddressPrompt = "Optional, such as 00:11:22:33:44:55"
    static let wakeAddressHelp = "This computer's network hardware address. With it, Mediaforce wakes the computer when work is waiting."
    static let connectionDetails = "Connection details"
    static let toolUpdateDetails = "Tool update details"
    static let mediaAccess = "Gets files by"
    static let mediaforceFolder = "Mediaforce folder on that computer"
    static let computerWorkingFolder = "Working folder"
    static let computerWorkingFolderPrompt = "Same as the main working folder"
    static let scratchFolder = "Scratch folder on that computer"
    static let scratchFolderPrompt = "None"
    static let scratchFolderHelp = "For a computer without the shared media folders. Mediaforce copies each file here, compresses it there, then deletes the copy."
    static let removedLibraryFolder = "Folder for a library Mediaforce no longer has"
    static let clearFolder = "Clear"
    static let startCommand = "Start command"
    static let stopCommand = "Stop command"
    static let optionalField = "Optional"
    static let startWait = "Wait for it to start"
    static let seconds = "seconds"
    static let workWindow = "Work window"
    static let workWindowsSection = "Work windows"
    static let noWorkWindows = "No work windows of your own yet. Computers can still work any time or never."
    static let addWorkWindow = "Add Work Window"
    static let removeWorkWindow = "Remove"
    static let unnamedWorkWindow = "New work window"
    static let workWindowName = "Name"
    static let worksOn = "Works"
    static let allDayOn = "All day"
    static let startsAt = "From"
    static let endsAt = "Until"
    static let finishCurrentFile = "Finish the current file when the window closes"
    static let finishCurrentFileHelp = "No new files start after closing. With this off, an interrupted file starts over in the next window."
    static let workWindowHelp = "When Until is earlier than From, the window runs overnight. Times are each computer's own."
    static let alsoFrom = "And from"
    static let addSecondHours = "Add More Hours"
    static let removeSecondHours = "Remove These Hours"
    static let addSeason = "Add Season"
    static let removeSeason = "Remove Season"
    static let seasonName = "Season name"
    static let seasonStarts = "Starts"
    static let seasonEnds = "Ends"
    static let seasonHelp = "A season's own days and hours replace the ones above on its dates, every year."
    static let keepComputer = "Keep computer"
    static let keepWorkWindow = "Keep work window"

    static func computerAbility(_ code: String) -> String {
        switch code {
        case "encode_queue": "Compress files"
        case "sample_calibration": "Make samples"
        default: "Other work"
        }
    }

    static func builtInWorkWindow(_ key: String) -> String {
        switch key {
        case "always": "Any time"
        case "never": "Never"
        default: "Unknown"
        }
    }

    static func mediaAccessChoice(_ code: String) -> String {
        switch code {
        case "mounted": "Opening the shared media folders"
        case "stream": "Having files sent to it"
        default: "Unknown"
        }
    }

    static let jobsAtOnce = "Jobs at once"

    static func day(_ code: String) -> String {
        switch code {
        case "mon": "Mon"
        case "tue": "Tue"
        case "wed": "Wed"
        case "thu": "Thu"
        case "fri": "Fri"
        case "sat": "Sat"
        case "sun": "Sun"
        default: code
        }
    }

    static func month(_ month: Int) -> String {
        [
            "January", "February", "March", "April", "May", "June",
            "July", "August", "September", "October", "November", "December",
        ][month - 1]
    }

    /// "May to September" for whole months, otherwise "May 15 to September 30".
    static func dateRange(from: MonthDay, to: MonthDay) -> String {
        if from.isMonthStart && to.isMonthEnd { return "\(month(from.month)) to \(month(to.month))" }
        return "\(month(from.month)) \(from.day) to \(month(to.month)) \(to.day)"
    }

    static func season(_ season: ComputerSettingsFacts.Season) -> String {
        let range = dateRange(from: MonthDay(season.from), to: MonthDay(season.to))
        return season.name.isEmpty ? range : "\(season.name) (\(range))"
    }

    /// The dates no season covers; named by months when there is one season, since the rest is then one range.
    static func restOfYear(_ seasons: [ComputerSettingsFacts.Season]) -> String {
        guard seasons.count == 1, let only = seasons.first else { return "Rest of the year" }
        let start = MonthDay(only.to), end = MonthDay(only.from)
        let after = start.isMonthEnd ? MonthDay(month: start.month % 12 + 1, day: 1) : MonthDay(month: start.month, day: start.day + 1)
        let before = end.isMonthStart
            ? MonthDay(month: (end.month + 10) % 12 + 1, day: 31)
            : MonthDay(month: end.month, day: end.day - 1)
        return "Rest of the year (\(dateRange(from: after, to: before)))"
    }

    /// "8 PM to 6 AM and 9 AM to 5 PM on weekdays, all day on weekends"
    static func windowHours(_ hours: some WindowHours) -> String {
        var blocks = ["\(hour(hours.startHour)) to \(hour(hours.endHour))"]
        if let second = hours.secondHours, second.count == 2 { blocks.append("\(hour(second[0])) to \(hour(second[1]))") }
        var parts: [String] = []
        if !hours.days.isEmpty { parts.append("\(blocks.joined(separator: " and ")) on \(dayList(hours.days))") }
        if !hours.allDayDays.isEmpty { parts.append("all day on \(dayList(hours.allDayDays))") }
        return parts.joined(separator: ", ")
    }

    private static func dayList(_ days: [String]) -> String {
        switch Set(days) {
        case ["mon", "tue", "wed", "thu", "fri"]: "weekdays"
        case ["sat", "sun"]: "weekends"
        case ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]: "every day"
        default: days.map(day).joined(separator: ", ")
        }
    }

    static func hour(_ hour: Int) -> String {
        let shown = hour % 12 == 0 ? 12 : hour % 12
        return "\(shown) \(hour < 12 ? "AM" : "PM")"
    }

    static func libraryFolderOnComputer(_ name: String) -> String {
        "\(name) folder on that computer"
    }

    static func removeComputerTitle(_ name: String) -> String {
        "Remove \(name.isEmpty ? "this computer" : name)?"
    }

    static let removeComputerMessage = "Mediaforce stops giving this computer work after you save. Nothing on the computer is deleted."

    static func removeWorkWindowTitle(_ name: String) -> String {
        "Remove \(name.isEmpty ? "this work window" : name)?"
    }

    static func removeWorkWindowMessage(usedBy computers: Int) -> String {
        computers == 0
            ? "No computer uses it."
            : "\(count(computers, "computer")) use\(computers == 1 ? "s" : "") it. Choose another work window for \(computers == 1 ? "it" : "them") before you save."
    }

    static func computerSaveRefused(_ code: String?) -> String {
        switch code {
        case "computer_address_missing": "Each computer needs an address."
        case "computer_address_duplicate": "Two computers have the same address. Each computer needs its own."
        case "computer_abilities_missing": "Each computer needs something it can do: compress files, make samples, or both."
        case "computer_priority_invalid": "Priority must be a whole number."
        case "computer_at_once_invalid": "How many files a computer works on at once must be a whole number."
        case "computer_start_wait_invalid": "How long to wait for a computer to start must be a whole number of seconds."
        case "computer_scratch_folder_not_absolute": "A scratch folder must be a full path on that computer, starting with /."
        case "computer_library_folders_invalid": "A computer's library folders couldn't be read. Check them under Connection details."
        case "computer_library_folder_unknown": "A computer has a folder for a library Mediaforce no longer has. Clear it under Connection details."
        case "schedule_key_missing", "schedule_key_reserved", "schedule_duplicate": "Two work windows got mixed up. Revert and make your changes again."
        case "schedule_days_missing": "Each work window needs at least one day."
        case "schedule_hours_invalid": "Each work window needs a start and end hour."
        case "schedule_season_dates_invalid": "Each season needs a start and end date."
        case "schedule_seasons_overlap": "Two seasons of a work window share a date. Change one so they don't overlap."
        case "schedule_unknown": "A computer uses a work window that was removed. Choose another work window for it."
        default: "Mediaforce couldn't save these settings. Check the computers and work windows."
        }
    }
}

extension ActionNotice {
    static func computerSettingsNotSaved(_ code: String?) -> ActionNotice {
        ActionNotice(title: "Settings not saved", message: Words.computerSaveRefused(code))
    }
}

extension Words {
    static let metadataTab = "Connected services"
    static let plexSection = "Plex"
    static let tmdbSection = "TMDB"
    static let usePlex = "Use Plex"
    static let usePlexHelp = "Plex tells Mediaforce when each show first arrived, so a compressed copy keeps that date."
    static let plexAddress = "Plex server address"
    static let plexAddressPrompt = "http://plex.local:32400"
    static let useTMDB = "Use TMDB"
    static let useTMDBHelp = "TMDB tells Mediaforce whether a show is still airing."
    static let accessKey = "Access key"
    static let enterKey = "Enter key"
    static let replaceKey = "Replace key"
    static let pasteKeyPrompt = "Paste the key"
    static let saveKey = "Save Key"
    static let keyKeptInKeychain = "Kept in this Mac's Keychain. Settings never show it again."
    static let metadataHelp = "A full library scan refreshes what Plex and TMDB know. What Mediaforce already learned stays available while either can't be reached."

    static func serviceKeyState(_ state: ServiceKeyState, name: String) -> String {
        switch state {
        case .notSet: "Not set"
        case .checking: "Checking…"
        case .saved: "Saved"
        case .connected: "Connected"
        case .rejected: "\(name) didn't accept this key"
        case .unreachable: "Can't reach \(name)"
        }
    }

    static func serviceKeyRefused(_ code: String?) -> String {
        switch code {
        case "key_invalid": "That isn't a whole key. Paste the key again, with nothing before or after it."
        case "key_not_saved": "Mediaforce couldn't keep the key in this Mac's Keychain. Try again."
        default: "Mediaforce couldn't save the key."
        }
    }

    static func metadataSaveRefused(_ code: String?) -> String {
        switch code {
        case "sonarr_address_invalid", "radarr_address_invalid": "Enter the server address starting with http:// or https://, without a password or key."
        case "plex_address_invalid": "The Plex server address must start with http:// or https://, such as http://plex.local:32400, with no name, password or ? part."
        case "tmdb_address_invalid": "The saved TMDB address isn't a valid https:// address. Fix it in the configuration file, then try again."
        default: "Mediaforce couldn't save these settings. Check the Plex server address."
        }
    }
}

extension ActionNotice {
    static func metadataSettingsNotSaved(_ code: String?) -> ActionNotice {
        ActionNotice(title: "Settings not saved", message: Words.metadataSaveRefused(code))
    }

    static func serviceKeyNotSaved(_ code: String?) -> ActionNotice {
        ActionNotice(title: "Key not saved", message: Words.serviceKeyRefused(code))
    }
}

extension Words {
    static let compressionTab = "Compression"
    static let aimSection = "What to aim for"
    static let aimPicker = "Mediaforce aims for"
    static let sizeSection = "Size"
    static let sizeGoal = "Size goal"
    static let megabytes = "MB"
    static let forARuntimeOf = "for a runtime of"
    static let minutes = "minutes"
    static let largestSize = "Largest allowed size"
    static let percentOfOriginal = "% of the original"
    static let largestSizeHelp = "A compressed file bigger than this share of its original is not used."
    static let pictureSection = "Picture"
    static let tallestPicture = "Tallest picture"
    static let pixelsTall = "pixels tall"
    static let tallestPictureHelp = "Taller pictures are scaled down to this height. 0 keeps each picture as tall as the original."
    static let grain = "Film grain"
    static let grainHelp = "How much film grain Mediaforce adds back after compressing, from 0 to 50. 0 adds none."
    static let advancedCompression = "Advanced: how picture quality is measured"
    static let measurementPicker = "Measure picture quality by"
    static let appearanceTarget = "Picture appearance score to aim for"
    static let appearanceMinimum = "Lowest picture appearance score allowed"
    static let detailTarget = "Picture detail score to aim for"
    static let detailMinimum = "Lowest picture detail score allowed"
    static let scoresHelp = "Scores run from 1 to 100; higher means closer to the original."
    static let samplePicker = "How samples are made"

    static func compressionAim(_ code: String) -> String {
        switch code {
        case "size_first_review": "The size goal"
        case "quality_first_sample": "The picture quality"
        default: "Unknown"
        }
    }

    static func qualityMeasurement(_ code: String) -> String {
        switch code {
        case "auto": "Automatic"
        case "vmaf": "Picture appearance"
        case "xpsnr": "Picture detail"
        default: "Unknown"
        }
    }

    static func sampleMethod(_ code: String) -> String {
        switch code {
        case "ab_av1_fast_sample": "Fast sample (the only way for now)"
        default: "Unknown"
        }
    }

    static func sizeGoalScaling(_ code: String) -> String {
        switch code {
        case "normalized": "Scaled to each file’s runtime, so longer videos get more room."
        default: "Unknown"
        }
    }

    static func tallestPictureSummary(_ height: Int) -> String {
        height > 0 ? "Up to \(height.formatted()) pixels tall" : "As tall as the original"
    }

    static func compressionSaveRefused(_ code: String?) -> String {
        switch code {
        case "size_goal_invalid": "The size goal must be between 1 and 100,000 MB."
        case "size_goal_minutes_invalid": "The runtime for the size goal must be between 1 and 1,440 minutes."
        case "largest_size_invalid": "The largest allowed size must be between 1% and 100% of the original."
        case "tallest_picture_invalid": "The tallest picture must be a whole number of pixels from 0 to 4,320."
        case "grain_invalid": "Film grain must be a whole number from 0 to 50."
        case "appearance_target_invalid": "The picture appearance score to aim for must be between 1 and 100."
        case "appearance_minimum_invalid": "The lowest picture appearance score must be between 1 and 100."
        case "detail_target_invalid": "The picture detail score to aim for must be between 1 and 100."
        case "detail_minimum_invalid": "The lowest picture detail score must be between 1 and 100."
        case "appearance_minimum_above_target": "The lowest picture appearance score can't be above the score to aim for."
        case "detail_minimum_above_target": "The lowest picture detail score can't be above the score to aim for."
        case "unknown_aim": "Choose what Mediaforce aims for."
        case "unknown_measurement": "Choose how picture quality is measured."
        case "unknown_sample_method": "Choose how samples are made."
        default: "Mediaforce couldn't save these settings. Check the compression settings."
        }
    }
}

extension ActionNotice {
    static func compressionSettingsNotSaved(_ code: String?) -> ActionNotice {
        ActionNotice(title: "Settings not saved", message: Words.compressionSaveRefused(code))
    }
}

extension Words {
    static let waitingForYou = "Waiting for you"
    static let keepThisCopy = "Keep this copy"
    static let makeItAgain = "Make it again"
    static let putOriginalBack = "Put original back…"
    static let tryHeldFileAgain = "Queue after checking the computer…"
    static let compressed = "Compressed"
    static let soundLabel = "Sound"
    static let stillAiringLabel = "Still airing"
    static let stillAiringModes = ["auto", "on", "off"]
    static let putOriginalBackDetail =
        "The compressed copy is removed and the original goes back in the library. Mediaforce keeps it original until you choose otherwise."

    static func itemTitle(_ facts: ItemFacts) -> String {
        facts.season.map { "Season \($0)" } ?? facts.title
    }

    static func beforeAfter(_ before: Int64, _ after: Int64) -> String {
        before == after ? size(after) : "\(size(before)) → \(size(after))"
    }

    static func itemSummary(_ facts: ItemFacts) -> String {
        let noun = facts.domain == "tv" ? "episode" : "file"
        var parts: [String] = []
        if facts.compressedCount > 0 { parts.append("\(count(facts.compressedCount, noun)) compressed") }
        if facts.keptCount > 0 { parts.append("\(facts.keptCount) kept original") }
        if !facts.waiting.isEmpty { parts.append("\(facts.waiting.count) waiting for you") }
        if !facts.motionFiles.isEmpty { parts.append("\(facts.motionFiles.count) held for motion") }
        if parts.isEmpty { return "Nothing compressed yet." }
        return parts.joined(separator: ", ") + "."
    }

    static func movieQueueStatus(_ work: SampleFacts, queue: ItemFacts.MovieQueue?) -> String {
        guard work.state == "ready_to_make", let queue else { return sampleHeadline(work) }
        var lines: [String] = []
        if queue.waits.contains("queue_paused") { lines.append("Compression is paused.") }
        if queue.waits.contains("computer_capacity") { lines.append("Waiting for a computer to take another file.") }
        if let refusal = queue.refusal {
            if refusal.code == "free_space_reserve", let measured = refusal.measurable {
                lines.append(measured ? "There isn’t enough free space for the original and the compressed copy."
                                      : "Mediaforce can’t check how much free space is available.")
            } else if let reason = refusal.message {
                lines.append(reason)
            }
            lines.append("Mediaforce will try this movie again.")
        }
        return lines.isEmpty ? "Approved. Movies and TV seasons take their turn by size, largest first." : lines.joined(separator: " ")
    }

    static func fileName(_ file: ItemFacts.File) -> String {
        guard let episode = file.episode else { return file.displayName ?? file.name }
        if file.inShowPage, let season = file.season { return "Season \(season), Episode \(episode)" }
        return "Episode \(episode)"
    }

    static func fileState(_ file: ItemFacts.File) -> String {
        if file.pictureCheck?.state == "damaged" { return "Original appears to be broken" }
        if file.checkingPicture { return "Checking original" }
        if file.replacement == "searched" { return "Waiting for a new copy" }
        if file.replacement != nil { return waitingReason(file) }
        return switch file.stage {
        case "needs_you": file.sizeQuestion != nil ? "Needs more than its size goal" : waitLabel(file.waitReason?.code ?? file.validation)
        case "kept_original": "\(keptOriginal): \(keptReason("motion_\(file.keptReason ?? "")"))"
        case "held":
            switch file.heldReason {
            case "motion_pattern": file.needsMotionChoice ? motionQuestion : unsafeMotion
            case "movie_extra": "This is an extra. It stays out when the movie is compressed."
            case "movie_uncertain": "Mediaforce can’t tell whether this file is part of the movie."
            case "browse_only": "This library is set to browse only."
            default: "Waiting to start"
            }
        case "compressing": file.percentComplete.map { "Compressing, \($0)%" } ?? "Compressing"
        case "measuring": "Finding the right size"
        case "getting_ready": "Getting ready"
        case "checking": "Checking the compressed copy"
        case "waiting":
            file.waitReason?.code == "controller_work_window" ? "Waiting for this Mac's work window"
                : file.validation == "remaking" ? "Didn't pass its check, being made again" : "Waiting its turn"
        default: "Not compressed yet"
        }
    }

    static func waitingReason(_ file: ItemFacts.File) -> String {
        if let replacement = file.replacement { return replacementProblem(replacement) }
        if file.checkingPicture { return "Checking the original for damage." }
        if let check = file.pictureCheck, check.state == "damaged" {
            guard let end = check.stopsAt, let duration = check.duration else { return fileAppearsBroken }
            return "\(fileAppearsBroken) Its picture stops at \(pictureTime(end)) of \(pictureTime(duration))."
        }
        var reasons: [String] = []
        if let question = file.sizeQuestion {
            reasons.append("To look right it needs \(size(question.smallestQualitySafeBytes)), more than its \(size(question.goalBytes)) goal.")
        } else if file.stage == "needs_you" || file.waitReason?.code == "controller_work_window" {
            reasons.append(waitingReason(file.waitReason, validation: file.validation))
        }
        if ["unavailable", "unverified"].contains(file.pictureCheck?.state) {
            reasons.append("Mediaforce couldn’t finish checking the original.")
        }
        reasons.append(contentsOf: (file.additionalWaitReasons ?? []).map { waitingReason($0) })
        return reasons.joined(separator: " ")
    }

    private static func pictureTime(_ seconds: Double) -> String {
        let units: Set<Duration.UnitsFormatStyle.Unit> = seconds < 60 ? [.seconds] : [.hours, .minutes]
        return Duration.seconds(seconds).formatted(Duration.UnitsFormatStyle(allowedUnits: units, width: .wide,
                                                                            fractionalPart: .hide(rounded: .down)))
    }

    static func replacementAction(_ state: String?) -> String {
        switch state {
        case "deleted", "searched": "Search again"
        case "prepared_extra", "returned_extra": removeAndReplace
        default: "Replace…"
        }
    }

    static func replacementUnderway(_ domain: String) -> String {
        "Working with \(domain == "movie" ? "Radarr" : "Sonarr"). This can take a minute."
    }

    static func replacementProblem(_ state: String) -> String {
        switch state {
        case "searched": "Waiting for a new copy to arrive."
        case "prepared_extra": "Choose Remove and replace to finish replacing the extra."
        case "returned_extra": "The extra came back. Radarr is still missing the movie."
        case "returned_damaged": "The same copy came back. \(fileAppearsBroken) Choose a different release in the service or try Replace again."
        case "prepared": "\(fileAppearsBroken) Choose Replace to finish replacing it."
        case "deleted": "The file was removed. Search again for a new copy."
        default: "The replacement was interrupted. Choose Replace to continue."
        }
    }

    private static func waitingReason(_ reason: ItemFacts.WaitReason?, validation: String? = nil) -> String {
        let computer = reason?.computer ?? "the computer"
        return switch reason?.code ?? validation {
        case "controller_work_window": "This Mac's checks and publishing are waiting for its next work window."
        case "controller_work_disabled": "This Mac has no work window for checking and publishing. See Computers."
        case "check_failed", "failed": "The compressed copy didn't pass its check, so the original stays in the library."
        case "publish_failed": "Mediaforce couldn't safely publish this copy. Check this file."
        case "publish_copy_unverified": "Mediaforce couldn’t confirm this is the copy it made. Make it again to replace the original."
        case "publish_copy_missing": "The compressed copy is missing. Make it again to replace the original."
        case "publish_approval": "Approve a current sample before Mediaforce can publish this copy."
        case "publish_destination": "Another file is in the way. Check which copy belongs in the library."
        case "publish_original_changed": "The original changed. Check it before making a replacement."
        case "publish_review": "Mediaforce can’t match this copy to its saved work. Check the file before replacing the original."
        case "publish_unsafe": "Publishing stopped, and Mediaforce couldn't put the files back. Check and restore this file before publishing it."
        case "not_made_again": notMadeAgain(reason?.blockers ?? [])
        case "size_held": "It came out much smaller than its sample. Keep this copy, or make it again."
        case "stopped": "It was stopped before it finished."
        case "restart_stopped":
            "Mediaforce restarted while \(computer) was compressing it and can't tell whether that work ended. Check \(computer)."
        case "restart_stopped_last_attempt": "Mediaforce restarted during its last try."
        case "no_quality_safe_candidate": noSmallerSize
        case "quality_floor_size_conflict": "To look right it needs more space than its size goal."
        case "final_size_target_miss": "The compressed copy didn't come out at its size goal."
        case "containment_unproven":
            "Mediaforce couldn't confirm \(computer) finished its picture check. Once \(computer) is idle, try this file again."
        case "needs_review": "It ran into a problem Mediaforce couldn't sort out by itself."
        case "schedule_too_short": "It takes longer than every computer's work window. A longer work window lets it run."
        case "plan_rebuild": "Its work needs to be set up again before it can run."
        case "storage_repair": "The storage it's on needs to be mounted or repaired."
        case "storage_reconnect": "The storage it's on needs to be reconnected."
        case "copy_missing": "Its compressed copy is missing, so there's nothing to check."
        case "target_lower_bound_exceeds_source_relative_cap":
            "The size goal is larger than this file is allowed to be. Lower the goal or raise the largest allowed size."
        case "source_relative_cap_consumed_by_non_video_budget":
            "The sound and subtitles alone use the whole allowed file size. Keep fewer tracks or raise the largest allowed size."
        case "target_consumed_by_minimum_non_video_bytes", "target_consumed_by_reserved_non_video_bytes":
            "The sound and subtitles leave no room for the picture at this size goal. Keep fewer tracks or raise the goal."
        case "settings_block": "Mediaforce can't start it with its library's current settings."
        case let code: recordedStop(code) ?? "It needs a decision from you."
        }
    }

    private static func waitLabel(_ code: String?) -> String {
        switch code {
        case "check_failed", "failed": "Didn't pass its check"
        case "publish_failed": "Couldn't publish"
        case "publish_copy_unverified": "Copy needs to be made again"
        case "publish_copy_missing": "Compressed copy missing"
        case "publish_approval": "Needs a sample approval"
        case "publish_destination": "Another file is in the way"
        case "publish_original_changed": "Original changed"
        case "publish_review": "Check this copy"
        case "publish_unsafe": "Files need restoring"
        case "not_made_again": "Couldn't be made again"
        case "size_held": "Much smaller than its sample"
        case "stopped": "Stopped"
        case "restart_stopped", "restart_stopped_last_attempt": "Stopped by a restart"
        case "no_quality_safe_candidate": "Couldn’t find a smaller size"
        case "quality_floor_size_conflict": "Needs more than its size goal"
        case "final_size_target_miss": "Missed its size goal"
        case "containment_unproven": "On hold until a computer is checked"
        case "controller_database_busy", "storage_io", "host_unavailable", "ssh_transport", "remote_quality_timeout",
             "needs_review", "unknown", "controller_storage_unavailable", "controller_media_access", "host_configuration",
             "host_scratch", "stale_lease", "worker_restart", "unreadable_output", "output_not_visible",
             "target_size_needs_review": "Couldn't finish"
        case "schedule_too_short": "Longer than every work window"
        case "plan_rebuild": "Needs to be set up again"
        case "storage_repair": "Storage needs a repair"
        case "storage_reconnect": "Storage disconnected"
        case "copy_missing": "Compressed copy missing"
        case "target_lower_bound_exceeds_source_relative_cap", "source_relative_cap_consumed_by_non_video_budget",
             "target_consumed_by_minimum_non_video_bytes", "target_consumed_by_reserved_non_video_bytes": "Size settings conflict"
        case "settings_block": "Can't start"
        default: "Needs a decision"
        }
    }

    private static func notMadeAgain(_ blockers: [String]) -> String {
        let reasons = blockers.compactMap(remakeBlocker)
        let why = switch reasons.count {
        case 0: " after several tries"
        case 1: ": " + reasons[0]
        default: ": " + reasons.dropLast().joined(separator: ", ") + " and " + reasons[reasons.count - 1]
        }
        return "The compressed copy didn't pass its check, and Mediaforce couldn't make it again\(why). The original stays in the library."
    }

    private static func remakeBlocker(_ code: String) -> String? {
        switch code {
        case "approval_changed": "its approved settings changed"
        case "run_settings_missing": "its saved settings are missing"
        case "approval_missing": "it needs a newly approved sample"
        case "run_details_missing": "its saved size details are missing"
        case "size_settings_unchanged": "it needs a sample approved with different settings"
        case "size_checks_block": "its saved size checks still hold it back"
        case "original_unreachable": "the original file can't be reached"
        case "copy_points_at_original": "its compressed copy points at the original"
        case "sampling": "a sample is still being made"
        case "compressing": "other files here are still compressing"
        case "queued_run": "a waiting run may still make it"
        case "copy_removed_not_queued": "its old copy was removed, but the new one didn't start"
        case "not_waiting": "it was no longer waiting to be made again"
        case "copy_in_use": "its compressed copy was still in use"
        case "copy_path_missing": "the place its compressed copy was saved can't be found"
        case "remote_settings_missing": "the computer that made its compressed copy is no longer set up"
        case "request_changed": "its saved request changed partway"
        case "copy_not_removed": "its old copy couldn't be removed"
        case "recovery_not_saved": "its new start couldn't be saved"
        case "recovery_failed": "something went wrong while setting it up again"
        case "queue_failed": "adding it to the work list failed"
        case "queue_refused": "the work list didn't take it"
        case "queue_excluded": "the work list left it out"
        default: nil
        }
    }

    static let compressAsIs = "Compress it as it is"
    static let motionQuestion = "Its motion pattern is unclear."
    static let unsafeMotion = "Held because its motion can’t be compressed safely as it is."
    static let genreSoundQuestion = "Use Speech-heavy for reality and talk shows?"
    static let keepTheOriginal = "Keep the original"

    static func tryLargerGoal(_ bytes: Int64) -> String {
        "Try a larger goal of \(size(bytes))"
    }

    static func allowLarger(_ question: ItemFacts.SizeQuestion) -> String {
        "Allow \(size(question.smallestQualitySafeBytes))"
    }

    static func couldNotPlay(_ file: ItemFacts.File) -> String {
        "\(fileName(file)) couldn't be made ready to play."
    }

    static func actionRefused(_ action: ItemAction) -> String {
        switch action {
        case .replaceDamaged: "Replacement needs attention"
        case .addBeside, .searchMovie: "Couldn’t find the movie"
        case .makeAgain: "Not made again"
        case .keepThisCopy: "Not kept"
        case .putOriginalBack: "The original was not put back"
        case .allowLarger: "The larger size was not allowed"
        case .keepOriginal: "Not kept original"
        case .compressAsIs: "Compression didn’t start"
        case .releaseHold: "Couldn’t queue the file"
        }
    }

    static func actionRefusal(_ code: String?, _ message: String?) -> String {
        switch code {
        case "backup_gone": "Its original backup was deleted, so there is nothing to put back."
        case "backup_changed": "Its original backup changed since it was made, so Mediaforce left everything as it was."
        case "busy": "This file is being worked on right now. Try again when that finishes."
        case "occupied": "Another file is already in the way. Nothing was moved."
        case "unsafe": "It stopped partway and Mediaforce could not put the files back. Check the library and the original backups folder."
        case "not_held": "It isn't on hold any more, so nothing was changed."
        default: message ?? "Mediaforce left everything as it was."
        }
    }

    static func gettingReady(_ file: ItemFacts.File) -> String {
        "Getting \(fileName(file)) ready to play"
    }

    static func playTime(_ position: Double, _ duration: Double) -> String {
        "\(clock(position)) / \(clock(duration))"
    }

    private static func clock(_ seconds: Double) -> String {
        let total = Int(seconds.isFinite ? max(seconds, 0) : 0)
        return total >= 3600
            ? String(format: "%d:%02d:%02d", total / 3600, total / 60 % 60, total % 60)
            : String(format: "%d:%02d", total / 60, total % 60)
    }

    static func playerCaption(_ file: ItemFacts.File, comparing: Bool) -> String {
        if let held = file.heldCopy {
            if let reason = held.waitingReason { return reason }
            guard held.present else { return "\(fileName(file)): \(size(file.bytes)), as it is now. Its new copy is gone, so make it again." }
            let newCopy = held.bytes.map { "new copy \(size($0))" } ?? "new copy"
            return "\(fileName(file)): original \(size(file.bytes)), \(newCopy). The new copy isn't in the library yet."
        }
        if comparing, let before = file.originalBytes {
            return "\(fileName(file)): \(beforeAfter(before, file.bytes))."
        }
        if file.compressed { return "\(fileName(file)): \(size(file.bytes)). Its original backup is deleted." }
        return "\(fileName(file)): \(size(file.bytes)), as it is now."
    }

    static func releaseHoldQuestion(_ file: ItemFacts.File) -> String {
        "Is the earlier run of \(fileName(file)) gone?"
    }

    static func releaseHoldButton(_ file: ItemFacts.File) -> String {
        "Try \(fileName(file)) again"
    }

    static func releaseHoldWarning(_ file: ItemFacts.File) -> String {
        let computer = file.unconfirmedStop?.computer ?? "the computer that ran it"
        return "Mediaforce couldn't confirm that its last picture check on \(computer) ended. If that check is still running, "
            + "it could spoil the new copy. Try again only if you're sure it stopped, for example because \(computer) has "
            + "restarted since. Mediaforce cleans up the unfinished copy and checks the new one as usual. Nothing else changes."
    }

    static func putOriginalBackQuestion(_ file: ItemFacts.File) -> String {
        "Put the original of \(fileName(file)) back?"
    }

    static func forEverySeason(_ show: String) -> String {
        "For every season of \(show)"
    }

    static func soundName(_ key: String) -> String {
        switch key {
        case "keep_surround": "Film"
        case "speech_stereo": "Speech-heavy"
        default: key
        }
    }

    static func soundExplanation(_ key: String?) -> String {
        switch key {
        case "speech_stereo": "Stereo sound, which saves more space. Suits shows that are mostly people talking."
        default: "Keeps surround sound at its usual quality."
        }
    }

    static func stillAiringName(_ mode: String) -> String {
        switch mode {
        case "on": "Yes"
        case "off": "No"
        default: "As listed online"
        }
    }

    static func stillAiringExplanation(_ airing: ItemFacts.StillAiring) -> String {
        let listing = switch airing.airing {
        case true?: " Its online listing says it is still airing."
        case false?: " Its online listing says it has ended."
        case nil: ""
        }
        return "While a show is still airing, Mediaforce leaves its newest season alone until the season ends.\(listing)"
    }
}

extension Words {
    static func workAction(_ action: SampleFacts.Action) -> String {
        switch action {
        case .approve, .makeAgain, .makeSample, .tryAnotherSize, .openSample: "Watch the Sample"
        case .chooseSize: "Choose a Size"
        case .startCompressing: startCompressing
        case .checkFiles: "Check New Files"
        case .reviewFiles: "Review Files"
        case .replaceOriginals: "Replace Originals…"
        case .retryUnfinished: "Queue stopped files with current settings"
        case .decideMotion: "Review Motion"
        }
    }

    static func workQuestion(_ action: WorkAction) -> String {
        switch action {
        case .replaceOriginals: "Replace the originals with the checked copies?"
        default: ""
        }
    }

    static func workButton(_ action: WorkAction) -> String {
        switch action {
        case .replaceOriginals: "Replace Originals"
        default: ""
        }
    }

    static func workDetail(_ action: WorkAction) -> String {
        switch action {
        case .replaceOriginals:
            "Each checked copy takes its original's place in the library. The originals become backups you can put back until you delete them."
        default: ""
        }
    }

    static func workRefused(_ action: WorkAction) -> String {
        switch action {
        case .startCompressing: "Compressing didn't start"
        case .checkFiles: "Nothing was checked"
        case .replaceOriginals: "No originals were replaced"
        case .retryUnfinished: "Nothing was retried"
        }
    }
}

extension Words {
    static let seasonsHeading = "Seasons"
    static let viewLabel = "View"
    static let tableView = "Show as a table"
    static let posterView = "Show as posters"
    static let searchMedia = "Search"
    static let noMatchingMedia = "Nothing matches."
    static let clearFilters = "Clear Filters"

    static func mediaKind(_ kind: MediaKind) -> String {
        switch kind {
        case .everything: "Everything"
        case .tv: "TV shows"
        case .movies: "Movies"
        case .other: "VR & 3D"
        }
    }
}

// The page for how each kind of content should look.
extension Words {
    static let howItShouldLook = "How it should look"
    static let titlesOfThisKind = "Titles with this look"
    static let fourK = "4K"
    static let keepFourK = "Keep 4K"
    static func bringDownTo(_ height: Int) -> String { "Bring down to \(height)p" }
    static let approvedShow = "Approved"
    static let ownSampleApproved = "Own sample approved"

    static func kindTitleDetail(_ show: KindsFacts.Show, approvedShows: [String]?) -> String {
        guard approvedShows?.contains(show.prefix) == true else { return size(show.waitingBytes) }
        return show.isMovie ? ownSampleApproved : "Has season approval"
    }
    // Stopping removes the shared setting, so each show of the kind goes back to its own sample.
    static let stopUsingKind = "Decide Each Title Separately"
    static let kindRefusedTitle = "Mediaforce didn't use that setting"
    static let ok = "OK"
    static let backOneFrame = "Back one frame"
    static let backOneFrameHelp = "Back one frame (,)"
    static let forwardOneFrame = "Forward one frame"
    static let forwardOneFrameHelp = "Forward one frame (.)"
    static let fullScreen = "Full screen"
    static let fullScreenHelp = "Full screen (F). Press Escape to come back."
    static let exitFullScreen = "Exit full screen"
    static let actualSize = "Actual size"
    static let actualSizeHelp = "Show every pixel. Both sides pan together."
    static func oneAtATimeHelp(_ other: String) -> String {
        "Click the picture to switch between the original and the \(other.lowercased())"
    }
    static let couldNotPlayEpisode = "Couldn't play this file."
    static let couldNotPlaySample = "Couldn't play this moment of the sample."
    static let gettingSampleReady = "Getting the sample ready to play"
    static let gettingEpisodeReady = "Getting the file ready to play"
    static let notMeasuredTitle = "Not measured yet"
    static let showEverything = "Show Everything"

    static func kindName(_ code: String) -> String {
        switch code {
        case "live_action": "Live action"
        case "cartoon": "Cartoons"
        default: code.replacingOccurrences(of: "_", with: " ").capitalized
        }
    }

    /// The shows and movies a look covers, counted apart: "3 shows", "2 movies" or both.
    static func kindMembers(_ kind: KindsFacts.Kind) -> [String] {
        let movies = kind.shows.filter(\.isMovie).count
        let shows = kind.shows.count - movies
        if kind.shows.isEmpty { return [count(0, "title")] }
        return [shows > 0 ? count(shows, "show") : nil, movies > 0 ? count(movies, "movie") : nil].compactMap { $0 }
    }

    static func kindSubtitle(_ kind: KindsFacts.Kind) -> String {
        (kindMembers(kind) + [size(kind.waitingBytes)]).joined(separator: " · ")
    }

    static func useForKind(_ code: String) -> String {
        "Use for All \(code == "live_action" ? "Live Action" : kindName(code))"
    }

    static func sizeSetting(_ setting: KindsFacts.Setting) -> String {
        guard let megabytes = setting.sizeGoalMb else { return "its approved size" }
        let amount = "\(Int(megabytes.rounded())) MB"
        return setting.sizeGoalMode == "normalized" ? "\(amount) per 45 minutes" : "\(amount) per file"
    }

    static func showSetting(_ show: String, _ setting: KindsFacts.Setting) -> String {
        "\(show)'s setting: \(sizeSetting(setting))"
    }

    static func kindDecided(_ approval: KindsFacts.Approval) -> String {
        let show = String(approval.showPrefix.split(separator: "/").last ?? "")
        let decided = day(approval.approvedAt)
        return "Decided \(decided.isEmpty ? "" : "\(decided). ")\(showSetting(show, approval.setting))"
    }

    static func decidedShowByShow(_ code: String) -> String {
        code == "cartoon" ? "Each cartoon is decided on its own." : "Each title is decided on its own."
    }

    static func kindEmpty(_ code: String) -> String {
        "Nothing measures as \(kindName(code).lowercased()) yet."
    }

    static let kindNothingToWatch = "No file made with this setting is available to compare yet."
    static let makeASample = "Make a Sample"

    static func makeSampleOf(_ show: String) -> String {
        "Make a Sample of \(show)"
    }

    static func kindRefusal(_ code: String?) -> String {
        switch code {
        case "sample_changed": "The approved sample changed before it could be used for this kind. The kind wasn't changed."
        case "approval_not_current": "The approval has changed. Review the sample again first."
        case "size_goal_not_scalable": "That size is fixed per file, so it can’t carry to other titles."
        case "source_kind_differs": "That sample was made for a different kind of content."
        case "no_folder_approval": "This title has no approved sample of its own."
        case "kind_is_one_time": "Each title needs its own approved sample."
        default: "Mediaforce didn't say why."
        }
    }

    static func watchShow(_ show: String) -> String { "Play \(show)" }
    static func openShow(_ show: String) -> String { "Open \(show)" }

    static func notMeasured(_ items: Int) -> String {
        "\(items.formatted()) not measured yet"
    }

    static let leftOutReason = "not measured yet"

    static func playerLayout(_ layout: CompareLayout) -> String {
        switch layout {
        case .sideBySide: "Side by side"
        case .wipe: "Wipe"
        case .oneAtATime: "One at a time"
        }
    }
}

/// Needs you: each thing named, its question in a few words, and the answers.
extension Words {
    static let nothingNeedsYou = "Nothing needs you"
    static let watchFirst = "Watch first"
    static let watchIt = "Watch it"
    static let chooseSettings = "Choose settings"
    static let chooseDetail = "Choose detail"
    static let chooseAnotherShow = "Choose another title"
    static let openSample = "Open sample"
    static let showFile = "Show file"
    static let showSeason = "Show season"
    static let showComputer = "Show computer"
    static let reviewFileList = "Review file list"
    static let reviewAndDelete = "Review and delete"
    static let originalFiles = "Original files"
    static let originalBackups = "Original backups"
    static let backupsAsk = "Delete them to free the space?"
    static let firstSampleDetailAsk = "Choose how much detail its first sample keeps."
    static func sampleNeedsRemaking(_ status: String?) -> Bool {
        ["missing_clips", "failed", "stopped", "needs_attention"].contains(status)
    }

    static let remakeSampleAsk = "Make a new sample to watch."
    static let firstSampleStopped = "Its first sample stopped."
    static let sampleStopped = "Its sample stopped."
    static let spaceCovered = "The space this covers"

    static func needsYouCount(_ count: Int) -> String {
        count == 0 ? "" : "\(count) waiting"
    }

    /// A show's, season's or file's own name: the last folder of its path.
    static func lastFolder(_ path: String) -> String {
        path.split(separator: "/").last.map(String.init) ?? path
    }

    static func useSettingsAsk(_ setting: KindsFacts.Setting?) -> String {
        guard let setting else { return "Use settings from another title?" }
        return "Use \(setting.name)'s settings, \(sizeSetting(setting))?"
    }

    static func useForShows(_ kind: KindsFacts.Kind) -> String {
        guard kind.shows.count != 1 else { return kind.shows[0].isMovie ? "Use for this movie" : "Use for this show" }
        return "Use for all \(kindMembers(kind).joined(separator: " and "))"
    }

    /// A sample ready to watch, named by its season, or by its show and season when the row is a group's.
    static func sampleReadyAsk(show: String? = nil, season: String?) -> String {
        switch (show, season) {
        case let (show?, season?): "The sample from \(show), \(season) is ready."
        case let (nil, season?): "\(season)'s sample is ready."
        default: "Its sample is ready."
        }
    }

    static func firstSampleSizeAsk(_ season: String?) -> String {
        season.map { "Choose a size for \($0)'s first sample." } ?? "Choose a size for its first sample."
    }

    static func sampleSizeAsk(_ failure: String?) -> String {
        "\(sampleFailure(failure) ?? "It can't reach its size goal and still look right.") Choose a size."
    }

    static func sampleCannotDecideGroup(_ show: String?) -> String {
        "\(show.map { "\($0)'s sample" } ?? "This sample") can't decide the whole group."
    }

    static func sizeQuestionAsk(_ file: ItemFacts.File, _ question: ItemFacts.SizeQuestion) -> String {
        "\(fileName(file)) needs \(size(question.smallestQualitySafeBytes)) to look right, more than its \(size(question.goalBytes)) goal."
    }

    static func sizeHeldAsk(_ file: ItemFacts.File) -> String {
        "\(fileName(file)) came out much smaller than its sample."
    }

    static func heldFileAsk(_ file: ItemFacts.File) -> String {
        "\(fileName(file)) is on hold until \(file.unconfirmedStop?.computer ?? "its computer") is checked."
    }

    static func computerAsk(_ computer: MainWindowFacts.Computer) -> String {
        computerFixHelp(computer.state) ?? computer.attentionReason ?? "\(computerState(computer.state))."
    }

    static func originalsAsk(_ preview: OriginalPreview) -> String {
        if let problem = preview.problem { return problem }
        guard let list = try? preview.fileList() else { return "This file list changed. Prepare it again before confirming." }
        return "Confirm \(count(list.items.count, "file")) \(list.items.count == 1 ? "was" : "were") acquired independently."
    }
}

extension Words {
    static func forecastWait(_ file: ActivityFacts.File) -> String {
        if let detail = file.waitingDetail { return detail }
        switch file.waitingCode {
        case "paused": return "Paused. Starts after you resume work"
        case "storage": return "Waiting for shared storage"
        case "work_window": return "Waiting for a computer with an open work window"
        case "retry_check": return "Waiting for its retry check"
        case "unknown_start": return "Start time and computer are not known yet"
        default: return "Start time is not known yet"
        }
    }
}

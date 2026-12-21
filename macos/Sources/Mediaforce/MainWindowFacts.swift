import Foundation

struct MainWindowFacts: Decodable, Sendable {
    let observedAt: String
    var work: Work
    private let windowLibrary: Library?
    var library: Library { windowLibrary ?? .empty }
    let spaceSaved: SpaceSaved
    let recentlyFinishedSeasons: [FinishedSeason]
    private let recentlyFinished: [FinishedSeason]?
    var finishedLately: [FinishedSeason] { recentlyFinished ?? recentlyFinishedSeasons }
    private let windowBiggestNotStarted: [NotStartedTitle]?
    var biggestNotStarted: [NotStartedTitle] { windowBiggestNotStarted ?? [] }
    let samples: Samples
    let computers: [Computer]
    private let windowEvents: [Event]?
    var events: [Event] { windowEvents ?? [] }
    let lastChange: Event?
    let originalBackups: OriginalBackups
    let keptOriginal: KeptOriginal
    var originalPreviews: [OriginalPreview]?

    private enum CodingKeys: String, CodingKey {
        case observedAt, work, spaceSaved, recentlyFinishedSeasons, recentlyFinished, samples
        case computers, lastChange, originalBackups, keptOriginal, originalPreviews
        case windowBiggestNotStarted = "biggestNotStarted"
        case windowEvents = "events"
        case windowLibrary = "library"
    }

    mutating func settleSizeQuestion(_ file: ItemFacts.File, in details: inout ItemFacts, allowLarger: Bool) {
        guard details.settleSizeQuestion(file, allowLarger: allowLarger) else { return }
        work.filesNeedingYou.removeAll { $0.libraryItemId == file.id }
        work.seasonsNeedingYou.removeAll { season in
            let folder = season.prefix + "/"
            guard season.action == "review_files", file.relPath.hasPrefix(folder),
                  details.prefix == season.prefix || season.prefix.hasPrefix(details.prefix + "/") else { return false }
            return !details.files.contains { sibling in
                sibling.relPath.hasPrefix(folder) && (sibling.needsMotionChoice || (sibling.needsYou && sibling.needsFileDecision != false))
            }
        }
    }

    struct Work: Decodable, Sendable {
        let state: String
        let pausedByOwner: Bool
        // The seasons or titles whose files wait on paused original-file checks, each named once.
        var pausedCheckSeasons: [Season] = []
        var checksPaused: Bool { !pausedCheckSeasons.isEmpty }
        let stopReasons: [String]
        let runningCount: Int
        // The seasons or titles being compressed now, each named once.
        var runningSeasons: [Season] = []
        let waitingCount: Int
        var originalCheckWaitReasons: [String] = []
        var replacementProblems: [ReplacementProblem] = []
        var animationFailures: [AnimationFailure] = []
        var kindsNeedingYou: [PendingKind] = []
        var needsGenreSoundDecision: Bool
        var titlesNeedingYou: [WaitingTitle] = []
        var filesNeedingYou: [WaitingFile] = []
        var seasonsNeedingYou: [TVShowsFacts.Season] = []

        private enum CodingKeys: String, CodingKey {
            case replacementProblems, titlesNeedingYou, filesNeedingYou
            case state, pausedByOwner, pausedCheckSeasons, stopReasons, runningCount, runningSeasons, waitingCount, originalCheckWaitReasons, seasonsNeedingYou, animationFailures, kindsNeedingYou, needsGenreSoundDecision
        }

        init(from decoder: Decoder) throws {
            let container = try decoder.container(keyedBy: CodingKeys.self)
            state = try container.decode(String.self, forKey: .state)
            pausedByOwner = try container.decode(Bool.self, forKey: .pausedByOwner)
            pausedCheckSeasons = try container.decodeIfPresent([Season].self, forKey: .pausedCheckSeasons) ?? []
            stopReasons = try container.decode([String].self, forKey: .stopReasons)
            runningCount = try container.decode(Int.self, forKey: .runningCount)
            runningSeasons = try container.decodeIfPresent([Season].self, forKey: .runningSeasons) ?? []
            waitingCount = try container.decode(Int.self, forKey: .waitingCount)
            originalCheckWaitReasons = try container.decodeIfPresent([String].self, forKey: .originalCheckWaitReasons) ?? []
            replacementProblems = try container.decodeIfPresent([ReplacementProblem].self, forKey: .replacementProblems) ?? []
            animationFailures = try container.decodeIfPresent([AnimationFailure].self, forKey: .animationFailures) ?? []
            kindsNeedingYou = try container.decodeIfPresent([PendingKind].self, forKey: .kindsNeedingYou) ?? []
            needsGenreSoundDecision = try container.decodeIfPresent(Bool.self, forKey: .needsGenreSoundDecision) ?? false
            titlesNeedingYou = try container.decodeIfPresent([WaitingTitle].self, forKey: .titlesNeedingYou) ?? []
            filesNeedingYou = try container.decodeIfPresent([WaitingFile].self, forKey: .filesNeedingYou) ?? []
            seasonsNeedingYou = try container.decodeIfPresent([TVShowsFacts.Season].self, forKey: .seasonsNeedingYou) ?? []
        }
    }

    struct WaitingTitle: Decodable, Sendable {
        let prefix: String
        let title: String
        let state: String
        let bytes: Int64
        var action: String? = nil
        let fileChoices: [String]?
        var fileChoiceNames: [String: String]?
        let reason: String?
        var noticeID: String { "title:\(prefix):\(reason ?? state)" }
        var question: String {
            switch reason {
            case "destination_conflict": "Check where the compressed file would be saved."
            case "other_profile": "Check the files and compression settings for this title."
            case "sample_review": "Review this title’s sample."
            default: Words.movieState(state, action)
            }
        }
    }

    struct WaitingFile: Decodable, Sendable {
        let prefix: String
        let showPrefix: String
        let show: String
        let libraryItemId: Int
        var place: Place { .item(showPrefix, file: libraryItemId) }
    }

    struct ReplacementProblem: Decodable, Sendable {
        var displayName: String?
        let path: String
        let state: String
    }

    struct AnimationFailure: Decodable, Sendable {
        let prefix: String
        var reason: String? = nil
    }

    struct PendingKind: Decodable, Sendable {
        let kind: String
        let sampleSeason: String?
        let sampleStatus: String?
        let sampleReady: Bool?
        let oneTime: Bool?
        let settingsAvailable: Bool?
        let sampleStartPrefix: String?
    }

    struct Library: Decodable, Sendable {
        static let empty = Library(
            tv: TV(showCount: 0, seasonCount: 0, episodeCount: 0, totalBytes: 0, originalBytes: 0),
            movies: Movies(titleCount: 0, totalBytes: 0, originalBytes: 0),
            other: Other(itemCount: 0, totalBytes: 0, originalBytes: 0)
        )

        let tv: TV
        let movies: Movies
        let other: Other

        struct TV: Decodable, Sendable {
            let showCount: Int
            let seasonCount: Int
            let episodeCount: Int
            let totalBytes: Int64
            let originalBytes: Int64
        }

        struct Movies: Decodable, Sendable {
            let titleCount: Int
            let totalBytes: Int64
            let originalBytes: Int64
        }

        struct Other: Decodable, Sendable {
            let itemCount: Int
            let totalBytes: Int64
            let originalBytes: Int64
        }
    }

    struct SpaceSaved: Decodable, Sendable {
        let bytes: Int64
        let history: SavingsHistory?
        let itemCount: Int
        let episodeCount: Int
        let seasonCount: Int
    }

    struct Season: Decodable, Sendable, Hashable {
        let prefix: String
        let showPrefix: String
        let show: String
        let seasonFolder: String?
        let season: Int?
    }

    struct FinishedSeason: Decodable, Sendable, Identifiable {
        let prefix: String
        let showPrefix: String
        let show: String
        let season: Int?
        let episodeCount: Int
        let keptOriginalCount: Int
        let bytesSaved: Int64
        let finishedAt: String?
        let mediaType: String?
        var id: String { prefix }
        var kind: MediaKind { mediaType.map(MediaKind.init(libraryType:)) ?? .tv }
        var keptEntirelyOriginal: Bool { episodeCount == 0 && keptOriginalCount > 0 }
    }

    struct NotStartedTitle: Decodable, Sendable, Identifiable {
        let showPrefix: String
        let show: String
        let bytes: Int64
        let episodeCount: Int
        let seasonCount: Int
        let waitingSamplePrefix: String?
        let mediaType: String?
        var kind: MediaKind { mediaType.map(MediaKind.init(libraryType:)) ?? .tv }
        var id: String { showPrefix }
    }

    struct Samples: Decodable, Sendable {
        let waitingOnYou: [Sample]
        private let windowApprovedNotStarted: [Sample]?
        var approvedNotStarted: [Sample] { windowApprovedNotStarted ?? [] }

        private enum CodingKeys: String, CodingKey {
            case waitingOnYou
            case windowApprovedNotStarted = "approvedNotStarted"
        }
    }

    struct Sample: Decodable, Sendable, Identifiable {
        let prefix: String
        let showPrefix: String
        let show: String
        let season: Int?
        let state: String?
        let action: String?
        let failure: String?
        var id: String { prefix }
    }

    struct Computer: Decodable, Sendable, Identifiable {
        let key: String
        let name: String?
        let platform: String?
        let state: String
        let runningCount: Int
        let scheduleOpensAt: String?
        let attentionReason: String?
        let attentionSince: String?
        let needsYou: Bool
        var id: String { key }

        private enum CodingKeys: CodingKey {
            case key, name, platform, state, runningCount, scheduleOpensAt, attentionReason, attentionSince, needsYou
        }

        init(from decoder: Decoder) throws {
            let container = try decoder.container(keyedBy: CodingKeys.self)
            key = try container.decode(String.self, forKey: .key)
            name = try container.decodeIfPresent(String.self, forKey: .name)
            platform = try container.decodeIfPresent(String.self, forKey: .platform)
            state = try container.decode(String.self, forKey: .state)
            runningCount = try container.decode(Int.self, forKey: .runningCount)
            scheduleOpensAt = try container.decodeIfPresent(String.self, forKey: .scheduleOpensAt)
            attentionReason = try container.decodeIfPresent(String.self, forKey: .attentionReason)
            attentionSince = try container.decodeIfPresent(String.self, forKey: .attentionSince)
            needsYou = try container.decodeIfPresent(Bool.self, forKey: .needsYou) ?? false
        }
    }

    struct Event: Decodable, Sendable, Identifiable {
        let id: Int
        let kind: String
        let at: String
        let relPath: String
        var displayName: String?
        let mediaType: String?
        var itemPrefix: String { season?.prefix ?? relPath }
        let season: Season?
        let bytesSaved: Int64?
    }

    struct OriginalBackups: Decodable, Sendable {
        let count: Int
        let bytes: Int64
    }

    struct KeptOriginal: Decodable, Sendable {
        let keptItemCount: Int
        var kept: [KeptSeason] = []
        var held: [HeldSeason] = []

        enum CodingKeys: CodingKey {
            case keptItemCount, kept, held
        }

        init(from decoder: Decoder) throws {
            let container = try decoder.container(keyedBy: CodingKeys.self)
            keptItemCount = try container.decode(Int.self, forKey: .keptItemCount)
            kept = try container.decodeIfPresent([KeptSeason].self, forKey: .kept) ?? []
            held = try container.decodeIfPresent([HeldSeason].self, forKey: .held) ?? []
        }
    }

    struct KeptSeason: Decodable, Sendable, Identifiable {
        let prefix: String
        let show: String
        let season: Int?
        let reason: String
        let itemCount: Int
        var id: String { "\(prefix):\(reason)" }
    }

    struct HeldSeason: Decodable, Sendable, Identifiable {
        let prefix: String
        let show: String
        let season: Int?
        let reasons: [String]
        var id: String { prefix }
    }
}

extension JSONDecoder {
    static let mediaforce: JSONDecoder = {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return decoder
    }()
}

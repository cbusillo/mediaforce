import Foundation

struct TVShowsFacts: Decodable, Sendable {
    let shows: [Show]

    struct Show: Decodable, Sendable, Identifiable {
        let showPrefix: String
        let show: String
        let seasonCount: Int
        let episodeCount: Int
        let bytes: Int64
        let estimatedSavedBytes: Int64?
        let seasons: [Season]
        // Files directly in the show's folder, which no season covers; nil when there are none.
        let looseFiles: LooseFiles?
        var id: String { showPrefix }

        var stateGroup: LibraryStateGroup { LibraryStateGroup(seasons) }
        var stateRank: Int { stateGroup.rawValue }
        var estimatedSavedSortBytes: Int64 { estimatedSavedBytes ?? -1 }

        func matches(_ search: String) -> Bool {
            search.isEmpty || show.localizedStandardContains(search)
                || seasons.contains { $0.folder.localizedStandardContains(search) }
        }
    }

    struct LooseFiles: Decodable, Sendable {
        let state: String
        let episodeCount: Int
        let bytes: Int64
    }

    struct Season: Decodable, Sendable, Identifiable {
        let prefix: String
        let season: Int?
        let state: String?
        let waitDetail: String?
        let action: String?
        let failure: String?
        let tone: String?
        let episodeCount: Int
        let bytes: Int64
        let needsYou: Bool
        var checksOnly = false
        var id: String { prefix }

        enum CodingKeys: CodingKey {
            case prefix, season, state, waitDetail, action, failure, tone, episodeCount, bytes, needsYou, checksOnly
        }

        init(from decoder: Decoder) throws {
            let container = try decoder.container(keyedBy: CodingKeys.self)
            prefix = try container.decode(String.self, forKey: .prefix)
            season = try container.decodeIfPresent(Int.self, forKey: .season)
            state = try container.decodeIfPresent(String.self, forKey: .state)
            waitDetail = try container.decodeIfPresent(String.self, forKey: .waitDetail)
            action = try container.decodeIfPresent(String.self, forKey: .action)
            failure = try container.decodeIfPresent(String.self, forKey: .failure)
            tone = try container.decodeIfPresent(String.self, forKey: .tone)
            episodeCount = try container.decode(Int.self, forKey: .episodeCount)
            bytes = try container.decode(Int64.self, forKey: .bytes)
            needsYou = try container.decodeIfPresent(Bool.self, forKey: .needsYou) ?? false
            checksOnly = try container.decodeIfPresent(Bool.self, forKey: .checksOnly) ?? false
        }

        static let sampleActions: Set<String> = ["make_sample", "retry_sample", "choose_size"]

        var folder: String { prefix.split(separator: "/").last.map(String.init) ?? prefix }
        var showName: String { prefix.split(separator: "/").dropFirst().first.map(String.init) ?? prefix }

        var opensSample: Bool {
            ["ready_to_compare", "needs_test", "ready_to_make"].contains(state)
                || state.map(SampleFacts.sampleMakingStates.contains) == true
                || (state == "needs_help" && action.map(Self.sampleActions.contains) == true)
        }
    }
}

// The web library's four state groups, shared by the TV shows and Movies pages.
enum LibraryStateGroup: Int, CaseIterable, Identifiable {
    // Last: what Mediaforce can't compress yet is neither waiting for it nor for the Director.
    case needsYou, inProgress, readyToCompress, noActiveWork, cannotCompressYet

    var id: Int { rawValue }
}

struct LibraryPageState: Decodable, Sendable {
    let key: String
    let tone: String?
    let needsYou: Bool
}

extension LibraryStateGroup {
    init(state: String?, tone: String? = nil, needsYou: Bool?, viewOnly: Self = .noActiveWork) {
        if needsYou ?? ["cannot_start", "needs_file_choice", "needs_motion_choice", "needs_attention"].contains(state) {
            self = .needsYou
        } else if tone == "active" || state == "sample_waiting" || state == "compressing" {
            self = .inProgress
        } else if tone == "ready" || state == "needs_test" || state == "ready" {
            self = .readyToCompress
        } else {
            self = state == "view_only" ? viewOnly : .noActiveWork
        }
    }

    init(_ seasons: [TVShowsFacts.Season]) {
        self = seasons.map { Self(state: $0.state, tone: $0.tone, needsYou: $0.needsYou) }
            .min { $0.rawValue < $1.rawValue } ?? .noActiveWork
    }
}

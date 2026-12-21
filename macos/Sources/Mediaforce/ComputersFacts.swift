import Foundation

/// What the server knows about each computer for the Computers pages, from the shared model: what it is, when it
/// last answered, what it is doing, when it works, what it has done, and the fixes it offers.
struct ComputersFacts: Decodable, Sendable {
    struct UpdateWait: Decodable, Sendable {
        let originals: [String]
        let otherWork: [String]
    }

    let observedAt: String?
    let updateWait: UpdateWait?
    let computers: [Machine]

    struct Machine: Decodable, Sendable, Identifiable {
        let key: String
        let name: String?
        let model: String?
        let thisMac: Bool
        let platform: String?
        let lastAnsweredAt: String?
        let abilities: [String]
        let libraryKinds: [String]
        let storage: String
        let window: Window
        let done: Done
        let hourTakesSeconds: Int?
        let recent: [File]
        /// The same fields `/api/hosts` gives, so the fixes follow one rule.
        let host: HostsFacts.Host
        var id: String { key }

        private enum CodingKeys: String, CodingKey {
            case key, name, model, thisMac, platform, lastAnsweredAt, abilities, libraryKinds, storage, window, done,
                 hourTakesSeconds, recent
        }

        init(from decoder: Decoder) throws {
            let container = try decoder.container(keyedBy: CodingKeys.self)
            key = try container.decode(String.self, forKey: .key)
            name = try container.decodeIfPresent(String.self, forKey: .name)
            model = try container.decodeIfPresent(String.self, forKey: .model)
            thisMac = try container.decode(Bool.self, forKey: .thisMac)
            platform = try container.decodeIfPresent(String.self, forKey: .platform)
            lastAnsweredAt = try container.decodeIfPresent(String.self, forKey: .lastAnsweredAt)
            abilities = try container.decode([String].self, forKey: .abilities)
            libraryKinds = try container.decode([String].self, forKey: .libraryKinds)
            storage = try container.decode(String.self, forKey: .storage)
            window = try container.decode(Window.self, forKey: .window)
            done = try container.decode(Done.self, forKey: .done)
            hourTakesSeconds = try container.decodeIfPresent(Int.self, forKey: .hourTakesSeconds)
            recent = try container.decode([File].self, forKey: .recent)
            host = try HostsFacts.Host(from: decoder)
        }

        var compresses: Bool { abilities.contains("encode_queue") }
        var makesSamples: Bool { abilities.contains("sample_calibration") }
    }

    struct Window: Decodable, Sendable {
        let name: String
        let open: Bool
        let closesAt: String?
        let opensAt: String?
        let week: [Span]

        /// When the next window that opens at `opensAt` closes again.
        var nextClosesAt: String? {
            guard let opensAt, let start = ActivityFacts.date(opensAt) else { return nil }
            return week.first { ActivityFacts.date($0.startsAt) == start }?.endsAt
        }
    }

    struct Span: Decodable, Sendable {
        let startsAt: String
        let endsAt: String
    }

    struct Done: Decodable, Sendable {
        let today: Tally
        let week: Tally
        let all: Tally
        let since: String?
    }

    struct Tally: Decodable, Sendable {
        let files: Int
        let bytesSaved: Int64
    }

    /// A file compressing now, or one finished; named by its show, season and episode rather than its file name.
    struct File: Decodable, Sendable, Identifiable {
        let prefix: String
        let showPrefix: String
        let show: String
        let season: Int?
        let episode: Int?
        let stage: String?
        let progress: Double?
        let finishesAt: String?
        let fileCount: Int?
        let finishedAt: String?
        let bytesSaved: Int64?
        let replaced: Bool?
        let job: String?
        let run: String?
        let title: String?
        let startsAt: String?
        let computerKey: String?
        let computerName: String?
        let waitingCode: String?
        let waitingDetail: String?
        var id: String { job ?? "\(prefix)/\(episode ?? 0)/\(finishedAt ?? "")" }
        var progressWhileCompressing: Double? { stage == "compressing" ? progress : nil }
        var displayTitle: String { title ?? Words.fileTitle(self) }

        private enum CodingKeys: String, CodingKey {
            case prefix, showPrefix, show, season, episode, stage, progress, finishesAt, fileCount, finishedAt, bytesSaved, replaced, run
            case title, startsAt, computerKey, computerName, waitingCode, waitingDetail
            case job = "id"
        }
        var mediaKind: MediaKind { MediaKind(rawValue: String(prefix.split(separator: "/").first ?? "")) ?? .other }
    }
}

struct RunningFacts: Decodable, Sendable {
    let files: [String: [ComputersFacts.File]]

    func on(_ computer: String) -> [ComputersFacts.File] { files[computer] ?? [] }
}

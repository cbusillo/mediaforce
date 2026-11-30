import Foundation

struct MoviesFacts: Decodable, Sendable {
    let movies: [Movie]

    struct Movie: Decodable, Sendable, Identifiable {
        let prefix: String
        let title: String
        let library: String?
        let fileCount: Int
        let bytes: Int64
        let estimatedSavedBytes: Int64?
        let state: String
        var needsYou: Bool? = nil
        var id: String { prefix }

        var stateGroup: LibraryStateGroup { LibraryStateGroup(movieState: state, needsYou: needsYou) }
        var stateRank: Int { stateGroup.rawValue }
        var estimatedSavedSortBytes: Int64 { estimatedSavedBytes ?? -1 }

        func matches(_ search: String) -> Bool {
            search.isEmpty || title.localizedStandardContains(search)
        }
    }
}

extension LibraryStateGroup {
    // Groups the server's movie state codes the way the web library groups movies.
    init(movieState code: String, needsYou: Bool? = nil) {
        if needsYou ?? ["cannot_start", "needs_file_choice", "needs_motion_choice", "needs_attention"].contains(code) {
            self = .needsYou
            return
        }
        switch code {
        case "compressing": self = .inProgress
        case "ready": self = .readyToCompress
        default: self = .noActiveWork
        }
    }
}

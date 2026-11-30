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

        var tone: String? = nil
        var action: String? = nil
        var stateGroup: LibraryStateGroup {
            LibraryStateGroup(state: state, tone: tone, needsYou: needsYou)
        }
        var stateRank: Int { stateGroup.rawValue }
        var estimatedSavedSortBytes: Int64 { estimatedSavedBytes ?? -1 }

        func matches(_ search: String) -> Bool {
            search.isEmpty || title.localizedStandardContains(search)
        }
    }
}

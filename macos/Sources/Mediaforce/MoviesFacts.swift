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

        var pageState: LibraryPageState? = nil
        var stateGroup: LibraryStateGroup {
            LibraryStateGroup(state: pageState?.key ?? state, tone: pageState?.tone, needsYou: pageState?.needsYou ?? needsYou)
        }
        var stateRank: Int { stateGroup.rawValue }
        var estimatedSavedSortBytes: Int64 { estimatedSavedBytes ?? -1 }

        func matches(_ search: String) -> Bool {
            search.isEmpty || title.localizedStandardContains(search)
        }
    }
}

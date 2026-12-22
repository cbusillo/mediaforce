import SwiftUI

/// TV shows, movies and VR & 3D together: how work is going, the sizes, what finished and what waits. Each library's
/// own list is under Library in the sidebar.
struct LibraryPage: View {
    let model: MainWindowModel
    private var listing: MediaListing { MediaListing(model: model) }
    let open: (Place) -> Void

    private func recentlyFinished(_ facts: MainWindowFacts) -> [MainWindowFacts.FinishedSeason] {
        var titles: Set<String> = []
        return Array(facts.finishedLately.filter { titles.insert($0.showPrefix).inserted }.prefix(6))
    }

    var body: some View {
        PageFrame(title: Words.library, subtitle: model.summary.map(Words.workHeadline) ?? "") {
            if let facts = model.summary {
                if Words.workExplanation(facts) != nil || facts.lastChange != nil {
                    WorkStatus(facts: facts, open: open)
                }
                if let library = model.library.facts {
                    StorageBar(library: library.library, saved: facts.spaceSaved.bytes, kind: .everything, listing: listing, open: open)
                    Button("Browse all", action: { open(.media) }).buttonStyle(QuietLinkStyle())
                    FinishedShelf(items: recentlyFinished(facts), posters: model.posters, open: open)
                    if !library.approvedNotStarted.isEmpty {
                        SampleShelf(facts: facts, samples: library.approvedNotStarted, posters: model.posters) { open(.sample($0)) }
                    }
                    BiggestTable(titles: library.biggestNotStarted, samples: facts.samples.waitingOnYou, posters: model.posters, open: open)
                }
            }
            LibraryFactsNotice(model: model)
            if listing.loading { ProgressView() }
            ForEach(listing.unavailable) { kind in
                Text(Words.libraryReadFailure(kind, hasPrevious: listing.hasLoaded(kind)))
                    .font(.callout).foregroundStyle(.secondary)
            }
            if listing.truncated {
                Text(Words.otherMediaTruncated).font(.callout).foregroundStyle(.secondary)
            }
            if let events = model.library.facts.map({ Array($0.events.prefix(4)) }), !events.isEmpty {
                Latest(events: events, posters: model.posters, open: open)
            }
        }
        .task { await listing.follow() }
        .task { await model.follow(model.library) }
    }
}


struct LibraryFactsNotice: View {
    let model: MainWindowModel

    var body: some View {
        if model.library.failed {
            StaleNotice(connection: .failing, lastHeard: model.library.lastHeard)
        }
    }
}

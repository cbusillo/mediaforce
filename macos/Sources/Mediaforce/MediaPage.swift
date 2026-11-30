import SwiftUI

/// Everything in the selected library in one list: TV shows, movies and VR & 3D, with a state filter and search,
/// shown as a table or as poster shelves. Each row opens that show's, movie's or folder's page. One library's list
/// leads with its sizes and what it can save.
struct MediaPage: View {
    let model: MainWindowModel
    enum Scope {
        case library(MediaKind), unmeasured([KindsFacts.UnmeasuredItem])

        var kind: MediaKind {
            if case .library(let kind) = self { return kind }
            return .everything
        }

        var title: String {
            switch self {
            case .library(let kind): kind == .everything ? Words.library : Words.mediaKind(kind)
            case .unmeasured: Words.notMeasuredTitle
            }
        }

        func rows(in library: [MediaRow]) -> [MediaRow] {
            switch self {
            case .library(let kind): kind.rows(in: library)
            case .unmeasured(let items): MediaRow.unmeasured(items, library: library)
            }
        }
    }

    var scope = Scope.library(.everything)
    var showEverything: () -> Void = {}
    @AppStorage("mediaPageView") private var view = MediaView.table
    @State private var search = ""
    @State private var listing = MediaListing()
    @State var stateGroup: LibraryStateGroup?
    let openItem: (String) -> Void

    var body: some View {
        let rows = scope.rows(in: listing.rows)
        let visible = visibleRows(rows)
        PageFrame(title: scope.title,
                  subtitle: listing.hasLoaded || !rows.isEmpty ? Words.shown(visible.count, of: rows.count, "item") : "",
                  scrolls: view != .table) {
            if case .library(let kind) = scope, kind != .everything, let facts = model.facts {
                StorageBar(facts: facts, kind: kind, listing: listing)
            }
            if rows.contains(where: { $0.state == .cannotCompressYet }) {
                Text(Words.cannotCompressVRYet).foregroundStyle(.secondary)
            }
            if listing.loading { ProgressView() }
            ForEach(listing.unavailable) { kind in
                Text(Words.libraryReadFailure(kind, hasPrevious: listing.hasLoaded(kind)))
                    .font(.callout).foregroundStyle(.secondary)
            }
            HStack(spacing: 12) {
                LibraryStatePicker(selection: $stateGroup)
                if stateGroup != nil || !search.isEmpty {
                    Button(Words.clearFilters) { stateGroup = nil; search = "" }
                }
                Spacer()
                TextField(Words.searchMedia, text: $search)
                    .textFieldStyle(.roundedBorder)
                    .frame(width: 220)
                Picker(Words.viewLabel, selection: $view) {
                    Image(systemName: "list.bullet").help(Words.tableView).tag(MediaView.table)
                    Image(systemName: "square.grid.2x2").help(Words.posterView).tag(MediaView.posters)
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .fixedSize()
            }
            if case .unmeasured = scope {
                Button(Words.showEverything, action: showEverything).buttonStyle(QuietLinkStyle()).font(.callout)
            }
            if listing.truncated {
                Text(Words.otherMediaTruncated)
                    .font(.callout)
                    .foregroundStyle(.secondary)
            }
            if visible.isEmpty && listing.hasLoaded && listing.unavailable.isEmpty {
                HStack(alignment: .firstTextBaseline, spacing: 12) {
                    Text(Words.noMatchingMedia).foregroundStyle(.secondary)

                }
            } else if view == .posters {
                MediaShelves(rows: visible, posters: model.posters, open: openItem) { stateGroup = $0 }
            } else {
                MediaTable(rows: visible, posters: model.posters, open: openItem)
            }
        }
        .task(id: scope.kind) { await listing.watch(model.client, kind: scope.kind) }
    }

    private func visibleRows(_ rows: [MediaRow]) -> [MediaRow] {
        rows.filter { (stateGroup == nil || $0.state == stateGroup)
            && (search.isEmpty || $0.name.localizedStandardContains(search)) }
    }
}

enum MediaView: String {
    case table, posters
}

enum MediaKind: String, CaseIterable, Identifiable, Sendable {
    case everything, tv, movies, other
    var id: String { rawValue }

    init(libraryType: String?) {
        switch libraryType {
        case "movie": self = .movies
        case nil, "tv": self = .tv
        default: self = .other
        }
    }

    var symbol: String {
        switch self {
        case .everything: "books.vertical"
        case .tv: "tv"
        case .movies: "film"
        case .other: "visionpro"
        }
    }

    static func libraries(in library: MainWindowFacts.Library) -> [MediaKind] {
        [.tv, .movies] + (library.other.itemCount > 0 ? [.other] : [])
    }

    func rows(in rows: [MediaRow]) -> [MediaRow] {
        rows.filter { self == .everything || $0.kind == self }
    }

    func originalBytes(in library: MainWindowFacts.Library) -> Int64 {
        switch self {
        case .everything: library.tv.originalBytes + library.movies.originalBytes + library.other.originalBytes
        case .tv: library.tv.originalBytes
        case .movies: library.movies.originalBytes
        case .other: library.other.originalBytes
        }
    }

    func totalBytes(in library: MainWindowFacts.Library) -> Int64 {
        switch self {
        case .everything: library.tv.totalBytes + library.movies.totalBytes + library.other.totalBytes
        case .tv: library.tv.totalBytes
        case .movies: library.movies.totalBytes
        case .other: library.other.totalBytes
        }
    }
}

@MainActor
@Observable
final class MediaListing {
    private static let libraryKinds = MediaKind.allCases.filter { $0 != .everything }
    private var snapshots: [MediaKind: MediaRow.Loaded] = [:]
    // The libraries this listing reads; an estimate is partial until each has answered.
    private var expected = libraryKinds
    private(set) var unavailable: [MediaKind] = []
    private(set) var loading = true

    var hasLoaded: Bool { !snapshots.isEmpty }
    func hasLoaded(_ kind: MediaKind) -> Bool { snapshots[kind] != nil }
    var truncated: Bool { snapshots.values.contains(where: \.truncated) }
    var rows: [MediaRow] {
        snapshots.values.flatMap(\.rows).sorted { ($0.stateRank, -$0.bytes, $0.id) < ($1.stateRank, -$1.bytes, $1.id) }
    }

    // What Mediaforce can't compress yet saves nothing and needs no estimate.
    var canCompressAny: Bool { rows.contains { $0.state != .cannotCompressYet } || !hasLoaded }

    struct SavingsEstimate {
        let bytes: Int64?
        let partial: Bool
    }

    func savingsEstimate(for kinds: [MediaKind]) -> SavingsEstimate {
        let selected = kinds.compactMap { snapshots[$0] }
        let rows = selected.flatMap(\.rows).filter { $0.state != .cannotCompressYet }
        let partial = selected.count < kinds.count || unavailable.contains(where: kinds.contains)
            || selected.contains(where: \.truncated) || rows.contains { !$0.estimateKnown }
        let sum = rows.reduce(Int64.zero) { $0 + $1.savedBytes }
        return SavingsEstimate(bytes: sum > 0 || !partial ? sum : nil, partial: partial)
    }

    var estimateIsPartial: Bool { savingsEstimate(for: expected).partial }
    var estimatedSavedBytes: Int64? { savingsEstimate(for: expected).bytes }

    func estimatedTotalSavedBytes(savedSoFar: Int64) -> Int64? {
        estimatedSavedBytes.map { savedSoFar + $0 }
    }

    func watch(_ client: MediaforceClient, kind: MediaKind) async {
        while !Task.isCancelled {
            await refresh(client, kind: kind)
            try? await Task.sleep(for: MainWindowModel.refreshInterval)
        }
    }

    func refresh(_ client: MediaforceClient, kind: MediaKind) async {
        let kinds: [MediaKind] = kind == .everything ? Self.libraryKinds : [kind]
        expected = kinds
        let results = await withTaskGroup(of: Read.self) { group in
            for kind in kinds {
                group.addTask {
                    do { return Read(kind: kind, loaded: try await MediaRow.load(client, kind: kind)) }
                    catch { return Read(kind: kind, loaded: nil) }
                }
            }
            var results: [Read] = []
            for await result in group { results.append(result) }
            return results
        }
        guard !Task.isCancelled else { return }
        unavailable = kinds.filter { kind in results.contains { $0.kind == kind && $0.loaded == nil } }
        for result in results {
            if let loaded = result.loaded { snapshots[result.kind] = loaded }
        }
        loading = false
    }

    private struct Read: Sendable {
        let kind: MediaKind
        let loaded: MediaRow.Loaded?
    }
}

struct MediaRow: Identifiable, Sendable {
    let id: String
    let name: String
    let kind: MediaKind
    let detail: String
    let bytes: Int64
    let saved: Int64?
    let state: LibraryStateGroup
    // Whose poster a row shows when it isn't its own, as a season shows its show's.
    var posterPrefix: String?
    var seasons: [TVShowsFacts.Season] = []
    var looseFiles: TVShowsFacts.LooseFiles?
    var isFinished = false

    var savedBytes: Int64 { max(saved ?? 0, 0) }
    var estimateKnown: Bool { saved != nil }
    var stateRank: Int { state.rawValue }

    static func unmeasured(_ items: [KindsFacts.UnmeasuredItem], library: [MediaRow]) -> [MediaRow] {
        let titles = Dictionary(library.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
        return items.map { item in
            let prefix = item.prefix
            let titlePrefix = MediaPoster.titlePrefix(prefix)
            let title = titles[prefix] ?? titles[titlePrefix]
            // Older servers returned only the look's scope: a title folder or a season inside one.
            let kind = item.mediaType.map { MediaKind(libraryType: $0) } ?? title?.kind ?? (prefix == titlePrefix ? .movies : .tv)
            let isSeason = kind == .tv && prefix != titlePrefix
            let name = title?.name ?? Words.lastFolder(isSeason ? titlePrefix : prefix)
            return MediaRow(id: prefix, name: isSeason ? "\(name), \(Words.lastFolder(prefix))" : name,
                            kind: kind, detail: Words.leftOutReason, bytes: item.waitingBytes, saved: nil,
                            state: title?.state ?? .readyToCompress, posterPrefix: isSeason ? titlePrefix : nil)
        }
        .sorted { $0.bytes == $1.bytes ? $0.id < $1.id : $0.bytes > $1.bytes }
    }

    struct Loaded: Sendable {
        let rows: [MediaRow]
        let truncated: Bool
    }

    @MainActor
    static func load(_ client: MediaforceClient, kind: MediaKind = .everything) async throws -> Loaded {
        async let tv: TVShowsFacts? = kind == .everything || kind == .tv ? client.tvShows() : nil
        async let movies: MoviesFacts? = kind == .everything || kind == .movies ? client.movies() : nil
        async let other: OtherMediaFacts? = kind == .everything || kind == .other ? client.otherMedia() : nil
        let (shows, films, others) = try await (tv, movies, other)
        let rows = (shows?.shows ?? []).map {
            MediaRow(id: $0.showPrefix, name: $0.show, kind: .tv, detail: Words.count($0.seasonCount, "season"),
                     bytes: $0.bytes, saved: $0.estimatedSavedBytes, state: $0.stateGroup, seasons: $0.seasons, looseFiles: $0.looseFiles)
        } + (films?.movies ?? []).map {
            MediaRow(id: $0.prefix, name: $0.title, kind: .movies, detail: Words.count($0.fileCount, "file"),
                     bytes: $0.bytes, saved: $0.estimatedSavedBytes, state: $0.stateGroup, isFinished: $0.state == "finished")
        } + (others?.items ?? []).map {
            MediaRow(id: $0.prefix, name: $0.title, kind: .other, detail: Words.count($0.fileCount, "file"),
                     bytes: $0.bytes, saved: $0.estimatedSavedBytes, state: $0.stateGroup, isFinished: $0.state == "finished")
        }
        // What needs the Director comes first, then the biggest.
        return Loaded(rows: rows.sorted { ($0.stateRank, -$0.bytes) < ($1.stateRank, -$1.bytes) }, truncated: others?.truncated ?? false)
    }
}

struct MediaPoster: View {
    let row: MediaRow
    let posters: PosterStore
    let width: CGFloat

    init(row: MediaRow, posters: PosterStore, width: CGFloat) {
        self.row = row
        self.posters = posters
        self.width = width
    }

    /// A show's or movie's poster where only its title folder is known.
    init(titlePrefix: String, name: String, kind: MediaKind, posters: PosterStore, width: CGFloat) {
        self.init(row: MediaRow(id: titlePrefix, name: name, kind: kind, detail: "", bytes: 0, saved: nil, state: .readyToCompress),
                  posters: posters, width: width)
    }

    /// The show or movie a season, file or folder path belongs to: its first two folders.
    static func titlePrefix(_ path: String) -> String {
        path.split(separator: "/").prefix(2).joined(separator: "/")
    }

    var body: some View {
        Group {
            if let image = posters.image(for: row.posterPrefix ?? row.id) {
                Image(nsImage: image).resizable().aspectRatio(contentMode: .fill)
                    .frame(width: width, height: width * 1.5)
            } else if width > 60 {
                // No artwork: the title itself, as the main window's shelves show it.
                Text(row.name)
                    .font(.system(size: PosterView.nameSize(row.name, fitting: width - 14), weight: .semibold))
                    .multilineTextAlignment(.center)
                    .lineLimit(4)
                    .padding(7)
                    .frame(width: width, height: width * 1.5)
                    .background(Color.primary.opacity(0.06))
            } else {
                Image(systemName: row.kind == .movies ? "film" : row.kind == .tv ? "tv" : "rectangle.stack")
                    .font(.system(size: width * 0.5))
                    .foregroundStyle(.secondary)
                    .frame(width: width, height: width * 1.5)
            }
        }
        .clipShape(RoundedRectangle(cornerRadius: width > 60 ? 6 : 3, style: .continuous))
        // A small poster sits beside its name, which already says it.
        .accessibilityHidden(width <= 60)
    }
}

struct MediaTable: View {
    let rows: [MediaRow]
    let posters: PosterStore
    let open: (String) -> Void
    @State private var selected: MediaRow.ID?
    @State private var sortOrder = [KeyPathComparator(\MediaRow.stateRank), KeyPathComparator(\MediaRow.bytes, order: .reverse)]

    var body: some View {
        Table(rows.sorted(using: sortOrder), selection: $selected, sortOrder: $sortOrder) {
            TableColumn(Words.nameColumn, value: \MediaRow.name) { (row: MediaRow) in
                HStack(spacing: 10) {
                    MediaPoster(row: row, posters: posters, width: 22)
                    VStack(alignment: .leading, spacing: 1) {
                        Text(row.name).lineLimit(1)
                        Text("\(Words.mediaKind(row.kind)), \(row.detail)").font(.caption).foregroundStyle(.secondary)
                    }
                }
            }
            TableColumn(Words.sizeColumn, value: \MediaRow.bytes) { (row: MediaRow) in
                Text(Words.size(row.bytes)).monospacedDigit().frame(maxWidth: .infinity, alignment: .trailing)
            }
            .width(70)
            TableColumn(Words.canSave, value: \MediaRow.savedBytes) { (row: MediaRow) in
                Text(Words.canSave(row))
                    .monospacedDigit()
                    .foregroundStyle(row.savedBytes > 0 ? .primary : .secondary)
                    .frame(maxWidth: .infinity, alignment: .trailing)
            }
            .width(150)
            TableColumn(Words.stateColumn, value: \MediaRow.stateRank) { (row: MediaRow) in
                HStack(spacing: 5) {
                    if row.state == .needsYou { WaitingMark() }
                    Text(Words.libraryState(row.state))
                }
            }
            .width(140)
        }
        .tableStyle(.inset(alternatesRowBackgrounds: true))
        .frame(maxHeight: .infinity)
        .contextMenu(forSelectionType: MediaRow.ID.self) { _ in } primaryAction: { ids in
            if let id = ids.first { open(id) }
        }
    }
}

struct MediaShelves: View {
    let rows: [MediaRow]
    let posters: PosterStore
    let open: (String) -> Void
    // A shelf's heading and count show only that shelf's items.
    let showOnly: (LibraryStateGroup) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 22) {
            ForEach(LibraryStateGroup.allCases) { group in
                let members = rows.filter { $0.state == group }
                if !members.isEmpty {
                    VStack(alignment: .leading, spacing: 10) {
                        Button { showOnly(group) } label: {
                            HStack(spacing: 6) {
                                if group == .needsYou { WaitingMark() }
                                Text(Words.libraryState(group)).font(.headline)
                                Text("\(members.count)").foregroundStyle(.secondary).monospacedDigit()
                            }
                        }
                        .buttonStyle(.plain)
                        .pointerStyle(.link)
                        .help(Words.showOnly(group))
                        ScrollView(.horizontal) {
                            LazyHStack(alignment: .top, spacing: 14) {
                                ForEach(members) { row in
                                    Button { open(row.id) } label: {
                                        VStack(alignment: .leading, spacing: 4) {
                                            MediaPoster(row: row, posters: posters, width: 96)
                                            Text(row.name).font(.callout).lineLimit(1)
                                            Text(row.savedBytes > 0 ? "Saves about \(Words.size(row.savedBytes))" : Words.size(row.bytes))
                                                .font(.caption).foregroundStyle(.secondary).monospacedDigit()
                                        }
                                        .frame(width: 96)
                                    }
                                    .buttonStyle(.plain)
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}

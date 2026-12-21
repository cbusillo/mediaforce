import SwiftUI

@MainActor
@Observable
final class MainWindowModel {
    static let refreshInterval: Duration = .seconds(30)
    // Working out the kinds reads the whole TV library, so the sidebar's sizes refresh less often; a kind's page reads
    // them again when it opens.
    static let kindsInterval: TimeInterval = 120
    // How many times Activity is read again after a Stop until the file no longer shows running.
    static let stopChecks = 60

    private(set) var facts: MainWindowFacts?
    private(set) var summary: MainWindowFacts?
    private var summaryRequest = 0
    private var wantedSummary: SummaryRevision?
    private var appliedSummary: SummaryRevision?
    private var summaryRead: Task<Void, Never>?
    private var windowReaders = 0
    private var watchingSummary = false
    private static let summaryRetryInterval: Duration = .seconds(2)
    private static let summarySafetyInterval: Duration = .seconds(600)
    var onSummary: ((MainWindowFacts) -> Void)?

    // Each kind of content and how it is decided; nil until Mediaforce first answers.
    private(set) var kinds: KindsFacts?
    private var kindsAttempted: Date?
    private var kindsRequest = 0
    private var windowRequest = 0
    private(set) var loadingKinds = false
    private(set) var kindsReadFailed = false
    // The player the full-screen window shows, while it is open.
    var theater: Theater?
    private(set) var connection: ServerState = .checking
    private(set) var lastHeard: Date?
    // What went wrong at the last failed check, for the window's Details; nil once Mediaforce answers again.
    private(set) var problem: ServerProblem?
    var notice: ActionNotice?
    private(set) var preparingSamples: Set<String> = []
    // A persistent request, so the window and menu bar can each respond without consuming it.
    var placeRequest: PlaceRequest?
    // Whether work was asked to run or pause and the server hasn't confirmed it yet; nil when nothing is pending.
    private(set) var switching: Bool?
    // Running files the Director stopped that Activity still shows running.
    private(set) var stopping: Set<String> = []
    var stopCheckInterval: Duration = .seconds(2)
    // Settings › Computers was asked for from the Computers page; Settings takes it and clears it.
    var settingsRequest: SettingsRequest?
    // The computer Settings › Computers should show; its list takes it and clears it.
    var requestedComputer: String?
    let client: MediaforceClient
    let posters: PosterStore
    let activity = PageFacts<ActivityFacts>()

    init(client: MediaforceClient) {
        self.client = client
        posters = PosterStore(client: client)
    }

    func makeSample(_ prefix: String, size: String? = nil, balance: String? = nil, keepFullHeight: Bool? = nil) async -> SampleActionResult? {
        guard preparingSamples.insert(prefix).inserted else { return nil }
        defer { preparingSamples.remove(prefix) }
        do {
            let result = try await client.makeSample(prefix, size: size, balance: balance, keepFullHeight: keepFullHeight)
            if result.ok || result.code == "choose_size" || result.code == "choose_balance" { return result }
            notice = ActionNotice.sampleRefused.explained(by: result.message)
        } catch let error as URLError where error.code == .timedOut {
            notice = .sampleStartTimedOut
        } catch {
            notice = .unanswered
        }
        return nil
    }

    func afterFileAnswer(_ action: ItemAction, _ file: ItemFacts.File, in details: ItemFacts?) -> ItemFacts? {
        guard action == .keepOriginal || action == .allowLarger, var details else { return details }
        windowRequest += 1
        let allowLarger = action == .allowLarger
        let beforeAnswer = details
        if var window = facts {
            window.settleSizeQuestion(file, in: &details, allowLarger: allowLarger)
            facts = window
        }
        if var summary {
            var summaryDetails = beforeAnswer
            summary.settleSizeQuestion(file, in: &summaryDetails, allowLarger: allowLarger)
            self.summary = summary
            details = summaryDetails
            onSummary?(summary)
        } else if facts == nil {
            _ = details.settleSizeQuestion(file, allowLarger: allowLarger)
        }
        return details
    }

    func refresh() async {
        windowRequest += 1
        let request = windowRequest
        do {
            let facts = try await client.facts()
            guard windowRequest == request, !Task.isCancelled else { return }
            self.facts = facts
            if !watchingSummary { heardFromServer() }
            if kindsAttempted.map({ Date.now.timeIntervalSince($0) >= Self.kindsInterval }) ?? true { await refreshKinds(unlessLoading: true) }
        } catch {
            guard windowRequest == request, !Task.isCancelled, !watchingSummary else { return }
            readFailed(error)
        }
    }

    private func heardFromServer() {
        connection = .reachable
        lastHeard = .now
        problem = nil
    }

    private func readFailed(_ error: Error) {
        switch error {
        case is LibraryReadInProgress:
            connection = .slow
            problem = ServerProblem(kind: .readingLibrary, at: .now)
        case URLError.timedOut:
            connection = .slow
            problem = nil
        case is DecodingError:
            connection = .failing
            problem = ServerProblem(kind: .unreadableReply, at: .now)
        case URLError.badServerResponse:
            connection = .failing
            problem = ServerProblem(kind: .errorReply, at: .now)
        default:
            connection = .unreachable
            problem = ServerProblem(kind: .noAnswer, at: .now)
        }
    }

    /// Reads the kinds again; a failed read keeps what was last heard, since the window's facts say if Mediaforce is down.
    func refreshKinds(unlessLoading: Bool = false) async {
        if unlessLoading && loadingKinds { return }
        loadingKinds = true
        kindsRequest += 1
        let request = kindsRequest
        kindsAttempted = .now
        let response = try? await client.kinds()
        guard request == kindsRequest else { return }
        loadingKinds = false
        kindsReadFailed = response == nil
        if let response { kinds = response }
    }

    func watchWindow() async {
        windowReaders += 1
        defer { windowReaders -= 1 }
        while !Task.isCancelled {
            await refresh()
            do { try await Task.sleep(for: Self.refreshInterval) } catch { return }
        }
    }

    func watchSummary() async {
        watchingSummary = true
        let safety = Task {
            while !Task.isCancelled {
                do { try await Task.sleep(for: Self.summarySafetyInterval) } catch { return }
                await refreshSummary()
            }
        }
        defer {
            safety.cancel()
            summaryRead?.cancel()
            watchingSummary = false
        }
        while !Task.isCancelled {
            var connecting = true
            do {
                try await client.summaryChanges { version in
                    if let version {
                        receiveSummaryRevision(version, reconnect: connecting)
                        connecting = false
                    } else if appliedSummary == wantedSummary && summary != nil {
                        heardFromServer()
                    }
                }
                throw URLError(.networkConnectionLost)
            } catch {
                guard !Task.isCancelled else { return }
                summaryRead?.cancel()
                readFailed(error)
            }
            do { try await Task.sleep(for: Self.summaryRetryInterval) } catch { return }
        }
    }

    func receiveSummaryRevision(_ version: SummaryRevision, reconnect: Bool) {
        if !reconnect, let wantedSummary, wantedSummary.instance == version.instance,
           version.revision <= wantedSummary.revision { return }
        wantedSummary = version
        _ = readSummary(reconcile: reconnect, retry: true)
    }

    func reconcileLiveSummary() {
        guard watchingSummary, wantedSummary != nil else { return }
        _ = readSummary(reconcile: true, retry: true)
    }

    func refreshSummary() async {
        await readSummary(reconcile: true, retry: watchingSummary).value
    }

    private func readSummary(reconcile: Bool, retry: Bool) -> Task<Void, Never> {
        summaryRead?.cancel()
        summaryRequest += 1
        let request = summaryRequest
        let expected = wantedSummary
        let task = Task {
            var reconcile = reconcile
            while !Task.isCancelled {
                do {
                    let reply = try await client.summary(reconcile: reconcile)
                    guard !Task.isCancelled, summaryRequest == request else { return }
                    if let expected, reply.instance != expected.instance || reply.revision < expected.revision {
                        throw LibraryReadInProgress()
                    }
                    if let appliedSummary, reply.instance == appliedSummary.instance,
                       reply.revision < appliedSummary.revision { return }
                    wantedSummary = reply.version
                    appliedSummary = reply.version
                    summary = reply.facts
                    heardFromServer()
                    onSummary?(reply.facts)
                    return
                } catch {
                    guard !Task.isCancelled, summaryRequest == request else { return }
                    readFailed(error)
                    guard retry else { return }
                    reconcile = false
                    do { try await Task.sleep(for: Self.summaryRetryInterval) } catch { return }
                }
            }
        }
        summaryRead = task
        return task
    }

    func refreshAfterAction() async {
        reconcileLiveSummary()
        if windowReaders > 0 || !watchingSummary { await refresh() }
    }

    func perform(_ action: @Sendable (MediaforceClient) async throws -> Void) async {
        do {
            try await action(client)
        } catch {
            notice = .unanswered
        }
        await refreshAfterAction()
    }

    /// Pauses or resumes work once at a time, so a second click can't repeat a request still on its way.
    func setRunning(_ on: Bool) async {
        guard switching == nil else { return }
        switching = on
        await perform { on ? try await $0.resume() : try await $0.pause() }
        switching = nil
    }

    /// Stops one run of a file, then keeps it shown as stopping until Activity no longer shows it running.
    func stop(_ file: String, run: String) async {
        guard !stopping.contains(file) else { return }
        stopping.insert(file)
        defer { stopping.remove(file) }
        do {
            let result = try await client.stopFile(file, run: run)
            guard result.ok else {
                notice = .notStopped(result.code)
                return
            }
        } catch {
            notice = .unanswered
            return
        }
        for _ in 0..<Self.stopChecks {
            if let activity = try? await client.activity() {
                self.activity.facts = activity
                if !activity.computers.contains(where: { $0.running.contains { $0.id == file } }) { break }
            }
            try? await Task.sleep(for: stopCheckInterval)
        }
        await refreshAfterAction()
    }

    /// Deletes the original backups and returns the Cleanup folder as Mediaforce reads it afterward. A deletion that
    /// failed partway says so on Space saved, so only a missing answer that shows no failure needs a notice.
    func deleteBackups() async -> CleanupFolder? {
        var answered = true
        do {
            let result = try await client.deleteCleanupFolder()
            if !result.ok {
                notice = result.message.map { ActionNotice(title: ActionNotice.publishing.title, message: $0) } ?? .publishing
            }
        } catch {
            answered = false
        }
        let after = try? await client.cleanupFolder()
        if !answered, after?.deletion?.state != .failed { notice = .unanswered }
        await refreshAfterAction()
        return after
    }
}

/// A request to open Settings › Computers, on one computer when it names one. Each request is new, so asking for the
/// same computer twice still opens it.
struct SettingsRequest: Equatable {
    let id = UUID()
    let computer: String?
}

struct ActionNotice: Identifiable, Equatable {
    let id = UUID()
    let title: String
    let message: String

    static let unanswered = ActionNotice(
        title: "Mediaforce didn't confirm that",
        message: "It didn't answer properly, so the change may not have happened. The window shows what Mediaforce reports next."
    )

    static let publishing = ActionNotice(
        title: "Nothing was deleted",
        message: "Files are being published right now. Try again when they finish."
    )

    static let emptyCleanupFolder = ActionNotice(
        title: "Nothing to delete",
        message: "The Cleanup folder is empty."
    )

    static func == (lhs: ActionNotice, rhs: ActionNotice) -> Bool { lhs.id == rhs.id }
}

struct PlaceRequest: Equatable {
    let id = UUID()
    let place: Place
}

enum Place: Hashable {
    case library, needsYou, activity, spaceSaved, originalBackups, media
    case mediaKind(MediaKind, LibraryStateGroup? = nil)
    // The Computers page, or one computer's page when it names one.
    case computer(String?)
    case sample(String)
    // A season, movie or folder; naming a file opens it in the player.
    case item(String, file: ItemFacts.File.ID? = nil)
    // A kind of content under "How it should look", and the seasons that fit no kind.
    case kind(String)
    case notMeasured

    static let notificationKey = "opens"

    var notificationValue: String {
        switch self {
        case .kind(let kind): "kind:\(kind)"
        case .sample(let prefix): "sample:\(prefix)"
        case .item(let prefix, _): "item:\(prefix)"
        case .computer(let key?): "computer:\(key)"
        case .computer(nil): "computer"
        case .library: "library"
        case .needsYou: "needsYou"
        default: "spaceSaved"
        }
    }

    init?(notificationValue value: String) {
        let parts = value.split(separator: ":", maxSplits: 1).map(String.init)
        switch (parts.first, parts.count == 2 ? parts[1] : nil) {
        case ("kind", let kind?): self = .kind(kind)
        case ("sample", let prefix?): self = .sample(prefix)
        case ("item", let prefix?): self = .item(prefix)
        case ("home", nil), ("library", nil): self = .library
        case ("needsYou", nil): self = .needsYou
        case ("spaceSaved", nil): self = .spaceSaved
        case ("computer", let key?): self = .computer(key)
        // "computers" is what notifications sent before Computers moved into Settings carry; both open the Computers page.
        case ("computer", nil), ("computers", nil): self = .computer(nil)
        default: return nil
        }
    }
}

struct MainWindow: View {
    static let id = "main"

    let model: MainWindowModel
    @State private var navigation = PageNavigation()

    var body: some View {
        Group {
            if let facts = model.facts ?? model.summary {
                NavigationSplitView {
                    Sidebar(place: Binding(get: { navigation.place == .originalBackups ? .spaceSaved : navigation.place },
                                           set: { navigation.select($0) }), facts: facts, model: model)
                        .navigationSplitViewColumnWidth(214)
                } detail: {
                    if navigation.place == .needsYou || model.facts != nil {
                        MainPage(place: navigation.place, facts: facts, model: model, open: { navigation.open($0) },
                                 namePage: { navigation.name($0, $1) })
                    } else {
                        ProgressView()
                    }
                }
                .toolbar {
                    // First beside the sidebar, so Pause never moves; a page opened from a list adds its back button after it.
                    ToolbarItem(placement: .navigation) {
                        PauseButton(facts: facts, model: model)
                    }
                    if let title = navigation.backTitle {
                        ToolbarItem(placement: .navigation) {
                            Button(title, systemImage: "chevron.backward") { navigation.goBack() }
                                .labelStyle(.titleAndIcon)
                        }
                    }
                }
            } else if case .kind(let code) = navigation.place, model.connection == .checking {
                KindLoadingPage(code: code)
            } else {
                ServerStatusView(state: model.connection, lastHeard: model.lastHeard, problem: model.problem,
                                 headlineInTitleBar: true) {
                    Task {
                        await model.refreshAfterAction()
                    }
                }
                .navigationTitle(Words.serverHeadline(ServerSituation(model.connection, serviceInstalled: BackgroundService.isInstalled)))
            }
        }
        .frame(minWidth: 1100, minHeight: 700)
        .task { await model.watchWindow() }
        // Initial too: the menu bar may ask for a page while it opens this window.
        .onChange(of: model.placeRequest, initial: true) { _, requested in
            guard let requested else { return }
            navigation.open(requested.place)
        }
        .alert(item: Bindable(model).notice) { notice in
            Alert(title: Text(notice.title), message: Text(notice.message))
        }
    }
}

/// The bars across the top of every page. A lost connection doesn't hide that Mediaforce was paused: the last facts
/// heard still say so, so both show.
enum TopNotice: Hashable {
    case stale, paused

    static func shown(connection: ServerState, facts: MainWindowFacts) -> [TopNotice] {
        let canResume = facts.work.pausedByOwner || facts.work.checksPaused
        return (connection == .reachable ? [] : [.stale]) + (canResume ? [.paused] : [])
    }
}

/// On every page while the Director has paused Mediaforce, so a pause is never only a changed icon.
struct PausedBar: View {
    let model: MainWindowModel

    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: "pause.circle.fill")
                .foregroundStyle(Color.accentColor)
            Text(Words.pausedBar((model.summary ?? model.facts)?.work))
            Spacer(minLength: 0)
            Button(Words.resume) { Task { await model.setRunning(true) } }
                .controlSize(.small)
                // Resuming needs Mediaforce to answer.
                .disabled(model.switching != nil || model.connection != .reachable)
        }
        .font(.callout)
        .padding(.horizontal, 34)
        .padding(.vertical, 8)
        .background(Color.accentColor.opacity(0.12))
    }
}

struct StaleNotice: View {
    let connection: ServerState
    let lastHeard: Date?

    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: "exclamationmark.triangle")
            Text(Words.staleNotice(connection, lastHeard: lastHeard))
            Spacer(minLength: 0)
        }
        .font(.callout)
        .padding(.horizontal, 34)
        .padding(.vertical, 8)
        .background(.yellow.opacity(0.18))
    }
}

struct PauseButton: View {
    let facts: MainWindowFacts
    let model: MainWindowModel

    var body: some View {
        let work = (model.summary ?? facts).work
        let paused = work.pausedByOwner
        Button {
            Task { await model.setRunning(paused) }
        } label: {
            Label(paused ? Words.resume : Words.pause, systemImage: paused ? "play.fill" : "pause.fill")
        }
        // A toolbar shows only the icon by default; the word says what pressing it does, and that it took effect.
        .labelStyle(.titleAndIcon)
        .disabled(model.switching != nil)
        .help(paused ? Words.resumeHelp : Words.pauseHelp(work))
    }
}

struct Sidebar: View {
    @Binding var place: Place?
    let facts: MainWindowFacts
    let model: MainWindowModel
    @AppStorage("kindsShown") private var kindsShown = true
    @AppStorage("librariesShown") private var librariesShown = true

    /// The places following the Library.
    static let top: [Place] = [.needsYou, .activity, .computer(nil), .spaceSaved]

    /// Each library's own list, under Library; VR & 3D only once it holds something.
    static func libraries(in library: MainWindowFacts.Library) -> [Place] {
        MediaKind.libraries(in: library).map { .mediaKind($0) }
    }

    var body: some View {
        VStack(spacing: 0) {
            List(selection: $place) {
                DisclosureGroup(isExpanded: $librariesShown) {
                    ForEach(Self.libraries(in: facts.library), id: \.self) { place in
                        row(place).tag(place)
                    }
                } label: {
                    Label(Words.library, systemImage: "books.vertical")
                }
                .tag(Place.library)
                ForEach(Self.top, id: \.self) { place in
                    row(place).tag(place)
                }
                DisclosureGroup(isExpanded: $kindsShown) {
                    if let kinds = model.kinds {
                        ForEach(kinds.kinds) { kind in
                            KindSidebarRow(kind: kind).tag(Place.kind(kind.kind))
                        }
                    } else {
                        ForEach(["live_action", "cartoon"], id: \.self) { code in
                            Text(Words.kindName(code)).tag(Place.kind(code))
                        }
                    }
                } label: {
                    Label(Words.howItShouldLook, systemImage: "slider.horizontal.below.square.and.square.filled")
                }
            }
            .listStyle(.sidebar)
        }
    }

    @ViewBuilder
    private func row(_ place: Place) -> some View {
        switch place {
        case .needsYou:
            SidebarRow(title: Words.needsYou, symbol: "hand.raised", trailing: "\(model.summary.map(Attention.waitingOnYou) ?? 0)")
        case .spaceSaved:
            SidebarRow(title: Words.spaceSaved, symbol: "arrow.down.right.and.arrow.up.left", trailing: Words.size(facts.spaceSaved.bytes))
        case .activity:
            Label(Words.activity, systemImage: "clock")
        case .computer:
            Label(Words.computers, systemImage: "desktopcomputer")
        case .mediaKind(let kind, _):
            Label(Words.mediaKind(kind), systemImage: kind.symbol)
        default:
            EmptyView()
        }
    }
}

/// A kind under "How it should look": the space still waiting, or a check once one approval covers it.
struct KindSidebarRow: View {
    let kind: KindsFacts.Kind

    var body: some View {
        HStack {
            Text(Words.kindName(kind.kind))
            Spacer()
            if let approval = kind.approval {
                Image(systemName: "checkmark").foregroundStyle(.secondary).help(Words.kindDecided(approval))
            } else if kind.waitingBytes > 0 {
                Text(Words.size(kind.waitingBytes)).foregroundStyle(.secondary).monospacedDigit()
            }
        }
    }
}

struct SidebarRow: View {
    let title: String
    let symbol: String
    let trailing: String

    var body: some View {
        HStack {
            Label(title, systemImage: symbol)
            Spacer()
            Text(trailing)
                .foregroundStyle(.secondary)
                .monospacedDigit()
        }
    }
}

struct MainPage: View {
    let place: Place?
    let facts: MainWindowFacts
    let model: MainWindowModel
    let open: (Place) -> Void
    var namePage: (Place, String) -> Void = { _, _ in }

    var body: some View {
        Group {
            switch place {
            case .activity:
                ActivityPage(facts: facts, model: model, open: open)
            case .needsYou:
                if let summary = model.summary {
                    NeedsYouPage(facts: summary, posters: model.posters, model: model, open: open)
                } else {
                    ProgressView()
                }
            case .spaceSaved, .originalBackups:
                SpaceSavedPage(facts: facts, model: model, revealBackups: place == .originalBackups) { open(.item($0)) }
            // A new page for each prefix, so none shows the last one's name or facts while its own loads.
            case .sample(let prefix):
                SamplePage(prefix: prefix, model: model, openItem: { open(.item($0)) },
                           namePage: { namePage(.sample(prefix), $0) }).id(prefix)
            case .item(let prefix, let file):
                ItemPage(prefix: prefix, model: model, openSample: { open(.sample($0)) }, openItem: { open(.item($0)) },
                         namePage: { namePage(.item(prefix, file: file), $0) }, selected: file)
                    .id(place)
            case .media: MediaPage(model: model) { open(.item($0)) }
            case .mediaKind(let kind, let state):
                MediaPage(model: model, scope: .library(kind), stateGroup: state) { open(.item($0)) }.id(place)
            case .computer(nil):
                ComputersPage(facts: facts, model: model, open: open)
            case .computer(let key?):
                ComputerPage(key: key, facts: facts, model: model, open: open, namePage: { namePage(.computer(key), $0) }).id(key)
            case .notMeasured:
                MediaPage(model: model, scope: .unmeasured(model.kinds?.leftOut ?? []), showEverything: { open(.media) }) { open(.item($0)) }
            case .kind(let code):
                KindDestination(code: code, model: model, open: open)
            default: LibraryPage(model: model, open: open)
            }
        }
        .safeAreaInset(edge: .top, spacing: 0) {
            VStack(spacing: 0) {
                ForEach(TopNotice.shown(connection: model.connection, facts: model.summary ?? facts), id: \.self) { notice in
                    switch notice {
                    case .stale: StaleNotice(connection: model.connection, lastHeard: model.lastHeard)
                    case .paused: PausedBar(model: model)
                    }
                }
            }
        }
    }
}

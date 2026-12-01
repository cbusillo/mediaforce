import SwiftUI

/// The page for one show season, movie or folder: the player leads, every file sits beside it, and
/// anything waiting for the Director is answered beside the file's evidence.
struct ItemPage: View {
    let prefix: String
    let model: MainWindowModel
    let openSample: (String) -> Void
    let openItem: (String) -> Void
    var namePage: (String) -> Void = { _ in }
    // The file in the player; one named when the page opens plays first.
    @State var selected: ItemFacts.File.ID?
    @State private var requestedOriginal: ItemFacts.File.ID?
    @State private var facts: ItemFacts?
    @State private var work: SampleFacts?
    @State private var show: TVShowsFacts.Show?
    @State private var refreshFailed = false
    @State private var notice: ActionNotice?
    @State private var replacement: (file: ItemFacts.File, target: String, confirmation: String)?
    @State private var confirming: WorkAction?
    @State private var motionDecision: ItemFacts?
    @State private var working = false
    @State private var actingFiles: Set<Int> = []

    var body: some View {
        page
            .background(Color(nsColor: .textBackgroundColor))
            // Until its facts arrive, the page is named by its folder.
            .navigationTitle(title)
            .onChange(of: title, initial: true) { _, title in namePage(title) }
            // A season names its show; a show's own page is already named by it.
            .navigationSubtitle(facts.flatMap { $0.kind == "tv_series" ? nil : $0.show } ?? "")
            .task(id: prefix) { await watch() }
            .alert(item: $notice) { notice in
                Alert(title: Text(notice.title), message: Text(notice.message))
            }
            .confirmationDialog(
                confirming.map(Words.workQuestion) ?? "",
                isPresented: Binding(get: { confirming != nil }, set: { if !$0 { confirming = nil } }),
                presenting: confirming
            ) { action in
                Button(Words.workButton(action)) { Task { await run(action) } }
                Button(Words.cancel, role: .cancel) {}
            } message: { action in
                Text(Words.workDetail(action))
            }
            .confirmationDialog(
                replacement.map { $0.file.extraFingerprint != nil || $0.file.replacingExtra == true ? "Remove \($0.file.name)?" : "Replace \(Words.fileName($0.file))?" } ?? "",
                isPresented: Binding(get: { replacement != nil }, set: { if !$0 { replacement = nil } }),
                presenting: replacement
            ) { request in
                Button(request.file.extraFingerprint != nil || request.file.replacingExtra == true ? "Remove extra and find movie" : "Delete original and search", role: .destructive) {
                    Task { await act(.replaceDamaged(request.confirmation), request.file) }
                }
                Button(Words.cancel, role: .cancel) {}
            } message: { request in
                if request.file.extraFingerprint != nil || request.file.replacingExtra == true {
                    Text("Radarr will delete this extra and search for the movie.\n\n\(request.target)")
                } else {
                    Text("Replacing this file deletes the original and asks for a new copy.\n\n\(request.target)")
                }
            }
            .confirmationDialog(
                Words.motionQuestion,
                isPresented: Binding(get: { motionDecision != nil }, set: { if !$0 { motionDecision = nil } }),
                presenting: motionDecision
            ) { files in
                if files.motionFiles.contains(where: \.needsMotionChoice) {
                    Button(Words.compressAsIs) { Task { await decideMotion(files, compress: true) } }
                }
                Button(Words.keepTheOriginal) { Task { await decideMotion(files, compress: false) } }
                Button(Words.cancel, role: .cancel) {}
            } message: { files in
                Text(files.motionQuestion)
            }
    }

    private var title: String {
        facts.map(Words.itemTitle) ?? Words.folderName(prefix)
    }

    private var page: some View {
        Group {
            if let facts {
                HStack(alignment: .top, spacing: 0) {
                    ScrollViewReader { scroll in
                        ScrollView {
                            VStack(alignment: .leading, spacing: 18) {
                                let file = facts.selectedFile(selected)
                                let waiting = facts.waiting.filter { $0.id != file?.id || !$0.leadsWithReplacement }
                                HStack(alignment: .top) {
                                    ItemHeader(facts: facts, poster: facts.showPrefix.flatMap(model.posters.image(for:)), openShow: openItem)
                                    if let work {
                                        let actions = facts.workActions(work.actions).filter {
                                            ($0 != .reviewFiles || !waiting.isEmpty) &&
                                                (facts.seasonRedo == nil || ($0 != .startCompressing && $0 != .retryUnfinished))
                                        }
                                        let buttons = WorkActions(actions: actions, working: working) { action in
                                            perform(action, facts, scroll: scroll)
                                        }
                                        if file?.leadsWithReplacement == true {
                                            buttons.buttonStyle(.bordered)
                                        } else {
                                            buttons.buttonStyle(.borderedProminent)
                                        }
                                    }
                                }
                                if facts.missingMovie != nil {
                                    VStack(alignment: .leading, spacing: 8) {
                                        if facts.missingMovie == "movie_requested" { Text(Words.movieRequested) }
                                        if let file, file.extraFingerprint != nil {
                                            Text(file.name)
                                            if actingFiles.contains(file.id) {
                                                ProgressView().controlSize(.small)
                                            } else {
                                                HStack {
                                                    Button("Remove and replace…") { Task { await act(.replaceDamaged(nil), file) } }
                                                    if facts.missingMovie == "movie_requested" {
                                                        Button("Search again") { Task { await act(.searchMovie, file) } }
                                                    } else {
                                                        Button("Add beside") { Task { await act(.addBeside, file) } }
                                                    }
                                                }
                                                if facts.missingMovie == "extras_only" {
                                                    Text("Add beside moves this file into Extras if needed, then asks Radarr to find the movie.")
                                                        .foregroundStyle(.secondary)
                                                }
                                            }
                                        }
                                    }
                                }
                                if let file, file.leadsWithReplacement {
                                    VStack(alignment: .leading, spacing: 8) {
                                        Label(Words.fileName(file), systemImage: "exclamationmark.triangle")
                                            .font(.headline)
                                        Text(Words.waitingReason(file))
                                        if actingFiles.contains(file.id) {
                                            Label {
                                                Text(Words.replacementUnderway(facts.domain))
                                            } icon: {
                                                ProgressView().controlSize(.small)
                                            }
                                        } else {
                                            Button(Words.replacementAction(file.replacement)) { Task { await act(.replaceDamaged(nil), file) } }
                                                .buttonStyle(.borderedProminent)
                                        }
                                    }
                                }
                                if let redo = facts.seasonRedo {
                                    VStack(alignment: .leading, spacing: 6) {
                                        if let reason = redo.startBlocker {
                                            Text(reason)
                                        } else if redo.state == "marked" {
                                            Button("Stop this season") { Task { await changeRedo(.stop) } }
                                            Text("Queued episodes will stop. Running episodes can finish.")
                                                .foregroundStyle(.secondary)
                                        } else if redo.active == true {
                                            Text("Redoing this season. Each current episode stays in place until its replacement passes.")
                                                .foregroundStyle(.secondary)
                                        } else {
                                            Button("Redo at the cartoon look") { Task { await changeRedo(.start) } }
                                                .disabled(!redo.approved)
                                            Text(redo.approved ? "Each episode keeps its current copy until the new one passes its checks." :
                                                    "Waiting for approval of the cartoon look.")
                                                .foregroundStyle(.secondary)
                                        }
                                        if redo.state == "marked" || redo.state == "stopped" {
                                            Button("Cancel redo") { Task { await changeRedo(.cancel) } }
                                            Text("Cancelling keeps your episodes and makes their original backups available for cleanup in Space saved.")
                                                .foregroundStyle(.secondary)
                                        } else if redo.state == "running" {
                                            Text("Original backups stay out of cleanup until this redo finishes.")
                                                .foregroundStyle(.secondary)
                                        }
                                    }
                                    .disabled(working)
                                    ForEach(facts.files.filter { $0.redoWait != nil }) { file in
                                        VStack(alignment: .leading) {
                                            Text(Words.fileName(file)).bold()
                                            Text(file.redoWait ?? "").foregroundStyle(.secondary)
                                            Button("Keep current episode") { Task { await keepCurrent(file) } }
                                                .disabled(working)
                                        }
                                    }
                                }
                                if facts.domain == "movie", let work,
                                   work.state == "waiting_for_measurement" || work.state == "waiting_for_kind" ||
                                   (work.state == "ready_to_make" && facts.movieQueue != nil && facts.files.contains(where: { $0.stage == "not_started" })) {
                                    Text(Words.movieQueueStatus(work, queue: facts.movieQueue))
                                        .foregroundStyle(.secondary)
                                }
                                if let file {
                                    if file.canPlayOriginal && ((facts.missingMovie == nil && file.opensPlayerAutomatically) || requestedOriginal == file.id) {
                                        FilePlayer(file: file, model: model) {
                                            Task { await act(.putOriginalBack, file) }
                                        }
                                        .id("\(file.id) \(file.stage) \(file.bytes) \(file.originalBackup)")
                                    } else if file.canPlayOriginal {
                                        Button("Play original") { requestedOriginal = file.id }
                                    }
                                    if file.keptReason != nil && file.canCompressAsIs == true {
                                        Button(Words.compressAsIs) { Task { await act(.compressAsIs, file) } }
                                    }
                                }
                                if !waiting.isEmpty {
                                    WaitingFiles(files: waiting, actingFiles: actingFiles) { file, action in
                                        Task { await act(action, file) }
                                    }
                                    .id(SampleFacts.Action.reviewFiles)
                                }
                                if let file {
                                    DisclosureGroup("Original filename for \(Words.fileName(file))") {
                                        Text(file.relPath).textSelection(.enabled)
                                    }
                                }
                                if facts.leaveAsIs != nil || facts.sound != nil || facts.stillAiring != nil {
                                    ShowChoices(facts: facts, openShow: openItem) { change in Task { await save(change) } }
                                }
                                if let show {
                                    ShowSeasons(show: show,
                                                openSample: openSample, openItem: openItem)
                                }
                            }
                            .padding(.horizontal, 28)
                            .padding(.vertical, 20)
                        }
                    }
                    .frame(maxWidth: .infinity)
                    Divider()
                    FileList(files: facts.files, selected: Binding(
                        get: { facts.selectedFile(selected)?.id },
                        set: { selected = $0 }
                    ))
                        .frame(width: 330)
                }
            } else if refreshFailed {
                Text(Words.staleNotice(.failing, lastHeard: nil))
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                ProgressView()
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
    }

    private func perform(_ action: SampleFacts.Action, _ facts: ItemFacts, scroll: ScrollViewProxy) {
        switch action {
        case .approve, .makeAgain, .makeSample, .chooseSize, .tryAnotherSize, .openSample: openSample(prefix)
        case .replaceOriginals: confirming = .replaceOriginals
        case .startCompressing: Task { await run(.startCompressing) }
        case .checkFiles: Task { await run(.checkFiles) }
        case .retryUnfinished: Task { await run(.retryUnfinished) }
        case .decideMotion: motionDecision = facts
        case .reviewFiles:
            selected = facts.waiting.first { !$0.leadsWithReplacement || $0.id != selected }?.id
            scroll.scrollTo(SampleFacts.Action.reviewFiles, anchor: .top)
        }
    }

    private func keepCurrent(_ file: ItemFacts.File) async {
        working = true
        defer { working = false }
        do {
            let result = try await model.client.keepCurrentEpisode(prefix, file: file)
            if !result.ok { notice = ActionNotice(title: title, message: result.message ?? ActionNotice.unanswered.message) }
        } catch { notice = .unanswered }
        await refresh()
    }

    private func changeRedo(_ action: MediaforceClient.SeasonRedoAction) async {
        working = true
        defer { working = false }
        do {
            let result = try await model.client.changeSeasonRedo(prefix, action)
            if let message = result.message { notice = ActionNotice(title: title, message: message) }
            else if !result.ok { notice = .unanswered }
        } catch { notice = .unanswered }
        await refresh()
    }

    private func run(_ action: WorkAction) async {
        working = true
        defer { working = false }
        do {
            let result = try await send(action)
            if !result.ok {
                notice = ActionNotice(title: Words.workRefused(action), message: result.message ?? "Check Activity, then try again.")
            }
        } catch {
            notice = .unanswered
        }
        await refresh()
    }

    private func send(_ action: WorkAction) async throws -> ItemActionResult {
        let client = model.client
        switch action {
        case .startCompressing:
            // Started only when it says it is compressing; some reasons need a choice made first.
            let started = try await client.compressSeason(prefix)
            if started.compressing == true { return .done }
            return .refused(started.message ?? (started.needsChoice ? ActionNotice.compressNeedsChoice : .approvedNotCompressing).message)
        case .checkFiles: return try await client.checkFiles(prefix)
        case .replaceOriginals: return try await client.replaceOriginals(prefix)
        case .retryUnfinished: return try await client.retryUnfinished(prefix)
        }
    }

    private func watch() async {
        while !Task.isCancelled {
            await refresh()
            let checking = facts?.files.contains(where: \.checkingPicture) == true
            try? await Task.sleep(for: checking ? .seconds(5) : MainWindowModel.refreshInterval)
        }
    }

    private func refresh() async {
        do {
            let latest = try await model.client.item(prefix)
            selected = latest.selectedFile(selected)?.id
            facts = latest
            refreshFailed = false
        } catch {
            refreshFailed = true
        }
        // The season's own next step, read the same way the sample page reads it; none for a plain folder.
        // A show is sampled season by season, so its page leaves each season's step to its row.
        work = facts?.kind == "tv_series" ? nil : try? await model.client.sample(prefix)
        // A whole show's page lists its seasons, each with its own next step.
        if facts?.kind == "tv_series" {
            show = (try? await model.client.tvShows())?.shows.first { $0.showPrefix == prefix } ?? show
        }
    }

    private func decideMotion(_ facts: ItemFacts, compress: Bool) async {
        do {
            let result = try await model.client.answerMotion(facts, compress: compress)
            if !result.ok { notice = ActionNotice(title: Words.motionQuestion, message: result.message ?? ActionNotice.unanswered.message) }
        } catch {
            notice = .unanswered
        }
        await refresh()
    }

    private func act(_ action: ItemAction, _ file: ItemFacts.File) async {
        guard actingFiles.insert(file.id).inserted else { return }
        defer { actingFiles.remove(file.id) }
        do {
            var result = try await model.client.answer(action, in: prefix, for: file)
            if let confirmation = result.confirmation, let target = result.target {
                if ["deleted", "searched"].contains(file.replacement) {
                    result = try await model.client.answer(.replaceDamaged(confirmation), in: prefix, for: file)
                } else {
                    replacement = (file, target, confirmation)
                }
            }
            if result.ok {
                facts = model.afterFileAnswer(action, file, in: facts)
                if action == .keepOriginal || action == .allowLarger || action == .addBeside { await model.refresh() }
            } else {
                notice = ActionNotice(title: Words.actionRefused(action), message: Words.actionRefusal(result.code, result.message))
            }
        } catch {
            notice = .unanswered
        }
        await refresh()
    }

    private func save(_ change: ShowChoice) async {
        do {
            let result = switch change {
            case .sound(let showPrefix, let preset): try await model.client.setSound(showPrefix, preset)
            case .leaveAsIs(let keep): try await model.client.setLeaveAsIs(prefix, keep)
            case .stillAiring(let seriesPrefix, let mode): try await model.client.setStillAiring(seriesPrefix, mode)
            }
            if !result.ok { notice = .unanswered }
        } catch {
            notice = .unanswered
        }
        await refresh()
    }
}

enum ItemAction: Equatable {
    case replaceDamaged(String?), addBeside, searchMovie
    case retryFile, makeAgain, keepThisCopy, putOriginalBack, allowLarger, keepOriginal, releaseHold, compressAsIs
}

/// A step on the whole season or title, as its page state offers it.
enum WorkAction: Identifiable {
    case startCompressing, checkFiles, replaceOriginals, retryUnfinished
    var id: Self { self }
}

struct WorkActions: View {
    let actions: [SampleFacts.Action]
    let working: Bool
    let perform: (SampleFacts.Action) -> Void

    var body: some View {
        HStack(spacing: 8) {
            ForEach(actions.filter { $0 != .tryAnotherSize && $0 != .makeAgain }, id: \.self) { action in
                Button(Words.workAction(action)) { perform(action) }
            }
        }
        .disabled(working)
    }
}

enum ShowChoice {
    case sound(String, String)
    case leaveAsIs(Bool)
    case stillAiring(String, String)
}

struct ItemHeader: View {
    let facts: ItemFacts
    let poster: NSImage?
    // Opens the show's own page from a season's page.
    let openShow: (String) -> Void

    /// The show this page is a season of; nil on the show's own page or for a movie or folder.
    private var seasonsShow: String? {
        facts.kind == "tv_series" ? nil : facts.showPrefix
    }

    var body: some View {
        HStack(alignment: .bottom, spacing: 18) {
            if let poster {
                Image(nsImage: poster)
                    .resizable()
                    .aspectRatio(contentMode: .fill)
                    .frame(width: 84, height: 126)
                    .clipShape(RoundedRectangle(cornerRadius: 6, style: .continuous))
                    .shadow(color: .black.opacity(0.18), radius: 5, y: 2)
                    // On a season's page the show's poster opens the show, as its name does.
                    .onTapGesture { if let showPrefix = seasonsShow { openShow(showPrefix) } }
                    .pointerStyle(seasonsShow == nil ? nil : .link)
            }
            VStack(alignment: .leading, spacing: 5) {
                // The title bar names the page; on a season's page the show's name here opens the show.
                if let show = facts.show, let showPrefix = seasonsShow {
                    Button(show) { openShow(showPrefix) }
                        .buttonStyle(QuietLinkStyle())
                        .font(.title3)
                }
                Text(Words.beforeAfter(facts.originalBytes, facts.bytes))
                    .font(.system(size: 17, weight: .semibold))
                    .monospacedDigit()
                if facts.missingMovie != nil {
                    Text(Words.onlyExtras).font(.headline)
                } else {
                    Text(Words.itemSummary(facts)).foregroundStyle(.secondary)
                }
            }
            Spacer(minLength: 0)
        }
        .frame(minHeight: facts.showPrefix == nil ? 0 : 126, alignment: .bottom)
    }
}

/// The mark a file waiting for the Director carries, beside its decision and in the list.
struct WaitingMark: View {
    var body: some View {
        Image(systemName: "exclamationmark.circle.fill")
            .foregroundStyle(Color.accentColor)
            .accessibilityLabel(Words.waitingForYou)
    }
}

/// Each file waiting for the Director as one plain line, the way a kind's decision reads, with its buttons beside it.
struct WaitingFiles: View {
    let files: [ItemFacts.File]
    let actingFiles: Set<Int>
    let act: (ItemFacts.File, ItemAction) -> Void
    @State private var releasing: ItemFacts.File?

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            ForEach(files) { file in
                DecisionLine {
                    HStack(alignment: .firstTextBaseline, spacing: 8) {
                        WaitingMark()
                        Text("\(Words.fileName(file)): \(Words.waitingReason(file))")
                    }
                } buttons: {
                    if actingFiles.contains(file.id) {
                        ProgressView().controlSize(.small)
                    } else if file.leadsWithReplacement {
                        Button(Words.replacementAction(file.replacement)) { act(file, .replaceDamaged(nil)) }
                    } else if file.canRetrySizeSearch {
                        Button(Words.tryAgain) { act(file, .retryFile) }
                        Button(Words.keepTheOriginal) { act(file, .keepOriginal) }
                    }
                    if let question = file.sizeQuestion {
                        Button(Words.keepTheOriginal) { act(file, .keepOriginal) }
                        Button(Words.allowLarger(question)) { act(file, .allowLarger) }
                    } else if file.validation == "size_held" {
                        Button(Words.keepThisCopy) { act(file, .keepThisCopy) }
                        Button(Words.makeItAgain) { act(file, .makeAgain) }
                    }
                    if file.heldForUnconfirmedStop {
                        Button(Words.tryHeldFileAgain) { releasing = file }
                    }
                }
            }
        }
        // Releasing a hold is the Director's word that the earlier run is gone, so it is asked first.
        .confirmationDialog(
            releasing.map(Words.releaseHoldQuestion) ?? "",
            isPresented: Binding(get: { releasing != nil }, set: { if !$0 { releasing = nil } }),
            presenting: releasing
        ) { file in
            Button(Words.releaseHoldButton(file)) { act(file, .releaseHold) }
            Button(Words.cancel, role: .cancel) {}
        } message: { file in
            Text(Words.releaseHoldWarning(file))
        }
    }
}

struct FileList: View {
    let files: [ItemFacts.File]
    @Binding var selected: ItemFacts.File.ID?

    var body: some View {
        List(files, selection: $selected) { file in
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 5) {
                        if file.needsYou { WaitingMark() }
                        Text(Words.fileName(file))
                    }
                    if !file.compressed {
                        Text(Words.fileState(file))
                            .font(.callout)
                            .foregroundStyle(.secondary)
                    }
                }
                Spacer()
                Text(file.originalBytes.map { Words.beforeAfter($0, file.bytes) } ?? Words.size(file.bytes))
                    .monospacedDigit()
                    .foregroundStyle(.secondary)
            }
            .padding(.vertical, 2)
        }
        .listStyle(.inset)
    }
}

/// One file in the shared player, with its sizes under it and Put Original Back beside them. With no original
/// backup left, the compressed file plays alone.
struct FilePlayer: View {
    let file: ItemFacts.File
    let model: MainWindowModel
    let putOriginalBack: () -> Void
    @State private var players = ComparePlayers()
    @State private var confirming = false

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            ComparePlayer(players: players, model: model, gettingReady: Words.gettingReady(file), couldNotPlay: Words.couldNotPlay(file))
            HStack {
                Text(Words.playerCaption(file, comparing: players.comparing))
                    .foregroundStyle(.secondary)
                    .monospacedDigit()
                Spacer()
                if file.originalBackup {
                    Button(Words.putOriginalBack) { confirming = true }
                }
            }
        }
        .task { players.load(file, client: model.client) }
        .onDisappear { players.pause() }
        .confirmationDialog(Words.putOriginalBackQuestion(file), isPresented: $confirming) {
            Button(Words.putOriginalBack) { putOriginalBack() }
            Button(Words.cancel, role: .cancel) {}
        } message: {
            Text(Words.putOriginalBackDetail)
        }
    }
}

struct ShowChoices: View {
    let facts: ItemFacts
    // On a season's page the heading names the show, so it opens the show's page.
    let openShow: (String) -> Void
    let save: (ShowChoice) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Group {
                if facts.kind != "tv_series", let showPrefix = facts.showPrefix {
                    Button(Words.forEverySeason(facts.show ?? facts.title)) { openShow(showPrefix) }
                        .buttonStyle(QuietLinkStyle(primary: true))
                } else if facts.domain == "tv" {
                    Text(Words.forEverySeason(facts.show ?? facts.title))
                }
            }
            .font(.headline)
            Form {
                if let keep = facts.leaveAsIs {
                    Picker("Compression", selection: Binding(
                        get: { keep },
                        set: { save(.leaveAsIs($0)) }
                    )) {
                        Text("Compress as usual").tag(false)
                        Text("Leave this as it is").tag(true)
                    }
                }
                if let sound = facts.sound, let showPrefix = sound.showPrefix {
                    Picker(Words.soundLabel, selection: Binding(
                        get: { sound.current ?? "" },
                        set: { save(.sound(showPrefix, $0)) }
                    )) {
                        ForEach(sound.options, id: \.self) { Text(Words.soundName($0)).tag($0) }
                    }
                    Text(Words.soundExplanation(sound.current))
                        .font(.callout)
                        .foregroundStyle(.secondary)
                }
                if let airing = facts.stillAiring {
                    Picker(Words.stillAiringLabel, selection: Binding(
                        get: { airing.mode },
                        set: { save(.stillAiring(airing.seriesPrefix, $0)) }
                    )) {
                        ForEach(Words.stillAiringModes, id: \.self) { Text(Words.stillAiringName($0)).tag($0) }
                    }
                    Text(Words.stillAiringExplanation(airing))
                        .font(.callout)
                        .foregroundStyle(.secondary)
                }
            }
            .formStyle(.grouped)
            .scrollDisabled(true)
            .padding(.horizontal, -20)
        }
    }
}

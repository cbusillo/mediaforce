import SwiftUI

/// Everything waiting for the Director, as one list. Each row is one thing: the space it covers, its picture, what it
/// asks in a few words, and the answers beside it. What stops work comes first, then the most space.
struct NeedsYouPage: View {
    let facts: MainWindowFacts
    let posters: PosterStore
    let model: MainWindowModel
    let open: (Place) -> Void
    @State private var itemDetails: [String: ItemFacts] = [:]
    @State private var samples: [String: SampleFacts] = [:]
    @State private var working: Set<String> = []
    @State private var reads = 0
    @State private var originalPreview: OriginalPreview?
    @State private var releasing: HeldFile?

    var body: some View {
        let items = NeedsYouItem.items(facts, kinds: model.kinds, files: itemDetails, samples: samples)
        PageFrame(title: Words.needsYou, subtitle: Words.needsYouCount(items.count)) {
            if items.isEmpty {
                VStack(alignment: .leading, spacing: 4) {
                    Label(Words.nothingNeedsYou, systemImage: "checkmark.circle")
                        .font(.title2.weight(.semibold))
                    if facts.spaceSaved.bytes > 0 {
                        Text(Words.savedSoFar(facts.spaceSaved.bytes))
                            .foregroundStyle(.secondary)
                            .padding(.leading, 30)
                    }
                }
                .padding(.bottom, 10)
                FinishedShelf(items: Array(facts.finishedLately.prefix(6)), posters: posters, open: open)
            } else {
                VStack(alignment: .leading, spacing: 0) {
                    ForEach(Array(items.enumerated()), id: \.element.id) { index, item in
                        if index > 0 { Divider().padding(.leading, NeedsYouRow.textInset) }
                        NeedsYouRow(item: item, first: index == 0, posters: posters, working: working.contains(item.id)) {
                            perform($0, for: item)
                        }
                    }
                }
                .frame(maxWidth: NeedsYouRow.maxWidth, alignment: .leading)
            }
        }
        .sheet(item: $originalPreview) { OriginalApprovalView(preview: $0, model: model) }
        .confirmationDialog(
            releasing.map { Words.releaseHoldQuestion($0.file) } ?? "",
            isPresented: Binding(get: { releasing != nil }, set: { if !$0 { releasing = nil } }),
            presenting: releasing
        ) { held in
            Button(Words.releaseHoldButton(held.file)) { answerFile(.releaseHold, held.prefix, held.file, item: held.item) }
            Button(Words.cancel, role: .cancel) {}
        } message: { held in
            Text(Words.releaseHoldWarning(held.file))
        }
        .task { await model.follow(model.kindFacts) }
        .task(id: readKey) { await readDetails() }
    }

    // Read again when what waits changes or another file finishes somewhere.
    private var readKey: [String] {
        facts.work.seasonsNeedingYou.map { "\($0.prefix):\($0.state ?? ""):\($0.action ?? "")" }
            + facts.work.filesNeedingYou.map(\.prefix) + NeedsYouItem.sampleReads(facts) + ["\(facts.lastChange?.id ?? 0)", "\(reads)"]
    }

    private func readDetails() async {
        var files: [String: ItemFacts] = [:]
        let prefixes = facts.work.seasonsNeedingYou.map(\.prefix) + facts.work.filesNeedingYou.map(\.showPrefix)
        for prefix in Set(prefixes).sorted() {
            guard !Task.isCancelled else { return }
            files[prefix] = try? await model.client.item(prefix)
            guard !Task.isCancelled else { return }
            itemDetails[prefix] = files[prefix]
        }
        var read: [String: SampleFacts] = [:]
        for prefix in NeedsYouItem.sampleReads(facts) {
            read[prefix] = try? await model.client.sample(prefix)
        }
        guard !Task.isCancelled else { return }
        itemDetails = files
        samples = read
        while !Task.isCancelled {
            let checking = files.filter { $0.value.files.contains(where: \.checkingPicture) }
            guard !checking.isEmpty else { return }
            do { try await Task.sleep(for: .seconds(5)) } catch { return }
            for prefix in checking.keys {
                let latest = try? await model.client.item(prefix)
                guard !Task.isCancelled else { return }
                if let latest {
                    files[prefix] = latest
                    itemDetails[prefix] = latest
                }
            }
        }
    }

    private func perform(_ answer: NeedsYouAnswer, for item: NeedsYouItem) {
        switch answer.action {
        case .open(let place): open(place)
        case .originals(let preview): originalPreview = preview
        case .file(.releaseHold, let prefix, let file): releasing = HeldFile(item: item.id, prefix: prefix, file: file)
        case .file(let action, let prefix, let file): answerFile(action, prefix, file, item: item.id)
        case .motion(let files, let compress):
            act(item.id) {
                let result = try await $0.answerMotion(files, compress: compress)
                return result.ok ? nil : ActionNotice(title: Words.motionQuestion, message: result.message ?? ActionNotice.unanswered.message)
            }
        case .genreSound(let enabled):
            act(item.id) {
                try await $0.decideGenreSound(enabled) ? nil : .unanswered
            }
        case .useSettings(let kind, let from):
            act(item.id) {
                let result = try await $0.approveKind(kind, from: from)
                return result.ok ? nil : ActionNotice(title: Words.kindRefusedTitle, message: Words.kindRefusal(result.code))
            }
        case .makeSample(let prefix):
            act(item.id) { _ in
                if await model.makeSample(prefix)?.ok != true { open(.sample(prefix)) }
                return nil
            }
        }
    }

    private func answerFile(_ action: ItemAction, _ prefix: String, _ file: ItemFacts.File, item: String) {
        act(item) {
            let result = try await $0.answer(action, in: prefix, for: file)
            guard result.ok else { return ActionNotice(title: Words.actionRefused(action), message: Words.actionRefusal(result.code, result.message)) }
            itemDetails[prefix] = model.afterFileAnswer(action, file, in: itemDetails[prefix])
            return nil
        }
    }

    private func act(_ item: String, _ action: @escaping @MainActor (MediaforceClient) async throws -> ActionNotice?) {
        working.insert(item)
        Task {
            do {
                if let notice = try await action(model.client) { model.notice = notice }
            } catch {
                model.notice = .unanswered
            }
            await model.refreshAfterAction()
            reads += 1
            working.remove(item)
        }
    }

    private struct HeldFile: Identifiable {
        let item: String
        let prefix: String
        let file: ItemFacts.File
        var id: Int { file.id }
    }
}

/// One thing waiting for the Director: what it is, the space it covers, and each question it asks.
struct NeedsYouItem: Identifiable {
    enum Picture: Equatable {
        case posters([String])
        case symbol(String)
    }

    let id: String
    let title: String
    var context: String?
    var bytes: Int64?
    let picture: Picture
    let asks: [NeedsYouAsk]
    // Where its name leads, to look closer before answering.
    var opens: Place?
    // A computer or a confirmation that holds up other work comes before any space.
    var stopsWork = false
}

/// One question, as a short line, with a way to look first and the answers that settle it.
struct NeedsYouAsk: Identifiable {
    let line: String
    var look: NeedsYouAnswer?
    let answers: [NeedsYouAnswer]
    var id: String { line }
}

struct NeedsYouAnswer {
    enum Action {
        case open(Place)
        case motion(ItemFacts, compress: Bool)
        case genreSound(Bool)
        case useSettings(kind: String, from: String)
        case makeSample(prefix: String)
        case file(ItemAction, prefix: String, file: ItemFacts.File)
        case originals(OriginalPreview)
    }

    let title: String
    let action: Action
}

@MainActor
extension NeedsYouItem {
    /// The rows, one for each thing the sidebar and badge count.
    static func items(_ facts: MainWindowFacts, kinds: KindsFacts?, files: [String: ItemFacts] = [:],
                      samples: [String: SampleFacts] = [:]) -> [NeedsYouItem] {
        let rows = Attention.waitingItems(facts).filter(\.notifies).map { notice in
            item(notice, facts: facts, kinds: kinds, files: files, samples: samples)
        }
        return rows.enumerated().sorted { left, right in
            let a = left.element, b = right.element
            if a.stopsWork != b.stopsWork { return a.stopsWork }
            if (a.bytes ?? -1) != (b.bytes ?? -1) { return (a.bytes ?? -1) > (b.bytes ?? -1) }
            return left.offset < right.offset
        }.map(\.element)
    }

    /// The samples whose season size a row shows.
    static func sampleReads(_ facts: MainWindowFacts) -> [String] {
        facts.samples.waitingOnYou.map(\.prefix)
    }

    private static func item(_ notice: AttentionNotice, facts: MainWindowFacts, kinds: KindsFacts?,
                             files: [String: ItemFacts], samples: [String: SampleFacts]) -> NeedsYouItem {
        if let pending = facts.work.kindsNeedingYou.first(where: { notice.id.hasPrefix("kind:\($0.kind):") }) {
            return kindItem(notice, pending, kind: kinds?.kinds.first { $0.kind == pending.kind })
        }
        if let sample = facts.samples.waitingOnYou.first(where: { notice.opens == .sample($0.prefix) }) {
            return sampleItem(notice, sample, facts: samples[sample.prefix])
        }
        if let season = facts.work.seasonsNeedingYou.first(where: { notice.opens == .item($0.prefix) }) {
            return seasonItem(notice, season, files: files[season.prefix])
        }
        if let file = facts.work.filesNeedingYou.first(where: { notice.opens == $0.place }) {
            let details = files[file.showPrefix]?.selectingFile(at: file.prefix)
            let asks = fileAsks(details)
            let open = NeedsYouAnswer(title: Words.showFile, action: .open(file.place))
            return NeedsYouItem(id: notice.id, title: file.show, bytes: details?.files.first?.bytes,
                                picture: .posters([file.showPrefix]),
                                asks: asks.isEmpty ? [NeedsYouAsk(line: notice.body, answers: [open])] : asks,
                                opens: notice.opens)
        }
        if let title = facts.work.titlesNeedingYou.first(where: { notice.id == $0.noticeID }) {
            let choices = (title.fileChoices ?? []).map { path in
                NeedsYouAnswer(title: title.fileChoiceNames?[path] ?? Words.folderName(path), action: .open(.item(path)))
            }
            let open = NeedsYouAnswer(title: title.state == "extras_only" ? "Find movie…" : Words.openItem, action: .open(.item(title.prefix)))
            let ask = NeedsYouAsk(line: choices.isEmpty ? notice.body : "Choose a file to review.",
                                  answers: choices.isEmpty ? [open] : choices)
            return NeedsYouItem(id: notice.id, title: title.title, bytes: title.bytes,
                                picture: .posters([title.prefix]), asks: [ask], opens: notice.opens)
        }
        if let computer = facts.computers.first(where: { notice.id.hasPrefix("computer:\($0.key):") }) {
            return NeedsYouItem(id: notice.id, title: computer.name ?? computer.key, picture: .symbol(Words.computerSymbol(computer)),
                                asks: [NeedsYouAsk(line: Words.computerAsk(computer),
                                                   answers: [NeedsYouAnswer(title: Words.showComputer, action: .open(.computer(computer.key)))])],
                                opens: .computer(computer.key), stopsWork: true)
        }
        if let preview = facts.originalPreviews?.first(where: { notice.id.hasPrefix("original:\($0.id)") }) {
            return NeedsYouItem(id: notice.id, title: Words.originalFiles, picture: .symbol("doc.on.doc"),
                                asks: [NeedsYouAsk(line: Words.originalsAsk(preview),
                                                   answers: [NeedsYouAnswer(title: Words.reviewFileList, action: .originals(preview))])],
                                stopsWork: true)
        }
        if let problem = facts.work.replacementProblems.first(where: { notice.opens == .item($0.path) }) {
            let answer = NeedsYouAnswer(title: Words.replacementAction(problem.state), action: .open(.item(problem.path)))
            return NeedsYouItem(id: notice.id, title: notice.title, picture: .posters([MediaPoster.titlePrefix(problem.path)]),
                                asks: [NeedsYouAsk(line: notice.body, answers: [answer])], opens: notice.opens)
        }
        if notice.id == Attention.genreSoundID {
            return NeedsYouItem(id: notice.id, title: notice.title, picture: .symbol("waveform"),
                                asks: [NeedsYouAsk(line: notice.body, answers: [
                                    NeedsYouAnswer(title: "Yes", action: .genreSound(true)),
                                    NeedsYouAnswer(title: "No", action: .genreSound(false)),
                                ])])
        }
        if notice.id == Attention.backupsNoticeID {
            let backups = facts.originalBackups
            return NeedsYouItem(id: notice.id, title: Words.originalBackups, context: Words.count(backups.count, "file"),
                                bytes: backups.bytes, picture: .symbol("archivebox"),
                                asks: [NeedsYouAsk(line: Words.backupsAsk,
                                                   answers: [NeedsYouAnswer(title: Words.reviewAndDelete, action: .open(.originalBackups))])],
                                opens: .originalBackups)
        }
        return NeedsYouItem(id: notice.id, title: notice.title, picture: .symbol("questionmark.circle"),
                            asks: [NeedsYouAsk(line: notice.body, answers: notice.opens.map { [NeedsYouAnswer(title: Words.openItem, action: .open($0))] } ?? [])])
    }

    /// A group of shows decided together; a group whose shows are each decided on their own is shown by the show it asks about.
    private static func kindItem(_ notice: AttentionNotice, _ pending: MainWindowFacts.PendingKind, kind: KindsFacts.Kind?) -> NeedsYouItem {
        let group = Words.kindName(pending.kind)
        let season = pending.sampleSeason ?? pending.sampleStartPrefix
        let showPrefix = season.map(MediaPoster.titlePrefix)
        let showName = showPrefix.map(Words.lastFolder)
        let opens = notice.opens ?? .kind(pending.kind)
        let ask: NeedsYouAsk
        if pending.settingsAvailable == true {
            if let kind, let setting = kind.firstSetting {
                let watchable = kind.showsSampleFirst ? kind.sampleButtonTitle == Words.watchSample : setting.libraryItemId != nil
                ask = NeedsYouAsk(line: Words.useSettingsAsk(setting), look: watchable ? NeedsYouAnswer(title: Words.watchFirst, action: .open(.kind(kind.kind))) : nil,
                                  answers: [NeedsYouAnswer(title: Words.useForShows(kind),
                                                           action: .useSettings(kind: kind.kind, from: setting.fromPrefix))])
            } else {
                ask = NeedsYouAsk(line: Words.useSettingsAsk(nil), answers: [NeedsYouAnswer(title: Words.chooseSettings, action: .open(.kind(pending.kind)))])
            }
        } else if pending.sampleReady == true {
            let line = pending.oneTime == true ? Words.sampleReadyAsk(season: season.map(Words.lastFolder))
                : Words.sampleReadyAsk(show: showName, season: season.map(Words.lastFolder))
            ask = NeedsYouAsk(line: line, answers: [NeedsYouAnswer(title: Words.watchSample, action: .open(opens))])
        } else if Words.sampleNeedsRemaking(pending.sampleStatus), let season {
            ask = NeedsYouAsk(line: Words.remakeSampleAsk,
                              answers: [NeedsYouAnswer(title: Words.makeSample, action: .makeSample(prefix: season))])
        } else {
            switch pending.sampleStatus {
            case "choose_size":
                let reason = pending.sampleSeason == nil ? Words.firstSampleSizeAsk(season.map(Words.lastFolder)) : Words.sampleSizeAsk(nil)
                ask = NeedsYouAsk(line: reason,
                                  answers: [NeedsYouAnswer(title: Words.chooseSize, action: .open(opens))])
            case "choose_balance":
                ask = NeedsYouAsk(line: Words.firstSampleDetailAsk, answers: [NeedsYouAnswer(title: Words.chooseDetail, action: .open(opens))])
            case "pending_review", "completed", "choose_another_show":
                let look = pending.sampleStatus == "choose_another_show" ? nil : pending.sampleSeason.map { NeedsYouAnswer(title: Words.watchIt, action: .open(.sample($0))) }
                ask = NeedsYouAsk(line: Words.sampleCannotDecideGroup(showName),
                                  look: look,
                                  answers: [NeedsYouAnswer(title: Words.chooseAnotherShow, action: .open(.kind(pending.kind)))])
            default:
                ask = NeedsYouAsk(line: Words.firstSampleStopped, answers: [NeedsYouAnswer(title: Words.openSample, action: .open(opens))])
            }
        }
        if pending.oneTime == true, let showPrefix, let showName {
            return NeedsYouItem(id: notice.id, title: showName, context: group,
                                bytes: kind?.shows.first { $0.prefix == showPrefix }?.waitingBytes,
                                picture: .posters([showPrefix]), asks: [ask], opens: .kind(pending.kind))
        }
        return NeedsYouItem(id: notice.id, title: group, context: kind.map { Words.kindMembers($0).joined(separator: " · ") },
                            bytes: kind?.waitingBytes, picture: .posters(kind.map { $0.shows.prefix(3).map(\.prefix) } ?? []), asks: [ask],
                            opens: .kind(pending.kind))
    }

    private static func sampleItem(_ notice: AttentionNotice, _ sample: MainWindowFacts.Sample, facts: SampleFacts?) -> NeedsYouItem {
        let place = Place.sample(sample.prefix)
        let ask = if sample.state == "ready_to_compare" {
            NeedsYouAsk(line: Words.sampleReadyAsk(season: nil), answers: [NeedsYouAnswer(title: Words.watchSample, action: .open(place))])
        } else if sample.action == "choose_size" {
            NeedsYouAsk(line: Words.sampleSizeAsk(sample.failure),
                        answers: [NeedsYouAnswer(title: Words.chooseSize, action: .open(place))])
        } else {
            NeedsYouAsk(line: Words.sampleFailure(sample.failure) ?? Words.sampleStopped,
                        answers: [NeedsYouAnswer(title: Words.makeSample, action: .makeSample(prefix: sample.prefix))])
        }
        return NeedsYouItem(id: notice.id, title: sample.show, context: sample.season.map { "Season \($0)" },
                            bytes: facts?.seasonBytes, picture: .posters([sample.showPrefix]), asks: [ask], opens: place)
    }

    private static func seasonItem(_ notice: AttentionNotice, _ season: TVShowsFacts.Season, files: ItemFacts?) -> NeedsYouItem {
        let waiting = files?.waiting ?? []
        var asks = fileAsks(files)
        if asks.isEmpty {
            asks = [NeedsYouAsk(line: Words.sampleFailure(season.failure) ?? Words.tvSeasonState(season),
                           answers: [NeedsYouAnswer(title: Words.showSeason, action: .open(.item(season.prefix)))])]
        }
        return NeedsYouItem(id: notice.id, title: season.showName, context: Words.seasonName(season),
                            bytes: waiting.isEmpty ? season.bytes : waiting.reduce(0) { $0 + ($1.originalBytes ?? $1.bytes) },
                            picture: .posters([MediaPoster.titlePrefix(season.prefix)]), asks: asks, opens: .item(season.prefix))
    }

    private static func fileAsks(_ files: ItemFacts?) -> [NeedsYouAsk] {
        guard let files else { return [] }
        var asks = files.waiting.filter { $0.needsFileDecision != false }.map { fileAsk($0, season: files.prefix) }
        if files.motionFiles.contains(where: \.needsMotionChoice) {
            asks.insert(NeedsYouAsk(line: files.motionQuestion, answers: [
                NeedsYouAnswer(title: Words.compressAsIs, action: .motion(files, compress: true)),
                NeedsYouAnswer(title: Words.keepTheOriginal, action: .motion(files, compress: false)),
            ]), at: 0)
        }
        return asks
    }

    /// One file's question, answered on the page where Mediaforce takes the answer for that file. A file the Director
    /// judges can be watched first, in the season's player beside the same answers.
    static func fileAsk(_ file: ItemFacts.File, season: String) -> NeedsYouAsk {
        let place = Place.item(season, file: file.id)
        let watch = NeedsYouAnswer(title: Words.watchIt, action: .open(place))
        var answers: [NeedsYouAnswer] = []
        var line = "\(Words.fileName(file)): \(Words.waitingReason(file))"
        var look: NeedsYouAnswer?
        if file.leadsWithReplacement {
            answers.append(NeedsYouAnswer(title: file.replacementAction, action: .open(place)))
        } else if file.canAnswerSizeSearch {
            answers.append(NeedsYouAnswer(title: Words.keepTheOriginal, action: .file(.keepOriginal, prefix: season, file: file)))
            if let goal = file.waitReason?.largerGoalBytes {
                answers.append(NeedsYouAnswer(title: Words.tryLargerGoal(goal), action: .file(.allowLarger, prefix: season, file: file)))
            }
        }
        if let question = file.sizeQuestion {
            line = Words.sizeQuestionAsk(file, question)
            look = watch
            answers += [
                NeedsYouAnswer(title: Words.keepTheOriginal, action: .file(.keepOriginal, prefix: season, file: file)),
                NeedsYouAnswer(title: Words.allowLarger(question), action: .file(.allowLarger, prefix: season, file: file)),
            ]
        } else if file.validation == "size_held" {
            line = Words.sizeHeldAsk(file)
            look = watch
            answers += [
                NeedsYouAnswer(title: Words.keepThisCopy, action: .file(.keepThisCopy, prefix: season, file: file)),
                NeedsYouAnswer(title: Words.makeItAgain, action: .file(.makeAgain, prefix: season, file: file)),
            ]
        }
        if file.heldForUnconfirmedStop {
            line = answers.isEmpty ? Words.heldFileAsk(file) : "\(line) \(Words.heldFileAsk(file))"
            answers.append(NeedsYouAnswer(title: Words.tryHeldFileAgain, action: .file(.releaseHold, prefix: season, file: file)))
        }
        if answers.isEmpty { answers.append(NeedsYouAnswer(title: Words.showFile, action: .open(place))) }
        return NeedsYouAsk(line: line, look: look, answers: answers)
    }
}

/// A row: the space on the left so the biggest reads first, the picture, then the title and each question with its answers.
private struct NeedsYouRow: View {
    static let sizeWidth: CGFloat = 70
    static let pictureWidth: CGFloat = 44
    static let gap: CGFloat = 16
    static let maxWidth: CGFloat = 1040
    static var textInset: CGFloat { sizeWidth + pictureWidth + gap * 2 }

    let item: NeedsYouItem
    let first: Bool
    let posters: PosterStore
    let working: Bool
    let perform: (NeedsYouAnswer) -> Void

    var body: some View {
        HStack(alignment: .top, spacing: Self.gap) {
            Text(item.bytes.map(Words.size) ?? "")
                .font(.system(size: 15).monospacedDigit())
                .foregroundStyle(.secondary)
                .lineLimit(1)
                .frame(width: Self.sizeWidth, alignment: .trailing)
                .help(item.bytes == nil ? "" : Words.spaceCovered)
            NeedsYouPicture(picture: item.picture, posters: posters)
                .frame(width: Self.pictureWidth, alignment: .leading)
            VStack(alignment: .leading, spacing: 7) {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    if let place = item.opens {
                        // The name opens its page, to watch or look closer before answering.
                        Button(item.title) { perform(NeedsYouAnswer(title: item.title, action: .open(place))) }
                            .buttonStyle(QuietLinkStyle(primary: true))
                            .font(.system(size: 15, weight: .semibold))
                            .pointerStyle(.link)
                    } else {
                        Text(item.title).font(.system(size: 15, weight: .semibold))
                    }
                    if let context = item.context {
                        Text(context).foregroundStyle(.secondary)
                    }
                }
                ForEach(item.asks) { ask in
                    DecisionLine {
                        Text(ask.line).fixedSize(horizontal: false, vertical: true)
                    } buttons: {
                        if working, case .sample = item.opens {
                            ProgressView(Words.preparingSample).controlSize(.small)
                        }
                        if let look = ask.look {
                            Button(look.title) { perform(look) }
                                .buttonStyle(QuietLinkStyle())
                                .padding(.trailing, 4)
                        }
                        ForEach(Array(ask.answers.enumerated()), id: \.offset) { index, answer in
                            // The page's one strong button: the first row's last answer, as a dialog's default sits last.
                            if first && ask.id == item.asks.first?.id && index == ask.answers.count - 1 {
                                Button(answer.title) { perform(answer) }.buttonStyle(.borderedProminent)
                            } else {
                                Button(answer.title) { perform(answer) }
                            }
                        }
                    }
                }
            }
            .disabled(working)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(.vertical, 14)
    }
}

/// A row's picture, all one size: a show's poster, a small stack for a group of shows, or a symbol for everything else.
private struct NeedsYouPicture: View {
    let picture: NeedsYouItem.Picture
    let posters: PosterStore

    var body: some View {
        switch picture {
        case .posters(let prefixes) where prefixes.count > 1:
            ZStack(alignment: .topLeading) {
                ForEach(Array(prefixes.enumerated().reversed()), id: \.offset) { index, prefix in
                    poster(prefix, width: 34)
                        .overlay(RoundedRectangle(cornerRadius: 3, style: .continuous)
                            .strokeBorder(Color(nsColor: .textBackgroundColor), lineWidth: 1))
                        .offset(x: CGFloat(index) * 5, y: CGFloat(index) * 6)
                }
            }
            .frame(width: 44, height: 66, alignment: .topLeading)
        case .posters(let prefixes):
            poster(prefixes.first ?? "", width: 44)
        case .symbol(let name):
            RoundedRectangle(cornerRadius: 4, style: .continuous)
                .fill(Color.primary.opacity(0.05))
                .frame(width: 44, height: 66)
                .overlay(Image(systemName: name).font(.system(size: 19)).foregroundStyle(.secondary))
                .accessibilityHidden(true)
        }
    }

    private func poster(_ prefix: String, width: CGFloat) -> some View {
        MediaPoster(titlePrefix: prefix, name: Words.lastFolder(prefix),
                    kind: MediaKind(rawValue: String(prefix.split(separator: "/").first ?? "")) ?? .other,
                    posters: posters, width: width)
    }
}

import SwiftUI

struct SamplePage: View {
    let prefix: String
    let model: MainWindowModel
    let openItem: (String) -> Void
    var namePage: (String) -> Void = { _ in }
    @State private var facts: SampleFacts?

    var body: some View {
        let names = self.names
        let title = Words.sampleTitle(names.season)
        PageFrame(title: title, subtitle: names.show) {
            SampleWork(prefix: prefix, model: model, facts: $facts, openItem: openItem)
        }
        .onChange(of: title, initial: true) { _, title in namePage(title) }
    }

    /// The season names the page and its show is the subtitle, as on the season's own page.
    private var names: (season: String, show: String) {
        if let facts { return Words.seasonTitle(facts.show, facts.season) }
        let samples = (model.summary?.samples.waitingOnYou ?? []) + (model.library.facts?.approvedNotStarted ?? [])
        if let sample = samples.first(where: { $0.prefix == prefix }) { return Words.seasonTitle(sample.show, sample.season) }
        // Until its facts arrive, the page is named by its folders.
        let folders = prefix.split(separator: "/").map(String.init)
        return (Words.folderName(prefix), folders.count > 2 ? folders[folders.count - 2] : "")
    }
}

/// A season's sample and what can be done with it: the headline, the comparison, its facts and the actions. The
/// sample page shows it under the season's name; a kind's page shows it with the season named in the headline.
struct SampleWork: View {
    static let pollInterval: Duration = .seconds(5)

    let prefix: String
    let model: MainWindowModel
    @Binding var facts: SampleFacts?
    var namesSeason = false
    var allowsSeasonChanges = true
    let openItem: (String) -> Void
    // After an action, what else the page around it reads again.
    var acted: () async -> Void = {}
    @State private var unreadable = false
    @State private var working = false
    @State private var refreshes = 0
    @State private var approval: SampleApproval?
    @State private var confirming: SampleActionResult?
    @State private var choices = SampleChoices()
    @State private var players = ComparePlayers()

    private var comparisonReady: Bool { players.comparing && !players.preparing && !players.failed }

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            if let facts {
                if !facts.moments.isEmpty {
                    ComparePlayer(players: players, model: model, moments: .clips(facts.moments),
                                  names: PictureNames(compressed: Words.sample),
                                  gettingReady: Words.gettingSampleReady, couldNotPlay: Words.couldNotPlaySample)
                }
                // The decision, under the player.
                DecisionLine {
                    // On a kind's page the headline names the season, so it opens the season's page.
                    if namesSeason {
                        Button(Words.sampleHeadline(facts, namesSeason: true, now: .now)) { openItem(prefix) }
                            .buttonStyle(QuietLinkStyle(primary: true))
                    } else {
                        Text(Words.sampleHeadline(facts, namesSeason: false, now: .now))
                    }
                } buttons: {
                    if model.preparingSamples.contains(prefix) {
                        ProgressView(Words.preparingSample).controlSize(.small)
                    } else if facts.isInProgress {
                        ProgressView()
                            .controlSize(.small)
                    }
                    SampleActions(
                        facts: facts, working: working, comparisonReady: comparisonReady, allowsSeasonChanges: allowsSeasonChanges, approve: { startApproval(scope: $0) }, make: { make(size: $0) },
                        compress: compress, openItem: { openItem(prefix) }
                    )
                }
                if let failure = Words.sampleFailure(facts.failure), facts.state == "needs_help" {
                    Text(failure)
                        .foregroundStyle(.secondary)
                }
                if allowsSeasonChanges, facts.actions.contains(.chooseSize) || (choices.askingSize && !facts.sizeChoices.isEmpty) {
                    if comparisonReady {
                        SizeChoices(facts: facts, working: working) { make(size: $0) }
                    } else if players.failed, facts.sizeChoices.contains(where: { $0.key == "recommended" }) {
                        Button(Words.makeSampleAgain) { make(size: "recommended") }.disabled(working)
                    }
                }
                SampleFactsGrid(facts: facts)
                if let coverage = Words.sampleCoverage(facts) {
                    Text(coverage)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if allowsSeasonChanges, (facts.canChooseBalance || choices.askingSize) && !facts.balanceChoices.isEmpty {
                    Picker(Words.sampleBalance, selection: Binding(
                        get: {
                            choices.selectedBalance ?? facts.balanceChoices.first(where: \.selected)?.key
                        },
                        set: { choices.selectedBalance = $0 }
                    )) {
                        ForEach(facts.balanceChoices) { choice in
                            Text(choice.label)
                                .help(choice.detail)
                                .accessibilityHint(choice.detail)
                                .tag(Optional(choice.key))
                        }
                    }
                    .pickerStyle(.radioGroup)
                    .disabled(working)
                    .fixedSize(horizontal: false, vertical: true)
                }
                if allowsSeasonChanges, (facts.canChooseBalance || choices.askingSize), let picture = facts.picture {
                    Picker(Words.fourK, selection: Binding(
                        get: { choices.keepFullHeight ?? picture.keepsFullHeight },
                        set: { choices.keepFullHeight = $0 }
                    )) {
                        Text(Words.bringDownTo(picture.limit)).tag(false)
                        Text(Words.keepFourK).tag(true)
                    }
                    .pickerStyle(.radioGroup)
                    .disabled(working)
                    .fixedSize(horizontal: false, vertical: true)
                }
            } else if unreadable {
                Text(Words.staleNotice(.failing, lastHeard: nil))
                    .foregroundStyle(.secondary)
            } else {
                Text("Loading sample…").foregroundStyle(.secondary)
            }
        }
        .task { await model.follow(model.library) }
        .task(id: refreshes) { await watch() }
        .onDisappear { players.pause() }
        .confirmationDialog(
            confirming?.code.flatMap(Words.sampleConfirmation)?.title ?? "",
            isPresented: Binding(get: { confirming != nil }, set: { if !$0 { confirming = nil } }),
            presenting: confirming
        ) { result in
            Button(facts?.approvalTitle(approval?.scope ?? "season") ?? "Approve sample") {
                approval?.confirmed.append(String((result.code ?? "").dropFirst("confirm_".count)))
                approve()
            }
            Button(Words.cancel, role: .cancel) {}
        } message: { result in
            Text(result.message ?? result.code.flatMap(Words.sampleConfirmation)?.message ?? "")
        }
    }

    private func watch() async {
        repeat {
            do {
                facts = try await model.client.sample(prefix)
                unreadable = false
                dropApprovalIfChanged()
            } catch {
                unreadable = facts == nil
            }
            guard facts?.isInProgress == true else { return }
            try? await Task.sleep(for: Self.pollInterval)
        } while !Task.isCancelled
    }

    private func startApproval(scope: String) {
        approval = SampleApproval(reviewedDraftHash: facts?.draftHash ?? "", scope: scope)
        approve()
    }

    private func dropApprovalIfChanged() {
        guard let approval, !approval.stillReviewed(facts) else { return }
        self.approval = nil
        if confirming != nil {
            confirming = nil
            model.notice = approval.changeNotice(facts)
        }
    }

    private func approve() {
        let changedNotice = approval?.changeNotice(facts) ?? .sampleChanged
        dropApprovalIfChanged()
        guard let approval else {
            model.notice = changedNotice
            return
        }
        act {
            let result = try await $0.approveSample(prefix, confirm: approval.confirmed, draftHash: approval.reviewedDraftHash, scope: approval.scope)
            if let code = result.code, Words.sampleConfirmation(code) != nil {
                confirming = result
                return nil
            }
            if result.code == "approval_scope_changed" {
                self.approval = nil
                return ActionNotice.approvalScopeChanged.explained(by: result.message)
            }
            if result.code == "sample_changed" {
                self.approval = nil
                return ActionNotice.sampleChanged.explained(by: result.message)
            }
            return choices.compressed(result, facts: facts, refusal: .approvalRefused)
        }
    }

    private func compress() {
        act {
            let result = try await $0.compressSeason(prefix)
            return choices.compressed(result, facts: facts)
        }
    }

    private func make(size: String?) {
        act { _ in
            guard let result = await model.makeSample(prefix, size: size, balance: choices.balance(in: facts),
                                                      keepFullHeight: choices.picture(in: facts)) else { return nil }
            return choices.made(result, facts: facts)
        }
    }

    private func act(_ action: @escaping @MainActor (MediaforceClient) async throws -> ActionNotice?) {
        working = true
        Task {
            do {
                if let notice = try await action(model.client) { model.notice = notice }
            } catch {
                model.notice = .unanswered
            }
            working = false
            refreshes += 1
            await model.refreshAfterAction()
            await acted()
        }
    }
}

struct SampleFactsGrid: View {
    let facts: SampleFacts

    var body: some View {
        Grid(alignment: .leadingFirstTextBaseline, horizontalSpacing: 18, verticalSpacing: 6) {
            ForEach(Words.sampleFacts(facts), id: \.label) { fact in
                GridRow {
                    Text(fact.label)
                        .foregroundStyle(.secondary)
                    Text(fact.value)
                        .monospacedDigit()
                }
            }
        }
    }
}

private extension SampleFacts {
    var scopeName: String { season == nil ? "this title" : "this season" }

    func approvalTitle(_ scope: String) -> String {
        scope == "season" ? "Approve for \(scopeName) and start compressing" : "Approve for all \(Words.kindName(scope).lowercased())"
    }
}

/// The sizes to choose from when the sample can't be made until one is chosen.
struct SizeChoices: View {
    let facts: SampleFacts
    let working: Bool
    let make: (String?) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Choose a size for \(facts.scopeName)")
                .font(.headline)
            HStack(spacing: 10) {
                ForEach(facts.sizeChoices) { choice in
                    Button("\(Words.sizeChoice(choice)) for \(facts.scopeName)") { make(choice.key) }
                }
            }
        }
        .disabled(working)
    }
}

/// The sample's buttons, in its decision line.
struct SampleActions: View {
    let facts: SampleFacts
    let working: Bool
    let comparisonReady: Bool
    var allowsSeasonChanges = true
    let approve: (String) -> Void
    let make: (String?) -> Void
    let compress: () -> Void
    let openItem: () -> Void

    var body: some View {
        let actions = facts.actions
        HStack(spacing: 10) {
            if actions.contains(.approve) {
                Button(facts.approvalTitle(facts.approvalKind ?? "season")) { approve(facts.approvalKind ?? "season") }
                    .buttonStyle(.borderedProminent)
                if facts.approvalKind != nil {
                    Button("Approve for \(facts.scopeName) only") { approve("season") }
                }
            }
            if actions.contains(.startCompressing) {
                Button(Words.startCompressing, action: compress)
                    .buttonStyle(.borderedProminent)
            }
            // Checking, replacing, retrying and motion choices live on the season's page.
            if let next = actions.first(where: SampleFacts.seasonPageActions.contains) {
                Button(Words.workAction(next), action: openItem)
                    .buttonStyle(.borderedProminent)
            }
            if allowsSeasonChanges && actions.contains(.makeSample) {
                Button(Words.makeSample) { make(nil) }
                    .buttonStyle(.borderedProminent)
            }
            if allowsSeasonChanges && actions.contains(.makeAgain) {
                Button(Words.makeSampleAgain) { make(nil) }
            }
            if allowsSeasonChanges && comparisonReady && actions.contains(.tryAnotherSize) {
                Menu("Try another size for \(facts.scopeName)") {
                    ForEach(facts.sizeChoices) { choice in
                        Button("\(Words.sizeChoice(choice)) for \(facts.scopeName)") { make(choice.key) }
                    }
                }
            }
        }
        .disabled(working)
    }
}

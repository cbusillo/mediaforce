import SwiftUI

/// A page that names itself in the window's title bar, as Mail names a mailbox, and starts with its content.
struct PageFrame<Content: View>: View {
    let title: String
    var subtitle = ""
    var scrolls = true
    @ViewBuilder let content: Content

    var body: some View {
        Group {
            if scrolls {
                ScrollView { document }
            } else {
                document
            }
        }
        .scrollBounceBehavior(.basedOnSize)
        .background(Color(nsColor: .textBackgroundColor))
        .navigationTitle(title)
        .navigationSubtitle(subtitle)
    }

    private var document: some View {
        VStack(alignment: .leading, spacing: 18) {
            content
        }
        .padding(.horizontal, 34)
        .padding(.vertical, 20)
        .frame(maxWidth: .infinity, maxHeight: scrolls ? nil : .infinity, alignment: .topLeading)
    }
}

@MainActor
@Observable
final class TopicFacts<Facts: Decodable & Sendable> {
    let name: String
    private(set) var facts: Facts?
    private(set) var failed = false
    private(set) var lastHeard: Date?
    private var wanted: SummaryRevision?
    private var applied: SummaryRevision?
    private var task: Task<Void, Never>?
    private var readers = 0
    var isCurrent: Bool { applied == wanted && facts != nil }

    init(_ name: String) { self.name = name }

    func receive(
        _ version: SummaryRevision, reconnect: Bool, active: Bool, client: MediaforceClient,
        failed: ((Error) -> Void)? = nil, applied: ((Facts) -> Void)? = nil
    ) {
        if !reconnect, let wanted, wanted.instance == version.instance, version.revision <= wanted.revision { return }
        wanted = version
        if active || readers > 0 { _ = refresh(client, reconcile: reconnect, retry: true, failed: failed, applied: applied) }
    }

    func follow(_ client: MediaforceClient, live: Bool) async {
        readers += 1
        defer {
            readers -= 1
            if readers == 0 { task?.cancel() }
        }
        if readers == 1 && (!isCurrent || failed) { _ = refresh(client, reconcile: false, retry: live) }
        let (lifetime, _) = AsyncStream<Void>.makeStream()
        for await _ in lifetime {}
    }

    func disconnect() {
        task?.cancel()
        failed = facts != nil || readers > 0
    }

    @discardableResult
    func refresh(
        _ client: MediaforceClient, reconcile: Bool, retry: Bool, failed: ((Error) -> Void)? = nil,
        applied: ((Facts) -> Void)? = nil
    ) -> Task<Void, Never> {
        task?.cancel()
        let expected = wanted
        let next = Task {
            var reconcile = reconcile
            while !Task.isCancelled {
                do {
                    let reply = try await client.readFacts(Facts.self, topic: name, reconcile: reconcile)
                    guard !Task.isCancelled else { return }
                    if let expected, reply.instance != expected.instance || reply.revision < expected.revision {
                        throw LibraryReadInProgress()
                    }
                    wanted = reply.version
                    self.applied = reply.version
                    facts = reply.facts
                    self.failed = false
                    lastHeard = .now
                    applied?(reply.facts)
                    return
                } catch {
                    guard !Task.isCancelled else { return }
                    self.failed = true
                    failed?(error)
                    guard retry else { return }
                    reconcile = false
                    do { try await Task.sleep(for: .seconds(2)) } catch { return }
                }
            }
        }
        task = next
        return next
    }

    func reconcile(_ client: MediaforceClient) {
        if readers > 0 { refresh(client, reconcile: true, retry: true) }
    }

    func update(_ value: Facts) { facts = value }
}


struct LibraryStatePicker: View {
    @Binding var selection: LibraryStateGroup?

    var body: some View {
        Picker(Words.stateColumn, selection: $selection) {
            Text(Words.allStates).tag(LibraryStateGroup?.none)
            ForEach(LibraryStateGroup.allCases) { choice in
                Text(Words.libraryState(choice)).tag(Optional(choice))
            }
        }
        .fixedSize()
    }
}

/// A decision as one plain line with its buttons beside it, as on a kind's page. When the buttons leave the line too
/// little room, they move under it instead of squeezing it.
struct DecisionLine<Line: View, Buttons: View>: View {
    @ViewBuilder let line: Line
    @ViewBuilder let buttons: Buttons

    var body: some View {
        ViewThatFits(in: .horizontal) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                line
                Spacer(minLength: 12)
                HStack(spacing: 8) { buttons }.fixedSize()
            }
            VStack(alignment: .leading, spacing: 8) {
                line.fixedSize(horizontal: false, vertical: true)
                HStack(spacing: 8) { buttons }.fixedSize()
            }
        }
    }
}

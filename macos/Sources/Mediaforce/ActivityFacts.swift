import Foundation

struct ActivityFacts: Decodable, Sendable {
    let startsAt: String
    let endsAt: String
    let computers: [Computer]
    let linedUp: [File]
    let nextSeason: MainWindowFacts.Season?

    struct Computer: Decodable, Sendable, Identifiable {
        let key: String
        let windows: [Window]
        let finishCurrentFile: Bool
        var id: String { key }
    }

    struct Window: Decodable, Sendable {
        let startsAt: String
        let endsAt: String
    }

    typealias File = ComputersFacts.File

    func fraction(_ timestamp: String, now: Date? = nil) -> Double? {
        guard let date = Self.date(timestamp), let start = now ?? Self.date(startsAt), let end = Self.date(endsAt) else { return nil }
        let span = now == nil ? end.timeIntervalSince(start) : 24 * 3600
        guard span > 0 else { return nil }
        return min(1, max(0, date.timeIntervalSince(start) / span))
    }

    static func date(_ timestamp: String) -> Date? {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter.date(from: timestamp) ?? ISO8601DateFormatter().date(from: timestamp)
    }

    static func time(_ timestamp: String?) -> String? {
        guard let timestamp, let date = date(timestamp) else { return nil }
        return date.formatted(.dateTime.weekday(.abbreviated).hour(.defaultDigits(amPM: .abbreviated)).minute())
    }
}

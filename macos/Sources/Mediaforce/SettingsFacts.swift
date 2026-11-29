import Foundation

struct LibrarySettingsFacts: Decodable, Sendable, Equatable {
    let libraries: [Library]
    let workingFolder: String
    let catalogRefreshHours: Double
    let types: [String]
    let revision: String

    struct Library: Codable, Sendable, Equatable {
        var key: String
        var name: String
        var folder: String
        var type: String
        var plexPath: String
        var typeChangeConfirmation: String?
    }
}

struct LibrarySettingsSave: Encodable, Sendable, Equatable {
    let libraries: [LibrarySettingsFacts.Library]
    let workingFolder: String
    let catalogRefreshHours: Double
    let revision: String
}

struct LibrarySettingsSaveResult: Decodable, Sendable {
    let ok: Bool
    let code: String?
    let settings: LibrarySettingsFacts?
}

struct LibraryTypePreview: Decodable, Sendable, Equatable {
    let key: String
    let fromType: String
    let toType: String
    let itemCount: Int
    let acknowledgement: String
}

struct LibraryTypePreviewResult: Decodable, Sendable {
    let preview: LibraryTypePreview
}

struct LibrarySettingsDraft: Equatable {
    struct Row: Identifiable, Equatable {
        let id = UUID()
        var library: LibrarySettingsFacts.Library
    }

    enum TypeChoice: Equatable {
        case applied
        case needsPreview(key: String)
    }

    var rows: [Row]
    var workingFolder: String
    var catalogRefreshHours: Double
    let revision: String

    init(_ facts: LibrarySettingsFacts) {
        rows = facts.libraries.map { Row(library: $0) }
        workingFolder = facts.workingFolder
        catalogRefreshHours = facts.catalogRefreshHours
        revision = facts.revision
    }

    var saveBody: LibrarySettingsSave {
        LibrarySettingsSave(
            libraries: rows.map(\.library),
            workingFolder: workingFolder.trimmingCharacters(in: .whitespaces),
            catalogRefreshHours: catalogRefreshHours,
            revision: revision
        )
    }

    mutating func addLibrary(type: String) {
        rows.append(Row(library: .init(key: "", name: "", folder: "", type: type, plexPath: "")))
    }

    mutating func remove(_ id: Row.ID) {
        rows.removeAll { $0.id == id }
    }

    /// A saved library changes type only after the server's preview is confirmed, as on the website.
    mutating func chooseType(_ type: String, for id: Row.ID, saved: LibrarySettingsFacts) -> TypeChoice {
        guard let index = rows.firstIndex(where: { $0.id == id }), rows[index].library.type != type else { return .applied }
        let key = rows[index].library.key
        guard let savedType = saved.libraries.first(where: { $0.key == key && !key.isEmpty })?.type,
              savedType != type else {
            rows[index].library.type = type
            rows[index].library.typeChangeConfirmation = nil
            return .applied
        }
        return .needsPreview(key: key)
    }

    mutating func confirmType(_ preview: LibraryTypePreview, for id: Row.ID) {
        guard let index = rows.firstIndex(where: { $0.id == id }) else { return }
        rows[index].library.type = preview.toType
        rows[index].library.typeChangeConfirmation = preview.acknowledgement
    }
}

struct ComputerSettingsFacts: Decodable, Sendable, Equatable {
    let computers: [Computer]
    let schedules: [Schedule]
    let builtInSchedules: [String]
    let abilities: [String]
    let mediaAccessOptions: [String]
    let days: [String]
    let libraries: [Library]
    let revision: String

    /// `id` names the stored computer it was loaded from; a new computer's is empty.
    struct Computer: Codable, Sendable, Equatable {
        var id: String
        var name: String
        var address: String
        var abilities: [String]
        var schedule: String
        var libraries: [String]
        var atOnce: Int
        var wakeAddress: String
        var priority: Int
        var mediaAccess: String
        var mediaforceFolder: String
        var workingFolder: String
        var scratchFolder: String
        var libraryFolders: [LibraryFolder]
        var startCommand: String
        var stopCommand: String
        var startWaitSeconds: Int
    }

    struct LibraryFolder: Codable, Sendable, Equatable {
        var library: String
        var folder: String
    }

    /// A new schedule's key is a placeholder the server replaces; computers choose it by that key until then.
    /// Its own days and hours apply on every date none of its seasons cover.
    struct Schedule: Codable, Sendable, Equatable, WindowHours {
        var key: String
        var name: String
        var days: [String]
        var allDayDays: [String]
        var startHour: Int
        var endHour: Int
        var secondHours: [Int]? = nil
        var seasons: [Season]? = nil
        var finishCurrentFile: Bool? = nil

        mutating func addSeason() {
            seasons = (seasons ?? []) + [Season(
                name: "", from: "05-01", to: "09-30", days: days, allDayDays: allDayDays,
                startHour: startHour, endHour: endHour, secondHours: secondHours
            )]
        }
    }

    /// `from` and `to` are month and day, such as "05-01", both included; a season may run past the year's end.
    struct Season: Codable, Sendable, Equatable, WindowHours {
        var name: String
        var from: String
        var to: String
        var days: [String]
        var allDayDays: [String]
        var startHour: Int
        var endHour: Int
        var secondHours: [Int]? = nil
    }

    struct Library: Decodable, Sendable, Equatable {
        let key: String
        let name: String
    }
}

/// The days and hours a work window is open: days with one or two blocks of hours, and days open all day.
protocol WindowHours {
    var days: [String] { get set }
    var allDayDays: [String] { get set }
    var startHour: Int { get set }
    var endHour: Int { get set }
    var secondHours: [Int]? { get set }
}

/// A season's start or end as a month and day of a leap year, so February 29 is a choice.
struct MonthDay: Equatable {
    static let daysInMonth = [31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    var month: Int
    var day: Int

    init(month: Int, day: Int) {
        self.month = min(max(month, 1), 12)
        self.day = min(max(day, 1), Self.daysInMonth[self.month - 1])
    }

    init(_ text: String) {
        let parts = text.split(separator: "-").compactMap { Int($0) }
        self.init(month: parts.first ?? 1, day: parts.count > 1 ? parts[1] : 1)
    }

    var text: String { String(format: "%02d-%02d", month, day) }
    var isMonthStart: Bool { day == 1 }
    var isMonthEnd: Bool { day == Self.daysInMonth[month - 1] || (month == 2 && day == 28) }
}

struct ComputerSettingsSave: Encodable, Sendable, Equatable {
    let computers: [ComputerSettingsFacts.Computer]
    let schedules: [ComputerSettingsFacts.Schedule]
    let revision: String
}

struct ComputerSettingsSaveResult: Decodable, Sendable {
    let ok: Bool
    let code: String?
    let settings: ComputerSettingsFacts?
}

struct ComputerSettingsDraft: Equatable {
    struct ComputerRow: Identifiable, Equatable {
        let id = UUID()
        var computer: ComputerSettingsFacts.Computer
    }

    struct ScheduleRow: Identifiable, Equatable {
        let id = UUID()
        var schedule: ComputerSettingsFacts.Schedule
    }

    var computers: [ComputerRow]
    var schedules: [ScheduleRow]
    let revision: String

    init(_ facts: ComputerSettingsFacts) {
        computers = facts.computers.map { ComputerRow(computer: $0) }
        schedules = facts.schedules.map { ScheduleRow(schedule: $0) }
        revision = facts.revision
    }

    var saveBody: ComputerSettingsSave {
        ComputerSettingsSave(
            computers: computers.map(\.computer),
            schedules: schedules.map(\.schedule),
            revision: revision
        )
    }

    mutating func addComputer(abilities: [String], mediaAccess: String) {
        computers.append(ComputerRow(computer: .init(
            id: "", name: "", address: "", abilities: abilities, schedule: "always", libraries: [], atOnce: 1,
            wakeAddress: "", priority: 0, mediaAccess: mediaAccess, mediaforceFolder: "", workingFolder: "",
            scratchFolder: "", libraryFolders: [], startCommand: "", stopCommand: "", startWaitSeconds: 180
        )))
    }

    mutating func addSchedule(days: [String]) {
        schedules.append(ScheduleRow(schedule: .init(
            key: "new-\(UUID().uuidString.lowercased())", name: "", days: days, allDayDays: [], startHour: 22, endHour: 8
        )))
    }

    mutating func removeComputer(_ id: ComputerRow.ID) {
        computers.removeAll { $0.id == id }
    }

    mutating func removeSchedule(_ id: ScheduleRow.ID) {
        schedules.removeAll { $0.id == id }
    }

    func computersUsing(_ schedule: ComputerSettingsFacts.Schedule) -> Int {
        computers.filter { $0.computer.schedule == schedule.key }.count
    }

    /// An empty list means every library, as the website stores it; choosing every library stores it empty again.
    static func allows(_ computer: ComputerSettingsFacts.Computer, library: String) -> Bool {
        computer.libraries.isEmpty || computer.libraries.contains(library)
    }

    static func togglingLibrary(_ library: String, in chosen: [String], all: [String]) -> [String] {
        var explicit = chosen.isEmpty ? all : chosen
        if let index = explicit.firstIndex(of: library) {
            explicit.remove(at: index)
        } else {
            explicit.append(library)
        }
        guard !explicit.isEmpty else { return chosen }
        return Set(all).isSubset(of: explicit) ? [] : explicit
    }

    /// A day runs either in the window or all day, never both.
    static func togglingDay<Hours: WindowHours>(
        _ day: String, allDay: Bool, in schedule: Hours, order: [String]
    ) -> Hours {
        var schedule = schedule
        let chosen = allDay ? schedule.allDayDays : schedule.days
        if chosen.contains(day) {
            if allDay { schedule.allDayDays.removeAll { $0 == day } } else { schedule.days.removeAll { $0 == day } }
            return schedule
        }
        let ordered: ([String]) -> [String] = { days in order.filter { days.contains($0) || $0 == day } }
        if allDay {
            schedule.allDayDays = ordered(schedule.allDayDays)
            schedule.days.removeAll { $0 == day }
        } else {
            schedule.days = ordered(schedule.days)
            schedule.allDayDays.removeAll { $0 == day }
        }
        return schedule
    }
}

/// Settings learn only whether each key is set, never a key itself.
struct MetadataSettingsFacts: Decodable, Sendable, Equatable {
    let plex: Plex
    let tmdb: TMDB
    var sonarr: FileService?
    var radarr: FileService?

    struct FileService: Decodable, Sendable, Equatable {
        let address: String
        let keySet: Bool
    }

    let revision: String

    struct Plex: Decodable, Sendable, Equatable {
        let enabled: Bool
        let address: String
        let keySet: Bool
    }

    struct TMDB: Decodable, Sendable, Equatable {
        let enabled: Bool
        let keySet: Bool
    }
}

/// Whether Plex and TMDB each accept the saved key, as the server last checked.
struct MetadataConnections: Decodable, Sendable, Equatable {
    let plex: String
    let tmdb: String
}

/// What the Plex and TMDB tab says about one key: set or not, and whether the service accepted it when last checked.
enum ServiceKeyState: Equatable {
    case notSet, checking, saved, connected, rejected, unreachable

    init(keySet: Bool, checking: Bool, checked: String?) {
        guard keySet else { self = .notSet; return }
        guard !checking else { self = .checking; return }
        switch checked {
        case "connected": self = .connected
        case "rejected": self = .rejected
        case "unreachable": self = .unreachable
        default: self = .saved
        }
    }
}

/// A key entered once in Settings, sent to the server to keep in the Keychain.
struct ServiceKeySave: Encodable, Sendable, Equatable {
    let service: String
    let key: String
}

struct MetadataSettingsSave: Encodable, Sendable, Equatable {
    struct Plex: Encodable, Sendable, Equatable {
        var enabled: Bool
        var address: String
    }

    struct TMDB: Encodable, Sendable, Equatable {
        var enabled: Bool
    }

    struct FileService: Encodable, Sendable, Equatable {
        var address: String
    }

    let plex: Plex
    let tmdb: TMDB
    var sonarr: FileService?
    var radarr: FileService?
    let revision: String
}

struct MetadataSettingsSaveResult: Decodable, Sendable {
    let ok: Bool
    let code: String?
    let settings: MetadataSettingsFacts?
}

struct MetadataSettingsDraft: Equatable {
    var plex: MetadataSettingsSave.Plex
    var sonarrAddress: String
    var radarrAddress: String
    var tmdb: MetadataSettingsSave.TMDB
    let revision: String

    init(_ facts: MetadataSettingsFacts) {
        plex = .init(enabled: facts.plex.enabled, address: facts.plex.address)
        sonarrAddress = facts.sonarr?.address ?? ""
        radarrAddress = facts.radarr?.address ?? ""
        tmdb = .init(enabled: facts.tmdb.enabled)
        revision = facts.revision
    }

    var saveBody: MetadataSettingsSave {
        MetadataSettingsSave(
            plex: .init(enabled: plex.enabled, address: plex.address.trimmingCharacters(in: .whitespaces)),
            tmdb: tmdb,
            sonarr: .init(address: sonarrAddress.trimmingCharacters(in: .whitespaces)),
            radarr: .init(address: radarrAddress.trimmingCharacters(in: .whitespaces)),
            revision: revision
        )
    }
}

/// The compression defaults the website edits, under the Compression tab's own names.
struct CompressionSettingsFacts: Decodable, Sendable, Equatable {
    let aim: String
    let sizeGoalMb: Double
    let sizeGoalMinutes: Double
    let largestPercent: Double
    let tallestPicture: Int
    let grain: Int
    let measurement: String
    let appearanceTarget: Double
    let appearanceMinimum: Double
    let detailTarget: Double
    let detailMinimum: Double
    let sampleMethod: String
    let sizeGoalMode: String
    let aims: [String]
    let measurements: [String]
    let sampleMethods: [String]
    let revision: String
}

struct CompressionSettingsSave: Encodable, Sendable, Equatable {
    var aim: String
    var sizeGoalMb: Double
    var sizeGoalMinutes: Double
    var largestPercent: Double
    var tallestPicture: Int
    var grain: Int
    var measurement: String
    var appearanceTarget: Double
    var appearanceMinimum: Double
    var detailTarget: Double
    var detailMinimum: Double
    var sampleMethod: String
    let revision: String
}

struct CompressionSettingsSaveResult: Decodable, Sendable {
    let ok: Bool
    let code: String?
    let settings: CompressionSettingsFacts?
}

struct CompressionSettingsDraft: Equatable {
    var saveBody: CompressionSettingsSave

    init(_ facts: CompressionSettingsFacts) {
        saveBody = CompressionSettingsSave(
            aim: facts.aim,
            sizeGoalMb: facts.sizeGoalMb,
            sizeGoalMinutes: facts.sizeGoalMinutes,
            largestPercent: facts.largestPercent,
            tallestPicture: facts.tallestPicture,
            grain: facts.grain,
            measurement: facts.measurement,
            appearanceTarget: facts.appearanceTarget,
            appearanceMinimum: facts.appearanceMinimum,
            detailTarget: facts.detailTarget,
            detailMinimum: facts.detailMinimum,
            sampleMethod: facts.sampleMethod,
            revision: facts.revision
        )
    }
}

extension JSONEncoder {
    static let mediaforce: JSONEncoder = {
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        encoder.outputFormatting = .sortedKeys
        return encoder
    }()
}

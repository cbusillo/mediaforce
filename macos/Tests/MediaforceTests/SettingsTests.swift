import Foundation
import XCTest
@testable import Mediaforce

final class SettingsTests: XCTestCase {
    static let serverFacts = """
    {"libraries": [{"key": "movies", "name": "Movies", "folder": "/Volumes/media/movies", "type": "movie",
                    "plex_path": "/data/movies"},
                   {"key": "tv", "name": "Tv", "folder": "/Volumes/media/tv", "type": "tv", "plex_path": ""}],
     "working_folder": "/Volumes/media/transcode", "catalog_refresh_hours": 6.0,
     "types": ["tv", "movie", "spatial", "other"], "revision": "r1"}
    """

    private func facts() throws -> LibrarySettingsFacts {
        try JSONDecoder.mediaforce.decode(LibrarySettingsFacts.self, from: Data(Self.serverFacts.utf8))
    }

    private func json(_ save: LibrarySettingsSave) throws -> NSDictionary {
        try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder.mediaforce.encode(save)) as? NSDictionary)
    }

    func testLibrarySettingsDecodeFromServerShape() throws {
        let decoded = try facts()
        XCTAssertEqual(decoded.libraries.map(\.key), ["movies", "tv"])
        XCTAssertEqual(decoded.libraries.map(\.type), ["movie", "tv"])
        XCTAssertEqual(decoded.libraries[0].folder, "/Volumes/media/movies")
        XCTAssertEqual(decoded.libraries.map(\.plexPath), ["/data/movies", ""])
        XCTAssertNil(decoded.libraries[0].typeChangeConfirmation)
        XCTAssertEqual(decoded.workingFolder, "/Volumes/media/transcode")
        XCTAssertEqual(decoded.catalogRefreshHours, 6)
        XCTAssertEqual(decoded.types, ["tv", "movie", "spatial", "other"])
        XCTAssertEqual(decoded.revision, "r1")
    }

    func testSaveBodyIsTheLibrarySectionTheServerReads() throws {
        var draft = LibrarySettingsDraft(try facts())
        draft.rows[1].library.name = "TV"
        draft.rows[1].library.plexPath = "/data/tv"
        draft.addLibrary(type: "other")
        draft.rows[2].library.name = "Home Videos"
        draft.rows[2].library.folder = "/Volumes/media/home"
        draft.workingFolder = " /Volumes/media/work "
        draft.catalogRefreshHours = 12

        XCTAssertEqual(try json(draft.saveBody), [
            "libraries": [
                ["key": "movies", "name": "Movies", "folder": "/Volumes/media/movies", "type": "movie",
                 "plex_path": "/data/movies"],
                ["key": "tv", "name": "TV", "folder": "/Volumes/media/tv", "type": "tv", "plex_path": "/data/tv"],
                ["key": "", "name": "Home Videos", "folder": "/Volumes/media/home", "type": "other", "plex_path": ""],
            ],
            "working_folder": "/Volumes/media/work",
            "catalog_refresh_hours": 12,
            "revision": "r1",
        ] as NSDictionary)
    }

    func testSavedLibraryChangesKindOnlyThroughItsConfirmedPreview() throws {
        let saved = try facts()
        var draft = LibrarySettingsDraft(saved)
        let movies = draft.rows[0].id

        XCTAssertEqual(draft.chooseType("other", for: movies, saved: saved), .needsPreview(key: "movies"))
        XCTAssertEqual(draft.rows[0].library.type, "movie")

        draft.confirmType(
            LibraryTypePreview(key: "movies", fromType: "movie", toType: "other", itemCount: 40, acknowledgement: "movies:movie->other"),
            for: movies
        )
        let body = try json(draft.saveBody)
        let sent = try XCTUnwrap((body["libraries"] as? [NSDictionary])?.first)
        XCTAssertEqual(sent["type"] as? String, "other")
        XCTAssertEqual(sent["type_change_confirmation"] as? String, "movies:movie->other")

        XCTAssertEqual(draft.chooseType("movie", for: movies, saved: saved), .applied)
        XCTAssertEqual(draft.rows[0].library.type, "movie")
        XCTAssertNil(draft.rows[0].library.typeChangeConfirmation)
    }

    func testNewLibraryChoosesItsKindWithoutAPreview() throws {
        let saved = try facts()
        var draft = LibrarySettingsDraft(saved)
        draft.addLibrary(type: "other")
        let added = try XCTUnwrap(draft.rows.last?.id)

        XCTAssertEqual(draft.chooseType("tv", for: added, saved: saved), .applied)
        XCTAssertEqual(draft.rows.last?.library.type, "tv")
    }

    func testEveryRefusalCodeHasItsOwnWords() {
        let codes = [
            "working_folder_missing", "working_folder_not_absolute", "refresh_interval_invalid", "library_incomplete",
            "library_name_too_long", "library_folder_not_absolute", "library_folder_duplicate", "library_folders_overlap",
            "library_contains_working_folder", "library_type_unsupported", "library_type_unconfirmed", "no_libraries",
            "plex_path_relative", "plex_path_duplicate",
        ]
        let words = codes.map { Words.librarySaveRefused($0) }
        XCTAssertEqual(Set(words).count, codes.count)
        XCTAssertFalse(words.contains(Words.librarySaveRefused("invalid_settings")))
    }

    static let computerFacts = """
    {"computers": [{"id": "0", "name": "Studio", "address": "studio.local", "abilities": ["encode_queue"],
                    "schedule": "nights", "libraries": [], "at_once": 2, "wake_address": "00:11:22:33:44:55",
                    "priority": 40, "media_access": "stream", "mediaforce_folder": "/Users/me/mediaforce",
                    "working_folder": "", "scratch_folder": "/var/tmp/mf",
                    "library_folders": [{"library": "movies_4k", "folder": "/Volumes/remote/movies"}],
                    "start_command": "", "stop_command": "", "start_wait_seconds": 300}],
     "schedules": [{"key": "nights", "name": "Nights", "days": ["mon", "tue"], "all_day_days": ["sun"],
                    "start_hour": 22, "end_hour": 6}],
     "built_in_schedules": ["always", "never"], "abilities": ["encode_queue", "sample_calibration"],
     "media_access_options": ["mounted", "stream"], "days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
     "libraries": [{"key": "movies_4k", "name": "Movies"}, {"key": "tv", "name": "TV"}], "revision": "c1"}
    """

    private func computers() throws -> ComputerSettingsFacts {
        try JSONDecoder.mediaforce.decode(ComputerSettingsFacts.self, from: Data(Self.computerFacts.utf8))
    }

    private func json(_ save: ComputerSettingsSave) throws -> NSDictionary {
        try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder.mediaforce.encode(save)) as? NSDictionary)
    }

    func testComputerSettingsDecodeFromServerShape() throws {
        let decoded = try computers()
        let studio = try XCTUnwrap(decoded.computers.first)
        XCTAssertEqual(studio.address, "studio.local")
        XCTAssertEqual(studio.atOnce, 2)
        XCTAssertEqual(studio.wakeAddress, "00:11:22:33:44:55")
        XCTAssertEqual(studio.mediaAccess, "stream")
        XCTAssertEqual(studio.libraryFolders, [ComputerSettingsFacts.LibraryFolder(library: "movies_4k", folder: "/Volumes/remote/movies")])
        XCTAssertEqual(studio.startWaitSeconds, 300)
        XCTAssertEqual(decoded.schedules.first?.allDayDays, ["sun"])
        XCTAssertEqual(decoded.builtInSchedules, ["always", "never"])
        XCTAssertEqual(decoded.mediaAccessOptions, ["mounted", "stream"])
        XCTAssertEqual(decoded.libraries.map(\.key), ["movies_4k", "tv"])
        XCTAssertEqual(decoded.revision, "c1")
    }

    func testComputerSaveBodyIsTheSectionTheServerReads() throws {
        let saved = try computers()
        var draft = ComputerSettingsDraft(saved)
        draft.computers[0].computer.name = "Studio Mac"
        draft.addSchedule(days: ["sat"])
        let newKey = draft.schedules[1].schedule.key
        draft.schedules[1].schedule.name = "Weekends"
        draft.schedules[1].schedule.finishCurrentFile = true
        draft.addComputer(abilities: saved.abilities, mediaAccess: "mounted")
        draft.computers[1].computer.address = "laptop.local"
        draft.computers[1].computer.schedule = newKey

        let body = try json(draft.saveBody)
        let sentComputers = try XCTUnwrap(body["computers"] as? [NSDictionary])
        XCTAssertEqual(sentComputers[0], [
            "id": "0", "name": "Studio Mac", "address": "studio.local", "abilities": ["encode_queue"],
            "schedule": "nights", "libraries": [String](), "at_once": 2, "wake_address": "00:11:22:33:44:55",
            "priority": 40, "media_access": "stream", "mediaforce_folder": "/Users/me/mediaforce",
            "working_folder": "", "scratch_folder": "/var/tmp/mf",
            "library_folders": [["library": "movies_4k", "folder": "/Volumes/remote/movies"]],
            "start_command": "", "stop_command": "", "start_wait_seconds": 300,
        ] as NSDictionary)
        XCTAssertEqual(sentComputers[1]["id"] as? String, "")
        XCTAssertEqual(sentComputers[1]["schedule"] as? String, newKey)
        let sentSchedules = try XCTUnwrap(body["schedules"] as? [NSDictionary])
        XCTAssertEqual(sentSchedules[0], [
            "key": "nights", "name": "Nights", "days": ["mon", "tue"], "all_day_days": ["sun"],
            "start_hour": 22, "end_hour": 6,
        ] as NSDictionary)
        XCTAssertEqual(sentSchedules[1]["key"] as? String, newKey)
        XCTAssertEqual(sentSchedules[1]["finish_current_file"] as? Bool, true)
        XCTAssertEqual(body["revision"] as? String, "c1")
    }

    func testSeasonsAndSecondHoursGoBackAsTheServerSentThem() throws {
        let facts = Self.computerFacts.replacingOccurrences(
            of: #""start_hour": 22, "end_hour": 6}"#,
            with: #""start_hour": 20, "end_hour": 6, "second_hours": [9, 17], "seasons": [{"name": "Summer", "from": "05-01", "to": "09-30", "days": ["mon"], "all_day_days": ["sun"], "start_hour": 18, "end_hour": 15, "second_hours": null}]}"#
        )
        let saved = try JSONDecoder.mediaforce.decode(ComputerSettingsFacts.self, from: Data(facts.utf8))
        var draft = ComputerSettingsDraft(saved)
        draft.schedules[0].schedule.seasons?[0].to = MonthDay(month: 2, day: 31).text
        draft.schedules[0].schedule.addSeason()

        let sent = try XCTUnwrap((try json(draft.saveBody)["schedules"] as? [NSDictionary])?.first)
        XCTAssertEqual(sent["second_hours"] as? [Int], [9, 17])
        let seasons = try XCTUnwrap(sent["seasons"] as? [NSDictionary])
        XCTAssertEqual(seasons[0], [
            "name": "Summer", "from": "05-01", "to": "02-29", "days": ["mon"], "all_day_days": ["sun"],
            "start_hour": 18, "end_hour": 15,
        ] as NSDictionary)
        XCTAssertEqual(seasons[1]["second_hours"] as? [Int], [9, 17])
        XCTAssertEqual(seasons[1]["start_hour"] as? Int, 20)
    }

    func testChoosingEveryLibraryMeansAllLibraries() {
        let all = ["movies", "tv", "other"]
        XCTAssertEqual(ComputerSettingsDraft.togglingLibrary("tv", in: [], all: all), ["movies", "other"])
        XCTAssertEqual(ComputerSettingsDraft.togglingLibrary("tv", in: ["movies", "other"], all: all), [])
        XCTAssertEqual(ComputerSettingsDraft.togglingLibrary("movies", in: ["movies"], all: all), ["movies"])
    }

    func testADayRunsInTheWindowOrAllDayNeverBoth() throws {
        let days = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
        let nights = try XCTUnwrap(try computers().schedules.first)

        let allDayMonday = ComputerSettingsDraft.togglingDay("mon", allDay: true, in: nights, order: days)
        XCTAssertEqual(allDayMonday.days, ["tue"])
        XCTAssertEqual(allDayMonday.allDayDays, ["mon", "sun"])

        let windowSunday = ComputerSettingsDraft.togglingDay("sun", allDay: false, in: nights, order: days)
        XCTAssertEqual(windowSunday.days, ["mon", "tue", "sun"])
        XCTAssertEqual(windowSunday.allDayDays, [])
    }

    func testEveryComputerRefusalCodeHasItsOwnWords() {
        let codes = [
            "computer_address_missing", "computer_address_duplicate", "computer_abilities_missing",
            "computer_priority_invalid", "computer_at_once_invalid", "computer_start_wait_invalid",
            "computer_scratch_folder_not_absolute", "computer_library_folders_invalid",
            "computer_library_folder_unknown", "schedule_duplicate", "schedule_days_missing",
            "schedule_hours_invalid", "schedule_unknown", "schedule_season_dates_invalid", "schedule_seasons_overlap",
        ]
        let words = codes.map { Words.computerSaveRefused($0) }
        XCTAssertEqual(Set(words).count, codes.count)
        XCTAssertFalse(words.contains(Words.computerSaveRefused("invalid_settings")))
    }

    static let metadataFacts = """
    {"plex": {"enabled": true, "address": "http://plex.local:32400", "key_set": true},
     "tmdb": {"enabled": false, "key_set": false},
     "revision": "m1"}
    """

    static let metadataConnections = #"{"plex": "connected", "tmdb": "missing"}"#

    func testMetadataSettingsDecodeFromServerShape() throws {
        let decoded = try JSONDecoder.mediaforce.decode(MetadataSettingsFacts.self, from: Data(Self.metadataFacts.utf8))
        XCTAssertEqual(decoded.plex, .init(enabled: true, address: "http://plex.local:32400", keySet: true))
        XCTAssertEqual(decoded.tmdb, .init(enabled: false, keySet: false))
        XCTAssertEqual(decoded.revision, "m1")
    }

    func testKeyStateFollowsWhatTheServerLastFound() throws {
        let connections = try JSONDecoder.mediaforce.decode(MetadataConnections.self, from: Data(Self.metadataConnections.utf8))
        XCTAssertEqual(ServiceKeyState(keySet: true, checking: false, checked: connections.plex), .connected)
        XCTAssertEqual(ServiceKeyState(keySet: false, checking: false, checked: connections.tmdb), .notSet)
        XCTAssertEqual(ServiceKeyState(keySet: true, checking: true, checked: "connected"), .checking)
        XCTAssertEqual(ServiceKeyState(keySet: true, checking: false, checked: "rejected"), .rejected)
        XCTAssertEqual(ServiceKeyState(keySet: true, checking: false, checked: "unreachable"), .unreachable)
        XCTAssertEqual(ServiceKeyState(keySet: true, checking: false, checked: "not_checked"), .saved)
        XCTAssertEqual(ServiceKeyState(keySet: true, checking: false, checked: nil), .saved)
    }

    func testAKeyIsSentOnlyWithItsService() throws {
        let body = try XCTUnwrap(
            JSONSerialization.jsonObject(with: JSONEncoder.mediaforce.encode(ServiceKeySave(service: "tmdb", key: "k1")))
                as? NSDictionary
        )
        XCTAssertEqual(body, ["service": "tmdb", "key": "k1"] as NSDictionary)
    }

    func testEveryKeyRefusalCodeHasItsOwnWords() {
        let codes = ["key_invalid", "key_not_saved"]
        let words = codes.map { Words.serviceKeyRefused($0) }
        XCTAssertEqual(Set(words).count, codes.count)
        XCTAssertFalse(words.contains(Words.serviceKeyRefused("service_unknown")))
    }

    func testMetadataSaveBodySendsOnlyWhatTheTabEdits() throws {
        let decoded = try JSONDecoder.mediaforce.decode(MetadataSettingsFacts.self, from: Data(Self.metadataFacts.utf8))
        var draft = MetadataSettingsDraft(decoded)
        draft.plex.address = " https://plex.example.com "
        draft.tmdb.enabled = true
        draft.sonarrAddress = " http://episodes.example "
        draft.radarrAddress = " https://movies.example "

        let body = try XCTUnwrap(
            JSONSerialization.jsonObject(with: JSONEncoder.mediaforce.encode(draft.saveBody)) as? NSDictionary
        )
        XCTAssertEqual(body, [
            "plex": ["enabled": true, "address": "https://plex.example.com"],
            "tmdb": ["enabled": true],
            "sonarr": ["address": "http://episodes.example"],
            "radarr": ["address": "https://movies.example"],
            "revision": "m1",
        ] as NSDictionary)
    }

    func testEveryMetadataRefusalCodeHasItsOwnWords() {
        let codes = ["plex_address_invalid", "tmdb_address_invalid"]
        let words = codes.map { Words.metadataSaveRefused($0) }
        XCTAssertEqual(Set(words).count, codes.count)
        XCTAssertFalse(words.contains(Words.metadataSaveRefused("invalid_settings")))
    }

    static let compressionFacts = """
    {"aim": "size_first_review", "size_goal_mb": 300.0, "size_goal_minutes": 45.0,
     "largest_percent": 80.0, "tallest_picture": 1080, "grain": 8, "measurement": "vmaf",
     "appearance_target": 85.0, "appearance_minimum": 80.0, "detail_target": 41.0, "detail_minimum": 35.0,
     "sample_method": "ab_av1_fast_sample", "size_goal_mode": "normalized",
     "aims": ["size_first_review", "quality_first_sample"], "measurements": ["auto", "vmaf", "xpsnr"],
     "sample_methods": ["ab_av1_fast_sample"], "revision": "v1"}
    """

    private func compression() throws -> CompressionSettingsFacts {
        try JSONDecoder.mediaforce.decode(CompressionSettingsFacts.self, from: Data(Self.compressionFacts.utf8))
    }

    private let compressionRefusalCodes = [
        "size_goal_invalid", "size_goal_minutes_invalid", "largest_size_invalid", "tallest_picture_invalid", "grain_invalid", "appearance_target_invalid",
        "appearance_minimum_invalid", "detail_target_invalid", "detail_minimum_invalid",
        "appearance_minimum_above_target", "detail_minimum_above_target", "unknown_aim", "unknown_measurement",
        "unknown_sample_method",
    ]

    func testCompressionSettingsDecodeFromServerShape() throws {
        let decoded = try compression()
        XCTAssertEqual(decoded.aim, "size_first_review")
        XCTAssertEqual(decoded.sizeGoalMb, 300)
        XCTAssertEqual(decoded.sizeGoalMinutes, 45)
        XCTAssertEqual(decoded.largestPercent, 80)
        XCTAssertEqual(decoded.tallestPicture, 1080)
        XCTAssertEqual(decoded.grain, 8)
        XCTAssertEqual(decoded.measurement, "vmaf")
        XCTAssertEqual([decoded.appearanceTarget, decoded.appearanceMinimum], [85, 80])
        XCTAssertEqual([decoded.detailTarget, decoded.detailMinimum], [41, 35])
        XCTAssertEqual(decoded.sampleMethod, "ab_av1_fast_sample")
        XCTAssertEqual(decoded.sizeGoalMode, "normalized")
        XCTAssertEqual(decoded.measurements, ["auto", "vmaf", "xpsnr"])
        XCTAssertEqual(decoded.revision, "v1")
    }

    func testCompressionSaveBodyIsTheSectionTheServerReads() throws {
        var draft = CompressionSettingsDraft(try compression())
        draft.saveBody.aim = "quality_first_sample"
        draft.saveBody.sizeGoalMb = 450
        draft.saveBody.tallestPicture = 720
        draft.saveBody.measurement = "auto"

        let body = try XCTUnwrap(
            JSONSerialization.jsonObject(with: JSONEncoder.mediaforce.encode(draft.saveBody)) as? NSDictionary
        )
        XCTAssertEqual(body, [
            "aim": "quality_first_sample", "size_goal_mb": 450, "size_goal_minutes": 45,
            "largest_percent": 80, "tallest_picture": 720, "grain": 8, "measurement": "auto",
            "appearance_target": 85, "appearance_minimum": 80, "detail_target": 41, "detail_minimum": 35,
            "sample_method": "ab_av1_fast_sample", "revision": "v1",
        ] as NSDictionary)
    }

    func testEveryCompressionChoiceHasItsOwnWords() throws {
        let facts = try compression()
        let groups: [([String], (String) -> String)] = [
            (facts.aims, Words.compressionAim),
            (facts.measurements, Words.qualityMeasurement),
            (facts.sampleMethods, Words.sampleMethod),
            ([facts.sizeGoalMode], Words.sizeGoalScaling),
        ]
        for (codes, words) in groups {
            let shown = codes.map(words)
            XCTAssertEqual(Set(shown).count, codes.count)
            XCTAssertFalse(shown.contains(words("not-a-choice")))
        }
    }

    func testEveryCompressionRefusalCodeHasItsOwnWords() {
        let words = compressionRefusalCodes.map { Words.compressionSaveRefused($0) }
        XCTAssertEqual(Set(words).count, compressionRefusalCodes.count)
        XCTAssertFalse(words.contains(Words.compressionSaveRefused("invalid_settings")))
    }

    func testCompressionWordsNeverUseInternalTerms() throws {
        let facts = try compression()
        var shown: [String] = [
            Words.compressionTab, Words.aimSection, Words.aimPicker, Words.sizeSection, Words.sizeGoal,
            Words.megabytes, Words.forARuntimeOf, Words.minutes,
            Words.largestSize, Words.percentOfOriginal, Words.largestSizeHelp, Words.pictureSection,
            Words.tallestPicture, Words.pixelsTall, Words.tallestPictureHelp, Words.grain, Words.grainHelp,
            Words.advancedCompression, Words.measurementPicker, Words.appearanceTarget, Words.appearanceMinimum,
            Words.detailTarget, Words.detailMinimum, Words.scoresHelp, Words.samplePicker,
            Words.tallestPictureSummary(0), Words.tallestPictureSummary(1080),
            Words.sizeGoalScaling(facts.sizeGoalMode), Words.compressionSaveRefused("invalid_settings"),
        ]
        shown += facts.aims.map(Words.compressionAim)
        shown += facts.measurements.map(Words.qualityMeasurement)
        shown += facts.sampleMethods.map(Words.sampleMethod)
        shown += compressionRefusalCodes.map { Words.compressionSaveRefused($0) }
        let internalTerms = ["VMAF", "XPSNR", "CRF", "PSNR", "AV1", "SVT", "LEDGER", "CADENCE", "SHARD", "MANIFEST"]
        for text in shown {
            for term in internalTerms {
                XCTAssertFalse(text.uppercased().contains(term), "\(text) says \(term)")
            }
        }
    }
}

final class ComputerFixTests: XCTestCase {
    /// One computer as the computer facts send it, with its setup fields from `json`.
    static func machine(_ json: String) throws -> ComputersFacts.Machine {
        let setup = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(json.utf8)) as? [String: Any])
        var facts = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(payload.utf8)) as? [String: Any])
        var computers = try XCTUnwrap(facts["computers"] as? [[String: Any]])
        computers = [computers[0].merging(setup) { _, new in new }]
        facts["computers"] = computers
        return try JSONDecoder.mediaforce.decode(ComputersFacts.self, from: JSONSerialization.data(withJSONObject: facts)).computers[0]
    }

    private func host(_ json: String) throws -> HostsFacts.Host {
        try Self.machine(json).host
    }

    static let payload = """
    {"observed_at": "2026-11-13T17:00:00+00:00", "computers": [
      {"key": "mini", "name": "M1 mini", "model": "Mac mini", "this_mac": false, "platform": "macos",
       "last_answered_at": "2026-11-13T14:00:00+00:00", "abilities": ["encode_queue", "sample_calibration"],
       "library_kinds": [], "storage": "connected",
       "window": {"name": "Evenings", "open": false, "closes_at": null, "opens_at": "2026-11-13T23:00:00+00:00",
                  "week": [{"starts_at": "2026-11-13T23:00:00+00:00", "ends_at": "2026-11-14T05:00:00+00:00"}]},
       "done": {"today": {"files": 1, "bytes_saved": 4000000000}, "week": {"files": 6, "bytes_saved": 23000000000},
                               "all": {"files": 170, "bytes_saved": 365000000000}, "since": "2026-04-09T11:08:24+00:00"},
       "hour_takes_seconds": 15300, "tool_message": "Updating and checking media tools.",
       "recent": [{"prefix": "tv/Lucifer/Season 2", "show_prefix": "tv/Lucifer", "show": "Lucifer", "season_folder": "Season 2",
                   "season": 2, "episode": 3, "finished_at": "2026-11-13T13:11:10+00:00", "bytes_saved": 3900000000, "replaced": true}],
       "available": false, "setup_supported": true, "setup_requires_password": false, "trust_reset_supported": false,
       "issues": [], "recovery": {"status": "retrying", "reason": null}},
      {"key": "studio", "name": "M4 Studio", "model": "Mac Studio", "this_mac": true, "platform": "macos",
       "last_answered_at": null, "abilities": ["encode_queue"], "library_kinds": ["tv"], "storage": "connected",
       "window": {"name": "Any time", "open": true, "closes_at": null, "opens_at": null, "week": []},
       "done": {"today": {"files": 0, "bytes_saved": 0}, "week": {"files": 0, "bytes_saved": 0},
                "all": {"files": 0, "bytes_saved": 0}, "since": null},
       "hour_takes_seconds": null, "recent": [],
       "available": true, "setup_supported": true, "setup_requires_password": false, "trust_reset_supported": false,
       "issues": [], "recovery": null}]}
    """

    static let running = """
    {"files":{"studio":[{"id": "job", "prefix": "tv/Lucifer/Season 2", "show_prefix": "tv/Lucifer", "show": "Lucifer",
                    "season_folder": "Season 2", "season": 2, "episode": 4, "stage": "compressing", "progress": 0.4,
                    "finishes_at": "2026-11-13T18:00:00+00:00", "file_count": 1}]}}
    """

    func testAComputerOffersTheFixesTheServerAllows() throws {
        let unusable = try host("""
        {"key": "mini", "available": false, "setup_supported": true, "setup_requires_password": false,
         "trust_reset_supported": false, "issues": [], "recovery": {"status": "action_required", "reason": "x"}}
        """)
        XCTAssertEqual(ComputerFix.offered(unusable), [.checkAgain, .start, .setUp])

        let ready = try host("""
        {"key": "mbp", "available": true, "setup_supported": true, "setup_requires_password": false,
         "trust_reset_supported": false, "issues": [], "recovery": {"status": "ready"}}
        """)
        XCTAssertEqual(ComputerFix.offered(ready), [])

        let changed = try host("""
        {"key": "studio", "available": true, "setup_supported": true, "setup_requires_password": true,
         "trust_reset_supported": true, "issues": [{"code": "x"}], "recovery": null}
        """)
        XCTAssertEqual(ComputerFix.offered(changed), [.setUp, .trustAgain])
    }

    func testAComputerInTroubleLeadsWithItsFixesEvenWhenNotWaitingOnYou() throws {
        func computer(_ state: String, needsYou: Bool) throws -> MainWindowFacts.Computer {
            try JSONDecoder.mediaforce.decode(MainWindowFacts.Computer.self, from: Data("""
            {"key": "mini", "state": "\(state)", "running_count": 0, "needs_you": \(needsYou)}
            """.utf8))
        }
        XCTAssertTrue(ComputerFix.inTrouble(try computer("unreachable", needsYou: false)))
        XCTAssertTrue(ComputerFix.inTrouble(try computer("cooling_down", needsYou: true)))
        XCTAssertFalse(ComputerFix.inTrouble(try computer("outside_schedule", needsYou: false)))
        XCTAssertFalse(ComputerFix.inTrouble(try computer("away", needsYou: false)))
    }

    func testEachStateLeadsWithItsOwnFix() {
        XCTAssertEqual(ComputerFix.primary(for: "password_needed"), .setUp)
        XCTAssertEqual(ComputerFix.primary(for: "identity_changed"), .trustAgain)
        XCTAssertEqual(ComputerFix.primary(for: "remote_login_off"), .checkAgain)
        XCTAssertNil(ComputerFix.primary(for: "ready"))
        XCTAssertEqual(Words.computerAction(.setUp, needsPassword: true), "Set Up")
    }
}

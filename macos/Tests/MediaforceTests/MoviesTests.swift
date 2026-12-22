import Foundation
import XCTest
@testable import Mediaforce

final class MoviesTests: XCTestCase {
    // Every state code the server sends, with the group the web library puts it in.
    private let groups: [(String, LibraryStateGroup)] = [
        ("cannot_start", .needsYou),
        ("needs_file_choice", .needsYou),
        ("needs_attention", .needsYou),
        ("compressing", .inProgress),
        ("ready", .readyToCompress),
        ("view_only", .noActiveWork),
        ("finished", .noActiveWork),
        ("motion_held", .noActiveWork),
        ("no_work", .noActiveWork),
    ]

    private func movies(_ json: String) throws -> [MediaRow] {
        try JSONDecoder.mediaforce.decode(CatalogFacts.self, from: Data(json.utf8)).rows(for: .movies)
    }

    func testMoviesDecodeFromServerShape() throws {
        let decoded = try movies("""
        {"items": [{"prefix": "movies/Heat (1995)", "title": "Heat (1995)", "library": "Movies", "file_count": 2,
                     "bytes": 9000000000, "estimated_saved_bytes": 6000000000, "state": "making_test", "tone": "active", "needs_you": false},
                    {"prefix": "movies/Up (2009)", "title": "Up (2009)", "library": null, "file_count": 1,
                     "bytes": 500, "estimated_saved_bytes": null, "state": "motion_held", "action": "decide_motion", "needs_you": true}]}
        """)
        XCTAssertEqual(decoded.map(\.id), ["movies/Heat (1995)", "movies/Up (2009)"])
        XCTAssertEqual(decoded.map(\.saved), [6_000_000_000, nil])
        XCTAssertEqual(decoded.map(\.state), [.inProgress, .needsYou])
        XCTAssertTrue(decoded[0].name.localizedStandardContains("heat"))
        XCTAssertFalse(decoded[0].name.localizedStandardContains("alien"))
    }

    func testEachStateCodeLandsInTheWebLibrarysGroup() {
        for (code, group) in groups {
            XCTAssertEqual(LibraryStateGroup(state: code, needsYou: nil), group, code)
        }
        // Only VR & 3D has files Mediaforce can't compress yet.
        XCTAssertEqual(Set(groups.map { $0.1 }), Set(LibraryStateGroup.allCases).subtracting([.cannotCompressYet]))
    }

    func testEveryStateCodeHasItsOwnWords() {
        let words = groups.map { Words.movieState($0.0) }
        XCTAssertEqual(Set(words).count, groups.count)
        XCTAssertFalse(groups.filter { $0.0 != "no_work" }.contains { Words.movieState($0.0) == Words.movieState("unknown") })
    }
}

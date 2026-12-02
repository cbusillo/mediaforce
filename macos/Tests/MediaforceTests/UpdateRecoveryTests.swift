import Foundation
import XCTest

final class UpdateRecoveryTests: XCTestCase {
    func testMissingAppReopensWhenPreparedAndWaitsThroughReplacementWithoutRepeatedNotices() throws {
        let resource = try XCTUnwrap(Bundle(for: Self.self).url(forResource: "update_apps", withExtension: "js"))
        let script = try String(contentsOf: resource, encoding: .utf8) + """

        let opens = 0, notices = 0, checks = 0, record;
        function runningApps() { return []; }
        function openForUpdate() { opens++; }
        function showUpdateNotice() { notices++; }
        function waitForNextCheck() {
          if (++checks === 4) $.NSFileManager.defaultManager.removeItemAtPathError(record, null);
        }
        function run(argv) {
          record = argv[1];
          recover(argv[0], record, 'live');
          return JSON.stringify({opens, notices});
        }
        """
        let folder = FileManager.default.temporaryDirectory.appending(path: UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let record = folder.appending(path: "intent.json")
        for phase in ["prepared", "downloading", "rolling-back"] {
            try JSONEncoder().encode(["phase": phase]).write(to: record)
            let process = Process(), output = Pipe(), diagnostics = Pipe()
            process.executableURL = URL(filePath: "/usr/bin/osascript")
            process.arguments = ["-l", "JavaScript", "-e", script, folder.appending(path: "Missing.app").path, record.path]
            process.standardOutput = output
            process.standardError = diagnostics
            try process.run()
            process.waitUntilExit()
            let messages = String(decoding: diagnostics.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
            XCTAssertEqual(process.terminationStatus, 0, messages)
            let counts = try JSONDecoder().decode([String: Int].self, from: output.fileHandleForReading.readDataToEndOfFile())
            let opens = try XCTUnwrap(counts["opens"])
            if phase == "prepared" { XCTAssertGreaterThan(opens, 0) }
            else { XCTAssertEqual(opens, 0, phase) }
            XCTAssertEqual(counts["notices"], 1, phase)
        }
    }
}

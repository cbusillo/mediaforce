import Foundation
import XCTest

final class UpdateRecoveryTests: XCTestCase {
    func testMissingAppReopensWhenPreparedAndWaitsThroughReplacementWithoutRepeatedNotices() throws {
        let resource = try XCTUnwrap(Bundle(for: Self.self).url(forResource: "update_apps", withExtension: "js"))
        let script = try String(contentsOf: resource, encoding: .utf8) + """

        let opens = 0, checks = 0, record;
        function runningApps() { return []; }
        function openForUpdate() { opens++; }
        function waitForNextCheck() {
          if (++checks === 4) $.NSFileManager.defaultManager.removeItemAtPathError(record, null);
        }
        function run(argv) {
          record = argv[1];
          recover(argv[0], record, 'proof');
          return opens;
        }
        """
        let folder = FileManager.default.temporaryDirectory.appending(path: UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let record = folder.appending(path: "intent.json")
        for phase in ["prepared", "downloading", "rolling-back"] {
            try JSONEncoder().encode(["phase": phase]).write(to: record)
            let process = Process(), output = Pipe(), notices = Pipe()
            process.executableURL = URL(filePath: "/usr/bin/osascript")
            process.arguments = ["-l", "JavaScript", "-e", script, folder.appending(path: "Missing.app").path, record.path]
            process.standardOutput = output
            process.standardError = notices
            try process.run()
            process.waitUntilExit()
            let messages = String(decoding: notices.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
            XCTAssertEqual(process.terminationStatus, 0, messages)
            let attempts = String(decoding: output.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
            let opens = try XCTUnwrap(Int(attempts.trimmingCharacters(in: .whitespacesAndNewlines)))
            if phase == "prepared" { XCTAssertGreaterThan(opens, 0) }
            else { XCTAssertEqual(opens, 0, phase) }
            XCTAssertEqual(messages.split(separator: "\n").count, 1, phase)
        }
    }
}

import Darwin
import Foundation

/// Only in-memory data from the running Qt window. No Defaults, disk cache or socket.
struct RepairReport: Decodable {
    enum Phase: String, Decodable {
        case empty, otherTab, queued, working, failed, unverified, changed, validated
    }

    let phase: Phase
    let faces: Int?
    let vertices: Int?
    let resources: Int?
    private let path: String?
    private let device: Int64?
    private let inode: UInt64?
    private let bytes: Int64?
    private let modified: Int64?
    private let changed: Int64?

    static let empty = "Select a file in Fettle's Heal mesh tab."
    static let changedOutput = "The repaired file changed or is unavailable. Check it again in Fettle."
    static let unverified = "Fettle has no complete validation report for this selection."

    private func matchesSavedFile() -> Bool {
        guard let path, path.hasPrefix("/"), !path.utf8.contains(0) else { return false }
        var file = stat()
        guard lstat(path, &file) == 0, file.st_mode & S_IFMT == S_IFREG, file.st_size > 0
        else { return false }
        func matches(_ value: timespec, _ recorded: Int64?) -> Bool {
            guard let recorded else { return false }
            return recorded / 1_000_000_000 == value.tv_sec && recorded % 1_000_000_000 == value.tv_nsec
        }
        return Int64(file.st_dev) == device && file.st_ino == inode && file.st_size == bytes
            && matches(file.st_mtimespec, modified) && matches(file.st_ctimespec, changed)
    }

    var answer: String {
        switch phase {
        case .empty: return Self.empty
        case .otherTab: return "Switch to Heal mesh and select the repair you want to check."
        case .queued: return "The selected mesh is waiting for repair."
        case .working: return "The selected mesh is in the repair queue. There is no result yet."
        case .failed: return "The selected repair failed. Check the details in Fettle."
        case .unverified: return Self.unverified
        case .changed: return Self.changedOutput
        case .validated: break
        }
        guard let faces, let vertices, let resources, faces > 0, vertices > 0, resources > 0 else {
            return Self.unverified
        }
        guard matchesSavedFile() else { return Self.changedOutput }
        let checks = resources > 1 ? "All \(resources) repaired meshes passed" : "The repaired mesh passed"
        return "\(checks) the saved geometry checks. \(vertices) vertices and \(faces) faces. Check the slice before printing."
    }
}

final class SelectedRepair: @unchecked Sendable {
    static let shared = SelectedRepair()
    private let lock = NSLock()
    private var current: RepairReport?
    private var revision: UInt64 = 0

    func replace(_ bytes: Data?) {
        let next = bytes.flatMap { try? JSONDecoder().decode(RepairReport.self, from: $0) }
        lock.withLock {
            current = next
            revision &+= 1
        }
    }

    var answer: String {
        // File metadata may require I/O. Do not block the window or describe
        // a previous selection if the row changes during that check.
        let (snapshot, initial) = lock.withLock { (current, revision) }
        let text = snapshot?.answer ?? RepairReport.empty
        return lock.withLock { initial == revision ? text : "Selection changed. Ask Fettle again." }
    }
}

@_cdecl("FettleSetRepairReport")
public func setRepairReport(_ encoded: UnsafePointer<CChar>?) {
    SelectedRepair.shared.replace(encoded.map { Data(bytes: $0, count: strlen($0)) })
}

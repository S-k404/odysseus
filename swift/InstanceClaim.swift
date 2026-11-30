//
// InstanceClaim.swift
// Reads <data>/.server-instance.json, the claim one Odysseus server keeps while it
// runs (src/instance_lock.py), so the app opens that server instead of starting a
// second one on the same data folder.
//

import Foundation

struct InstanceClaim {
    /// Same limit as STALE_AFTER_SECONDS in src/instance_lock.py.
    static let staleAfter: TimeInterval = 35

    let runtime: String   // "docker" or "native"
    let port: Int
    let stopping: Bool

    var url: String { "http://127.0.0.1:\(port)" }
    var holder: String { runtime == "docker" ? "Docker" : "a native server" }

    static func dataDir(repoDir: String) -> String {
        ProcessInfo.processInfo.environment["ODYSSEUS_DATA_DIR"] ?? repoDir + "/data"
    }

    /// The claim if a live server holds the data folder, else nil (missing,
    /// unreadable, heartbeat too old, or a process of this Mac that has gone).
    static func live(repoDir: String, now: Date = Date()) -> InstanceClaim? {
        let path = dataDir(repoDir: repoDir) + "/.server-instance.json"
        guard let data = FileManager.default.contents(atPath: path),
              let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let heartbeat = (json["heartbeat"] as? NSNumber)?.doubleValue,
              now.timeIntervalSince1970 - heartbeat <= staleAfter
        else { return nil }

        let runtime = json["runtime"] as? String ?? "native"
        // A crashed server on this machine is not worth waiting 35 s for.
        if runtime == "native", let host = json["host"] as? String, host == localHostName(),
           let pid = (json["pid"] as? NSNumber)?.int32Value,
           pid <= 0 || (kill(pid, 0) != 0 && errno == ESRCH) {
            return nil
        }

        let written = (json["port"] as? String).flatMap { Int($0) } ?? (json["port"] as? NSNumber)?.intValue
        let port = written.flatMap { (1...65535).contains($0) ? $0 : nil } ?? (runtime == "docker" ? 7000 : 7860)
        return InstanceClaim(runtime: runtime, port: port, stopping: json["stopping"] as? Bool ?? false)
    }

    private static func localHostName() -> String {
        var buffer = [CChar](repeating: 0, count: 256)
        guard gethostname(&buffer, buffer.count - 1) == 0 else { return "" }
        return String(cString: buffer)
    }
}

/// The port to talk to: the running server's, else the one this app would start on.
func currentServerPort(repoDir: String) -> Int {
    if let claim = InstanceClaim.live(repoDir: repoDir) { return claim.port }
    return Int(ProcessInfo.processInfo.environment["ODYSSEUS_PORT"] ?? "") ?? 7860
}

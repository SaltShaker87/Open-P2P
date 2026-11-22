import AppKit
import Foundation

final class AppDelegate: NSObject, NSApplicationDelegate {
    private var statusItem: NSStatusItem!
    private var statusMenuItem: NSMenuItem!
    private var urlMenuItem: NSMenuItem!
    private var networkToggleItem: NSMenuItem!

    private var serverProcess: Process?
    private var serverExitedEarly = false
    private var attachedToExternal = false
    private var shareOnNetwork = false
    private let port = 8400
    private var projectRoot: URL!

    func applicationDidFinishLaunching(_ notification: Notification) {
        projectRoot = resolveProjectRoot()
        setupMainMenu()
        setupStatusBar()
        startOrAttachServer(openBrowserWhenReady: true)
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        openInBrowser()
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        stopOwnedServer()
    }

    // MARK: - Project discovery

    private func resolveProjectRoot() -> URL {
        if let configured = Bundle.main.object(forInfoDictionaryKey: "AdvisorPrepProjectRoot") as? String,
           !configured.isEmpty
        {
            let url = URL(fileURLWithPath: configured)
            if FileManager.default.fileExists(atPath: url.appendingPathComponent("pyproject.toml").path) {
                return url
            }
        }
        // Fallback: parent folder of the .app bundle
        let parent = Bundle.main.bundleURL.deletingLastPathComponent()
        if FileManager.default.fileExists(atPath: parent.appendingPathComponent("pyproject.toml").path) {
            return parent
        }
        return parent
    }

    private var logFileURL: URL {
        projectRoot.appendingPathComponent("data").appendingPathComponent("server.log")
    }

    private var localURLString: String {
        "http://127.0.0.1:\(port)"
    }

    private var shareableURLString: String {
        if shareOnNetwork, let ip = detectLocalIPAddress() {
            return "http://\(ip):\(port)"
        }
        return localURLString
    }

    // MARK: - Menus

    private func setupMainMenu() {
        let mainMenu = NSMenu()
        let appMenuItem = NSMenuItem()
        mainMenu.addItem(appMenuItem)

        let appMenu = NSMenu(title: "Advisor Prep")
        let openItem = NSMenuItem(title: "Open Advisor Prep in Browser", action: #selector(openInBrowser), keyEquivalent: "o")
        openItem.target = self
        appMenu.addItem(openItem)
        appMenu.addItem(.separator())
        let quitItem = NSMenuItem(title: "Quit Advisor Prep", action: #selector(quitApp), keyEquivalent: "q")
        quitItem.target = self
        appMenu.addItem(quitItem)
        appMenuItem.submenu = appMenu

        NSApp.mainMenu = mainMenu
    }

    private func setupStatusBar() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = statusItem.button {
            if let img = NSImage(systemSymbolName: "waveform.path.ecg", accessibilityDescription: "Advisor Prep") {
                img.isTemplate = true
                button.image = img
            } else {
                button.title = "AP"
            }
            button.toolTip = "Advisor Prep"
        }

        let menu = NSMenu()

        statusMenuItem = NSMenuItem(title: "Starting Advisor Prep…", action: nil, keyEquivalent: "")
        statusMenuItem.isEnabled = false
        menu.addItem(statusMenuItem)

        urlMenuItem = NSMenuItem(title: localURLString, action: nil, keyEquivalent: "")
        urlMenuItem.isEnabled = false
        menu.addItem(urlMenuItem)

        menu.addItem(.separator())

        let openItem = NSMenuItem(title: "Open Advisor Prep", action: #selector(openInBrowser), keyEquivalent: "o")
        openItem.target = self
        menu.addItem(openItem)

        let copyItem = NSMenuItem(title: "Copy App Link", action: #selector(copyLink), keyEquivalent: "c")
        copyItem.target = self
        menu.addItem(copyItem)

        menu.addItem(.separator())

        networkToggleItem = NSMenuItem(
            title: "Allow Other Devices on My Wi-Fi",
            action: #selector(toggleNetworkSharing),
            keyEquivalent: ""
        )
        networkToggleItem.target = self
        networkToggleItem.state = .off
        menu.addItem(networkToggleItem)

        let restartItem = NSMenuItem(title: "Restart Server", action: #selector(restartServer), keyEquivalent: "r")
        restartItem.target = self
        menu.addItem(restartItem)

        let logItem = NSMenuItem(title: "View Server Log", action: #selector(openServerLog), keyEquivalent: "")
        logItem.target = self
        menu.addItem(logItem)

        menu.addItem(.separator())

        let quitItem = NSMenuItem(title: "Quit Advisor Prep", action: #selector(quitApp), keyEquivalent: "q")
        quitItem.target = self
        menu.addItem(quitItem)

        statusItem.menu = menu
    }

    private func updateStatus(_ text: String, link: String? = nil) {
        DispatchQueue.main.async {
            self.statusMenuItem.title = text
            if let link {
                self.urlMenuItem.title = link
            }
            self.networkToggleItem.state = self.shareOnNetwork ? .on : .off
        }
    }

    // MARK: - Server lifecycle

    private func startOrAttachServer(openBrowserWhenReady: Bool) {
        updateStatus("Starting Advisor Prep…", link: shareableURLString)
        checkHealth { [weak self] healthy in
            guard let self else { return }
            if healthy {
                self.attachedToExternal = (self.serverProcess == nil)
                let label = self.attachedToExternal
                    ? "● Running (connected to active server)"
                    : (self.shareOnNetwork ? "● Running on local Wi-Fi" : "● Running on this Mac")
                self.updateStatus(label, link: self.shareableURLString)
                if openBrowserWhenReady {
                    self.openInBrowser()
                }
                return
            }
            self.launchServerProcess(openBrowserWhenReady: openBrowserWhenReady)
        }
    }

    private func isRealDataMode() -> Bool {
        let settingsPath = projectRoot.appendingPathComponent("config/settings.toml")
        guard let text = try? String(contentsOf: settingsPath, encoding: .utf8) else {
            return false
        }
        return text.range(of: #"data_mode\s*=\s*"real""#, options: .regularExpression) != nil
    }

    private func launchServerProcess(openBrowserWhenReady: Bool) {
        stopOwnedServer()
        attachedToExternal = false
        serverExitedEarly = false

        // If an older or stale advisor-prep process is still holding our port, cleanly replace it.
        switch freePortIfAdvisorPrep() {
        case .ready:
            break
        case .blockedByOther(let owner):
            updateStatus("✕ Port \(port) in use")
            showErrorAlert(
                title: "Port \(port) Is Already In Use",
                message: "Another app (\(owner)) is already using port \(port) on this Mac. Close it and try opening Advisor Prep again."
            )
            return
        }

        let fm = FileManager.default
        let dataDir = projectRoot.appendingPathComponent("data")
        try? fm.createDirectory(at: dataDir, withIntermediateDirectories: true)

        let host = shareOnNetwork ? "0.0.0.0" : "127.0.0.1"
        var serveArgs = ["serve", "--host", host, "--port", "\(port)"]
        if !isRealDataMode() {
            serveArgs.append("--dev-user")
        }

        let venvBin = projectRoot.appendingPathComponent(".venv/bin/advisor-prep").path
        let executablePath: String
        let args: [String]
        if fm.isExecutableFile(atPath: venvBin) {
            executablePath = venvBin
            args = serveArgs
        } else if let uvPath = findExecutable(named: "uv") {
            executablePath = uvPath
            args = ["run", "advisor-prep"] + serveArgs
        } else {
            showErrorAlert(
                title: "Advisor Prep Needs Setup",
                message: "Could not find the app's Python environment in \(projectRoot.path). Make sure the project folder has not been moved."
            )
            updateStatus("✕ Setup needed")
            return
        }

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: executablePath)
        proc.arguments = args
        proc.currentDirectoryURL = projectRoot

        var env = ProcessInfo.processInfo.environment
        let extraPaths = [
            "\(NSHomeDirectory())/.local/bin",
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
        ]
        let existingPath = env["PATH"] ?? ""
        env["PATH"] = (extraPaths + [existingPath]).joined(separator: ":")
        proc.environment = env

        fm.createFile(atPath: logFileURL.path, contents: nil)
        if let logHandle = try? FileHandle(forWritingTo: logFileURL) {
            logHandle.seekToEndOfFile()
            let stamp = "\n--- Launch \(ISO8601DateFormatter().string(from: Date())) (\(host):\(port)) ---\n"
            if let data = stamp.data(using: .utf8) {
                logHandle.write(data)
            }
            proc.standardOutput = logHandle
            proc.standardError = logHandle
        }

        proc.terminationHandler = { [weak self] terminated in
            guard let self else { return }
            DispatchQueue.main.async {
                if self.serverProcess === terminated {
                    self.serverProcess = nil
                    self.serverExitedEarly = true
                    self.updateStatus("● Server stopped")
                }
            }
        }

        do {
            try proc.run()
            serverProcess = proc
        } catch {
            showErrorAlert(
                title: "Could Not Start Advisor Prep",
                message: "Failed to launch the local server: \(error.localizedDescription)"
            )
            updateStatus("✕ Failed to start")
            return
        }

        waitForServerReady(attemptsLeft: 100, openBrowserWhenReady: openBrowserWhenReady)
    }

    private func waitForServerReady(attemptsLeft: Int, openBrowserWhenReady: Bool) {
        if serverExitedEarly || (serverProcess != nil && serverProcess?.isRunning == false) {
            updateStatus("✕ Server exited early")
            showErrorAlert(
                title: "Advisor Prep Could Not Start",
                message: "The local server stopped before it finished starting. Click View Log to see what happened."
            )
            return
        }

        checkHealth { [weak self] healthy in
            guard let self else { return }
            if healthy {
                let label = self.shareOnNetwork ? "● Running on local Wi-Fi" : "● Running on this Mac"
                self.updateStatus(label, link: self.shareableURLString)
                if openBrowserWhenReady {
                    self.openInBrowser()
                }
                return
            }
            if attemptsLeft <= 0 {
                self.updateStatus("✕ Timed out starting")
                self.showErrorAlert(
                    title: "Advisor Prep Took Too Long to Start",
                    message: "The app server did not respond in time on port \(self.port). Click View Log to check for details."
                )
                return
            }
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) {
                self.waitForServerReady(attemptsLeft: attemptsLeft - 1, openBrowserWhenReady: openBrowserWhenReady)
            }
        }
    }

    private func checkHealth(completion: @escaping (Bool) -> Void) {
        guard let url = URL(string: "\(localURLString)/api/health") else {
            completion(false)
            return
        }
        var req = URLRequest(url: url)
        req.timeoutInterval = 1.0
        URLSession.shared.dataTask(with: req) { _, resp, _ in
            let ok = (resp as? HTTPURLResponse)?.statusCode == 200
            DispatchQueue.main.async {
                completion(ok)
            }
        }.resume()
    }

    private func stopOwnedServer() {
        guard let proc = serverProcess else { return }
        serverProcess = nil
        if proc.isRunning {
            proc.terminate()
            let deadline = Date().addingTimeInterval(2.5)
            while proc.isRunning && Date() < deadline {
                Thread.sleep(forTimeInterval: 0.05)
            }
            if proc.isRunning {
                kill(proc.processIdentifier, SIGKILL)
            }
        }
    }

    // MARK: - Actions

    @objc private func openInBrowser() {
        if let url = URL(string: localURLString) {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func copyLink() {
        let pb = NSPasteboard.general
        pb.clearContents()
        pb.setString(shareableURLString, forType: .string)
    }

    @objc private func toggleNetworkSharing() {
        shareOnNetwork.toggle()
        networkToggleItem.state = shareOnNetwork ? .on : .off
        launchServerProcess(openBrowserWhenReady: false)
    }

    @objc private func restartServer() {
        launchServerProcess(openBrowserWhenReady: true)
    }

    @objc private func openServerLog() {
        if !FileManager.default.fileExists(atPath: logFileURL.path) {
            FileManager.default.createFile(atPath: logFileURL.path, contents: nil)
        }
        NSWorkspace.shared.open(logFileURL)
    }

    @objc private func quitApp() {
        stopOwnedServer()
        NSApp.terminate(nil)
    }

    // MARK: - Helpers

    private enum PortCheckResult {
        case ready
        case blockedByOther(String)
    }

    private func runQuickCommand(_ path: String, args: [String]) -> String {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: path)
        p.arguments = args
        let pipe = Pipe()
        p.standardOutput = pipe
        p.standardError = FileHandle.nullDevice
        do {
            try p.run()
            p.waitUntilExit()
        } catch {
            return ""
        }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        return String(data: data, encoding: .utf8) ?? ""
    }

    private func listeningPIDsOnPort() -> [pid_t] {
        let out = runQuickCommand("/usr/sbin/lsof", args: ["-t", "-nP", "-iTCP:\(port)", "-sTCP:LISTEN"])
        return out
            .split(whereSeparator: \.isNewline)
            .compactMap { pid_t($0.trimmingCharacters(in: .whitespaces)) }
    }

    private func freePortIfAdvisorPrep() -> PortCheckResult {
        let pids = listeningPIDsOnPort()
        if pids.isEmpty {
            return .ready
        }
        var stoppedAny = false
        for pid in pids {
            let cmd = runQuickCommand("/bin/ps", args: ["-p", "\(pid)", "-o", "command="])
                .trimmingCharacters(in: .whitespacesAndNewlines)
            if cmd.contains("advisor-prep") || cmd.contains("advisor_prep") {
                kill(pid, SIGTERM)
                stoppedAny = true
            } else {
                let name = cmd.isEmpty ? "PID \(pid)" : cmd
                return .blockedByOther(name)
            }
        }
        if stoppedAny {
            let deadline = Date().addingTimeInterval(3.0)
            while !listeningPIDsOnPort().isEmpty && Date() < deadline {
                Thread.sleep(forTimeInterval: 0.1)
            }
            for remaining in listeningPIDsOnPort() {
                kill(remaining, SIGKILL)
            }
            Thread.sleep(forTimeInterval: 0.15)
        }
        return .ready
    }

    private func findExecutable(named name: String) -> String? {
        let candidates = [
            "\(NSHomeDirectory())/.local/bin/\(name)",
            "/opt/homebrew/bin/\(name)",
            "/usr/local/bin/\(name)",
            "/usr/bin/\(name)",
        ]
        return candidates.first { FileManager.default.isExecutableFile(atPath: $0) }
    }

    private func detectLocalIPAddress() -> String? {
        var address: String?
        var ifaddr: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&ifaddr) == 0, let firstAddr = ifaddr else { return nil }
        defer { freeifaddrs(ifaddr) }

        for ptr in sequence(first: firstAddr, next: { $0.pointee.ifa_next }) {
            let iface = ptr.pointee
            let addrFamily = iface.ifa_addr.pointee.sa_family
            if addrFamily == UInt8(AF_INET) {
                let name = String(cString: iface.ifa_name)
                if name == "en0" || name == "en1" {
                    var hostname = [CChar](repeating: 0, count: Int(NI_MAXHOST))
                    getnameinfo(
                        iface.ifa_addr,
                        socklen_t(iface.ifa_addr.pointee.sa_len),
                        &hostname,
                        socklen_t(hostname.count),
                        nil,
                        0,
                        NI_NUMERICHOST
                    )
                    let ip = String(cString: hostname)
                    if !ip.isEmpty && !ip.hasPrefix("127.") {
                        address = ip
                        if name == "en0" { break }
                    }
                }
            }
        }
        return address
    }

    private func showErrorAlert(title: String, message: String) {
        DispatchQueue.main.async {
            NSApp.activate(ignoringOtherApps: true)
            let alert = NSAlert()
            alert.alertStyle = .warning
            alert.messageText = title
            alert.informativeText = message
            alert.addButton(withTitle: "View Log")
            alert.addButton(withTitle: "Close")
            if alert.runModal() == .alertFirstButtonReturn {
                self.openServerLog()
            }
        }
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = AppDelegate()
app.delegate = delegate
app.run()

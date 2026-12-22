// WarpDrive menu bar app: see DESIGN.md "WarpDrive app". Watches the lid (what lidwatch did) and
// shows warpdrive's sessions in a menu. All state lives in the warpdrive CLI; this file only runs it.
import AppKit
import CoreGraphics
import IOKit
import IOKit.hid
import IOKit.pwr_mgt

var warpdrive = "warpdrive"   // resolved through PATH by /usr/bin/env
var dryRun = false
var printOnly = false
var dumpMenu = false
var jsonFile: String?
var nowArg: String?
/// The CLI reads this afresh on every run, so an edit applies from the next move.
let configPath = NSString(string: "~/.config/warpdrive/config.json").expandingTildeInPath
/// The file our stdout goes to: install.sh's agent uses ~/Library/Logs/warpdrive.log, brew services its own var/log.
let logPath: String = {
    var buf = [CChar](repeating: 0, count: Int(MAXPATHLEN))
    if fcntl(STDOUT_FILENO, F_GETPATH, &buf) != -1 {
        let p = String(cString: buf)
        if p.hasPrefix("/") && !p.hasPrefix("/dev/") { return p }
    }
    return NSString(string: "~/Library/Logs/warpdrive.log").expandingTildeInPath
}()

func fail(_ s: String) -> Never { FileHandle.standardError.write(Data((s + "\n").utf8)); exit(2) }
var args = Array(CommandLine.arguments.dropFirst())
while !args.isEmpty {
    let a = args.removeFirst()
    func value() -> String { if args.isEmpty { fail("\(a) needs a value") }; return args.removeFirst() }
    switch a {
    case "--print": printOnly = true
    case "--dry-run": dryRun = true
    case "--dump-menu": dumpMenu = true
    case "--json-file": jsonFile = value()
    case "--now": nowArg = value()
    case "--warpdrive": warpdrive = value()
    default: fail("usage: WarpDrive [--print] [--dry-run] [--warpdrive PATH] [--dump-menu [--json-file PATH] [--now TIME]]")
    }
}

let stamp = ISO8601DateFormatter()
func log(_ s: String) { print("\(stamp.string(from: Date())) \(s)"); fflush(stdout) }

// ---- Running warpdrive

/// Runs warpdrive (or any program) and waits. Call from a background queue.
func runProgram(_ argv: [String]) -> (status: Int32, out: String, err: String) {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/usr/bin/env")
    p.arguments = argv
    let o = Pipe(), e = Pipe()
    p.standardOutput = o; p.standardError = e
    do { try p.run() } catch { return (127, "", "cannot run \(argv[0]): \(error.localizedDescription)") }
    var errData = Data()
    let g = DispatchGroup(); g.enter()
    DispatchQueue.global().async { errData = e.fileHandleForReading.readDataToEndOfFile(); g.leave() }
    let outData = o.fileHandleForReading.readDataToEndOfFile()
    p.waitUntilExit(); g.wait()
    return (p.terminationStatus, String(decoding: outData, as: UTF8.self), String(decoding: errData, as: UTF8.self))
}
func lastLines(_ s: String, _ n: Int = 1) -> String {
    s.split(separator: "\n").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }.suffix(n).joined(separator: "\n")
}

// ---- Data from `warpdrive list --json` and `warpdrive history --json` (shapes: DESIGN.md)

let harnessNames = ["herdr": "Herdr", "cmux": "cmux", "rex": "Rex"]
struct Away { var harness = "Herdr", id = "", space = "", tab = "", local = "", remote = "", status = "", machine = ""; var handed: Date?; var notCopied: [String] = [] }   // remote: its terminal; machine: the remote's name
struct Term { var id = "", tab = "", status = "" }
struct Space { var name = ""; var terminals: [Term] = [] }
struct Event { var at: Date?; var event = "", space = "", tab = "" }
/// `warpdrive update --check --json`: {"current", "latest", "update_available", "how": "self"|"brew"|"git"}
struct Update { var current = "", latest = "", available = false, how = "self" }
func parseUpdate(_ u: Any?) -> Update? {
    guard let u = u as? [String: Any], let latest = u["latest"] as? String else { return nil }
    return Update(current: u["current"] as? String ?? "", latest: latest, available: u["update_available"] as? Bool ?? false, how: u["how"] as? String ?? "self")
}
struct Snapshot {
    var update: Update?    // from the last update check (the app keeps it between refreshes; --dump-menu reads it from the fixture)
    var harness = "Herdr"  // the terminal app the config names
    var remotes = ["remote"], lidTrigger = true   // in priority order
    var away: [Away] = [], spaces: [Space] = [], history: [Event] = []
    var error: String?     // list failed: nothing to show
    var hcError: String?   // only hc failed: away rows come from state files, "here" is empty
    var progress: [String] = []   // what a running go or back is doing (the app keeps it between refreshes)
    var busy: String?      // --dump-menu only: the fixture's running action
}

// warpdrive writes times as 2026-11-30T13:02:00+0000
let wdTime: DateFormatter = { let f = DateFormatter(); f.locale = Locale(identifier: "en_US_POSIX"); f.dateFormat = "yyyy-MM-dd'T'HH:mm:ssZ"; return f }()

func parse(list: Any?, history: Any?, update: Any? = nil) -> Snapshot {
    var s = Snapshot()
    func str(_ d: [String: Any], _ k: String) -> String { d[k] as? String ?? "" }   // JSON null counts as empty
    func app(_ d: [String: Any]) -> String { harnessNames[str(d, "harness")] ?? "Herdr" }   // an older warpdrive names none
    if let l = list as? [String: Any] {
        // "remotes" since 0.4.0; an older warpdrive gives only "remote"
        if let rs = l["remotes"] as? [[String: Any]], !rs.isEmpty { s.remotes = rs.map { str($0, "name") } }
        else if let r = l["remote"] as? [String: Any] { s.remotes = [str(r, "name")] }
        s.lidTrigger = !((l["lid"] as? [String: Any])?["paused"] as? Bool ?? false)
        s.hcError = l["hc_error"] as? String
        s.harness = app(l)
        for a in l["away"] as? [[String: Any]] ?? [] {
            s.away.append(Away(harness: app(a), id: str(a, "id"), space: str(a, "space"), tab: str(a, "tab"), local: str(a, "local_terminal"), remote: str(a, "remote_terminal"),
                               status: str(a, "remote_status"), machine: str(a, "remote"),
                               handed: wdTime.date(from: str(a, "handed_at")), notCopied: a["not_copied"] as? [String] ?? []))
        }
        for i in s.away.indices where s.away[i].machine.isEmpty { s.away[i].machine = s.remotes[0] }
        for t in l["here"] as? [[String: Any]] ?? [] {   // flat list; group by space, keeping the order
            let name = str(t, "space")
            let term = Term(id: str(t, "terminal"), tab: str(t, "tab"), status: str(t, "status"))
            if let i = s.spaces.firstIndex(where: { $0.name == name }) { s.spaces[i].terminals.append(term) }
            else { s.spaces.append(Space(name: name, terminals: [term])) }
        }
    }
    s.update = parseUpdate(update)
    for h in (history as? [Any] ?? []).compactMap({ $0 as? [String: Any] }) {   // one odd line must not hide the rest
        s.history.append(Event(at: wdTime.date(from: str(h, "at")), event: str(h, "event"), space: str(h, "space"), tab: str(h, "tab")))
    }
    return s
}

/// Fetches live data. A failure becomes `error` (shown in the menu), never a crash or an alert: this runs every 15 s.
func fetch() -> Snapshot {
    let l = runProgram([warpdrive, "list", "--json"])
    guard l.status == 0, let ld = try? JSONSerialization.jsonObject(with: Data(l.out.utf8)) else {
        var s = Snapshot(); s.error = lastLines(l.err).isEmpty ? "warpdrive list gave no JSON" : lastLines(l.err); return s
    }
    let h = runProgram([warpdrive, "history", "--json", "--limit", "15"])
    let hd = h.status == 0 ? try? JSONSerialization.jsonObject(with: Data(h.out.utf8)) : nil
    return parse(list: ld, history: hd)
}

func fromFile(_ path: String) -> Snapshot {
    guard let d = FileManager.default.contents(atPath: path), let j = (try? JSONSerialization.jsonObject(with: d)) as? [String: Any]
    else { fail("cannot read JSON from \(path)") }
    var s = parse(list: j["list"], history: j["history"], update: j["update"])
    s.progress = progressLines(j["progress"]); s.busy = j["busy"] as? String
    return s
}

/// go and back write {"pid", "lines"} here while they run and remove it when they end.
let progressPath = NSString(string: "~/.local/state/warpdrive/progress.json").expandingTildeInPath
func progressLines(_ j: Any?) -> [String] { ((j as? [String: Any])?["lines"] as? [Any] ?? []).compactMap { $0 as? String } }
func readProgress() -> [String] {
    guard let d = FileManager.default.contents(atPath: progressPath),
          let j = (try? JSONSerialization.jsonObject(with: d)) as? [String: Any], let pid = (j["pid"] as? NSNumber)?.int32Value,
          kill(pid, 0) == 0 || errno == EPERM   // a move killed outside its control leaves the file behind
    else { return [] }
    return progressLines(j)
}

// ---- Menu model: plain data, so --dump-menu can print what the real menu will show

enum Action {
    case run(label: String, args: [String])
    case show(id: String)
    case doctor, openConfig, openLog, quit
    case checkUpdate, update, updateHelp(how: String)
}
struct Item {
    enum Kind { case item, header, separator }
    var kind = Kind.item
    var title = ""
    var enabled = true
    var checked = false
    var action: Action?
    var children: [Item] = []
    var tag = 0
    var tip: String?   // the full text, shown on hover, when the title is shortened
    static let sep = Item(kind: .separator)
    static func header(_ t: String) -> Item { Item(kind: .header, title: t, enabled: false) }
}

var fixedNow: Date?   // --now sets it so --dump-menu output stays the same from run to run
func minutes(_ since: Date?) -> String {
    guard let since = since else { return "unknown time" }
    let s = Int((fixedNow ?? Date()).timeIntervalSince(since))
    return s < 60 ? "under 1 min" : s < 3600 ? "\(s / 60) min" : "\(s / 3600) h \(s % 3600 / 60) min"
}
func clock(_ t: Date?) -> String {
    guard let t = t else { return "--:--" }
    let f = DateFormatter(); f.dateFormat = "HH:mm"; return f.string(from: t)
}
func day(_ t: Date?) -> String {
    guard let t = t else { return "Unknown day" }
    let cal = Calendar.current, now = fixedNow ?? Date()
    if cal.isDate(t, inSameDayAs: now) { return "Today" }
    if let y = cal.date(byAdding: .day, value: -1, to: now), cal.isDate(t, inSameDayAs: y) { return "Yesterday" }
    let n = NumberFormatter(); n.numberStyle = .ordinal; n.locale = Locale(identifier: "en_GB")
    let f = DateFormatter(); f.locale = Locale(identifier: "en_GB")
    f.dateFormat = cal.component(.year, from: t) == cal.component(.year, from: now) ? "MMM" : "MMM yyyy"
    return "\(n.string(from: NSNumber(value: cal.component(.day, from: t))) ?? "") \(f.string(from: t))"
}
func recentItems(_ history: [Event]) -> [Item] {
    if history.isEmpty { return [Item(title: "Nothing yet", enabled: false)] }
    var out: [Item] = [], last: String?
    for e in history {   // newest first, so each day's lines are already together
        let d = day(e.at)
        if d != last { if last != nil { out.append(.sep) }; out.append(.header(d)); last = d }
        let place = e.space.isEmpty ? [] : [e.tab.isEmpty ? e.space : "\(e.space) / \(e.tab)"]
        // An error can run to hundreds of characters; shorten the event, never the time or the tab.
        let event = e.event.count > 60 ? String(e.event.prefix(59)) + "…" : e.event
        var i = Item(title: ([clock(e.at), event] + place).joined(separator: " "), enabled: false)
        if event != e.event { i.tip = ([clock(e.at), e.event] + place).joined(separator: " ") }
        out.append(i)
    }
    return out
}

func buildMenu(_ s: Snapshot, busy: String?) -> [Item] {
    var m: [Item] = []
    if let e = s.error { m.append(.header("warpdrive: \(e)")) }
    else { m.append(.header("\(s.remotes.joined(separator: ", ")): \(s.away.count) away · lid trigger \(s.lidTrigger ? "on" : "off")")) }
    if let e = s.hcError { m.append(.header("\(s.harness): \(e)")) }
    let up = s.update.flatMap { $0.available ? $0 : nil }
    if let u = up { m.append(.header("Update available: v\(u.latest)")) }
    if let b = busy { m.append(.header("Working: \(b)...")) }
    let idle = busy == nil
    // Last in the header block: the app swaps these in place, just before the first separator.
    for l in s.progress { var i = Item.header(l); i.tag = progressTag; m.append(i) }

    // One section per machine with sessions on it, in priority order, then any no longer in config.
    m.append(.sep)
    var machines: [String] = []
    for x in s.remotes + s.away.map({ $0.machine }) where !machines.contains(x) && s.away.contains(where: { $0.machine == x }) { machines.append(x) }
    if machines.isEmpty { m.append(.header("Away on \(s.remotes.joined(separator: ", "))")); m.append(Item(title: "Nothing away", enabled: false)) }
    for machine in machines {
        m.append(.header("Away on \(machine)"))
        for a in s.away where a.machine == machine {
            // Sessions handed over before space and tab were recorded have neither.
            let name = !a.space.isEmpty ? "\(a.space) / \(a.tab)" : !a.local.isEmpty ? a.local : String(a.id.prefix(8))
            let left = a.notCopied.isEmpty ? "" : " · \(a.notCopied.count) not copied"   // warpdrive status lists them too
            m.append(Item(title: ([name] + (a.status.isEmpty ? [] : [a.status])).joined(separator: "  ") + " · \(minutes(a.handed))" + left, children: [
                Item(title: "Bring back", enabled: idle, action: .run(label: "bring back \(name)", args: ["back", a.id])),
                Item(title: "Show in \(a.harness)", enabled: !a.remote.isEmpty, action: .show(id: a.id))]
                + (a.notCopied.isEmpty ? [] : [.sep, .header("Not copied")] + a.notCopied.map { Item(title: $0, enabled: false) })))
        }
    }
    m.append(Item(title: "Bring all back", enabled: idle && !s.away.isEmpty, action: .run(label: "bring all back", args: ["back", "--all"])))

    m.append(.sep); m.append(.header("On this Mac"))
    for sp in s.spaces {
        var kids: [Item]
        if s.remotes.count == 1 {   // go picks the one remote
            kids = [Item(title: "Move whole space", enabled: idle && !sp.name.isEmpty,
                         action: .run(label: "move \(sp.name)", args: ["go", "--space=\(sp.name)"])), .sep]   // one argv item: a name may start with -
            kids += sp.terminals.map {
                Item(title: "\($0.tab.isEmpty ? $0.id : $0.tab) (\($0.status))", enabled: idle, action: .run(label: "move \(sp.name) / \($0.tab)", args: ["go", $0.id]))
            }
        } else {   // a click picks the machine; the lid is what tries them in order
            kids = s.remotes.map { r in Item(title: "Move whole space to \(r)", enabled: idle && !sp.name.isEmpty,
                                             action: .run(label: "move \(sp.name) to \(r)", args: ["go", "--to=\(r)", "--space=\(sp.name)"])) } + [.sep]
            kids += sp.terminals.map { t in
                Item(title: "\(t.tab.isEmpty ? t.id : t.tab) (\(t.status))", children: s.remotes.map { r in
                    Item(title: "Move to \(r)", enabled: idle, action: .run(label: "move \(sp.name) / \(t.tab) to \(r)", args: ["go", "--to=\(r)", t.id])) })
            }
        }
        m.append(Item(title: sp.name.isEmpty ? "(no space)" : sp.name, children: kids))
    }
    if s.spaces.isEmpty { m.append(Item(title: "No agents in \(s.harness)", enabled: false)) }

    m.append(.sep)
    m.append(Item(title: "Recent", children: recentItems(s.history)))

    m.append(.sep)
    m.append(Item(title: "Lid trigger", enabled: idle && s.error == nil, checked: s.error == nil && s.lidTrigger,
                  action: .run(label: s.lidTrigger ? "pause lid trigger" : "resume lid trigger", args: [s.lidTrigger ? "pause" : "resume"])))
    m.append(Item(title: "Sync config to \(s.remotes.joined(separator: ", "))", enabled: idle, action: .run(label: "sync config", args: ["sync-config"])))
    if let u = up {
        // Homebrew and git checkouts update by their own tools; only a plain install updates itself.
        if u.how == "self" { m.append(Item(title: "Update to v\(u.latest)", enabled: idle, action: .update)) }
        else { m.append(Item(title: u.how == "brew" ? "Update with Homebrew" : "Update with git", action: .updateHelp(how: u.how))) }
    }
    m.append(Item(title: "Check for updates", enabled: idle, action: .checkUpdate))
    m.append(Item(title: "Run doctor", enabled: idle, action: .doctor))
    m.append(Item(title: "Open config", action: .openConfig))
    m.append(Item(title: "Open log", action: .openLog))
    m.append(.sep)
    m.append(Item(title: "Quit WarpDrive", enabled: idle, action: .quit))   // quitting would orphan the running action
    return m
}

let progressTag = 1

func updateCommand(_ how: String) -> String { how == "brew" ? "brew upgrade warpdrive" : "git pull" }

func dump(_ items: [Item], _ depth: Int = 0) {
    let pad = String(repeating: "  ", count: depth)
    for i in items {
        switch i.kind {
        case .separator: print("\(pad)---")
        case .header: print("\(pad)# \(i.title)")
        case .item:
            var line = "\(pad)\(i.checked ? "[x] " : "")\(i.title)\(i.children.isEmpty ? "" : " >")\(i.enabled ? "" : " (disabled)")"
            switch i.action {
            case .run(_, let a): line += "  -> warpdrive \(a.joined(separator: " "))"
            case .doctor: line += "  -> warpdrive doctor"
            case .checkUpdate: line += "  -> warpdrive update --check --json"
            case .update: line += "  -> warpdrive update --yes, then exit 75"
            case .updateHelp(let how): line += "  -> alert: \(updateCommand(how))"
            case .openConfig: line += "  -> open -t \(configPath)"
            case .openLog: line += "  -> open \(logPath)"
            case .show(let id): line += "  -> warpdrive show \(id)"
            case .quit, nil: break
            }
            print(line)
            dump(i.children, depth + 1)
        }
    }
}

// ---- Lid watching (was lidwatch): see DESIGN.md. Needs no AppKit.

var mgr: IOHIDManager!  // must outlive the device: releasing the manager closes it
func openLidSensor() -> IOHIDDevice? {
    mgr = IOHIDManagerCreate(kCFAllocatorDefault, IOOptionBits(kIOHIDOptionsTypeNone))
    IOHIDManagerSetDeviceMatching(mgr, [kIOHIDVendorIDKey: 0x5ac, kIOHIDProductIDKey: 0x8104,
        kIOHIDPrimaryUsagePageKey: 0x20, kIOHIDPrimaryUsageKey: 0x8A] as CFDictionary)
    IOHIDManagerOpen(mgr, IOOptionBits(kIOHIDOptionsTypeNone))
    guard let set = IOHIDManagerCopyDevices(mgr) as? Set<IOHIDDevice>, let dev = set.first else { return nil }
    guard IOHIDDeviceOpen(dev, IOOptionBits(kIOHIDOptionsTypeNone)) == kIOReturnSuccess else { return nil }
    return dev
}
func lidAngle(_ dev: IOHIDDevice) -> Int? {
    var buf = [UInt8](repeating: 0, count: 8); var len = CFIndex(buf.count)
    let rc = IOHIDDeviceGetReport(dev, kIOHIDReportTypeFeature, 1, &buf, &len)
    guard rc == kIOReturnSuccess, len >= 3 else { return nil }
    let deg = Int(UInt16(buf[2]) << 8 | UInt16(buf[1]))   // degrees, little-endian
    // A shut lid can read just under 360 (359 is -1°), which looked like "open" and brought sessions back.
    return deg > 180 ? deg - 360 : deg
}
func externalDisplay() -> Bool {
    var ids = [CGDirectDisplayID](repeating: 0, count: 16); var n: UInt32 = 0
    CGGetActiveDisplayList(16, &ids, &n)
    return ids.prefix(Int(n)).contains { CGDisplayIsBuiltin($0) == 0 }
}

var lidDev: IOHIDDevice?
var busy: String?               // label of the running menu action; one at a time
var holdingSleep = false        // no alerts now: a modal alert would keep sleep waiting until someone clicks OK
var lidChild: Process?          // never two lid commands at once; a newer request replaces a waiting one
var pending: String?
var handedOver = false          // a "closed" handover ran since the last open
var closed = false
var sleepingSince: Date?        // set when the Mac agrees to sleep; a lid command must not start then
var droppedOpen = false
var openRetries = 0             // lid open runs again while the remote is unreachable, up to 15 times
var rootPort: io_connect_t = 0
var notifier: io_object_t = 0
var powerPort: IONotificationPortRef?

// sleeping: the Mac is on its way to sleep, so nothing here keeps running whatever displays are attached.
func startLid(_ action: String, sleeping: Bool = false) {
    var a = ["lid", action]
    if action == "closed" && !sleeping && externalDisplay() { a.append("--external-display") }
    log("run: \(warpdrive) \(a.joined(separator: " "))\(dryRun ? " (dry run)" : "")")
    if dryRun { return }
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/usr/bin/env")
    p.arguments = [warpdrive] + a
    // warpdrive lid open exits 3 when the remote cannot be reached yet (Wi-Fi or Tailscale still coming up).
    p.terminationHandler = { proc in
        DispatchQueue.main.async {
            guard action == "open" else { return }
            if proc.terminationStatus == 3 && openRetries < 15 {
                openRetries += 1
                log("remote not reachable: trying lid open again in 60 s (\(openRetries) of 15)")
                DispatchQueue.main.asyncAfter(deadline: .now() + 60) {
                    if !closed && !goingToSleep() && pending == nil { enqueue("open") }
                }
            } else { openRetries = 0 }
        }
    }
    do { try p.run(); lidChild = p; (NSApp.delegate as? App)?.redraw() } catch { log("cannot run warpdrive: \(error)") }   // redraw: spin and show its progress
}
// Never start a lid command as the Mac goes to sleep: it would hang mid-way until the next wake.
// The 30 s bound covers a sleep that was called off, which sends no "powered on".
func goingToSleep() -> Bool {
    if let s = sleepingSince {
        if Date().timeIntervalSince(s) < 30 { return true }
        sleepingSince = nil
    }
    return false
}
func pump() {
    if let c = lidChild, c.isRunning { return }
    if goingToSleep() { return }
    lidChild = nil
    if let a = pending { pending = nil; startLid(a) }
}
func enqueue(_ action: String) { pending = action; pump() }

func onPower(_ ref: UnsafeMutableRawPointer?, _ svc: io_service_t, _ msg: natural_t, _ arg: UnsafeMutableRawPointer?) {
    let id = Int(bitPattern: arg)
    switch msg {
    case 0xe0000270:   // kIOMessageCanSystemSleep (Swift cannot import the iokit_common_msg macro)
        IOAllowPowerChange(rootPort, id)
    case 0xe0000280:   // kIOMessageSystemWillSleep
        log("will sleep")
        // Hold sleep (up to 28 s; Apple allows about 30) while a handover runs, whether the angle or this
        // fallback started it: sleeping mid-handover leaves agents interrupted and the lock held. A handover
        // mid-task took about 5 s, measured on one Mac to a DGX Spark over Tailscale.
        let deadline = Date().addingTimeInterval(28)   // LID_HOLD in warpdrive must match
        // A menu action holds warpdrive's lock too, so a lid command would only queue behind it.
        func waitChild() {
            while (lidChild?.isRunning ?? false) || busy != nil, Date() < deadline { RunLoop.current.run(until: Date().addingTimeInterval(0.1)) }
        }
        holdingSleep = true
        waitChild()
        if !handedOver || pending == "closed" {
            handedOver = true; closed = true; pending = nil
            startLid("closed", sleeping: true)
            waitChild()
        }
        holdingSleep = false
        if pending == "open" { pending = nil; droppedOpen = true }   // run it after the wake, if still open
        sleepingSince = Date()
        IOAllowPowerChange(rootPort, id)
    case 0xe0000300:   // kIOMessageSystemHasPoweredOn
        log("powered on")
        sleepingSince = nil
        if droppedOpen {   // only if the lid really is open once awake: a dark wake keeps it shut
            droppedOpen = false
            DispatchQueue.main.asyncAfter(deadline: .now() + 2) {
                if !closed, let d = lidDev, let a = lidAngle(d), a > 60 { enqueue("open") }
            }
        }
        if lidDev == nil && handedOver { handedOver = false; closed = false; enqueue("open") }   // no sensor to see the lid open
    default: break
    }
}

func startLidWatch() {
    rootPort = IORegisterForSystemPower(nil, &powerPort, onPower, &notifier)
    CFRunLoopAddSource(CFRunLoopGetCurrent(), IONotificationPortGetRunLoopSource(powerPort).takeUnretainedValue(), .commonModes)
    log("WarpDrive started, warpdrive=\(warpdrive)\(dryRun ? ", dry run" : "")")
    if lidDev == nil { log("no lid sensor: using the sleep fallback only") }
    // Angle state machine, 10 Hz: arm above 60; closed after <45 for 0.4 s; open after >60 for 1 s
    var armed = false
    var below: Date?, above: Date?
    var lastAngle = -1
    // .common: a default-mode timer stops while the menu or an alert is open, and the lid would go unseen.
    let t = Timer(timeInterval: 0.1, repeats: true) { _ in
        pump()
        guard let dev = lidDev, let a = lidAngle(dev) else { return }
        if a != lastAngle && abs(a - lastAngle) >= 5 { log("angle \(a)"); lastAngle = a }
        let now = Date()
        if a > 60 { armed = true }
        if !closed {
            if armed && a < 45 {
                below = below ?? now
                if now.timeIntervalSince(below!) >= 0.4 {
                    // With a display attached the Mac may stay awake, so warpdrive stays put; if it sleeps
                    // after all (on battery, say), the sleep handler must still hand over.
                    closed = true; below = nil; above = nil; handedOver = !externalDisplay()
                    log("lid closed (angle \(a))"); enqueue("closed")
                }
            } else { below = nil }
        } else if a > 60 {
            above = above ?? now
            if now.timeIntervalSince(above!) >= 1 {
                closed = false; above = nil; handedOver = false; openRetries = 0
                log("lid open (angle \(a))"); enqueue("open")
            }
        } else { above = nil }
    }
    RunLoop.main.add(t, forMode: .common)
}

// The menu bar mark: three star streaks, the same mark as the site's logo and favicon.
// Busy lights one streak at a time (frame picks which), so a move in progress reads at a glance.
func markImage(busy: Bool, frame: Int = 0) -> NSImage {
    let img = NSImage(size: NSSize(width: 18, height: 18), flipped: true) { _ in
        let t = NSAffineTransform()   // drawn on the site's 16-unit grid, centred and turned like the SVG
        t.translateX(by: 9, yBy: 9); t.rotate(byDegrees: -28); t.translateX(by: -8, yBy: -8)
        t.concat()
        let streaks: [(tail: CGFloat, head: CGFloat, y: CGFloat, r: CGFloat)] = [(4, 12.5, 4, 1.5), (1, 13.8, 8.5, 1.8), (5.5, 11, 13, 1.4)]
        for (i, s) in streaks.enumerated() {
            NSColor.black.withAlphaComponent(busy && i != frame % 3 ? 0.3 : 1).setFill()
            let p = NSBezierPath()
            p.move(to: NSPoint(x: s.tail, y: s.y))
            p.line(to: NSPoint(x: s.head, y: s.y - s.r))
            p.appendArc(withCenter: NSPoint(x: s.head, y: s.y), radius: s.r, startAngle: -90, endAngle: 90)
            p.close(); p.fill()
        }
        return true
    }
    img.isTemplate = true
    img.accessibilityDescription = busy ? "WarpDrive, working" : "WarpDrive"
    return img
}

// ---- The menu bar item

final class App: NSObject, NSApplicationDelegate, NSMenuDelegate {
    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    let menu = NSMenu()
    var snap = Snapshot()
    var actions: [NSMenuItem: Action] = [:]
    var menuOpen = false, stale = false, fetching = false
    var updateInfo: Update?
    var spin: Timer?, frame = 0      // steps the busy mark while an action, lid command or any move runs
    var napHold: NSObjectProtocol?   // held for the app's life so App Nap does not throttle the menu between clicks
    var progress: [String] = []      // read from progressPath on each step of spin
    // A move this app started (busy/lidChild) or one running elsewhere, such as a Herdr right-click go: readProgress is empty unless its pid is alive.
    var moving: Bool { busy != nil || (lidChild?.isRunning ?? false) || !readProgress().isEmpty }

    func applicationDidFinishLaunching(_ n: Notification) {
        menu.delegate = self
        item.menu = menu
        // A menu-bar accessory app gets App Napped between clicks, which lags the first menu open. Holding a user-
        // initiated activity keeps it responsive; the idle-sleep-allowing variant still lets the Mac sleep on a lid close.
        napHold = ProcessInfo.processInfo.beginActivity(options: .userInitiatedAllowingIdleSystemSleep, reason: "menu bar stays responsive")
        redraw()
        refresh()
        // Check 60 s after launch, then every 24 h.
        RunLoop.main.add(Timer(fire: Date().addingTimeInterval(60), interval: 86400, repeats: true) { _ in self.checkUpdate(manual: false) }, forMode: .common)
        RunLoop.main.add(Timer(timeInterval: 15, repeats: true) { _ in self.refresh() }, forMode: .common)
    }

    func refresh() {
        guard !fetching else { return }
        fetching = true
        DispatchQueue.global().async {
            let s = fetch()
            DispatchQueue.main.async { self.fetching = false; self.snap = s; self.redraw() }
        }
    }

    func redraw() {
        if !moving {
            spin?.invalidate(); spin = nil
            if !progress.isEmpty { progress = []; showProgress() }
        } else if spin == nil {
            let t = Timer(timeInterval: 0.3, repeats: true) { _ in
                self.frame += 1; self.item.button?.image = markImage(busy: true, frame: self.frame)
                if !self.moving { self.redraw(); return }   // a lid command ended
                let p = readProgress()
                if p != self.progress { self.progress = p; self.showProgress() }
            }
            RunLoop.main.add(t, forMode: .common); spin = t
        }
        if let b = item.button {
            b.image = markImage(busy: moving, frame: frame)
            b.title = snap.away.isEmpty ? "" : " \(snap.away.count)"
            b.imagePosition = snap.away.isEmpty ? .imageOnly : .imageLeft
        }
        // Rebuilding an open menu closes the submenu under the pointer: wait until it closes.
        if menuOpen { stale = true; return }
        stale = false
        actions.removeAll()
        menu.removeAllItems()
        var s = snap; s.update = updateInfo; s.progress = progress
        add(buildMenu(s, busy: busy), to: menu)
    }

    // In place, open or not: rebuilding an open menu closes the submenu under the pointer.
    func showProgress() {
        for mi in menu.items where mi.tag == progressTag { menu.removeItem(mi) }
        let at = menu.items.firstIndex(where: { $0.isSeparatorItem }) ?? 0
        for (n, l) in progress.enumerated() {
            let mi = NSMenuItem(title: l, action: nil, keyEquivalent: ""); mi.isEnabled = false; mi.tag = progressTag
            menu.insertItem(mi, at: at + n)
        }
    }

    func add(_ items: [Item], to m: NSMenu) {
        m.autoenablesItems = false  // otherwise AppKit enables every item with a target, ignoring isEnabled
        for i in items {
            if i.kind == .separator { m.addItem(.separator()); continue }
            let mi = NSMenuItem(title: i.title, action: nil, keyEquivalent: "")
            mi.isEnabled = i.enabled && i.kind == .item
            mi.state = i.checked ? .on : .off
            mi.tag = i.tag
            mi.toolTip = i.tip
            if let a = i.action { actions[mi] = a; mi.target = self; mi.action = #selector(fire(_:)) }
            if !i.children.isEmpty { let sub = NSMenu(); add(i.children, to: sub); mi.submenu = sub; mi.isEnabled = true }
            m.addItem(mi)
        }
    }

    func menuWillOpen(_ menu: NSMenu) { menuOpen = true }   // the 15 s timer keeps the snapshot fresh; no per-open subprocess spawn
    // Rebuild just before the next opening, not on close: AppKit may still dispatch the chosen item after close.
    func menuNeedsUpdate(_ menu: NSMenu) { if stale { redraw() } }
    func menuDidClose(_ menu: NSMenu) { menuOpen = false }

    @objc func fire(_ sender: NSMenuItem) {
        guard let a = actions[sender] else { return }
        switch a {
        case .run(let label, let args): run(label, args)
        case .doctor: run("doctor", ["doctor", "--no-launch"]) { out, err in self.show("warpdrive doctor", out + err) }   // no launch check from here: busy would hold a lid close
        case .checkUpdate: checkUpdate(manual: true)
        case .update: update()
        case .updateHelp(let how):
            show(how == "brew" ? "Update with Homebrew" : "Update with git", "Run this in Terminal:\n\n\(updateCommand(how))")
        case .openConfig:
            // -t: the default text editor, not whatever app claims .json (often Xcode).
            if FileManager.default.fileExists(atPath: configPath) {
                Process.launchedProcess(launchPath: "/usr/bin/open", arguments: ["-t", configPath])
            } else {
                show("No config yet", "There is no \(configPath). Run this in Terminal to write one, with your remote's ssh name for HOST:\n\nwarpdrive init --remote HOST")
            }
        case .openLog: NSWorkspace.shared.open(URL(fileURLWithPath: logPath))
        case .show(let id):   // not run(): it changes nothing, so it need not wait for a move or hold up a lid close
            log("run: \(warpdrive) show \(id)\(dryRun ? " (dry run)" : "")")
            if dryRun { return }
            DispatchQueue.global().async {
                let r = runProgram([warpdrive, "show", id])
                if r.status != 0 { DispatchQueue.main.async { self.show("Could not show it", lastLines(r.out + "\n" + r.err, 8)) } }
            }
        case .quit: if busy == nil { NSApp.terminate(nil) }
        }
    }

    func checkUpdate(manual: Bool) {
        DispatchQueue.global().async {
            let r = runProgram([warpdrive, "update", "--check", "--json"])
            let u = r.status == 0 ? parseUpdate(try? JSONSerialization.jsonObject(with: Data(r.out.utf8))) : nil
            DispatchQueue.main.async {
                if let u = u { self.updateInfo = u; self.redraw() }
                if !manual { if u == nil { log("update check failed: \(lastLines(r.err))") }; return }
                if let u = u { self.show(u.available ? "Update available" : "WarpDrive is up to date",
                                         u.available ? "v\(u.latest) is out; you have v\(u.current)." : "You have v\(u.current).") }
                else { self.show("Could not check for updates", lastLines(r.out + "\n" + r.err, 8)) }
            }
        }
    }

    func update() {
        guard busy == nil else { return }
        log("run: \(warpdrive) update --yes\(dryRun ? " (dry run)" : "")")
        if dryRun { return }
        busy = "update"; redraw()
        DispatchQueue.global().async {
            // WARPDRIVE_FROM_APP tells update the app restarts itself (exit 75, below). Only here: set for every
            // command, it would reach whatever those start (hc, terminals), and a terminal update there would not restart the app.
            let r = runProgram(["WARPDRIVE_FROM_APP=1", warpdrive, "update", "--yes"])   // runProgram runs /usr/bin/env
            DispatchQueue.main.async {
                // Exit 0 also means "nothing to install" (a stale menu item): restart only after a real update.
                if r.status == 0 && r.out.contains("updated warpdrive") {
                    // This process still runs the old binary. launchd (KeepAlive SuccessfulExit=false) restarts
                    // a job that exits non-zero, and a clean exit 0 would not restart it. 75 (EX_TEMPFAIL) is that non-zero exit, and not a code the app uses otherwise.
                    log("updated: restarting")
                    exit(75)
                }
                busy = nil
                if r.status == 0 { self.updateInfo = nil }
                self.show(r.status == 0 ? "Nothing to update" : "Could not update", lastLines(r.out + "\n" + r.err, 8))
                self.redraw()
            }
        }
    }

    func run(_ label: String, _ args: [String], done: ((String, String) -> Void)? = nil) {
        guard busy == nil else { return }
        log("run: \(warpdrive) \(args.joined(separator: " "))\(dryRun ? " (dry run)" : "")")
        if dryRun { return }
        busy = label; redraw()
        DispatchQueue.global().async {
            let r = runProgram([warpdrive] + args)
            DispatchQueue.main.async {
                busy = nil
                if let done = done { done(r.out, r.err) }
                else if r.status != 0 {
                    // warpdrive gives most reasons on stdout (say, notify); only a raised error goes to stderr.
                    let text = lastLines(r.out + "\n" + r.err, 8)
                    self.show("Could not \(label)", text.isEmpty ? "warpdrive exited with status \(r.status)" : text)
                }
                self.redraw(); self.refresh()
            }
        }
    }

    func show(_ title: String, _ text: String) {
        // Not in the caller's main queue block: the queue stands still while one runs, so a move that ends behind an
        // open alert would never clear busy.
        RunLoop.main.perform { self.alert(title, text) }
    }

    func alert(_ title: String, _ text: String) {
        if holdingSleep { DispatchQueue.main.asyncAfter(deadline: .now() + 1) { self.show(title, text) }; return }
        let alert = NSAlert()
        alert.messageText = title
        let scroll = NSScrollView(frame: NSRect(x: 0, y: 0, width: 520, height: min(260, max(60, text.split(separator: "\n").count * 15 + 10))))
        let tv = NSTextView(frame: scroll.bounds)
        tv.string = text; tv.isEditable = false; tv.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
        scroll.documentView = tv; scroll.hasVerticalScroller = true
        alert.accessoryView = scroll
        NSApp.activate(ignoringOtherApps: true)
        alert.runModal()
    }
}

// ---- Start

if let n = nowArg {
    guard let t = wdTime.date(from: n) else { fail("--now needs a time like 2026-11-30T13:30:00+0000") }
    fixedNow = t
}
if dumpMenu {
    let s = jsonFile.map(fromFile) ?? fetch()
    dump(buildMenu(s, busy: s.busy))
    exit(0)
}

lidDev = openLidSensor()
if printOnly {
    guard let dev = lidDev, let a = lidAngle(dev) else { FileHandle.standardError.write(Data("no lid sensor\n".utf8)); exit(1) }
    print(a); exit(0)
}

let app = NSApplication.shared
let delegate = App()
app.delegate = delegate
app.setActivationPolicy(.accessory)
startLidWatch()
app.run()

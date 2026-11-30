// Lid watcher: see DESIGN.md "lidwatch". Polls the lid angle and runs `warpdrive lid closed|open`.
import Foundation
import CoreGraphics
import IOKit
import IOKit.hid
import IOKit.pwr_mgt

var warpdrive = "warpdrive"   // resolved through PATH by /usr/bin/env
var dryRun = false
var printOnly = false
var args = Array(CommandLine.arguments.dropFirst())
while !args.isEmpty {
    let a = args.removeFirst()
    switch a {
    case "--print": printOnly = true
    case "--dry-run": dryRun = true
    case "--warpdrive":
        guard !args.isEmpty else { FileHandle.standardError.write(Data("--warpdrive needs a path\n".utf8)); exit(2) }
        warpdrive = args.removeFirst()
    default: FileHandle.standardError.write(Data("usage: lidwatch [--print] [--dry-run] [--warpdrive PATH]\n".utf8)); exit(2)
    }
}

let stamp = ISO8601DateFormatter()
func log(_ s: String) { print("\(stamp.string(from: Date())) \(s)"); fflush(stdout) }

// ---- Lid angle: feature report 1 on HID UsagePage 0x20 Usage 0x8A, vendor 0x5ac product 0x8104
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
    return Int(UInt16(buf[2]) << 8 | UInt16(buf[1]))   // degrees, little-endian
}

let dev = openLidSensor()
if printOnly {
    guard let dev = dev, let a = lidAngle(dev) else { FileHandle.standardError.write(Data("no lid sensor\n".utf8)); exit(1) }
    print(a); exit(0)
}

func externalDisplay() -> Bool {
    var ids = [CGDirectDisplayID](repeating: 0, count: 16); var n: UInt32 = 0
    CGGetActiveDisplayList(16, &ids, &n)
    return ids.prefix(Int(n)).contains { CGDisplayIsBuiltin($0) == 0 }
}

// ---- Child process: never two at once; a newer request replaces a waiting one
var child: Process?
var pending: String?
var handedOver = false   // a "closed" handover ran since the last open
var closed = false

func start(_ action: String) {
    var a = ["lid", action]
    if action == "closed" && externalDisplay() { a.append("--external-display") }
    log("run: \(warpdrive) \(a.joined(separator: " "))\(dryRun ? " (dry run)" : "")")
    if dryRun { return }
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/usr/bin/env")
    p.arguments = [warpdrive] + a
    do { try p.run(); child = p } catch { log("cannot run warpdrive: \(error)") }
}
func pump() {
    if let c = child, c.isRunning { return }
    child = nil
    if let a = pending { pending = nil; start(a) }
}
func enqueue(_ action: String) { pending = action; pump() }

// ---- Sleep fallback (also the only trigger on Macs without the sensor)
var rootPort: io_connect_t = 0
func onPower(_ ref: UnsafeMutableRawPointer?, _ svc: io_service_t, _ msg: natural_t, _ arg: UnsafeMutableRawPointer?) {
    let id = Int(bitPattern: arg)
    switch msg {
    case 0xe0000270:   // kIOMessageCanSystemSleep (Swift cannot import the iokit_common_msg macro)
        IOAllowPowerChange(rootPort, id)
    case 0xe0000280:   // kIOMessageSystemWillSleep
        log("will sleep")
        // Hold sleep (up to 28 s; Apple allows about 30) while a handover runs, whether the angle or this
        // fallback started it: sleeping mid-handover leaves agents interrupted and the lock held. Measured
        // handovers take 14 s idle and 22 s mid-task.
        let deadline = Date().addingTimeInterval(28)
        func waitChild() { while let c = child, c.isRunning, Date() < deadline { RunLoop.current.run(until: Date().addingTimeInterval(0.1)) } }
        waitChild()
        if !handedOver || pending == "closed" {
            handedOver = true; closed = true; pending = nil
            start("closed")
            waitChild()
        }
        IOAllowPowerChange(rootPort, id)
    case 0xe0000300:   // kIOMessageSystemHasPoweredOn
        log("powered on")
        if dev == nil && handedOver { handedOver = false; closed = false; enqueue("open") }   // no sensor to see the lid open
    default: break
    }
}
var notifier: io_object_t = 0
var port: IONotificationPortRef?
rootPort = IORegisterForSystemPower(nil, &port, onPower, &notifier)
CFRunLoopAddSource(CFRunLoopGetCurrent(), IONotificationPortGetRunLoopSource(port).takeUnretainedValue(), .commonModes)

log("lidwatch started, warpdrive=\(warpdrive)\(dryRun ? ", dry run" : "")")
if dev == nil { log("no lid sensor: using the sleep fallback only") }

// ---- Angle state machine, 10 Hz: arm above 60; closed after <45 for 0.4 s; open after >60 for 1 s
var armed = false
var below: Date?, above: Date?
var lastAngle = -1
Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { _ in
    pump()
    guard let dev = dev, let a = lidAngle(dev) else { return }
    if a != lastAngle && abs(a - lastAngle) >= 5 { log("angle \(a)"); lastAngle = a }
    let now = Date()
    if a > 60 { armed = true }
    if !closed {
        if armed && a < 45 {
            below = below ?? now
            if now.timeIntervalSince(below!) >= 0.4 {
                closed = true; below = nil; above = nil; handedOver = true
                log("lid closed (angle \(a))"); enqueue("closed")
            }
        } else { below = nil }
    } else if a > 60 {
        above = above ?? now
        if now.timeIntervalSince(above!) >= 1 {
            closed = false; above = nil; handedOver = false
            log("lid open (angle \(a))"); enqueue("open")
        }
    } else { above = nil }
}
RunLoop.main.run()

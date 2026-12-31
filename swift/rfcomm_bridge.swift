import Foundation
import IOBluetooth

// Persistent NDJSON bridge over stdin/stdout for macOS Bluetooth Classic (SPP) OBD-II adapters.
// Commands:
//   {"cmd":"list_paired"}
//   {"cmd":"connect","address":"00-11-22-33-44-55","channel":null}
//   {"cmd":"send","data":"0100","timeout_ms":4000}
//   {"cmd":"disconnect"}

let obdNameTokens = [
    "OBD", "ELM", "VEEPEAK", "V-LINK", "VLINK", "VGATE", "VLINKER", "OBDLINK",
    "BAFX", "KONNWEI", "CARISTA", "BLUEDRIVER", "FIXD", "TONWON", "NEXAS",
    "NEXLINK", "LELINK", "KIWI", "PLX", "CARLY", "SCANTOOL", "ANCIEL", "ICAR",
]

func normalizeAddress(_ addr: String) -> String {
    return addr.uppercased()
        .replacingOccurrences(of: ":", with: "-")
        .trimmingCharacters(in: .whitespacesAndNewlines)
}

func matchesOBDName(_ name: String) -> Bool {
    let upper = name.uppercased()
    return obdNameTokens.contains { upper.contains($0) }
}

func writeJSON(_ obj: [String: Any]) {
    guard let data = try? JSONSerialization.data(withJSONObject: obj, options: []),
          let line = String(data: data, encoding: .utf8) else {
        fputs("{\"ok\":false,\"error\":\"json_encode_failed\"}\n", stdout)
        fflush(stdout)
        return
    }
    fputs(line + "\n", stdout)
    fflush(stdout)
}

final class RFCOMMBridge: NSObject, IOBluetoothRFCOMMChannelDelegate {
    private var device: IOBluetoothDevice?
    private var channel: IOBluetoothRFCOMMChannel?
    private var buffer = Data()
    private var gotPrompt = false
    private var activeChannelID: UInt8?

    func rfcommChannelData(
        _ rfcommChannel: IOBluetoothRFCOMMChannel!,
        data dataPointer: UnsafeMutableRawPointer!,
        length dataLength: Int
    ) {
        buffer.append(Data(bytes: dataPointer, count: dataLength))
        if buffer.contains(UInt8(ascii: ">")) {
            gotPrompt = true
        }
    }

    func rfcommChannelClosed(_ rfcommChannel: IOBluetoothRFCOMMChannel!) {
        channel = nil
        activeChannelID = nil
    }

    func listPaired() -> [[String: Any]] {
        guard let devices = IOBluetoothDevice.pairedDevices() as? [IOBluetoothDevice] else {
            return []
        }
        var results: [[String: Any]] = []
        for dev in devices {
            let name = dev.name ?? ""
            let addr = dev.addressString ?? ""
            results.append([
                "name": name,
                "address": normalizeAddress(addr),
                "connected": dev.isConnected(),
                "is_obd_candidate": matchesOBDName(name),
            ])
        }
        return results
    }

    private func resolveChannelID(for dev: IOBluetoothDevice, preferred: UInt8?) -> UInt8 {
        if let p = preferred {
            return p
        }
        _ = dev.performSDPQuery(nil)
        let deadline = Date().addingTimeInterval(2.5)
        while dev.services == nil && Date() < deadline {
            RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.05))
        }
        if let services = dev.services as? [IOBluetoothSDPServiceRecord] {
            for svc in services {
                var chId: BluetoothRFCOMMChannelID = 0
                if svc.getRFCOMMChannelID(&chId) == kIOReturnSuccess {
                    let svcName = (svc.getServiceName() ?? "").uppercased()
                    if svcName.contains("SPP") || svcName.contains("SERIAL") || svcName.contains("OBD") {
                        return chId
                    }
                }
            }
            for svc in services {
                var chId: BluetoothRFCOMMChannelID = 0
                if svc.getRFCOMMChannelID(&chId) == kIOReturnSuccess {
                    return chId
                }
            }
        }
        return 1
    }

    func connect(address: String?, requestedChannel: UInt8?) -> [String: Any] {
        disconnect()

        let paired = (IOBluetoothDevice.pairedDevices() as? [IOBluetoothDevice]) ?? []
        var target: IOBluetoothDevice?

        if let addr = address, !addr.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            let norm = normalizeAddress(addr)
            target = paired.first { normalizeAddress($0.addressString ?? "") == norm }
            if target == nil {
                target = IOBluetoothDevice(addressString: norm)
            }
        } else {
            target = paired.first { matchesOBDName($0.name ?? "") }
        }

        guard let dev = target else {
            return [
                "ok": false,
                "error": address != nil
                    ? "Bluetooth device not found: \(address!)"
                    : "No paired OBD-II Bluetooth adapter found. Pair the adapter (PIN 1234) in System Settings > Bluetooth."
            ]
        }

        let devAddr = normalizeAddress(dev.addressString ?? "")
        let devName = dev.name ?? "Unknown"

        if !dev.isConnected() {
            let connStatus = dev.openConnection()
            if connStatus != kIOReturnSuccess && !dev.isConnected() {
                return [
                    "ok": false,
                    "error": "Failed to open Bluetooth baseband connection to \(devName) (\(devAddr)): IOReturn \(connStatus)"
                ]
            }
        }

        let chId = resolveChannelID(for: dev, preferred: requestedChannel)
        var openedChannel: IOBluetoothRFCOMMChannel?
        var status = dev.openRFCOMMChannelSync(&openedChannel, withChannelID: chId, delegate: self)

        if (status != kIOReturnSuccess || openedChannel == nil) && requestedChannel == nil && chId != 1 {
            status = dev.openRFCOMMChannelSync(&openedChannel, withChannelID: 1, delegate: self)
        }

        guard status == kIOReturnSuccess, let ch = openedChannel else {
            dev.closeConnection()
            return [
                "ok": false,
                "error": "Failed to open RFCOMM channel \(chId) on \(devName) (\(devAddr)): IOReturn \(status)"
            ]
        }

        device = dev
        channel = ch
        activeChannelID = ch.getID()
        buffer.removeAll()
        gotPrompt = false

        return [
            "ok": true,
            "name": devName,
            "address": devAddr,
            "channel": Int(activeChannelID ?? chId),
        ]
    }

    func send(command: String, timeoutMs: Int) -> [String: Any] {
        guard let ch = channel, ch.isOpen() else {
            channel = nil
            activeChannelID = nil
            return [
                "ok": false,
                "error": "RFCOMM channel is not open",
                "disconnected": true,
            ]
        }

        buffer.removeAll()
        gotPrompt = false

        let payload = command.hasSuffix("\r") ? command : command + "\r"
        let bytes = Array(payload.utf8)
        let writeStatus = bytes.withUnsafeBytes { ptr -> IOReturn in
            guard let base = ptr.baseAddress else { return kIOReturnBadArgument }
            return ch.writeSync(UnsafeMutableRawPointer(mutating: base), length: UInt16(bytes.count))
        }

        if writeStatus != kIOReturnSuccess {
            return [
                "ok": false,
                "error": "RFCOMM writeSync failed: IOReturn \(writeStatus)",
                "disconnected": !ch.isOpen(),
            ]
        }

        let timeoutSec = max(0.1, Double(timeoutMs) / 1000.0)
        let deadline = Date().addingTimeInterval(timeoutSec)
        while !gotPrompt && Date() < deadline {
            if !ch.isOpen() {
                break
            }
            RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.01))
        }

        let raw = String(data: buffer, encoding: .ascii) ?? String(decoding: buffer, as: UTF8.self)
        let lines = raw
            .replacingOccurrences(of: "\r", with: "\n")
            .components(separatedBy: "\n")
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty && $0 != ">" }

        return [
            "ok": true,
            "raw": raw,
            "lines": lines,
            "timed_out": !gotPrompt,
        ]
    }

    func disconnect() {
        if let ch = channel {
            if ch.isOpen() {
                _ = ch.close()
            }
            channel = nil
        }
        if let dev = device {
            if dev.isConnected() {
                _ = dev.closeConnection()
            }
            device = nil
        }
        activeChannelID = nil
        buffer.removeAll()
        gotPrompt = false
    }
}

let bridge = RFCOMMBridge()

while let line = readLine(strippingNewline: true) {
    let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
    if trimmed.isEmpty {
        continue
    }
    guard let data = trimmed.data(using: .utf8),
          let req = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
          let cmd = req["cmd"] as? String else {
        writeJSON(["ok": false, "error": "Invalid JSON command"])
        continue
    }

    switch cmd {
    case "list_paired":
        writeJSON(["ok": true, "devices": bridge.listPaired()])
    case "connect":
        let addr = req["address"] as? String
        var ch: UInt8? = nil
        if let chNum = req["channel"] as? Int, chNum >= 1 && chNum <= 30 {
            ch = UInt8(chNum)
        }
        writeJSON(bridge.connect(address: addr, requestedChannel: ch))
    case "send":
        guard let payload = req["data"] as? String else {
            writeJSON(["ok": false, "error": "Missing 'data' field"])
            continue
        }
        let timeoutMs = (req["timeout_ms"] as? Int) ?? 3000
        writeJSON(bridge.send(command: payload, timeoutMs: timeoutMs))
    case "disconnect":
        bridge.disconnect()
        writeJSON(["ok": true])
    case "ping":
        writeJSON(["ok": true, "pong": true])
    default:
        writeJSON(["ok": false, "error": "Unknown command: \(cmd)"])
    }
}

bridge.disconnect()

import AppKit
import ScreenCaptureKit
import Vision

struct Line: Codable {
    let text: String
    let x, y, height: Double
}

struct Stop: Error {
    let reason: String
    init(_ reason: String) { self.reason = reason }
}

@main
@MainActor
struct Capture {
    static func check(_ window: SCWindow) throws {
        guard let app = NSWorkspace.shared.frontmostApplication,
              app.bundleIdentifier == "com.tencent.xinWeChat",
              app.processIdentifier == window.owningApplication?.processID,
              let windows = CGWindowListCopyWindowInfo(
                  [.optionOnScreenOnly, .excludeDesktopElements], 0
              ) as? [[String: Any]],
              let front = windows.first(where: {
                  $0["kCGWindowLayer"] as? Int == 0 &&
                  $0["kCGWindowOwnerPID"] as? Int32 == app.processIdentifier &&
                  (($0["kCGWindowBounds"] as? [String: Double])?["Width"] ?? 0) > 300
              }),
              front["kCGWindowNumber"] as? UInt32 == window.windowID,
              let bounds = front["kCGWindowBounds"] as? NSDictionary,
              CGRect(dictionaryRepresentation: bounds) == window.frame,
              front["kCGWindowName"] as? String == window.title
        else { throw Stop("窗口已变化，停止采集") }
    }

    static func scroll(_ window: SCWindow) async throws {
        try check(window)
        let point = NSEvent.mouseLocation
        guard NSWindow.windowNumber(at: point, belowWindowWithWindowNumber: 0) == Int(window.windowID),
              let location = CGEvent(source: nil)?.location,
              window.frame.insetBy(dx: 40, dy: 145).contains(location),
              CGPreflightPostEventAccess(),
              let event = CGEvent(scrollWheelEvent2Source: nil, units: .pixel,
                                  wheelCount: 1, wheel1: -360, wheel2: 0, wheel3: 0)
        else { throw Stop("请检查滚轮权限，并将鼠标停在相册中央") }
        // Wake the view at the existing pointer without moving it into a different app.
        guard let move = CGEvent(mouseEventSource: nil, mouseType: .mouseMoved,
                                 mouseCursorPosition: location, mouseButton: .left) else {
            throw Stop("无法唤醒滚动区域")
        }
        move.post(tap: .cghidEventTap)
        try await Task.sleep(for: .milliseconds(120))
        try check(window)
        guard NSWindow.windowNumber(at: NSEvent.mouseLocation, belowWindowWithWindowNumber: 0)
                  == Int(window.windowID),
              let now = CGEvent(source: nil)?.location,
              abs(now.x - location.x) < 3, abs(now.y - location.y) < 3 else {
            throw Stop("鼠标已移动，未发送滚轮事件")
        }
        event.location = location
        event.post(tap: .cghidEventTap)
    }

    static func recognize(_ image: CGImage) throws -> [Line] {
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.recognitionLanguages = ["zh-Hans", "en-US"]
        try VNImageRequestHandler(cgImage: image).perform([request])
        return (request.results ?? []).compactMap { observation in
            guard let text = observation.topCandidates(1).first?.string else { return nil }
            let box = observation.boundingBox
            return Line(text: text, x: box.minX, y: 1 - box.maxY, height: box.height)
        }
    }

    static func run(_ out: URL, limit: Int) async throws {
        guard CGPreflightScreenCaptureAccess() || CGRequestScreenCaptureAccess()
        else { throw Stop("需要屏幕录制权限") }
        if limit > 1 && !CGPreflightPostEventAccess() && !CGRequestPostEventAccess() {
            throw Stop("需要模拟滚动权限")
        }
        try await Task.sleep(for: .seconds(5))
        let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
        let candidates = content.windows.filter {
            $0.owningApplication?.bundleIdentifier == "com.tencent.xinWeChat" &&
            $0.title == "微信 (窗口)" && $0.frame.width >= 720 && $0.frame.height >= 740
        }
        guard candidates.count == 1, let window = candidates.first else {
            throw Stop("需要唯一的微信独立相册窗口")
        }
        let config = SCStreamConfiguration()
        config.width = Int(window.frame.width) * 2
        config.height = Int(window.frame.height) * 2
        config.showsCursor = false
        config.ignoreShadowsSingleWindow = true
        let filter = SCContentFilter(desktopIndependentWindow: window)
        var previous: [String] = []
        for index in 0..<limit {
            if FileManager.default.fileExists(atPath: out.appendingPathComponent("STOP").path) {
                throw Stop("用户停止")
            }
            try check(window)
            // Retry a stationary frame without sending another wheel event.
            var image: CGImage
            var rows: [Line]
            var current: [String]
            var retries = 0
            while true {
                try check(window)
                image = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: config)
                rows = try recognize(image)
                guard rows.contains(where: {
                    $0.text == "相册" && (0.4...0.6).contains($0.x) && $0.y < 0.15
                }), rows.contains(where: {
                    $0.x < 0.2 && $0.y < 0.2 && $0.text.contains("年")
                }) else { throw Stop("未识别到相册和年份，停止保存") }
                try check(window)
                current = rows.filter { $0.y > 0.17 }.map { "\($0.text)@\(Int($0.y * 100))" }
                if index == 0 || current != previous { break }
                if retries == 2 { throw Stop("连续画面相同，请核对是否到底") }
                retries += 1
                try await Task.sleep(for: .milliseconds(1500))
            }
            previous = current
            let name = out.appendingPathComponent(String(format: "%05d", index))
            guard let png = NSBitmapImageRep(cgImage: image).representation(using: .png, properties: [:])
            else { throw Stop("PNG 编码失败") }
            try png.write(to: name.appendingPathExtension("png"), options: .withoutOverwriting)
            try JSONEncoder().encode(rows).write(to: name.appendingPathExtension("json"), options: .withoutOverwriting)
            if index + 1 < limit {
                guard !FileManager.default.fileExists(atPath: out.appendingPathComponent("STOP").path)
                else { throw Stop("用户停止") }
                try await scroll(window)
                try await Task.sleep(for: .milliseconds(950))
            }
        }
    }

    static func main() async {
        _ = NSApplication.shared
        let args = CommandLine.arguments
        guard args.count == 3, let limit = Int(args[2]), (1...3000).contains(limit) else { return }
        let out = URL(fileURLWithPath: args[1], isDirectory: true)
        let message: String
        do {
            try await run(out, limit: limit)
            message = "已达到设置的屏数"
        } catch let stop as Stop { message = stop.reason }
        catch { message = "采集失败，请检查权限或磁盘空间" }
        try? Data(message.utf8).write(to: out.appendingPathComponent("status.txt"), options: .withoutOverwriting)
    }
}

import Cocoa
import Foundation

struct Preset {
    let label: String
    let key: String
}

let presets: [Preset] = [
    Preset(label: "BotW — Wii U (1.5.0)", key: "botw_wiiu_1.5.0"),
    Preset(label: "BotW — Switch (1.5.0)", key: "botw_switch_1.5.0"),
    Preset(label: "BotW — Switch (1.6.0)", key: "botw_switch_1.6.0"),
    Preset(label: "BotW — Switch (1.9.0)", key: "botw_switch_1.9.0"),
    Preset(label: "TotK — Switch (1.0.0)", key: "totk_switch_1.0.0"),
    Preset(label: "TotK — Switch (1.1.2)", key: "totk_switch_1.1.2"),
    Preset(label: "TotK — Switch (1.2.1)", key: "totk_switch_1.2.1"),
]

final class DropZoneView: NSView {
    var onFileDropped: ((URL) -> Void)?
    private var isDraggingOver = false { didSet { needsDisplay = true } }
    private let titleLabel = NSTextField(labelWithString: "Drop mod file or folder here (.zip, .bnp, romfs/content)")
    private let subLabel = NSTextField(labelWithString: "Or click Choose File / Folder below")

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        registerForDraggedTypes([.fileURL])
        wantsLayer = true

        titleLabel.alignment = .center
        titleLabel.font = NSFont.systemFont(ofSize: 14, weight: .semibold)
        subLabel.alignment = .center
        subLabel.textColor = .secondaryLabelColor
        subLabel.font = NSFont.systemFont(ofSize: 12)

        let stack = NSStackView(views: [titleLabel, subLabel])
        stack.orientation = .vertical
        stack.spacing = 6
        stack.translatesAutoresizingMaskIntoConstraints = false
        addSubview(stack)
        NSLayoutConstraint.activate([
            stack.centerXAnchor.constraint(equalTo: centerXAnchor),
            stack.centerYAnchor.constraint(equalTo: centerYAnchor),
            stack.leadingAnchor.constraint(greaterThanOrEqualTo: leadingAnchor, constant: 16),
            stack.trailingAnchor.constraint(lessThanOrEqualTo: trailingAnchor, constant: -16),
        ])
    }

    required init?(coder: NSCoder) { fatalError("init(coder:) not implemented") }

    func showLoaded(_ url: URL) {
        titleLabel.stringValue = "Loaded: \(url.lastPathComponent)"
        subLabel.stringValue = url.path
    }

    override func draw(_ dirtyRect: NSRect) {
        super.draw(dirtyRect)
        let rect = bounds.insetBy(dx: 3, dy: 3)
        let path = NSBezierPath(roundedRect: rect, xRadius: 10, yRadius: 10)
        (isDraggingOver ? NSColor.systemGreen.withAlphaComponent(0.14) : NSColor.controlBackgroundColor).setFill()
        path.fill()
        (isDraggingOver ? NSColor.systemGreen : NSColor.systemBlue.withAlphaComponent(0.7)).setStroke()
        path.lineWidth = 2
        let pattern: [CGFloat] = [7, 5]
        path.setLineDash(pattern, count: 2, phase: 0)
        path.stroke()
    }

    override func draggingEntered(_ sender: NSDraggingInfo) -> NSDragOperation {
        guard sender.draggingPasteboard.canReadObject(forClasses: [NSURL.self], options: nil) else {
            return []
        }
        isDraggingOver = true
        return .copy
    }

    override func draggingExited(_ sender: NSDraggingInfo?) {
        isDraggingOver = false
    }

    override func performDragOperation(_ sender: NSDraggingInfo) -> Bool {
        isDraggingOver = false
        let pb = sender.draggingPasteboard
        if let urls = pb.readObjects(forClasses: [NSURL.self], options: nil) as? [URL], let first = urls.first {
            onFileDropped?(first)
            return true
        }
        return false
    }
}

final class DraggableOutputView: NSView, NSDraggingSource {
    private var outputURL: URL?
    private var mouseDownPoint: NSPoint?
    private let iconView = NSImageView()
    private let titleLabel = NSTextField(labelWithString: "Converted output will appear here — grab & drag it anywhere")
    private let revealButton = NSButton(title: "Reveal in Finder", target: nil, action: nil)

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        wantsLayer = true
        layer?.cornerRadius = 10
        layer?.borderWidth = 1
        layer?.borderColor = NSColor.separatorColor.cgColor
        layer?.backgroundColor = NSColor.controlBackgroundColor.cgColor

        iconView.translatesAutoresizingMaskIntoConstraints = false
        iconView.imageScaling = .scaleProportionallyUpOrDown
        titleLabel.lineBreakMode = .byTruncatingMiddle
        titleLabel.maximumNumberOfLines = 2
        titleLabel.font = NSFont.systemFont(ofSize: 13)

        revealButton.target = self
        revealButton.action = #selector(revealClicked)
        revealButton.isEnabled = false
        revealButton.bezelStyle = .rounded

        let stack = NSStackView(views: [iconView, titleLabel, revealButton])
        stack.orientation = .horizontal
        stack.spacing = 12
        stack.alignment = .centerY
        stack.translatesAutoresizingMaskIntoConstraints = false
        addSubview(stack)

        NSLayoutConstraint.activate([
            iconView.widthAnchor.constraint(equalToConstant: 40),
            iconView.heightAnchor.constraint(equalToConstant: 40),
            stack.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 12),
            stack.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -12),
            stack.topAnchor.constraint(equalTo: topAnchor, constant: 10),
            stack.bottomAnchor.constraint(equalTo: bottomAnchor, constant: -10),
        ])
    }

    required init?(coder: NSCoder) { fatalError("init(coder:) not implemented") }

    func setOutput(_ url: URL) {
        outputURL = url
        iconView.image = NSWorkspace.shared.icon(forFile: url.path)
        let attrs = try? FileManager.default.attributesOfItem(atPath: url.path)
        let sizeKB = Double((attrs?[.size] as? NSNumber)?.int64Value ?? 0) / 1024.0
        titleLabel.stringValue = "\(url.lastPathComponent)\n\(String(format: "%.1f KB", sizeKB)) — Grab & drag me out to Finder or Desktop!"
        revealButton.isEnabled = true
    }

    @objc private func revealClicked() {
        guard let url = outputURL else { return }
        NSWorkspace.shared.activateFileViewerSelecting([url])
    }

    override func mouseDown(with event: NSEvent) {
        mouseDownPoint = convert(event.locationInWindow, from: nil)
    }

    override func mouseDragged(with event: NSEvent) {
        guard let url = outputURL, let start = mouseDownPoint else { return }
        let cur = convert(event.locationInWindow, from: nil)
        if hypot(cur.x - start.x, cur.y - start.y) < 4 { return }
        mouseDownPoint = nil

        let item = NSDraggingItem(pasteboardWriter: url as NSURL)
        let icon = NSWorkspace.shared.icon(forFile: url.path)
        icon.size = NSSize(width: 48, height: 48)
        item.setDraggingFrame(NSRect(x: cur.x - 24, y: cur.y - 24, width: 48, height: 48), contents: icon)
        beginDraggingSession(with: [item], event: event, source: self)
    }

    func draggingSession(_ session: NSDraggingSession, sourceOperationMaskFor context: NSDraggingContext) -> NSDragOperation {
        return context == .outsideApplication ? [.copy, .move] : [.copy]
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    private let projectDir = URL(fileURLWithPath: "/Users/goldendreamers/Documents/emulation/tools/zelda-mod-converter")
    private var window: NSWindow!
    private let srcPopup = NSPopUpButton()
    private let dstPopup = NSPopUpButton()
    private let dropZone = DropZoneView()
    private let outputView = DraggableOutputView()
    private let convertBtn = NSButton(title: "Convert", target: nil, action: nil)
    private let logView = NSTextView()
    private var currentInput: URL?

    func applicationDidFinishLaunching(_ notification: Notification) {
        window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 660, height: 530),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.center()
        window.title = "Zelda Mod Converter"

        srcPopup.addItem(withTitle: "Auto-detect Source")
        for p in presets { srcPopup.addItem(withTitle: p.label) }
        for p in presets { dstPopup.addItem(withTitle: p.label) }
        dstPopup.selectItem(at: 3) // BotW Switch 1.9.0

        let topRow = NSStackView(views: [
            NSTextField(labelWithString: "From:"), srcPopup,
            NSTextField(labelWithString: "→"),
            NSTextField(labelWithString: "To:"), dstPopup,
        ])
        topRow.orientation = .horizontal
        topRow.spacing = 8

        dropZone.translatesAutoresizingMaskIntoConstraints = false
        dropZone.heightAnchor.constraint(greaterThanOrEqualToConstant: 130).isActive = true
        dropZone.onFileDropped = { [weak self] url in
            self?.handleInput(url)
        }

        let pickFileBtn = NSButton(title: "Choose Mod File…", target: self, action: #selector(pickFile))
        let pickDirBtn = NSButton(title: "Choose Mod Folder…", target: self, action: #selector(pickFolder))
        convertBtn.target = self
        convertBtn.action = #selector(runConvert)
        convertBtn.isEnabled = false
        convertBtn.keyEquivalent = "\r"

        let spacer = NSView()
        let btnRow = NSStackView(views: [pickFileBtn, pickDirBtn, spacer, convertBtn])
        btnRow.orientation = .horizontal
        btnRow.spacing = 8

        outputView.translatesAutoresizingMaskIntoConstraints = false
        outputView.heightAnchor.constraint(greaterThanOrEqualToConstant: 68).isActive = true

        logView.isEditable = false
        logView.font = NSFont.monospacedSystemFont(ofSize: 11.5, weight: .regular)
        let scroll = NSScrollView()
        scroll.documentView = logView
        scroll.hasVerticalScroller = true
        scroll.borderType = .bezelBorder
        scroll.translatesAutoresizingMaskIntoConstraints = false
        scroll.heightAnchor.constraint(greaterThanOrEqualToConstant: 140).isActive = true

        let mainStack = NSStackView(views: [
            topRow,
            dropZone,
            btnRow,
            NSTextField(labelWithString: "Output (grab & drag anywhere):"),
            outputView,
            scroll,
        ])
        mainStack.orientation = .vertical
        mainStack.alignment = .leading
        mainStack.spacing = 10
        mainStack.translatesAutoresizingMaskIntoConstraints = false

        let content = window.contentView!
        content.addSubview(mainStack)
        NSLayoutConstraint.activate([
            mainStack.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 16),
            mainStack.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -16),
            mainStack.topAnchor.constraint(equalTo: content.topAnchor, constant: 16),
            mainStack.bottomAnchor.constraint(equalTo: content.bottomAnchor, constant: -16),
            topRow.widthAnchor.constraint(equalTo: mainStack.widthAnchor),
            dropZone.widthAnchor.constraint(equalTo: mainStack.widthAnchor),
            btnRow.widthAnchor.constraint(equalTo: mainStack.widthAnchor),
            outputView.widthAnchor.constraint(equalTo: mainStack.widthAnchor),
            scroll.widthAnchor.constraint(equalTo: mainStack.widthAnchor),
        ])

        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    @objc private func pickFile() {
        let panel = NSOpenPanel()
        panel.canChooseFiles = true
        panel.canChooseDirectories = false
        if panel.runModal() == .OK, let url = panel.url { handleInput(url) }
    }

    @objc private func pickFolder() {
        let panel = NSOpenPanel()
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        if panel.runModal() == .OK, let url = panel.url { handleInput(url) }
    }

    private func handleInput(_ url: URL) {
        currentInput = url
        dropZone.showLoaded(url)
        convertBtn.isEnabled = true
        runConvert()
    }

    @objc private func runConvert() {
        guard let inputURL = currentInput else { return }
        convertBtn.isEnabled = false
        logView.string = "Converting \(inputURL.lastPathComponent)…"

        let srcIdx = srcPopup.indexOfSelectedItem
        let srcKey = srcIdx == 0 ? "auto" : presets[srcIdx - 1].key
        let dstKey = presets[dstPopup.indexOfSelectedItem].key
        let zmcBin = projectDir.appendingPathComponent(".venv/bin/zmc").path
        let outDir = projectDir.appendingPathComponent("outputs").path
        let cfgPath = projectDir.appendingPathComponent("dumps.toml").path

        DispatchQueue.global(qos: .userInitiated).async {
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: zmcBin)
            proc.arguments = [
                "convert", inputURL.path,
                "--from", srcKey,
                "--to", dstKey,
                "--out-dir", outDir,
                "--config", cfgPath,
                "--json",
            ]
            let outPipe = Pipe()
            let errPipe = Pipe()
            proc.standardOutput = outPipe
            proc.standardError = errPipe

            do {
                try proc.run()
                proc.waitUntilExit()
                let outData = outPipe.fileHandleForReading.readDataToEndOfFile()
                let errStr = String(data: errPipe.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""

                DispatchQueue.main.async {
                    self.convertBtn.isEnabled = true
                    if proc.terminationStatus != 0 {
                        self.logView.string = "Conversion failed:\n\(errStr)"
                        return
                    }
                    guard
                        let obj = try? JSONSerialization.jsonObject(with: outData) as? [String: Any],
                        let zipPath = obj["output_zip_path"] as? String
                    else {
                        self.logView.string = "Unexpected CLI response."
                        return
                    }
                    self.outputView.setOutput(URL(fileURLWithPath: zipPath))
                    var lines = [
                        "Converted \(obj["source_game"] ?? "")/\(obj["source_platform"] ?? "") -> \(obj["target_game"] ?? "")/\(obj["target_platform"] ?? "") (\(obj["target_version"] ?? ""))",
                        "Output: \(zipPath)",
                        "Converted: \(obj["converted_files"] ?? 0) | Copied: \(obj["copied_files"] ?? 0) | 3-way merged: \(obj["merged_3way_files"] ?? 0) | Skipped code: \(obj["skipped_code_files"] ?? 0)",
                    ]
                    if let warnings = obj["warnings"] as? [String], !warnings.isEmpty {
                        lines.append("\nWarnings:")
                        for w in warnings { lines.append("  • \(w)") }
                    }
                    self.logView.string = lines.joined(separator: "\n")
                }
            } catch {
                DispatchQueue.main.async {
                    self.convertBtn.isEnabled = true
                    self.logView.string = "Error launching zmc: \(error.localizedDescription)"
                }
            }
        }
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()

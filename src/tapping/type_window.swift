import AppKit
import CoreGraphics

private let typingTag: Int64 = 0x424F_4E47_0000_0000

private class TypeView: NSTextView {
  var stop: (() -> Void)?
  private(set) var received = 0
  private(set) var deliveryTag = typingTag
  private(set) var receivedSinceWindowChange = 0

  func resetDelivery() {
    deliveryTag += 256
    receivedSinceWindowChange = 0
  }

  override func keyDown(with event: NSEvent) {
    if event.keyCode == 53 {
      stop?()
    } else if let marker = event.cgEvent?.getIntegerValueField(.eventSourceUserData),
      marker & ~255 == deliveryTag, let scalar = UnicodeScalar(Int(marker & 255))
    {
      received += 1
      receivedSinceWindowChange += 1
      append(String(scalar))
    }
  }

  private func append(_ content: String) {
    guard let storage = textStorage else { return }
    storage.append(
      NSAttributedString(
        string: content,
        attributes: [
          .font: NSFont.monospacedSystemFont(ofSize: 13, weight: .regular),
          .foregroundColor: NSColor.textColor,
        ]))
    if storage.length > 30_000 {
      storage.deleteCharacters(in: NSRange(location: 0, length: 5_000))
    }
    scrollRangeToVisible(NSRange(location: storage.length, length: 0))
  }
}

private final class TypeWindow: NSObject, NSApplicationDelegate, NSWindowDelegate {
  private let window = NSWindow(
    contentRect: NSRect(x: 0, y: 0, width: 760, height: 430),
    styleMask: [.titled, .closable, .resizable], backing: .buffered, defer: false
  )
  private let view = TypeView()
  private let path: URL
  private let gameLock: Int32
  private let intervals: ClosedRange<Double>
  private let floor: Int
  private let limit: Int
  private var transcript = TypeTranscript()
  private var bytes: ArraySlice<UInt8>
  private let source = CGEventSource(stateID: .privateState)
  private let parent = getppid()
  private var lastKeyTime: TimeInterval?
  private var activeDuration: TimeInterval = 0
  private var measuredIntervals = 0
  private var waitingForDeliverySince: DispatchTime?
  private var scheduled: DispatchWorkItem?
  private var earliestKey = DispatchTime.now()
  private var sent = 0
  private var sentAtWindowChange = 0
  private var windowChanging = false
  private var activated = false
  private var stopped = false
  private var gamePaused = false

  init(path: URL, gameLock: Int32, preset: String, wpm: Int, floor: Int, limit: Int) {
    self.path = path
    self.gameLock = gameLock
    self.floor = floor
    self.limit = limit
    intervals = TypeTranscript.intervals(wpm: wpm, floor: floor)
    var start = TypeTranscript()
    let balanceLine = start.startingBalanceLine(Self.balance(at: path))
    transcript = start
    bytes =
      Array(
        (TypeTranscript.introduction(preset: preset, wpm: wpm, limit: limit) + balanceLine).utf8)[
        ...]
  }

  static func balance(at path: URL) -> ClickBalance? {
    guard let data = try? Data(contentsOf: path) else { return nil }
    return try? JSONDecoder().decode(ClickBalance.self, from: data)
  }

  func applicationDidFinishLaunching(_ notification: Notification) {
    window.title = "Bongo Cat Simulated Typing"
    window.delegate = self
    window.isReleasedWhenClosed = false
    window.isRestorable = false
    let scroll = NSScrollView(frame: window.contentView!.bounds)
    scroll.hasVerticalScroller = true
    view.frame = scroll.bounds
    view.isVerticallyResizable = true
    view.autoresizingMask = [.width]
    view.textContainer?.widthTracksTextView = true
    view.isEditable = false
    view.textContainerInset = NSSize(width: 12, height: 12)
    view.stop = { [weak self] in self?.finish() }
    scroll.documentView = view
    window.contentView = scroll
    NSWorkspace.shared.notificationCenter.addObserver(
      self, selector: #selector(willSleep), name: NSWorkspace.willSleepNotification, object: nil
    )
    window.center()
    window.makeKeyAndOrderFront(nil)
    window.makeFirstResponder(view)
    NSApp.activate()
    startIfFocused()
    DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in
      guard let self, !self.activated else { return }
      print("Waiting for focus. Click the typing window to begin.")
      fflush(stdout)
    }
  }

  func applicationDidBecomeActive(_ notification: Notification) { startIfFocused() }

  func windowDidBecomeKey(_ notification: Notification) { startIfFocused() }

  private func startIfFocused() {
    guard scheduled == nil, NSApp.isActive, window.isKeyWindow, window.firstResponder === view,
      !stopped
    else { return }
    activated = true
    scheduleKey(at: max(.now(), earliestKey))
  }

  func windowDidResignKey(_ notification: Notification) { pauseTyping() }

  func applicationDidResignActive(_ notification: Notification) { pauseTyping() }

  func windowWillMove(_ notification: Notification) { noteWindowChange() }

  func windowDidMove(_ notification: Notification) { startIfFocused() }

  func windowWillStartLiveResize(_ notification: Notification) { noteWindowChange() }

  func windowDidEndLiveResize(_ notification: Notification) { startIfFocused() }

  private func noteWindowChange() {
    windowChanging = true
    lastKeyTime = nil
    waitingForDeliverySince = nil
  }

  private func pauseTyping() {
    scheduled?.cancel()
    scheduled = nil
    lastKeyTime = nil
    waitingForDeliverySince = nil
  }

  func windowWillClose(_ notification: Notification) { finish() }

  @objc private func willSleep() { finish() }

  private func scheduleKey(at time: DispatchTime) {
    let work = DispatchWorkItem { [weak self] in self?.typeNext() }
    scheduled = work
    DispatchQueue.main.asyncAfter(deadline: time, execute: work)
  }

  private func typeNext() {
    guard !stopped else { return }
    guard getppid() == parent else {
      finish()
      return
    }
    guard NSApp.isActive, window.isKeyWindow, window.firstResponder === view else {
      pauseTyping()
      return
    }
    guard NSWorkspace.shared.frontmostApplication?.processIdentifier == getpid() else {
      scheduleKey(at: .now() + 0.05)
      return
    }
    if window.inLiveResize || NSEvent.pressedMouseButtons & 1 != 0 {
      noteWindowChange()
      scheduleKey(at: .now() + 0.05)
      return
    }
    if windowChanging {
      // AppKit may drop pending key events while tracking a drag. Retire that delivery window.
      view.resetDelivery()
      sentAtWindowChange = sent
      windowChanging = false
    }
    if flock(gameLock, LOCK_SH | LOCK_NB) != 0 {
      guard errno == EWOULDBLOCK || errno == EINTR else {
        finish("Could not check game access lock.")
        return
      }
      if !gamePaused {
        gamePaused = true
        window.title = "Bongo Cat Simulated Typing (Paused for game)"
      }
      lastKeyTime = nil
      waitingForDeliverySince = nil
      scheduleKey(at: .now() + 0.025)
      return
    }
    defer { flock(gameLock, LOCK_UN) }
    if gamePaused {
      gamePaused = false
      window.title = "Bongo Cat Simulated Typing"
    }
    let reachedLimit = limit > 0 && sent >= limit
    let outstanding = sent - sentAtWindowChange - view.receivedSinceWindowChange
    if outstanding > 5 || (reachedLimit && outstanding > 0) {
      let now = DispatchTime.now()
      let began = waitingForDeliverySince ?? now
      waitingForDeliverySince = began
      if now >= began + 1 {
        finish("Keyboard delivery timed out (\(sent) sent, \(view.received) received).")
        return
      }
      scheduleKey(at: now + 0.025)
      return
    }
    waitingForDeliverySince = nil
    if reachedLimit {
      let finalMilestones = transcript.milestones(
        typed: view.received, balance: Self.balance(at: path))
      if !finalMilestones.isEmpty { print(finalMilestones, terminator: "") }
      finish()
      return
    }
    if bytes.isEmpty {
      let balance = Self.balance(at: path)
      bytes = Array(transcript.next(typed: view.received, balance: balance).utf8)[...]
    }
    let byte = bytes.removeFirst()
    // The tagged ASCII payload preserves the log text across keyboard layouts.
    let code: CGKeyCode = byte == 10 ? 36 : byte == 32 ? 49 : 0
    guard let down = CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: true),
      let up = CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: false)
    else {
      finish("Could not create keyboard events.")
      return
    }
    let sentAt = DispatchTime.now()
    let now = Double(sentAt.uptimeNanoseconds) / 1_000_000_000
    if let lastKeyTime {
      activeDuration += now - lastKeyTime
      measuredIntervals += 1
    }
    lastKeyTime = now
    for event in [down, up] {
      event.flags = []
      event.setIntegerValueField(.eventSourceUserData, value: view.deliveryTag | Int64(byte))
      event.post(tap: .cghidEventTap)
    }
    sent += 1
    earliestKey = sentAt + Double.random(in: intervals)
    scheduleKey(at: earliestKey)
  }

  private func finish(_ error: String? = nil) {
    guard !stopped else { return }
    stopped = true
    if let error { fputs("Error: \(error)\n", stderr) }
    print("Stopped. Typed \(view.received) characters.")
    if measuredIntervals >= 5, activeDuration > 0 {
      let actual = Int((12 * Double(measuredIntervals) / activeDuration).rounded())
      let message = actual < floor ? " (below the \(floor) WPM floor)" : ""
      print("Average speed: \(actual) WPM\(message).")
    }
    exit(error == nil ? 0 : 1)
  }
}

@main struct TypingMain {
  static func main() {
    let arguments = CommandLine.arguments
    guard arguments.count == 7, let wpm = Int(arguments[3]),
      (1...TypeTranscript.maxWPM).contains(wpm),
      let floor = Int(arguments[4]), (1...wpm).contains(floor),
      let limit = Int(arguments[5]), limit >= 0
    else { exit(2) }
    let path = URL(fileURLWithPath: arguments[1])
    let gameLock = Darwin.open(arguments[6], O_CREAT | O_RDWR | O_CLOEXEC, 0o600)
    guard gameLock >= 0 else {
      fputs("Error: Could not open game access lock.\n", stderr)
      exit(1)
    }
    guard CGPreflightPostEventAccess() || CGRequestPostEventAccess() else {
      fputs("Error: Allow Accessibility access for the terminal in System Settings.\n", stderr)
      exit(1)
    }
    let app = NSApplication.shared
    app.setActivationPolicy(.regular)
    let delegate = TypeWindow(
      path: path, gameLock: gameLock, preset: arguments[2], wpm: wpm, floor: floor, limit: limit
    )
    app.delegate = delegate
    withExtendedLifetime(delegate) { app.run() }
  }
}

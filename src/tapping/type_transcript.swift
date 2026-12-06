import Foundation

struct ClickBalance: Decodable, Equatable {
  let clicks: Int?
  var source: String? = nil
  var sampledAt: Int64? = nil
  var account: String? = nil
  var cached: Bool? = nil
}

struct TypeTranscript {
  static let maxWPM = 1680
  private var progressLines = 0
  private var announcedClicks: Int?
  private var announcedTyped = 0
  private var sample: ClickBalance?
  private var baselineTyped = 0

  init(startingBalance: Int? = nil) {
    announcedClicks = startingBalance.map { $0 / 1000 }
  }

  static func number(_ value: Int) -> String {
    value.formatted(.number.locale(Locale(identifier: "en_US")))
  }

  static func introduction(preset: String, wpm: Int, limit: Int) -> String {
    let seconds = Int((12_000.0 / Double(wpm)).rounded())
    let duration = "\(seconds / 60)m \(seconds % 60)s"
    let length = limit == 0 ? "no typing limit" : "a \(number(limit))-character limit"
    let speed = preset == "custom" ? "a custom speed" : "\(preset) speed"
    return "Simulated typing will continuously type this script's log here. Press Esc to stop.\n"
      + "Running at \(speed) (\(wpm) WPM), about \(duration) per 1,000 characters, with \(length).\n\n"
  }

  mutating func startingBalanceLine(_ balance: ClickBalance?) -> String {
    let reading = read(typed: 0, balance: balance)
    guard let clicks = reading.clicks else { return "" }
    announcedClicks = clicks / 1000
    let source = reading.detail.map { " (\($0))" } ?? ""
    return "Starting game balance is \(Self.number(clicks)) clicks\(source).\n"
  }

  mutating func next(typed: Int, balance: ClickBalance?) -> String {
    progressLines += 1
    let reminder = progressLines.isMultiple(of: 10) ? " Press Esc to stop." : ""
    let reading = read(typed: typed, balance: balance)
    var label =
      reading.clicks.map { "\(reading.estimated ? "~" : "")\(Self.number($0)) clicks" } ?? "NA"
    if let detail = reading.detail { label += " (\(detail))" }
    return "Typed \(Self.number(typed)) characters. Game balance is \(label).\(reminder)\n"
      + milestones(typed: typed, clicks: reading.clicks, estimated: reading.estimated)
  }

  mutating func milestones(typed: Int, balance: ClickBalance?) -> String {
    let reading = read(typed: typed, balance: balance)
    return milestones(typed: typed, clicks: reading.clicks, estimated: reading.estimated)
  }

  private mutating func read(typed: Int, balance: ClickBalance?) -> (
    clicks: Int?, estimated: Bool, detail: String?
  ) {
    if let balance, balance.clicks != nil, balance != sample {
      if sample != nil && sample?.account != balance.account { announcedClicks = nil }
      sample = balance
      baselineTyped = typed
    }
    guard let saved = sample?.clicks else { return (nil, false, nil) }
    let increment = max(0, typed - baselineTyped)
    let source = sample?.source
    let cached = sample?.cached == true
    let sourceLabel = cached && source == "Game" ? "Game cache" : (source ?? "Game")
    let age =
      sample?.sampledAt.map {
        Int(max(0, Date().timeIntervalSince1970 - Double($0) / 1_000_000_000))
      } ?? 0
    let elapsed = age >= 60 ? "\(age / 60)m \(age % 60)s" : "\(age)s"
    guard increment > 0 else {
      return (saved, false, cached ? "\(sourceLabel), \(elapsed) ago" : source)
    }
    return (
      saved + increment, true,
      "Last check: \(elapsed) ago / \(sourceLabel): \(Self.number(saved)) clicks"
    )
  }

  private mutating func milestones(typed: Int, clicks: Int?, estimated: Bool) -> String {
    let typedThreshold = typed / 1000
    let threshold: Int
    let last: Int
    let unit: String
    if let clicks {
      threshold = clicks / 1000
      last = announcedClicks ?? threshold
      announcedClicks = max(last, threshold)
      // Typing performed with a live balance should not be replayed on disconnect.
      announcedTyped = max(announcedTyped, typedThreshold)
      unit = "clicks"
    } else {
      threshold = typedThreshold
      last = announcedTyped
      announcedTyped = max(last, threshold)
      unit = "typed"
    }
    guard last < threshold else { return "" }
    var output = ""
    let border = String(repeating: "#", count: 30)
    for milestone in (last + 1)...threshold {
      let text = "\(estimated ? "~" : "")\(milestone)k \(unit)"
      let padding = 28 - text.count
      output +=
        "\(border)\n#" + String(repeating: " ", count: padding / 2) + text
        + String(repeating: " ", count: padding - padding / 2) + "#\n\(border)\n"
    }
    return output
  }

  static func intervals(wpm: Int, floor: Int) -> ClosedRange<Double> {
    let average = 12.0 / Double(wpm)
    let minimum = 12.0 / Double(maxWPM)
    let deviation = min(average * 0.25, average - minimum, 12.0 / Double(floor) - average)
    return max(minimum, average - deviation)...(average + deviation)
  }
}

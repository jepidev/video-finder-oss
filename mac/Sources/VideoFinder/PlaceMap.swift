import MapKit
import SwiftUI

/// Where a clip or photo was shot (vf/places.py): its own GPS, or a "maybe" taken from footage
/// with GPS shot in the same folder or on the same day.
struct GPSPlace: Decodable, Hashable {
    let lat: Double
    let lon: Double
    var maybe: Bool? = nil
    var from: String? = nil   // the file the guess comes from
    var how: String? = nil    // folder / day / time
    var source: Source? = nil // that file, as the grid shows it: click to open it
    var radius: Double? = nil // metres the guess may be off ("between" days); nil: about 1.5 km
    var from2: String? = nil  // "between": the day after's footage
    var mine: Bool? = nil     // you put it there on the map

    /// The photo or clip a guess comes from.
    struct Source: Decodable, Hashable {
        let kind: String          // "photo" / "video"
        var id: String? = nil
        var name: String? = nil
        var path: String? = nil
        var thumb: String? = nil
        var date: String? = nil
        var aspect: Double? = nil
        var live: String? = nil
    }

    var coordinate: CLLocationCoordinate2D { CLLocationCoordinate2D(latitude: lat, longitude: lon) }
    var isGuess: Bool { maybe == true }
    var isSet: Bool { mine == true }
}

/// A small map with a pin; a guess is a dashed circle and says where it comes from. "Move" lets
/// you click where it really was; with no place at all, "Set location" does the same.
struct PlaceMap: View {
    let gps: GPSPlace?
    /// "Not here" on a guess: "file", "folder" or "camera" (that camera on that day).
    var onNo: ((String) -> Void)? = nil
    /// You clicked where it was (nil: forget yours, back to the guess).
    var onSet: ((CLLocationCoordinate2D?) -> Void)? = nil
    /// A photo the guess comes from, opened from the photo page (that viewer shows it in place).
    var openPhoto: ((MediaItem) -> Void)? = nil
    @EnvironmentObject var engine: Engine
    @State private var name: String?
    @State private var editing = false
    @State private var picked: CLLocationCoordinate2D?

    /// Where a map with no place yet starts: North America and Europe, wide.
    private static let defaultCenter = CLLocationCoordinate2D(latitude: 40, longitude: -40)

    var body: some View {
        if let gps {
            VStack(alignment: .leading, spacing: 6) {
                header(gps)
                map(center: gps.coordinate, span: gps.isGuess ? max(6000, (gps.radius ?? 1500) * 3) : 2500) {
                    if editing, let picked {
                        Marker("", coordinate: picked).tint(.blue)
                    } else if gps.isGuess {
                        MapCircle(center: gps.coordinate, radius: gps.radius ?? 1500)
                            .foregroundStyle(Color.orange.opacity(0.18))
                            .stroke(Color.orange, style: StrokeStyle(lineWidth: 1.5, dash: [4, 3]))
                    } else {
                        Marker("", coordinate: gps.coordinate).tint(gps.isSet ? .blue : .red)
                    }
                }
                .id(gps)  // another clip: centre on its place
                if editing {
                    Text("Click where it was.").font(.system(size: 11)).foregroundStyle(.secondary)
                } else if gps.isSet {
                    Text("You put it here.").font(.system(size: 11)).foregroundStyle(.secondary)
                } else if gps.isGuess, let from = gps.from {
                    VStack(alignment: .leading, spacing: 3) {
                        Text(why(gps, from)).font(.system(size: 11)).foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                        if let src = gps.source {
                            Button { Task { await engine.open(src, photo: openPhoto) } } label: {
                                Label("Open \(src.name ?? from)", systemImage: src.kind == "video" ? "video" : "photo")
                                    .font(.system(size: 11, weight: .medium))
                            }
                            .buttonStyle(.plain).foregroundStyle(Color.accentColor)
                            .help("The \(src.kind == "video" ? "clip" : "photo") this place comes from")
                        }
                    }
                }
            }
            .task(id: gps) { editing = false; picked = nil; await lookUpName(gps) }
        } else if onSet != nil {
            // No place known: a line to open the map and click where it was.
            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 6) {
                    Text("Location").font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary).textCase(.uppercase)
                    Text(editing ? "Click where it was." : "Unknown").font(.system(size: 12)).foregroundStyle(.secondary)
                    Spacer()
                    Button(editing ? "Cancel" : "Set Location") { editing.toggle(); picked = nil }
                        .buttonStyle(.plain).font(.system(size: 11)).foregroundStyle(Color.accentColor)
                }
                if editing {
                    map(center: Self.defaultCenter, span: 8_000_000) {
                        if let picked { Marker("", coordinate: picked).tint(.blue) }
                    }
                }
            }
        }
    }

    private func header(_ gps: GPSPlace) -> some View {
        HStack(spacing: 6) {
            Text(gps.isGuess ? "Maybe here" : "Location")
                .font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary).textCase(.uppercase)
            if let name { Text(name).font(.system(size: 12)).foregroundStyle(.primary.opacity(0.75)).lineLimit(1) }
            Spacer()
            if onSet != nil {
                if editing {
                    Button("Cancel") { editing = false; picked = nil }
                        .buttonStyle(.plain).font(.system(size: 11)).foregroundStyle(.secondary)
                } else {
                    Button("Move") { editing = true }
                        .buttonStyle(.plain).font(.system(size: 11)).foregroundStyle(Color.accentColor)
                        .help("Click on the map where it really was")
                    if gps.isSet {
                        Button("Reset") { onSet?(nil) }
                            .buttonStyle(.plain).font(.system(size: 11)).foregroundStyle(.secondary)
                            .help("Forget the place you set")
                    }
                }
            }
            if gps.isGuess, !editing, let onNo {
                Menu("Not here") {
                    Button("Not Here") { onNo("file") }
                    Button("Nothing in This Folder Was Here") { onNo("folder") }
                    Button("Nothing from This Camera That Day Was Here") { onNo("camera") }
                }
                .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize()
                .font(.system(size: 11)).foregroundStyle(Color.accentColor)
                .help("Someone else's photos, another trip: no guess here")
            }
            Button { openInMaps(gps) } label: { Image(systemName: "arrow.up.right.square") }
                .buttonStyle(.plain).foregroundStyle(.secondary)
                .help("Open in Maps")
        }
    }

    /// The map; while editing, a click drops the pin there and saves it.
    private func map<C: MapContent>(center: CLLocationCoordinate2D, span: Double,
                                    @MapContentBuilder content: () -> C) -> some View {
        let marks = content()
        return MapReader { proxy in
            Map(initialPosition: .region(MKCoordinateRegion(center: center, latitudinalMeters: span, longitudinalMeters: span))) {
                marks
            }
            .mapControlVisibility(.hidden)
            .onTapGesture { pt in
                guard editing, let c = proxy.convert(pt, from: .local) else { return }
                picked = c
                onSet?(c)
            }
        }
        .frame(height: editing ? 260 : 150)
        .clipShape(RoundedRectangle(cornerRadius: 10))
        .overlay { if editing { RoundedRectangle(cornerRadius: 10).strokeBorder(Color.accentColor, lineWidth: 2) } }
    }

    private func why(_ gps: GPSPlace, _ from: String) -> String {
        switch gps.how {
        case "folder": return "No GPS in this file: \(from), from the same shoot, was here."
        case "day": return "No GPS in this file: everything with GPS that day (like \(from)) was here."
        case "between":
            let km = Int(((gps.radius ?? 5000) / 1000).rounded())
            return "No GPS that day: you were here the day before (\(from)) and after (\(gps.from2 ?? "")), so somewhere within about \(km) km."
        case "synced":
            let km = (gps.radius ?? 1000) / 1000
            let around = km < 1 ? "\(Int((km * 1000).rounded())) m" : "\(Int(km.rounded())) km"
            return gps.from2 == nil || gps.from2 == from
                ? "No GPS in this file: the cameras are synced, and \(from) was filmed here minutes apart (within about \(around))."
                : "No GPS in this file: the cameras are synced, so at this moment you were on the way between \(from) and \(gps.from2!) (within about \(around))."
        default: return "No GPS in this file: \(from), a few hours apart that day, was here (camera clocks can be off)."
        }
    }

    /// "Mont-Tremblant, Québec": Apple's geocoder, once per place.
    private func lookUpName(_ gps: GPSPlace) async {
        name = nil
        let loc = CLLocation(latitude: gps.lat, longitude: gps.lon)
        if let p = try? await CLGeocoder().reverseGeocodeLocation(loc).first {
            name = [p.locality ?? p.name, p.administrativeArea ?? p.country].compactMap { $0 }.joined(separator: ", ")
        }
    }

    private func openInMaps(_ gps: GPSPlace) {
        let item = MKMapItem(placemark: MKPlacemark(coordinate: gps.coordinate))
        item.name = name
        item.openInMaps(launchOptions: [MKLaunchOptionsMapCenterKey: NSValue(mkCoordinate: gps.coordinate)])
    }
}

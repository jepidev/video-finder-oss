import MapKit
import SwiftUI

/// One spot of the Map page as the engine sends it: [lat, lon, video 0/1, sure 0/1, count].
private struct Spot {
    let lat: Double, lon: Double, video: Bool, sure: Bool, count: Int
}

/// Spots close together on screen, drawn as one bubble.
private struct Bubble: Identifiable {
    let id: String
    let coordinate: CLLocationCoordinate2D
    let count: Int
    let sure: Int
    let videos: Int
    let box: (s: Double, w: Double, n: Double, e: Double)
}

/// A zone picked on the map: what its grid shows.
private struct Zone: Equatable {
    var s: Double, w: Double, n: Double, e: Double
    var query: String { String(format: "box=%.6f,%.6f,%.6f,%.6f", s, w, n, e) }
    var corners: [CLLocationCoordinate2D] {
        [.init(latitude: s, longitude: w), .init(latitude: s, longitude: e),
         .init(latitude: n, longitude: e), .init(latitude: n, longitude: w)]
    }
}

/// How far a "maybe" place may be from the GPS footage it comes from.
enum MapMaybe: String, CaseIterable {
    case none, app, d1, d3, d7, d30
    var label: String {
        switch self {
        case .none: return "No Maybes"
        case .app: return "Maybes: Same Shoot"
        case .d1: return "Maybes: Within 1 Day"
        case .d3: return "Maybes: Within 3 Days"
        case .d7: return "Maybes: Within a Week"
        case .d30: return "Maybes: Within a Month"
        }
    }
    var query: String {
        switch self {
        case .none: return "sure=1"
        case .app: return ""
        case .d1: return "maybe=1"
        case .d3: return "maybe=3"
        case .d7: return "maybe=7"
        case .d30: return "maybe=30"
        }
    }
}

/// Photos and videos on a map. Bubbles group what's close together; click one, or drag a zone
/// (Select Zone), to see everything shot there. Filters: kind, place, dates, and how sure.
struct MapPage: View {
    @EnvironmentObject var engine: Engine
    @AppStorage("mapKind") private var kindRaw = PhotoFilter.all.rawValue
    @AppStorage("mapMaybe") private var maybeRaw = MapMaybe.app.rawValue
    @State private var place = ""
    @State private var placeAsked = ""
    @State private var useDates = false
    @State private var from = Calendar.current.date(byAdding: .year, value: -1, to: .now) ?? .now
    @State private var to = Date.now

    @State private var spots: [Spot] = []
    @State private var total = 0
    @State private var loading = false
    @State private var problem: String?
    @State private var position: MapCameraPosition = .region(MKCoordinateRegion(
        center: .init(latitude: 40, longitude: -40), latitudinalMeters: 8_000_000, longitudinalMeters: 8_000_000))
    @State private var region: MKCoordinateRegion?
    @State private var mapSize: CGSize = .init(width: 800, height: 600)

    @State private var selecting = false
    @State private var dragFrom: CGPoint?
    @State private var dragTo: CGPoint?
    @State private var zone: Zone?
    @State private var items: [MediaItem] = []
    @State private var maybeWhy: [String: String] = [:]
    @State private var zoneTotal = 0
    @State private var zoneLoading = false
    @State private var viewing: MediaItem?

    private var kind: PhotoFilter { PhotoFilter(rawValue: kindRaw) ?? .all }
    private var maybe: MapMaybe { MapMaybe(rawValue: maybeRaw) ?? .app }

    /// The filters as the engine takes them.
    private var filterQuery: String {
        var q = ["kind=\(kind.rawValue)"]
        if !maybe.query.isEmpty { q.append(maybe.query) }
        if useDates { q += ["from=\(MediaItem.dayFormat.string(from: min(from, to)))", "to=\(MediaItem.dayFormat.string(from: max(from, to)))"] }
        let p = placeAsked.trimmingCharacters(in: .whitespaces)
        if !p.isEmpty, let e = p.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed.subtracting(.init(charactersIn: "&=+"))) {
            q.append("place=\(e)")
        }
        return q.joined(separator: "&")
    }

    var body: some View {
        VStack(spacing: 0) {
            bar
            Divider()
            HStack(spacing: 0) {
                map
                if zone != nil {
                    Divider()
                    zoneGrid.frame(width: 380)
                        .transition(.move(edge: .trailing))
                }
            }
        }
        .background(Color.white)
        .overlay {
            if let v = viewing {
                PhotoViewer(item: v, step: step, close: { withAnimation(.easeOut(duration: 0.2)) { viewing = nil } },
                            open: { viewing = $0 })
                    .transition(.opacity)
            }
        }
        .focusable()
        .focusEffectDisabled()
        .onKeyPress(.escape) {
            if viewing != nil { viewing = nil } else if selecting { selecting = false } else if zone != nil { closeZone() } else { back() }
            return .handled
        }
        .task(id: filterQuery) { await loadPoints(fit: !placeAsked.isEmpty) }
    }

    // MARK: Filters

    private var bar: some View {
        HStack(spacing: 12) {
            Button(action: back) {
                Image(systemName: "chevron.left").font(.system(size: 15)).foregroundStyle(.secondary)
                    .frame(width: 24, height: 28).contentShape(Rectangle())
            }
            .buttonStyle(.plain).help("Back (Esc)")
            Text("Map").font(.system(size: 22, weight: .semibold))
            Picker("", selection: $kindRaw) {
                ForEach([PhotoFilter.all, .photo, .video], id: \.rawValue) { Text($0.label).tag($0.rawValue) }
            }
            .pickerStyle(.segmented).labelsHidden().frame(width: 200)

            HStack(spacing: 4) {
                Image(systemName: "mappin.and.ellipse").foregroundStyle(.secondary)
                TextField("Place (Gaspésie, Paris…)", text: $place)
                    .textFieldStyle(.plain).frame(width: 170)
                    .onSubmit { placeAsked = place }
                if !placeAsked.isEmpty {
                    Button { place = ""; placeAsked = "" } label: { Image(systemName: "xmark.circle.fill") }
                        .buttonStyle(.plain).foregroundStyle(.tertiary)
                }
            }
            .padding(.horizontal, 8).padding(.vertical, 5)
            .background(Color.black.opacity(0.05), in: RoundedRectangle(cornerRadius: 7))

            Toggle("Dates", isOn: $useDates).toggleStyle(.checkbox)
            if useDates {
                DatePicker("", selection: $from, displayedComponents: .date).labelsHidden().datePickerStyle(.field)
                Text("–").foregroundStyle(.secondary)
                DatePicker("", selection: $to, displayedComponents: .date).labelsHidden().datePickerStyle(.field)
            }

            Picker("", selection: $maybeRaw) {
                ForEach(MapMaybe.allCases, id: \.rawValue) { Text($0.label).tag($0.rawValue) }
            }
            .labelsHidden().fixedSize()
            .help("Photos and videos with no GPS of their own get a \"maybe\" place from footage with GPS (usually the iPhone) shot around the same time. Choose how far apart in time is still fine.")

            Spacer()
            if loading { ProgressView().controlSize(.small) }
            Text(problem ?? "\(total.formatted()) on the map")
                .font(.system(size: 12)).foregroundStyle(problem == nil ? Color.secondary : Color.orange)
            Button {
                selecting.toggle()
            } label: {
                Label("Select Zone", systemImage: "rectangle.dashed")
            }
            .buttonStyle(.bordered)
            .tint(selecting ? .accentColor : nil)
            .help("Drag a box on the map to see everything shot inside it")
        }
        .padding(.horizontal, 18).padding(.top, 34).padding(.bottom, 10)
    }

    // MARK: Map

    private var map: some View {
        GeometryReader { geo in
            MapReader { proxy in
                Map(position: $position) {
                    ForEach(bubbles) { b in
                        Annotation("", coordinate: b.coordinate, anchor: .center) {
                            bubbleView(b).onTapGesture { pick(b) }
                        }
                    }
                    if let zone {
                        MapPolygon(coordinates: zone.corners)
                            .foregroundStyle(Color.accentColor.opacity(0.1))
                            .stroke(Color.accentColor, lineWidth: 2)
                    }
                }
                .mapStyle(.standard(pointsOfInterest: .excludingAll))
                .mapControls { MapZoomStepper(); MapCompass(); MapScaleView() }
                .onMapCameraChange(frequency: .onEnd) { region = $0.region }
                .overlay {
                    if selecting {
                        // Drag a box: the map stays put while selecting.
                        Color.white.opacity(0.001)
                            .gesture(DragGesture(minimumDistance: 4)
                                .onChanged { v in dragFrom = v.startLocation; dragTo = v.location }
                                .onEnded { v in finishDrag(proxy, v.startLocation, v.location) })
                            .onHover { inside in inside ? NSCursor.crosshair.push() : NSCursor.pop() }
                    }
                }
                .overlay(alignment: .topLeading) {
                    if let a = dragFrom, let b = dragTo {
                        Rectangle()
                            .fill(Color.accentColor.opacity(0.12))
                            .stroke(Color.accentColor, style: StrokeStyle(lineWidth: 1.5, dash: [5, 3]))
                            .frame(width: abs(b.x - a.x), height: abs(b.y - a.y))
                            .offset(x: min(a.x, b.x), y: min(a.y, b.y))
                            .allowsHitTesting(false)
                    }
                }
                .overlay(alignment: .top) {
                    if selecting {
                        Text("Drag a box around the zone")
                            .font(.system(size: 12, weight: .medium)).foregroundStyle(.white)
                            .padding(.horizontal, 12).padding(.vertical, 6)
                            .background(.black.opacity(0.7), in: Capsule()).padding(.top, 12)
                            .allowsHitTesting(false)
                    }
                }
            }
            .onAppear { mapSize = geo.size }
            .onChange(of: geo.size) { mapSize = geo.size }
        }
    }

    private func bubbleView(_ b: Bubble) -> some View {
        let size = min(54, 22 + log2(Double(b.count)) * 3.4)
        let allMaybe = b.sure == 0
        let color: Color = allMaybe ? .orange : .accentColor
        return ZStack {
            Circle().fill(color.opacity(allMaybe ? 0.75 : 0.9))
            if b.sure > 0 && b.sure < b.count {
                // Some of it is "maybe": an orange slice of the ring for that share.
                Circle().trim(from: 0, to: Double(b.count - b.sure) / Double(b.count))
                    .stroke(Color.orange, lineWidth: 3).rotationEffect(.degrees(-90))
            }
            Circle().stroke(Color.white, lineWidth: 1.5)
            Text(b.count >= 1000 ? String(format: "%.1fk", Double(b.count) / 1000) : "\(b.count)")
                .font(.system(size: size > 34 ? 12 : 10, weight: .bold)).foregroundStyle(.white)
                .minimumScaleFactor(0.6).padding(3)
        }
        .frame(width: size, height: size)
        .shadow(color: .black.opacity(0.25), radius: 2, y: 1)
        .contentShape(Circle())
        .help("\(b.count) \(b.count == 1 ? "item" : "items")"
              + (b.videos > 0 ? " (\(b.videos) \(b.videos == 1 ? "video" : "videos"))" : "")
              + (b.sure < b.count ? ", \(b.count - b.sure) maybe" : "") + ". Click to see them.")
    }

    /// The spots grouped into bubbles on a grid of about 64 points, fixed to the map (bubbles don't
    /// jump while panning). Only what's on screen.
    private var bubbles: [Bubble] {
        guard let r = region ?? fallbackRegion, mapSize.width > 0 else { return [] }
        let cellLat = max(r.span.latitudeDelta * 64 / mapSize.height, 1e-5)
        let cellLon = max(r.span.longitudeDelta * 64 / mapSize.width, 1e-5)
        let s = r.center.latitude - r.span.latitudeDelta * 0.6, n = r.center.latitude + r.span.latitudeDelta * 0.6
        let w = r.center.longitude - r.span.longitudeDelta * 0.6, e = r.center.longitude + r.span.longitudeDelta * 0.6
        struct Acc { var lat = 0.0, lon = 0.0, count = 0, sure = 0, videos = 0, s = 90.0, w = 180.0, n = -90.0, e = -180.0 }
        var cells: [Int64: Acc] = [:]
        for p in spots where p.lat >= s && p.lat <= n && p.lon >= w && p.lon <= e {
            let key = Int64((p.lat / cellLat).rounded(.down)) &* 10_000_000 &+ Int64((p.lon / cellLon).rounded(.down))
            var a = cells[key] ?? Acc()
            let c = Double(p.count)
            a.lat += p.lat * c; a.lon += p.lon * c; a.count += p.count
            if p.sure { a.sure += p.count }
            if p.video { a.videos += p.count }
            a.s = min(a.s, p.lat); a.n = max(a.n, p.lat); a.w = min(a.w, p.lon); a.e = max(a.e, p.lon)
            cells[key] = a
        }
        // Cells whose centres ended up close (either side of a grid line): one bubble, the bigger one's.
        var kept: [(key: Int64, a: Acc)] = []
        for (k, a) in cells.sorted(by: { $0.value.count > $1.value.count }) {
            let lat = a.lat / Double(a.count), lon = a.lon / Double(a.count)
            if let i = kept.firstIndex(where: { abs($0.a.lat / Double($0.a.count) - lat) < cellLat * 0.8
                                                && abs($0.a.lon / Double($0.a.count) - lon) < cellLon * 0.8 }) {
                var b = kept[i].a
                b.lat += a.lat; b.lon += a.lon; b.count += a.count; b.sure += a.sure; b.videos += a.videos
                b.s = min(b.s, a.s); b.n = max(b.n, a.n); b.w = min(b.w, a.w); b.e = max(b.e, a.e)
                kept[i].a = b
            } else {
                kept.append((k, a))
            }
        }
        return kept.map { k, a in
            Bubble(id: "\(k)", coordinate: .init(latitude: a.lat / Double(a.count), longitude: a.lon / Double(a.count)),
                   count: a.count, sure: a.sure, videos: a.videos, box: (a.s, a.w, a.n, a.e))
        }
    }

    private var fallbackRegion: MKCoordinateRegion? { position.region }

    /// A bubble: its photos and videos in the panel, and the map closer in when it holds several spots.
    private func pick(_ b: Bubble) {
        let pad = 0.0005
        let z = Zone(s: b.box.s - pad, w: b.box.w - pad, n: b.box.n + pad, e: b.box.e + pad)
        open(z)
        if b.box.n - b.box.s > 0.002 || b.box.e - b.box.w > 0.002 {
            withAnimation { position = .region(fit(z)) }
        }
    }

    private func finishDrag(_ proxy: MapProxy, _ a: CGPoint, _ b: CGPoint) {
        defer { dragFrom = nil; dragTo = nil; selecting = false }
        guard let p = proxy.convert(CGPoint(x: min(a.x, b.x), y: min(a.y, b.y)), from: .local),
              let q = proxy.convert(CGPoint(x: max(a.x, b.x), y: max(a.y, b.y)), from: .local) else { return }
        open(Zone(s: q.latitude, w: p.longitude, n: p.latitude, e: q.longitude))
    }

    private func fit(_ z: Zone) -> MKCoordinateRegion {
        MKCoordinateRegion(center: .init(latitude: (z.s + z.n) / 2, longitude: (z.w + z.e) / 2),
                           span: .init(latitudeDelta: max(0.01, (z.n - z.s) * 1.4), longitudeDelta: max(0.01, (z.e - z.w) * 1.4)))
    }

    // MARK: Zone

    private var zoneGrid: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text(zoneLoading ? "Loading…" : "\(zoneTotal.formatted()) \(zoneTotal == 1 ? "item" : "items") here")
                        .font(.system(size: 14, weight: .semibold))
                    if zoneTotal > items.count {
                        Text("Showing the newest \(items.count.formatted())").font(.system(size: 11)).foregroundStyle(.secondary)
                    } else if !maybeWhy.isEmpty {
                        Text("\(maybeWhy.count) maybe (orange ?)").font(.system(size: 11)).foregroundStyle(.secondary)
                    }
                }
                Spacer()
                Button(action: closeZone) { Image(systemName: "xmark") }
                    .buttonStyle(.plain).foregroundStyle(.secondary).help("Close (Esc)")
            }
            .padding(14)
            Divider()
            ScrollView {
                LazyVGrid(columns: [GridItem(.adaptive(minimum: 108), spacing: 4)], spacing: 4) {
                    ForEach(items) { item in tile(item) }
                }
                .padding(4)
            }
        }
        .background(Color.white)
    }

    @ViewBuilder
    private func tile(_ item: MediaItem) -> some View {
        Group {
            if let hit = item.hit {
                ClipCell(hit: hit, lut: engine.filter(hit.lut), aspect: 1,
                         browse: { ("Map", items.compactMap(\.hit)) })
                    .overlay(alignment: .bottomTrailing) { DurationBadge(seconds: item.duration) }
            } else {
                PhotoTile(item: item)
                    .onTapGesture { withAnimation(.easeOut(duration: 0.2)) { viewing = item } }
            }
        }
        .aspectRatio(1, contentMode: .fill)
        .frame(minHeight: 108)
        .clipped()
        .overlay(alignment: .topTrailing) {
            if let why = maybeWhy[item.id] {
                Image(systemName: "questionmark.circle.fill")
                    .font(.system(size: 13)).foregroundStyle(.white, .orange)
                    .padding(4).help(why)
            }
        }
    }

    private func open(_ z: Zone) {
        withAnimation(.easeInOut(duration: 0.2)) { zone = z }
        Task { await loadZone() }
    }

    private func closeZone() {
        withAnimation(.easeInOut(duration: 0.2)) { zone = nil }
        items = []; maybeWhy = [:]
    }

    private func step(_ by: Int) {
        let photos = items.filter { $0.hit == nil }
        guard let v = viewing, let i = photos.firstIndex(of: v), photos.indices.contains(i + by) else { return }
        viewing = photos[i + by]
    }

    private func back() {
        withAnimation(.easeInOut(duration: 0.25)) { engine.showMap = false }
    }

    // MARK: Loading

    private func loadPoints(fit fitAll: Bool) async {
        struct R: Decodable { let points: [[Double]]; let total: Int; let photosLoading: Bool? }
        loading = true
        defer { loading = false }
        guard let data = await engine.get("api/map?" + filterQuery),
              let r = try? JSONDecoder().decode(R.self, from: data) else {
            problem = "The engine isn't answering yet"
            return
        }
        problem = r.photosLoading == true ? "Photos still loading…" : nil
        spots = r.points.compactMap { a in
            a.count >= 5 ? Spot(lat: a[0], lon: a[1], video: a[2] != 0, sure: a[3] != 0, count: Int(a[4])) : nil
        }
        total = r.total
        if !placeAsked.isEmpty && total == 0 { problem = "Nothing found in \(placeAsked)" }
        if fitAll, let z = bounds() { withAnimation { position = .region(fit(z)) } }
        if zone != nil { await loadZone() }
    }

    /// Where most of it is (2nd to 98th percentile, so one stray photo abroad doesn't zoom out to the world).
    private func bounds() -> Zone? {
        guard !spots.isEmpty else { return nil }
        let lats = spots.map(\.lat).sorted(), lons = spots.map(\.lon).sorted()
        let lo = { (a: [Double]) in a[Int(Double(a.count - 1) * 0.02)] }
        let hi = { (a: [Double]) in a[Int(Double(a.count - 1) * 0.98)] }
        return Zone(s: lo(lats), w: lo(lons), n: hi(lats), e: hi(lons))
    }

    private func loadZone() async {
        guard let z = zone else { return }
        zoneLoading = true
        defer { zoneLoading = false }
        guard let r = await engine.mapItems(z.query + "&" + filterQuery), zone == z else { return }
        items = r.items; maybeWhy = r.maybe; zoneTotal = r.total
    }
}

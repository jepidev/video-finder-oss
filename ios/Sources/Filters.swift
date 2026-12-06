import SwiftUI

/// The chips under the search field: date, camera, favorites, folder/year, length. Each change
/// searches again at once; back (chevron or edge swipe) clears them all.
struct FilterBar: View {
    @Environment(AppModel.self) private var app
    @State private var sheet: Sheet?

    enum Sheet: String, Identifiable {
        case dates, cameras, folders
        var id: String { rawValue }
    }

    var body: some View {
        @Bindable var search = app.search
        let f = search.filters
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 6) {
                if let p = f.person {
                    // From the People page: tap to drop it, hold for the person's actions (People.swift).
                    PersonChipMenu(person: p)
                }
                Menu {
                    Picker("Date", selection: $search.filters.when) {
                        Text("Any time").tag(SearchFilters.When?.none)
                        Text("This month").tag(SearchFilters.When?.some(.thisMonth))
                        Text("This year").tag(SearchFilters.When?.some(.thisYear))
                        Text("Last year").tag(SearchFilters.When?.some(.lastYear))
                    }
                    Button("Custom Range…", systemImage: "calendar") { sheet = .dates }
                } label: {
                    FilterChip(title: whenTitle(f.when), icon: "calendar", on: f.when != nil, menu: true)
                }
                Button { sheet = .cameras } label: {
                    FilterChip(title: cameraTitle(f.cameras), icon: "camera", on: !f.cameras.isEmpty, menu: true)
                }
                Button { search.filters.favorites.toggle() } label: {
                    FilterChip(title: "Favorites", icon: f.favorites ? "heart.fill" : "heart", on: f.favorites)
                }
                Button { sheet = .folders } label: {
                    FilterChip(title: f.folder ?? f.year.map(String.init) ?? "Folder", icon: "folder",
                               on: f.folder != nil || f.year != nil, menu: true)
                }
                Menu {
                    Picker("Length", selection: $search.filters.length) {
                        Text("Any length").tag(SearchFilters.Length?.none)
                        Text("Short · under 30 s").tag(SearchFilters.Length?.some(.short))
                        Text("Long · over 5 min").tag(SearchFilters.Length?.some(.long))
                    }
                } label: {
                    FilterChip(title: f.length == .short ? "Under 30 s" : f.length == .long ? "Over 5 min" : "Length",
                               icon: "timer", on: f.length != nil, menu: true)
                }
            }
            .padding(.horizontal, 20)
        }
        .tint(.black)
        .buttonStyle(.plain)
        .animation(.easeOut(duration: 0.15), value: f)
        .personPage()
        .sheet(item: $sheet) { s in
            Group {
                switch s {
                case .dates: DateRangeSheet()
                case .cameras: CameraSheet()
                case .folders: FolderSheet()
                }
            }
            .presentationDetents(s == .dates ? [.medium] : [.medium, .large])
            .presentationDragIndicator(.visible)
        }
        .onAppear { if app.search.facets == nil { app.search.loadFacets() } }
        #if DEBUG
        .onAppear {
            DebugLaunch.applyFilters(app.search)
            if let s = DebugLaunch.sheet.flatMap(Sheet.init) {
                Task { try? await Task.sleep(for: .seconds(2)); sheet = s }
            }
        }
        #endif
    }

    private func whenTitle(_ w: SearchFilters.When?) -> String {
        switch w {
        case nil: return "Date"
        case .thisMonth: return "This month"
        case .thisYear: return "This year"
        case .lastYear: return "Last year"
        case .custom(let a, let b):
            let f = Date.FormatStyle().month(.abbreviated).day().year(.twoDigits)
            return "\(a.formatted(f)) – \(b.formatted(f))"
        }
    }

    private func cameraTitle(_ c: Set<String>) -> String {
        switch c.count {
        case 0: return "Camera"
        case 1: return shortCamera(c.first!)
        default: return "\(c.count) cameras"
        }
    }
}

/// "Sony ZV-E1" -> "ZV-E1", "DJI Osmo Nano" -> "Osmo Nano": the model is what people recognize.
func shortCamera(_ name: String) -> String {
    let parts = name.split(separator: " ", maxSplits: 1)
    return parts.count == 2 ? String(parts[1]) : name
}

/// The person a search is about: their face, name, and an x.
struct PersonChip: View {
    let person: PersonRef

    var body: some View {
        HStack(spacing: 5) {
            FaceImage(path: person.face).frame(width: 20, height: 20).clipShape(Circle())
            Text(person.title).font(.system(size: 13)).lineLimit(1)
            Image(systemName: "xmark").font(.system(size: 8, weight: .semibold)).opacity(0.7)
        }
        .foregroundStyle(Color.white)
        .padding(.leading, 5).padding(.trailing, 11).padding(.vertical, 5)
        .background(Color.black.opacity(0.82), in: Capsule())
        .contentShape(Capsule())
    }
}

/// A chip: light grey, black when it's on.
struct FilterChip: View {
    let title: String
    var icon: String?
    var on = false
    var menu = false

    var body: some View {
        HStack(spacing: 4) {
            if let icon { Image(systemName: icon).font(.system(size: 11)) }
            Text(title).font(.system(size: 13)).lineLimit(1)
            if menu { Image(systemName: "chevron.down").font(.system(size: 8, weight: .semibold)).opacity(0.6) }
        }
        .foregroundStyle(on ? Color.white : Color.black.opacity(0.7))
        .padding(.horizontal, 11)
        .padding(.vertical, 7)
        .background(on ? Color.black.opacity(0.82) : Color.black.opacity(0.045), in: Capsule())
        .contentShape(Capsule())
    }
}

/// Small title + clear button atop each sheet.
private struct SheetHeader: View {
    let title: String
    var clear: (() -> Void)?
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        HStack {
            Text(title).font(.system(size: 20, weight: .light))
            Spacer()
            if let clear {
                Button("Clear") { clear() }.font(.system(size: 14)).foregroundStyle(.secondary)
            }
            Button("Done") { dismiss() }.font(.system(size: 14, weight: .medium)).foregroundStyle(.black)
                .padding(.leading, 12)
        }
        .padding(.horizontal, 20)
        .padding(.top, 24)
        .padding(.bottom, 8)
    }
}

struct DateRangeSheet: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    @State private var from = Calendar.current.date(byAdding: .month, value: -1, to: .now)!
    @State private var to = Date.now

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            SheetHeader(title: "Dates")
            VStack(spacing: 4) {
                DatePicker("From", selection: $from, in: ...Date.now, displayedComponents: .date)
                DatePicker("To", selection: $to, in: ...Date.now, displayedComponents: .date)
            }
            .font(.system(size: 15))
            .padding(.horizontal, 20)
            Button {
                app.search.filters.when = .custom(min(from, to), max(from, to))
                dismiss()
            } label: {
                Text("Show these dates").font(.system(size: 15, weight: .medium)).foregroundStyle(.white)
                    .frame(maxWidth: .infinity).padding(.vertical, 12)
                    .background(Color.black.opacity(0.85), in: Capsule())
            }
            .buttonStyle(.plain)
            .padding(20)
            Spacer()
        }
        .background(Color.white)
        .onAppear {
            if case .custom(let a, let b) = app.search.filters.when { from = a; to = b }
        }
    }
}

struct CameraSheet: View {
    @Environment(AppModel.self) private var app

    var body: some View {
        let chosen = app.search.filters.cameras
        VStack(spacing: 0) {
            SheetHeader(title: "Cameras", clear: chosen.isEmpty ? nil : { app.search.filters.cameras = [] })
            if let cams = app.search.facets?.cameras {
                List(cams, id: \.name) { c in
                    Button {
                        if chosen.contains(c.name) { app.search.filters.cameras.remove(c.name) }
                        else { app.search.filters.cameras.insert(c.name) }
                    } label: {
                        HStack {
                            Image(systemName: chosen.contains(c.name) ? "checkmark.circle.fill" : "circle")
                                .foregroundStyle(chosen.contains(c.name) ? Color.black.opacity(0.85) : Color.black.opacity(0.2))
                            Text(c.name).foregroundStyle(.black)
                            Spacer()
                            Text("\(c.count)").font(.system(size: 13).monospacedDigit()).foregroundStyle(.tertiary)
                        }
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .listRowBackground(Color.white)
                }
                .listStyle(.plain)
            } else {
                ProgressView().padding(.top, 40)
                Spacer()
            }
        }
        .background(Color.white)
    }
}

/// Years along the top, then every shoot folder, newest first, under its year.
struct FolderSheet: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    @State private var find = ""

    var body: some View {
        let f = app.search.filters
        VStack(spacing: 0) {
            SheetHeader(title: "Folder", clear: f.folder == nil && f.year == nil ? nil : {
                app.search.filters.folder = nil
                app.search.filters.year = nil
            })
            if let facets = app.search.facets {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 6) {
                        ForEach(facets.years, id: \.year) { y in
                            Button {
                                app.search.filters.year = f.year == y.year ? nil : y.year
                                app.search.filters.folder = nil
                                dismiss()
                            } label: { FilterChip(title: String(y.year), on: f.year == y.year) }
                        }
                    }
                    .padding(.horizontal, 20)
                }
                .buttonStyle(.plain)
                .padding(.bottom, 8)
                TextField("Find a folder", text: $find)
                    .font(.system(size: 15))
                    .padding(.horizontal, 12).padding(.vertical, 8)
                    .background(Color.black.opacity(0.045), in: RoundedRectangle(cornerRadius: 8))
                    .padding(.horizontal, 20)
                    .autocorrectionDisabled()
                    .textInputAutocapitalization(.never)
                let shown = facets.folders.filter { find.isEmpty || $0.name.localizedCaseInsensitiveContains(find) }
                let years = Array(Set(shown.map { $0.year ?? 0 })).sorted(by: >)
                List {
                    ForEach(years, id: \.self) { y in
                        Section(y == 0 ? "Other" : String(y)) {
                            ForEach(shown.filter { ($0.year ?? 0) == y }, id: \.self) { folder in
                                Button {
                                    app.search.filters.folder = f.folder == folder.name ? nil : folder.name
                                    app.search.filters.year = nil
                                    dismiss()
                                } label: {
                                    HStack {
                                        Text(folder.name).foregroundStyle(.black).lineLimit(1).truncationMode(.middle)
                                        Spacer()
                                        if f.folder == folder.name { Image(systemName: "checkmark").foregroundStyle(.black) }
                                        Text("\(folder.count)").font(.system(size: 13).monospacedDigit()).foregroundStyle(.tertiary)
                                    }
                                    .contentShape(Rectangle())
                                }
                                .buttonStyle(.plain)
                                .listRowBackground(Color.white)
                            }
                        }
                    }
                }
                .listStyle(.plain)
            } else {
                ProgressView().padding(.top, 40)
                Spacer()
            }
        }
        .background(Color.white)
    }
}

import SwiftUI

/// One group of faces the engine thinks is the same person (vf/faces.py, vf/people.py).
struct Person: Identifiable, Decodable, Hashable {
    let id: String
    var name: String?
    let faces: Int
    let clips: Int
    var photos: Int? = nil  // photos they're in (vf.photolook)
    let face: String        // engine path of the face picture, /face/<…>
    let samples: [String]
    var hidden: Bool? = nil   // left out of the list unless "Show hidden"
}

extension Person {
    /// People whose name contains `text` (any case, accents ignored); everyone when it's empty.
    /// "person:12" or "12" finds an unnamed group by its id.
    static func matching(_ text: String, in people: [Person]) -> [Person] {
        let q = text.trimmingCharacters(in: .whitespaces)
        if q.isEmpty { return people }
        let fold: (String) -> String = { $0.folding(options: [.caseInsensitive, .diacriticInsensitive], locale: nil) }
        let f = fold(q)
        let id = q.hasPrefix("person:") ? String(q.dropFirst(7)) : q
        return people.filter { p in
            p.id == id || (p.name.map { fold($0).contains(f) } ?? false)
        }
    }
}

struct PeopleResponse: Decodable { let people: [Person]; let hidden: Int? }

/// The People sheet: everyone found in the footage, biggest groups first. Type a name under a
/// face to name that person (then "Alex at the beach" searches work); select several and Merge
/// when they're the same person; click a face to see that person's clips.
struct PeopleView: View {
    @EnvironmentObject var engine: Engine
    @Environment(\.dismiss) private var dismiss
    @State private var people: [Person] = []
    @State private var loaded = false
    @State private var selection = Set<String>()
    @State private var editing: String?
    @State private var draft = ""
    @State private var appearQueue = AppearQueue()
    @FocusState private var nameFocused: Bool
    @AppStorage("showHiddenPeople") private var showHidden = false
    @State private var hiddenCount = 0
    @State private var refreshing = false  // the engine's fresh list is on its way
    /// Narrows the list by name. The selection stays as it is, so faces picked in the full list
    /// can be merged into someone found by typing their name.
    @State private var filter = ""
    /// The face at the top of the scrolled list (kept for coming back from someone's page).
    @State private var topID: String?

    /// `cached`: the list from last time, so the sheet opens with faces and names already there
    /// (no fade, no empty first frame); the engine's fresh list follows in the background.
    init(cached: [Person] = [], cachedWithHidden: [Person] = [], hiddenCount: Int = 0) {
        let withHidden = UserDefaults.standard.bool(forKey: "showHiddenPeople")
        let cached = withHidden ? cachedWithHidden : cached
        let usable = !cached.isEmpty
        _people = State(initialValue: usable ? cached : [])
        _loaded = State(initialValue: usable)
        _hiddenCount = State(initialValue: usable ? hiddenCount : 0)
        let queue = AppearQueue()
        if usable { queue.shown.formUnion(cached.map(\.id)) }
        _appearQueue = State(initialValue: queue)
    }

    private let columns = [GridItem(.adaptive(minimum: 128), spacing: 18)]

    private var shown: [Person] { Person.matching(filter, in: people) }
    /// Selected people the filter leaves out (still selected, still merged/hidden).
    private var selectedOutside: Int {
        let visible = Set(shown.map(\.id))
        return selection.filter { !visible.contains($0) }.count
    }

    var body: some View {
        VStack(spacing: 0) {
            HStack(alignment: .firstTextBaseline) {
                Text("People").font(.system(size: 30, weight: .light)).foregroundStyle(.black)
                if loaded {
                    Text("\(people.count) found · \(people.filter { $0.name != nil }.count) named")
                        .font(.system(size: 12)).foregroundStyle(.tertiary)
                }
                if refreshing {
                    ProgressView().controlSize(.mini)
                        .help("Checking for changes")
                        .transition(.opacity)
                }
                Spacer()
                if selection.count >= 2 {
                    Button("Merge \(selection.count)") { Task { await merge() } }
                        .help("These faces are the same person")
                }
                if !selection.isEmpty {
                    Button("Hide \(selection.count)") { Task { await hide(Array(selection), true) } }
                        .help("Leave them out of this list (strangers, guests). Their names still search.")
                    Button("Clear") { selection = [] }.buttonStyle(.plain).foregroundStyle(.secondary)
                } else if hiddenCount > 0 || showHidden {
                    Button(showHidden ? "Hide hidden" : "Show hidden (\(hiddenCount))") {
                        showHidden.toggle()
                        Task { await load() }
                    }
                    .buttonStyle(.plain).foregroundStyle(.secondary).font(.system(size: 12))
                }
                Button("Done") { dismiss() }.keyboardShortcut(.cancelAction)
            }
            .padding(.horizontal, 36)
            .padding(.top, 28)
            .padding(.bottom, 12)

            HStack(spacing: 10) {
                HStack(spacing: 6) {
                    Image(systemName: "magnifyingglass").font(.system(size: 12)).foregroundStyle(.tertiary)
                    TextField("Filter by name", text: $filter)
                        .textFieldStyle(.plain)
                        .font(.system(size: 13))
                        // Return with one person left: open them.
                        .onSubmit { if shown.count == 1, selection.isEmpty { show(shown[0]) } }
                    if !filter.isEmpty {
                        Button { filter = "" } label: {
                            Image(systemName: "xmark.circle.fill").foregroundStyle(.tertiary)
                        }
                        .buttonStyle(.plain)
                    }
                }
                .padding(.horizontal, 10)
                .padding(.vertical, 6)
                .background(RoundedRectangle(cornerRadius: 8).fill(Color.black.opacity(0.04)))
                .frame(maxWidth: 280)
                if !filter.isEmpty {
                    Text("\(shown.count) of \(people.count)")
                        .font(.system(size: 12)).foregroundStyle(.tertiary)
                }
                if selectedOutside > 0 {
                    Text("+ \(selectedOutside) selected not shown")
                        .font(.system(size: 12)).foregroundStyle(.secondary)
                }
                Spacer()
            }
            .padding(.horizontal, 36)
            .padding(.bottom, 14)

            ScrollViewReader { scroller in
                ScrollView {
                    if loaded && people.isEmpty {
                        Text("No people yet. They show up once faces have been found (the nightly run, or python -m vf.faces).")
                            .font(.system(size: 13)).foregroundStyle(.secondary)
                            .padding(40)
                    } else if loaded && shown.isEmpty {
                        Text("No one named “\(filter)”.")
                            .font(.system(size: 13)).foregroundStyle(.secondary)
                            .padding(40)
                    }
                    LazyVGrid(columns: columns, spacing: 22) {
                        ForEach(Array(shown.enumerated()), id: \.element.id) { i, p in
                            cell(p)
                                .id(p.id)
                                .appearIn(id: p.id, row: i / 6, queue: appearQueue)
                        }
                    }
                    .scrollTargetLayout()
                    .padding(.horizontal, 36)
                    .padding(.bottom, 36)
                }
                .scrollPosition(id: $topID, anchor: .top)
                .frame(minHeight: 420)  // the sheet keeps its size while the filter narrows the list
            }
        }
        .frame(minWidth: 760, minHeight: 560)
        .background(Color.white)
        .preferredColorScheme(.light)
        .task {
            // Back from someone's page: the list we had at once, where it was, then refreshed.
            let spot = engine.peopleSpot
            if let spot {
                filter = spot.filter
                selection = spot.selection
            }
            // The list from last time, at once (faces included, from the thumbnail cache); the
            // engine's fresh one replaces it a moment later, only if something changed.
            let cached = showHidden ? engine.peopleCacheWithHidden : engine.peopleCache
            if !cached.isEmpty {
                people = cached
                hiddenCount = engine.peopleHiddenCount
                loaded = true
                appearQueue.shown.formUnion(people.map(\.id))  // no fade replay
                restore(spot)
            }
            await load()
            restore(spot)  // again: whoever was at the top may be hidden or merged now
            engine.peopleSpot = nil
        }
    }

    private func cell(_ p: Person) -> some View {
        let selected = selection.contains(p.id)
        return VStack(spacing: 6) {
            AsyncFace(url: URL(string: p.face, relativeTo: engine.base)!.absoluteURL)
                .frame(width: 112, height: 112)
                .clipShape(Circle())
                .opacity(p.hidden == true ? 0.35 : 1)
                .overlay(Circle().stroke(selected ? Color.accentColor : Color.black.opacity(0.06),
                                         lineWidth: selected ? 3 : 1))
                .contentShape(Circle())
                .onTapGesture {
                    if NSEvent.modifierFlags.contains(.command) || NSEvent.modifierFlags.contains(.shift) || !selection.isEmpty {
                        toggle(p.id)
                    } else {
                        show(p)
                    }
                }
                .help("Click to see \(p.name ?? "this person")'s clips · ⌘-click to select")
                // Select for merging without opening the person. Added after the circle's hit
                // shape: the corner sits outside the circle, so it needs its own button.
                .overlay(alignment: .topTrailing) {
                    Button { toggle(p.id) } label: {
                        Image(systemName: selected ? "checkmark.circle.fill" : "circle")
                            .font(.system(size: 18))
                            .foregroundStyle(selected ? Color.accentColor : Color.black.opacity(0.25))
                            .background(Circle().fill(.white))
                            .frame(width: 28, height: 28)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .help("Select (to merge)")
                }
            if editing == p.id {
                TextField("Name", text: $draft)
                    .textFieldStyle(.plain)
                    .multilineTextAlignment(.center)
                    .font(.system(size: 13, weight: .medium))
                    .focused($nameFocused)
                    .onSubmit { Task { await rename(p, draft) } }
                    .onKeyPress(.escape) { editing = nil; return .handled }
                    .frame(width: 128)
            } else {
                Text(p.name ?? "Name this person")
                    .font(.system(size: 13, weight: p.name == nil ? .regular : .medium))
                    .foregroundStyle(p.name == nil ? Color.accentColor : Color.black)
                    .lineLimit(1)
                    .onTapGesture {
                        draft = p.name ?? ""
                        editing = p.id
                        nameFocused = true
                    }
            }
            Text(p.photos ?? 0 > 0 ? "\(p.clips) clips · \(p.photos!) photos" : "\(p.clips) clips").font(.system(size: 11)).foregroundStyle(.tertiary)
        }
        .frame(width: 128)
        .contextMenu {
            if p.hidden == true {
                Button("Show in People") { Task { await hide([p.id], false) } }
            } else {
                Button("Hide") { Task { await hide([p.id], true) } }
            }
        }
    }

    /// Strangers, guests: out of the list (their names still work in searches).
    private func hide(_ ids: [String], _ hidden: Bool) async {
        // One request for the whole selection: the engine saves the people file once.
        _ = await post("api/people/hide", ["ids": ids, "hidden": hidden])
        selection = []
        await load()
    }

    private func toggle(_ id: String) {
        if selection.contains(id) { selection.remove(id) } else { selection.insert(id) }
    }

    /// Scroll back to where the list was: the same face at the top, or, when that one is gone
    /// (hidden, merged), the next one after it that's still listed.
    private func restore(_ spot: (top: String?, order: [String], filter: String, selection: Set<String>)?) {
        guard let spot, let top = spot.top else { return }
        let here = Set(shown.map(\.id))
        var target: String? = here.contains(top) ? top : nil
        if target == nil, let i = spot.order.firstIndex(of: top) {
            target = spot.order[i...].first(where: here.contains)
                ?? spot.order[..<i].last(where: here.contains)
        }
        guard let target else { return }
        DispatchQueue.main.async { topID = target }
    }

    /// Their clips, as a search: the name when there is one, else the group id.
    /// Remembered, so Back on that search reopens this list where it was.
    private func show(_ p: Person) {
        engine.peopleSpot = (topID ?? shown.first?.id, shown.map(\.id), filter, selection)
        let q = p.name ?? "person:\(p.id)"
        engine.peopleReturn = (p.id, q)
        engine.requestedQuery = q
        dismiss()
    }

    private func load() async {
        refreshing = true
        defer { refreshing = false }
        if let data = await engine.get(showHidden ? "api/people?hidden=1" : "api/people"),
           let r = try? JSONDecoder().decode(PeopleResponse.self, from: data) {
            if r.people != people { people = r.people }  // unchanged: nothing redrawn
            hiddenCount = r.hidden ?? 0
            if showHidden {
                engine.peopleCacheWithHidden = r.people
            } else {
                engine.peopleCache = r.people
            }
            engine.peopleHiddenCount = hiddenCount
        }
        loaded = true
    }

    private func rename(_ p: Person, _ name: String) async {
        editing = nil
        _ = await post("api/people/name", ["id": p.id, "name": name.trimmingCharacters(in: .whitespaces)])
        await load()
    }

    private func merge() async {
        _ = await post("api/people/merge", ["ids": Array(selection)])
        selection = []
        await load()
    }

    private func post(_ path: String, _ body: [String: Any]) async -> Data? {
        var req = URLRequest(url: engine.base.appendingPathComponent(path))
        req.httpMethod = "POST"
        req.httpBody = try? JSONSerialization.data(withJSONObject: body)
        guard let (data, resp) = try? await Net.session.data(for: req),
              (resp as? HTTPURLResponse)?.statusCode == 200 else { return nil }
        return data
    }
}

typealias PersonFace = AsyncFace

/// A face picture from the engine, through the app's thumbnail cache.
struct AsyncFace: View {
    let url: URL
    @State private var image: NSImage?

    var body: some View {
        // Already in memory: drawn on the first frame, no grey flash while it's looked up.
        let shown = image ?? Thumbs.cache.object(forKey: url as NSURL)
        ZStack {
            Color.black.opacity(0.04)
            if let shown {
                Image(nsImage: shown).resizable().scaledToFill()
            }
        }
        .task(id: url) { if image == nil { image = await Thumbs.load(url) } }
    }
}

/// "Merge with…" on a person's page: pick who they really are, by name or by face.
struct PersonPicker: View {
    let current: String           // the person being merged; left out of the list
    let onPick: (Person) -> Void
    @EnvironmentObject var engine: Engine
    @Environment(\.dismiss) private var dismiss
    @State private var people: [Person] = []
    @State private var filter = ""
    @FocusState private var focused: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("Merge with…").font(.system(size: 20, weight: .light))
                Spacer()
                Button("Cancel") { dismiss() }.keyboardShortcut(.cancelAction)
            }
            HStack(spacing: 6) {
                Image(systemName: "magnifyingglass").font(.system(size: 12)).foregroundStyle(.tertiary)
                TextField("Name", text: $filter)
                    .textFieldStyle(.plain)
                    .focused($focused)
                    .onSubmit { if let first = list.first { pick(first) } }
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 7)
            .background(RoundedRectangle(cornerRadius: 8).fill(Color.black.opacity(0.04)))
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 2) {
                    ForEach(list) { p in
                        Button { pick(p) } label: {
                            HStack(spacing: 10) {
                                AsyncFace(url: URL(string: p.face, relativeTo: engine.base)!.absoluteURL)
                                    .frame(width: 40, height: 40)
                                    .clipShape(Circle())
                                VStack(alignment: .leading, spacing: 1) {
                                    Text(p.name ?? "Unnamed").font(.system(size: 13, weight: p.name == nil ? .regular : .medium))
                                        .foregroundStyle(p.name == nil ? Color.secondary : Color.black)
                                    Text(p.photos ?? 0 > 0 ? "\(p.clips) clips · \(p.photos!) photos" : "\(p.clips) clips")
                                        .font(.system(size: 11)).foregroundStyle(.tertiary)
                                }
                                Spacer()
                            }
                            .padding(.vertical, 4)
                            .padding(.horizontal, 6)
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                    }
                }
            }
        }
        .padding(24)
        .frame(width: 380, height: 520)
        .background(Color.white)
        .preferredColorScheme(.light)
        .onAppear { focused = true }
        .task {
            people = engine.peopleCache
            if let data = await engine.get("api/people"),
               let r = try? JSONDecoder().decode(PeopleResponse.self, from: data) {
                people = r.people
                engine.peopleCache = r.people
            }
        }
    }

    /// Named people first (most clips first), then the biggest unnamed groups.
    private var list: [Person] {
        Array(Person.matching(filter, in: people).filter { $0.id != current }.prefix(200))
    }

    private func pick(_ p: Person) {
        onPick(p)
        dismiss()
    }
}

/// "Merged…" on a person's page: the groups merged into them, each with its own face, to undo
/// a wrong merge (the group gets its faces back as a person of its own).
struct MergedGroupsSheet: View {
    let personID: String
    let onChange: () -> Void
    /// Click a group: its clips and photos alone (a "group:<id>" search).
    var onOpen: (String) -> Void = { _ in }
    @EnvironmentObject var engine: Engine
    @Environment(\.dismiss) private var dismiss
    @State private var groups: [Group] = []
    @State private var loaded = false
    @State private var working: String?

    struct Group: Decodable, Identifiable { let id: String; let name: String?; let faces: Int; let face: String? }
    private struct Response: Decodable { let groups: [Group] }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("Merged into this person").font(.system(size: 20, weight: .light))
                Spacer()
                Button("Done") { dismiss() }.keyboardShortcut(.cancelAction)
            }
            Text("Unmerge a group that isn't them: it becomes its own person again, with its faces.")
                .font(.system(size: 12)).foregroundStyle(.secondary)
            if loaded && groups.isEmpty {
                Text("Nothing was merged into this person.")
                    .font(.system(size: 13)).foregroundStyle(.secondary).padding(.top, 20)
            }
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 4) {
                    ForEach(groups) { g in
                        HStack(spacing: 10) {
                            Button { onOpen(g.id); dismiss() } label: {
                                HStack(spacing: 10) {
                                    Group_Face(path: g.face)
                                    VStack(alignment: .leading, spacing: 1) {
                                        Text(g.name ?? "Group \(g.id)").font(.system(size: 13, weight: g.name == nil ? .regular : .medium))
                                        Text(g.faces > 0 ? "\(g.faces) faces · see only this group" : "See only this group")
                                            .font(.system(size: 11)).foregroundStyle(.tertiary)
                                    }
                                }
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                            .help("Show the clips and photos of this group alone")
                            Spacer()
                            if working == g.id {
                                ProgressView().controlSize(.small)
                            } else {
                                Button("Unmerge") { Task { await unmerge(g) } }
                                    .disabled(working != nil)
                            }
                        }
                        .padding(.vertical, 4)
                    }
                }
            }
        }
        .padding(24)
        .frame(width: 420, height: 520)
        .background(Color.white)
        .preferredColorScheme(.light)
        .task { await load() }
    }

    @ViewBuilder private func Group_Face(path: String?) -> some View {
        if let path, let url = URL(string: path, relativeTo: engine.base) {
            AsyncFace(url: url.absoluteURL).frame(width: 48, height: 48).clipShape(Circle())
        } else {
            Circle().fill(Color.black.opacity(0.05)).frame(width: 48, height: 48)
        }
    }

    private func load() async {
        if let data = await engine.get("api/people/merged?id=\(personID)"),
           let r = try? JSONDecoder().decode(Response.self, from: data) {
            groups = r.groups
        }
        loaded = true
    }

    private func unmerge(_ g: Group) async {
        working = g.id
        defer { working = nil }
        guard await engine.post("api/people/unmerge", ["ids": [g.id]]) != nil else { return }
        groups.removeAll { $0.id == g.id }
        onChange()
    }
}

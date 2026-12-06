import SwiftUI

/// One group of faces the Mac thinks is the same person (/api/people, vf/facelib.py).
struct Person: Identifiable, Decodable, Hashable {
    let id: String
    var name: String?
    let faces: Int
    let clips: Int
    var photos: Int? = nil  // photos they're in (older engines: none)
    let face: String        // "/face/<stem>/<cid>/<idx>/<n>" or "/pface/…" (from a photo), percent-encoded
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

/// /api/person: the faces of that person, per clip ("key" = the face's path after /face/).
private struct PersonFaces: Decodable {
    struct Face: Decodable { let face: String; let key: String; let good: Bool? }
    let faces: [String: [Face]]
}

/// The person chip of a search: the name when there is one (what the engine reads), else the group.
/// A group merged into someone (Merged…) can be the chip too: its clips alone ("group:<id>").
struct PersonRef: Equatable, Hashable {
    let id: String
    let name: String?
    let face: String
    var group = false
    init(_ p: Person) { id = p.id; name = p.name; face = p.face }
    init(_ p: ClipPerson) { id = p.id; name = p.name; face = p.face }
    init(id: String, name: String?, face: String, group: Bool = false) {
        self.id = id; self.name = name; self.face = face; self.group = group
    }
    var term: String { group ? "group:\(id)" : name ?? "person:\(id)" }
    var title: String { group ? name ?? "Group \(id)" : name ?? "Unnamed person" }
}

/// Everyone found in the footage, biggest groups first, as on the Mac. Tap a face for that
/// person's clips; long-press to name them, merge groups that are the same person, or take a
/// wrong face out of a group.
struct PeopleView: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    @State private var appearQueue = AppearQueue()
    @State private var selecting = false
    @State private var selection: [String] = []     // in tap order: the first is the one asked from
    @State private var renaming: Person?
    @State private var draft = ""
    @State private var faces: Person?
    @State private var confirmMerge = false
    @State private var busy = false
    @State private var failed: String?
    @State private var filter = ""
    @AppStorage("showHiddenPeople") private var showHidden = false

    private let columns = Array(repeating: GridItem(.flexible(), spacing: 12, alignment: .top), count: 3)

    var body: some View {
        let people = app.search.people
        let shown = Person.matching(filter, in: people)
        VStack(spacing: 0) {
            header(people)
            if !people.isEmpty { filterField(shown) }
            ScrollView {
                if app.search.peopleLoaded && people.isEmpty {
                    Text("No people yet. They show up once the Mac has looked for faces.")
                        .font(.system(size: 13)).foregroundStyle(.secondary)
                        .multilineTextAlignment(.center).padding(40)
                } else if !app.search.peopleLoaded {
                    ProgressView().padding(.top, 80)
                } else if shown.isEmpty {
                    Text("No one named “\(filter.trimmingCharacters(in: .whitespaces))”.")
                        .font(.system(size: 13)).foregroundStyle(.secondary).padding(40)
                }
                LazyVGrid(columns: columns, spacing: 22) {
                    ForEach(Array(shown.enumerated()), id: \.element.id) { i, p in
                        cell(p).appearIn(id: p.id, row: i / 3, queue: appearQueue)
                    }
                }
                .padding(.horizontal, 20)
                .padding(.bottom, 32)
            }
            .scrollDismissesKeyboard(.immediately)
        }
        .background(Color.white)
        .task { await app.search.loadPeople(hidden: showHidden) }
        .onChange(of: showHidden) { Task { await app.search.loadPeople(hidden: showHidden) } }
        .alert(renaming?.name == nil ? "Name this person" : "Rename", isPresented: Binding(
            get: { renaming != nil }, set: { if !$0 { renaming = nil } })) {
            TextField("Name", text: $draft).textInputAutocapitalization(.words)
            Button("Cancel", role: .cancel) { renaming = nil }
            Button("Save") { if let p = renaming { Task { await rename(p, draft) } } }
        } message: {
            Text("Then a search like “Alex at the beach” finds their clips.")
        }
        .confirmationDialog("Merge \(selection.count) people?", isPresented: $confirmMerge, titleVisibility: .visible) {
            Button("Merge \(selection.count)") { Task { await merge() } }
        } message: {
            Text("Their faces become one person.")
        }
        .alert("Couldn't save", isPresented: Binding(get: { failed != nil }, set: { if !$0 { failed = nil } })) {
            Button("OK", role: .cancel) {}
        } message: { Text(failed ?? "") }
        .sheet(item: $faces, onDismiss: { Task { await app.search.loadPeople(hidden: showHidden) } }) { p in
            FacesSheet(person: p)
                .presentationDetents([.medium, .large])
                .presentationDragIndicator(.visible)
        }
        #if DEBUG
        .task {
            guard let id = DebugLaunch.faces else { return }
            while app.search.people.isEmpty { try? await Task.sleep(for: .milliseconds(300)) }
            faces = app.search.people.first { $0.id == id }
        }
        #endif
    }

    private func header(_ people: [Person]) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 10) {
            if selecting {
                Button("Cancel") { selecting = false; selection = [] }
                    .font(.system(size: 14)).foregroundStyle(.secondary)
                Spacer()
                Text(selection.count < 2 ? "Pick the same person" : "\(selection.count) selected")
                    .font(.system(size: 13)).foregroundStyle(.tertiary)
                Spacer()
                // Strangers, guests: all the picked ones out of the list at once.
                Button("Hide") { Task { await hide(selection, true) } }
                    .font(.system(size: 14))
                    .foregroundStyle(selection.isEmpty ? Color.black.opacity(0.25) : Color.black.opacity(0.6))
                    .disabled(selection.isEmpty || busy)
                Button("Merge \(max(selection.count, 2))") { confirmMerge = true }
                    .font(.system(size: 14, weight: .medium))
                    .foregroundStyle(selection.count >= 2 ? Color.black : Color.black.opacity(0.25))
                    .disabled(selection.count < 2 || busy)
            } else {
                // Title with its counts under it, so the buttons on the right never squeeze it.
                VStack(alignment: .leading, spacing: 0) {
                    Text("People").font(.system(size: 30, weight: .light)).foregroundStyle(.black)
                        .lineLimit(1).fixedSize()
                    if app.search.peopleLoaded {
                        Text("\(people.count) found · \(people.filter { $0.name != nil }.count) named")
                            .font(.system(size: 12)).foregroundStyle(.tertiary).lineLimit(1).fixedSize()
                    }
                }
                Spacer(minLength: 8)
                if app.search.hiddenPeople > 0 || showHidden {
                    Button(showHidden ? "Hide hidden" : "Hidden (\(app.search.hiddenPeople))") { showHidden.toggle() }
                        .font(.system(size: 13)).foregroundStyle(.secondary).lineLimit(1).fixedSize()
                }
                if !people.isEmpty {
                    Button("Select") { selection = []; selecting = true }
                        .font(.system(size: 14)).foregroundStyle(.secondary)
                }
                Button("Done") { dismiss() }.font(.system(size: 14, weight: .medium)).foregroundStyle(.black)
            }
        }
        .buttonStyle(.plain)
        .padding(.horizontal, 20)
        .padding(.top, 24)
        .padding(.bottom, 16)
        .animation(.easeOut(duration: 0.15), value: selecting)
    }

    /// Filter by name: the selection stays, so unnamed faces picked first can be merged with
    /// the person found by name.
    private func filterField(_ shown: [Person]) -> some View {
        let visible = Set(shown.map(\.id))
        let offscreen = selection.filter { !visible.contains($0) }.count
        return HStack(spacing: 8) {
            HStack(spacing: 6) {
                Image(systemName: "magnifyingglass").font(.system(size: 13)).foregroundStyle(.tertiary)
                TextField("Filter by name", text: $filter)
                    .font(.system(size: 15))
                    .autocorrectionDisabled()
                    .textInputAutocapitalization(.never)
                    .submitLabel(.done)
                if !filter.isEmpty {
                    Button { filter = "" } label: {
                        Image(systemName: "xmark.circle.fill").font(.system(size: 14)).foregroundStyle(.tertiary)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Clear filter")
                }
            }
            .padding(.horizontal, 10).padding(.vertical, 8)
            .background(RoundedRectangle(cornerRadius: 9).fill(Color.black.opacity(0.04)))
            if offscreen > 0 {
                Text("+ \(offscreen) selected not shown")
                    .font(.system(size: 11)).foregroundStyle(.secondary)
                    .lineLimit(2).fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: 90)
            }
        }
        .padding(.horizontal, 20)
        .padding(.bottom, 14)
    }

    private func cell(_ p: Person) -> some View {
        let selected = selection.contains(p.id)
        return VStack(spacing: 5) {
            FaceImage(path: p.face)
                .frame(width: 92, height: 92)
                .clipShape(Circle())
                .opacity(p.hidden == true ? 0.35 : 1)
                .overlay(Circle().stroke(selected ? Color.black.opacity(0.85) : Color.black.opacity(0.06),
                                         lineWidth: selected ? 3 : 1))
                .overlay(alignment: .topTrailing) {
                    if selecting {
                        Image(systemName: selected ? "checkmark.circle.fill" : "circle")
                            .font(.system(size: 20))
                            .foregroundStyle(selected ? Color.black.opacity(0.85) : Color.black.opacity(0.25))
                            .background(Circle().fill(.white))
                            .transition(.opacity)
                    }
                }
            Text(p.name ?? "Name this person")
                .font(.system(size: 13, weight: p.name == nil ? .regular : .medium))
                .foregroundStyle(p.name == nil ? Color.black.opacity(0.35) : Color.black)
                .lineLimit(1)
            Text(p.photos ?? 0 > 0 ? "\(p.clips) clips · \(p.photos!) photos" : "\(p.faces) faces · \(p.clips) clips")
                .font(.system(size: 10).monospacedDigit()).foregroundStyle(.tertiary).lineLimit(1).minimumScaleFactor(0.8)
        }
        .frame(maxWidth: .infinity)
        .contentShape(Rectangle())
        .onTapGesture {
            if selecting {
                if let i = selection.firstIndex(of: p.id) { selection.remove(at: i) } else { selection.append(p.id) }
            } else {
                app.search.show(p)
                dismiss()
            }
        }
        .contextMenu {
            if !selecting {
                Button(p.name == nil ? "Name…" : "Rename…", systemImage: "pencil") {
                    draft = p.name ?? ""
                    renaming = p
                }
                Button("Merge with…", systemImage: "person.2") {
                    selection = [p.id]
                    selecting = true
                }
                Button("Show Faces", systemImage: "person.crop.square.on.square.angled") { faces = p }
                if p.hidden == true {
                    Button("Show in People", systemImage: "eye") { Task { await hide([p.id], false) } }
                } else {
                    Button("Hide", systemImage: "eye.slash") { Task { await hide([p.id], true) } }
                }
            }
        } preview: {
            // The preview is its own hierarchy: it doesn't inherit the environment.
            FaceImage(path: p.face).frame(width: 200, height: 200).environment(app)
        }
        .accessibilityLabel(p.name ?? "Unnamed person, \(p.clips) clips")
    }

    private func rename(_ p: Person, _ name: String) async {
        renaming = nil
        let body = try? JSONSerialization.data(withJSONObject: ["id": p.id, "name": name.trimmingCharacters(in: .whitespaces)])
        await edit("api/people/name", body)
    }

    /// Strangers, guests: out of the list (still searchable by name).
    /// One request for any number of them.
    private func hide(_ ids: [String], _ hidden: Bool) async {
        guard !ids.isEmpty else { return }
        let body = try? JSONSerialization.data(withJSONObject: ["ids": ids, "hidden": hidden])
        await edit("api/people/hide", body)
        if selecting { selection = []; selecting = false }
    }

    private func merge() async {
        let body = try? JSONSerialization.data(withJSONObject: ["ids": selection])
        await edit("api/people/merge", body)
        selection = []
        selecting = false
    }

    private func edit(_ path: String, _ body: Data?) async {
        busy = true
        defer { busy = false }
        let code = (try? await app.post(path, body: body ?? Data(), timeout: 30))?.1
        if code != 200 { failed = code == 503 ? "The Mac can't reach the people file (is the NAS on?)." : "The Mac didn't take the change." }
        await app.search.loadPeople(hidden: showHidden)
    }
}

/// A group's faces, each with "Not this person" for the ones that aren't them.
struct FacesSheet: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    let person: Person
    struct Face: Identifiable { let path: String; let key: String; var id: String { key } }
    @State private var faces: [Face] = []
    @State private var removed = Set<String>()
    @State private var loaded = false
    @State private var appearQueue = AppearQueue()

    private let columns = Array(repeating: GridItem(.flexible(), spacing: 12, alignment: .top), count: 3)

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .firstTextBaseline) {
                Text(person.name ?? "Unnamed person").font(.system(size: 20, weight: .light))
                Text("\(person.faces) faces").font(.system(size: 12)).foregroundStyle(.tertiary)
                Spacer()
                Button("Done") { dismiss() }.font(.system(size: 14, weight: .medium)).foregroundStyle(.black)
            }
            .buttonStyle(.plain)
            .padding(.horizontal, 20).padding(.top, 24).padding(.bottom, 4)
            Text("Faces from different clips. Take out any that aren't \(person.name ?? "this person").")
                .font(.system(size: 12)).foregroundStyle(.secondary)
                .padding(.horizontal, 20).padding(.bottom, 14)
            ScrollView {
                if !loaded { ProgressView().frame(maxWidth: .infinity).padding(.top, 40) }
                LazyVGrid(columns: columns, spacing: 18) {
                    ForEach(Array(faces.enumerated()), id: \.element.id) { i, f in
                        let gone = removed.contains(f.key)
                        VStack(spacing: 6) {
                            FaceImage(path: f.path)
                                .frame(width: 84, height: 84)
                                .clipShape(Circle())
                                .overlay(Circle().stroke(Color.black.opacity(0.06), lineWidth: 1))
                                .opacity(gone ? 0.3 : 1)
                            Button(gone ? "Taken out" : "Not this person") { Task { await notThem(f.key) } }
                                .font(.system(size: 11))
                                .foregroundStyle(gone ? Color.black.opacity(0.35) : Color.black.opacity(0.55))
                                .buttonStyle(.plain)
                                .disabled(gone)
                        }
                        .animation(.easeOut(duration: 0.25), value: gone)
                        .appearIn(id: f.key, row: i / 3, queue: appearQueue)
                    }
                }
                .padding(.horizontal, 20).padding(.bottom, 28)
            }
        }
        .background(Color.white)
        .task { await load() }
    }

    /// Up to 30 faces, one per clip first (the varied look), then more from the same clips.
    private func load() async {
        defer { loaded = true }
        guard let (data, _) = try? await app.get("api/person", query: [URLQueryItem(name: "id", value: person.id)]),
              let r = try? JSONDecoder().decode(PersonFaces.self, from: data) else {
            faces = person.samples.map { Face(path: $0, key: faceKey($0)) }
            return
        }
        let lists = r.faces.keys.sorted().map { k in r.faces[k]!.sorted { ($0.good ?? false) && !($1.good ?? false) } }
        var out: [Face] = [], seen = Set<String>()
        for round in 0..<12 {
            for l in lists where round < l.count && out.count < 30 {
                if seen.insert(l[round].key).inserted { out.append(Face(path: l[round].face, key: l[round].key)) }
            }
        }
        // The group's picture leads.
        let lead = faceKey(person.face)
        if let i = out.firstIndex(where: { $0.key == lead }) { out.insert(out.remove(at: i), at: 0) }
        faces = out
    }

    /// The key /api/person gives a clip's face: its path after /face/ (a photo's face keeps its whole path).
    private func faceKey(_ path: String) -> String {
        path.hasPrefix("/face/") ? String(path.dropFirst("/face/".count)) : path
    }

    private func notThem(_ key: String) async {
        // The engine matches the face on its decoded folder name.
        let face = key.removingPercentEncoding ?? key
        let body = try? JSONSerialization.data(withJSONObject: ["face": face, "id": person.id])
        if let (_, code) = try? await app.post("api/people/split", body: body ?? Data(), timeout: 30), code == 200 {
            removed.insert(key)
        }
    }
}

/// A round face picture from the Mac, through the thumbnail cache.
struct FaceImage: View {
    @Environment(AppModel.self) private var app
    let path: String
    @State private var image: UIImage?

    var body: some View {
        Color(white: 0.94)
            .overlay {
                if let image { Image(uiImage: image).resizable().scaledToFill().transition(.opacity) }
            }
            .onAppear { if image == nil { image = Thumbs.cached(path) } }
            .task(id: path) {
                guard image == nil, let img = await Thumbs.load(path, app: app) else { return }
                withAnimation(.easeOut(duration: 0.3)) { image = img }
            }
    }
}

// MARK: - A person's page

/// What's open on a person's page (their clips, with their chip under the search field):
/// Merge with…, Merged…, and the People list again after Hide person. Shared, so a sheet
/// outlives the chip that opened it (Hide person takes the chip away).
@MainActor @Observable
final class PersonPage {
    static let shared = PersonPage()
    var picking: PersonRef?     // Merge with…
    var merged: PersonRef?      // Merged…
    var showList = false        // People, after Hide person
    var busy = false
    var failed: String?
    /// Seeing one merged group alone: the person to go back to (with Merged… open again).
    var back: PersonRef?

    private func post(_ path: String, _ body: [String: Any], app: AppModel, timeout: TimeInterval = 30) async -> Data? {
        let data = try? JSONSerialization.data(withJSONObject: body)
        guard let (out, code) = try? await app.post(path, body: data ?? Data(), timeout: timeout), code == 200 else {
            failed = "The Mac didn't take the change."
            return nil
        }
        return out
    }

    /// Out of People (still searchable by name), then back to the list.
    func hide(_ p: PersonRef, app: AppModel) async {
        busy = true
        defer { busy = false }
        guard await post("api/people/hide", ["ids": [p.id], "hidden": true], app: app) != nil else { return }
        app.search.clearAll()
        await app.search.loadPeople()
        showList = true
    }

    /// Pool them with the person picked, then show whoever was kept.
    func merge(_ p: PersonRef, with other: Person, app: AppModel) async {
        busy = true
        defer { busy = false }
        guard let data = await post("api/people/merge", ["ids": [other.id, p.id]], app: app) else { return }
        let raw = (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["id"]
        let kept = (raw as? String) ?? (raw as? Int).map(String.init) ?? other.id
        await app.search.loadPeople()
        if let k = app.search.people.first(where: { $0.id == kept }) {
            app.search.show(k)
        } else {
            let base = kept == other.id ? PersonRef(other) : p
            app.search.filters.person = PersonRef(id: kept, name: base.name ?? other.name ?? p.name, face: base.face)
        }
    }

    /// One merged group's clips and photos alone; its chip leads back to `from`.
    func open(_ g: MergedGroup, from person: PersonRef, app: AppModel) {
        back = person
        merged = nil
        app.search.filters.person = PersonRef(id: g.id, name: g.name, face: g.face ?? "", group: true)
    }

    /// From a group's clips: the person again, with their Merged… list open.
    func goBack(app: AppModel) {
        guard let p = back else { app.search.filters.person = nil; return }
        back = nil
        app.search.filters.person = p
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) { self.merged = p }
    }
}

/// The person chip on their page: tap drops it (as before); press and hold for the person's
/// actions. A merged group's chip goes back to the person.
struct PersonChipMenu: View {
    @Environment(AppModel.self) private var app
    let person: PersonRef
    private var page: PersonPage { .shared }

    var body: some View {
        HStack(spacing: 6) {
            Menu {
                if person.group {
                    if let b = page.back {
                        Button("Back to \(b.title)", systemImage: "chevron.left") { page.goBack(app: app) }
                    }
                    Button("Remove from Search", systemImage: "xmark") { remove() }
                } else {
                    Button("Merge with…", systemImage: "person.2") { page.picking = person }
                    Button("Merged…", systemImage: "arrow.triangle.branch") { page.merged = person }
                    Button("Hide Person", systemImage: "eye.slash") { Task { await page.hide(person, app: app) } }
                    Divider()
                    Button("Remove from Search", systemImage: "xmark") { remove() }
                }
            } label: {
                PersonChip(person: person)
            } primaryAction: {
                if person.group && page.back != nil { page.goBack(app: app) } else { remove() }
            }
            .disabled(page.busy)
            .accessibilityLabel(person.group ? "\(person.title), back" : "\(person.title), remove")
            .accessibilityHint("Hold for more")
            if page.busy { ProgressView().controlSize(.small) }
        }
    }

    private func remove() {
        if person.group { page.back = nil }
        app.search.filters.person = nil
    }
}

extension View {
    /// The sheets of a person's page; on the view that holds their chip.
    func personPage() -> some View { modifier(PersonPageSheets()) }
}

private struct PersonPageSheets: ViewModifier {
    @Environment(AppModel.self) private var app

    func body(content: Content) -> some View {
        @Bindable var page = PersonPage.shared
        content
            .sheet(item: $page.picking) { p in
                MergePicker(current: p) { other in Task { await page.merge(p, with: other, app: app) } }
                    .environment(app)
                    .presentationDetents([.large])
                    .presentationDragIndicator(.visible)
            }
            .sheet(item: $page.merged) { p in
                MergedSheet(person: p)
                    .environment(app)
                    .presentationDetents([.medium, .large])
                    .presentationDragIndicator(.visible)
            }
            .sheet(isPresented: $page.showList) {
                PeopleView()
                    .environment(app)
                    .presentationDetents([.large])
                    .presentationDragIndicator(.visible)
            }
            .alert("Couldn't save", isPresented: Binding(get: { page.failed != nil }, set: { if !$0 { page.failed = nil } })) {
                Button("OK", role: .cancel) {}
            } message: { Text(page.failed ?? "") }
    }
}

extension PersonRef: Identifiable {}

/// "Merge with…": pick who they really are, by name or by face.
struct MergePicker: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    let current: PersonRef
    let onPick: (Person) -> Void
    @State private var filter = ""
    @FocusState private var focused: Bool

    var body: some View {
        let list = Array(Person.matching(filter, in: app.search.people).filter { $0.id != current.id }.prefix(200))
        VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .firstTextBaseline) {
                Text("Merge with…").font(.system(size: 20, weight: .light))
                Spacer()
                Button("Cancel") { dismiss() }.font(.system(size: 14)).foregroundStyle(.secondary)
            }
            .buttonStyle(.plain)
            .padding(.horizontal, 20).padding(.top, 24).padding(.bottom, 4)
            Text("Who is \(current.name ?? "this person") really? Their faces become one person.")
                .font(.system(size: 12)).foregroundStyle(.secondary)
                .padding(.horizontal, 20).padding(.bottom, 12)
            HStack(spacing: 6) {
                Image(systemName: "magnifyingglass").font(.system(size: 13)).foregroundStyle(.tertiary)
                TextField("Name", text: $filter)
                    .font(.system(size: 15))
                    .focused($focused)
                    .autocorrectionDisabled()
                    .textInputAutocapitalization(.never)
                    .submitLabel(.done)
                    .onSubmit { if let first = list.first { pick(first) } }
            }
            .padding(.horizontal, 10).padding(.vertical, 8)
            .background(RoundedRectangle(cornerRadius: 9).fill(Color.black.opacity(0.04)))
            .padding(.horizontal, 20).padding(.bottom, 8)
            ScrollView {
                if !app.search.peopleLoaded { ProgressView().frame(maxWidth: .infinity).padding(.top, 40) }
                LazyVStack(alignment: .leading, spacing: 0) {
                    ForEach(list) { p in
                        Button { pick(p) } label: {
                            HStack(spacing: 12) {
                                FaceImage(path: p.face)
                                    .frame(width: 44, height: 44)
                                    .clipShape(Circle())
                                    .overlay(Circle().stroke(Color.black.opacity(0.06), lineWidth: 1))
                                VStack(alignment: .leading, spacing: 2) {
                                    Text(p.name ?? "Unnamed")
                                        .font(.system(size: 15, weight: p.name == nil ? .regular : .medium))
                                        .foregroundStyle(p.name == nil ? Color.black.opacity(0.35) : Color.black)
                                    Text(p.photos ?? 0 > 0 ? "\(p.clips) clips · \(p.photos!) photos" : "\(p.clips) clips")
                                        .font(.system(size: 11).monospacedDigit()).foregroundStyle(.tertiary)
                                }
                                Spacer()
                            }
                            .padding(.horizontal, 20).padding(.vertical, 6)
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                    }
                }
                .padding(.bottom, 28)
            }
            .scrollDismissesKeyboard(.immediately)
        }
        .background(Color.white)
        .task { await app.search.loadPeople() }
    }

    private func pick(_ p: Person) {
        onPick(p)
        dismiss()
    }
}

/// A group merged into someone (/api/people/merged).
struct MergedGroup: Decodable, Identifiable {
    let id: String
    let name: String?
    let faces: Int
    let face: String?
}

/// "Merged…": the groups merged into this person, each with its own face, to undo a wrong
/// merge (the group gets its faces back as a person of its own). Tap one to see its clips alone.
struct MergedSheet: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss
    let person: PersonRef
    @State private var groups: [MergedGroup] = []
    @State private var loaded = false
    @State private var working: String?
    @State private var failed = false
    private struct Response: Decodable { let groups: [MergedGroup] }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .firstTextBaseline) {
                Text("Merged into \(person.name ?? "this person")").font(.system(size: 20, weight: .light)).lineLimit(1)
                Spacer()
                Button("Done") { dismiss() }.font(.system(size: 14, weight: .medium)).foregroundStyle(.black)
            }
            .buttonStyle(.plain)
            .padding(.horizontal, 20).padding(.top, 24).padding(.bottom, 4)
            Text("Unmerge a group that isn't them: it becomes its own person again, with its faces. Tap one to see its clips alone.")
                .font(.system(size: 12)).foregroundStyle(.secondary)
                .padding(.horizontal, 20).padding(.bottom, 14)
            ScrollView {
                if !loaded {
                    ProgressView().frame(maxWidth: .infinity).padding(.top, 40)
                } else if groups.isEmpty {
                    Text("Nothing was merged into this person.")
                        .font(.system(size: 13)).foregroundStyle(.secondary)
                        .frame(maxWidth: .infinity).padding(.top, 30)
                }
                LazyVStack(alignment: .leading, spacing: 0) {
                    ForEach(groups) { g in row(g) }
                }
                .padding(.bottom, 28)
            }
        }
        .background(Color.white)
        .task { await load() }
        .alert("Couldn't unmerge", isPresented: $failed) {
            Button("OK", role: .cancel) {}
        } message: { Text("The Mac didn't take the change.") }
    }

    private func row(_ g: MergedGroup) -> some View {
        HStack(spacing: 12) {
            Button { PersonPage.shared.open(g, from: person, app: app) } label: {
                HStack(spacing: 12) {
                    Group {
                        if let f = g.face { FaceImage(path: f) } else { Color(white: 0.94) }
                    }
                    .frame(width: 48, height: 48)
                    .clipShape(Circle())
                    .overlay(Circle().stroke(Color.black.opacity(0.06), lineWidth: 1))
                    VStack(alignment: .leading, spacing: 2) {
                        Text(g.name ?? "Group \(g.id)")
                            .font(.system(size: 15, weight: g.name == nil ? .regular : .medium))
                            .foregroundStyle(.black).lineLimit(1)
                        Text(g.faces > 0 ? "\(g.faces) faces · see only this group" : "See only this group")
                            .font(.system(size: 11).monospacedDigit()).foregroundStyle(.tertiary)
                    }
                    Spacer(minLength: 0)
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .disabled(working != nil)
            if working == g.id {
                HStack(spacing: 6) {
                    ProgressView().controlSize(.small)
                    Text("Unmerging…").font(.system(size: 12)).foregroundStyle(.secondary)
                }
            } else {
                Button("Unmerge") { Task { await unmerge(g) } }
                    .font(.system(size: 13, weight: .medium))
                    .foregroundStyle(working == nil ? Color.black : Color.black.opacity(0.25))
                    .padding(.horizontal, 12).padding(.vertical, 6)
                    .background(Capsule().fill(Color.black.opacity(0.05)))
                    .buttonStyle(.plain)
                    .disabled(working != nil)
            }
        }
        .padding(.horizontal, 20).padding(.vertical, 6)
        .animation(.easeOut(duration: 0.2), value: working)
    }

    private func load() async {
        defer { loaded = true }
        guard let (data, _) = try? await app.get("api/people/merged", query: [URLQueryItem(name: "id", value: person.id)]),
              let r = try? JSONDecoder().decode(Response.self, from: data) else { return }
        groups = r.groups
    }

    /// The Mac matches the faces again (a few seconds), then the person's clips are searched again.
    private func unmerge(_ g: MergedGroup) async {
        working = g.id
        defer { working = nil }
        let body = try? JSONSerialization.data(withJSONObject: ["ids": [g.id]])
        guard let (_, code) = try? await app.post("api/people/unmerge", body: body ?? Data(), timeout: 120), code == 200 else {
            failed = true
            return
        }
        withAnimation(.easeOut(duration: 0.25)) { groups.removeAll { $0.id == g.id } }
        await app.search.loadPeople()
        if app.search.filters.person?.id == person.id { app.search.search() }
    }
}

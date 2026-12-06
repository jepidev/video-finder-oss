import AVFoundation
import SwiftUI

/// Pairing: pick a Mac found on the network and type the code it shows, scan its QR code, or
/// (away from home) type its Tailscale address and code.
struct ConnectView: View {
    @Environment(AppModel.self) private var app
    @State private var chosen: Discovery.Found?
    @State private var code = ""
    @State private var error: String?
    @State private var busy = false
    @State private var scanning = false
    @FocusState private var codeFocused: Bool
    @State private var typing = false        // the "type the address" form is open
    @State private var address = ""
    @State private var typedCode = ""

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                Text("Video Finder")
                    .font(.system(size: 30, weight: .light))
                    .padding(.top, 56)
                Text("Search and watch your footage from the Mac.")
                    .font(.system(size: 14)).foregroundStyle(.secondary)
                    .padding(.top, 4)

                header("Macs on this network").padding(.top, 36)
                let found = app.discovery.found
                if found.isEmpty {
                    HStack(spacing: 10) {
                        ProgressView().controlSize(.small)
                        Text("Looking for Macs sharing Video Finder…")
                            .font(.system(size: 14)).foregroundStyle(.secondary)
                    }
                    .padding(.vertical, 12)
                } else {
                    VStack(spacing: 6) {
                        ForEach(found) { f in
                            Button {
                                chosen = f
                                error = nil
                                codeFocused = true
                            } label: {
                                HStack {
                                    Image(systemName: "desktopcomputer").foregroundStyle(.secondary)
                                    Text(f.name).foregroundStyle(.black)
                                    Spacer()
                                    if chosen == f { Image(systemName: "checkmark").foregroundStyle(.secondary) }
                                }
                                .font(.system(size: 15))
                                .padding(.horizontal, 14).padding(.vertical, 12)
                                .background(Color.black.opacity(chosen == f ? 0.07 : 0.035),
                                            in: RoundedRectangle(cornerRadius: 8))
                            }
                            .buttonStyle(.plain)
                        }
                    }
                }

                if let chosen {
                    header("Pairing code").padding(.top, 28)
                    Text("Shown on \(chosen.name) under Share with iPhone.")
                        .font(.system(size: 13)).foregroundStyle(.secondary).padding(.bottom, 10)
                    HStack {
                        TextField("ABC123", text: $code)
                            .font(.system(size: 26, weight: .light, design: .monospaced))
                            .textInputAutocapitalization(.characters)
                            .autocorrectionDisabled()
                            .focused($codeFocused)
                            .onChange(of: code) {
                                code = String(code.filter { $0.isLetter || $0.isNumber }.prefix(6)).uppercased()
                                if code.count == 6 { submit(chosen) }
                            }
                            .onSubmit { submit(chosen) }
                        if busy { ProgressView().controlSize(.small) }
                    }
                    .padding(.horizontal, 14).padding(.vertical, 10)
                    .background(Color.black.opacity(0.035), in: RoundedRectangle(cornerRadius: 8))
                }
                if let error {
                    Text(error).font(.system(size: 13)).foregroundStyle(.red.opacity(0.8)).padding(.top, 10)
                }

                header("Or").padding(.top, 28)
                Button {
                    scanning = true
                } label: {
                    Label("Scan the QR Code", systemImage: "qrcode.viewfinder")
                        .font(.system(size: 15))
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 12)
                        .background(Color.black.opacity(0.035), in: RoundedRectangle(cornerRadius: 8))
                        .foregroundStyle(.black)
                }
                .buttonStyle(.plain)

                // Away from home Bonjour finds nothing: the Mac's Tailscale address (Share with
                // iPhone in the Mac's Settings shows it) and its code do the same job.
                Button {
                    withAnimation(.easeOut(duration: 0.25)) { typing.toggle() }
                } label: {
                    Label("Type the Mac's Address", systemImage: "keyboard")
                        .font(.system(size: 15))
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 12)
                        .background(Color.black.opacity(0.035), in: RoundedRectangle(cornerRadius: 8))
                        .foregroundStyle(.black)
                }
                .buttonStyle(.plain)
                .padding(.top, 8)
                if typing {
                    VStack(alignment: .leading, spacing: 8) {
                        Text("Away from home, use its Tailscale address (100.x.x.x), shown on the Mac under Share with iPhone.")
                            .font(.system(size: 13)).foregroundStyle(.secondary)
                        TextField("100.x.y.z", text: $address)
                            .keyboardType(.numbersAndPunctuation)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                            .font(.system(size: 17, design: .monospaced))
                            .padding(.horizontal, 14).padding(.vertical, 10)
                            .background(Color.black.opacity(0.035), in: RoundedRectangle(cornerRadius: 8))
                        TextField("Pairing code (ABC123)", text: $typedCode)
                            .textInputAutocapitalization(.characters)
                            .autocorrectionDisabled()
                            .font(.system(size: 17, design: .monospaced))
                            .padding(.horizontal, 14).padding(.vertical, 10)
                            .background(Color.black.opacity(0.035), in: RoundedRectangle(cornerRadius: 8))
                            .onSubmit(submitTyped)
                        Button(action: submitTyped) {
                            HStack {
                                Text("Pair")
                                if busy { ProgressView().controlSize(.small) }
                            }
                            .font(.system(size: 15, weight: .medium))
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 12)
                            .background(Color.black.opacity(0.08), in: RoundedRectangle(cornerRadius: 8))
                            .foregroundStyle(.black)
                        }
                        .buttonStyle(.plain)
                        .disabled(address.isEmpty || typedCode.isEmpty || busy)
                    }
                    .padding(.top, 12)
                    .transition(.opacity)
                }
            }
            .padding(.horizontal, 24)
            .padding(.bottom, 40)
        }
        .scrollDismissesKeyboard(.interactively)
        .background(Color.white)
        .sheet(isPresented: $scanning) {
            QRScannerSheet { url in
                scanning = false
                if Pairing(url: url) != nil { app.open(url) } else { error = "That QR code isn't a Video Finder pairing code." }
            }
        }
    }

    private func submitTyped() {
        guard !address.isEmpty, !typedCode.isEmpty, !busy else { return }
        busy = true
        error = nil
        Task {
            error = await app.pair(address: address, code: typedCode)
            busy = false
        }
    }

    private func submit(_ f: Discovery.Found) {
        guard code.count == 6, !busy else { return }
        busy = true
        error = nil
        Task {
            error = await app.pair(found: f, code: code)
            busy = false
        }
    }

    private func header(_ title: String) -> some View {
        HStack(spacing: 10) {
            Text(title).font(.system(size: 11, weight: .semibold)).foregroundStyle(.tertiary).textCase(.uppercase)
            Rectangle().fill(Color.black.opacity(0.08)).frame(height: 1)
        }
        .padding(.bottom, 12)
    }
}

/// The camera, looking for a videofinder-phone:// QR code.
struct QRScannerSheet: View {
    let found: (URL) -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var denied = false

    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()
            if denied || !QRScanner.available {
                Text(denied ? "Camera access is off. Turn it on in Settings › Video Finder."
                            : "No camera available.")
                    .font(.system(size: 15)).foregroundStyle(.white.opacity(0.8))
                    .multilineTextAlignment(.center).padding(40)
            } else {
                QRScanner(found: found).ignoresSafeArea()
                RoundedRectangle(cornerRadius: 18).stroke(.white.opacity(0.7), lineWidth: 2)
                    .frame(width: 240, height: 240)
            }
            VStack {
                HStack {
                    Spacer()
                    Button("Cancel") { dismiss() }.foregroundStyle(.white).padding()
                }
                Spacer()
                Text("Point at the QR code on your Mac").font(.system(size: 14)).foregroundStyle(.white.opacity(0.8))
                    .padding(.bottom, 40)
            }
        }
        .task {
            if AVCaptureDevice.authorizationStatus(for: .video) == .notDetermined {
                denied = !(await AVCaptureDevice.requestAccess(for: .video))
            } else {
                denied = AVCaptureDevice.authorizationStatus(for: .video) != .authorized
            }
        }
    }
}

struct QRScanner: UIViewRepresentable {
    let found: (URL) -> Void
    static var available: Bool { AVCaptureDevice.default(for: .video) != nil }

    func makeCoordinator() -> Coordinator { Coordinator(found: found) }

    func makeUIView(context: Context) -> PreviewView {
        let v = PreviewView()
        let session = AVCaptureSession()
        if let dev = AVCaptureDevice.default(for: .video), let input = try? AVCaptureDeviceInput(device: dev),
           session.canAddInput(input) {
            session.addInput(input)
            let out = AVCaptureMetadataOutput()
            if session.canAddOutput(out) {
                session.addOutput(out)
                out.setMetadataObjectsDelegate(context.coordinator, queue: .main)
                out.metadataObjectTypes = [.qr]
            }
        }
        v.previewLayer.session = session
        v.previewLayer.videoGravity = .resizeAspectFill
        context.coordinator.session = session
        DispatchQueue.global(qos: .userInitiated).async { session.startRunning() }
        return v
    }

    func updateUIView(_ v: PreviewView, context: Context) {}

    static func dismantleUIView(_ v: PreviewView, coordinator: Coordinator) {
        let s = coordinator.session
        DispatchQueue.global(qos: .userInitiated).async { s?.stopRunning() }
    }

    final class PreviewView: UIView {
        override class var layerClass: AnyClass { AVCaptureVideoPreviewLayer.self }
        var previewLayer: AVCaptureVideoPreviewLayer { layer as! AVCaptureVideoPreviewLayer }
    }

    final class Coordinator: NSObject, AVCaptureMetadataOutputObjectsDelegate {
        let found: (URL) -> Void
        var session: AVCaptureSession?
        private var done = false
        init(found: @escaping (URL) -> Void) { self.found = found }

        func metadataOutput(_ output: AVCaptureMetadataOutput, didOutput objects: [AVMetadataObject],
                            from connection: AVCaptureConnection) {
            guard !done, let s = (objects.first as? AVMetadataMachineReadableCodeObject)?.stringValue,
                  let url = URL(string: s), url.scheme == "videofinder-phone" else { return }
            done = true
            UINotificationFeedbackGenerator().notificationOccurred(.success)
            found(url)
        }
    }
}

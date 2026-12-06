// A place name -> where it is (Apple's geocoder, the same one Maps uses).
// Usage: geocode "Paris"   -> {"lat": 48.86, "lon": 2.35, "radius": 12000, "name": "Paris, France"}
// kind: "place", "region" (a province, a state) or "country". radius: metres the place covers (a city, a region, a country), when Apple says.
import CoreLocation
import Foundation

let query = CommandLine.arguments.dropFirst().joined(separator: " ")
var finished = false
CLGeocoder().geocodeAddressString(query) { marks, _ in
    if let p = marks?.first, let loc = p.location {
        var out: [String: Any] = ["lat": loc.coordinate.latitude, "lon": loc.coordinate.longitude]
        if let r = p.region as? CLCircularRegion { out["radius"] = r.radius }
        // A whole country or province ("France", "Quebec") is matched by where each photo is, not a circle.
        out["kind"] = p.locality != nil || p.subLocality != nil ? "place" : (p.administrativeArea != nil ? "region" : "country")
        out["name"] = [p.locality ?? p.name, p.administrativeArea, p.country].compactMap { $0 }.joined(separator: ", ")
        print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
    }
    finished = true
}
// The answer comes on the main run loop: keep it turning until then (15 s at most).
let deadline = Date().addingTimeInterval(15)
while !finished && Date() < deadline { RunLoop.main.run(until: Date().addingTimeInterval(0.1)) }

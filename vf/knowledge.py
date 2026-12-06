"""What the search knows about cameras: "drone" means footage from a drone, "360" a 360 camera,
"action cam" an action camera, "dad cam" / "camcorder" old camcorder footage (.MTS files). The model name says it when it can (DJI Mini 5 Pro, Mavic, Osmo
Action); older DJI files only say "DJI", so the file name (DJI_0123.MP4) or a "drone" folder
tells a drone from a DJI action camera.

kind_filter(q) -> ([test(item) -> bool], q without those words); an item is a clip or a photo
(dicts with "camera", "path" or "folder"/"name", and for clips "preview"/"lens360")."""
import re
from pathlib import Path

DRONE_MODEL = re.compile(r"mini\s*\d|mavic|\bair\s*\d|phantom|avata|inspire|\bfc\d{3,4}\b", re.I)
OLD_DJI_FILE = re.compile(r"^DJI_\d{4}\.(mp4|mov|jpe?g|dng)$", re.I)  # drones before 2023; Osmo cams use dates
CAMCORDER_MODEL = re.compile(r"handycam|\bhdr-|\bhc-v|vixia|legria|camcorder", re.I)
ACTION_MODEL = re.compile(r"osmo\s*action|osmoaction|osmo\s*nano|gopro|\bhero\s*\d", re.I)


def _path(it) -> str:
    return it.get("path") or str(Path(it.get("folder") or "") / (it.get("name") or ""))


def is_drone(it) -> bool:
    cam = it.get("camera") or ""
    if DRONE_MODEL.search(cam):
        return True
    p = _path(it)
    if "/drone" in p.lower():  # "…/drone/videos/", "2022-01-01/drone/"
        return True
    return (cam in ("", "DJI")) and bool(OLD_DJI_FILE.match(Path(p).name))


def is_360(it) -> bool:
    cam = it.get("camera") or ""
    return bool(it.get("preview") or it.get("lens360")) or cam.lower().startswith("insta360") \
        or Path(_path(it)).suffix.lower() in (".insv", ".insp")


def is_dadcam(it) -> bool:
    """Camcorder footage: AVCHD files (.MTS / .M2TS) or a camcorder model."""
    return Path(_path(it)).suffix.lower() in (".mts", ".m2ts") or bool(CAMCORDER_MODEL.search(it.get("camera") or ""))


def is_action(it) -> bool:
    return bool(ACTION_MODEL.search(it.get("camera") or ""))


# Words -> the kind of camera. Whole words only; French too.
KINDS = [
    (re.compile(r"\b(?:drones?|aerials?|aerial (?:shots?|views?|footage)|vues? a[ée]riennes?|par drone)\b", re.I), is_drone),
    (re.compile(r"(?<![\w-])360(?:°| degrees?| videos?| footage| cam(?:era)?s?)?(?![\w-])", re.I), is_360),
    (re.compile(r"\b(?:action ?cam(?:era)?s?|cam[ée]ras? d'action)\b", re.I), is_action),
    (re.compile(r"\b(?:dad ?cams?|camcorders?|cam[ée]scopes?|home ?videos?|handycams?)\b", re.I), is_dadcam),
]


def kind_filter(q: str):
    tests, rest = [], q
    for rx, test in KINDS:
        m = rx.search(rest)
        if m:
            tests.append(test)
            rest = re.sub(r"\s+", " ", rest[:m.start()] + " " + rest[m.end():]).strip()
    if not tests:
        return None, q
    # "drone footage from …" -> "…"; "in" / "en" stay: "drone in Gaspésie" is a place (vf/places)
    # and "drone in 2019" a date (vf/dates), both read with it.
    rest = re.sub(r"^(?:from|by|with|shot|footage|clips?|videos?|de|du|des|filmé)\s+|\s+(?:in|from|by|with|de|du|en)$",
                  "", rest, flags=re.I).strip()
    return tests, rest

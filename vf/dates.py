"""Turn vague date words in a search into a real date range, and return what's left to search visually.

  "walking in the park last summer" -> ("walking in the park", 2026-06-01..2026-08-31)
  "noël 2024", "early 2025", "between march and june 2025", "a few months ago", "before 2020" ...

Rules, not AI: instant, offline, and predictable. English + French.
"""
import calendar
import re
from datetime import date, timedelta

MONTHS = {
    "january": 1, "jan": 1, "janvier": 1, "february": 2, "feb": 2, "fevrier": 2, "février": 2,
    "march": 3, "mar": 3, "mars": 3, "april": 4, "apr": 4, "avril": 4, "may": 5, "mai": 5,
    "june": 6, "jun": 6, "juin": 6, "july": 7, "jul": 7, "juillet": 7, "august": 8, "aug": 8, "aout": 8, "août": 8,
    "september": 9, "sept": 9, "sep": 9, "septembre": 9, "october": 10, "oct": 10, "octobre": 10,
    "november": 11, "nov": 11, "novembre": 11, "december": 12, "dec": 12, "decembre": 12, "décembre": 12,
}
SEASONS = {
    "spring": "spring", "printemps": "spring", "summer": "summer", "été": "summer", "ete": "summer",
    "fall": "fall", "autumn": "fall", "automne": "fall", "winter": "winter", "hiver": "winter",
}
HOLIDAYS = {
    "christmas": "christmas", "xmas": "christmas", "noël": "christmas", "noel": "christmas",
    "new year": "newyear", "new years": "newyear", "new year's": "newyear", "jour de l'an": "newyear",
    "holidays": "holidays", "the holidays": "holidays", "les fêtes": "holidays", "les fetes": "holidays",
    "halloween": "halloween", "valentine's day": "valentine", "valentines": "valentine",
    "saint-valentin": "valentine", "st-jean": "stjean", "saint-jean": "stjean",
    "canada day": "canadaday", "fête du canada": "canadaday",
}


def _month_range(y, m):
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def _span(kind, name, y):
    """Date range of a named period in year y."""
    if kind == "year":
        return date(y, 1, 1), date(y, 12, 31)
    if kind == "month":
        return _month_range(y, name)
    if kind == "season":
        if name == "winter":  # winter 2025 = Dec 2024 .. Feb 2025
            return date(y - 1, 12, 1), date(y, 2, calendar.monthrange(y, 2)[1])
        m0 = {"spring": 3, "summer": 6, "fall": 9}[name]
        return date(y, m0, 1), _month_range(y, m0 + 2)[1]
    return {
        "christmas": (date(y, 12, 18), date(y, 12, 31)),
        "newyear": (date(y - 1, 12, 28), date(y, 1, 4)),
        "holidays": (date(y, 12, 15), date(y + 1, 1, 6)),
        "halloween": (date(y, 10, 24), date(y, 11, 1)),
        "valentine": (date(y, 2, 10), date(y, 2, 16)),
        "stjean": (date(y, 6, 20), date(y, 6, 26)),
        "canadaday": (date(y, 6, 28), date(y, 7, 3)),
    }[name]


def _resolve(kind, name, year, rel, today):
    if year is not None:
        return _span(kind, name, year)
    y = today.year
    if rel == "this":
        return _span(kind, name, y)
    if rel == "last":  # most recent one that is already over
        while _span(kind, name, y)[1] >= today:
            y -= 1
        return _span(kind, name, y)
    if rel == "next":
        while _span(kind, name, y)[0] <= today:
            y += 1
        return _span(kind, name, y)
    while _span(kind, name, y)[0] > today:  # bare "summer": the latest one that has started
        y -= 1
    return _span(kind, name, y)


YEARLY_REF = 2000  # a leap year: a range worked out there, then kept as month/day only


class Yearly(tuple):
    """("yearly", (month, day), (month, day)): the same stretch every year (it can wrap past New
    Year: winter, the holidays). .latest is the most recent one, for "before fall" and the like."""
    def __new__(cls, ref, kind, name, part, today):
        a, b = ref
        t = super().__new__(cls, ("yearly", (a.month, a.day), (b.month, b.day)))
        latest = _resolve(kind, name, None, None, today)
        t.latest = _part(latest, PART_WORDS[part.lower()]) if part else latest
        t.label = f"every {(part.lower() + ' ') if part else ''}{name if kind != 'month' else calendar.month_name[name]}"
        return t


def _concrete(rng):
    return rng.latest if isinstance(rng, Yearly) else rng


def _part(rng, which):
    """early / mid / late = first, middle, last third of a range."""
    a, b = rng
    third = (b - a) / 3
    if which == "early":
        return a, a + third
    if which == "mid":
        return a + third, a + 2 * third
    return b - third, b


WORD = r"[a-zàâçéèêëîïôûùüÿœ'-]+"
NAMES = sorted(list(MONTHS) + list(SEASONS) + list(HOLIDAYS), key=len, reverse=True)
NAME_RE = "|".join(re.escape(n) for n in NAMES)
PART_RE = r"(?:(early|beginning of|start of|début|debut|au début de|mid|middle of|milieu|late|end of|fin|à la fin de)\s+(?:de\s+|d'|du\s+)?(?:l'|la\s+|le\s+)?)?"
REL_RE = r"(?:(last|this|next|l'an dernier|dernier|cet|cette|ce)\s+)?"
PERIOD_RE = re.compile(
    rf"\b{PART_RE}{REL_RE}(?:({NAME_RE})(?:\s+(?:of\s+|de\s+|d')?(\d{{4}}))?|(\d{{4}})|(year|month|week|année|annee|mois|semaine))"
    rf"(?:\s+(dernier|derniere|dernière|passé|passe|prochain))?\b",
    re.I,
)
PART_WORDS = {"early": "early", "beginning of": "early", "start of": "early", "début": "early", "debut": "early",
              "au début de": "early", "mid": "mid", "middle of": "mid", "milieu": "mid", "late": "late",
              "end of": "late", "fin": "late", "à la fin de": "late"}


def _period(m, today):
    part, rel, name, year, bare_year, unit, rel_after = m.groups()
    rel = (rel or "").lower()
    rel = {"cet": "this", "cette": "this", "ce": "this", "dernier": "last"}.get(rel, rel or None)
    if rel_after:
        rel = "next" if rel_after.lower() == "prochain" else "last"
    if bare_year:
        rng = _span("year", None, int(bare_year))
    elif unit:
        u = unit.lower()
        if u in ("year", "année", "annee"):
            y = today.year - (1 if rel == "last" else 0) + (1 if rel == "next" else 0)
            rng = _span("year", None, y)
        elif u in ("month", "mois"):
            first = today.replace(day=1)
            if rel == "last":
                first = (first - timedelta(days=1)).replace(day=1)
            rng = _month_range(first.year, first.month)
        else:
            start = today - timedelta(days=today.weekday())
            if rel == "last":
                start -= timedelta(days=7)
            rng = (start, start + timedelta(days=6))
        if rel is None:  # "year" alone isn't a date
            return None
    else:
        key = name.lower()
        if key in MONTHS:
            kind, nm = "month", MONTHS[key]
        elif key in SEASONS:
            kind, nm = "season", SEASONS[key]
        else:
            kind, nm = "holiday", HOLIDAYS[key]
        # "mar"/"may"/"sep" as normal words: only count them as months with a year or a 'last/this'.
        if kind == "month" and key in ("mar", "may", "sep", "mai") and not (year or rel):
            return None
        if year is None and rel is None:
            # A month, season or holiday without a year: every year's ("drone fall" = every fall).
            ref = _span(kind, nm, YEARLY_REF)
            if part:
                ref = _part(ref, PART_WORDS[part.lower()])
            return Yearly(ref, kind, nm, part, today)
        rng = _resolve(kind, nm, int(year) if year else None, rel, today)
    if part:
        rng = _part(rng, PART_WORDS[part.lower()])
    return rng


AGO_RE = re.compile(
    r"\b(?:(a|an|one|two|three|four|five|six|a few|a couple of|several|un|une|deux|trois|quelques|\d+)\s+)"
    r"(day|week|month|year|jour|semaine|mois|an|année)s?\s+ago\b"
    r"|\bil y a\s+(un|une|deux|trois|quelques|\d+)\s+(jour|semaine|mois|an|année)s?\b",
    re.I,
)
NUM = {"a": 1, "an": 1, "one": 1, "un": 1, "une": 1, "two": 2, "deux": 2, "three": 3, "trois": 3,
       "four": 4, "five": 5, "six": 6, "a couple of": 2, "a few": 3, "quelques": 3, "several": 4}
UNIT_DAYS = {"day": 1, "jour": 1, "week": 7, "semaine": 7, "month": 30, "mois": 30,
             "year": 365, "an": 365, "année": 365}
RECENT_RE = re.compile(r"\b(recently|lately|récemment|recemment|dernièrement|dernierement)\b", re.I)
JOINERS = re.compile(r"\b(between|from|entre|de|du)\s+(.+?)\s+(and|to|until|et|à|a|au)\s+(.+)", re.I)
BEFORE_AFTER = re.compile(r"\b(before|after|since|avant|après|apres|depuis)\s+$", re.I)
FILLER = re.compile(r"\b(in|during|on|at|around|en|pendant|durant|vers|dans|of|the|le|la|les|l')\s*$", re.I)


def _ago(m, today):
    n, unit = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
    n = NUM.get(n.lower(), None) if not n.isdigit() else int(n)
    days = (n or 3) * UNIT_DAYS[unit.lower().rstrip("s")]
    fuzzy = max(days * 0.35, 3)  # "3 months ago" means roughly 2-4 months ago
    center = today - timedelta(days=days)
    return center - timedelta(days=fuzzy), min(center + timedelta(days=fuzzy), today)


MONTH_RE = "|".join(re.escape(n) for n in sorted(MONTHS, key=len, reverse=True))
ORD = r"(?:st|nd|rd|th|er|e)?"
# A specific day: "2025-06-04", "june 4", "june 4th 2025", "4 juin", "le 4 juin 2025".
DAY_RES = [
    (re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b"), lambda m: (int(m[1]), int(m[2]), int(m[3]))),
    (re.compile(rf"\b({MONTH_RE})\.?\s+(\d{{1,2}}){ORD}\b(?:,?\s+(\d{{4}})\b)?", re.I),
     lambda m: (int(m[3]) if m[3] else None, MONTHS[m[1].lower()], int(m[2]))),
    (re.compile(rf"\b(?:le\s+)?(\d{{1,2}}){ORD}\s+(?:of\s+|de\s+)?({MONTH_RE})\b(?:\s+(\d{{4}})\b)?", re.I),
     lambda m: (int(m[3]) if m[3] else None, MONTHS[m[2].lower()], int(m[1]))),
]


def parse(query: str, today: date | None = None):
    """-> (visual_text, when, label). `when` is None, a (start, end) range, ("day", month, day)
    for a day without a year ("June 4" = every June 4 in the library), or ("yearly", (m, d), (m, d))
    for a month, season or holiday without a year ("fall" = every fall)."""
    today = today or date.today()
    q = " " + query.strip() + " "
    ranges = []

    for rx, get in DAY_RES:
        if (m := rx.search(q)):
            y, mo, d = get(m)
            try:
                date(y or 2000, mo, d)
            except ValueError:
                continue
            text = re.sub(r"\s+", " ", FILLER.sub("", q[:m.start()]) + " " + q[m.end():]).strip(" ,.")
            if y:
                return text, (date(y, mo, d), date(y, mo, d)), f"{date(y, mo, d):%b %-d, %Y}"
            return text, ("day", mo, d), f"every {date(2000, mo, d):%b %-d}"

    def cut(m, rng):
        nonlocal q
        before = q[:m.start()]
        mod = BEFORE_AFTER.search(before)
        if mod:  # "before 2020", "since last summer"
            rng = _concrete(rng)
            word = mod.group(1).lower()
            before = before[:mod.start()]
            rng = (date(1900, 1, 1), rng[0] - timedelta(days=1)) if word in ("before", "avant") \
                else (rng[1] + timedelta(days=1) if word in ("after", "après", "apres") else rng[0], today)
        before = FILLER.sub("", before)
        q = before + " " + q[m.end():]
        ranges.append(rng)

    for rx, fn in ((AGO_RE, _ago), (RECENT_RE, lambda m, t: (t - timedelta(days=60), t))):
        while (m := rx.search(q)):
            cut(m, fn(m, today))

    # "between march and june 2025": the year at the end applies to both ends.
    if (j := JOINERS.search(q)):
        a_txt, b_txt = j.group(2), j.group(4)
        b_m = PERIOD_RE.search(b_txt)
        yr = re.search(r"\d{4}", b_txt)
        a_m = PERIOD_RE.search(a_txt if re.search(r"\d{4}", a_txt) or not yr else f"{a_txt} {yr.group()}")
        if a_m and b_m and a_m.start() == 0:
            ra, rb = _period(a_m, today), _period(b_m, today)
            ra, rb = (_concrete(ra), _concrete(rb)) if ra and rb else (ra, rb)
            if ra and rb:
                ranges.append((ra[0], rb[1]))
                q = q[:j.start()] + " " + b_txt[b_m.end():]

    while True:
        found = None
        for m in PERIOD_RE.finditer(q):
            if (rng := _period(m, today)):
                found = (m, rng)
                break
        if not found:
            break
        cut(*found)

    text = re.sub(r"\s+", " ", q).strip(" ,.")
    if not ranges:
        return text, None, ""
    if len(ranges) == 1 and isinstance(ranges[0], Yearly):
        return text, tuple(ranges[0]), ranges[0].label
    ranges = [_concrete(r) for r in ranges]  # with another date, a bare "fall" is the latest one
    start, end = min(r[0] for r in ranges), max(r[1] for r in ranges)
    if len(ranges) > 1:  # "summer 2024 or summer 2025" -> keep both as one wide range for now
        pass
    end = min(end, today) if start <= today else end
    return text, (start, end), _label(start, end)


def _label(a, b):
    if a.year < 1950:
        return f"before {b + timedelta(days=1):%b %-d, %Y}"
    if a.year == b.year:
        return f"{a:%b %-d} – {b:%b %-d, %Y}"
    return f"{a:%b %-d, %Y} – {b:%b %-d, %Y}"

"""Verstoringen per software: doorlooptijd, verstoringsduur, SLA en gemeten downtime.

Puur rekenwerk, geen I/O: Jira en de CMDB zitten in jira.py, de werkmap in
excel.py, de volgorde van de stappen in cli.py.

Een *verstoring* is een issue van een storingstype (Incident in een
servicedesk, Bug in een teamproject) waarvan het veld "Software" een van de
gevraagde software-objecten bevat. Dat veld is een Assets/Insight-objectveld:
Jira geeft het terug als "Naam (CI-1234)", en JQL vindt het **alleen op
objectsleutel** (`cf[12468] = "CI-5103"`). Op naam zoeken geeft zonder
foutmelding 0 resultaten. Daarom wordt elke opgegeven naam eerst in de CMDB
naar zijn CI-sleutel vertaald.

Per verstoring staat bij elk getal de basis: gemeten in een veld, of afgeleid
uit de statusgeschiedenis.

- lead_time         werkdagen, aangemaakt → opgelost (laatste stap naar Done).
                    Afgeleid, dezelfde definitie als het flow-dashboard.
- disruption_h      kalenderuren, begin → opgelost. Begin = het veld
                    "Datum/tijdstip incident" als dat gevuld is, anders het
                    aanmaakmoment (`start_basis`). Afgeleid: de duur van de
                    melding, niet een gemeten uitval.
- sla_resolution_h  uren op de SLA-klok van de servicedesk ("Time to
                    resolution"): eigen kalender, pauzeert bij wachten op de
                    klant. Gemeten door Jira.
- downtime_h        uren uit het downtime-veld ("Downtime in uren"), op de
                    verstoring zelf of op een gekoppelde melding (MIR).
                    Gemeten, maar handmatig ingevuld.
- reopened          aantal keren van Done terug naar een open status. Afgeleid.
"""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from . import metrics
from .stats import percentile_inc
from .workdays import workdays_between

DEFAULT_TYPES = ("Incident", "Bug")
# SLA-velden van Jira Service Management, op naam; de eerste die gevuld is telt.
SLA_RESOLUTION = ("Time to resolution", "Tijd tot oplossing")
SLA_RESPONSE = ("Time to first response", "Tijd tot eerste reactie")
BASE_FIELDS = ("summary", "issuetype", "status", "created", "resolutiondate",
               "resolution", "priority")

_KEY = r"[A-Z][A-Z0-9_]*-\d+"
_KEY_RE = re.compile(rf"^{_KEY}$")
_LABEL_RE = re.compile(rf"^(?P<label>.*?)\s*\((?P<key>{_KEY})\)\s*$")
_ANNOTATION_RE = re.compile(r"\s*\([^()]*\)\s*$")


# ── software opgeven ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SoftwareSpec:
    """Eén opgave: een CMDB-naam, een CI-sleutel, of alias=CI-sleutel."""

    raw: str
    name: str | None = None   # te zoeken in de CMDB
    key: str | None = None    # CI-sleutel, als die al bekend is
    alias: str | None = None  # naam in het rapport, zoals het team de software noemt


@dataclass(frozen=True)
class Software:
    """Een opgave na de CMDB: sleutel, naam in de CMDB en de naam voor het rapport."""

    key: str
    label: str
    type: str | None = None
    alias: str | None = None

    @property
    def name(self) -> str:
        return self.alias or self.label


def parse_spec(raw: str) -> SoftwareSpec:
    """"Mapkit", "CI-5103" of "Digitale Tweeling Backend=CI-101080"."""
    text = raw.strip()
    alias, sep, rhs = text.rpartition("=")
    if sep and alias.strip() and _KEY_RE.match(rhs.strip()):
        return SoftwareSpec(raw, key=rhs.strip(), alias=alias.strip())
    if _KEY_RE.match(text):
        return SoftwareSpec(raw, key=text)
    return SoftwareSpec(raw, name=text)


def split_specs(values: list[str]) -> list[str]:
    """--software mag herhaald worden en komma's bevatten."""
    return [v.strip() for value in values for v in value.split(",") if v.strip()]


def read_software_file(path: Path) -> list[str]:
    """Eén opgave per regel. Lege regels en `#`-commentaar, ook achter een opgave,
    tellen niet. Mét BOM gelezen: Kladblok op Windows zet er een voor."""
    out = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        text = re.split(r"(?:^|\s)#", line, maxsplit=1)[0].strip()
        if text:
            out.append(text)
    return out


def strip_annotation(name: str) -> str:
    """"Epynet (python package)" → "Epynet": een toelichting tussen haakjes aan het eind.

    Alleen als terugval: bij "ArcGIS Enterprise (GIS4all)" hoort het stuk tussen
    haakjes juist bij de naam.
    """
    return _ANNOTATION_RE.sub("", name).strip() or name


def exact_matches(name: str, candidates: list[dict]) -> list[dict]:
    """CMDB-objecten met precies deze naam (hoofdletters tellen niet).

    Een CMDB heeft vaak een Software- én een Module-object met dezelfde naam
    ("PI Web API"); dan telt alleen het objecttype Software.
    """
    want = name.strip().lower()
    exact = [o for o in candidates if (o.get("label") or "").strip().lower() == want]
    if len(exact) > 1:
        exact = [o for o in exact if (o.get("type") or "").lower() == "software"] or exact
    return exact


# ── JQL ──────────────────────────────────────────────────────────────────────


def quote(text: str) -> str:
    """Tussen dubbele aanhalingstekens, met escapes — voor JQL én IQL."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def cf_ref(field_id: str) -> str:
    """customfield_12468 → cf[12468]: eenduidig, ook als twee velden dezelfde naam hebben."""
    m = re.fullmatch(r"customfield_(\d+)", field_id)
    return f"cf[{m.group(1)}]" if m else quote(field_id)


def software_clause(field_id: str, keys: list[str]) -> str:
    return f"{cf_ref(field_id)} in ({', '.join(quote(k) for k in keys)})"


def defects_jql(project: str, field_id: str, keys: list[str], types: list[str],
                since: datetime, extra: str | None = None) -> str:
    """Verstoringen op deze software: aangemaakt in het venster, plus alles wat nog open is."""
    parts = [f"project = {quote(project)}"]
    if types:
        parts.append(f"issuetype in ({', '.join(quote(t) for t in types)})")
    parts.append(software_clause(field_id, keys))
    parts.append(f'(created >= "{since:%Y-%m-%d}" OR resolution IS EMPTY)')
    if extra:
        parts.append(f"({extra})")
    return " AND ".join(parts) + " ORDER BY key ASC"


# ── veldwaarden ──────────────────────────────────────────────────────────────


def software_values(raw) -> list[str]:
    """Waarde van een objectveld → ["Naam (CI-1234)", …]; tekst, object of lijst."""
    if raw in (None, "", []):
        return []
    out = []
    for item in raw if isinstance(raw, list) else [raw]:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            label = item.get("label") or item.get("name") or item.get("value") or ""
            key = item.get("objectKey") or item.get("key")
            out.append(f"{label} ({key})" if key and key not in label else label)
    return [v for v in out if v]


def split_label(value: str) -> tuple[str, str | None]:
    """"ArcGIS Enterprise (GIS4all) (CI-4946)" → ("ArcGIS Enterprise (GIS4all)", "CI-4946")."""
    m = _LABEL_RE.match(value)
    return (m.group("label"), m.group("key")) if m else (value.strip(), None)


def matched_software(raw, wanted: list[Software]) -> list[str]:
    """De gevraagde software op deze verstoring, in de volgorde van de opgave.

    Op sleutel; heeft de waarde geen sleutel, dan op de naam in de CMDB.
    """
    keys, labels = set(), set()
    for value in software_values(raw):
        label, key = split_label(value)
        keys.add(key)
        labels.add(label.strip().lower())
    return list(dict.fromkeys(s.name for s in wanted
                              if s.key in keys or s.label.strip().lower() in labels))


def option_value(raw) -> str | None:
    """Keuzelijst of trapsgewijze keuzelijst (alleen de bovenste keuze) → tekst."""
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    if isinstance(raw, dict):
        return raw.get("value") or raw.get("name")
    return raw or None


def valid_hours(raw) -> float | None:
    """Een urenveld. Negatief of onleesbaar is een invoerfout → None."""
    try:
        hours = float(raw)
    except (TypeError, ValueError):
        return None
    return hours if hours >= 0 else None


def parse_sla(raw) -> dict | None:
    """Een SLA-veld van Jira Service Management → verstreken uren, doel en geschonden.

    Afgeronde cycli plus de lopende cyclus; de verstreken tijd telt op de
    kalender van de SLA (werktijden, pauzes), niet op de wandklok.
    """
    if not isinstance(raw, dict):
        return None
    cycles = list(raw.get("completedCycles") or [])
    if raw.get("ongoingCycle"):
        cycles.append(raw["ongoingCycle"])
    if not cycles:
        return None
    millis = sum((c.get("elapsedTime") or {}).get("millis") or 0 for c in cycles)
    goal = next((g for c in reversed(cycles)
                 if (g := (c.get("goalDuration") or {}).get("millis"))), None)
    return {"elapsed_h": round(millis / 3_600_000, 2),
            "goal_h": None if goal is None else round(goal / 3_600_000, 2),
            "breached": any(bool(c.get("breached")) for c in cycles),
            "running": bool(raw.get("ongoingCycle"))}


def _first_sla(fields: dict, ids: tuple[str, ...]) -> dict | None:
    return next((s for fid in ids if (s := parse_sla(fields.get(fid)))), None)


def reopened(trans: list, wf: metrics.Workflow) -> int:
    """Hoe vaak het issue van Done terug naar een open status ging."""
    return sum(1 for _, frm, to in trans
               if wf.category(frm) == "Done" and wf.category(to) != "Done")


# ── per verstoring ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FieldIds:
    """De veld-id's die per verstoring worden opgehaald; alleen software is verplicht."""

    software: str
    start: str | None = None
    downtime: str | None = None
    group: str | None = None
    sla_resolution: tuple[str, ...] = ()
    sla_response: tuple[str, ...] = ()

    def fetch(self) -> list[str]:
        own = [self.software, self.start, self.downtime, self.group,
               *self.sla_resolution, *self.sla_response]
        return [*BASE_FIELDS, *dict.fromkeys(f for f in own if f)]


def defect_rows(issues: list[dict], wf: metrics.Workflow, now: datetime, fids: FieldIds,
                wanted: list[Software],
                linked: dict[str, dict[str, float]] | None = None,
                browse: str = "") -> tuple[list[dict], list[dict]]:
    """(één rij per verstoring, time-in-status-rijen zoals metrics.items_table).

    `linked`: gemeten downtime op gekoppelde meldingen, uit jira.linked_downtime.
    `browse`: begin van de issue-URL (…/browse/), voor de steekproef in Jira.
    """
    linked = linked or {}
    rows, tis = [], []
    for issue in issues:
        item, issue_tis = metrics.item_row(issue, wf, now)
        f = issue["fields"]
        done = item["done"]

        start, basis = item["created"], "aangemaakt"
        if fids.start and f.get(fids.start):
            try:
                begin = metrics.parse_dt(f[fids.start])
            except (TypeError, ValueError):
                begin = None
            if begin and begin <= (done or now):  # een begin ná de oplossing is een typefout
                start, basis = begin, "veld"

        own = valid_hours(f.get(fids.downtime)) if fids.downtime else None
        measured = {k: h for k, raw in (linked.get(issue["key"]) or {}).items()
                    if (h := valid_hours(raw)) is not None}
        if own is not None:
            downtime, source = own, "veld"
        elif measured:  # meer dan één melding: de langste, niet de som (zelfde storing)
            source = max(measured, key=measured.get)
            downtime = measured[source]
        else:
            downtime, source = None, ""

        res = _first_sla(f, fids.sla_resolution)
        resp = _first_sla(f, fids.sla_response)
        rows.append({
            "key": issue["key"],
            "type": item["type"],
            "summary": item["summary"],
            "software": matched_software(f.get(fids.software), wanted),
            "priority": (f.get("priority") or {}).get("name"),
            "group": option_value(f.get(fids.group)) if fids.group else None,
            "status": item["status"],
            "category": item["category"],
            "resolution": (f.get("resolution") or {}).get("name"),
            "created": item["created"],
            "incident_start": start,
            "start_basis": basis,
            "done": done,
            "disruption_h": round((done - start).total_seconds() / 3600, 1) if done else None,
            "lead_time": item["lead_time"],
            "cycle_time": item["cycle_time"],
            "open_wd": None if done else round(workdays_between(start, now), 1),
            "reopened": reopened(metrics.transitions(issue), wf),
            "sla_resolution_h": res and res["elapsed_h"],
            "sla_resolution_goal_h": res and res["goal_h"],
            "sla_resolution_breached": res and res["breached"],
            "sla_response_h": resp and resp["elapsed_h"],
            "sla_response_breached": resp and resp["breached"],
            "downtime_h": downtime,
            "downtime_source": source,
            "backfilled": item["backfilled"],
            "url": f"{browse}{issue['key']}" if browse else "",
        })
        tis.extend(issue_tis)
    return rows, tis


# ── samenvatten ──────────────────────────────────────────────────────────────


def _med(xs: list[float]) -> float | None:
    return round(statistics.median(xs), 1) if xs else None


def _pct(xs: list[float], q: float) -> float | None:
    v = percentile_inc(xs, q)
    return None if v is None else round(v, 1)


def summarize(rows: list[dict], label_key: str, label) -> dict:
    """Eén groep verstoringen → aantallen, mediaan en P85, SLA, heropend, downtime.

    Duren alleen over opgeloste verstoringen die niet backfilled zijn (alle
    overgangen binnen een uur: de tijdstempels beschrijven de administratie).
    """
    solved = [r for r in rows if r["done"] and not r["backfilled"]]
    dis = [r["disruption_h"] for r in solved if r["disruption_h"] is not None]
    lt = [r["lead_time"] for r in solved if r["lead_time"] is not None]
    sla = [r for r in rows if r["sla_resolution_breached"] is not None]
    breached = sum(1 for r in sla if r["sla_resolution_breached"])
    down = [r["downtime_h"] for r in rows if r["downtime_h"] is not None]
    return {
        label_key: label,
        "defects": len(rows),
        "open": sum(1 for r in rows if not r["done"]),
        "solved": sum(1 for r in rows if r["done"]),
        "disruption_h_median": _med(dis),
        "disruption_h_p85": _pct(dis, 0.85),
        "disruption_h_total": round(sum(dis), 1),
        "lead_time_median": _med(lt),
        "lead_time_p85": _pct(lt, 0.85),
        "sla_measured": len(sla),
        "sla_breached": breached,
        "sla_breached_pct": round(100 * breached / len(sla)) if sla else None,
        "reopened": sum(1 for r in rows if r["reopened"]),
        "downtime_measured": len(down),
        "downtime_h_total": round(sum(down), 1),
    }


def per_software(rows: list[dict], names: list[str]) -> list[dict]:
    """Per gevraagde software, ook als die geen verstoringen had. Een verstoring op
    twee gevraagde software-objecten telt bij allebei mee."""
    return [summarize([r for r in rows if name in r["software"]], "software", name)
            for name in names]


def per_value(rows: list[dict], key: str, by_name: bool = False) -> list[dict]:
    """Per waarde van `key` (prioriteit, behandelgroep); de meeste verstoringen eerst."""
    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(r[key] or "—", []).append(r)
    out = [summarize(g, key, value) for value, g in groups.items()]
    return sorted(out, key=lambda s: (str(s[key]),) if by_name else (-s["defects"], str(s[key])))


def month_range(first: date, last: date) -> list[str]:
    """["2025-01", "2025-02", …] van de maand van `first` tot en met die van `last`."""
    out, (y, m) = [], (first.year, first.month)
    while (y, m) <= (last.year, last.month):
        out.append(f"{y}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def per_month(rows: list[dict], names: list[str], first: date, last: date) -> list[dict]:
    """Per maand van aanmaken: aantal per software (breed, voor een gestapelde grafiek).

    Verstoringen van vóór het venster die nog open staan komen in één rij erboven.
    """
    months = month_range(first, last)
    buckets: dict[str, list[dict]] = {m: [] for m in months}
    older: list[dict] = []
    for r in rows:
        buckets.get(r["created"].strftime("%Y-%m"), older).append(r)

    def row(label: str, rs: list[dict]) -> dict:
        return {"month": label, "defects": len(rs),
                **{n: sum(1 for r in rs if n in r["software"]) for n in names},
                "disruption_h_total": round(sum(r["disruption_h"] or 0 for r in rs), 1)}

    head = [row(f"vóór {months[0]}", older)] if older and months else []
    return head + [row(m, buckets[m]) for m in months]


def coverage(rows: list[dict]) -> dict:
    """Hoe vaak elk getal gemeten is in plaats van afgeleid — voor de datakwaliteit."""
    return {
        "defects": len(rows),
        "start_from_field": sum(1 for r in rows if r["start_basis"] == "veld"),
        "sla_measured": sum(1 for r in rows if r["sla_resolution_breached"] is not None),
        "downtime_measured": sum(1 for r in rows if r["downtime_h"] is not None),
        "multi_software": sum(1 for r in rows if len(r["software"]) > 1),
        "backfilled": sum(1 for r in rows if r["backfilled"]),
    }


# ── rapport ──────────────────────────────────────────────────────────────────


def _fmt(v) -> str:
    if v is None:
        return "—"
    if isinstance(v, bool):
        return "ja" if v else "nee"
    if isinstance(v, float):
        return (f"{v:.1f}" if abs(v) < 100 else f"{v:.0f}").replace(".", ",")
    return str(v)


def _table(header: list[str], rows: list[list]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + " --- |" * len(header)]
    lines += ["| " + " | ".join(_fmt(c).replace("|", "\\|") for c in r) + " |" for r in rows]
    return "\n".join(lines)


_SUMMARY_HEAD = ["Verstoringen", "Open", "Duur mediaan (u)", "Duur P85 (u)",
                 "Duur totaal (u)", "Doorlooptijd mediaan (wd)", "Doorlooptijd P85 (wd)",
                 "SLA geschonden", "Heropend", "Gemeten downtime (u)"]


def _summary_cells(s: dict) -> list:
    sla = (f"{s['sla_breached']}/{s['sla_measured']} ({s['sla_breached_pct']}%)"
           if s["sla_measured"] else None)
    down = f"{_fmt(s['downtime_h_total'])} (n={s['downtime_measured']})" \
        if s["downtime_measured"] else None
    return [s["defects"], s["open"], s["disruption_h_median"], s["disruption_h_p85"],
            s["disruption_h_total"], s["lead_time_median"], s["lead_time_p85"], sla,
            s["reopened"], down]


DEFINITIONS = [
    ("Verstoring",
     ("issue van het gevraagde type waarvan het veld Software een van de gevraagde "
      "CMDB-objecten bevat"),
     "JQL op CI-sleutel"),
    ("Duur",
     ("kalenderuren van het begin tot de oplossing (laatste stap naar Done). Begin = het "
      "veld met het incidentmoment als dat gevuld is, anders het aanmaakmoment"),
     "afgeleid — de duur van de melding, géén gemeten uitval"),
    ("Doorlooptijd", "werkdagen van aanmaken tot oplossen; weekend en feestdagen tellen niet",
     "afgeleid uit de statusgeschiedenis"),
    ("SLA geschonden",
     ("het SLA-veld Time to resolution meldt een overschreden doel; geteld over de "
      "verstoringen mét SLA"),
     "gemeten door de servicedesk"),
    ("Heropend", "verstoringen die van Done terug naar een open status gingen",
     "afgeleid uit de statusgeschiedenis"),
    ("Gemeten downtime",
     ("uren uit het downtime-veld, op de verstoring zelf of op een gekoppelde melding "
      "(MIR)"),
     "gemeten, handmatig ingevuld"),
    ("Mediaan, P85",
     ("de middelste waarde; 85% van de opgeloste verstoringen was binnen deze tijd "
      "opgelost (als PERCENTILE.INC in Excel)"),
     "rekenregel"),
]

CAVEATS = [
    ("De duur meet hoe lang een melding openstond, niet hoe lang de software werkelijk "
     "onbruikbaar was. Alleen de gemeten downtime is een uitvalsmaat, en die is zelden "
     "ingevuld."),
    ("Een verstoring telt bij de software die in het veld Software staat. Een gedeeld "
     "platform (een GIS-omgeving voor de hele organisatie) brengt verstoringen mee die "
     "andere teams raken."),
    "Mediaan en P85 zijn robuust tegen een paar extreem lange meldingen; het totaal niet.",
]


def report_md(meta: dict, software: list[Software], totals: dict,
              by_software: list[dict], by_priority: list[dict], by_group: list[dict],
              months: list[dict], cov: dict) -> str:
    """Het rapport als Markdown: bron, cijfers per groep, definities en datakwaliteit."""
    n = cov["defects"]
    lines = [
        f"# Verstoringen per software — {meta['project']}",
        "",
        (f"> Bron: Jira {meta['project']} · types {', '.join(meta['types']) or 'alle'} · "
         f"venster: aangemaakt vanaf {meta['since']:%Y-%m-%d} plus alles wat nog open is · "
         f"opgehaald {meta['generated']:%Y-%m-%d %H:%M} · {n} verstoringen"),
        ">",
        f"> JQL: `{meta['jql']}`",
        "",
        "## Software",
        "",
        _table(["Software", "CMDB-object", "Sleutel"],
               [[s.name, s.label, s.key] for s in software]),
        "",
        _table(["Software", *_SUMMARY_HEAD],
               [[s["software"], *_summary_cells(s)] for s in by_software]
               + [["**Totaal**", *_summary_cells(totals)]]),
        "",
        ("Een verstoring op meer dan één gevraagde software telt bij elk daarvan mee; "
         "de totaalrij telt hem één keer."),
        "",
        "## Per prioriteit",
        "",
        _table(["Prioriteit", *_SUMMARY_HEAD],
               [[s["priority"], *_summary_cells(s)] for s in by_priority]),
        "",
    ]
    if any(s["group"] != "—" for s in by_group):
        lines += ["## Per behandelgroep", "",
                  _table(["Behandelgroep", *_SUMMARY_HEAD],
                         [[s["group"], *_summary_cells(s)] for s in by_group]), ""]
    names = [s.name for s in software]
    lines += ["## Per maand (aangemaakt)", "",
              _table(["Maand", "Totaal", *names, "Duur totaal (u)"],
                     [[m["month"], m["defects"], *(m[x] for x in names),
                       m["disruption_h_total"]] for m in months]),
              "",
              "## Definities en basis", "",
              _table(["Getal", "Definitie", "Basis"], [list(d) for d in DEFINITIONS]),
              "",
              "## Datakwaliteit", "",
              (f"- Begin uit het incidentveld: {cov['start_from_field']} van {n}; de rest "
               f"telt vanaf het aanmaakmoment."),
              f"- Met SLA-meting: {cov['sla_measured']} van {n}.",
              f"- Met gemeten downtime: {cov['downtime_measured']} van {n}.",
              f"- Op meer dan één gevraagde software: {cov['multi_software']}.",
              (f"- Backfilled (alle overgangen binnen een uur, buiten de duren): "
               f"{cov['backfilled']}."),
              "",
              "## Kanttekeningen", "",
              *(f"- {c}" for c in CAVEATS),
              ""]
    return "\n".join(lines)

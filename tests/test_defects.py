from datetime import date, datetime

import pytest
from openpyxl import load_workbook

from devops_flow import defects, excel, jira, metrics, stats
from devops_flow.cli import main

# Een servicedesk-workflow: Resolved én Closed zijn Done.
WF = {"1": ("Open", "To Do"), "3": ("In Progress", "In Progress"),
      "4": ("Waiting for Supplier", "In Progress"), "5": ("Resolved", "Done"),
      "6": ("Closed", "Done")}
ID = {"Open": "1", "In Progress": "3", "Waiting": "4", "Resolved": "5", "Closed": "6"}
SOFT, START, DOWN, GROUP, SLA = ("customfield_1", "customfield_2", "customfield_3",
                                 "customfield_4", "customfield_5")
FIDS = defects.FieldIds(software=SOFT, start=START, downtime=DOWN, group=GROUP,
                        sla_resolution=(SLA,))
NOW = datetime(2026, 1, 16, 12)  # vrijdag
WANTED = [defects.Software("CI-5103", "Mapkit", "Software"),
          defects.Software("CI-4946", "ArcGIS Enterprise (GIS4all)", "Software",
                           alias="GIS4ALL")]


def incident(key, created, steps, status, software, *, resolved=None, start=None,
             downtime=None, sla=None):
    """steps = [(moment, van, naar), …]"""
    return {"key": key,
            "fields": {"created": created, "resolutiondate": resolved,
                       "status": {"id": ID[status], "name": status},
                       "issuetype": {"name": "Incident"}, "summary": key,
                       "priority": {"name": "P4 - Lage prioriteit"},
                       "resolution": {"name": "Done"} if resolved else None,
                       SOFT: software, START: start, DOWN: downtime, SLA: sla,
                       GROUP: {"value": "Servicedesk", "child": {"value": "1e lijn"}}},
            "changelog": {"histories": [
                {"created": ts, "items": [{"field": "status", "from": ID[a], "to": ID[b]}]}
                for ts, a, b in steps]}}


def cycle(hours, goal_h, breached):
    return {"elapsedTime": {"millis": int(hours * 3_600_000)},
            "goalDuration": {"millis": int(goal_h * 3_600_000)}, "breached": breached}


# Ma 08:00 begonnen (veld), ma 09:00 gemeld, di 09:00 opgelost, do gesloten.
INC1 = incident("INC-1", "2026-01-05T09:00:00.000+0100", [
    ("2026-01-05T10:00:00.000+0100", "Open", "In Progress"),
    ("2026-01-06T09:00:00.000+0100", "In Progress", "Resolved"),
    ("2026-01-08T09:00:00.000+0100", "Resolved", "Closed"),     # Done → Done telt niet
], "Closed", ["Mapkit (CI-5103)"], resolved="2026-01-06T09:00:00.000+0100",
    start="2026-01-05T08:00:00.000+0100", sla={"completedCycles": [cycle(6, 4, True)]})
# Nog open, op twee gevraagde software.
INC2 = incident("INC-2", "2026-01-09T09:00:00.000+0100", [
    ("2026-01-12T09:00:00.000+0100", "Open", "In Progress"),
], "In Progress", ["ArcGIS Enterprise (GIS4all) (CI-4946)", "Mapkit (CI-5103)"],
    sla={"ongoingCycle": cycle(2, 8, False)})
# Heropend; het begin-veld ligt ná de oplossing (typefout) en telt dus niet.
INC3 = incident("INC-3", "2026-01-05T09:00:00.000+0100", [
    ("2026-01-05T12:00:00.000+0100", "Open", "Resolved"),
    ("2026-01-06T09:00:00.000+0100", "Resolved", "Open"),
    ("2026-01-07T09:00:00.000+0100", "Open", "Resolved"),
], "Resolved", ["Mapkit (CI-5103)"], resolved="2026-01-07T09:00:00.000+0100",
    start="2026-01-08T10:00:00.000+0100", downtime=2.5)
LINKED = {"INC-1": {"MIR-1": 4.0, "MIR-2": -9237.0}}  # negatief = invoerfout


def build(issues=(INC1, INC2, INC3)):
    wf = metrics.Workflow(WF)
    rows, tis = defects.defect_rows(list(issues), wf, NOW, FIDS, WANTED, LINKED,
                                    browse="https://jira/browse/")
    return wf, {r["key"]: r for r in rows}, rows, tis


# ── opgeven en vinden ────────────────────────────────────────────────────────


def test_parse_spec():
    assert defects.parse_spec(" Mapkit ") == defects.SoftwareSpec(" Mapkit ", name="Mapkit")
    assert defects.parse_spec("CI-5103").key == "CI-5103"
    spec = defects.parse_spec("Digitale Tweeling Backend=CI-101080")
    assert (spec.key, spec.alias, spec.name) == ("CI-101080", "Digitale Tweeling Backend", None)
    assert defects.parse_spec("A=B").name == "A=B"  # rechts geen sleutel: gewoon een naam


def test_software_file_and_flags(tmp_path):
    path = tmp_path / "software.txt"
    path.write_text("﻿# DTD-stack\n\nMapkit   # alleen MOD\n"
                    "Epynet (python package)=CI-64453\n  # weg\nPI Web API\n",
                    encoding="utf-8")
    assert defects.read_software_file(path) == [
        "Mapkit", "Epynet (python package)=CI-64453", "PI Web API"]
    assert defects.split_specs(["Mapkit, AWS Platform", "CI-1"]) == \
        ["Mapkit", "AWS Platform", "CI-1"]


def test_strip_annotation_and_exact_matches():
    assert defects.strip_annotation("Epynet (python package)") == "Epynet"
    assert defects.strip_annotation("(alleen)") == "(alleen)"  # niets over: laten staan
    cands = [{"label": "PI WEB API", "key": "CI-23821", "type": "Module"},
             {"label": "PI Web API", "key": "CI-44247", "type": "Software"},
             {"label": "PI Web API (PA DMZ)", "key": "CI-104144", "type": "Software"}]
    assert [o["key"] for o in defects.exact_matches("pi web api", cands)] == ["CI-44247"]
    assert defects.exact_matches("PI", cands) == []


def test_jql_uses_ci_keys_and_quotes():
    jql = defects.defects_jql("ITS", "customfield_12468", ["CI-5103", "CI-4946"],
                              ["Incident", "Bug"], datetime(2024, 12, 15),
                              'priority = "P1 - Blocking"')
    assert jql == ('project = "ITS" AND issuetype in ("Incident", "Bug") AND '
                   'cf[12468] in ("CI-5103", "CI-4946") AND (created >= "2024-12-15" '
                   'OR resolution IS EMPTY) AND (priority = "P1 - Blocking") ORDER BY key ASC')
    assert "issuetype" not in defects.defects_jql("ABB", "customfield_1", ["CI-1"], [],
                                                  datetime(2025, 1, 1))
    assert defects.quote('a"b\\c') == '"a\\"b\\\\c"'
    assert defects.cf_ref("Software") == '"Software"'


def test_software_values_and_matching():
    assert defects.split_label("ArcGIS Enterprise (GIS4all) (CI-4946)") == \
        ("ArcGIS Enterprise (GIS4all)", "CI-4946")
    assert defects.split_label("los label") == ("los label", None)
    assert defects.software_values({"label": "Mapkit", "objectKey": "CI-5103"}) == \
        ["Mapkit (CI-5103)"]
    assert defects.software_values(None) == []
    # In de volgorde van de opgave; zonder sleutel op de naam in de CMDB.
    assert defects.matched_software(["ArcGIS Enterprise (GIS4all) (CI-4946)",
                                     "Mapkit (CI-5103)"], WANTED) == ["Mapkit", "GIS4ALL"]
    assert defects.matched_software(["mapkit"], WANTED) == ["Mapkit"]
    assert defects.option_value({"value": "Servicedesk", "child": {"value": "x"}}) == \
        "Servicedesk"


def test_parse_sla():
    s = defects.parse_sla({"completedCycles": [cycle(1, 8, False), cycle(0.5, 8, True)]})
    assert s == {"elapsed_h": 1.5, "goal_h": 8.0, "breached": True, "running": False}
    s = defects.parse_sla({"completedCycles": [cycle(1, 8, False)],
                           "ongoingCycle": cycle(2, 8, False)})
    assert (s["elapsed_h"], s["running"]) == (3.0, True)
    assert defects.parse_sla({"completedCycles": []}) is None
    assert defects.parse_sla("geen sla") is None


def test_valid_hours():
    assert defects.valid_hours("2.5") == 2.5
    assert defects.valid_hours(-9237.0) is None
    assert defects.valid_hours(None) is None


# ── per verstoring ───────────────────────────────────────────────────────────


def test_defect_row_resolved_with_start_field_and_mir():
    _, by, _, _ = build()
    r = by["INC-1"]
    assert (r["incident_start"], r["start_basis"]) == (datetime(2026, 1, 5, 8), "veld")
    assert r["done"] == datetime(2026, 1, 6, 9)       # eerste stap naar Done
    assert r["disruption_h"] == 25.0                  # ma 08:00 → di 09:00, kalenderuren
    assert r["lead_time"] == 1.0                      # ma 09:00 → di 09:00, werkdagen
    assert (r["sla_resolution_h"], r["sla_resolution_goal_h"],
            r["sla_resolution_breached"]) == (6.0, 4.0, True)
    assert (r["downtime_h"], r["downtime_source"]) == (4.0, "MIR-1")
    assert (r["software"], r["group"], r["reopened"]) == (["Mapkit"], "Servicedesk", 0)
    assert r["url"] == "https://jira/browse/INC-1" and r["open_wd"] is None


def test_defect_row_open_on_two_software():
    _, by, _, _ = build()
    r = by["INC-2"]
    assert r["software"] == ["Mapkit", "GIS4ALL"]
    assert r["done"] is None and r["disruption_h"] is None
    assert r["open_wd"] == 5.1                        # vr 9 jan 09:00 → vr 16 jan 12:00
    assert (r["sla_resolution_h"], r["sla_resolution_breached"]) == (2.0, False)
    assert r["downtime_h"] is None and r["downtime_source"] == ""


def test_defect_row_reopened_ignores_start_after_resolution():
    _, by, _, _ = build()
    r = by["INC-3"]
    assert r["reopened"] == 1
    assert r["done"] == datetime(2026, 1, 7, 9)       # de laatste keer opgelost
    assert (r["start_basis"], r["disruption_h"]) == ("aangemaakt", 48.0)
    assert (r["downtime_h"], r["downtime_source"]) == (2.5, "veld")
    assert r["sla_resolution_breached"] is None


# ── samenvatten ──────────────────────────────────────────────────────────────


def test_percentile_inc_matches_excel():
    assert stats.percentile_inc([1, 2, 3, 4], 0.85) == pytest.approx(3.55)
    assert stats.percentile_inc([1, 2, 3, 4], 0.5) == 2.5
    assert stats.percentile_inc([5], 0.85) == 5
    assert stats.percentile_inc([], 0.85) is None


def test_per_software_and_totals():
    _, _, rows, _ = build()
    mapkit, gis = defects.per_software(rows, ["Mapkit", "GIS4ALL"])
    assert (mapkit["defects"], mapkit["open"], mapkit["solved"]) == (3, 1, 2)
    assert (mapkit["disruption_h_median"], mapkit["disruption_h_total"]) == (36.5, 73.0)
    assert mapkit["disruption_h_p85"] == pytest.approx(44.55, abs=0.06)  # 25 + 0,85 × 23
    assert mapkit["lead_time_median"] == 1.5
    assert (mapkit["sla_measured"], mapkit["sla_breached"], mapkit["sla_breached_pct"]) == \
        (2, 1, 50)
    assert (mapkit["reopened"], mapkit["downtime_measured"], mapkit["downtime_h_total"]) == \
        (1, 2, 6.5)
    # Alleen een open verstoring: geen duren, wel geteld.
    assert (gis["software"], gis["defects"], gis["open"]) == ("GIS4ALL", 1, 1)
    assert gis["disruption_h_median"] is None and gis["disruption_h_total"] == 0
    # De totaalrij telt INC-2 één keer, al staat hij op twee software.
    assert defects.summarize(rows, "software", "Totaal")["defects"] == 3


def test_per_value_and_coverage():
    _, _, rows, _ = build()
    [grp] = defects.per_value(rows, "group")
    assert (grp["group"], grp["defects"]) == ("Servicedesk", 3)
    assert defects.coverage(rows) == {"defects": 3, "start_from_field": 1, "sla_measured": 2,
                                      "downtime_measured": 2, "multi_software": 1,
                                      "backfilled": 0}


def test_per_month_wide_with_older_open_work():
    old = incident("INC-4", "2025-06-02T09:00:00.000+0100", [], "Open", ["Mapkit (CI-5103)"])
    _, _, rows, _ = build((INC1, INC2, INC3, old))
    months = defects.per_month(rows, ["Mapkit", "GIS4ALL"], date(2025, 12, 15),
                               date(2026, 1, 16))
    assert [m["month"] for m in months] == ["vóór 2025-12", "2025-12", "2026-01"]
    assert months[0]["defects"] == 1 and months[1]["defects"] == 0
    assert months[2] == {"month": "2026-01", "defects": 3, "Mapkit": 3, "GIS4ALL": 1,
                         "disruption_h_total": 73.0}
    assert defects.month_range(date(2025, 11, 30), date(2026, 2, 1)) == \
        ["2025-11", "2025-12", "2026-01", "2026-02"]


# ── uitvoer ──────────────────────────────────────────────────────────────────


def test_report_and_workbook(tmp_path):
    wf, _, rows, tis = build()
    limits = metrics.flag_items(rows)
    stream = metrics.value_stream(tis, wf)
    names = ["Mapkit", "GIS4ALL"]
    by_sw = defects.per_software(rows, names)
    totals = defects.summarize(rows, "software", "Totaal")
    months = defects.per_month(rows, names, date(2025, 12, 15), date(2026, 1, 16))
    md = defects.report_md(
        {"project": "ITS", "types": ["Incident"], "since": datetime(2025, 12, 15),
         "generated": NOW, "jql": "project = ITS"},
        WANTED, totals, by_sw, defects.per_value(rows, "priority", by_name=True),
        defects.per_value(rows, "group"), months, defects.coverage(rows))
    assert "| Mapkit | 3 | 1 | 36,5 |" in md
    assert "| GIS4ALL | ArcGIS Enterprise (GIS4all) | CI-4946 |" in md
    assert "Met gemeten downtime: 2 van 3" in md

    path = excel.write_defects_workbook(
        tmp_path / "d.xlsx", "Verstoringen — ITS", [("Verstoringen", 3)],
        {"Defects": rows, "PerSoftware": by_sw}, months, names, tis, stream, limits)
    wb = load_workbook(path)
    assert wb.sheetnames == ["Overzicht", "Waardestroom", "Defects", "PerSoftware",
                             "PerMaand", "XmR", "TimeInStatus"]
    assert (wb["Overzicht"]["A3"].value, wb["Overzicht"]["B3"].value) == ("Verstoringen", 3)
    software_col = [c.value for c in wb["Defects"][1]].index("software") + 1
    assert wb["Defects"].cell(3, software_col).value == "Mapkit; GIS4ALL"  # INC-2
    assert excel._csv_cell(["a", "b"]) == "a; b"


def test_defects_cache_short_circuits_jira(tmp_path):
    cache = tmp_path / "cache.json"
    fp = {"cache_version": jira.CACHE_VERSION, "jql": "q", "fields": "a,b",
          "downtime_field": "customfield_3"}
    jira._save_cache(cache, fp, issues=[{"key": "A-1"}], linked_downtime={"A-1": {"M-1": 2.0}})
    issues, linked = jira.fetch_defects(None, "q", ["a", "b"], "customfield_3", cache, False)
    assert issues == [{"key": "A-1"}] and linked == {"A-1": {"M-1": 2.0}}
    # Een andere vraag (ander veld) mag de cache niet gebruiken: dan wél naar Jira.
    with pytest.raises(AttributeError):  # None is geen client
        jira.fetch_defects(None, "q", ["a"], "customfield_3", cache, False)


def test_field_id_by_name_or_id():
    fields = [{"id": "customfield_1", "name": "Software"},
              {"id": "customfield_2", "name": "Impact"},
              {"id": "customfield_3", "name": "Impact"}]
    assert jira.field_id(fields, "software") == "customfield_1"
    assert jira.field_id(fields, "customfield_2") == "customfield_2"
    assert jira.field_id(fields, "Downtime in uren", required=False) is None
    for bad in ("Impact", "Downtime in uren", "customfield_9"):
        with pytest.raises(SystemExit):
            jira.field_id(fields, bad)


class FakeJira(jira.JiraClient):
    """Jira zonder netwerk: velden, workflow, de verstoringen en één MIR-melding."""

    def __init__(self, creds):  # geen serverInfo-probe
        self.headers, self.base = {}, "https://jira.test"

    def get(self, path, params=None, timeout=120):
        params = params or {}
        if path == "/rest/api/2/field":
            return [{"id": SOFT, "name": "Software"},
                    {"id": START, "name": "Datum/tijdstip incident"},
                    {"id": DOWN, "name": "Downtime in uren"},
                    {"id": GROUP, "name": "Assignment Group"},
                    {"id": SLA, "name": "Time to resolution"}]
        if path.endswith("/statuses"):
            cat = {"To Do": "new", "In Progress": "indeterminate", "Done": "done"}
            return [{"name": "Incident", "statuses": [
                {"id": sid, "name": name, "statusCategory": {"key": cat[c]}}
                for sid, (name, c) in WF.items()]}]
        if path == "/rest/api/2/status":
            return []
        jql = params.get("jql", "")
        if params.get("fields") == "project,issuetype":  # where_used
            hit = {"fields": {"project": {"key": "ITS"}, "issuetype": {"name": "Incident"}}}
            return {"total": 2, "issues": [hit, hit]}
        if "is not EMPTY" in jql:  # de MIR-meldingen met gemeten downtime
            mir = {"key": "MIR-1", "fields": {DOWN: 4.0, "issuelinks": [
                {"type": {"name": "Relates"}, "outwardIssue": {"key": "INC-1"}}]}}
            return {"total": 1, "issues": [mir]}
        issues = [] if 'project = "ABB"' in jql else [INC1, INC2, INC3]
        return {"total": len(issues), "issues": issues[params.get("startAt", 0):]}


def fake_cmdb(client, query):
    objs = [{"label": "Mapkit", "key": "CI-5103", "type": "Software"},
            {"label": "Mapkit Offline", "key": "CI-29019", "type": "Software"},
            {"label": "ArcGIS Enterprise (GIS4all)", "key": "CI-4946", "type": "Software"}]
    text = query.split(" ", 2)[2].strip('"').lower()
    if query.startswith("Key ="):
        return [o for o in objs if o["key"].lower() == text]
    return [o for o in objs if text in o["label"].lower()]


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setattr(jira, "JiraClient", FakeJira)
    monkeypatch.setattr(jira, "load_creds", lambda path: {})
    monkeypatch.setattr(jira, "cmdb_objects", fake_cmdb)


def test_cli_defects_end_to_end(tmp_path, offline, capsys):
    soft = tmp_path / "software.txt"
    soft.write_text("mapkit   # op naam: precies één object (niet Mapkit Offline)\n"
                    "GIS4ALL=CI-4946\n", encoding="utf-8")
    main(["defects", "ITS", "--software-file", str(soft), "--out-dir", str(tmp_path)])
    out = tmp_path / "ITS" / "defects"
    assert {p.name for p in out.iterdir()} >= {
        "defects_ITS.xlsx", "report.md", "defects.csv", "per_software.csv",
        "per_priority.csv", "per_group.csv", "per_month.csv", "time_in_status.csv",
        "value_stream.csv", "cache.json"}
    printed = capsys.readouterr().out
    assert "✓ 3 verstoringen (1 open)" in printed
    assert "CI-4946  ArcGIS Enterprise (GIS4all)  [Software] — in het rapport: GIS4ALL" in printed
    report = (out / "report.md").read_text(encoding="utf-8")
    assert "| Mapkit | 3 | 1 | 36,5 |" in report and "| GIS4ALL | 1 | 1 |" in report
    # De MIR-melding geeft INC-1 zijn gemeten downtime.
    rows = (out / "defects.csv").read_text(encoding="utf-8-sig").splitlines()
    head = rows[0].split(";")
    inc1 = dict(zip(head, next(r for r in rows if r.startswith("INC-1;")).split(";")))
    assert (inc1["downtime_h"], inc1["downtime_source"]) == ("4", "MIR-1")
    assert inc1["url"] == "https://jira.test/browse/INC-1"


def test_cli_defects_points_to_where_the_software_lives(tmp_path, offline, capsys):
    main(["defects", "ABB", "--software", "Mapkit", "--out-dir", str(tmp_path)])
    printed = capsys.readouterr().out
    assert "✗ Geen verstoringen in ABB" in printed
    assert "ITS  Incident" in printed and not (tmp_path / "ABB" / "defects" / "report.md").exists()


def test_cli_defects_ambiguous_or_unknown_name(tmp_path, offline):
    with pytest.raises(SystemExit, match="Geen CMDB-object heet precies 'Digitale Tweeling'"):
        main(["defects", "ITS", "--software", "Digitale Tweeling", "--out-dir", str(tmp_path)])
    with pytest.raises(SystemExit, match="kent geen object CI-1"):
        main(["defects", "ITS", "--software", "CI-1", "--out-dir", str(tmp_path)])


def test_cli_defects_help_and_missing_software(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["defects", "--help"])
    assert exc.value.code == 0 and "--software-file" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exc:  # stopt vóór er een verbinding is
        main(["defects", "ITS"])
    assert exc.value.code == 2

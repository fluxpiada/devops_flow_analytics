"""devops-flow <PROJECT|URL> — flow- en sprintmetrics van een Jira-project naar Excel.

devops-flow defects <PROJECT> — verstoringen per software (devops-flow defects --help).
"""

from __future__ import annotations

import argparse
import calendar
import re
import sys
from datetime import datetime
from pathlib import Path

from . import defects, excel, jira, metrics


def project_key(arg: str) -> str:
    """Sleutel uit .../browse/MOD, .../browse/MOD-123, .../projects/MOD of MOD."""
    tail = arg.strip().rstrip("/").rsplit("/", 1)[-1].split("?")[0]
    m = re.match(r"[A-Z][A-Z0-9_]+", tail.upper())
    if not m:
        raise SystemExit(f"Kan geen projectsleutel afleiden uit {arg!r} — "
                         f"verwacht bv. MOD of https://jira.vitens.lan/jira/browse/MOD.")
    return m.group(0)


def months_ago(now: datetime, months: int) -> datetime:
    """Zelfde dag, `months` maanden terug; klemt op de maandlengte."""
    year, month = divmod(now.year * 12 + now.month - 1 - months, 12)
    last_day = calendar.monthrange(year, month + 1)[1]
    return now.replace(year=year, month=month + 1, day=min(now.day, last_day))


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["defects"]:
        defects_main(argv[1:])
        return
    ap = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        epilog="Verstoringen per software (incidents, bugs): devops-flow defects --help")
    ap.add_argument("project", help="Projectsleutel of Jira-URL, bv. MOD")
    ap.add_argument("--months", type=int, default=6,
                    help="Venster in maanden: afgerond in die periode plus alles wat open is "
                         "(default 6)")
    ap.add_argument("--refresh", action="store_true", help="Negeer de cache, haal vers op")
    ap.add_argument("--board", type=int,
                    help="Scrumboard-id (default: het board waar de sprints ontstaan)")
    ap.add_argument("--creds", help="Pad naar creds.yaml (default: werkdirectory, repo, "
                                    "fo_doc_gen)")
    ap.add_argument("--out-dir", default="output",
                    help="Map voor de resultaten; daaronder <PROJECT>/ (default output)")
    args = ap.parse_args(argv)

    project = project_key(args.project)
    now = datetime.now()
    since = months_ago(now, args.months)
    out = Path(args.out_dir) / project
    client = jira.JiraClient(jira.load_creds(args.creds))

    print(f"→ {project}, {args.months} maanden (vanaf {since:%Y-%m-%d})")
    wf = metrics.Workflow(jira.statuses(client, project))
    issues = jira.fetch_issues(client, project, since, out / "cache.json", args.refresh)
    wf.learn_order(issues)
    board, sprints = jira.closed_sprints(client, project, since, args.board)
    reports = [jira.sprint_report(client, board, s["id"]) for s in sprints]
    if sprints:
        print(f"  board {board}: {len(sprints)} afgesloten sprints in het venster")

    items, tis = metrics.items_table(issues, wf, now)
    daily = metrics.daily_table(issues, wf, since.date(), now)
    sprint_rows = metrics.sprint_table(sprints, reports, items)
    backfilled = {r["key"] for r in items if r["backfilled"]}
    stream = metrics.value_stream(tis, wf, skip=backfilled)
    limits = metrics.flag_items(items, skip=backfilled)
    if wf.unknown:
        jira.warn(f"onbekende status-ids (tellen als To Do): {', '.join(sorted(wf.unknown))}")

    out.mkdir(parents=True, exist_ok=True)
    paths = [
        excel.write_csv(out / "items.csv", *excel.as_rows(items)),
        excel.write_csv(out / "time_in_status.csv", *excel.as_rows(tis)),
        excel.write_csv(out / "daily.csv", *daily),
        excel.write_csv(out / "value_stream.csv", *excel.as_rows(stream[0])),
    ]
    if sprint_rows:
        paths.append(excel.write_csv(out / "sprints.csv", *excel.as_rows(sprint_rows)))
    paths.append(excel.write_workbook(out / f"dashboard_{project}.xlsx", project, items,
                                      tis, daily, sprint_rows, since.date(), stream, limits))

    done = [r for r in items if r["done"] and not r["backfilled"]]
    print(f"\n✓ {len(items)} issues ({len(done)} afgerond), "
          f"{len(sprint_rows)} sprints → {out}")
    for p in paths:
        print(f"  {p.name}")


# ── devops-flow defects ──────────────────────────────────────────────────────


def _find_by_name(client: jira.JiraClient, name: str) -> dict:
    """Het ene CMDB-object dat precies zo heet; anders stoppen, met de kandidaten.

    Liever één keer vragen dan stil de verkeerde software tellen. Zonder treffer
    wordt het nog eens geprobeerd zonder toelichting tussen haakjes aan het eind
    ("Epynet (python package)" → "Epynet").
    """
    seen: list[dict] = []
    for candidate in dict.fromkeys((name, defects.strip_annotation(name))):
        objs = jira.cmdb_objects(client, f"Name like {defects.quote(candidate)}")
        exact = defects.exact_matches(candidate, objs)
        if len(exact) == 1:
            if candidate != name:
                print(f"  {name!r} → {exact[0]['label']} ({exact[0]['key']}): "
                      f"zonder de toelichting tussen haakjes")
            return exact[0]
        if len(exact) > 1:
            raise SystemExit(
                f"{name!r} is niet eenduidig in de CMDB: "
                + ", ".join(f"{o['label']} ({o['key']}, {o['type']})" for o in exact)
                + f" — geef de sleutel op, bv. \"{name}={exact[0]['key']}\".")
        seen += objs
    hint = "; ".join(f"{o['label']} ({o['key']})" for o in seen[:8])
    raise SystemExit(f"Geen CMDB-object heet precies {name!r}."
                     + (f" Lijkt op: {hint}." if hint else "")
                     + " Zoek met --find TEKST, of geef naam=CI-sleutel op.")


def resolve_software(client: jira.JiraClient,
                     specs: list[defects.SoftwareSpec]) -> list[defects.Software]:
    """Elke opgave → één CMDB-object (sleutel, naam, type), in de volgorde van opgeven."""
    out: dict[str, defects.Software] = {}
    for spec in specs:
        if spec.key:
            objs = [o for o in jira.cmdb_objects(client, f"Key = {defects.quote(spec.key)}")
                    if o["key"] == spec.key]
            if not objs:
                raise SystemExit(f"De CMDB kent geen object {spec.key} ({spec.raw!r}).")
            obj = objs[0]
        else:
            obj = _find_by_name(client, spec.name)
        sw = defects.Software(obj["key"], obj["label"], obj["type"], spec.alias)
        out.setdefault(sw.key, sw)
    return list(out.values())


def _optional_field(fields: list[dict], name: str) -> str | None:
    if not name:
        return None
    fid = jira.field_id(fields, name, required=False)
    if fid is None:
        jira.warn(f"geen veld {name!r} op deze Jira — dat getal blijft leeg")
    return fid


def defects_main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(
        prog="devops-flow defects",
        description="Verstoringen (incidents, bugs) per software → doorlooptijd, "
                    "verstoringsduur, SLA en gemeten downtime, naar Excel en een rapport.",
        epilog="Software opgeven: een CMDB-naam (\"Mapkit\"), een CI-sleutel (\"CI-5103\") "
               "of naam=CI-sleutel (\"Digitale Tweeling Backend=CI-101080\"); die naam "
               "komt dan in het rapport. Zoeken in de CMDB: --find.")
    ap.add_argument("project", help="Projectsleutel of Jira-URL, bv. ITS")
    ap.add_argument("--software", action="append", default=[], metavar="SOFTWARE",
                    help="Software om op te filteren; herhaalbaar, komma's scheiden")
    ap.add_argument("--software-file", metavar="PAD",
                    help="Tekstbestand met één software per regel (# = commentaar)")
    ap.add_argument("--find", action="append", metavar="TEKST",
                    help="Zoek CMDB-objecten waarvan de naam TEKST bevat, toon sleutel en "
                         "aantal issues in het project, en stop")
    ap.add_argument("--types", default=",".join(defects.DEFAULT_TYPES),
                    help="Issuetypes die als verstoring tellen, met komma's; leeg = alle "
                         "(default Incident,Bug)")
    ap.add_argument("--months", type=int, default=24,
                    help="Venster in maanden: aangemaakt in die periode plus alles wat nog "
                         "open is (default 24)")
    ap.add_argument("--and", dest="extra_jql", metavar="JQL",
                    help="Extra JQL-voorwaarde, bv. 'priority in (P1, P2)'")
    ap.add_argument("--software-field", default="Software",
                    help="Naam of id van het software-veld (default Software)")
    ap.add_argument("--start-field", default="Datum/tijdstip incident",
                    help="Veld met het begin van de verstoring; leeg = aanmaakmoment "
                         "(default 'Datum/tijdstip incident')")
    ap.add_argument("--downtime-field", default="Downtime in uren",
                    help="Urenveld met gemeten downtime, op de verstoring of een gekoppelde "
                         "melding; leeg = niet gebruiken (default 'Downtime in uren')")
    ap.add_argument("--group-field", default="Assignment Group",
                    help="Veld met de behandelgroep; leeg = niet gebruiken "
                         "(default 'Assignment Group')")
    ap.add_argument("--refresh", action="store_true", help="Negeer de cache, haal vers op")
    ap.add_argument("--creds", help="Pad naar creds.yaml (default: werkdirectory, repo, "
                                    "fo_doc_gen)")
    ap.add_argument("--out-dir", default="output",
                    help="Map voor de resultaten; daaronder <PROJECT>/defects/ "
                         "(default output)")
    args = ap.parse_args(argv)

    raw_specs = defects.split_specs(args.software)
    if args.software_file:
        path = Path(args.software_file)
        if not path.exists():
            raise SystemExit(f"--software-file {path} bestaat niet.")
        raw_specs += defects.read_software_file(path)
    if not raw_specs and not args.find:
        ap.error("geef --software of --software-file op (of zoek eerst met --find)")

    project = project_key(args.project)
    client = jira.JiraClient(jira.load_creds(args.creds))
    fields = client.get("/rest/api/2/field")
    soft = jira.field_id(fields, args.software_field)

    if args.find:
        for text in args.find:
            objs = jira.cmdb_objects(client, f"Name like {defects.quote(text)}")
            print(f"\nCMDB — naam bevat {text!r}: {len(objs)} object(en)")
            for o in objs:
                n = jira.count(client, f"project = {defects.quote(project)} AND "
                                       f"{defects.software_clause(soft, [o['key']])}")
                print(f"  {o['key']:>10}  {o['label']}  [{o['type']}]  "
                      f"{n} issues in {project}")
        return

    software = resolve_software(client, [defects.parse_spec(s) for s in raw_specs])
    fids = defects.FieldIds(
        software=soft,
        start=_optional_field(fields, args.start_field),
        downtime=_optional_field(fields, args.downtime_field),
        group=_optional_field(fields, args.group_field),
        sla_resolution=tuple(f for n in defects.SLA_RESOLUTION
                             if (f := jira.field_id(fields, n, required=False))),
        sla_response=tuple(f for n in defects.SLA_RESPONSE
                           if (f := jira.field_id(fields, n, required=False))))
    types = [t.strip() for t in args.types.split(",") if t.strip()]
    now = datetime.now()
    since = months_ago(now, args.months)
    jql = defects.defects_jql(project, soft, [s.key for s in software], types, since,
                              args.extra_jql)
    out = Path(args.out_dir) / project / "defects"

    print(f"→ {project}: verstoringen ({', '.join(types) or 'alle types'}) op "
          f"{len(software)} software, {args.months} maanden (vanaf {since:%Y-%m-%d})")
    for s in software:
        alias = (f" — in het rapport: {s.alias}"
                 if s.alias and s.alias.lower() != s.label.lower() else "")
        print(f"  {s.key:>10}  {s.label}  [{s.type}]{alias}")
    wf = metrics.Workflow(jira.statuses(client, project))
    issues, linked = jira.fetch_defects(client, jql, fids.fetch(), fids.downtime,
                                        out / "cache.json", args.refresh)
    if not issues:
        total, where = jira.where_used(client, defects.software_clause(
            soft, [s.key for s in software]))
        print(f"\n✗ Geen verstoringen in {project} voor deze software.")
        if total:
            print(f"  Over heel Jira staat deze software op {total} issues; verdeling "
                  f"over de eerste {min(total, 1000)}:")
            for (proj, itype), n in where.most_common(8):
                print(f"    {proj:>8}  {itype:<20} {n}")
            print("  Kies het project en --types waar de verstoringen gemeld worden.")
        return
    wf.learn_order(issues)

    rows, tis = defects.defect_rows(issues, wf, now, fids, software, linked,
                                    browse=f"{client.base}/browse/")
    backfilled = {r["key"] for r in rows if r["backfilled"]}
    limits = metrics.flag_items(rows, skip=backfilled)
    stream = metrics.value_stream(tis, wf, skip=backfilled)
    if wf.unknown:
        jira.warn(f"onbekende status-ids (tellen als To Do): {', '.join(sorted(wf.unknown))}")

    names = list(dict.fromkeys(s.name for s in software))
    by_software = defects.per_software(rows, names)
    by_priority = defects.per_value(rows, "priority", by_name=True)
    by_group = defects.per_value(rows, "group")
    months = defects.per_month(rows, names, since.date(), now.date())
    totals = defects.summarize(rows, "software", "Totaal")
    cov = defects.coverage(rows)

    out.mkdir(parents=True, exist_ok=True)
    report = out / "report.md"
    report.write_text(defects.report_md(
        {"project": project, "types": types, "since": since, "generated": now, "jql": jql},
        software, totals, by_software, by_priority, by_group, months, cov),
        encoding="utf-8")
    kpis = [
        ("Project", project),
        ("Types", ", ".join(types) or "alle"),
        ("Venster: aangemaakt vanaf", since.date()),
        ("Opgehaald", now.replace(microsecond=0)),
        ("Verstoringen", totals["defects"]),
        ("Open", totals["open"]),
        ("Opgelost", totals["solved"]),
        ("Duur mediaan (kalenderuren)", totals["disruption_h_median"]),
        ("Duur P85 (kalenderuren)", totals["disruption_h_p85"]),
        ("Duur totaal (kalenderuren)", totals["disruption_h_total"]),
        ("Doorlooptijd mediaan (werkdagen)", totals["lead_time_median"]),
        ("Doorlooptijd P85 (werkdagen)", totals["lead_time_p85"]),
        ("SLA gemeten", totals["sla_measured"]),
        ("SLA geschonden", totals["sla_breached"]),
        ("Heropend", totals["reopened"]),
        ("Met gemeten downtime", totals["downtime_measured"]),
        ("Gemeten downtime (uren)", totals["downtime_h_total"]),
    ]
    tables = {"Defects": rows, "PerSoftware": by_software, "PerPrioriteit": by_priority,
              "PerGroep": by_group}
    paths = [
        excel.write_csv(out / "defects.csv", *excel.as_rows(rows)),
        excel.write_csv(out / "per_software.csv", *excel.as_rows(by_software)),
        excel.write_csv(out / "per_priority.csv", *excel.as_rows(by_priority)),
        excel.write_csv(out / "per_group.csv", *excel.as_rows(by_group)),
        excel.write_csv(out / "per_month.csv", *excel.as_rows(months)),
        excel.write_csv(out / "time_in_status.csv", *excel.as_rows(tis)),
        excel.write_csv(out / "value_stream.csv", *excel.as_rows(stream[0])),
        report,
        excel.write_defects_workbook(out / f"defects_{project}.xlsx",
                                     f"Verstoringen per software — {project}", kpis, tables,
                                     months, names, tis, stream, limits),
    ]

    print(f"\n✓ {totals['defects']} verstoringen ({totals['open']} open) → {out}")
    for s in by_software:
        print(f"  {s['defects']:>5}  {s['software']}")
    for p in paths:
        print(f"  {p.name}")


if __name__ == "__main__":
    main()

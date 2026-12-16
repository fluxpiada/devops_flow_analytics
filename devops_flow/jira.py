"""Alles wat Jira raakt: creds, client, velden, de CMDB (Assets/Insight), ophalen
en de issue-cache.

Jira Data Center: Bearer-PAT (geen Basic auth), self-signed certificaat, en het
REST-pad onder `/jira` wordt automatisch gevonden.
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

import requests
import urllib3
import yaml

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

CACHE_VERSION = 2

# Jira's eigen statusCategory-sleutels → de drie banden van een CFD.
CATEGORY_BY_KEY = {"new": "To Do", "indeterminate": "In Progress", "done": "Done"}

# Waar creds.yaml gezocht wordt als --creds niet is opgegeven. De laatste
# entry deelt het secret met fo_doc_gen zodat het niet gedupliceerd hoeft.
_CREDS_CANDIDATES = (
    Path.cwd() / "creds.yaml",
    Path(__file__).resolve().parent.parent / "creds.yaml",
    Path.home() / "github_repos" / "fo_doc_gen" / "creds.yaml",
)


def warn(msg: str) -> None:
    print(f"  ⚠️ {msg}", file=sys.stderr)


def load_creds(path: str | None) -> dict:
    found = Path(path) if path else next(
        (p for p in _CREDS_CANDIDATES if p.exists()), None)
    if not found or not found.exists():
        raise SystemExit("Geen creds.yaml gevonden — geef --creds op. "
                         "Verwacht jira.{base_url,api_token}.")
    print(f"  creds: {found}")
    return yaml.safe_load(found.read_text(encoding="utf-8")) or {}


class JiraClient:
    """Minimale Jira Data Center-client (Bearer PAT, self-signed cert)."""

    def __init__(self, creds: dict):
        j = creds.get("jira") or {}
        self.headers = {"Authorization": f"Bearer {j.get('api_token', '')}"}
        self.base = self._resolve_base(j.get("base_url", "https://jira.vitens.lan"))

    def _resolve_base(self, configured: str) -> str:
        # creds.yaml bevat de host zonder servlet-contextpad; op deze instance
        # zit de REST-root onder https://<host>/jira.
        root = configured.rstrip("/")
        for cand in (root, f"{root}/jira"):
            try:
                r = requests.get(f"{cand}/rest/api/2/serverInfo",
                                 headers=self.headers, verify=False, timeout=30)
                if r.status_code == 200:
                    return cand
            except requests.RequestException:
                continue
        # Niet stil terugvallen: dan volgt een 404 die op een vertypt project lijkt.
        raise SystemExit(f"Jira niet bereikbaar op {root} (of {root}/jira) — "
                         f"VPN aan, en klopt jira.base_url in creds.yaml?")

    def get(self, path: str, params: dict | None = None, timeout: int = 120):
        r = requests.get(f"{self.base}{path}", params=params,
                         headers=self.headers, verify=False, timeout=timeout)
        r.raise_for_status()
        return r.json()

    def search_all(self, jql: str, fields: str, expand: str = "changelog") -> list[dict]:
        """Alle issues van een JQL (standaard mét changelog), via startAt-paginering."""
        out: list[dict] = []
        while True:
            params = {"jql": jql, "fields": fields, "maxResults": 100, "startAt": len(out)}
            if expand:
                params["expand"] = expand
            page = self.get("/rest/api/2/search", params)
            issues = page.get("issues") or []
            out.extend(issues)
            print(f"    … {len(out)}/{page.get('total', len(out))} issues", flush=True)
            if not issues or len(out) >= page.get("total", 0):
                return out

    def _agile_pages(self, path: str, params: dict) -> list[dict]:
        out: list[dict] = []
        while True:
            page = self.get(path, {**params, "startAt": len(out)})
            out.extend(page.get("values") or [])
            if page.get("isLast", True) or not page.get("values"):
                return out


# ── workflow ─────────────────────────────────────────────────────────────────


def statuses(jira: JiraClient, project: str) -> dict[str, tuple[str, str]]:
    """{status-id: (naam, categorie)}: eerst de workflow van het project (dat
    bepaalt de volgorde), dan alle andere statussen van de instance — de
    changelog verwijst ook naar statussen uit vroegere workflows."""
    try:
        itypes = jira.get(f"/rest/api/2/project/{project}/statuses")
    except requests.HTTPError as exc:
        code = exc.response.status_code if exc.response is not None else None
        if code == 404:
            raise SystemExit(f"Jira kent geen project {project!r} (404) — het is "
                             f"het prefix vóór het issuenummer, dus MOD in "
                             f"MOD-123.") from exc
        if code in (401, 403):
            raise SystemExit(f"Geen toegang tot project {project} ({code}): het "
                             f"token heeft geen leesrechten, of is verlopen.") from exc
        raise
    out: dict[str, tuple[str, str]] = {}
    for st in [s for t in itypes for s in t.get("statuses") or []] + jira.get(
            "/rest/api/2/status"):
        key = (st.get("statusCategory") or {}).get("key", "")
        out.setdefault(st["id"], (st["name"], CATEGORY_BY_KEY.get(key, "To Do")))
    return out


def story_points_field(jira: JiraClient) -> str | None:
    for f in jira.get("/rest/api/2/field"):
        if (f.get("name") or "").strip().lower() in ("story points",
                                                     "story point estimate"):
            return f["id"]
    return None


def field_id(fields: list[dict], name_or_id: str, required: bool = True) -> str | None:
    """Veld-id op exacte naam (hoofdletters tellen niet), of een id dat al klopt.

    Nooit een `customfield_NNNNN` hardcoden: dat verschilt per Jira-instance.
    Dragen twee velden dezelfde naam, dan is de naam niet eenduidig en moet het
    id worden opgegeven. `required=False`: ontbreken is geen fout (None).
    """
    if re.fullmatch(r"customfield_\d+", name_or_id):
        if any(f["id"] == name_or_id for f in fields):
            return name_or_id
        raise SystemExit(f"Jira kent geen veld {name_or_id}.")
    hits = [f["id"] for f in fields
            if (f.get("name") or "").strip().lower() == name_or_id.strip().lower()]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        raise SystemExit(f"Meerdere velden heten {name_or_id!r} ({', '.join(hits)}) — "
                         f"geef het id op in plaats van de naam.")
    if required:
        raise SystemExit(f"Jira kent geen veld met de naam {name_or_id!r}.")
    return None


def jql_error(exc: requests.HTTPError) -> str:
    """De foutmelding die Jira zelf bij een afgewezen JQL meestuurt."""
    resp = exc.response
    if resp is None:
        return str(exc)
    try:
        body = resp.json()
        msgs = body.get("errorMessages") or list((body.get("errors") or {}).values())
    except ValueError:
        msgs = [resp.text[:300]]
    return f"{resp.status_code}: {'; '.join(msgs) or resp.reason}"


def count(jira: JiraClient, jql: str) -> int:
    return jira.get("/rest/api/2/search", {"jql": jql, "maxResults": 0}).get("total", 0)


def where_used(jira: JiraClient, jql: str) -> tuple[int, Counter]:
    """(totaal, {(project, issuetype): n}) over de eerste 1000 treffers van een JQL."""
    page = jira.get("/rest/api/2/search", {"jql": jql, "fields": "project,issuetype",
                                           "maxResults": 1000})
    return page.get("total", 0), Counter(
        (i["fields"]["project"]["key"], i["fields"]["issuetype"]["name"])
        for i in page.get("issues") or [])


# ── CMDB (Assets / Insight) ──────────────────────────────────────────────────


def cmdb_objects(jira: JiraClient, query: str, limit: int = 50) -> list[dict]:
    """Assets/Insight-objecten voor een IQL/AQL-query → [{label, key, type}].

    Probeert het oude Insight-pad en het nieuwere Assets-pad: welke er is hangt
    af van de versie. Zonder attributen, anders wordt het antwoord groot (en
    bleek het dan soms ongeldige JSON).
    """
    for path, param in (("/rest/insight/1.0/iql/objects", "iql"),
                        ("/rest/assets/1.0/aql/objects", "qlQuery")):
        try:
            r = requests.get(f"{jira.base}{path}", headers=jira.headers, verify=False,
                             timeout=60, params={param: query, "resultPerPage": limit,
                                                 "includeAttributes": "false"})
        except requests.RequestException:
            continue
        if r.status_code == 404:
            continue
        if r.status_code == 400:
            raise SystemExit(f"CMDB weigert de query {query!r}: {r.text[:200]}")
        r.raise_for_status()
        data = json.loads(r.text, strict=False)  # objectnamen bevatten soms tabs
        return [{"label": o.get("label"), "key": o.get("objectKey"),
                 "type": (o.get("objectType") or {}).get("name")}
                for o in data.get("objectEntries") or data.get("values") or []]
    raise SystemExit("Geen Assets/Insight-API op deze Jira — geef de software op als "
                     "CI-sleutel (bv. CI-5103).")


# ── issues + cache ───────────────────────────────────────────────────────────


def _load_cache(cache: Path, fingerprint: dict, what: str = "issues") -> dict | None:
    """De cache als die bij precies deze vraag hoort (versie, JQL, velden), anders None."""
    if not cache.exists():
        return None
    try:
        raw = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if {k: raw.get(k) for k in fingerprint} != fingerprint:
        return None
    age = (datetime.now() - datetime.fromisoformat(raw["generated"])).days
    print(f"  {len(raw['issues'])} {what} uit cache ({age} dagen oud; "
          f"--refresh voor een verse fetch)")
    if age > 7:
        warn(f"cache is {age} dagen oud — overweeg --refresh")
    return raw


def _save_cache(cache: Path, fingerprint: dict, **payload) -> None:
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({**fingerprint, "generated": datetime.now()
                                 .isoformat(timespec="seconds"), **payload},
                                ensure_ascii=False), encoding="utf-8")


def fetch_issues(jira: JiraClient, project: str, since: datetime,
                 cache: Path, refresh: bool) -> list[dict]:
    """Alle issues die in het venster afrondden of nog open staan.

    Open werk zit er volledig in (ook als het lang niet is aangeraakt): zonder
    dat kloppen WIP en de To Do-band van de CFD niet. Epics en subtaken zijn
    geen flow-items en vallen af.
    """
    jql = (f'project = "{project}" AND issuetype NOT IN subTaskIssueTypes() '
           f'AND issuetype != Epic AND (resolutiondate >= '
           f'"{since:%Y-%m-%d}" OR resolution IS EMPTY) ORDER BY key ASC')
    fingerprint = {"cache_version": CACHE_VERSION, "jql": jql}

    if not refresh and (raw := _load_cache(cache, fingerprint)):
        return raw["issues"]

    sp = story_points_field(jira)
    fields = "summary,issuetype,status,created,resolutiondate" + (f",{sp}" if sp else "")
    print(f"  JQL: {jql}")
    issues = jira.search_all(jql, fields)
    for issue in issues:  # normaliseer het customfield naar een vaste naam
        issue["fields"]["story_points"] = issue["fields"].pop(sp, None) if sp else None
    _save_cache(cache, fingerprint, issues=issues)
    return issues


def linked_downtime(jira: JiraClient, downtime_field: str) -> dict[str, dict[str, float]]:
    """{gekoppeld issue: {bron-issue: uren}} voor elk issue met een gevuld downtime-veld.

    Gemeten downtime staat niet op de verstoring zelf maar op een aparte melding
    (op ITS: de MIR-melding, "Downtime in uren"), gekoppeld aan de incidenten
    waar die over gaat. Over de hele instance: het zijn er weinig.
    """
    num = downtime_field.removeprefix("customfield_")
    sources = jira.search_all(f"cf[{num}] is not EMPTY",
                              f"issuelinks,{downtime_field}", expand="")
    out: dict[str, dict[str, float]] = {}
    for src in sources:
        hours = src["fields"].get(downtime_field)
        for link in src["fields"].get("issuelinks") or []:
            other = link.get("outwardIssue") or link.get("inwardIssue") or {}
            if other.get("key"):  # twee koppelingen naar hetzelfde issue tellen één keer
                out.setdefault(other["key"], {})[src["key"]] = hours
    return out


def fetch_defects(jira: JiraClient, jql: str, fields: list[str],
                  downtime_field: str | None, cache: Path,
                  refresh: bool) -> tuple[list[dict], dict[str, dict[str, float]]]:
    """(verstoringen mét changelog, gekoppelde downtime), gecachet op JQL en velden."""
    fingerprint = {"cache_version": CACHE_VERSION, "jql": jql, "fields": ",".join(fields),
                   "downtime_field": downtime_field}
    if not refresh and (raw := _load_cache(cache, fingerprint, "verstoringen")):
        return raw["issues"], raw.get("linked_downtime") or {}
    print(f"  JQL: {jql}")
    try:
        issues = jira.search_all(jql, ",".join(fields))
    except requests.HTTPError as exc:
        raise SystemExit(f"Jira weigert de JQL ({jql_error(exc)})") from exc
    linked = linked_downtime(jira, downtime_field) if downtime_field and issues else {}
    _save_cache(cache, fingerprint, issues=issues, linked_downtime=linked)
    return issues, linked


# ── sprints ──────────────────────────────────────────────────────────────────


def closed_sprints(jira: JiraClient, project: str, since: datetime,
                   board: int | None) -> tuple[int | None, list[dict]]:
    """(board-id, afgesloten sprints sinds `since` die op dat board ontstonden).

    Een sprint verschijnt op elk board dat zijn issues toont — ook op kopieën en
    proefboards. Zonder --board telt daarom het board waar de meeste sprints van
    het project hun oorsprong hebben.
    """
    try:
        boards = [board] if board else [b["id"] for b in jira._agile_pages(
            "/rest/agile/1.0/board", {"projectKeyOrId": project, "type": "scrum"})]
        own = {b: [s for s in jira._agile_pages(f"/rest/agile/1.0/board/{b}/sprint",
                                                {"state": "closed"})
                   if s.get("originBoardId", b) == b] for b in boards}
    except requests.RequestException as exc:
        warn(f"sprints niet op te halen ({exc}) — geen sprintmetrics")
        return board, []
    if not own:
        warn(f"{project} heeft geen scrumboard — geen sprintmetrics")
        return None, []
    board = max(own, key=lambda b: len(own[b]))
    since_s = since.strftime("%Y-%m-%d")
    return board, sorted((s for s in own[board]
                          if (s.get("completeDate") or "") >= since_s),
                         key=lambda s: s["completeDate"])


def sprint_report(jira: JiraClient, board: int, sprint_id: int) -> dict | None:
    """De inhoud van Jira's eigen Sprint Report — dezelfde cijfers als in de UI."""
    try:
        return jira.get("/rest/greenhopper/1.0/rapid/charts/sprintreport",
                        {"rapidViewId": board, "sprintId": sprint_id})["contents"]
    except (requests.RequestException, KeyError) as exc:
        warn(f"sprintrapport {sprint_id} niet op te halen ({exc})")
        return None

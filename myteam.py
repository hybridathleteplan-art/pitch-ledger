"""
"My Team": a manager's FPL team, season and leagues, read from the public FPL API.

Nothing here needs a login. The browser cannot call the FPL API itself (it blocks
other websites), so the backend asks FPL and passes the answer on.

Player points per gameweek come from our own database (player_gameweeks), which
is refreshed by the scraper. The squad each week (who was picked, captain, bench,
automatic substitutions, chips) comes live from FPL.
"""
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from database import get_conn

BASE = "https://fantasy.premierleague.com/api"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; PitchLedger/1.0)", "Accept": "application/json"}
TIMEOUT = 12

_cache = {}   # path -> (time, data)
_gate = threading.BoundedSemaphore(4)   # at most 4 requests to FPL at once, so a big league does not trigger 'too many requests'


class FPLError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def _get(path, ttl=120):
    """GET from the FPL API with a small in-memory cache (ttl=None keeps it for the life of the process)."""
    hit = _cache.get(path)
    if hit and (ttl is None or time.time() - hit[0] < ttl):
        return hit[1]
    r = None
    for attempt in range(5):
        try:
            with _gate:
                r = requests.get(BASE + path, headers=HEADERS, timeout=TIMEOUT)
        except requests.RequestException:
            if attempt == 4:
                raise FPLError(502, "Could not reach the FPL website right now. Try again in a minute.")
            time.sleep(0.8 * (attempt + 1))
            continue
        if r.status_code in (429, 500, 502, 503) and attempt < 4:
            try:
                wait = float(r.headers.get("Retry-After", ""))
            except ValueError:
                wait = 0
            time.sleep(min(max(wait, 1.5 * (2 ** attempt)), 10))
            continue
        break
    if r.status_code == 404:
        raise FPLError(404, "FPL could not find that ID.")
    if r.status_code in (403, 429):
        raise FPLError(502, "FPL refused the request (too many requests). Try again in a minute.")
    if r.status_code >= 500:
        raise FPLError(503, "FPL is being updated right now. Try again in a few minutes.")
    if r.status_code != 200:
        raise FPLError(502, f"FPL answered with an error ({r.status_code}).")
    try:
        data = r.json()
    except ValueError:
        raise FPLError(503, "FPL is being updated right now. Try again in a few minutes.")
    _cache[path] = (time.time(), data)
    return data


# --------------------------------------------------------------------------
# overview: team, leagues, history
# --------------------------------------------------------------------------
def _league_rows(items, kind):
    out = []
    for lg in items or []:
        out.append({
            "id": lg.get("id"),
            "name": lg.get("name"),
            "kind": kind,
            "rank": lg.get("entry_rank"),
            "last_rank": lg.get("entry_last_rank"),
            "league_type": lg.get("league_type"),     # 'x' = private invitational, 's' = FPL's own (country, club...)
        })
    return out


def get_team(entry_id):
    entry = _get(f"/entry/{entry_id}/")
    hist = _get(f"/entry/{entry_id}/history/")
    leagues = entry.get("leagues") or {}
    return {
        "entry_id": entry.get("id", entry_id),
        "team_name": entry.get("name"),
        "manager": f'{entry.get("player_first_name", "")} {entry.get("player_last_name", "")}'.strip(),
        "region": entry.get("player_region_name"),
        "overall_points": entry.get("summary_overall_points"),
        "overall_rank": entry.get("summary_overall_rank"),
        "gw_points": entry.get("summary_event_points"),
        "gw_rank": entry.get("summary_event_rank"),
        "current_event": entry.get("current_event"),
        "value": (entry.get("last_deadline_value") or 0) / 10.0,
        "bank": (entry.get("last_deadline_bank") or 0) / 10.0,
        "total_transfers": entry.get("last_deadline_total_transfers"),
        "chips": [{"name": c.get("name"), "event": c.get("event")} for c in hist.get("chips", [])],
        "past_seasons": [{"season": s.get("season_name"), "points": s.get("total_points"), "rank": s.get("rank")}
                         for s in hist.get("past", [])],
        "leagues": _league_rows(leagues.get("classic"), "classic") + _league_rows(leagues.get("h2h"), "h2h"),
    }


# --------------------------------------------------------------------------
# season: every gameweek, captain, bench, per-player totals
# --------------------------------------------------------------------------
_pp_cache = {"t": 0, "v": None}


def _load_player_points():
    """(fpl id -> info, (fpl id, gw) -> (points, minutes), (fpl id, gw) -> (goal, assist, clean-sheet luck)). Cached 5 minutes."""
    if _pp_cache["v"] is not None and time.time() - _pp_cache["t"] < 300:
        return _pp_cache["v"]
    v = _load_player_points_uncached()
    _pp_cache["t"], _pp_cache["v"] = time.time(), v
    return v


def _load_player_points_uncached():
    with get_conn() as conn:
        players = {}
        for r in conn.execute("""
            SELECT p.player_id, p.fpl_id, p.name, p.position, p.code, t.short_name AS team
            FROM players p LEFT JOIN teams t ON t.team_id = p.team_id
        """).fetchall():
            players[r["fpl_id"]] = {"pid": r["player_id"], "name": r["name"], "pos": r["position"],
                                    "code": r["code"], "team": r["team"]}
        by_pid = {v["pid"]: k for k, v in players.items()}
        pts = {}
        for r in conn.execute("""
            SELECT player_id, gameweek, SUM(points) AS pts, SUM(minutes) AS mins
            FROM player_gameweeks GROUP BY player_id, gameweek
        """).fetchall():
            fid = by_pid.get(r["player_id"])
            if fid is not None:
                pts[(fid, r["gameweek"])] = (r["pts"] or 0, r["mins"] or 0)
        luck = _luck_units(conn, by_pid)
    return players, pts, luck


GOAL_PTS = {"GK": 6, "DEF": 6, "MID": 5, "FWD": 4}
CS_PTS = {"GK": 4, "DEF": 4, "MID": 1, "FWD": 0}


def _luck_units(conn, by_pid):
    """
    Per player and gameweek: points that came from luck, before any captain multiplier.
      goals:        (goals - expected goals) x points per goal
      assists:      (assists - expected assists) x 3
      clean sheets: (clean sheet - chance of one) x clean sheet points, from the opponent's xG that match
    "Expected" is scaled so the whole league averages out to zero: luck here means better or worse
    than the typical Premier League player's finishing and defence over the same chances.
    """
    rows = [dict(r) for r in conn.execute("""
        SELECT g.player_id, g.gameweek, g.opponent_team_id AS opp, g.minutes, g.goals, g.assists, g.xg, g.xa,
               g.clean_sheet AS cs, p.team_id AS team, p.position AS pos
        FROM player_gameweeks g JOIN players p ON p.player_id = g.player_id
    """).fetchall()]
    team_xg = {}
    for r in rows:
        if (r["minutes"] or 0) > 0:
            k = (r["team"], r["gameweek"], r["opp"])
            team_xg[k] = team_xg.get(k, 0.0) + (r["xg"] or 0.0)
    # league finishing level per position, so the league as a whole sums to zero luck
    gcal, acal = {}, {}
    for pos in GOAL_PTS:
        sub = [r for r in rows if r["pos"] == pos]
        sx, sg = sum(r["xg"] or 0 for r in sub), sum(r["goals"] or 0 for r in sub)
        sa, sc = sum(r["xa"] or 0 for r in sub), sum(r["assists"] or 0 for r in sub)
        gcal[pos] = sg / sx if sx > 1 else 1.0
        acal[pos] = sc / sa if sa > 1 else 1.0
    # clean sheet chance: exp(-k x opponent xG), with k chosen per position so the average chance equals what really happened
    kpos = {}
    for pos in ("GK", "DEF", "MID"):
        cs_rows = []
        for r in rows:
            if r["pos"] == pos and (r["minutes"] or 0) >= 60:
                oxg = team_xg.get((r["opp"], r["gameweek"], r["team"]))
                if oxg is not None:
                    cs_rows.append((oxg, 1 if r["cs"] else 0))
        k = 1.0
        if len(cs_rows) >= 50:
            target = sum(c for _, c in cs_rows) / len(cs_rows)
            lo, hi = 0.3, 2.0
            for _ in range(40):
                mid = (lo + hi) / 2
                avg = sum(math.exp(-mid * x) for x, _ in cs_rows) / len(cs_rows)
                if avg > target:
                    lo = mid
                else:
                    hi = mid
            k = (lo + hi) / 2
        kpos[pos] = k
    out = {}
    for r in rows:
        fid = by_pid.get(r["player_id"])
        if fid is None:
            continue
        pos = r["pos"]
        lg = ((r["goals"] or 0) - (r["xg"] or 0) * gcal.get(pos, 1.0)) * GOAL_PTS.get(pos, 0)
        la = ((r["assists"] or 0) - (r["xa"] or 0) * acal.get(pos, 1.0)) * 3
        lc = 0.0
        if (r["minutes"] or 0) >= 60 and CS_PTS.get(pos, 0):
            oxg = team_xg.get((r["opp"], r["gameweek"], r["team"]))
            if oxg is not None:
                lc = ((1 if r["cs"] else 0) - math.exp(-kpos.get(pos, 1.0) * oxg)) * CS_PTS[pos]
        key = (fid, r["gameweek"])
        a = out.get(key, (0.0, 0.0, 0.0))
        out[key] = (a[0] + lg, a[1] + la, a[2] + lc)
    return out


def build_gameweek(event, picks_resp, players, pts, luck=None):
    """Work out what each pick really counted for in one gameweek."""
    chip = picks_resp.get("active_chip")
    eh = picks_resp.get("entry_history") or {}
    subs = picks_resp.get("automatic_subs") or []
    sub_in = {s["element_in"] for s in subs}
    sub_out = {s["element_out"] for s in subs}
    picks = sorted(picks_resp.get("picks") or [], key=lambda p: p["position"])

    def info(eid):
        return players.get(eid) or {"name": f"Player {eid}", "pos": "?", "team": "", "code": None}

    cap = next((p["element"] for p in picks if p.get("is_captain")), None)
    vice = next((p["element"] for p in picks if p.get("is_vice_captain")), None)
    cap_mult = 3 if chip == "3xc" else 2
    eff_cap = cap
    if cap is not None and pts.get((cap, event), (0, 0))[1] == 0 and vice is not None \
            and pts.get((vice, event), (0, 0))[1] > 0:
        eff_cap = vice  # captain did not play: the vice-captain gets the armband

    rows = []
    for p in picks:
        eid = p["element"]
        pp, mins = pts.get((eid, event), (0, 0))
        base_mult = p.get("multiplier", 0)
        counted = (base_mult > 0 and eid not in sub_out) or (eid in sub_in)
        mult = 0
        if counted:
            mult = cap_mult if eid == eff_cap else 1
        i = info(eid)
        lg, la, lc = (luck or {}).get((eid, event), (0.0, 0.0, 0.0))
        rows.append({
            "luck_g": mult * lg, "luck_a": mult * la, "luck_c": mult * lc, "luck": mult * (lg + la + lc),
            "id": eid, "name": i["name"], "team": i["team"], "pos": i["pos"], "code": i["code"],
            "slot": p["position"], "starter": p["position"] <= 11,
            "pts": pp, "minutes": mins, "mult": mult, "counted": counted,
            "total": pp * mult,
            "captain": eid == cap, "vice": eid == vice, "armband": eid == eff_cap,
            "sub_in": eid in sub_in, "sub_out": eid in sub_out,
        })

    xi = [r for r in rows if r["counted"]]
    bench = [r for r in rows if not r["counted"]]
    cap_row = next((r for r in rows if r["armband"]), None)
    cap_pts = cap_row["pts"] if cap_row else 0
    extra = cap_pts * (cap_mult - 1) if cap_row else 0
    best = max(xi, key=lambda r: r["pts"]) if xi else None
    regret = max(0, (best["pts"] - cap_pts)) * (cap_mult - 1) if best and cap_row else 0
    computed = sum(r["total"] for r in rows)
    official = eh.get("points")

    return {
        "gw": event,
        "chip": chip,
        "points": official if official is not None else computed,
        "computed": computed,
        "total_points": eh.get("total_points"),
        "rank": eh.get("rank"),
        "overall_rank": eh.get("overall_rank"),
        "bench_points": eh.get("points_on_bench") if eh.get("points_on_bench") is not None else sum(r["pts"] for r in bench),
        "transfers": eh.get("event_transfers"),
        "hit": eh.get("event_transfers_cost") or 0,
        "captain": {"id": cap_row["id"], "name": cap_row["name"], "pts": cap_pts, "mult": cap_mult, "extra": extra,
                    "was_vice": bool(cap_row and cap_row["id"] != cap)} if cap_row else None,
        "best": {"id": best["id"], "name": best["name"], "pts": best["pts"]} if best else None,
        "regret": regret,
        "luck": round(sum(r["luck"] for r in rows), 1),
        "rows": rows,
        "autosubs": [{"in": info(s["element_in"])["name"], "out": info(s["element_out"])["name"]} for s in subs],
    }


def _season_gws(entry_id, workers=8):
    """(entry, history, list of per-gameweek dicts) for one manager."""
    entry = _get(f"/entry/{entry_id}/")
    hist = _get(f"/entry/{entry_id}/history/")
    current = {h["event"]: h for h in hist.get("current", [])}
    events = sorted(current)
    cur_event = entry.get("current_event") or (events[-1] if events else None)
    players, pts, luck = _load_player_points()

    def fetch(ev):
        ttl = None if (cur_event is not None and ev < cur_event) else 120
        return ev, _get(f"/entry/{entry_id}/event/{ev}/picks/", ttl=ttl)

    gws = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        results = list(ex.map(fetch, events))
    for ev, resp in results:
        gw = build_gameweek(ev, resp, players, pts, luck)
        h = current[ev]
        # fall back on the history row where the picks response lacks a field
        if gw["rank"] is None:
            gw["rank"] = h.get("rank")
        if gw["overall_rank"] is None:
            gw["overall_rank"] = h.get("overall_rank")
        if gw["total_points"] is None:
            gw["total_points"] = h.get("total_points")
        gws.append(gw)
    return entry, hist, gws


def _player_totals(gws):
    """Every player a manager owned: weeks, weeks counted, points he scored for them (captain doubling included)."""
    per_player = {}
    for gw in gws:
        for r in gw["rows"]:
            d = per_player.setdefault(r["id"], {"id": r["id"], "name": r["name"], "team": r["team"], "pos": r["pos"],
                                                "code": r["code"], "weeks": 0, "started": 0, "points": 0,
                                                "bench_pts": 0, "captain_extra": 0, "captain_weeks": 0, "luck": 0.0})
            d["weeks"] += 1
            if r["counted"]:
                d["started"] += 1
                d["points"] += r["total"]
                d["luck"] += r["luck"]
            else:
                d["bench_pts"] += r["pts"]
            if r["armband"]:
                d["captain_weeks"] += 1
                d["captain_extra"] += r["pts"] * (r["mult"] - 1)
    for d in per_player.values():
        d["luck"] = round(d["luck"], 1)
    return per_player


def _transfer_analysis(gws, players, pts):
    """
    Transfers worked out from the squads themselves: a player in this week's squad who was not in last week's
    was bought, and one who left was sold. For each, how many points the player bought scored for the manager
    while he stayed, against what the player sold scored over the same weeks.
    Free Hit weeks are skipped (that team lasts one week, then the old squad returns).
    """
    sq = {g["gw"]: {r["id"]: r for r in g["rows"]} for g in gws}
    chip = {g["gw"]: g["chip"] for g in gws}
    out = []
    base = None
    for gw in [g["gw"] for g in gws]:
        if chip[gw] == "freehit":
            continue
        cur = sq[gw]
        if base is not None:
            ins = [e for e in cur if e not in base]
            outs = [e for e in base if e not in cur]
            pool = {}
            for e in outs:
                pool.setdefault(base[e]["pos"], []).append(e)
            for ein in sorted(ins, key=lambda e: cur[e]["slot"]):
                same = pool.get(cur[ein]["pos"]) or []
                if same:
                    eout = same.pop(0)
                else:
                    rest = [x for lst in pool.values() for x in lst]
                    eout = rest[0] if rest else None
                    if eout is not None:
                        pool[base[eout]["pos"]].remove(eout)
                got = raw_in = 0
                first = None
                weeks = []
                g = gw
                while g in sq:
                    if chip.get(g) == "freehit":
                        g += 1
                        continue
                    if ein not in sq[g]:
                        break
                    r = sq[g][ein]
                    got += r["total"]
                    raw_in += r["pts"]
                    if first is None:
                        first = r["pts"]          # raw points in his first week
                    weeks.append(g)
                    g += 1
                raw_out = sum(pts.get((eout, w), (0, 0))[0] for w in weeks) if eout is not None else 0
                def info(eid, row):
                    i = players.get(eid) or {}
                    return {"id": eid, "name": i.get("name", row["name"] if row else f"Player {eid}"),
                            "team": i.get("team", ""), "pos": i.get("pos", "?")}
                out.append({
                    "gw": gw, "chip": chip[gw],
                    "in": info(ein, cur[ein]),
                    "out": info(eout, base[eout]) if eout is not None else {"id": None, "name": "?", "team": "", "pos": "?"},
                    "weeks": len(weeks), "first": first, "scored": raw_in, "got": got, "out_pts": raw_out, "net": raw_in - raw_out,
                })
        base = cur
    return out


def _luck_totals(gws, total_points):
    lg = sum(r["luck_g"] for g in gws for r in g["rows"])
    la = sum(r["luck_a"] for g in gws for r in g["rows"])
    lc = sum(r["luck_c"] for g in gws for r in g["rows"])
    tot = lg + la + lc
    return {"luck_total": round(tot, 1), "luck_goals": round(lg, 1), "luck_assists": round(la, 1),
            "luck_cs": round(lc, 1), "points_no_luck": round((total_points or 0) - tot, 1)}


def get_stats(entry_id):
    """Compact season totals for one manager, used to compare managers in a league."""
    entry, hist, gws = _season_gws(entry_id, workers=6)
    autosub = 0
    for g in gws:
        for r in g["rows"]:
            if r["sub_in"]:
                autosub += r["pts"]
    pts = [g["points"] or 0 for g in gws]
    bb = {g["gw"] for g in gws if g["chip"] == "bboost"}
    players, ppts, _luck = _load_player_points()
    transfers = _transfer_analysis(gws, players, ppts)
    counted_tr = [x for x in transfers if x["weeks"] > 0]
    contrib = sorted(_player_totals(gws).values(), key=lambda d: d["points"], reverse=True)
    return {
        "players": contrib[:25],
        "transfer_list": transfers,
        "counted_total": sum(g["computed"] for g in gws),
        **_luck_totals(gws, gws[-1]["total_points"] if gws else 0),
        "transfer_net": sum(x["net"] for x in counted_tr),
        "transfer_got": sum(x["scored"] for x in counted_tr),      # points the players bought scored since he bought them
        "transfer_counted": sum(x["got"] for x in counted_tr),     # of those, points that actually counted for him
        "entry_id": entry.get("id", entry_id),
        "team_name": entry.get("name"),
        "manager": f'{entry.get("player_first_name", "")} {entry.get("player_last_name", "")}'.strip(),
        "weeks": len(gws),
        "total_points": gws[-1]["total_points"] if gws else 0,
        "captain_extra": sum((g["captain"] or {}).get("extra", 0) for g in gws),
        "captain_total": sum((g["captain"] or {}).get("pts", 0) * (g["captain"] or {}).get("mult", 0) for g in gws),
        "captain_regret": sum(g["regret"] for g in gws),
        "captain_blanks": sum(1 for g in gws if g["captain"] and g["captain"]["pts"] <= 3),
        "bench_points": sum(g["bench_points"] or 0 for g in gws if g["gw"] not in bb),
        "autosub_points": autosub,
        "hits": sum(g["hit"] for g in gws),
        "transfers": sum(g["transfers"] or 0 for g in gws),
        "best_gw": max(pts) if pts else 0,
        "worst_gw": min(pts) if pts else 0,
        "avg_gw": round(sum(pts) / len(pts), 1) if pts else 0,
        "chips": [{"name": g["chip"], "gw": g["gw"]} for g in gws if g["chip"]],
    }


def get_season(entry_id):
    entry, hist, gws = _season_gws(entry_id)

    # ---- season totals ---------------------------------------------------
    per_player = _player_totals(gws)

    bb_weeks = {gw["gw"] for gw in gws if gw["chip"] == "bboost"}
    summary = {
        "weeks": len(gws),
        "total_points": gws[-1]["total_points"] if gws else 0,
        "gross_points": sum(g["points"] or 0 for g in gws),
        "hits_cost": sum(g["hit"] for g in gws),
        "transfers": sum(g["transfers"] or 0 for g in gws),
        "captain_extra": sum((g["captain"] or {}).get("extra", 0) for g in gws),
        "captain_regret": sum(g["regret"] for g in gws),
        "captain_total_points": sum((g["captain"] or {}).get("pts", 0) * (g["captain"] or {}).get("mult", 0) for g in gws),
        "captain_blanks": sum(1 for g in gws if g["captain"] and g["captain"]["pts"] <= 3),
        "bench_points": sum(g["bench_points"] or 0 for g in gws if g["gw"] not in bb_weeks),
        "bench_points_boost": sum(g["bench_points"] or 0 for g in gws if g["gw"] in bb_weeks),
        **_luck_totals(gws, gws[-1]["total_points"] if gws else 0),
        "best_gw": max(gws, key=lambda g: g["points"] or 0)["gw"] if gws else None,
        "worst_gw": min(gws, key=lambda g: g["points"] or 0)["gw"] if gws else None,
    }
    return {
        "summary": summary,
        "gameweeks": gws,
        "players": sorted(per_player.values(), key=lambda d: d["points"], reverse=True),
        "points_note": "Player points come from our database (refreshed every few hours); the squad, captain and chips come live from FPL.",
    }


# --------------------------------------------------------------------------
# leagues
# --------------------------------------------------------------------------
def get_league(league_id, kind="classic", page=1):
    if kind == "h2h":
        data = _get(f"/leagues-h2h/{league_id}/standings/?page_standings={int(page)}", ttl=120)
    else:
        data = _get(f"/leagues-classic/{league_id}/standings/?page_standings={int(page)}", ttl=120)
    st = data.get("standings") or {}
    lg = data.get("league") or {}
    rows = []
    for r in st.get("results", []):
        rows.append({
            "entry": r.get("entry"),
            "team": r.get("entry_name"),
            "manager": r.get("player_name"),
            "rank": r.get("rank"),
            "last_rank": r.get("last_rank"),
            "gw_points": r.get("event_total"),
            "total": r.get("total"),
            "won": r.get("matches_won"), "drawn": r.get("matches_drawn"), "lost": r.get("matches_lost"),
            "points_for": r.get("points_for"),
        })
    return {"id": lg.get("id", league_id), "name": lg.get("name"), "kind": kind,
            "page": st.get("page", page), "has_next": bool(st.get("has_next")), "rows": rows}

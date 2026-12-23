"""
Model accuracy: how far the Predicted-points model is from what really happened.

Two sources of evidence, both stored in epl.db and refreshed by the scraper run:

1. backtest_rows - a rebuild of past predictions. For each finished gameweek N
   (from FIRST_BACKTEST_GW on) we copy the database, delete everything from
   gameweek N onwards, recompute the season totals from the earlier gameweeks
   only, run the normal prediction model on that copy, and compare its
   prediction for gameweek N with the points the player really scored.
   Approximations: yellow cards and saves exist only as season totals, so they
   are scaled by the share of minutes played so far; injury news is unknown
   (everyone is treated as available); penalty / set-piece roles are today's.

2. prediction_log - the exact predictions the live app made, saved every time
   the scraper runs, before the player's team kicks off. Once the gameweek is
   over they are compared with the real points. This starts filling from the
   first run after this file is deployed.

summarize() turns a list of rows into the numbers the Accuracy tab shows.
"""
import math
import os
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone

import database
from database import get_conn

MIN_PRIOR_MINUTES = 300     # only judge players with at least this many minutes before the gameweek
FIRST_BACKTEST_GW = 6       # need a few gameweeks of history before the model means anything
TOP_N = 10

SCHEMA = """
CREATE TABLE IF NOT EXISTS backtest_rows (
    gw INTEGER, player_id INTEGER, name TEXT, team TEXT, position TEXT,
    predicted REAL, actual REAL, baseline REAL, minutes INTEGER, prior_minutes INTEGER,
    PRIMARY KEY (gw, player_id)
);
CREATE TABLE IF NOT EXISTS prediction_log (
    player_id INTEGER, gw INTEGER, name TEXT, team TEXT, position TEXT,
    predicted REAL, exp_min REAL, season_min INTEGER, logged_at TEXT,
    PRIMARY KEY (player_id, gw)
);
"""


# --------------------------------------------------------------------------
# summaries (used by the API, no model code involved)
# --------------------------------------------------------------------------
def _mean(xs):
    return sum(xs) / len(xs) if xs else None


def _corr(xs, ys):
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 0 or syy <= 0:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return sxy / math.sqrt(sxx * syy)


def _r(v, d=2):
    return None if v is None else round(v, d)


def _block(rows):
    pred = [r["predicted"] for r in rows]
    act = [r["actual"] for r in rows]
    errs = [p - a for p, a in zip(pred, act)]
    out = {
        "n": len(rows),
        "avg_pred": _r(_mean(pred)),
        "avg_actual": _r(_mean(act)),
        "bias": _r(_mean(errs)),                       # predicted minus actual, + means model too high
        "mae": _r(_mean([abs(e) for e in errs])),
        "rmse": _r(math.sqrt(_mean([e * e for e in errs])) if errs else None),
        "corr": _r(_corr(pred, act)),
    }
    base = [(r["baseline"], r["actual"]) for r in rows if r.get("baseline") is not None]
    out["baseline_mae"] = _r(_mean([abs(b - a) for b, a in base])) if base else None
    if base:
        out["model_mae_same_rows"] = _r(_mean([abs(r["predicted"] - r["actual"]) for r in rows if r.get("baseline") is not None]))
    return out


def summarize(rows):
    """rows: dicts with gw, player_id, name, team, position, predicted, actual, baseline (optional), minutes."""
    if not rows:
        return None
    out = {"overall": _block(rows)}
    out["overall"]["did_not_play_pct"] = _r(100.0 * sum(1 for r in rows if (r.get("minutes") or 0) == 0) / len(rows), 1)

    played = [r for r in rows if (r.get("minutes") or 0) > 0]
    out["played_only"] = _block(played) if played else None   # same, ignoring games the player missed

    out["by_position"] = []
    for pos in ("GK", "DEF", "MID", "FWD"):
        sub = [r for r in rows if r["position"] == pos]
        if sub:
            b = _block(sub)
            b["position"] = pos
            out["by_position"].append(b)

    out["by_gw"] = []
    for gw in sorted({r["gw"] for r in rows}):
        b = _block([r for r in rows if r["gw"] == gw])
        b["gw"] = gw
        out["by_gw"].append(b)

    out["calibration"] = []
    for lo, hi in ((0, 2), (2, 3), (3, 4), (4, 5), (5, 6), (6, 99)):
        sub = [r for r in rows if lo <= r["predicted"] < hi]
        if sub:
            out["calibration"].append({
                "label": f"{lo}+" if hi == 99 else f"{lo}-{hi}",
                "n": len(sub),
                "avg_pred": _r(_mean([r["predicted"] for r in sub])),
                "avg_actual": _r(_mean([r["actual"] for r in sub])),
            })

    # players the model is consistently wrong about
    per = {}
    for r in rows:
        d = per.setdefault(r["player_id"], {"name": r["name"], "team": r["team"], "position": r["position"], "n": 0, "pred": 0.0, "act": 0.0, "missed": 0})
        d["n"] += 1
        if (r.get("minutes") or 0) == 0:
            d["missed"] += 1
        d["pred"] += r["predicted"]
        d["act"] += r["actual"]
    min_n = 3 if len({r["gw"] for r in rows}) >= 3 else 1
    plist = []
    for d in per.values():
        if d["n"] >= min_n:
            plist.append({
                "name": d["name"], "team": d["team"], "position": d["position"], "n": d["n"],
                "missed": d["missed"],
                "avg_pred": _r(d["pred"] / d["n"]), "avg_actual": _r(d["act"] / d["n"]),
                "diff": _r((d["pred"] - d["act"]) / d["n"]),
            })
    plist.sort(key=lambda x: x["diff"], reverse=True)
    out["players_over"] = plist[:TOP_N]                      # model too high
    out["players_under"] = list(reversed(plist[-TOP_N:])) if plist else []   # model too low

    def miss(r):
        return {"gw": r["gw"], "name": r["name"], "team": r["team"], "position": r["position"],
                "predicted": _r(r["predicted"]), "actual": _r(r["actual"], 0), "minutes": r.get("minutes"),
                "missed": (r.get("minutes") or 0) == 0}
    by_err = sorted(rows, key=lambda r: r["predicted"] - r["actual"])
    out["misses_under"] = [miss(r) for r in by_err[:TOP_N]]          # scored far more than predicted
    out["misses_over"] = [miss(r) for r in reversed(by_err[-TOP_N:])]  # predicted high, scored low
    return out


# --------------------------------------------------------------------------
# reading stored rows
# --------------------------------------------------------------------------
def _complete_gws(conn):
    """Gameweeks in which every fixture is finished."""
    rows = conn.execute("""
        SELECT gameweek, COUNT(*) AS n, SUM(CASE WHEN finished = 1 THEN 1 ELSE 0 END) AS done
        FROM fixtures WHERE gameweek IS NOT NULL GROUP BY gameweek
    """).fetchall()
    return sorted(r["gameweek"] for r in rows if r["n"] and r["n"] == r["done"])


def load_report():
    """What /api/accuracy returns. Never raises: missing tables just mean 'nothing yet'."""
    report = {"backtest": None, "live": None, "min_prior_minutes": MIN_PRIOR_MINUTES}
    try:
        with get_conn() as conn:
            bt = [dict(r) for r in conn.execute("SELECT * FROM backtest_rows").fetchall()]
            if bt:
                s = summarize(bt)
                s["gw_from"] = min(r["gw"] for r in bt)
                s["gw_to"] = max(r["gw"] for r in bt)
                report["backtest"] = s

            logged = conn.execute("SELECT gw, COUNT(*) AS n, MIN(logged_at) AS first FROM prediction_log GROUP BY gw ORDER BY gw").fetchall()
            complete = set(_complete_gws(conn))
            live_rows = [dict(r) for r in conn.execute("""
                SELECT l.gw, l.player_id, l.name, l.team, l.position, l.predicted,
                       a.pts AS actual, a.mins AS minutes
                FROM prediction_log l
                JOIN (SELECT player_id, gameweek, SUM(points) AS pts, SUM(minutes) AS mins
                      FROM player_gameweeks GROUP BY player_id, gameweek) a
                  ON a.player_id = l.player_id AND a.gameweek = l.gw
                WHERE l.season_min >= ?
            """, (MIN_PRIOR_MINUTES,)).fetchall() if r["gw"] in complete]
            report["live"] = {
                "logged": [{"gw": r["gw"], "n": r["n"], "first": r["first"], "finished": r["gw"] in complete} for r in logged],
                "summary": summarize(live_rows),
            }
    except sqlite3.OperationalError:
        pass
    return report


# --------------------------------------------------------------------------
# 1. backtest
# --------------------------------------------------------------------------
def _build_asof_db(src, dst, gw):
    """Copy src to dst and keep only what was known before gameweek `gw`."""
    shutil.copyfile(src, dst)
    c = sqlite3.connect(dst)
    c.row_factory = sqlite3.Row
    cols = {r["name"] for r in c.execute("PRAGMA table_info(players)").fetchall()}

    old = {r["player_id"]: dict(r) for r in c.execute("SELECT * FROM players").fetchall()}
    c.execute("DELETE FROM player_gameweeks WHERE gameweek >= ?", (gw,))
    sums = {r["player_id"]: dict(r) for r in c.execute("""
        SELECT player_id, SUM(minutes) AS minutes, SUM(goals) AS goals, SUM(assists) AS assists,
               SUM(xg) AS xg, SUM(xa) AS xa, SUM(shots) AS shots, SUM(shots_on_target) AS shots_on_target,
               SUM(bonus) AS bonus, SUM(defensive_contribution) AS defensive_contribution,
               SUM(clean_sheet) AS clean_sheets, SUM(red_cards) AS red_cards
        FROM player_gameweeks GROUP BY player_id
    """).fetchall()}

    for pid, o in old.items():
        s = sums.get(pid, {})
        new_min = s.get("minutes") or 0
        upd = {}
        for k in ("minutes", "goals", "assists", "xg", "xa", "shots", "shots_on_target", "bonus",
                  "defensive_contribution", "clean_sheets", "red_cards"):
            if k in cols:
                upd[k] = s.get(k) or 0
        # season-only totals: scale by the share of minutes played so far
        old_min = o.get("minutes") or 0
        share = (new_min / old_min) if old_min else 0.0
        for k in ("yellow_cards", "saves"):
            if k in cols and o.get(k) is not None:
                upd[k] = int(round(o[k] * share))
        if "chance_of_playing" in cols:
            upd["chance_of_playing"] = None
        if "news" in cols:
            upd["news"] = ""
        if "status" in cols:
            upd["status"] = "a"
        if upd:
            sets = ", ".join(f"{k} = ?" for k in upd)
            c.execute(f"UPDATE players SET {sets} WHERE player_id = ?", list(upd.values()) + [pid])

    c.execute("""
        UPDATE fixtures SET
            finished = CASE WHEN gameweek < ? THEN finished ELSE 0 END,
            team_h_score = CASE WHEN gameweek < ? THEN team_h_score ELSE NULL END,
            team_a_score = CASE WHEN gameweek < ? THEN team_a_score ELSE NULL END
        WHERE gameweek IS NOT NULL
    """, (gw, gw, gw))
    c.commit()
    c.close()


def run_backtest(verbose=True):
    from predictions import compute_predictions

    src = database.DB_PATH
    with get_conn() as conn:
        gws = [g for g in _complete_gws(conn) if g >= FIRST_BACKTEST_GW]
        actual_rows = conn.execute("""
            SELECT player_id, gameweek, SUM(points) AS pts, SUM(minutes) AS mins
            FROM player_gameweeks GROUP BY player_id, gameweek
        """).fetchall()
        prior = conn.execute("SELECT player_id, gameweek, points FROM player_gameweeks").fetchall()
    actual = {(r["player_id"], r["gameweek"]): (r["pts"] or 0, r["mins"] or 0) for r in actual_rows}
    pts_by_player = {}
    for r in prior:
        pts_by_player.setdefault(r["player_id"], []).append((r["gameweek"], r["points"] or 0))

    out_rows = []
    tmpdir = tempfile.mkdtemp(prefix="asof_")
    try:
        for gw in gws:
            dst = os.path.join(tmpdir, f"asof_{gw}.db")
            _build_asof_db(src, dst, gw)
            database.DB_PATH = dst
            try:
                preds = compute_predictions(2)
            finally:
                database.DB_PATH = src
            os.remove(dst)
            kept = 0
            for p in preds:
                if (p.get("minutes") or 0) < MIN_PRIOR_MINUTES:
                    continue
                fx = [f for f in p["fixtures"] if f["gw"] == gw]
                if not fx or (p["player_id"], gw) not in actual:
                    continue
                pts, mins = actual[(p["player_id"], gw)]
                hist = [v for g, v in pts_by_player.get(p["player_id"], []) if g < gw]
                out_rows.append((
                    gw, p["player_id"], p["name"], p["team_short"], p["position"],
                    round(sum(f["p"] for f in fx), 3), pts, round(sum(hist) / len(hist), 3) if hist else None,
                    mins, p["minutes"],
                ))
                kept += 1
            if verbose:
                print(f"[accuracy] backtest GW{gw}: {kept} players")
    finally:
        database.DB_PATH = src
        shutil.rmtree(tmpdir, ignore_errors=True)

    with get_conn() as conn:
        conn.execute("DELETE FROM backtest_rows")
        conn.executemany("INSERT OR REPLACE INTO backtest_rows VALUES (?,?,?,?,?,?,?,?,?,?)", out_rows)
    return len(out_rows)


# --------------------------------------------------------------------------
# 2. live log
# --------------------------------------------------------------------------
def log_predictions(verbose=True):
    from predictions import compute_predictions

    preds = compute_predictions(2)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with get_conn() as conn:
        # earliest kickoff of each team's unfinished fixture per gameweek
        ko = {}
        for r in conn.execute("""
            SELECT gameweek, team_h, team_a, kickoff_time FROM fixtures
            WHERE gameweek IS NOT NULL AND finished = 0
        """).fetchall():
            for tid in (r["team_h"], r["team_a"]):
                k = (tid, r["gameweek"])
                if r["kickoff_time"] and (k not in ko or r["kickoff_time"] < ko[k]):
                    ko[k] = r["kickoff_time"]
        existing = {(r["player_id"], r["gw"]) for r in conn.execute("SELECT player_id, gw FROM prediction_log").fetchall()}

        rows, new, refreshed = [], 0, 0
        for p in preds:
            first = p["fixtures"][0]
            gw0 = first["gw"]
            kick = ko.get((p["team_id"], gw0))
            started = (kick is not None and kick <= now)
            key = (p["player_id"], gw0)
            if key in existing and started:
                continue  # the game has kicked off: keep what we said before it
            rows.append((
                p["player_id"], gw0, p["name"], p["team_short"], p["position"],
                round(sum(f["p"] for f in p["fixtures"] if f["gw"] == gw0), 3),
                p["exp_min"], p["minutes"], now,
            ))
            if key in existing:
                refreshed += 1
            else:
                new += 1
        conn.executemany("INSERT OR REPLACE INTO prediction_log VALUES (?,?,?,?,?,?,?,?,?)", rows)
    if verbose:
        print(f"[accuracy] prediction log: {new} new, {refreshed} refreshed")
    return new, refreshed


def run(verbose=True):
    """Called at the end of every scraper run. Failures here never break the data update."""
    with get_conn() as conn:
        conn.executescript(SCHEMA)
    for step in (run_backtest, log_predictions):
        try:
            step(verbose)
        except Exception as e:  # noqa: BLE001
            print(f"[accuracy] {step.__name__} failed: {e}")


if __name__ == "__main__":
    run()

#!/usr/bin/env python3
"""
One-off repair: regrade picks that were repriced after tip-off
==============================================================
Before the tip-off freeze in cbb_model.py (preserve_pick_time_lines), a late rerun of the
daily job repriced games that had already started, sometimes from ratings that included
their own result, while the market line stayed at pick time. results_tracker.py then graded
the pick on that hindsight projection.

This script restores the pick of record for every graded game of a season from git history:
the last version of the pick that was priced before the game tipped. It regrades those
games on their stored final scores and rewrites public/results/results.json. Games whose
graded pick already matches the pre-tip version are left untouched, so it is safe to run
again.

Usage:
    python3 repair_lookahead.py --dry-run     # report what would change, write nothing
    python3 repair_lookahead.py               # repair the current season
    python3 repair_lookahead.py --season 2027

Needs the full git history of picks/ (a shallow clone has too little):
    git fetch --unshallow
"""

import argparse
import glob
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone

import results_tracker as rt

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# If any of these differ between the graded copy and the pre-tip pick, the graded copy was
# repriced (or re-lined, or re-designated) after tip and is rebuilt from the pre-tip pick.
PRICING_FIELDS = ("home_team", "predicted_spread", "predicted_total", "market", "confidence",
                  "value_rating", "model_vs_market", "is_best_bet", "is_home_pick")


def git(*args):
    return subprocess.run(["git", "-C", BASE_DIR, *args], capture_output=True, text=True, check=True).stdout


def parse_time(s):
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def pick_history(season):
    """{game_id: [(priced_at, pick), ...]} oldest first, from every committed version of the
    season's picks files. priced_at is the file's generated_at: when that run projected it."""
    history = {}
    for path in sorted(glob.glob(os.path.join(rt.PICKS_DIR, "picks_*.json"))):
        name = os.path.basename(path)
        m = re.match(r"picks_(\d{4})(\d{2})(\d{2})\.json$", name)
        if not m or rt.season_for(f"{m.group(1)}-{m.group(2)}-{m.group(3)}") != season:
            continue
        seen = set()
        for commit in git("log", "--format=%H", "--reverse", "--", f"picks/{name}").split():
            try:
                data = json.loads(git("show", f"{commit}:picks/{name}"))
                priced_at = parse_time(data["generated_at"])
            except (subprocess.CalledProcessError, ValueError, KeyError):
                continue
            for pick in data.get("picks", []):
                key = (str(pick["game_id"]), data["generated_at"], json.dumps(pick, sort_keys=True))
                if key in seen:
                    continue
                seen.add(key)
                history.setdefault(str(pick["game_id"]), []).append((priced_at, pick))
    for versions in history.values():
        versions.sort(key=lambda v: v[0])
    return history


def pre_tip_pick(game, versions):
    """The pick as last priced before tip-off, with its last closing-line snapshot. None if
    the game was never priced before it tipped."""
    tip = parse_time(game["date"])
    before = [pick for priced_at, pick in versions if priced_at < tip]
    if not before:
        return None
    pick = dict(before[-1])
    # Snapshots are only taken on games that have not tipped, and a later run can hold a
    # newer one. Take it only from versions with the same home team: lines are home-relative.
    for _, later in versions:
        if later.get("home_team") == pick["home_team"] and later.get("closing_line"):
            pick["closing_line"] = later["closing_line"]
    return pick


def final_score(game, pick):
    """The stored final from the pick's point of view (ESPN may have swapped home and away since)."""
    home, away = game["actual_home_score"], game["actual_away_score"]
    if pick["home_team"] != game["home_team"]:
        if pick["home_team"] != game["away_team"]:
            return None
        home, away = away, home
    return {"home_score": home, "away_score": away, "total": home + away, "margin": home - away}


def headline(games, season):
    block = rt._summary_block([g for g in games if g.get("date") and rt.season_for(g["date"]) == season])
    if not block:
        return "no games"
    a, e = block["ats"], block["calibration"].get("ats_by_edge", {})
    edges = "  ".join(f"{k}: {v['w']}-{v['l']} ({v['pct']}%)" for k, v in e.items())
    return (f"ATS {a['w']}-{a['l']}-{a['p']} ({a['pct']}%)  best bets {block['best_bets']['w']}-{block['best_bets']['l']}"
            f"  high {block['by_confidence']['high']['w']}-{block['by_confidence']['high']['l']}"
            f"  medium {block['by_confidence']['medium']['w']}-{block['by_confidence']['medium']['l']}\n"
            f"           by edge  {edges}")


def main():
    ap = argparse.ArgumentParser(description="Regrade picks that were repriced after tip-off")
    ap.add_argument("--season", type=int, help="season to repair (the year it ends), default the current one")
    ap.add_argument("--dry-run", action="store_true", help="report what would change and write nothing")
    args = ap.parse_args()

    if git("rev-parse", "--is-shallow-repository").strip() == "true":
        print("[WARN] shallow clone: picks history may be incomplete. Run `git fetch --unshallow` first.")

    results = rt.load_results()
    games = results["games"]
    if not games:
        sys.exit("[ERROR] no graded games in results.json")
    season = args.season or max(rt.season_for(g["date"]) for g in games if g.get("date"))
    print(f"Season {rt.season_label(season)}")
    print(f"  before:  {headline(games, season)}")

    history = pick_history(season)
    repaired = unchanged = no_history = no_pre_tip = 0
    side_changes = {}
    for i, game in enumerate(games):
        if not game.get("date") or rt.season_for(game["date"]) != season:
            continue
        versions = history.get(str(game["game_id"]))
        if not versions:
            no_history += 1
            continue
        pick = pre_tip_pick(game, versions)
        if pick is None:
            no_pre_tip += 1
            continue
        if all(game.get(k) == pick.get(k) for k in PRICING_FIELDS):
            unchanged += 1
            continue
        score = final_score(game, pick)
        if score is None:
            no_pre_tip += 1
            continue
        regraded = rt.grade_pick(pick, score)
        change = (game.get("ats_result") or "-", regraded.get("ats_result") or "-")
        side_changes[change] = side_changes.get(change, 0) + 1
        games[i] = regraded
        repaired += 1

    print(f"  after:   {headline(games, season)}")
    print(f"  {repaired} games rebuilt from their pre-tip pick, {unchanged} already matched, "
          f"{no_history} with no pick history, {no_pre_tip} never priced before tip (left as is)")
    moved = {f"{a}>{b}": n for (a, b), n in sorted(side_changes.items()) if a != b}
    print(f"  ATS grade changes (old>new, '-' = no bet): {moved or 'none'}")

    if args.dry_run:
        print("[DRY RUN] nothing written")
        return
    if not repaired:
        print("[OK] nothing to repair")
        return
    rt.save_results(results)


if __name__ == "__main__":
    main()

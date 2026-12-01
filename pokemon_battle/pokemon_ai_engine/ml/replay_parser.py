"""Showdown replay parser -> turn-level Policy & Value training dataset (.npz).

Two-pass parser per replay:
  Pass 1: Discover full team rosters and every move revealed by each Pokemon across the battle.
  Pass 2: Reconstruct exact board state at each turn, enumerate legal moves + legal bench switches,
          encode unified features (``features.py``), and record the high-ELO player's chosen action
          index + final game outcome (win=1 / loss=0) + battle_id (for leakage-free train/val split).
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from ..dex_db import FastDexDB, get_fast_dex
from .features import (
    ACTION_DIM,
    MAX_ACTIONS,
    STATE_DIM,
    encode_move_action_features,
    encode_state_features,
    encode_switch_action_features,
)
from ..tactics import (
    clean_id,
    compute_effective_speed,
    detect_team_weather_synergy,
    get_mega_ability,
    is_weather_setter,
    resolve_mega_form,
)

ENGINE_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPLAY_DIR = ENGINE_ROOT / "data" / "replays"
DEFAULT_DATASET_PATH = ENGINE_ROOT / "data" / "dataset.npz"


def _parse_hp_pct(cond: str) -> float:
    if not cond or "fnt" in cond:
        return 0.0
    token = cond.split()[0]
    if "/" in token:
        a, b = token.split("/", 1)
        try:
            cur = float(a)
            mx = float(b)
            return max(0.0, min(100.0, (cur / mx) * 100.0)) if mx > 0 else 0.0
        except ValueError:
            return 100.0
    return 100.0


def _base_nat_max_spe(dex: FastDexDB, species: str) -> int:
    bs = int((dex.get_species(species).get("bs") or {}).get("spe", 80))
    return int(((2 * bs + 31 + 63) + 5) * 1.1)


def _discover_replay_metadata(lines: List[str]) -> Dict[str, Any]:
    players = {"p1": "", "p2": ""}
    winner = ""
    teams: Dict[str, Dict[str, Dict[str, Any]]] = {"p1": {}, "p2": {}}
    # Track nickname -> species key per side
    nick_to_sp: Dict[str, Dict[str, str]] = {"p1": {}, "p2": {}}

    for line in lines:
        if not line.startswith("|"):
            continue
        parts = line.split("|")
        if len(parts) < 2:
            continue
        mt = parts[1]
        if mt == "player" and len(parts) > 3 and parts[2] in ("p1", "p2"):
            pname = parts[3].strip()
            if pname:
                players[parts[2]] = pname
        elif mt == "win" and len(parts) > 2:
            winner = parts[2].strip()
        elif mt == "poke" and len(parts) > 3 and parts[2] in ("p1", "p2"):
            side = parts[2]
            sp = parts[3].split(",")[0].strip()
            key = clean_id(sp)
            if key and key not in teams[side]:
                teams[side][key] = {"name": sp, "moves": [], "ability": "", "item": ""}
        elif mt in ("switch", "drag", "replace") and len(parts) > 3:
            side = parts[2][:2]
            if side not in ("p1", "p2"):
                continue
            nick = parts[2].split(":", 1)[-1].strip()
            sp = parts[3].split(",")[0].strip()
            key = clean_id(sp.replace("-Mega-X", "").replace("-Mega-Y", "").replace("-Mega", ""))
            if key not in teams[side]:
                teams[side][key] = {"name": sp, "moves": [], "ability": "", "item": ""}
            nick_to_sp[side][nick] = key
        elif mt == "move" and len(parts) > 3:
            side = parts[2][:2]
            if side not in ("p1", "p2"):
                continue
            nick = parts[2].split(":", 1)[-1].strip()
            mv = parts[3].strip()
            key = nick_to_sp[side].get(nick)
            if key and key in teams[side] and mv:
                if mv not in teams[side][key]["moves"] and len(teams[side][key]["moves"]) < 4:
                    teams[side][key]["moves"].append(mv)
        elif mt == "-ability" and len(parts) > 3:
            side = parts[2][:2]
            if side in ("p1", "p2"):
                nick = parts[2].split(":", 1)[-1].strip()
                key = nick_to_sp[side].get(nick)
                if key and key in teams[side]:
                    teams[side][key]["ability"] = parts[3].strip()

    return {"players": players, "winner": winner, "teams": teams}


def parse_single_replay(
    replay_path: Path,
    dex: FastDexDB,
    *,
    min_rating: int = 1400,
) -> List[Dict[str, Any]]:
    """Parse one replay JSON into a list of raw decision samples (both p1 & p2 perspectives)."""
    try:
        raw = json.loads(replay_path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return []
    rating = int(raw.get("rating") or raw.get("_meta_rating") or 0)
    if rating and rating < min_rating:
        return []
    log = str(raw.get("log") or "")
    if not log:
        return []
    lines = log.split("\n")
    meta = _discover_replay_metadata(lines)
    raw_players = raw.get("players") or []
    if len(raw_players) >= 2:
        if not meta["players"]["p1"]:
            meta["players"]["p1"] = str(raw_players[0] or "").strip()
        if not meta["players"]["p2"]:
            meta["players"]["p2"] = str(raw_players[1] or "").strip()
    winner = meta["winner"]
    if not winner or not meta["players"]["p1"] or not meta["players"]["p2"]:
        return []

    win_side = "p1" if winner.lower() == meta["players"]["p1"].lower() else (
        "p2" if winner.lower() == meta["players"]["p2"].lower() else ""
    )
    if not win_side:
        return []

    battle_id = str(raw.get("id") or replay_path.stem)

    # Mutable live state
    sides: Dict[str, Dict[str, Any]] = {}
    for s in ("p1", "p2"):
        roster = {}
        for k, info in meta["teams"][s].items():
            roster[k] = {
                "key": k,
                "name": info["name"],
                "hp_percent": 100.0,
                "status": None,
                "moves": list(info["moves"]),
                "ability": info.get("ability") or "",
                "item": info.get("item") or "",
            }
        sides[s] = {
            "roster": roster,
            "active_key": "",
            "nick_to_key": {},
            "boosts": {"atk": 0, "def": 0, "spa": 0, "spd": 0, "spe": 0},
            "side_conditions": {"stealthrock": False, "spikes": 0, "toxicspikes": 0, "stickyweb": False, "tailwind": False},
            "recent_switches": [],
        }

    field: Dict[str, Any] = {"weather": None, "terrain": None, "trickroom": False}
    turn_num = 0
    # Snapshot taken at start of each |turn|N, paired with first voluntary action of p1 & p2 in turn N
    turn_snapshot: Optional[Dict[str, Any]] = None
    turn_first_action: Dict[str, Optional[Tuple[str, str]]] = {"p1": None, "p2": None}
    turn_fainted_before_act: Dict[str, bool] = {"p1": False, "p2": False}
    samples: List[Dict[str, Any]] = []

    def _snapshot_state() -> Dict[str, Any]:
        snap_sides = {}
        for s in ("p1", "p2"):
            snap_sides[s] = {
                "roster": {k: dict(v) for k, v in sides[s]["roster"].items()},
                "active_key": sides[s]["active_key"],
                "boosts": dict(sides[s]["boosts"]),
                "side_conditions": dict(sides[s]["side_conditions"]),
                "recent_switches": sum(1 for a in sides[s]["recent_switches"][-4:] if a == "switch"),
            }
        return {"turn": turn_num, "sides": snap_sides, "field": dict(field)}

    def _flush_turn_samples() -> None:
        if turn_snapshot is None or turn_snapshot["turn"] <= 0:
            return
        for my_s, opp_s in (("p1", "p2"), ("p2", "p1")):
            chosen = turn_first_action.get(my_s)
            if chosen is None:
                continue
            act_kind, act_val = chosen
            ms = turn_snapshot["sides"][my_s]
            os_ = turn_snapshot["sides"][opp_s]
            my_ak = ms["active_key"]
            opp_ak = os_["active_key"]
            if not my_ak or not opp_ak or my_ak not in ms["roster"] or opp_ak not in os_["roster"]:
                continue
            my_act = ms["roster"][my_ak]
            opp_act = os_["roster"][opp_ak]
            if my_act["hp_percent"] <= 0 or opp_act["hp_percent"] <= 0:
                continue

            my_team_all = list(ms["roster"].values())
            opp_team_all = list(os_["roster"].values())
            my_bench = [p for k, p in ms["roster"].items() if k != my_ak and p["hp_percent"] > 0]
            fainted_allies = sum(1 for p in my_team_all if p["hp_percent"] <= 0)
            fld = turn_snapshot["field"]
            wsyn = detect_team_weather_synergy(my_team_all, fld)
            arch = wsyn["archetype"]

            # Effective speeds
            our_eff_spe = compute_effective_speed(
                my_act["name"],
                _base_nat_max_spe(dex, my_act["name"]),
                spe_stage=ms["boosts"].get("spe", 0),
                is_tailwind=ms["side_conditions"].get("tailwind", False),
                field=fld,
                ability=my_act.get("ability") or get_mega_ability(my_act["name"]),
                status=my_act.get("status"),
            )
            opp_eff_spe = compute_effective_speed(
                opp_act["name"],
                _base_nat_max_spe(dex, opp_act["name"]),
                spe_stage=os_["boosts"].get("spe", 0),
                is_tailwind=os_["side_conditions"].get("tailwind", False),
                field=fld,
                ability=opp_act.get("ability") or get_mega_ability(opp_act["name"]),
                status=opp_act.get("status"),
            )
            is_tr = bool(fld.get("trickroom"))
            opp_moves = list(opp_act.get("moves") or [])
            opp_max_threat = 0.0
            opp_faster_threat = False
            for om in opp_moves[:4]:
                _, mx, _, _ = dex.estimate_damage_pct(
                    opp_act["name"], my_act["name"], om,
                    attacker_ability=opp_act.get("ability") or get_mega_ability(opp_act["name"]) or "",
                    defender_ability=my_act.get("ability") or get_mega_ability(my_act["name"]) or "",
                    attacker_boosts=os_["boosts"], defender_boosts=ms["boosts"],
                    attacker_status=opp_act.get("status"), field=fld,
                )
                if mx > opp_max_threat:
                    opp_max_threat = mx
                    mp = int(dex.get_move(om).get("prio") or 0)
                    opp_faster_threat = (mp > 0) or (opp_eff_spe < our_eff_spe if is_tr else opp_eff_spe > our_eff_spe)

            in_lethal = opp_faster_threat and opp_max_threat >= my_act["hp_percent"] * 0.96

            state_vec = encode_state_features(
                my_active=my_act,
                opp_active=opp_act,
                my_team_all=my_team_all,
                opp_team_all=opp_team_all,
                my_boosts=ms["boosts"],
                opp_boosts=os_["boosts"],
                my_status=my_act.get("status"),
                opp_status=opp_act.get("status"),
                field=fld,
                my_side_conditions=ms["side_conditions"],
                opp_side_conditions=os_["side_conditions"],
                turn_number=turn_snapshot["turn"],
                fainted_allies=fainted_allies,
                recent_switches=ms["recent_switches"],
                in_lethal_danger=in_lethal,
                dex=dex,
            )

            # Build legal candidates: moves + alive bench switches
            cand_vecs: List[np.ndarray] = []
            cand_entities: List[Tuple[str, str]] = []  # ("move", move_id) or ("switch", species_id)
            target_idx = -1

            my_moves = list(my_act.get("moves") or [])
            if act_kind == "move" and act_val not in my_moves:
                my_moves.append(act_val)
            my_moves = my_moves[:4]

            my_is_setter_w = is_weather_setter(my_act["name"], arch) and wsyn["weather_active"]
            for mv in my_moves:
                mv_info = dex.get_move(mv)
                is_st = mv_info.get("cat") == "Status"
                prio = int(mv_info.get("prio") or 0)
                if clean_id(mv) == "grassyglide" and str(fld.get("terrain") or "").lower() == "grassy":
                    prio = max(prio, 1)
                mn, mx, eff, is_stab = dex.estimate_damage_pct(
                    my_act["name"], opp_act["name"], mv,
                    attacker_ability=my_act.get("ability") or get_mega_ability(my_act["name"]) or "",
                    defender_ability=opp_act.get("ability") or get_mega_ability(opp_act["name"]) or "",
                    attacker_boosts=ms["boosts"], defender_boosts=os_["boosts"],
                    attacker_status=my_act.get("status"), field=fld,
                    fainted_allies=fainted_allies,
                )
                faster = (prio > 0) or (our_eff_spe < opp_eff_spe if is_tr else our_eff_spe >= opp_eff_spe)
                is_imm = (not is_st) and (mx <= 0.0)
                fvec = encode_move_action_features(
                    move_name=mv,
                    min_pct=mn,
                    max_pct=mx,
                    opp_hp=opp_act["hp_percent"],
                    is_immune=is_imm,
                    faster=faster,
                    priority=prio,
                    is_status=is_st,
                    is_stab=is_stab,
                    eff_mult=eff,
                    opp_name=opp_act["name"],
                    opp_status=opp_act.get("status"),
                    in_lethal_danger=in_lethal,
                    my_hp=my_act["hp_percent"],
                    my_is_setter_in_weather=my_is_setter_w,
                    fainted_allies=fainted_allies,
                )
                if act_kind == "move" and clean_id(mv) == clean_id(act_val):
                    target_idx = len(cand_vecs)
                cand_vecs.append(fvec)
                cand_entities.append(("move", clean_id(mv)))

            for bp in my_bench[: MAX_ACTIONS - len(cand_vecs)]:
                haz = dex.hazard_damage_pct(bp["name"], ms["side_conditions"], item=bp.get("item", ""))
                worst_in = 0.0
                all_imm = True if opp_moves else False
                for om in opp_moves[:4]:
                    _, mx_in, _, _ = dex.estimate_damage_pct(
                        opp_act["name"], bp["name"], om,
                        attacker_ability=opp_act.get("ability") or get_mega_ability(opp_act["name"]) or "",
                        defender_ability=bp.get("ability") or get_mega_ability(bp["name"]) or "",
                        attacker_boosts=os_["boosts"], field=fld,
                    )
                    if mx_in > worst_in:
                        worst_in = mx_in
                    if mx_in > 0:
                        all_imm = False
                best_out = 0.0
                for bm in (bp.get("moves") or [])[:4]:
                    _, mx_out, _, _ = dex.estimate_damage_pct(
                        bp["name"], opp_act["name"], bm,
                        attacker_ability=bp.get("ability") or get_mega_ability(bp["name"]) or "",
                        defender_ability=opp_act.get("ability") or get_mega_ability(opp_act["name"]) or "",
                        defender_boosts=os_["boosts"], field=fld, fainted_allies=fainted_allies,
                    )
                    if mx_out > best_out:
                        best_out = mx_out
                b_spe = compute_effective_speed(
                    bp["name"], _base_nat_max_spe(dex, bp["name"]),
                    field=fld, ability=bp.get("ability") or get_mega_ability(bp["name"]),
                    status=bp.get("status"),
                )
                b_fast = b_spe < opp_eff_spe if is_tr else b_spe >= opp_eff_spe
                svec = encode_switch_action_features(
                    bench_name=bp["name"],
                    bench_hp=bp["hp_percent"],
                    hazard_dmg=haz,
                    worst_in_pct=worst_in,
                    best_out_pct=best_out,
                    opp_hp=opp_act["hp_percent"],
                    is_immune_wall=all_imm,
                    bench_faster=b_fast,
                    in_lethal_danger=in_lethal,
                    my_hp=my_act["hp_percent"],
                    recent_switches=ms["recent_switches"],
                    archetype=arch,
                    weather_active=wsyn["weather_active"],
                )
                if act_kind == "switch" and bp["key"] == act_val:
                    target_idx = len(cand_vecs)
                cand_vecs.append(svec)
                cand_entities.append(("switch", clean_id(bp["name"])))

            if target_idx < 0 or len(cand_vecs) < 2:
                continue

            samples.append(
                {
                    "battle_id": battle_id,
                    "rating": rating,
                    "my_species": clean_id(my_act["name"]),
                    "opp_species": clean_id(opp_act["name"]),
                    "state": state_vec,
                    "actions": cand_vecs,
                    "entities": cand_entities,
                    "target_idx": target_idx,
                    "win_label": 1.0 if my_s == win_side else 0.0,
                }
            )

    # Pass 2: replay protocol step by step
    for line in lines:
        if not line.startswith("|"):
            continue
        parts = line.split("|")
        if len(parts) < 2:
            continue
        mt = parts[1]

        if mt == "turn" and len(parts) > 2:
            _flush_turn_samples()
            turn_num = int(parts[2]) if parts[2].isdigit() else turn_num + 1
            turn_snapshot = _snapshot_state()
            turn_first_action = {"p1": None, "p2": None}
            turn_fainted_before_act = {"p1": False, "p2": False}
        elif mt in ("switch", "drag", "replace") and len(parts) > 3:
            side = parts[2][:2]
            if side not in ("p1", "p2"):
                continue
            nick = parts[2].split(":", 1)[-1].strip()
            sp = parts[3].split(",")[0].strip()
            hp = _parse_hp_pct(parts[4]) if len(parts) > 4 else 100.0
            key = clean_id(sp.replace("-Mega-X", "").replace("-Mega-Y", "").replace("-Mega", ""))
            if key not in sides[side]["roster"]:
                sides[side]["roster"][key] = {
                    "key": key, "name": sp, "hp_percent": hp, "status": None,
                    "moves": [], "ability": get_mega_ability(sp) or "", "item": "",
                }
            sides[side]["roster"][key]["name"] = sp
            sides[side]["roster"][key]["hp_percent"] = hp
            if get_mega_ability(sp):
                sides[side]["roster"][key]["ability"] = get_mega_ability(sp)
            sides[side]["nick_to_key"][nick] = key

            # Record voluntary switch (NOT drag/replace, NOT post-faint switch, NOT pivot switch after a move)
            if (
                mt == "switch"
                and turn_num > 0
                and turn_first_action[side] is None
                and not turn_fainted_before_act[side]
                and sides[side]["active_key"] != key
            ):
                turn_first_action[side] = ("switch", key)
                sides[side]["recent_switches"].append("switch")

            sides[side]["active_key"] = key
            sides[side]["boosts"] = {"atk": 0, "def": 0, "spa": 0, "spd": 0, "spe": 0}
        elif mt == "move" and len(parts) > 3:
            side = parts[2][:2]
            if side not in ("p1", "p2"):
                continue
            mv = parts[3].strip()
            if turn_num > 0 and turn_first_action[side] is None and mv:
                turn_first_action[side] = ("move", mv)
                sides[side]["recent_switches"].append("move")
        elif mt == "faint" and len(parts) > 2:
            side = parts[2][:2]
            if side in ("p1", "p2"):
                ak = sides[side]["active_key"]
                if ak and ak in sides[side]["roster"]:
                    sides[side]["roster"][ak]["hp_percent"] = 0.0
                if turn_first_action[side] is None:
                    turn_fainted_before_act[side] = True
        elif mt in ("-damage", "-heal") and len(parts) > 3:
            side = parts[2][:2]
            if side in ("p1", "p2"):
                ak = sides[side]["active_key"]
                if ak and ak in sides[side]["roster"]:
                    sides[side]["roster"][ak]["hp_percent"] = _parse_hp_pct(parts[3])
        elif mt == "-mega" and len(parts) > 3:
            side = parts[2][:2]
            if side in ("p1", "p2"):
                ak = sides[side]["active_key"]
                sp_raw = parts[3].split(",")[0].strip()
                stone = parts[4].strip() if len(parts) > 4 else ""
                mform = resolve_mega_form(sp_raw, stone)
                if ak and ak in sides[side]["roster"]:
                    sides[side]["roster"][ak]["name"] = mform
                    mab = get_mega_ability(mform)
                    if mab:
                        sides[side]["roster"][ak]["ability"] = mab
        elif mt == "detailschange" and len(parts) > 3:
            side = parts[2][:2]
            if side in ("p1", "p2"):
                ak = sides[side]["active_key"]
                sp = parts[3].split(",")[0].strip()
                if ak and ak in sides[side]["roster"]:
                    sides[side]["roster"][ak]["name"] = sp
                    mab = get_mega_ability(sp)
                    if mab:
                        sides[side]["roster"][ak]["ability"] = mab
        elif mt in ("-boost", "-unboost") and len(parts) > 4:
            side = parts[2][:2]
            if side in ("p1", "p2"):
                st = parts[3].lower()
                amt = int(parts[4]) if parts[4].lstrip("-").isdigit() else 1
                if st in sides[side]["boosts"]:
                    if mt == "-boost":
                        sides[side]["boosts"][st] = min(6, sides[side]["boosts"][st] + amt)
                    else:
                        sides[side]["boosts"][st] = max(-6, sides[side]["boosts"][st] - amt)
        elif mt == "-clearboost" and len(parts) > 2:
            side = parts[2][:2]
            if side in ("p1", "p2"):
                sides[side]["boosts"] = {"atk": 0, "def": 0, "spa": 0, "spd": 0, "spe": 0}
        elif mt == "-status" and len(parts) > 3:
            side = parts[2][:2]
            if side in ("p1", "p2"):
                ak = sides[side]["active_key"]
                if ak and ak in sides[side]["roster"]:
                    sides[side]["roster"][ak]["status"] = parts[3].lower()
        elif mt == "-curestatus" and len(parts) > 2:
            side = parts[2][:2]
            if side in ("p1", "p2"):
                ak = sides[side]["active_key"]
                if ak and ak in sides[side]["roster"]:
                    sides[side]["roster"][ak]["status"] = None
        elif mt == "-weather" and len(parts) > 2:
            w = parts[2].lower()
            if "rain" in w:
                field["weather"] = "Rain"
            elif "sun" in w:
                field["weather"] = "Sun"
            elif "sand" in w:
                field["weather"] = "Sand"
            elif "snow" in w or "hail" in w:
                field["weather"] = "Snow"
            elif "none" in w:
                field["weather"] = None
        elif mt in ("-fieldstart", "-fieldend") and len(parts) > 2:
            tn = parts[2].lower()
            act = mt == "-fieldstart"
            if "trick room" in tn or "trickroom" in tn:
                field["trickroom"] = act
            elif act:
                for k, lbl in (("psychic", "Psychic"), ("electric", "Electric"), ("grassy", "Grassy"), ("misty", "Misty")):
                    if k in tn:
                        field["terrain"] = lbl
            else:
                field["terrain"] = None
        elif mt in ("-sidestart", "-sideend") and len(parts) > 3:
            side = parts[2][:2]
            if side in ("p1", "p2"):
                eff = parts[3].lower()
                add = mt == "-sidestart"
                sc = sides[side]["side_conditions"]
                if "stealth rock" in eff or "stealthrock" in eff:
                    sc["stealthrock"] = add
                elif "toxic spikes" in eff:
                    sc["toxicspikes"] = min(2, sc["toxicspikes"] + 1) if add else 0
                elif "spikes" in eff:
                    sc["spikes"] = min(3, sc["spikes"] + 1) if add else 0
                elif "sticky web" in eff:
                    sc["stickyweb"] = add
                elif "tailwind" in eff:
                    sc["tailwind"] = add

    _flush_turn_samples()
    return samples


def build_dataset_from_replays(
    *,
    replay_dir: Path = DEFAULT_REPLAY_DIR,
    out_path: Path = DEFAULT_DATASET_PATH,
    project_dir: Optional[str] = None,
    min_rating: int = 1400,
    max_species_vocab: int = 400,
    max_move_vocab: int = 500,
) -> Dict[str, Any]:
    dex = get_fast_dex(project_dir=project_dir)
    files = sorted(replay_dir.glob("*.json"))
    all_samples: List[Dict[str, Any]] = []
    parsed_battles = 0
    for idx, fp in enumerate(files, 1):
        s = parse_single_replay(fp, dex, min_rating=min_rating)
        if s:
            parsed_battles += 1
            all_samples.extend(s)
        if idx % 100 == 0 or idx == len(files):
            print(f"[parser] parsed {idx}/{len(files)} replays -> {len(all_samples)} turn samples")

    if not all_samples:
        raise RuntimeError(f"No valid replay samples found in {replay_dir}")

    # Build vocabularies (0 = <UNK>)
    sp_counter: Counter = Counter()
    mv_counter: Counter = Counter()
    for s in all_samples:
        sp_counter[s["my_species"]] += 1
        sp_counter[s["opp_species"]] += 1
        for kind, eid in s["entities"]:
            if kind == "move":
                mv_counter[eid] += 1
            else:
                sp_counter[eid] += 1

    species_vocab = {sp: i + 1 for i, (sp, _) in enumerate(sp_counter.most_common(max_species_vocab))}
    move_vocab = {mv: i + 1 for i, (mv, _) in enumerate(mv_counter.most_common(max_move_vocab))}

    n = len(all_samples)
    states = np.zeros((n, STATE_DIM), dtype=np.float32)
    my_sp_ids = np.zeros((n,), dtype=np.int64)
    opp_sp_ids = np.zeros((n,), dtype=np.int64)
    actions = np.zeros((n, MAX_ACTIONS, ACTION_DIM), dtype=np.float32)
    action_mask = np.zeros((n, MAX_ACTIONS), dtype=np.bool_)
    action_is_switch = np.zeros((n, MAX_ACTIONS), dtype=np.bool_)
    action_entity_ids = np.zeros((n, MAX_ACTIONS), dtype=np.int64)
    targets = np.zeros((n,), dtype=np.int64)
    win_labels = np.zeros((n,), dtype=np.float32)
    battle_ids = np.empty((n,), dtype=object)
    ratings = np.zeros((n,), dtype=np.int32)

    for i, s in enumerate(all_samples):
        states[i] = s["state"]
        my_sp_ids[i] = species_vocab.get(s["my_species"], 0)
        opp_sp_ids[i] = species_vocab.get(s["opp_species"], 0)
        targets[i] = int(s["target_idx"])
        win_labels[i] = float(s["win_label"])
        battle_ids[i] = s["battle_id"]
        ratings[i] = int(s["rating"])
        for j, (vec, (kind, eid)) in enumerate(zip(s["actions"], s["entities"])):
            if j >= MAX_ACTIONS:
                break
            actions[i, j] = vec
            action_mask[i, j] = True
            if kind == "switch":
                action_is_switch[i, j] = True
                action_entity_ids[i, j] = species_vocab.get(eid, 0)
            else:
                action_is_switch[i, j] = False
                action_entity_ids[i, j] = move_vocab.get(eid, 0)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        out_path,
        states=states,
        my_sp_ids=my_sp_ids,
        opp_sp_ids=opp_sp_ids,
        actions=actions,
        action_mask=action_mask,
        action_is_switch=action_is_switch,
        action_entity_ids=action_entity_ids,
        targets=targets,
        win_labels=win_labels,
        battle_ids=battle_ids,
        ratings=ratings,
        species_vocab_json=json.dumps(species_vocab),
        move_vocab_json=json.dumps(move_vocab),
    )
    summary = {
        "replays_scanned": len(files),
        "replays_parsed": parsed_battles,
        "turn_samples": n,
        "species_vocab_size": len(species_vocab),
        "move_vocab_size": len(move_vocab),
        "avg_rating": round(float(ratings.mean()), 1) if n else 0.0,
        "dataset_path": str(out_path),
    }
    print("[parser] DONE:", json.dumps(summary, ensure_ascii=False))
    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description="Parse PS replays into PyTorch training dataset (.npz)")
    ap.add_argument("--replay-dir", type=str, default=str(DEFAULT_REPLAY_DIR))
    ap.add_argument("--out", type=str, default=str(DEFAULT_DATASET_PATH))
    ap.add_argument("--project-dir", type=str, default=None)
    ap.add_argument("--min-rating", type=int, default=1400)
    args = ap.parse_args()
    build_dataset_from_replays(
        replay_dir=Path(args.replay_dir),
        out_path=Path(args.out),
        project_dir=args.project_dir,
        min_rating=args.min_rating,
    )


if __name__ == "__main__":
    main()

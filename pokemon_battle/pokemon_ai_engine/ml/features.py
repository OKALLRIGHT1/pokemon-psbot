"""Unified state & candidate-action feature engineering (100% train-serve aligned).

Both ``replay_parser.py`` (offline training on PS replays) and ``inference.py``
(live turn evaluation inside ``tactics.py``) construct tensors using the exact
same ``encode_state_features`` and ``encode_action_features`` functions.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from ..dex_db import FastDexDB
from ..tactics import (
    PHYSICAL_ATTACKERS,
    SPECIAL_ATTACKERS,
    clean_id,
    clean_species_key,
    detect_team_weather_synergy,
    is_weather_setter,
    is_weather_sweeper,
)

STATE_DIM = 52
ACTION_DIM = 28
MAX_ACTIONS = 10  # up to 4 moves + up to 5 bench switches (+1 slack)

PIVOT_MOVES = {"uturn", "voltswitch", "flipturn", "chillyreception", "teleport", "partingshot", "shedtail"}
HAZARD_MOVES = {"stealthrock", "spikes", "toxicspikes", "stickyweb"}
SETUP_MOVES = {
    "swordsdance", "nastyplot", "calmmind", "dragondance", "quiverdance",
    "bulkup", "agility", "growth", "shellsmash", "irondefense", "bellydrum", "curse",
}
RECOVERY_MOVES = {
    "roost", "recover", "slackoff", "softboiled", "wish", "synthesis",
    "moonlight", "morningsun", "shoreup", "painsplit", "rest", "strengthsap",
}
STATUS_INFLICT_MOVES = {"willowisp", "thunderwave", "toxic", "spore", "sleeppowder", "glare", "yawn", "stunspore"}


def _mon_summary_vec(
    poke: Dict[str, Any],
    boosts: Dict[str, int],
    status: Optional[str],
    dex: FastDexDB,
    archetype: Optional[str],
) -> List[float]:
    name = str(poke.get("name") or "")
    sp = dex.get_species(name)
    bs = sp.get("bs") or {}
    hp = float(poke.get("hp_percent", 100.0)) / 100.0
    st = str(status or "").lower()
    return [
        max(0.0, min(1.0, hp)),
        max(-1.0, min(1.0, float(boosts.get("atk", 0)) / 6.0)),
        max(-1.0, min(1.0, float(boosts.get("def", 0)) / 6.0)),
        max(-1.0, min(1.0, float(boosts.get("spa", 0)) / 6.0)),
        max(-1.0, min(1.0, float(boosts.get("spd", 0)) / 6.0)),
        max(-1.0, min(1.0, float(boosts.get("spe", 0)) / 6.0)),
        1.0 if st == "brn" else 0.0,
        1.0 if st == "par" else 0.0,
        1.0 if st in ("tox", "psn") else 0.0,
        1.0 if st in ("slp", "frz") else 0.0,
        min(1.5, float(bs.get("spe", 80)) / 150.0),
        min(1.5, float(bs.get("atk", 80)) / 150.0),
        min(1.5, float(bs.get("spa", 80)) / 150.0),
        min(1.5, (float(bs.get("hp", 80)) + float(bs.get("def", 80)) + float(bs.get("spd", 80))) / 360.0),
        1.0 if "-mega" in name.lower() else 0.0,
        1.0 if is_weather_setter(name, archetype) else 0.0,
        1.0 if is_weather_sweeper(name, archetype) else 0.0,
    ]


def encode_state_features(
    *,
    my_active: Dict[str, Any],
    opp_active: Dict[str, Any],
    my_team_all: List[Dict[str, Any]],
    opp_team_all: List[Dict[str, Any]],
    my_boosts: Dict[str, int],
    opp_boosts: Dict[str, int],
    my_status: Optional[str],
    opp_status: Optional[str],
    field: Dict[str, Any],
    my_side_conditions: Dict[str, Any],
    opp_side_conditions: Dict[str, Any],
    turn_number: int,
    fainted_allies: int,
    recent_switches: int,
    in_lethal_danger: bool,
    dex: FastDexDB,
) -> np.ndarray:
    """Build fixed 52-dim float32 state feature vector."""
    wsyn = detect_team_weather_synergy(my_team_all, field)
    arch = wsyn["archetype"]
    my_vec = _mon_summary_vec(my_active, my_boosts, my_status, dex, arch)
    opp_vec = _mon_summary_vec(opp_active, opp_boosts, opp_status, dex, None)

    my_alive = sum(1 for p in my_team_all if float(p.get("hp_percent", 0)) > 0)
    opp_alive = sum(1 for p in opp_team_all if float(p.get("hp_percent", 0)) > 0)
    my_hp_sum = sum(max(0.0, float(p.get("hp_percent", 0))) for p in my_team_all) / 600.0
    opp_hp_sum = sum(max(0.0, float(p.get("hp_percent", 0))) for p in opp_team_all) / 600.0

    w = str(field.get("weather") or "").lower()
    t = str(field.get("terrain") or "").lower()
    glob = [
        min(1.0, my_alive / 6.0),
        min(1.0, opp_alive / 6.0),
        min(1.0, my_hp_sum),
        min(1.0, opp_hp_sum),
        min(1.0, float(turn_number) / 40.0),
        1.0 if "rain" in w else 0.0,
        1.0 if "sun" in w else 0.0,
        1.0 if "sand" in w else 0.0,
        1.0 if ("snow" in w or "hail" in w) else 0.0,
        1.0 if "psychic" in t else 0.0,
        1.0 if "grassy" in t else 0.0,
        1.0 if "electric" in t else 0.0,
        1.0 if my_side_conditions.get("stealthrock") else 0.0,
        1.0 if opp_side_conditions.get("stealthrock") else 0.0,
        min(1.0, float(my_side_conditions.get("spikes", 0)) / 3.0),
        min(1.0, float(opp_side_conditions.get("spikes", 0)) / 3.0),
        1.0 if field.get("trickroom") else 0.0,
        1.0 if in_lethal_danger else 0.0,
    ]
    vec = my_vec + opp_vec + glob
    assert len(vec) == STATE_DIM, f"Expected {STATE_DIM}, got {len(vec)}"
    return np.asarray(vec, dtype=np.float32)


def encode_move_action_features(
    *,
    move_name: str,
    min_pct: float,
    max_pct: float,
    opp_hp: float,
    is_immune: bool,
    faster: bool,
    priority: int,
    is_status: bool,
    is_stab: bool,
    eff_mult: float,
    opp_name: str,
    opp_status: Optional[str],
    in_lethal_danger: bool,
    my_hp: float,
    my_is_setter_in_weather: bool,
    fainted_allies: int,
) -> np.ndarray:
    """Build fixed 28-dim float32 feature vector for a Move candidate."""
    mid = clean_id(move_name)
    opp_sp = clean_species_key(opp_name)
    opp_is_phys = 1.0 if (opp_sp in PHYSICAL_ATTACKERS or clean_id(opp_sp) in PHYSICAL_ATTACKERS) else 0.0
    opp_is_spec = 1.0 if (opp_sp in SPECIAL_ATTACKERS or clean_id(opp_sp) in SPECIAL_ATTACKERS) else 0.0
    eff_log = 0.0 if eff_mult <= 0 else max(-2.0, min(2.0, math.log2(eff_mult))) / 2.0

    vec = [
        1.0,  # is_move
        0.0,  # is_switch
        min(2.0, max(0.0, float(min_pct) / 100.0)),
        min(2.0, max(0.0, float(max_pct) / 100.0)),
        1.0 if (not is_status and not is_immune and min_pct >= opp_hp) else 0.0,
        1.0 if (not is_status and not is_immune and max_pct >= opp_hp) else 0.0,
        1.0 if is_immune else 0.0,
        1.0 if faster else 0.0,
        max(-1.0, min(1.0, float(priority) / 3.0)),
        1.0 if mid == "suckerpunch" else 0.0,
        1.0 if mid in PIVOT_MOVES else 0.0,
        1.0 if is_status else 0.0,
        1.0 if mid == "willowisp" else 0.0,
        1.0 if mid in ("thunderwave", "toxic", "glare", "spore", "sleeppowder") else 0.0,
        1.0 if mid in HAZARD_MOVES else 0.0,
        1.0 if mid in SETUP_MOVES else 0.0,
        1.0 if mid in RECOVERY_MOVES else 0.0,
        1.0 if is_stab else 0.0,
        eff_log,
        opp_is_phys,
        opp_is_spec,
        1.0 if opp_status else 0.0,
        1.0 if in_lethal_danger else 0.0,
        max(0.0, min(1.0, float(my_hp) / 100.0)),
        1.0 if my_is_setter_in_weather else 0.0,
        min(1.0, float(fainted_allies) / 5.0),
        0.0,  # switch-only slot
        0.0,  # switch-only slot
    ]
    assert len(vec) == ACTION_DIM, f"Expected {ACTION_DIM}, got {len(vec)}"
    return np.asarray(vec, dtype=np.float32)


def encode_switch_action_features(
    *,
    bench_name: str,
    bench_hp: float,
    hazard_dmg: float,
    worst_in_pct: float,
    best_out_pct: float,
    opp_hp: float,
    is_immune_wall: bool,
    bench_faster: bool,
    in_lethal_danger: bool,
    my_hp: float,
    recent_switches: int,
    archetype: Optional[str],
    weather_active: bool,
) -> np.ndarray:
    """Build fixed 28-dim float32 feature vector for a Switch candidate."""
    remain = max(0.0, bench_hp - hazard_dmg)
    dies_on_entry = 1.0 if (remain <= 0.0 or (not is_immune_wall and worst_in_pct >= remain)) else 0.0
    vec = [
        0.0,  # is_move
        1.0,  # is_switch
        min(2.0, max(0.0, float(best_out_pct) / 100.0)),
        min(2.0, max(0.0, float(worst_in_pct) / 100.0)),
        1.0 if (best_out_pct >= opp_hp and not dies_on_entry) else 0.0,
        dies_on_entry,
        1.0 if is_immune_wall else 0.0,
        1.0 if bench_faster else 0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        max(0.0, min(1.0, float(bench_hp) / 100.0)),
        min(1.0, max(0.0, float(hazard_dmg) / 50.0)),
        1.0 if is_weather_setter(bench_name, archetype) else 0.0,
        1.0 if in_lethal_danger else 0.0,
        max(0.0, min(1.0, float(my_hp) / 100.0)),
        1.0 if is_weather_sweeper(bench_name, archetype) else 0.0,
        1.0 if weather_active else 0.0,
        min(1.0, float(recent_switches) / 4.0),
        max(0.0, min(1.0, remain / 100.0)),
    ]
    assert len(vec) == ACTION_DIM, f"Expected {ACTION_DIM}, got {len(vec)}"
    return np.asarray(vec, dtype=np.float32)

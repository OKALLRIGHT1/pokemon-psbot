"""Fast pure-Python Pokedex, Move, Type-Chart, and Damage Estimator backed by local Showdown Dex.

Exports static metadata once from ``<showdown_dir>/pokemon-showdown/dist/sim/dex.js`` into
``pokemon_ai_engine/data/dex_cache.json`` so offline replay parsing and ML feature extraction
can evaluate tens of thousands of turns per second while closely matching ``@smogon/calc``.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ENGINE_ROOT = Path(__file__).resolve().parent
DATA_DIR = ENGINE_ROOT / "data"
DEFAULT_DEX_CACHE = DATA_DIR / "dex_cache.json"
DEFAULT_SHOWDOWN_DIR = Path(r"D:\Desktop\乱七八糟\小巧思\宝可梦")

_EXPORT_DEX_NODE_SCRIPT = r"""
const { Dex } = require(process.argv[1]);
const species = {};
for (const s of Dex.species.all()) {
  if (!s || !s.id || !s.baseStats) continue;
  species[s.id] = {
    name: s.name,
    types: s.types || [],
    bs: s.baseStats,
    ab: Object.values(s.abilities || {}),
  };
}
const moves = {};
for (const m of Dex.moves.all()) {
  if (!m || !m.id) continue;
  moves[m.id] = {
    name: m.name,
    type: m.type || 'Normal',
    bp: m.basePower || 0,
    cat: m.category || 'Status',
    prio: m.priority || 0,
  };
}
const abilities = {};
for (const a of Dex.abilities.all()) {
  if (a && a.id && a.name) abilities[a.id] = a.name;
}
const items = {};
for (const i of Dex.items.all()) {
  if (i && i.id && i.name) items[i.id] = i.name;
}
const typechart = {};
for (const t of Dex.types.all()) {
  if (t && t.name && t.damageTaken) typechart[t.name] = t.damageTaken;
}
process.stdout.write(JSON.stringify({ species, moves, abilities, items, typechart }));
"""

# Gen 9 damageTaken encoding in Showdown Dex: 0=1x, 1=2x(weak), 2=0.5x(resist), 3=0x(immune)
_DAMAGE_TAKEN_MULT = {0: 1.0, 1: 2.0, 2: 0.5, 3: 0.0}

_STAGE_MULT = {
    -6: 2 / 8, -5: 2 / 7, -4: 2 / 6, -3: 2 / 5, -2: 2 / 4, -1: 2 / 3,
    0: 1.0,
    1: 3 / 2, 2: 4 / 2, 3: 5 / 2, 4: 6 / 2, 5: 7 / 2, 6: 8 / 2,
}


def _cid(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def export_dex_cache_from_showdown(
    project_dir: Optional[str | Path] = None,
    cache_path: Path = DEFAULT_DEX_CACHE,
) -> Path:
    root = Path(project_dir) if project_dir else DEFAULT_SHOWDOWN_DIR
    dex_js = root / "pokemon-showdown" / "dist" / "sim" / "dex.js"
    if not dex_js.exists():
        raise FileNotFoundError(f"Showdown dex.js not found: {dex_js}")
    flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)) if sys.platform == "win32" else 0
    proc = subprocess.run(
        ["node", "-e", _EXPORT_DEX_NODE_SCRIPT, str(dex_js)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        creationflags=flags,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError(f"Failed exporting Showdown Dex: {proc.stderr[:300]}")
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(proc.stdout, encoding="utf-8")
    return cache_path


class FastDexDB:
    """In-memory Dex lookup + fast Gen 9 damage/effectiveness/hazard estimator."""

    def __init__(self, data: Dict[str, Any]):
        self.species: Dict[str, Dict[str, Any]] = data.get("species") or {}
        self.moves: Dict[str, Dict[str, Any]] = data.get("moves") or {}
        self.abilities: Dict[str, str] = data.get("abilities") or {}
        self.items: Dict[str, str] = data.get("items") or {}
        self.typechart: Dict[str, Dict[str, int]] = data.get("typechart") or {}

    def get_species(self, name: str) -> Dict[str, Any]:
        sid = _cid(name.split(",")[0])
        if sid in self.species:
            return self.species[sid]
        # Strip cosmetic suffixes if needed
        base = sid.split("-")[0]
        return self.species.get(base) or {
            "name": name,
            "types": ["Normal"],
            "bs": {"hp": 80, "atk": 80, "def": 80, "spa": 80, "spd": 80, "spe": 80},
            "ab": [],
        }

    def get_move(self, name: str) -> Dict[str, Any]:
        mid = _cid(name)
        return self.moves.get(mid) or {
            "name": name,
            "type": "Normal",
            "bp": 0,
            "cat": "Status",
            "prio": 0,
        }

    def type_effectiveness(
        self,
        move_type: str,
        defender_types: List[str],
        *,
        attacker_ability: str = "",
        defender_ability: str = "",
    ) -> float:
        att_ab = _cid(attacker_ability)
        def_ab = _cid(defender_ability)
        ignore_def_ab = att_ab in ("moldbreaker", "teravolt", "turboblaze")

        if not ignore_def_ab:
            if move_type == "Ground" and def_ab in ("levitate", "eartheater"):
                return 0.0
            if move_type == "Fire" and def_ab in ("flashfire", "wellbakedbody"):
                return 0.0
            if move_type == "Water" and def_ab in ("waterabsorb", "stormdrain", "dryskin"):
                return 0.0
            if move_type == "Electric" and def_ab in ("voltabsorb", "lightningrod", "motordrive"):
                return 0.0
            if move_type == "Grass" and def_ab == "sapsipper":
                return 0.0

        mult = 1.0
        for dt in defender_types:
            chart = self.typechart.get(dt) or {}
            code = chart.get(move_type, 0)
            m = _DAMAGE_TAKEN_MULT.get(code, 1.0)
            if m == 0.0 and dt == "Ghost" and move_type in ("Normal", "Fighting") and att_ab in ("scrappy", "mindseye"):
                m = 1.0
            mult *= m

        if not ignore_def_ab and def_ab == "thickfat" and move_type in ("Fire", "Ice"):
            mult *= 0.5
        if not ignore_def_ab and def_ab in ("filter", "solidrock", "prismarmor") and mult > 1.0:
            mult *= 0.75
        return mult

    def hazard_damage_pct(self, species_name: str, side_cond: Dict[str, Any], item: str = "") -> float:
        if _cid(item) == "heavydutyboots":
            return 0.0
        sp = self.get_species(species_name)
        types = sp.get("types") or []
        abilities = [_cid(a) for a in (sp.get("ab") or [])]
        dmg = 0.0
        if side_cond.get("stealthrock"):
            rock_eff = self.type_effectiveness("Rock", types)
            dmg += 12.5 * rock_eff
        spikes = int(side_cond.get("spikes") or 0)
        grounded = "Flying" not in types and "levitate" not in abilities
        if grounded and spikes > 0:
            dmg += {1: 12.5, 2: 16.7, 3: 25.0}.get(min(3, spikes), 0.0)
        return round(dmg, 1)

    def is_grounded(self, species_name: str, ability: str = "", item: str = "") -> bool:
        """Return True if the Pokemon is grounded (affected by Terrains & Spikes)."""
        sp = self.get_species(species_name)
        types = sp.get("types") or []
        if "Flying" in types:
            return False
        ab_id = _cid(ability)
        if ab_id == "levitate":
            return False
        if not ab_id and sp.get("ab") and all(_cid(a) == "levitate" for a in sp["ab"]):
            return False
        if _cid(item) == "airballoon":
            return False
        return True

    def estimate_damage_pct(
        self,
        attacker_name: str,
        defender_name: str,
        move_name: str,
        *,
        attacker_ability: str = "",
        defender_ability: str = "",
        attacker_boosts: Optional[Dict[str, int]] = None,
        defender_boosts: Optional[Dict[str, int]] = None,
        attacker_status: Optional[str] = None,
        field: Optional[Dict[str, Any]] = None,
        fainted_allies: int = 0,
    ) -> Tuple[float, float, float, bool]:
        """Fast Gen 9 damage % estimate returning (min_pct, max_pct, eff_mult, is_stab)."""
        fld = field or {}
        weather = str(fld.get("weather") or "").lower()
        terrain = str(fld.get("terrain") or "").lower()

        mid = _cid(move_name)
        # Nature Power transforms into a terrain-dependent move
        if mid == "naturepower":
            move_name = (
                "Thunderbolt" if "electric" in terrain
                else "Energy Ball" if "grassy" in terrain
                else "Psychic" if "psychic" in terrain
                else "Moonblast" if "misty" in terrain
                else "Tri Attack"
            )
            mid = _cid(move_name)

        mv = self.get_move(move_name)
        cat = mv.get("cat") or "Status"
        bp = float(mv.get("bp") or 0)
        if cat == "Status":
            return 0.0, 0.0, 1.0, False
        if mid == "steelroller" and not terrain:
            return 0.0, 0.0, 0.0, False
        if bp <= 0:
            # Variable-BP moves (Grass Knot, Low Kick, Heavy Slam, Seismic Toss, Night Shade, Gyro Ball)
            if mid in ("seismictoss", "nightshade"):
                def_sp = self.get_species(defender_name)
                hp_stat = 2 * int(def_sp["bs"].get("hp", 80)) + 141
                pct = min(100.0, (100.0 / max(1, hp_stat)) * 100.0)
                return round(pct, 1), round(pct, 1), 1.0, False
            bp = 80.0

        att_sp = self.get_species(attacker_name)
        def_sp = self.get_species(defender_name)
        att_ab = attacker_ability or (att_sp["ab"][0] if att_sp.get("ab") else "")
        def_ab = defender_ability or (def_sp["ab"][0] if def_sp.get("ab") else "")
        att_ab_id = _cid(att_ab)
        att_grounded = self.is_grounded(attacker_name, att_ab)
        def_grounded = self.is_grounded(defender_name, def_ab)

        move_type = str(mv.get("type") or "Normal")
        # Weather & Terrain dynamic type/BP transformations
        if mid == "weatherball":
            if "sun" in weather:
                move_type, bp = "Fire", 100.0
            elif "rain" in weather:
                move_type, bp = "Water", 100.0
            elif "sand" in weather:
                move_type, bp = "Rock", 100.0
            elif "snow" in weather or "hail" in weather:
                move_type, bp = "Ice", 100.0
        elif mid == "terrainpulse" and att_grounded and terrain:
            if "electric" in terrain:
                move_type, bp = "Electric", 100.0
            elif "grassy" in terrain:
                move_type, bp = "Grass", 100.0
            elif "psychic" in terrain:
                move_type, bp = "Psychic", 100.0
            elif "misty" in terrain:
                move_type, bp = "Fairy", 100.0
        elif mid == "risingvoltage" and "electric" in terrain and def_grounded:
            bp *= 2.0
        elif mid == "expandingforce" and "psychic" in terrain and att_grounded:
            bp *= 1.5
        elif mid == "psyblade" and "electric" in terrain:
            bp *= 1.5
        elif mid == "mistyexplosion" and "misty" in terrain and att_grounded:
            bp *= 1.5
        elif mid in ("solarbeam", "solarblade") and weather and "sun" not in weather:
            bp *= 0.5
        elif mid in ("earthquake", "bulldoze", "magnitude") and "grassy" in terrain and def_grounded:
            bp *= 0.5

        # -ate abilities convert Normal moves
        if move_type == "Normal":
            if att_ab_id == "aerilate":
                move_type = "Flying"
                bp *= 1.2
            elif att_ab_id == "pixilate":
                move_type = "Fairy"
                bp *= 1.2
            elif att_ab_id == "refrigerate":
                move_type = "Ice"
                bp *= 1.2

        eff = self.type_effectiveness(
            move_type,
            def_sp.get("types") or [],
            attacker_ability=att_ab,
            defender_ability=def_ab,
        )
        if eff <= 0.0:
            return 0.0, 0.0, 0.0, False

        if att_ab_id == "technician" and bp <= 60:
            bp *= 1.5

        a_bs = att_sp["bs"]
        d_bs = def_sp["bs"]
        ab_map = attacker_boosts or {}
        db_map = defender_boosts or {}

        if cat == "Physical":
            atk_stat = (2 * int(a_bs.get("atk", 80)) + 31 + 63 + 5) * 1.05
            def_stat = (2 * int(d_bs.get("def", 80)) + 31 + 16 + 5)
            atk_stat *= _STAGE_MULT.get(max(-6, min(6, int(ab_map.get("atk") or 0))), 1.0)
            def_stat *= _STAGE_MULT.get(max(-6, min(6, int(db_map.get("def") or 0))), 1.0)
            if att_ab_id in ("hugepower", "purepower"):
                atk_stat *= 2.0
            if attacker_status == "brn" and att_ab_id != "guts":
                atk_stat *= 0.5
        else:
            atk_stat = (2 * int(a_bs.get("spa", 80)) + 31 + 63 + 5) * 1.05
            def_stat = (2 * int(d_bs.get("spd", 80)) + 31 + 16 + 5)
            atk_stat *= _STAGE_MULT.get(max(-6, min(6, int(ab_map.get("spa") or 0))), 1.0)
            def_stat *= _STAGE_MULT.get(max(-6, min(6, int(db_map.get("spd") or 0))), 1.0)

        def_hp = 2 * int(d_bs.get("hp", 80)) + 31 + 24 + 110

        # Gen 9 base damage formula at Lv. 100: ((42 * BP * A / D) / 50 + 2)
        base_dmg = ((42.0 * bp * (atk_stat / max(1.0, def_stat))) / 50.0) + 2.0

        is_stab = move_type in (att_sp.get("types") or [])
        if is_stab:
            base_dmg *= 2.0 if att_ab_id == "adaptability" else 1.5
        base_dmg *= eff

        if "rain" in weather:
            if move_type == "Water":
                base_dmg *= 1.5
            elif move_type == "Fire":
                base_dmg *= 0.5
        elif "sun" in weather:
            if move_type == "Fire" or mid == "hydrosteam":
                base_dmg *= 1.5
            elif move_type == "Water":
                base_dmg *= 0.5
        if att_grounded:
            if "psychic" in terrain and move_type == "Psychic":
                base_dmg *= 1.3
            elif "electric" in terrain and move_type == "Electric":
                base_dmg *= 1.3
            elif "grassy" in terrain and move_type == "Grass":
                base_dmg *= 1.3
        if def_grounded and "misty" in terrain and move_type == "Dragon":
            base_dmg *= 0.5

        if att_ab_id == "supremeoverlord" and fainted_allies > 0:
            base_dmg *= 1.0 + 0.1 * min(5, int(fainted_allies))

        max_pct = (base_dmg / max(1.0, def_hp)) * 100.0
        min_pct = max_pct * 0.85
        return round(min_pct, 1), round(max_pct, 1), eff, is_stab


_GLOBAL_DEX: Optional[FastDexDB] = None


def get_fast_dex(project_dir: Optional[str | Path] = None) -> FastDexDB:
    global _GLOBAL_DEX
    if _GLOBAL_DEX is not None:
        return _GLOBAL_DEX
    if not DEFAULT_DEX_CACHE.exists():
        try:
            export_dex_cache_from_showdown(project_dir=project_dir, cache_path=DEFAULT_DEX_CACHE)
        except Exception:
            _GLOBAL_DEX = FastDexDB({})
            return _GLOBAL_DEX
    data = json.loads(DEFAULT_DEX_CACHE.read_text(encoding="utf-8"))
    _GLOBAL_DEX = FastDexDB(data)
    return _GLOBAL_DEX

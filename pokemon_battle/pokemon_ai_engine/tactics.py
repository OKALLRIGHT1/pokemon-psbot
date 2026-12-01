"""Enhanced tactical evaluation, Mega ability registry, and smart move scoring.

Designed as an overlay inside ``plugins/pokemon_battle`` so the external Pokemon
engine directory stays 100% untouched while fixing real-battle tactical weaknesses:
  1. Complete Mega Evolution ability/speed/form tracking (e.g. Swampert-Mega -> Swift Swim).
  2. True EV/Nature parsing from packed teams + Kingambit Supreme Overlord fainted-ally boost.
  3. Intelligent status/hazard/setup scoring (no Will-O-Wisp spam into burned/immune/special/lethal turns).
  4. Priority & Sucker Punch mastery (accurate priority comparison, Fake Out turn-1 awareness,
     and lethal-danger priority rescue for Kingambit and other priority users).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple


# ---------------------------------------------------------------------------
# Full Gen 6-9 / National Dex Mega Evolution Registry
# ---------------------------------------------------------------------------
MEGA_SPECIES_DATA: Dict[str, Dict[str, Any]] = {
    "venusaur-mega": {"ability": "Thick Fat", "base_spe": 80, "types": ["Grass", "Poison"]},
    "charizard-mega-x": {"ability": "Tough Claws", "base_spe": 100, "types": ["Fire", "Dragon"]},
    "charizard-mega-y": {"ability": "Drought", "base_spe": 100, "types": ["Fire", "Flying"]},
    "blastoise-mega": {"ability": "Mega Launcher", "base_spe": 78, "types": ["Water"]},
    "beedrill-mega": {"ability": "Adaptability", "base_spe": 145, "types": ["Bug", "Poison"]},
    "pidgeot-mega": {"ability": "No Guard", "base_spe": 121, "types": ["Normal", "Flying"]},
    "alakazam-mega": {"ability": "Trace", "base_spe": 150, "types": ["Psychic"]},
    "slowbro-mega": {"ability": "Shell Armor", "base_spe": 30, "types": ["Water", "Psychic"]},
    "gengar-mega": {"ability": "Shadow Tag", "base_spe": 130, "types": ["Ghost", "Poison"]},
    "kangaskhan-mega": {"ability": "Parental Bond", "base_spe": 100, "types": ["Normal"]},
    "pinsir-mega": {"ability": "Aerilate", "base_spe": 105, "types": ["Bug", "Flying"]},
    "gyarados-mega": {"ability": "Mold Breaker", "base_spe": 81, "types": ["Water", "Dark"]},
    "aerodactyl-mega": {"ability": "Tough Claws", "base_spe": 150, "types": ["Rock", "Flying"]},
    "mewtwo-mega-x": {"ability": "Steadfast", "base_spe": 130, "types": ["Psychic", "Fighting"]},
    "mewtwo-mega-y": {"ability": "Insomnia", "base_spe": 140, "types": ["Psychic"]},
    "ampharos-mega": {"ability": "Mold Breaker", "base_spe": 45, "types": ["Electric", "Dragon"]},
    "steelix-mega": {"ability": "Sand Force", "base_spe": 30, "types": ["Steel", "Ground"]},
    "scizor-mega": {"ability": "Technician", "base_spe": 75, "types": ["Bug", "Steel"]},
    "heracross-mega": {"ability": "Skill Link", "base_spe": 75, "types": ["Bug", "Fighting"]},
    "houndoom-mega": {"ability": "Solar Power", "base_spe": 115, "types": ["Dark", "Fire"]},
    "tyranitar-mega": {"ability": "Sand Stream", "base_spe": 71, "types": ["Rock", "Dark"]},
    "sceptile-mega": {"ability": "Lightning Rod", "base_spe": 145, "types": ["Grass", "Dragon"]},
    "blaziken-mega": {"ability": "Speed Boost", "base_spe": 100, "types": ["Fire", "Fighting"]},
    "swampert-mega": {"ability": "Swift Swim", "base_spe": 70, "types": ["Water", "Ground"]},
    "gardevoir-mega": {"ability": "Pixilate", "base_spe": 100, "types": ["Psychic", "Fairy"]},
    "sableye-mega": {"ability": "Magic Bounce", "base_spe": 20, "types": ["Dark", "Ghost"]},
    "mawile-mega": {"ability": "Huge Power", "base_spe": 50, "types": ["Steel", "Fairy"]},
    "aggron-mega": {"ability": "Filter", "base_spe": 50, "types": ["Steel"]},
    "medicham-mega": {"ability": "Pure Power", "base_spe": 100, "types": ["Fighting", "Psychic"]},
    "manectric-mega": {"ability": "Intimidate", "base_spe": 135, "types": ["Electric"]},
    "sharpedo-mega": {"ability": "Strong Jaw", "base_spe": 105, "types": ["Water", "Dark"]},
    "camerupt-mega": {"ability": "Sheer Force", "base_spe": 20, "types": ["Fire", "Ground"]},
    "altaria-mega": {"ability": "Pixilate", "base_spe": 80, "types": ["Dragon", "Fairy"]},
    "banette-mega": {"ability": "Prankster", "base_spe": 75, "types": ["Ghost"]},
    "absol-mega": {"ability": "Magic Bounce", "base_spe": 115, "types": ["Dark"]},
    "glalie-mega": {"ability": "Refrigerate", "base_spe": 100, "types": ["Ice"]},
    "salamence-mega": {"ability": "Aerilate", "base_spe": 120, "types": ["Dragon", "Flying"]},
    "metagross-mega": {"ability": "Tough Claws", "base_spe": 110, "types": ["Steel", "Psychic"]},
    "latias-mega": {"ability": "Levitate", "base_spe": 110, "types": ["Dragon", "Psychic"]},
    "latios-mega": {"ability": "Levitate", "base_spe": 110, "types": ["Dragon", "Psychic"]},
    "rayquaza-mega": {"ability": "Delta Stream", "base_spe": 115, "types": ["Dragon", "Flying"]},
    "lopunny-mega": {"ability": "Scrappy", "base_spe": 135, "types": ["Normal", "Fighting"]},
    "garchomp-mega": {"ability": "Sand Force", "base_spe": 92, "types": ["Dragon", "Ground"]},
    "lucario-mega": {"ability": "Adaptability", "base_spe": 112, "types": ["Fighting", "Steel"]},
    "abomasnow-mega": {"ability": "Snow Warning", "base_spe": 30, "types": ["Grass", "Ice"]},
    "gallade-mega": {"ability": "Inner Focus", "base_spe": 110, "types": ["Psychic", "Fighting"]},
    "audino-mega": {"ability": "Healer", "base_spe": 50, "types": ["Normal", "Fairy"]},
    "diancie-mega": {"ability": "Magic Bounce", "base_spe": 110, "types": ["Rock", "Fairy"]},
}

# Species that almost always hold their Mega Stone in National Dex
GUARANTEED_MEGA_BASES: Dict[str, str] = {
    "swampert": "Swampert-Mega",
    "lopunny": "Lopunny-Mega",
    "mawile": "Mawile-Mega",
    "medicham": "Medicham-Mega",
    "diancie": "Diancie-Mega",
    "sableye": "Sableye-Mega",
    "venusaur": "Venusaur-Mega",
    "pinsir": "Pinsir-Mega",
    "altaria": "Altaria-Mega",
    "sceptile": "Sceptile-Mega",
    "aggron": "Aggron-Mega",
    "beedrill": "Beedrill-Mega",
    "pidgeot": "Pidgeot-Mega",
    "manectric": "Manectric-Mega",
    "gardevoir": "Gardevoir-Mega",
    "gallade": "Gallade-Mega",
    "camerupt": "Camerupt-Mega",
    "banette": "Banette-Mega",
    "glalie": "Glalie-Mega",
    "audino": "Audino-Mega",
    "heracross": "Heracross-Mega",
    "houndoom": "Houndoom-Mega",
    "abomasnow": "Abomasnow-Mega",
    "ampharos": "Ampharos-Mega",
    "steelix": "Steelix-Mega",
    "aerodactyl": "Aerodactyl-Mega",
    "kangaskhan": "Kangaskhan-Mega",
}

ABILITY_CN_LABELS: Dict[str, str] = {
    "swiftswim": "轻快 (悠游自如)",
    "chlorophyll": "叶绿素",
    "sandrush": "拨沙",
    "slushrush": "拨雪",
    "surgesurfer": "冲浪之尾",
    "scrappy": "胆量",
    "hugepower": "大力士",
    "purepower": "瑜伽之力",
    "magicbounce": "魔法镜",
    "thickfat": "厚脂肪",
    "toughclaws": "硬爪",
    "drought": "日照",
    "drizzle": "降雨",
    "sandstream": "扬沙",
    "snowwarning": "降雪",
    "aerilate": "飞行皮肤",
    "pixilate": "妖精皮肤",
    "refrigerate": "冰冻皮肤",
    "moldbreaker": "破格",
    "technician": "技术高手",
    "lightningrod": "避雷针",
    "speedboost": "加速",
    "intimidate": "威吓",
    "adaptability": "适应力",
    "shadowtag": "踩影",
    "filter": "过滤",
    "parentalbond": "亲子爱",
    "prankster": "恶作剧之心",
    "strongjaw": "强壮之颚",
    "sheerforce": "强行",
    "skilllink": "连续攻击",
    "noguard": "无防守",
    "solarpower": "太阳之力",
    "megalauncher": "超级发射器",
    "trace": "复制",
    "levitate": "飘浮",
    "goodasgold": "黄金之躯",
    "supremeoverlord": "大将",
    "flashfire": "引火",
    "guts": "毅力",
    "purifyingsalt": "洁净之盐",
    "thermalexchange": "热交换",
    "waterabsorb": "储水",
    "voltabsorb": "蓄电",
    "regenerator": "再生力",
    "multiscale": "多重鳞片",
    "protosynthesis": "古代活性",
    "quarkdrive": "夸克充能",
}

# Known special-dominant attackers where Will-O-Wisp is low value
SPECIAL_ATTACKERS = {
    "gholdengo", "tapulele", "ironvaliant", "zapdos", "charizard-mega-y", "charizard",
    "alakazam", "alakazam-mega", "pelipper", "heatran", "rotom-wash", "rotom-heat",
    "slowking-galar", "slowking", "ragingbolt", "volcarona", "latios", "latios-mega",
    "latias", "latias-mega", "tapukoko", "hydreigon", "blacephalon", "ironmoth",
    "walkingwake", "gardevoir", "gardevoir-mega", "gengar", "gengar-mega", "diancie-mega",
    "kyurem", "darkrai", "deoxys-speed", "fluttermane", "chiyu", "miraidon", "calyrex-shadow",
    "terapagos", "hatterene", "primarina", "serperior", "keldeo", "magnezone", "clefable",
    "enamorus", "tornadus-therian", "thundurus-therian", "spectrier", "chandelure",
    "venusaur", "venusaur-mega", "pidgeot-mega", "manectric-mega", "houndoom-mega",
    "blastoise-mega", "ampharos-mega", "sceptile-mega", "camerupt-mega", "mewtwo-mega-y",
    "alomomola", "toxapex", "blissey", "chansey", "clodsire", "skeledirge", "torkoal",
}

# Known physical-dominant attackers where Will-O-Wisp is genuinely crippling
PHYSICAL_ATTACKERS = {
    "swampert", "swampert-mega", "lopunny", "lopunny-mega", "kingambit", "greattusk",
    "landorus-therian", "scizor", "scizor-mega", "barraskewda", "garchomp", "garchomp-mega",
    "ferrothorn", "rillaboom", "dragonite", "roaringmoon", "mawile", "mawile-mega",
    "medicham", "medicham-mega", "gyarados", "gyarados-mega", "weavile", "urshifu",
    "urshifu-rapid-strike", "kartana", "tyranitar", "tyranitar-mega", "excadrill",
    "metagross", "metagross-mega", "pinsir", "pinsir-mega", "salamence", "salamence-mega",
    "ogerpon-wellspring", "ogerpon-hearthflame", "ogerpon-cornerstone", "ogerpon",
    "zamazenta", "chienpao", "baxcalibur", "gougingfire", "ironboulder", "ironhands",
    "melmetal", "corviknight", "skarmory", "tinglu", "gliscor", "gallade-mega",
    "beedrill-mega", "blaziken", "blaziken-mega", "lucario", "lucario-mega",
    "aerodactyl-mega", "kangaskhan-mega", "heracross-mega", "sharpedo-mega",
    "charizard-mega-x", "mewtwo-mega-x", "cinderace", "meowscarada", "zeraora",
    "victini", "hawlucha", "mimikyu", "ceruledge", "annihilape", "palafin-hero",
    "basculegion", "dragapult", "breloom", "azumarill", "mamoswine", "conkeldurr",
    "ursuluna", "ursaluna", "slitherwing", "lokix", "kleavor", "archaludon",
}

# Species type subsets for status immunity checks when Dex isn't queried
FIRE_IMMUNE_SPECIES = {
    "charizard", "charizard-mega-x", "charizard-mega-y", "heatran", "volcarona", "moltres",
    "torkoal", "cinderace", "ironmoth", "gougingfire", "chiyu", "skeledirge", "ceruledge",
    "blaziken", "blaziken-mega", "houndoom", "houndoom-mega", "camerupt", "camerupt-mega",
    "blacephalon", "victini", "incineroar", "arcanine", "arcanine-hisui", "rotom-heat",
    "ogerpon-hearthflame", "entei", "chandelure", "talonflame", "volcanion", "scovillain",
    "marowak-alola", "salazzle", "darmanitan", "infernape", "delphox", "armarouge",
}

TWAVE_IMMUNE_SPECIES = {
    # Ground & Electric types
    "swampert", "swampert-mega", "landorus-therian", "landorus", "garchomp", "garchomp-mega",
    "greattusk", "tinglu", "gliscor", "excadrill", "clodsire", "hippowdon", "gastrodon",
    "mamoswine", "ursaluna", "steelix", "steelix-mega", "camerupt", "camerupt-mega",
    "zapdos", "rotom-wash", "rotom-heat", "tapukoko", "ragingbolt", "magnezone",
    "zeraora", "raichu-alola", "manectric", "manectric-mega", "ampharos", "ampharos-mega",
    "thundurus", "thundurus-therian", "ironhands", "miraidon", "jolteon", "regieleki",
    "sandyshocks", "kilowattrel", "pawmot", "bellibolt", "sceptile-mega",
}

TOXIC_IMMUNE_SPECIES = {
    # Poison & Steel types
    "kingambit", "gholdengo", "ferrothorn", "heatran", "scizor", "scizor-mega",
    "corviknight", "skarmory", "magnezone", "melmetal", "metagross", "metagross-mega",
    "mawile", "mawile-mega", "aggron", "aggron-mega", "steelix", "steelix-mega",
    "excadrill", "kartana", "lucario", "lucario-mega", "archaludon", "tinkaton",
    "ironcrown", "irontreads", "empoleon", "jirachi", "celesteela", "magearna",
    "venusaur", "venusaur-mega", "toxapex", "slowking-galar", "clodsire", "gengar",
    "gengar-mega", "beedrill", "beedrill-mega", "ironmoth", "sneasler", "glimmora",
    "amoonguss", "pecharunt", "okidogi", "fezandipiti", "munkidori", "salazzle",
    "nidoking", "nidoqueen", "muk-alola", "weezing-galar", "revavroom", "overqwil",
}

GRASS_SPECIES = {
    "venusaur", "venusaur-mega", "ferrothorn", "rillaboom", "kartana", "amoonguss",
    "ogerpon", "ogerpon-wellspring", "ogerpon-hearthflame", "ogerpon-cornerstone",
    "serperior", "meowscarada", "sceptile", "sceptile-mega", "breloom", "abomasnow",
    "abomasnow-mega", "tangrowth", "hydrapple", "sinistcha", "whimsicott", "ludicolo",
    "tapubulu", "zarude", "shiftry", "lilligant", "lilligant-hisui", "chesnaught",
    "decidueye", "decidueye-hisui", "scovillain", "ironleaves", "wochien",
}

ABILITY_BURN_IMMUNE = {
    "waterveil", "waterbubble", "thermalexchange", "purifyingsalt",
    "comatose", "goodasgold", "magicbounce", "flashfire", "guts",
}
ABILITY_PAR_IMMUNE = {
    "limber", "voltabsorb", "lightningrod", "motordrive", "purifyingsalt",
    "comatose", "goodasgold", "magicbounce",
}
ABILITY_TOXIC_IMMUNE = {
    "immunity", "pastelveil", "purifyingsalt", "comatose", "goodasgold",
    "magicbounce", "poisonheal", "magicguard",
}
ABILITY_STATUS_BLOCK = {"goodasgold", "magicbounce"}

FIRST_TURN_ONLY_MOVES = {"fakeout", "firstimpression"}

WEATHER_SETTERS: Dict[str, set] = {
    "Rain": {"pelipper", "politoed", "kyogre"},
    "Sun": {"torkoal", "ninetales", "charizard-mega-y", "groudon", "koraidon"},
    "Sand": {"tyranitar", "tyranitar-mega", "hippowdon"},
}

WEATHER_SWEEPERS: Dict[str, set] = {
    "Rain": {"swampert", "swampert-mega", "barraskewda", "kingdra", "basculegion", "kabutops", "ludicolo"},
    "Sun": {"venusaur", "walkingwake", "scovillain", "lilligant", "lilligant-hisui", "ragingbolt", "roaringmoon"},
    "Sand": {"excadrill", "dracozolt", "houndstone"},
}

# Competitive base move accuracies (weather-dependent moves override these dynamically)
MOVE_BASE_ACCURACY: Dict[str, float] = {
    "thunder": 0.70,
    "hurricane": 0.70,
    "blizzard": 0.70,
    "focusblast": 0.70,
    "bleakwindstorm": 0.80,
    "wildboltstorm": 0.80,
    "sandsearstorm": 0.80,
    "magmastorm": 0.75,
    "hydropump": 0.80,
    "stoneedge": 0.80,
    "powerwhip": 0.85,
    "megahorn": 0.85,
    "gunkshot": 0.80,
    "headsmash": 0.80,
    "fireblast": 0.85,
    "iciclecrash": 0.90,
    "precipiceblades": 0.85,
    "originpulse": 0.85,
    "dracometeor": 0.90,
    "overheat": 0.90,
    "leafstorm": 0.90,
    "highjumpkick": 0.90,
    "playrough": 0.90,
    "rockslide": 0.90,
    "poltergeist": 0.90,
    "meteorbeam": 0.90,
    "tripleaxel": 0.90,
    "zenheadbutt": 0.90,
    "scaleshot": 0.90,
    "populationbomb": 0.90,
    "airslash": 0.95,
    "heatwave": 0.90,
    "willowisp": 0.85,
    "toxic": 0.90,
    "thunderwave": 0.90,
    "leechseed": 0.90,
    "sleeppowder": 0.75,
    "stunspore": 0.75,
    "hypnosis": 0.60,
    "dynamicpunch": 0.50,
    "inferno": 0.50,
    "zapcannon": 0.50,
}

# Dual-Mega disambiguation clues (Charizard-Mega-Y vs Charizard-Mega-X, Mewtwo-Mega-Y vs X)
CHARIZARD_Y_CLUE_MOVES = {
    "fireblast", "solarbeam", "focusblast", "weatherball", "scorchingsands",
    "airslash", "heatwave", "overheat", "flamethrower", "ancientpower",
}
CHARIZARD_X_CLUE_MOVES = {
    "dragondance", "flareblitz", "dragonclaw", "outrage", "earthquake",
    "thunderpunch", "swordsdance", "bellydrum", "firepunch", "scaleshot",
}
CHARIZARD_Y_SUN_SYNERGY = {
    "greattusk", "walkingwake", "ragingbolt", "venusaur", "gougingfire",
    "fluttermane", "slitherwing", "screamtail", "sandyshocks", "brutebonnet",
    "roaringmoon", "ironmoth", "chlorophyll",
}
CHARIZARD_Y_BALANCE_PARTNERS = {
    "tinglu", "slowking-galar", "rillaboom", "ferrothorn", "toxapex",
    "corviknight", "gliscor", "clefable", "blissey", "alomomola",
    "landorus-therian", "tapufini", "weavile", "tyranitar", "kartana",
    "gholdengo", "melmetal", "zapdos", "rotom-wash", "scizor", "heatran",
    "slowbro", "tangrowth", "skarmory", "hippowdon", "terapagos",
}
CHARIZARD_X_HO_PARTNERS = {
    "grimmsnarl", "ninetales-alola", "ribombee", "shuckle", "araquanid",
    "galvantula", "smeargle", "orthworm", "cyclizar",
}
OTHER_SUN_SETTERS = {"torkoal", "ninetales", "groudon", "koraidon"}


def get_effective_move_accuracy(
    move_name: str,
    field: Optional[Dict[str, Any]] = None,
    attacker_ability: str = "",
) -> float:
    """Return effective accuracy in [0.0, 1.0] accounting for weather & No Guard."""
    if clean_id(attacker_ability) == "noguard":
        return 1.0
    mid = clean_id(move_name)
    weather = str((field or {}).get("weather") or "").strip().lower()
    if mid in ("thunder", "hurricane"):
        if "rain" in weather:
            return 1.0
        if "sun" in weather:
            return 0.50
        return 0.70
    if mid == "blizzard":
        if "snow" in weather or "hail" in weather:
            return 1.0
        return 0.70
    if mid in ("bleakwindstorm", "wildboltstorm", "sandsearstorm"):
        if "rain" in weather:
            return 1.0
        return 0.80
    return float(MOVE_BASE_ACCURACY.get(mid, 1.0))


def is_pokemon_grounded(
    species_name: str,
    ability: Optional[str] = None,
    item: Optional[str] = None,
) -> bool:
    """Return True if the Pokemon is grounded (subject to Terrains, Spikes, Psychic Terrain priority block)."""
    if clean_id(ability) == "levitate" or clean_id(item) == "airballoon":
        return False
    try:
        from .dex_db import get_fast_dex

        dex = get_fast_dex()
        if dex.species:
            return dex.is_grounded(species_name, str(ability or ""), str(item or ""))
    except Exception:
        pass
    # Fallback when dex_cache is unavailable
    sp_l = clean_species_key(species_name)
    non_grounded_hints = (
        "zapdos", "pelipper", "landorus", "charizard", "dragonite", "salamence",
        "corviknight", "skarmory", "gliscor", "tornadus", "thundurus", "moltres",
        "pinsir-mega", "aerodactyl", "pidgeot", "gyarados", "latios", "latias",
        "rotom", "hydreigon", "cresselia", "weezing-galar", "celesteela", "hawlu",
        "talonflame", "enamorus", "mandibuzz", "staraptor", "crobat", "togekiss",
    )
    if sp_l == "charizard-mega-x":
        return True
    return not any(h in sp_l for h in non_grounded_hints)


def get_charge_move_status(
    move_name: str,
    field: Optional[Dict[str, Any]] = None,
    item: Optional[str] = None,
) -> Tuple[bool, str]:
    """Return ``(requires_charge_turn, reason)`` for 2-turn weather/Power Herb moves.

    - Solar Beam / Solar Blade: instant in Sun (or Power Herb), 2-turn otherwise.
    - Electro Shot: instant in Rain (or Power Herb), 2-turn otherwise.
    - Meteor Beam / Sky Attack / Freeze Shock / Ice Burn / Phantom Force / Fly / Dig / Bounce:
      instant only with Power Herb.
    """
    mid = clean_id(move_name)
    weather = str((field or {}).get("weather") or "").strip().lower()
    has_power_herb = clean_id(item) == "powerherb"

    if mid in ("solarbeam", "solarblade"):
        if "sun" in weather or has_power_herb:
            return False, ""
        if weather:
            return True, f"逆天气({weather})威力减半且需蓄力"
        return True, "非晴天需蓄力一回合"
    if mid == "electroshot":
        if "rain" in weather or has_power_herb:
            return False, ""
        return True, "非雨天需蓄力一回合"
    if mid in ("meteorbeam", "skyattack", "freezeshock", "iceburn", "geomancy", "skullbash", "razorwind"):
        if has_power_herb:
            return False, ""
        return True, "无强力香草需蓄力一回合"
    if mid in ("phantomforce", "shadowforce", "fly", "bounce", "dig", "dive"):
        return True, "两回合蓄力易被联防反制"
    return False, ""


def get_effective_heal_percent(
    move_id: str,
    field: Optional[Dict[str, Any]] = None,
) -> float:
    """Return effective max-HP heal percentage for weather/terrain-dependent recovery moves."""
    weather = str((field or {}).get("weather") or "").strip().lower()
    terrain = str((field or {}).get("terrain") or "").strip().lower()
    if move_id in ("synthesis", "morningsun", "moonlight"):
        if "sun" in weather:
            return 66.7
        if weather:  # Rain, Sand, Snow/Hail all cut healing to 25%!
            return 25.0
        return 50.0
    if move_id == "shoreup":
        return 66.7 if "sand" in weather else 50.0
    if move_id == "floralhealing":
        return 66.7 if "grassy" in terrain else 50.0
    return 50.0


def resolve_nature_power_move(field: Optional[Dict[str, Any]] = None) -> str:
    """Return the actual attack Nature Power transforms into under current Terrain."""
    terrain = str((field or {}).get("terrain") or "").strip().lower()
    if "electric" in terrain:
        return "Thunderbolt"
    if "grassy" in terrain:
        return "Energy Ball"
    if "psychic" in terrain:
        return "Psychic"
    if "misty" in terrain:
        return "Moonblast"
    return "Tri Attack"


def resolve_opponent_mega_forms(
    opp_name: str,
    opp_has_mega_evolved: bool,
    possible_forms: List[str],
    opp_revealed_moves: Optional[List[str]] = None,
    opp_team_all: Optional[List[Any]] = None,
    opp_revealed_ability: Optional[str] = None,
    field: Optional[Dict[str, Any]] = None,
) -> Tuple[List[str], bool]:
    """Order and disambiguate dual-Mega candidates (especially Charizard Y vs X).

    Returns ``(ordered_forms, is_confident_primary)``.
    """
    forms = list(possible_forms or [opp_name])
    base_clean = clean_species_key(opp_name)
    if "-mega" in base_clean or opp_has_mega_evolved:
        return forms, True

    rev_moves = {clean_id(m) for m in (opp_revealed_moves or []) if m}
    rev_ab = clean_id(opp_revealed_ability or "")
    team_keys = set()
    for p in (opp_team_all or []):
        pname = p.get("name") if isinstance(p, dict) else str(p or "")
        k = clean_species_key(pname)
        if k and k != base_clean:
            team_keys.add(k)
            team_keys.add(clean_id(k))

    if base_clean == "charizard":
        if rev_ab == "drought" or (rev_moves & CHARIZARD_Y_CLUE_MOVES):
            return ["Charizard-Mega-Y"], True
        if rev_ab == "toughclaws" or (rev_moves & CHARIZARD_X_CLUE_MOVES):
            return ["Charizard-Mega-X"], True

        # Gen 9 National Dex meta prior + full-team synergy scoring (Zard-Y ~80% usage)
        y_score = 2.0
        x_score = 0.0
        if team_keys & OTHER_SUN_SETTERS:
            # Another dedicated Drought setter on the team makes Charizard-Y redundant
            x_score += 2.6
        for tk in team_keys:
            if tk in CHARIZARD_Y_SUN_SYNERGY:
                y_score += 1.5
            elif tk in CHARIZARD_Y_BALANCE_PARTNERS:
                y_score += 0.9
            elif tk in CHARIZARD_X_HO_PARTNERS:
                x_score += 2.2
        if x_score > y_score:
            return ["Charizard-Mega-X", "Charizard-Mega-Y"], True
        return ["Charizard-Mega-Y", "Charizard-Mega-X"], True

    if base_clean == "mewtwo":
        phys_clues = {"drainpunch", "lowkick", "zenheadbutt", "bulkup", "earthquake", "stoneedge"}
        if rev_ab == "steadfast" or (rev_moves & phys_clues):
            return ["Mewtwo-Mega-X"], True
        return ["Mewtwo-Mega-Y", "Mewtwo-Mega-X"], True

    if base_clean in GUARANTEED_MEGA_BASES:
        g_mega = GUARANTEED_MEGA_BASES[base_clean]
        if g_mega not in forms:
            forms.insert(0, g_mega)
        return forms, True

    return forms, False


def is_weather_setter(poke_name: str, archetype: Optional[str]) -> bool:
    if not archetype or archetype not in WEATHER_SETTERS:
        return False
    sp = clean_species_key(poke_name)
    return sp in WEATHER_SETTERS[archetype] or clean_id(sp) in WEATHER_SETTERS[archetype]


def is_weather_sweeper(poke_name: str, archetype: Optional[str]) -> bool:
    if not archetype or archetype not in WEATHER_SWEEPERS:
        return False
    sp = clean_species_key(poke_name)
    return sp in WEATHER_SWEEPERS[archetype] or clean_id(sp) in WEATHER_SWEEPERS[archetype]


def detect_team_weather_synergy(
    team_pokes: List[Dict[str, Any]], field: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Identify Rain/Sun/Sand team archetype and whether setter/sweepers are alive."""
    cur_weather = str((field or {}).get("weather") or "")
    for archetype in ("Rain", "Sun", "Sand"):
        setters = [p for p in team_pokes if is_weather_setter(str(p.get("name") or ""), archetype)]
        sweepers = [p for p in team_pokes if is_weather_sweeper(str(p.get("name") or ""), archetype)]
        if setters and sweepers:
            setter_alive = any(float(p.get("hp_percent", 100)) > 0 for p in setters)
            sweeper_alive = any(float(p.get("hp_percent", 100)) > 0 for p in sweepers)
            return {
                "archetype": archetype,
                "weather_active": archetype.lower() in cur_weather.lower(),
                "setter_alive": setter_alive,
                "sweeper_alive": sweeper_alive,
            }
    return {
        "archetype": None,
        "weather_active": False,
        "setter_alive": False,
        "sweeper_alive": False,
    }

SPEED_MULTIPLIER_ABILITIES = {
    "swiftswim": ("rain", 2.0),
    "chlorophyll": ("sun", 2.0),
    "sandrush": ("sand", 2.0),
    "slushrush": ("snow", 2.0),
}

STAGE_MULTIPLIERS = {
    -6: 2 / 8, -5: 2 / 7, -4: 2 / 6, -3: 2 / 5, -2: 2 / 4, -1: 2 / 3,
    0: 1.0,
    1: 3 / 2, 2: 4 / 2, 3: 5 / 2, 4: 6 / 2, 5: 7 / 2, 6: 8 / 2,
}


def clean_id(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


# Built-in fallback canonical names (extended dynamically from Showdown Dex at load time)
CANONICAL_ABILITY_MAP: Dict[str, str] = {
    "levitate": "Levitate",
    "flashfire": "Flash Fire",
    "waterabsorb": "Water Absorb",
    "voltabsorb": "Volt Absorb",
    "lightningrod": "Lightning Rod",
    "stormdrain": "Storm Drain",
    "sapsipper": "Sap Sipper",
    "eartheater": "Earth Eater",
    "motordrive": "Motor Drive",
    "dryskin": "Dry Skin",
    "thickfat": "Thick Fat",
    "multiscale": "Multiscale",
    "shadowshield": "Shadow Shield",
    "technician": "Technician",
    "hugepower": "Huge Power",
    "purepower": "Pure Power",
    "scrappy": "Scrappy",
    "moldbreaker": "Mold Breaker",
    "teravolt": "Teravolt",
    "turboblaze": "Turboblaze",
    "swiftswim": "Swift Swim",
    "chlorophyll": "Chlorophyll",
    "sandrush": "Sand Rush",
    "slushrush": "Slush Rush",
    "surgesurfer": "Surge Surfer",
    "drizzle": "Drizzle",
    "drought": "Drought",
    "sandstream": "Sand Stream",
    "snowwarning": "Snow Warning",
    "goodasgold": "Good as Gold",
    "magicbounce": "Magic Bounce",
    "purifyingsalt": "Purifying Salt",
    "supremeoverlord": "Supreme Overlord",
    "protosynthesis": "Protosynthesis",
    "quarkdrive": "Quark Drive",
    "regenerator": "Regenerator",
    "intimidate": "Intimidate",
    "ironbarbs": "Iron Barbs",
    "roughskin": "Rough Skin",
    "static": "Static",
    "flamebody": "Flame Body",
    "toughclaws": "Tough Claws",
    "aerilate": "Aerilate",
    "pixilate": "Pixilate",
    "refrigerate": "Refrigerate",
    "adaptability": "Adaptability",
    "sheerforce": "Sheer Force",
    "strongjaw": "Strong Jaw",
    "skilllink": "Skill Link",
    "parentalbond": "Parental Bond",
    "filter": "Filter",
    "solidrock": "Solid Rock",
    "prismarmor": "Prism Armor",
    "vesselofruin": "Vessel of Ruin",
    "swordofruin": "Sword of Ruin",
    "beadsofruin": "Beads of Ruin",
    "tabletsofruin": "Tablets of Ruin",
    "psychicsurge": "Psychic Surge",
    "grassysurge": "Grassy Surge",
    "electricsurge": "Electric Surge",
    "mistysurge": "Misty Surge",
    "unaware": "Unaware",
    "magicguard": "Magic Guard",
    "guts": "Guts",
    "sturdy": "Sturdy",
    "prankster": "Prankster",
    "naturalcure": "Natural Cure",
    "clearbody": "Clear Body",
    "defiant": "Defiant",
    "competitive": "Competitive",
    "contrary": "Contrary",
    "speedboost": "Speed Boost",
    "beastboost": "Beast Boost",
    "soulheart": "Soul-Heart",
    "thermalexchange": "Thermal Exchange",
    "wellbakedbody": "Well-Baked Body",
    "windrider": "Wind Rider",
    "waterbubble": "Water Bubble",
    "fluffy": "Fluffy",
    "furcoat": "Fur Coat",
    "icescales": "Ice Scales",
    "marvelscale": "Marvel Scale",
}

CANONICAL_ITEM_MAP: Dict[str, str] = {
    "choiceband": "Choice Band",
    "choicespecs": "Choice Specs",
    "choicescarf": "Choice Scarf",
    "lifeorb": "Life Orb",
    "leftovers": "Leftovers",
    "rockyhelmet": "Rocky Helmet",
    "heavydutyboots": "Heavy-Duty Boots",
    "assaultvest": "Assault Vest",
    "focussash": "Focus Sash",
    "boosterenergy": "Booster Energy",
    "blackglasses": "Black Glasses",
    "miracleseed": "Miracle Seed",
    "charcoal": "Charcoal",
    "mysticwater": "Mystic Water",
    "magnet": "Magnet",
    "spelltag": "Spell Tag",
    "silkscarf": "Silk Scarf",
    "expertbelt": "Expert Belt",
    "muscleband": "Muscle Band",
    "wiseglasses": "Wise Glasses",
    "eviolite": "Eviolite",
    "airballoon": "Air Balloon",
    "damprock": "Damp Rock",
    "heatrock": "Heat Rock",
    "smoothrock": "Smooth Rock",
    "icyrock": "Icy Rock",
    "wellspringmask": "Wellspring Mask",
    "hearthflamemask": "Hearthflame Mask",
    "cornerstonemask": "Cornerstone Mask",
    "loadeddice": "Loaded Dice",
    "covertcloak": "Covert Cloak",
    "clearamulet": "Clear Amulet",
    "weaknesspolicy": "Weakness Policy",
    "throatspray": "Throat Spray",
    "mentalherb": "Mental Herb",
    "whiteherb": "White Herb",
    "powerherb": "Power Herb",
    "sitrusberry": "Sitrus Berry",
    "lumberry": "Lum Berry",
    "flameorb": "Flame Orb",
    "toxicorb": "Toxic Orb",
    "blacksludge": "Black Sludge",
    "lightclay": "Light Clay",
    "terrainextender": "Terrain Extender",
    "shedshell": "Shed Shell",
    "metronome": "Metronome",
    "scopelens": "Scope Lens",
    "razorclaw": "Razor Claw",
    "safetygoggles": "Safety Goggles",
    "protectivepads": "Protective Pads",
    "punchingglove": "Punching Glove",
}


def register_canonical_dex_names(abilities: Dict[str, str], items: Dict[str, str]) -> None:
    if abilities:
        CANONICAL_ABILITY_MAP.update(abilities)
    if items:
        CANONICAL_ITEM_MAP.update(items)


def canonicalize_ability(raw: Any) -> Optional[str]:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    cid = clean_id(s)
    if cid in CANONICAL_ABILITY_MAP:
        return CANONICAL_ABILITY_MAP[cid]
    # If already properly spaced/cased (e.g. "Huge Power"), keep it; otherwise drop unknown lowercase IDs
    # so @smogon/calc falls back to species' default legal ability instead of disabling it!
    return s if any(ch.isupper() for ch in s) else None


def canonicalize_item(raw: Any) -> Optional[str]:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    cid = clean_id(s)
    if cid in CANONICAL_ITEM_MAP:
        return CANONICAL_ITEM_MAP[cid]
    if cid in ("megastone", "nothing", "none"):
        return None
    return s if any(ch.isupper() for ch in s) else None


def normalize_calc_side(side_obj: Any) -> Any:
    """Normalize attacker/defender dict so @smogon/calc NEVER silently disables Levitate/items!"""
    if not isinstance(side_obj, dict):
        return side_obj
    out = dict(side_obj)
    if "ability" in out:
        ab = canonicalize_ability(out.get("ability"))
        if ab:
            out["ability"] = ab
        else:
            out.pop("ability", None)
    if "item" in out:
        it = canonicalize_item(out.get("item"))
        if it:
            out["item"] = it
        else:
            out.pop("item", None)
    return out


def clean_species_key(name: Any) -> str:
    return str(name or "").split(",")[0].strip().lower()


def resolve_mega_form(base_species: str, stone_name: str = "") -> str:
    """Resolve exact Mega form name including X/Y dual-Mega variants."""
    base = str(base_species or "").split(",")[0].strip()
    if not base:
        return ""
    if "-mega" in base.lower():
        return base
    stone = str(stone_name or "").strip().lower()
    if stone.endswith(" x") or stone.endswith("itex"):
        return f"{base}-Mega-X"
    if stone.endswith(" y") or stone.endswith("itey"):
        return f"{base}-Mega-Y"
    return f"{base}-Mega"


def get_mega_info(species_name: str) -> Optional[Dict[str, Any]]:
    key = clean_species_key(species_name)
    return MEGA_SPECIES_DATA.get(key)


def get_mega_ability(species_name: str) -> Optional[str]:
    info = get_mega_info(species_name)
    return str(info["ability"]) if info and info.get("ability") else None


def format_ability_cn(ability_en: str) -> str:
    if not ability_en:
        return ""
    cid = clean_id(ability_en)
    cn = ABILITY_CN_LABELS.get(cid)
    return f"{ability_en}（{cn}）" if cn else ability_en


def parse_packed_team_sets(packed: str) -> Dict[str, Dict[str, Any]]:
    """Parse Showdown packed team string into per-species EV/Nature/Ability/Item dicts.

    Format per mon:
      NICKNAME|SPECIES|ITEM|ABILITY|MOVES|NATURE|EVS|GENDER|IVS|SHINY|LEVEL|HAPPINESS...
    EVs order: hp,atk,def,spa,spd,spe
    """
    sets: Dict[str, Dict[str, Any]] = {}
    ev_keys = ("hp", "atk", "def", "spa", "spd", "spe")
    for chunk in str(packed or "").split("]"):
        chunk = chunk.strip()
        if not chunk:
            continue
        fields = chunk.split("|")
        species = (fields[1] if len(fields) > 1 and fields[1] else fields[0]).strip()
        if not species:
            continue
        nature = fields[5].strip() if len(fields) > 5 else ""
        ev_raw = fields[6].strip() if len(fields) > 6 else ""
        evs: Dict[str, int] = {}
        if ev_raw:
            ev_parts = ev_raw.split(",")
            for idx, key in enumerate(ev_keys):
                if idx < len(ev_parts) and ev_parts[idx].strip().isdigit():
                    val = int(ev_parts[idx].strip())
                    if val > 0:
                        evs[key] = val
        entry = {
            "species": species,
            "nature": nature or None,
            "evs": evs or None,
            "ability_raw": fields[3].strip() if len(fields) > 3 else "",
            "item_raw": fields[2].strip() if len(fields) > 2 else "",
        }
        full_key = clean_species_key(species)
        base_key = re.sub(r"-mega(-[xy])?$", "", full_key)
        sets[full_key] = entry
        sets.setdefault(base_key, entry)
    return sets


def compute_effective_speed(
    species_name: str,
    raw_speed: int,
    *,
    spe_stage: int = 0,
    is_tailwind: bool = False,
    field: Optional[Dict[str, Any]] = None,
    item: Optional[str] = None,
    ability: Optional[str] = None,
    status: Optional[str] = None,
    is_booster_active: bool = False,
) -> int:
    """Ability- and Mega-aware effective speed calculation."""
    field = field or {}
    clean_sp = clean_species_key(species_name)
    spe = float(raw_speed or 200)

    clamped = max(-6, min(6, int(spe_stage or 0)))
    spe *= STAGE_MULTIPLIERS.get(clamped, 1.0)

    if is_tailwind:
        spe *= 2.0
    if status and str(status).lower() == "par":
        spe *= 0.5

    item_id = clean_id(item)
    if "choicescarf" in item_id or item_id == "scarf":
        spe *= 1.5
    elif item_id in ("ironball", "machobrace"):
        spe *= 0.5

    # Resolve Mega ability automatically if species is a Mega form and ability wasn't passed
    eff_ability = ability or get_mega_ability(species_name) or ""
    ab_id = clean_id(eff_ability)

    weather = str(field.get("weather") or "").lower()
    terrain = str(field.get("terrain") or "").lower()

    if ab_id in SPEED_MULTIPLIER_ABILITIES:
        req_weather, mult = SPEED_MULTIPLIER_ABILITIES[ab_id]
        if req_weather in weather:
            spe *= mult
    elif ab_id == "surgesurfer" and "electric" in terrain:
        spe *= 2.0
    elif ab_id == "quickfeet" and status:
        spe *= 1.5
    else:
        # Species fallback when ability wasn't explicitly revealed yet
        if "rain" in weather and clean_sp in {
            "swampert-mega", "barraskewda", "kingdra", "omastar", "kabutops", "ludicolo", "basculegion"
        }:
            spe *= 2.0
        elif "sun" in weather and clean_sp in {
            "venusaur", "scovillain", "victreebel", "lilligant", "lilligant-hisui"
        }:
            spe *= 2.0
        elif "sand" in weather and clean_sp in {"excadrill", "dracozolt", "houndstone", "stoutland"}:
            spe *= 2.0
        elif "snow" in weather and clean_sp in {"cetitan", "sandslash-alola", "beartic"}:
            spe *= 2.0
        elif "electric" in terrain and clean_sp == "raichu-alola":
            spe *= 2.0

    paradox_speeders = {
        "iron valiant", "roaring moon", "iron moth", "iron boulder", "iron jugulis", "scream tail"
    }
    if is_booster_active or "boosterenergy" in item_id:
        if clean_sp in paradox_speeders:
            spe *= 1.5
    elif ("sun" in weather and ab_id == "protosynthesis") or ("electric" in terrain and ab_id == "quarkdrive"):
        if clean_sp in paradox_speeders:
            spe *= 1.5

    return max(1, int(spe))


def _resolve_turn_order(
    spe_a: int,
    prio_a: int,
    spe_b: int,
    prio_b: int,
    *,
    is_trick_room: bool = False,
) -> Tuple[bool, str]:
    if prio_a > prio_b:
        return True, f"先制度压制 (+{prio_a} vs +{prio_b})"
    if prio_b > prio_a:
        return False, f"对方先制度压制 (+{prio_b} vs +{prio_a})"
    if is_trick_room:
        if spe_a < spe_b:
            return True, f"戏法空间低速先手 ({spe_a} vs {spe_b})"
        if spe_a > spe_b:
            return False, f"戏法空间对方更慢先手 ({spe_b} vs {spe_a})"
        return True, "戏法空间同速"
    if spe_a > spe_b:
        return True, f"速度压制 ({spe_a} vs {spe_b})"
    if spe_a < spe_b:
        return False, f"对方高速先手 ({spe_b} vs {spe_a})"
    return True, "常规同速"


def _infer_opponent_role(opp_name: str, revealed_moves: List[str], calc: Any) -> str:
    """Return 'physical', 'special', or 'mixed' for Will-O-Wisp evaluation."""
    sp = clean_species_key(opp_name)
    sp_id = clean_id(sp)
    if sp in PHYSICAL_ATTACKERS or sp_id in PHYSICAL_ATTACKERS:
        return "physical"
    if sp in SPECIAL_ATTACKERS or sp_id in SPECIAL_ATTACKERS:
        return "special"
    # Check revealed moves if species is unknown
    phys = 0
    spec = 0
    if calc is not None:
        for mv in revealed_moves[:4]:
            try:
                r = calc.calculate(attacker=opp_name, defender="Mew", move=mv)
                if r and r.get("success"):
                    cat = r.get("category")
                    if cat == "Physical":
                        phys += 1
                    elif cat == "Special":
                        spec += 1
            except Exception:
                pass
    if phys > spec:
        return "physical"
    if spec > phys:
        return "special"
    return "mixed"


def _status_move_immunity_reason(
    move_id: str,
    opp_name: str,
    opp_ability: Optional[str],
    opp_status: Optional[str],
    opp_side_conditions: Dict[str, Any],
    *,
    field: Optional[Dict[str, Any]] = None,
    my_active: Optional[Dict[str, Any]] = None,
    my_side_conditions: Optional[Dict[str, Any]] = None,
    opp_item: Optional[str] = None,
) -> Optional[str]:
    sp = clean_species_key(opp_name)
    ab = clean_id(opp_ability)
    fld = field or {}
    weather = str(fld.get("weather") or "").strip().lower()
    terrain = str(fld.get("terrain") or "").strip().lower()
    my_sc = my_side_conditions or {}

    # Weather / Terrain conditional self-field & screen moves
    if move_id == "auroraveil":
        if "snow" not in weather and "hail" not in weather:
            return "极光幕仅在雪天下有效，当前无雪天必定失败"
        if my_sc.get("auroraveil"):
            return "我方场上已有极光幕"
        return None
    if move_id == "reflect" and my_sc.get("reflect"):
        return "我方场上已有反射壁"
    if move_id == "lightscreen" and my_sc.get("lightscreen"):
        return "我方场上已有光墙"
    if move_id == "raindance" and "rain" in weather:
        return "场上已经是雨天，无需重复祈雨"
    if move_id == "sunnyday" and "sun" in weather:
        return "场上已经是晴天，无需重复大晴天"
    if move_id == "sandstorm" and "sand" in weather:
        return "场上已经是沙暴，无需重复沙暴"
    if move_id in ("snowscape", "hail") and ("snow" in weather or "hail" in weather):
        return "场上已经是雪天，无需重复下雪"
    if move_id == "electricterrain" and "electric" in terrain:
        return "场上已经是电气场地"
    if move_id == "grassyterrain" and "grassy" in terrain:
        return "场上已经是青草场地"
    if move_id == "psychicterrain" and "psychic" in terrain:
        return "场上已经是精神场地"
    if move_id == "mistyterrain" and "misty" in terrain:
        return "场上已经是薄雾场地"

    if move_id == "rest" and my_active:
        if ("electric" in terrain or "misty" in terrain) and is_pokemon_grounded(
            str(my_active.get("name") or ""), my_active.get("ability"), my_active.get("item")
        ):
            t_cn = "电气场地" if "electric" in terrain else "薄雾场地"
            return f"{t_cn}下地面宝可梦无法陷入睡眠，睡觉必然失败"

    if move_id == "stealthrock" and opp_side_conditions.get("stealthrock"):
        return "对方场上已有隐形岩"
    if move_id == "spikes" and int(opp_side_conditions.get("spikes") or 0) >= 3:
        return "对方场上撒菱已满3层"
    if move_id == "toxicspikes" and int(opp_side_conditions.get("toxicspikes") or 0) >= 2:
        return "对方场上毒菱已满2层"
    if move_id == "stickyweb" and opp_side_conditions.get("stickyweb"):
        return "对方场上已有黏黏网"

    if move_id in {"stealthrock", "spikes", "toxicspikes", "stickyweb"}:
        if ab == "magicbounce":
            return "对手魔法镜会反弹钉子"
        return None

    sleep_moves = {"spore", "sleeppowder", "yawn", "hypnosis", "sing", "darkvoid", "lovelykiss"}
    all_status_moves = {"willowisp", "thunderwave", "toxic", "glare", "stunspore"} | sleep_moves

    if move_id in ({"taunt", "encore", "leechseed"} | all_status_moves):
        if ab in ABILITY_STATUS_BLOCK:
            return f"对手特性 {opp_ability} 免疫/反弹变化技"

    if move_id in all_status_moves:
        if opp_status:
            return f"对手已处于异常状态 ({opp_status})，重复施加无效"
        opp_grounded = is_pokemon_grounded(opp_name, opp_ability, opp_item)
        if opp_grounded and "misty" in terrain:
            return "薄雾场地保护地面目标免疫所有异常状态"
        if opp_grounded and "electric" in terrain and move_id in sleep_moves:
            return "电气场地保护地面目标免疫睡眠招式"

    if move_id == "willowisp":
        if sp in FIRE_IMMUNE_SPECIES:
            return "对手为火属性，免疫鬼火灼伤"
        if ab in ABILITY_BURN_IMMUNE:
            return f"对手特性 {opp_ability} 免疫或受益于鬼火"
    elif move_id == "thunderwave":
        if sp in TWAVE_IMMUNE_SPECIES:
            return "对手为电/地面属性，免疫电磁波"
        if ab in ABILITY_PAR_IMMUNE:
            return f"对手特性 {opp_ability} 免疫电磁波"
    elif move_id == "toxic":
        if sp in TOXIC_IMMUNE_SPECIES:
            return "对手为毒/钢属性，免疫剧毒"
        if ab in ABILITY_TOXIC_IMMUNE:
            return f"对手特性 {opp_ability} 免疫剧毒"
    elif move_id in {"spore", "sleeppowder", "stunspore", "leechseed"}:
        if sp in GRASS_SPECIES or ab == "overcoat":
            return "对手草系/防尘免疫孢子与寄生种子"

    return None


def _scale_supreme_overlord(calc_res: Dict[str, Any], my_active: Dict[str, Any], fainted_allies: int) -> Dict[str, Any]:
    """Apply Gen 9 Kingambit Supreme Overlord (+10% per fainted ally, max +50%)."""
    if not calc_res or not calc_res.get("success") or calc_res.get("category") == "Status":
        return calc_res
    if fainted_allies <= 0:
        return calc_res
    ab_id = clean_id(my_active.get("ability"))
    sp_id = clean_id(my_active.get("name"))
    if ab_id != "supremeoverlord" and sp_id != "kingambit":
        return calc_res
    mult = 1.0 + 0.1 * min(5, int(fainted_allies))
    out = dict(calc_res)
    out["min_percent"] = round(float(out.get("min_percent") or 0.0) * mult, 1)
    out["max_percent"] = round(float(out.get("max_percent") or 0.0) * mult, 1)
    if out.get("min_damage") is not None:
        out["min_damage"] = int(round(float(out["min_damage"]) * mult))
    if out.get("max_damage") is not None:
        out["max_damage"] = int(round(float(out["max_damage"]) * mult))
    out["supreme_overlord_stacks"] = min(5, int(fainted_allies))
    return out


def evaluate_turn_enhanced(
    engine: Any,
    bot_state: Dict[str, Any],
) -> Dict[str, Any]:
    """Upgraded tactical turn evaluator built on top of the external engine's calc & KB."""
    brain = engine.brain
    calc = engine.calc
    learning_model = brain.learning_model
    hazard_mgr = engine.hazard_manager
    mega_mgr = engine.mega_manager
    inf_engine = engine.inference

    my_active = dict(bot_state["my_active"])
    opp_active = dict(bot_state["opp_active"])
    field = dict(bot_state.get("field") or {})
    my_side_conditions = dict(bot_state.get("my_side_conditions") or {})
    opp_side_conditions = dict(bot_state.get("opp_side_conditions") or {})
    my_boosts = dict(bot_state.get("my_boosts") or {})
    opp_boosts = dict(bot_state.get("opp_boosts") or {})
    my_status = bot_state.get("my_status")
    opp_status = bot_state.get("opp_status")
    is_trick_room = bool(field.get("trickroom") or (field.get("pseudoweather") or {}).get("trickroom"))
    opp_has_mega_evolved = bool(bot_state.get("opp_has_mega_evolved"))
    opp_turns_on_field = int(bot_state.get("opp_turns_on_field") or 0)
    my_turns_on_field = int(bot_state.get("my_turns_on_field") or 0)
    opp_revealed_moves = list(bot_state.get("opp_revealed_moves") or [])
    opp_revealed_ability = bot_state.get("opp_revealed_ability") or opp_active.get("ability")
    opp_revealed_item = bot_state.get("opp_revealed_item") or opp_active.get("item")
    fainted_allies = int(bot_state.get("my_fainted_count") or 0)
    room = bot_state.get("room")

    my_bench = list(bot_state.get("my_bench") or [])
    opp_bench = list(bot_state.get("opp_bench") or [])
    opp_team_names = list(bot_state.get("opp_team_all") or [])
    if not opp_team_names:
        opp_team_names = [opp_active["name"]] + [p.get("name", "") for p in opp_bench if p.get("name")]

    # 1. Resolve possible opponent forms FIRST (smart dual-Mega disambiguation: Charizard-Y vs X!)
    raw_possible_forms = mega_mgr.get_possible_forms(opp_active["name"], opp_has_mega_evolved)
    if not raw_possible_forms:
        raw_possible_forms = [opp_active["name"]]
    possible_opp_forms, confident_primary_form = resolve_opponent_mega_forms(
        opp_active["name"],
        opp_has_mega_evolved,
        raw_possible_forms,
        opp_revealed_moves=opp_revealed_moves,
        opp_team_all=opp_team_names,
        opp_revealed_ability=opp_revealed_ability,
        field=field,
    )

    # Query opponent profile using primary inferred Mega form when un-Mega'd (e.g. Charizard -> Charizard-Mega-Y)
    primary_opp_form = possible_opp_forms[0]
    opp_profile = brain.predict_opponent_profile(
        primary_opp_form,
        revealed_item=opp_revealed_item,
        revealed_ability=opp_revealed_ability,
        room=room,
    )
    opp_mega_info = get_mega_info(primary_opp_form) or get_mega_info(opp_active["name"])
    if opp_mega_info:
        opp_profile["likely_ability"] = opp_mega_info["ability"]
        opp_profile["likely_item"] = "Mega Stone"
    elif opp_revealed_ability:
        opp_profile["likely_ability"] = opp_revealed_ability

    # Include any revealed moves at top of opponent threat pool
    likely_moves = list(opp_profile.get("likely_moves") or ["Tackle"])
    for rm in reversed(opp_revealed_moves):
        if rm and all(clean_id(rm) != clean_id(x) for x in likely_moves):
            likely_moves.insert(0, rm)
    likely_moves = likely_moves[:5]
    opp_profile["likely_moves"] = likely_moves

    # For dual-Mega species with confident team/clue inference (e.g. Charizard-Y), focus threat/speed on primary form
    eval_opp_forms = possible_opp_forms[:1] if (confident_primary_form and len(possible_opp_forms) > 1 and clean_species_key(opp_active["name"]) in ("charizard", "mewtwo")) else possible_opp_forms

    # 2. Compute true effective speed (with Mega form & Mega ability like Swampert-Mega Swift Swim!)
    our_raw_spe = int(my_active.get("speed") or 200)
    our_eff_spe = compute_effective_speed(
        my_active["name"],
        our_raw_spe,
        spe_stage=int(my_boosts.get("spe") or 0),
        is_tailwind=bool(my_side_conditions.get("tailwind")),
        field=field,
        item=my_active.get("item"),
        ability=my_active.get("ability"),
        status=my_status,
    )

    opp_eff_spe = 0
    opp_speed_form = primary_opp_form
    opp_speed_ability = opp_profile.get("likely_ability")
    for form_name in eval_opp_forms:
        f_mega = get_mega_info(form_name)
        if f_mega:
            f_base_spe = int(f_mega["base_spe"])
            f_ability = f_mega["ability"]
            f_item = "Mega Stone"
        else:
            f_base_spe = int((calc.get_info(species=form_name) or {}).get("base_speed", 100))
            f_ability = opp_profile.get("likely_ability")
            f_item = opp_profile.get("likely_item")
        nat_max_spe = inf_engine.calc_max_natural_speed(f_base_spe)
        # Note: if opponent is Mega / holding Mega Stone, they CANNOT hold Choice Scarf!
        is_form_scarf = bool(opp_profile.get("is_scarf")) and f_mega is None
        eff_spe = compute_effective_speed(
            form_name,
            nat_max_spe,
            spe_stage=int(opp_boosts.get("spe") or 0),
            is_tailwind=bool(opp_side_conditions.get("tailwind")),
            field=field,
            item="Choice Scarf" if is_form_scarf else f_item,
            ability=f_ability,
            status=opp_status,
        )
        if eff_spe > opp_eff_spe:
            opp_eff_spe = eff_spe
            opp_speed_form = form_name
            opp_speed_ability = f_ability

    # If opponent is already Mega or guaranteed Mega in weather, surface that ability clearly
    effective_opp_ability = opp_speed_ability or opp_profile.get("likely_ability")
    opp_profile["likely_ability"] = effective_opp_ability

    # 3. Evaluate opponent threats across forms & moves (with proper Mega abilities + boosts/status)
    max_threat_pct = 0.0
    opp_threat_move = likely_moves[0] if likely_moves else "Tackle"
    opp_threat_prio = 0
    opp_faster = False
    opp_lethal_prio_moves: List[Tuple[int, str, float]] = []

    my_hp = float(my_active.get("hp_percent", 100))
    opp_hp = float(opp_active.get("hp_percent", 100))

    my_calc_obj = {
        "name": my_active["name"],
        "item": my_active.get("item"),
        "ability": my_active.get("ability"),
        "nature": my_active.get("nature"),
        "evs": my_active.get("evs"),
        "boosts": my_boosts,
        "status": my_status,
    }

    my_grounded = is_pokemon_grounded(my_active["name"], my_active.get("ability"), my_active.get("item"))
    cur_terrain_l = str(field.get("terrain") or "").strip().lower()
    cur_weather_l = str(field.get("weather") or "").strip().lower()

    for form_name in eval_opp_forms:
        f_mega = get_mega_info(form_name)
        f_ability = (
            f_mega["ability"]
            if f_mega
            else ("Scrappy" if mega_mgr.is_scrappy_active(form_name) else opp_profile.get("likely_ability"))
        )
        f_item = "Mega Stone" if f_mega else opp_profile.get("likely_item")
        f_grounded = is_pokemon_grounded(form_name, f_ability, f_item)
        for omove in likely_moves[:4]:
            omove_id = clean_id(omove)
            # Fake Out / First Impression cannot be used after opponent's first turn on field!
            if omove_id in FIRST_TURN_ONLY_MOVES and opp_turns_on_field >= 1:
                continue
            # 2-turn weather/Power Herb charge moves (e.g. Solar Beam outside Sun, Electro Shot outside Rain)
            # do NOT hit immediately on turn 1!
            opp_needs_charge, _ = get_charge_move_status(omove, field, item=f_item)
            if opp_needs_charge:
                continue
            calc_omove = resolve_nature_power_move(field) if omove_id == "naturepower" else omove
            tcalc = calc.calculate(
                attacker={
                    "name": form_name,
                    "item": f_item,
                    "ability": f_ability,
                    "boosts": opp_boosts,
                    "status": opp_status,
                },
                defender=my_calc_obj,
                move=calc_omove,
                field=field,
            )
            if not (tcalc and tcalc.get("success")) or tcalc.get("category") == "Status":
                continue
            tpct = float(tcalc.get("max_percent") or 0.0)
            mprio = int(tcalc.get("move_priority") or 0)
            if omove_id == "grassyglide" and "grassy" in cur_terrain_l and f_grounded:
                mprio = max(mprio, 1)
            # Psychic Terrain blocks ALL opposing priority moves against our grounded active Pokemon!
            if mprio > 0 and "psychic" in cur_terrain_l and my_grounded:
                continue

            m_faster, _ = _resolve_turn_order(
                opp_eff_spe, mprio, our_eff_spe, 0, is_trick_room=is_trick_room
            )
            if tpct > max_threat_pct:
                max_threat_pct = tpct
                opp_threat_move = omove
                opp_threat_prio = mprio
                opp_faster = m_faster
            if mprio > 0 and tpct >= my_hp:
                opp_lethal_prio_moves.append((mprio, omove, tpct))

    opp_has_lethal_priority = len(opp_lethal_prio_moves) > 0
    opp_max_lethal_prio = max((p for p, _, _ in opp_lethal_prio_moves), default=0)

    # Active strategic value & survival flags
    active_val = brain.evaluate_pokemon_strategic_value(
        my_active, opp_bench, opp_side_conditions, is_active=True
    )
    healthy_carries = [
        p
        for p in my_bench
        if brain.evaluate_pokemon_strategic_value(p, opp_bench, opp_side_conditions) >= 0.60
        and float(p.get("hp_percent", 100)) > 50
    ]
    has_healthy_carry = len(healthy_carries) > 0
    in_lethal_danger = (opp_faster and max_threat_pct >= my_hp * 0.96) or opp_has_lethal_priority
    is_active_fodder = active_val <= 0.42
    has_sash_or_sturdy = (
        (clean_id(my_active.get("item")) == "focussash" and my_hp >= 99)
        or (clean_id(my_active.get("ability")) == "sturdy" and my_hp >= 99)
    )
    my_team_all = [my_active] + list(bot_state.get("full_my_bench") or my_bench)
    my_alive_count = sum(1 for p in my_team_all if float(p.get("hp_percent", 0)) > 0)
    weather_syn = detect_team_weather_synergy(my_team_all, field)
    w_arch = weather_syn["archetype"]
    active_is_sweeper = is_weather_sweeper(my_active["name"], w_arch)
    active_is_setter = is_weather_setter(my_active["name"], w_arch)

    # Protect weather sweepers (e.g. Swampert-Mega / Barraskewda) from ever being treated as fodder!
    if active_is_sweeper and my_hp >= 35 and weather_syn["setter_alive"]:
        active_val = max(active_val, 0.80)
        is_active_fodder = False

    # 4. Pre-evaluate all our damaging moves first (so status moves know if we have a KO!)
    disabled_set = {clean_id(m) for m in (my_active.get("disabled_moves") or [])}
    opp_def_form = possible_opp_forms[0]
    opp_def_mega = get_mega_info(opp_def_form)
    opp_def_obj = {
        "name": opp_def_form,
        "item": "Mega Stone" if opp_def_mega else opp_profile.get("likely_item"),
        "ability": opp_def_mega["ability"] if opp_def_mega else effective_opp_ability,
        "boosts": opp_boosts,
        "status": opp_status,
    }

    move_calcs: List[Tuple[int, str, str, Optional[Dict[str, Any]]]] = []
    best_attack_min_pct = 0.0
    best_attack_max_pct = 0.0
    has_guaranteed_safe_ko = False
    has_any_ohko = False
    has_faster_ko = False

    opp_grounded = is_pokemon_grounded(
        opp_def_form, opp_def_obj.get("ability"), opp_def_obj.get("item")
    )

    for idx, move_name in enumerate(my_active.get("moves") or []):
        mid = clean_id(move_name)
        if mid in disabled_set or (mid in FIRST_TURN_ONLY_MOVES and my_turns_on_field >= 1):
            move_calcs.append((idx, move_name, mid, None))
            continue
        calc_move_name = resolve_nature_power_move(field) if mid == "naturepower" else move_name
        cres = calc.calculate(
            attacker=my_calc_obj,
            defender=opp_def_obj,
            move=calc_move_name,
            field=field,
        )
        cres = _scale_supreme_overlord(cres, my_active, fainted_allies)
        move_calcs.append((idx, move_name, mid, cres))
        if cres and cres.get("success") and cres.get("category") != "Status":
            mn = float(cres.get("min_percent") or 0.0)
            mx = float(cres.get("max_percent") or 0.0)
            m_acc = get_effective_move_accuracy(
                calc_move_name, field, attacker_ability=str(my_active.get("ability") or "")
            )
            needs_charge, _ = get_charge_move_status(move_name, field, item=my_active.get("item"))
            mprio = int(cres.get("move_priority") or 0)
            if mid == "grassyglide" and "grassy" in cur_terrain_l and my_grounded:
                mprio = max(mprio, 1)
            blocked_by_psy = mprio > 0 and "psychic" in cur_terrain_l and opp_grounded
            if mx > 0 and not cres.get("is_immune") and not blocked_by_psy and not needs_charge:
                best_attack_min_pct = max(best_attack_min_pct, mn * m_acc)
                best_attack_max_pct = max(best_attack_max_pct, mx * m_acc)
                m_fast, _ = _resolve_turn_order(
                    our_eff_spe, mprio, opp_eff_spe, opp_threat_prio, is_trick_room=is_trick_room
                )
                if mn >= opp_hp and m_acc >= 0.85:
                    has_any_ohko = True
                    if m_fast:
                        has_faster_ko = True
                    if mprio == 0 and (m_fast or (not in_lethal_danger and max_threat_pct < my_hp * 0.65)):
                        has_guaranteed_safe_ko = True
                elif mx >= opp_hp and m_fast and m_acc >= 0.70:
                    has_faster_ko = True

    opp_role = _infer_opponent_role(opp_def_form, opp_revealed_moves, calc)
    candidates: List[Dict[str, Any]] = []

    # 5. Score our moves (damaging + status)
    for idx, move_name, mid, calc_res in move_calcs:
        if mid in disabled_set:
            candidates.append(
                {
                    "type": "move",
                    "action": f"move {idx + 1}",
                    "name": move_name,
                    "score": -999.0,
                    "damage_range": "不可用",
                    "desc": f"{move_name} 被禁用 (讲究锁招/定身法/无PP)",
                    "ko_chance": None,
                    "faster": False,
                    "tag": "技能被禁用",
                }
            )
            continue
        if mid in FIRST_TURN_ONLY_MOVES and my_turns_on_field >= 1:
            candidates.append(
                {
                    "type": "move",
                    "action": f"move {idx + 1}",
                    "name": move_name,
                    "score": -999.0,
                    "damage_range": "首回合限定",
                    "desc": f"{move_name} 仅在登场首回合有效，当前已站场 {my_turns_on_field} 回合",
                    "ko_chance": "无效",
                    "faster": False,
                    "tag": "首回合限定",
                }
            )
            continue

        if calc_res and calc_res.get("success") and calc_res.get("category") != "Status":
            min_pct = float(calc_res.get("min_percent") or 0.0)
            max_pct = float(calc_res.get("max_percent") or 0.0)
            is_immune = bool(calc_res.get("is_immune")) or max_pct == 0

            # Terrain-dependent priority & immunity checks (exact groundedness!)
            move_priority = int(calc_res.get("move_priority") or 0)
            if mid == "grassyglide" and "grassy" in cur_terrain_l and my_grounded:
                move_priority = max(move_priority, 1)
            if mid == "steelroller" and not cur_terrain_l:
                is_immune = True
            if move_priority > 0 and "psychic" in cur_terrain_l and opp_grounded:
                is_immune = True

            if is_immune:
                imm_reason = (
                    f"{move_name} 需要场上存在场地才能发动，当前无场地必定失败"
                    if (mid == "steelroller" and not cur_terrain_l)
                    else f"{move_name} 对目标无效 (属性/特性/精神场地免疫)"
                )
                candidates.append(
                    {
                        "type": "move",
                        "action": f"move {idx + 1}",
                        "name": move_name,
                        "score": -999.0,
                        "damage_range": "0% (免疫)",
                        "desc": imm_reason,
                        "ko_chance": "完全无效",
                        "faster": False,
                        "tag": "技能免疫",
                    }
                )
                continue

            needs_charge, charge_reason = get_charge_move_status(move_name, field, item=my_active.get("item"))
            eff_move_name = resolve_nature_power_move(field) if mid == "naturepower" else move_name
            move_acc = get_effective_move_accuracy(
                eff_move_name, field, attacker_ability=str(my_active.get("ability") or "")
            )
            # If opponent is un-Mega'd Charizard inferred as Mega-Y (Drought!) and we are not in Rain,
            # Mega Evolution happens before attacks and drops Thunder/Hurricane accuracy to 50%!
            if (
                mid in ("thunder", "hurricane")
                and "rain" not in cur_weather_l
                and not opp_has_mega_evolved
                and clean_species_key(opp_def_form) == "charizard-mega-y"
                and clean_id(my_active.get("ability")) != "noguard"
            ):
                move_acc = min(move_acc, 0.55)

            is_sun_nerfed = (
                mid in ("thunder", "hurricane")
                and ("sun" in cur_weather_l or (not opp_has_mega_evolved and clean_species_key(opp_def_form) == "charizard-mega-y" and "rain" not in cur_weather_l))
                and move_acc <= 0.55
            )
            is_reliable_acc = (move_acc >= 0.80) and not needs_charge
            is_ohko_raw = min_pct >= opp_hp
            can_ko_raw = max_pct >= opp_hp
            is_ohko = is_ohko_raw and is_reliable_acc
            can_ko = can_ko_raw and (move_acc >= 0.60) and not needs_charge
            if needs_charge:
                ko_chance = f"需蓄力({charge_reason})"
            elif is_sun_nerfed:
                ko_chance = f"晴天仅{int(round(move_acc * 100))}%命中"
            elif is_ohko_raw and not is_reliable_acc:
                ko_chance = f"低命中斩杀({int(round(move_acc * 100))}%)"
            else:
                ko_chance = calc_res.get("ko_chance") or ("必定斩杀" if is_ohko else ("可斩杀" if can_ko else "削血"))

            # Accurate turn-order resolution: compare our move's priority vs opponent's lethal priority properly
            faster, _ = _resolve_turn_order(
                our_eff_spe, move_priority, opp_eff_spe, opp_threat_prio, is_trick_room=is_trick_room
            )
            if opp_has_lethal_priority:
                if opp_max_lethal_prio > move_priority:
                    faster = False
                elif opp_max_lethal_prio == move_priority:
                    faster, _ = _resolve_turn_order(
                        our_eff_spe, move_priority, opp_eff_spe, opp_max_lethal_prio, is_trick_room=is_trick_room
                    )

            # Cap overkill damage on guaranteed OHKO so 100%-acc KO always beats 80%-acc overkill!
            if is_ohko:
                score = min(opp_hp, 100.0) + min(max_pct, 120.0) * 0.08 + 35.0 * move_acc
            else:
                score = min(max_pct, 120.0) * (move_acc if move_acc < 0.85 else 1.0)
            tag = "消耗磨血"
            is_sucker = mid == "suckerpunch"

            if faster:
                if move_priority > 0:
                    if is_ohko:
                        # If we can safely OHKO with a reliable non-Sucker move while surviving easily,
                        # give Sucker Punch a small mind-game discount so Kowtow Cleave wins when completely safe.
                        if is_sucker and has_guaranteed_safe_ko and not in_lethal_danger and max_threat_pct < my_hp * 0.55:
                            score += 235.0
                            tag = "先制收割 (防变化技)"
                        else:
                            score += 290.0
                            tag = "先制必定收割"
                    elif can_ko:
                        score += 185.0 * (move_acc if move_acc < 0.85 else 1.0)
                        tag = "先制乱数收割"
                    elif in_lethal_danger and not has_sash_or_sturdy:
                        # CRITICAL FIX for Kingambit Sucker Punch!
                        # Regular moves can't even come out before dying; priority moves ACTUALLY hit first!
                        if max_pct >= 45.0:
                            score += 115.0
                            tag = "绝境先制反打"
                        elif max_pct >= 25.0:
                            score += 75.0
                            tag = "先制抢血反制"
                        else:
                            score += 35.0
                            tag = "先制抢血"
                    else:
                        score += 30.0
                        tag = "先制抢血"
                else:
                    if is_ohko:
                        score += 270.0
                        tag = "先手必定收割"
                    elif is_ohko_raw and not is_reliable_acc:
                        score += (55.0 if move_acc <= 0.55 else 145.0 * move_acc)
                        tag = "晴天赌命收割(50%)" if is_sun_nerfed else f"低命中收割({int(round(move_acc * 100))}%)"
                    elif can_ko:
                        score += 145.0 * (move_acc if move_acc < 0.85 else 1.0)
                        tag = "先手乱数斩杀"
                    elif can_ko_raw and move_acc < 0.60:
                        score += 30.0
                        tag = "晴天低命中(50%)" if is_sun_nerfed else f"极低命中({int(round(move_acc * 100))}%)"
                    elif min_pct * move_acc >= 50.0:
                        score += 55.0
                        tag = "先手重创对手"
                    elif max_pct * move_acc >= 35.0:
                        score += 20.0
                        tag = "先手稳健输出"
                    else:
                        tag = "先手消耗磨血"
                score += float(brain.weights.get("speed_advantage_bonus", 15.0))
            else:
                if in_lethal_danger:
                    if has_sash_or_sturdy:
                        if is_ohko:
                            score += 110.0
                            tag = "气带必定反杀"
                        elif can_ko:
                            score += 75.0 * (move_acc if move_acc < 0.85 else 1.0)
                            tag = "气带换血反杀"
                        else:
                            score += 40.0
                            tag = "气带强行打残"
                    elif is_active_fodder:
                        score += 35.0
                        tag = "站场就义换节奏"
                        ko_chance = "后手就义"
                    else:
                        score = max(5.0, score * 0.1 - 40.0)
                        tag = "慢速受制暴毙"
                        ko_chance = "无法出手 (先手被击杀)"
                else:
                    if is_ohko:
                        score += 115.0 if max_threat_pct < my_hp * 0.65 else 85.0
                        tag = "后手承伤斩杀"
                    elif is_ohko_raw and not is_reliable_acc:
                        score += (30.0 if move_acc <= 0.55 else 70.0 * move_acc)
                        tag = "晴天低命中(50%)" if is_sun_nerfed else f"低命中斩杀({int(round(move_acc * 100))}%)"
                    elif can_ko:
                        score += 65.0 * (move_acc if move_acc < 0.85 else 1.0)
                        tag = "后手承伤斩杀"
                    elif can_ko_raw and move_acc < 0.60:
                        score += 18.0
                        tag = "晴天低命中(50%)" if is_sun_nerfed else f"极低命中({int(round(move_acc * 100))}%)"
                    elif min_pct * move_acc >= 50.0:
                        score += 40.0
                        tag = "后手对拼重创"
                    elif max_pct * move_acc >= 35.0:
                        score += 18.0
                        tag = "后手稳健换血"
                    else:
                        tag = "后手对拼换血"
                    if max_pct * move_acc < 25.0 and opp_hp > 25.0 and tag not in ("慢速受制暴毙", "站场就义换节奏"):
                        score = max(5.0, score - 20.0)
                        tag = "微弱抵抗"

            # Explicit accuracy risk & 2-turn weather charge-move discipline
            if needs_charge:
                score = min(score * 0.45, 45.0) - (85.0 if in_lethal_danger else 55.0)
                faster = False
                tag = f"需蓄力({charge_reason})"
            elif mid == "electroshot" and "rain" in cur_weather_l:
                score += 14.0
                if "收割" not in tag and "斩杀" not in tag:
                    tag = "雨天瞬发电光束(+1特攻)"
            elif move_acc <= 0.55:
                score -= (48.0 if is_sun_nerfed else 36.0)
                if "低命中" not in tag and "赌命" not in tag and tag != "慢速受制暴毙":
                    tag = "晴天低命中(50%)" if is_sun_nerfed else f"极低命中({int(round(move_acc * 100))}%)"
            elif move_acc < 0.80:
                score -= (1.0 - move_acc) * 58.0
                if "低命中" not in tag and tag != "慢速受制暴毙":
                    tag += f" [命中{int(round(move_acc * 100))}%]"
            elif move_acc < 0.90:
                score -= (1.0 - move_acc) * 45.0
            elif move_acc < 1.0:
                score -= (1.0 - move_acc) * 18.0

            # Pivot moves (U-turn / Volt Switch / Flip Turn)
            is_pivot = mid in ("uturn", "voltswitch", "flipturn")
            is_contact = mid in ("uturn", "flipturn")
            if is_pivot:
                opp_name_l = clean_species_key(opp_def_form)
                opp_item_l = str(opp_profile.get("likely_item") or "").lower()
                if is_contact:
                    if "helmet" in opp_item_l or any(
                        h in opp_name_l for h in ("alomomola", "landorus", "corviknight", "toxapex", "skarmory", "ting-lu")
                    ):
                        score -= 35.0
                        if my_hp < 25:
                            score -= 70.0
                        tag += " [警惕头盔反伤]"
                    if "ferrothorn" in opp_name_l:
                        score -= 45.0
                        tag += " [警惕草钢铁刺]"
                    elif "garchomp" in opp_name_l:
                        score -= 30.0
                        tag += " [警惕粗糙皮肤]"
                    if "zapdos" in opp_name_l:
                        score -= 25.0
                        tag += " [警惕静电麻痹]"
                    if any(hb in opp_name_l for hb in ("heatran", "volcarona", "moltres")):
                        score -= 30.0
                        tag += " [警惕火躯灼伤]"
                else:
                    score += 15.0

                has_contact_hazard = "警惕" in tag
                if not faster:
                    if in_lethal_danger and not is_active_fodder:
                        score -= 60.0
                        tag = "慢中转暴毙风险"
                    elif my_hp > 25 and not (is_contact and has_contact_hazard and my_hp < 30):
                        slow_bonus = 40.0 + (25.0 if has_healthy_carry else 0.0)
                        if active_is_setter and weather_syn["weather_active"] and weather_syn["sweeper_alive"]:
                            slow_bonus += 24.0
                        if "alomomola" in clean_species_key(my_active["name"]):
                            slow_bonus += 20.0
                        score += slow_bonus
                        tag = "慢速中转·保核无伤登场"
                else:
                    score += 18.0
                    if active_is_setter and weather_syn["weather_active"] and weather_syn["sweeper_alive"]:
                        score += 20.0
                    if "收割" not in tag and "斩杀" not in tag:
                        tag = "先手中转·战术蹭血"

            so_note = ""
            if calc_res.get("supreme_overlord_stacks"):
                so_note = f" [大将×{calc_res['supreme_overlord_stacks']}]"

            candidates.append(
                {
                    "type": "move",
                    "action": f"move {idx + 1}",
                    "name": move_name,
                    "score": round(score, 1),
                    "damage_range": f"{min_pct:.1f}% ~ {max_pct:.1f}%{so_note}",
                    "desc": calc_res.get("desc") or f"{move_name} 预计伤害 {min_pct:.1f}%~{max_pct:.1f}%",
                    "ko_chance": ko_chance,
                    "faster": faster,
                    "tag": tag,
                    "_is_status": False,
                    "_is_priority_ko": bool(faster and move_priority > 0 and can_ko),
                    "_is_guaranteed_ko": bool(faster and is_ohko),
                    "_move_acc": 0.40 if needs_charge else move_acc,
                    "_ml_meta": {
                        "kind": "move",
                        "move_name": eff_move_name,
                        "min_pct": min_pct * (0.35 if needs_charge else move_acc),
                        "max_pct": max_pct * (0.35 if needs_charge else move_acc),
                        "is_immune": False,
                        "faster": faster,
                        "priority": move_priority,
                        "is_status": False,
                    },
                }
            )
            continue

        # ------------------------------------------------------------------
        # Smart Status / Utility Move Scoring (fixes Will-O-Wisp spam & weather/terrain status!)
        # ------------------------------------------------------------------
        immune_reason = _status_move_immunity_reason(
            mid,
            opp_def_form,
            effective_opp_ability,
            opp_status,
            opp_side_conditions,
            field=field,
            my_active=my_active,
            my_side_conditions=my_side_conditions,
            opp_item=opp_def_obj.get("item"),
        )
        if immune_reason:
            candidates.append(
                {
                    "type": "move",
                    "action": f"move {idx + 1}",
                    "name": move_name,
                    "score": -999.0,
                    "damage_range": "无效",
                    "desc": immune_reason,
                    "ko_chance": "无效",
                    "faster": None,
                    "tag": "变化技无效",
                    "_is_status": True,
                }
            )
            continue

        status_faster, _ = _resolve_turn_order(
            our_eff_spe,
            1 if clean_id(my_active.get("ability")) == "prankster" else 0,
            opp_eff_spe,
            opp_threat_prio,
            is_trick_room=is_trick_room,
        )
        will_die_before_status = in_lethal_danger and not status_faster and not has_sash_or_sturdy

        score = 25.0
        tag = "战术技能"
        desc = f"使用战术技能 {move_name}"

        if mid == "chillyreception":
            score = 80.0
            curr_weather = field.get("weather")
            if curr_weather == "Rain":
                score += 55.0
                tag = "冷笑话·破雨天慢中转"
                desc = "冷笑话强制下雪顶掉雨天，废除轻快翻倍速度并保核登场"
            elif curr_weather == "Sun":
                score += 50.0
                tag = "冷笑话·破晴天慢中转"
                desc = "冷笑话强制下雪顶掉晴天并保核登场"
            else:
                score += 25.0
                tag = "冷笑话·雪天慢中转"
            if "slowking" in clean_species_key(my_active["name"]):
                score += 20.0
            if has_healthy_carry:
                score += 25.0
            if in_lethal_danger and my_hp < 40 and not is_active_fodder and not has_sash_or_sturdy:
                score -= 70.0
                tag += " [残血暴毙风险]"
        elif mid == "teleport":
            score = 85.0 + (25.0 if has_healthy_carry else 0.0)
            tag = "瞬间移动·绝对后手保核"
            if in_lethal_danger and my_hp < 40 and not is_active_fodder and not has_sash_or_sturdy:
                score -= 70.0
        elif mid == "partingshot":
            score = 72.0 if not will_die_before_status else 12.0
            tag = "抛下狠话·弱化中转"
        elif mid == "shedtail":
            if my_hp > 50 and not will_die_before_status:
                score = 95.0
                tag = "断尾·留替身保核"
            else:
                score = -999.0
                tag = "断尾血量不足"
        elif mid == "painsplit":
            if will_die_before_status:
                score = 8.0
                tag = "残危禁分担"
            elif my_hp <= 42 and opp_hp >= 65:
                score = 78.0
                tag = "分担痛楚续航"
                desc = f"我方残血 ({my_hp:.0f}%) 对对手高血量 ({opp_hp:.0f}%)，分担痛楚收益极高"
            else:
                score = 8.0
                tag = "分担收益低"
        elif mid in ("roost", "recover", "slackoff", "softboiled", "wish", "synthesis", "moonlight", "morningsun", "shoreup", "floralhealing"):
            heal_pct = get_effective_heal_percent(mid, field)
            if my_hp >= 82 or will_die_before_status:
                score = 10.0
                tag = "无需回复"
            elif heal_pct <= 25.0:
                # Rain/Sand/Snow cuts Synthesis/Morning Sun/Moonlight to 25% — terrible unless opp deals <20%
                score = 22.0 if (my_hp < 45 and max_threat_pct < 20.0 and not has_faster_ko) else 8.0
                tag = "逆天气仅回25%血"
                desc = f"当前天气下 {move_name} 仅回复 25% 血量，续航收益极低"
            elif heal_pct >= 66.0:
                if my_hp < 65 and not has_faster_ko:
                    score = 98.0 if (status_faster or max_threat_pct < my_hp) else 32.0
                    tag = "顺天气高额回复(67%)"
                    desc = f"顺天气下 {move_name} 可回复 2/3 血量，续航压制力极强"
                else:
                    score = 26.0
                    tag = "稳健回复"
            elif my_hp < 55 and not has_faster_ko:
                score = 88.0 if (status_faster or max_threat_pct < my_hp) else 25.0
                tag = "续航回复"
            else:
                score = 22.0
                tag = "稳健回复"
        elif mid == "auroraveil":
            if will_die_before_status:
                score = 12.0
                tag = "残危禁开墙"
            elif has_faster_ko and opp_hp <= 30:
                score = 55.0
                tag = "收割优先于极光幕"
            else:
                score = 108.0
                tag = "雪天开极光幕·双防减半"
                desc = "雪天下立刻展开极光幕，全队物理/特殊承伤减半"
        elif mid in ("reflect", "lightscreen"):
            if will_die_before_status:
                score = 12.0
                tag = "残危禁开墙"
            elif (mid == "reflect" and opp_role == "physical") or (mid == "lightscreen" and opp_role == "special"):
                score = 88.0
                tag = "针对开墙减伤"
            else:
                score = 62.0
                tag = "开墙保队"
        elif mid in ("swordsdance", "nastyplot", "calmmind", "dragondance", "quiverdance", "bulkup", "growth"):
            atk_boost = int(my_boosts.get("atk") or 0)
            spa_boost = int(my_boosts.get("spa") or 0)
            already_boosted = max(atk_boost, spa_boost) >= 4
            is_sun_growth = mid == "growth" and "sun" in cur_weather_l
            if will_die_before_status or already_boosted:
                score = 8.0
                tag = "残危禁强化"
            elif has_faster_ko or has_any_ohko:
                score = 35.0
                tag = "优先收割不贪强化"
            elif my_hp >= 65 and max_threat_pct < 48.0:
                score = 102.0 if is_sun_growth else 88.0
                tag = "晴天生长·双攻+2" if is_sun_growth else "安全强化爆发"
                desc = (
                    "晴天下生长直接提升 2 级物攻与特攻，强力推队机会"
                    if is_sun_growth
                    else f"我方健康 ({my_hp:.0f}%) 且能稳扛对手 ({max_threat_pct:.0f}%)，适合强化推队"
                )
            elif my_hp >= 55 and max_threat_pct < 60.0 and has_sash_or_sturdy:
                score = 92.0 if is_sun_growth else 82.0
                tag = "气带强化爆发"
            else:
                score = 28.0 if is_sun_growth else 22.0
                tag = "冒险强化"
        elif mid in ("spore", "sleeppowder", "yawn", "hypnosis"):
            sleep_acc = get_effective_move_accuracy(move_name, field, attacker_ability=str(my_active.get("ability") or ""))
            if will_die_before_status or has_any_ohko or has_faster_ko:
                score = 12.0
                tag = "优先进攻不催眠"
            elif opp_hp >= 40 and best_attack_max_pct < 75:
                score = round(92.0 * sleep_acc, 1)
                tag = "催眠控场"
                desc = f"对手无场地/草系免疫，{move_name} 可强控节奏"
            else:
                score = 26.0
                tag = "催眠收益一般"
        elif mid in ("stealthrock", "spikes", "toxicspikes", "stickyweb"):
            if will_die_before_status:
                score = 10.0
                tag = "残危禁撒钉"
            elif has_faster_ko:
                score = 40.0
                tag = "优先斩杀再撒钉"
            else:
                score = 72.0 if mid == "stealthrock" else 58.0
                tag = "布置钉子"
        elif mid in ("protect", "detect", "spikyshield", "kingsshield", "banefulbunker"):
            score = 52.0 if (my_hp < 55 and opp_status in ("brn", "tox", "psn")) else 18.0
            tag = "守住试探"
        elif mid == "willowisp":
            if will_die_before_status:
                score = 10.0
                tag = "残危禁鬼火"
                desc = "我方后手面临致命威胁，绝不原地白点鬼火"
            elif has_any_ohko or has_faster_ko:
                score = 12.0
                tag = "有斩杀不点鬼火"
                desc = "已有直接斩杀招式，优先进攻带走对手"
            elif opp_hp <= 45 and best_attack_max_pct >= 35:
                score = 18.0
                tag = "残血优先收割"
                desc = f"对手仅剩 {opp_hp:.0f}% 血量，直接进攻优于鬼火"
            elif opp_role == "special":
                score = 18.0
                tag = "特攻手鬼火收益低"
                desc = f"对手 {opp_def_form} 为特攻手，鬼火无法削弱其输出，优先直接进攻"
            elif opp_role == "physical":
                if best_attack_max_pct >= 72.0:
                    score = 42.0
                    tag = "输出优于鬼火"
                    desc = f"我方进攻可打 {best_attack_max_pct:.0f}% 重创，优先直接打击"
                elif max_threat_pct < my_hp and opp_hp >= 55:
                    score = 76.0
                    tag = "灼伤废物攻"
                    desc = f"鬼火灼伤高危物攻手 {opp_def_form}，使其物攻永久减半"
                else:
                    score = 38.0
                    tag = "谨慎鬼火"
            else:
                score = 32.0 if best_attack_max_pct < 45 else 20.0
                tag = "状态干扰"
        elif mid == "thunderwave":
            if will_die_before_status or has_any_ohko or has_faster_ko:
                score = 12.0
                tag = "优先进攻不麻痹"
            elif opp_faster and opp_hp >= 50 and best_attack_max_pct < 65:
                score = 70.0
                tag = "麻痹控速"
                desc = f"麻痹高速对手 {opp_def_form}，夺回全局速度线"
            else:
                score = 22.0
                tag = "电磁波收益低"
        elif mid == "toxic":
            if will_die_before_status or has_any_ohko or has_faster_ko:
                score = 12.0
                tag = "优先进攻不剧毒"
            elif opp_hp >= 65 and best_attack_max_pct < 45:
                score = 68.0
                tag = "剧毒破盾"
            else:
                score = 20.0
                tag = "剧毒收益低"
        elif mid in ("taunt", "encore", "substitute", "leechseed"):
            if will_die_before_status or has_any_ohko or has_faster_ko:
                score = 12.0
                tag = "优先进攻"
            else:
                score = 42.0 if best_attack_max_pct < 45 else 24.0
                tag = "战术干扰"
        else:
            score = 25.0 if not will_die_before_status else 10.0
            tag = "战术技能"

        candidates.append(
            {
                "type": "move",
                "action": f"move {idx + 1}",
                "name": move_name,
                "score": round(score, 1),
                "damage_range": "战术效果",
                "desc": desc,
                "ko_chance": None,
                "faster": status_faster,
                "tag": tag,
                "_is_status": True,
                "_ml_meta": {
                    "kind": "move",
                    "move_name": move_name,
                    "min_pct": 0.0,
                    "max_pct": 0.0,
                    "is_immune": False,
                    "faster": bool(status_faster),
                    "priority": 1 if clean_id(my_active.get("ability")) == "prankster" else 0,
                    "is_status": True,
                },
            }
        )

    # 6. Evaluate bench switches (multi-move wall check + counter-pressure + tempo/fatigue discipline)
    last_action_type = str(bot_state.get("last_action_type") or "")
    recent_switches = int(bot_state.get("recent_switches") or 0)
    opp_is_confirmed_locked = bool(bot_state.get("opp_confirmed_choice_locked"))
    eval_opp_moves = [opp_threat_move] if opp_is_confirmed_locked else list(likely_moves[:4] or [opp_threat_move])

    for idx, bench_poke in enumerate(my_bench):
        if float(bench_poke.get("hp_percent", 0)) <= 0:
            continue
        bench_val = brain.evaluate_pokemon_strategic_value(bench_poke, opp_bench, opp_side_conditions)
        slot = int(bench_poke.get("slot") or (idx + 1))

        if in_lethal_danger and is_active_fodder and bench_val >= 0.65:
            candidates.append(
                {
                    "type": "switch",
                    "action": f"switch {slot}",
                    "name": f"换入 {bench_poke['name']}",
                    "score": -150.0,
                    "damage_range": "严禁送核心替死",
                    "desc": f"场上 {my_active['name']} 已是弃子，严禁换入核心 {bench_poke['name']} 替死",
                    "ko_chance": None,
                    "faster": None,
                    "tag": "拒绝大核替死",
                }
            )
            continue

        # Only tactical sack when genuinely facing guaranteed OHKO on a top win-con core, with no switch fatigue
        if (
            in_lethal_danger
            and max_threat_pct >= my_hp
            and active_val >= 0.72
            and bench_val <= 0.35
            and not has_faster_ko
            and last_action_type != "switch"
            and recent_switches == 0
        ):
            sack_score = 66.0 + (active_val - bench_val) * 15.0
            candidates.append(
                {
                    "type": "switch",
                    "action": f"switch {slot}",
                    "name": f"换入 {bench_poke['name']}",
                    "score": round(sack_score, 1),
                    "damage_range": "承受致命伤害 (战术献祭)",
                    "desc": f"弃子献祭 {bench_poke['name']} 接下致命一击，保全大核 {my_active['name']}",
                    "ko_chance": None,
                    "faster": None,
                    "tag": "战术垫刀保核",
                }
            )
            continue

        hazard_dmg = float(
            hazard_mgr.calculate_total_hazard_damage(
                bench_poke["name"], my_side_conditions, item=bench_poke.get("item")
            )
        )
        triggers_web = bool(
            hazard_mgr.check_sticky_web_slowdown(
                bench_poke["name"], my_side_conditions, item=bench_poke.get("item")
            )
        )
        remaining_hp = float(bench_poke.get("hp_percent", 100)) - hazard_dmg
        if remaining_hp <= 0:
            candidates.append(
                {
                    "type": "switch",
                    "action": f"switch {slot}",
                    "name": f"换入 {bench_poke['name']}",
                    "score": -999.0,
                    "damage_range": f"钉损 {hazard_dmg:.1f}% 猝死",
                    "desc": f"进场承受钉子伤害 {hazard_dmg:.1f}% 直接阵亡",
                    "ko_chance": None,
                    "faster": None,
                    "tag": "踩钉猝死",
                }
            )
            continue

        # CRITICAL FIX: Evaluate bench defense against ALL of opponent's likely/revealed moves,
        # not just 1 move! Prevents switching Landorus-T into Swampert-Mega's Waterfall/Ice Punch!
        worst_takes_pct = 0.0
        worst_opp_move = opp_threat_move
        worst_is_immune = True
        for form_name in possible_opp_forms:
            f_mega = get_mega_info(form_name)
            f_ability = (
                f_mega["ability"]
                if f_mega
                else ("Scrappy" if mega_mgr.is_scrappy_active(form_name) else effective_opp_ability)
            )
            f_item = "Mega Stone" if f_mega else opp_profile.get("likely_item")
            for omove in eval_opp_moves:
                if clean_id(omove) in FIRST_TURN_ONLY_MOVES and opp_turns_on_field >= 1:
                    continue
                s_calc = calc.calculate(
                    attacker={
                        "name": form_name,
                        "item": f_item,
                        "ability": f_ability,
                        "boosts": opp_boosts,
                        "status": opp_status,
                    },
                    defender=bench_poke,
                    move=omove,
                    field=field,
                )
                if s_calc and s_calc.get("success") and s_calc.get("category") != "Status":
                    t_pct = float(s_calc.get("max_percent") or 0.0)
                    if t_pct > worst_takes_pct:
                        worst_takes_pct = t_pct
                        worst_opp_move = omove
                    if not (s_calc.get("is_immune") or t_pct == 0):
                        worst_is_immune = False

        # Also evaluate whether bench_poke can actually threaten the opponent back!
        bench_best_out = 0.0
        bench_best_move = ""
        for bm in list(bench_poke.get("moves") or [])[:4]:
            b_calc = calc.calculate(
                attacker=bench_poke,
                defender=opp_def_obj,
                move=bm,
                field=field,
            )
            b_calc = _scale_supreme_overlord(b_calc, bench_poke, fainted_allies)
            if b_calc and b_calc.get("success") and b_calc.get("category") != "Status":
                bx = float(b_calc.get("max_percent") or 0.0)
                if bx > bench_best_out:
                    bench_best_out = bx
                    bench_best_move = bm

        takes_pct = worst_takes_pct
        is_switch_immune = worst_is_immune

        if not is_switch_immune and takes_pct >= remaining_hp:
            switch_score = -120.0
            tag = "进场被击杀"
            desc = f"进场吃钉 {hazard_dmg:.1f}% 剩 {remaining_hp:.1f}%，会被对手 {worst_opp_move} ({takes_pct:.1f}%) 击杀"
        elif is_switch_immune:
            # Immune to EVERY likely move (e.g. truly Choice-locked or hard wall)
            switch_score = (84.0 if in_lethal_danger else 50.0) - hazard_dmg * 0.5
            tag = "完封联防"
            desc = f"换入 {bench_poke['name']} 完封对手 {opp_def_form}（全招式免疫，反打约 {bench_best_out:.0f}%）"
        elif in_lethal_danger:
            if takes_pct < 22.0:
                switch_score = 72.0 + (22.0 - takes_pct) * 1.1 - hazard_dmg * 0.5
                tag = "稳健联防"
            elif takes_pct < 40.0:
                switch_score = 40.0 + (40.0 - takes_pct) * 0.9 - hazard_dmg * 0.5
                tag = "勉强联防"
            else:
                switch_score = max(2.0, 22.0 - (takes_pct - 40.0) * 1.4 - hazard_dmg)
                tag = "白送换人"
            desc = f"换入 {bench_poke['name']} 联防 {worst_opp_move}（承伤 {takes_pct:.1f}% + 钉损 {hazard_dmg:.1f}%，反打 {bench_best_out:.0f}%）"
        else:
            if takes_pct < 20.0:
                switch_score = 32.0 + (20.0 - takes_pct) * 0.8 - hazard_dmg * 0.5
                tag = "安全联防"
            else:
                switch_score = max(4.0, 18.0 - takes_pct * 0.5 - hazard_dmg)
                tag = "常规轮换"
            desc = f"换入 {bench_poke['name']}（最坏承伤 {takes_pct:.1f}% / {worst_opp_move}，反打 {bench_best_out:.0f}%）"

        # Counter-pressure adjustment: reward switches that actually beat the opponent, penalize passive switches
        if switch_score > -100.0:
            if bench_best_out >= opp_hp and takes_pct < remaining_hp * 0.6:
                switch_score += 20.0
            elif bench_best_out >= 50.0 and takes_pct < remaining_hp * 0.5:
                switch_score += 10.0
            elif bench_best_out < 25.0 and not is_switch_immune:
                switch_score -= 18.0

        # Weather team archetype synergy for switches:
        # 1) Never recklessly bring in Swampert-Mega / Barraskewda when Rain is DOWN and Pelipper is alive!
        # 2) Prioritize bringing in Pelipper/Torkoal to reset Rain/Sun before sending sweepers!
        if w_arch and not weather_syn["weather_active"] and weather_syn["setter_alive"] and switch_score > -100.0:
            if is_weather_setter(bench_poke["name"], w_arch) and takes_pct < remaining_hp * 0.65:
                setter_bonus = 36.0 if (active_is_sweeper or in_lethal_danger) else 22.0
                switch_score += setter_bonus
                tag = f"开启{w_arch}天气节奏"
                desc = f"换入 {bench_poke['name']} 开启 {w_arch} 天气，为后排核心创造爆发环境（承伤 {takes_pct:.1f}%）"
            elif is_weather_sweeper(bench_poke["name"], w_arch) and not is_switch_immune:
                switch_score -= 30.0
                if tag not in ("进场被击杀", "踩钉猝死"):
                    tag = f"无{w_arch}慎出大核"

        # Tempo discipline: do NOT give opponent a free turn when we are winning / trading well!
        if not in_lethal_danger and switch_score > -100.0:
            if has_any_ohko or has_faster_ko:
                switch_score -= 65.0
                tag = "有斩杀不换人"
            elif best_attack_max_pct >= 45.0 and max_threat_pct < my_hp * 0.62:
                switch_score -= 32.0
                if tag in ("安全联防", "完封联防", "常规轮换"):
                    tag = "对攻优先·慎换"

        if triggers_web:
            b_spe = int(bench_poke.get("speed") or 200)
            post_web = int(b_spe * (2 / 3))
            if b_spe > opp_eff_spe and post_web < opp_eff_spe:
                switch_score -= 35.0
                tag = "踩网失速"
            else:
                switch_score -= 10.0

        # Switch fatigue / anti-ping-pong penalties
        if last_action_type == "switch":
            if in_lethal_danger and (is_switch_immune or takes_pct < 18.0):
                switch_score -= 25.0
            else:
                switch_score -= 75.0
                if switch_score > -100.0:
                    tag = "禁止连续换人"
        if recent_switches >= 2 and switch_score > -100.0:
            switch_score -= 25.0 * (recent_switches - 1)
        if my_alive_count <= 2 and not is_switch_immune and takes_pct > 15.0:
            switch_score -= 85.0

        candidates.append(
            {
                "type": "switch",
                "action": f"switch {slot}",
                "name": f"换入 {bench_poke['name']}",
                "score": round(switch_score, 1),
                "damage_range": f"最坏承伤 {takes_pct:.1f}% / 反打 {bench_best_out:.0f}%",
                "desc": desc,
                "ko_chance": None,
                "faster": None,
                "tag": tag,
                "_ml_meta": {
                    "kind": "switch",
                    "bench_name": bench_poke["name"],
                    "bench_hp": float(bench_poke.get("hp_percent", 100)),
                    "hazard_dmg": hazard_dmg,
                    "worst_in_pct": takes_pct,
                    "best_out_pct": bench_best_out,
                    "is_immune_wall": is_switch_immune,
                    "bench_faster": int(bench_poke.get("speed") or 200) >= opp_eff_spe,
                },
            }
        )

    # 7. Expectimax blend ONLY for non-guaranteed-KO damaging moves (clamped so it never suppresses attacks below switches)
    action_probs = (
        learning_model.predict_opponent_actions(my_active["name"], opp_def_form, opp_bench)
        if opp_bench
        else {"stay": 1.0}
    )
    for cand in candidates:
        if cand["type"] == "switch" or cand.get("score", 0) <= -500.0:
            cand["prediction_note"] = "战术轮换" if cand["type"] == "switch" else cand.get("desc", "")
            continue
        if cand.get("_is_status"):
            cand["prediction_note"] = "变化技评估"
            continue
        if cand.get("_is_priority_ko") or cand.get("_is_guaranteed_ko"):
            cand["prediction_note"] = "高确定性斩杀优先锁定"
            continue
        exp_score, note = learning_model.evaluate_action_expectimax(
            cand, my_calc_obj, opp_active, opp_bench, action_probs, field=field
        )
        base_s = float(cand["score"])
        delta = max(-12.0, min(25.0, (float(exp_score) - base_s) * 0.30))
        cand["score"] = round(base_s + delta, 1)
        cand["prediction_note"] = note

    opp_team_all = [opp_active] + opp_bench
    board_win_rate = float(learning_model.calculate_board_value(my_team_all, opp_team_all))
    win_rate = board_win_rate
    neural_used = False
    neural_win_rate: Optional[float] = None

    # 8. Hybrid PyTorch Policy & Value Network Fusion (when trained checkpoint exists & enabled)
    if bot_state.get("use_neural_policy", True) and candidates:
        try:
            from .dex_db import get_fast_dex
            from .ml.features import (
                encode_move_action_features,
                encode_state_features,
                encode_switch_action_features,
            )
            from .ml.inference import get_neural_advisor

            advisor = get_neural_advisor()
            if advisor.is_available:
                dex = get_fast_dex()
                state_vec = encode_state_features(
                    my_active=my_active,
                    opp_active=opp_active,
                    my_team_all=my_team_all,
                    opp_team_all=opp_team_all,
                    my_boosts=my_boosts,
                    opp_boosts=opp_boosts,
                    my_status=my_status,
                    opp_status=opp_status,
                    field=field,
                    my_side_conditions=my_side_conditions,
                    opp_side_conditions=opp_side_conditions,
                    turn_number=int(bot_state.get("turn_number") or 1),
                    fainted_allies=fainted_allies,
                    recent_switches=recent_switches,
                    in_lethal_danger=in_lethal_danger,
                    dex=dex,
                )
                act_vecs = []
                act_ents = []
                legal_mask = []
                my_is_setter_w = active_is_setter and weather_syn["weather_active"]
                for cand in candidates:
                    meta = cand.get("_ml_meta") or {}
                    is_legal = float(cand.get("score", -999.0)) > -500.0
                    legal_mask.append(is_legal)
                    if meta.get("kind") == "switch" or cand["type"] == "switch":
                        bname = str(meta.get("bench_name") or cand["name"].replace("换入 ", ""))
                        act_vecs.append(
                            encode_switch_action_features(
                                bench_name=bname,
                                bench_hp=float(meta.get("bench_hp", 100.0)),
                                hazard_dmg=float(meta.get("hazard_dmg", 0.0)),
                                worst_in_pct=float(meta.get("worst_in_pct", 35.0)),
                                best_out_pct=float(meta.get("best_out_pct", 30.0)),
                                opp_hp=opp_hp,
                                is_immune_wall=bool(meta.get("is_immune_wall", False)),
                                bench_faster=bool(meta.get("bench_faster", False)),
                                in_lethal_danger=in_lethal_danger,
                                my_hp=my_hp,
                                recent_switches=recent_switches,
                                archetype=w_arch,
                                weather_active=weather_syn["weather_active"],
                            )
                        )
                        act_ents.append(("switch", clean_id(bname)))
                    else:
                        mv_name = str(meta.get("move_name") or cand["name"])
                        _, _, eff_m, stab_m = dex.estimate_damage_pct(
                            my_active["name"], opp_def_form, mv_name,
                            attacker_ability=str(my_active.get("ability") or ""),
                            defender_ability=str(effective_opp_ability or ""),
                            field=field,
                        )
                        act_vecs.append(
                            encode_move_action_features(
                                move_name=mv_name,
                                min_pct=float(meta.get("min_pct", 0.0)),
                                max_pct=float(meta.get("max_pct", 0.0)),
                                opp_hp=opp_hp,
                                is_immune=not is_legal,
                                faster=bool(meta.get("faster", False)),
                                priority=int(meta.get("priority", 0)),
                                is_status=bool(meta.get("is_status", cand.get("_is_status", False))),
                                is_stab=stab_m,
                                eff_mult=eff_m,
                                opp_name=opp_def_form,
                                opp_status=opp_status,
                                in_lethal_danger=in_lethal_danger,
                                my_hp=my_hp,
                                my_is_setter_in_weather=my_is_setter_w,
                                fainted_allies=fainted_allies,
                            )
                        )
                        act_ents.append(("move", clean_id(mv_name)))

                pred = advisor.predict(
                    state_vec=state_vec,
                    my_species_id=clean_id(my_active["name"]),
                    opp_species_id=clean_id(opp_def_form),
                    action_vecs=act_vecs,
                    action_entities=act_ents,
                    legal_mask=legal_mask,
                )
                if pred:
                    neural_used = True
                    probs = pred["probs"]
                    n_legal = max(1, sum(1 for ok in legal_mask if ok))
                    uniform = 1.0 / n_legal
                    nn_weight = float(bot_state.get("neural_policy_weight", 48.0) or 48.0)
                    for cand, prob, is_ok in zip(candidates, probs, legal_mask):
                        cand["neural_prob"] = round(float(prob) * 100.0, 1)
                        if not is_ok:
                            continue
                        # Never let NN override a guaranteed safe OHKO, or rescue a 50%-accuracy Sun Thunder/Hurricane!
                        if cand.get("_is_guaranteed_ko") or cand.get("_is_priority_ko"):
                            bonus = max(0.0, min(18.0, (float(prob) - uniform) * nn_weight * 0.5))
                        elif float(cand.get("_move_acc", 1.0)) <= 0.55:
                            bonus = max(-18.0, min(8.0, (float(prob) - uniform) * nn_weight * 0.35))
                        else:
                            bonus = max(-18.0, min(36.0, (float(prob) - uniform) * nn_weight))
                        cand["score"] = round(float(cand["score"]) + bonus, 1)
                        prev_note = str(cand.get("prediction_note") or "")
                        nn_tag = f"NN偏好 {prob * 100:.0f}%"
                        cand["prediction_note"] = f"{prev_note} · {nn_tag}".strip(" ·")

                    neural_win_rate = round(float(pred["win_prob"]) * 100.0, 1)
                    win_rate = round(max(3.0, min(97.0, 0.55 * neural_win_rate + 0.45 * board_win_rate)), 1)
        except Exception:
            pass

    candidates.sort(key=lambda x: x["score"], reverse=True)
    best = candidates[0] if candidates else None

    # Build concise tactical reasoning for commentary & WebUI
    mega_speed_note = ""
    if opp_mega_info or ("-mega" in clean_species_key(opp_speed_form)):
        ab_cn = format_ability_cn(str(opp_speed_ability or ""))
        if ab_cn:
            mega_speed_note = f"（已识别对手 {opp_speed_form} 特性 {ab_cn}，实际速度线 {opp_eff_spe}）"

    reasoning = ""
    emotion = "calm"
    if best:
        btag = str(best.get("tag") or "")
        if best["type"] == "move":
            if "先制" in btag and ("收割" in btag or "斩杀" in btag or "反打" in btag):
                emotion = "confident"
                reasoning = f"{my_active['name']} 使用先制招式 {best['name']}（{btag}，预计 {best['damage_range']}）抢在对手前出手！{mega_speed_note}"
            elif "收割" in btag or "斩杀" in btag:
                emotion = "confident"
                reasoning = f"{my_active['name']} 选择 {best['name']}（{btag}，预计 {best['damage_range']}）直接压进斩杀线。{mega_speed_note}"
            elif "灼伤" in btag:
                emotion = "smug"
                reasoning = f"对手 {opp_def_form} 是高危物攻手且我方能稳扛，用 {best['name']} 灼伤废掉物攻。{mega_speed_note}"
            elif "强化" in btag:
                emotion = "confident"
                reasoning = f"当前安全对位，{my_active['name']} 使用 {best['name']} 强化准备推队。{mega_speed_note}"
            else:
                emotion = "focused"
                reasoning = f"{best.get('desc') or best['name']}{mega_speed_note}"
        else:
            emotion = "serious"
            reasoning = f"{best.get('desc') or best['name']}{mega_speed_note}"

    # Strip internal helper keys
    clean_cands = [
        {k: v for k, v in c.items() if not k.startswith("_")}
        for c in candidates
    ]

    return {
        "best_action": best["action"] if best else "move 1",
        "reasoning": reasoning,
        "win_rate": win_rate,
        "neural_used": neural_used,
        "neural_win_rate": neural_win_rate,
        "live2d": {"emotion": emotion, "draft_speech": reasoning},
        "top_candidates": clean_cands[:3],
        "all_candidates": clean_cands,
        "predicted_opponent": {
            "name": opp_speed_form,
            "likely_item": opp_profile.get("likely_item"),
            "likely_ability": effective_opp_ability,
            "likely_ability_cn": format_ability_cn(str(effective_opp_ability or "")),
            "likely_moves": likely_moves,
            "role": opp_role,
        },
        "speed_detail": {
            "our_speed": our_eff_spe,
            "opp_speed": opp_eff_spe,
            "opp_form": opp_speed_form,
            "opp_ability": effective_opp_ability or "",
            "opp_ability_cn": format_ability_cn(str(effective_opp_ability or "")),
            "our_faster": our_eff_spe >= opp_eff_spe if not is_trick_room else our_eff_spe <= opp_eff_spe,
            "trick_room": is_trick_room,
        },
    }

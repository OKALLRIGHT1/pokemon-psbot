"""Standalone Pokemon AI Engine package (Hybrid Exact-Calc + PyTorch Policy/Value Net)."""

from .dex_db import (
    FastDexDB,
    get_fast_dex,
    export_dex_cache_from_showdown,
)
from .tactics import (
    evaluate_turn_enhanced,
    detect_team_weather_synergy,
    is_weather_setter,
    is_weather_sweeper,
    normalize_calc_side,
    register_canonical_dex_names,
    parse_packed_team_sets,
    resolve_mega_form,
    get_mega_ability,
    format_ability_cn,
    compute_effective_speed,
    clean_species_key,
    clean_id,
)

__all__ = [
    "FastDexDB",
    "get_fast_dex",
    "export_dex_cache_from_showdown",
    "evaluate_turn_enhanced",
    "detect_team_weather_synergy",
    "is_weather_setter",
    "is_weather_sweeper",
    "normalize_calc_side",
    "register_canonical_dex_names",
    "parse_packed_team_sets",
    "resolve_mega_form",
    "get_mega_ability",
    "format_ability_cn",
    "compute_effective_speed",
    "clean_species_key",
    "clean_id",
]

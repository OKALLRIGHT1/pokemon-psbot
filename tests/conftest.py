from dataclasses import dataclass
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Alias top-level `pokemon_battle` as `plugins.pokemon_battle` for compatibility
import pokemon_battle  # noqa: E402

plugins_pkg = types.ModuleType("plugins")
plugins_pkg.__path__ = [str(ROOT)]
plugins_pkg.pokemon_battle = pokemon_battle
sys.modules.setdefault("plugins", plugins_pkg)
sys.modules.setdefault("plugins.pokemon_battle", pokemon_battle)

# Standalone host stub when running outside Ren-bot
if "modules.plugin_model_gateway" not in sys.modules:
    @dataclass
    class PluginModelCallResult:
        ok: bool
        text: str = ""
        model_id: str = ""
        error_code: str = ""
        error_message: str = ""

    modules_pkg = sys.modules.setdefault("modules", types.ModuleType("modules"))
    gw_mod = types.ModuleType("modules.plugin_model_gateway")
    gw_mod.PluginModelCallResult = PluginModelCallResult
    modules_pkg.plugin_model_gateway = gw_mod
    sys.modules["modules.plugin_model_gateway"] = gw_mod

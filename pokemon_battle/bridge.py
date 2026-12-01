"""Unified Pokemon Showdown battle bridge for Live2D-Suzu.

Supports two modes under one roof without modifying the external Pokemon project:
  - ``local``: manages local Showdown server (8000) + web client (8080) silently
    (CREATE_NO_WINDOW on Windows) and connects an AI opponent bot.
  - ``ladder``: connects to official Showdown (wss://sim3.psim.us) in either
    ``copilot`` (pure advisor) or ``auto`` (human-paced delay with instant manual
    takeover) mode.

Hard safety invariant:
  ``_send_raw`` strictly rejects any Showdown room chat message. All commentary
  and tactical analysis happen exclusively on the Live2D desktop & local WebUI.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import random
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set

try:
    from core.logger import get_logger
except ImportError:
    import logging as _logging

    def get_logger(name: str = "pokemon_battle"):
        return _logging.getLogger(name)
from .tactics import (
    clean_species_key,
    detect_team_weather_synergy,
    evaluate_turn_enhanced,
    format_ability_cn,
    get_mega_ability,
    is_weather_setter,
    is_weather_sweeper,
    normalize_calc_side,
    parse_packed_team_sets,
    register_canonical_dex_names,
    resolve_mega_form,
)

logger = get_logger()

OFFICIAL_WS_URL = "wss://sim3.psim.us/showdown/websocket"
OFFICIAL_LOGIN_URL = "https://play.pokemonshowdown.com/api/login"
OFFICIAL_ACTION_URL = "https://play.pokemonshowdown.com/~~showdown/action.php"

ALLOWED_ROOM_COMMANDS = ("/team ", "/choose ", "/leave", "/forfeit", "/timer ")
ALLOWED_GLOBAL_COMMANDS = (
    "|/trn ",
    "|/utm ",
    "|/avatar ",
    "|/accept ",
    "|/search ",
    "|/cancelsearch",
    "|/challenge ",
)

ITEM_NAME_MAP: Dict[str, str] = {
    "choicespecs": "Choice Specs",
    "choiceband": "Choice Band",
    "choicescarf": "Choice Scarf",
    "leftovers": "Leftovers",
    "rockyhelmet": "Rocky Helmet",
    "heavydutyboots": "Heavy-Duty Boots",
    "scizorite": "Scizorite",
    "swampertite": "Swampertite",
    "lopunnite": "Lopunnite",
    "charizarditey": "Charizardite Y",
    "boosterenergy": "Booster Energy",
    "damprock": "Damp Rock",
    "heatrock": "Heat Rock",
    "assaultvest": "Assault Vest",
    "focussash": "Focus Sash",
    "wellspringmask": "Wellspring Mask",
    "blackglasses": "Black Glasses",
    "miracleseed": "Miracle Seed",
    "lifeorb": "Life Orb",
    "eviolite": "Eviolite",
    "airballoon": "Air Balloon",
}

DEFAULT_FALLBACK_TEAM = {
    "name": "经典天梯平衡队 (NatDex Balance)",
    "packed": (
        "Scizor-Mega||Scizorite|Technician|BulletPunch,KnockOff,SwordsDance,Roost|Adamant|248,252,,,,8|||||]"
        "Gholdengo||ChoiceSpecs|GoodasGold|ShadowBall,MakeItRain,FocusBlast,Trick|Timid|4,,,252,,252|||||]"
        "Iron Valiant||BoosterEnergy|QuarkDrive|Moonblast,CloseCombat,KnockOff,Thunderbolt|Timid|,4,,252,,252|||||]"
        "Zapdos||HeavyDutyBoots|Static|Thunderbolt,Hurricane,VoltSwitch,Roost|Bold|252,,248,,,8|||||]"
        "Ting-Lu||Leftovers|VesselofRuin|Earthquake,StealthRock,Spikes,Whirlwind|Careful|252,,4,,252,|||||]"
        "Alomomola||RockyHelmet|Regenerator|Scald,Wish,Protect,FlipTurn|Bold|252,,252,,,4|||||"
    ),
}


def is_allowed_showdown_wire_message(message: str) -> bool:
    """Enforce 100% zero room chat: only auth/team/battle protocol commands pass."""
    raw = str(message or "").strip()
    if not raw or "\n" in raw or "\r" in raw:
        return False
    if raw.startswith("|"):
        return any(raw.startswith(prefix) for prefix in ALLOWED_GLOBAL_COMMANDS)
    if "|" not in raw:
        return False
    room, body = raw.split("|", 1)
    if not room.strip():
        return False
    return any(body.startswith(prefix) for prefix in ALLOWED_ROOM_COMMANDS)


def normalize_item_name(raw_item: str) -> str:
    if not raw_item:
        return ""
    clean = str(raw_item).lower().replace("-", "").replace(" ", "")
    return ITEM_NAME_MAP.get(clean, str(raw_item).title())


def _is_port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _subprocess_creationflags() -> int:
    if sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0


def _get_official_assertion(username: str, password: str, challstr: str) -> str:
    if password:
        data = urllib.parse.urlencode(
            {
                "act": "login",
                "name": username,
                "pass": password,
                "challstr": challstr,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            OFFICIAL_LOGIN_URL, data=data, headers={"User-Agent": "Mozilla/5.0"}
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            if raw.startswith("]"):
                raw = raw[1:]
            res = json.loads(raw)
            if not res.get("actionsuccess"):
                raise RuntimeError(f"官服登录失败: {res}")
            return str(res.get("assertion") or "")
    data = urllib.parse.urlencode(
        {"act": "getassertion", "userid": username, "challstr": challstr}
    ).encode("utf-8")
    req = urllib.request.Request(
        OFFICIAL_ACTION_URL, data=data, headers={"User-Agent": "Mozilla/5.0"}
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        assertion = resp.read().decode("utf-8").strip()
        if assertion.startswith(";;"):
            raise RuntimeError(
                f"获取官服免密凭证失败（该用户名可能已被注册，请换未注册名或填写密码）: {assertion}"
            )
        return assertion


def _parse_packed_team_preview(packed: str) -> List[str]:
    names: List[str] = []
    for chunk in str(packed or "").split("]"):
        chunk = chunk.strip()
        if not chunk:
            continue
        fields = chunk.split("|")
        name = (fields[1] if len(fields) > 1 and fields[1] else fields[0]).strip()
        if name:
            names.append(name)
    return names


class PokemonEngineLoader:
    """Dynamically loads the external Pokemon AI modules without duplicating files."""

    def __init__(self, project_dir: str):
        self.project_dir = str(Path(project_dir).expanduser().resolve())
        self.brain = None
        self.lead_selector = None
        self.memory = None
        self.inference = None
        self.hazard_manager = None
        self.speed_engine = None
        self.mega_manager = None
        self.calc = None
        self._loaded = False

    def ensure_loaded(self) -> None:
        if self._loaded:
            return
        root = Path(self.project_dir)
        src_dir = root / "src"
        if not src_dir.is_dir() or not (src_dir / "battle_brain.py").exists():
            raise FileNotFoundError(
                f"未找到宝可梦引擎目录：{self.project_dir}（缺少 src/battle_brain.py）"
            )
        if self.project_dir not in sys.path:
            sys.path.insert(0, self.project_dir)

        damage_mod = importlib.import_module("src.damage_calc")
        learning_mod = importlib.import_module("src.learning_model")
        brain_mod = importlib.import_module("src.battle_brain")
        lead_mod = importlib.import_module("src.lead_selector")
        mem_mod = importlib.import_module("src.battle_memory")
        inf_mod = importlib.import_module("src.inference_engine")
        haz_mod = importlib.import_module("src.hazard_manager")
        spd_mod = importlib.import_module("src.speed_tier")
        mega_mod = importlib.import_module("src.mega_manager")

        # Load full official Dex ability/item ID -> Proper Name map so @smogon/calc NEVER ignores lowercase IDs!
        dex_js = root / "pokemon-showdown" / "dist" / "sim" / "dex.js"
        if dex_js.exists():
            try:
                proc = subprocess.run(
                    [
                        "node",
                        "-e",
                        (
                            "const {Dex}=require(process.argv[1]);"
                            "const ab={},it={};"
                            "for(const a of Dex.abilities.all()) if(a&&a.id&&a.name) ab[a.id]=a.name;"
                            "for(const i of Dex.items.all()) if(i&&i.id&&i.name) it[i.id]=i.name;"
                            "process.stdout.write(JSON.stringify({ab,it}));"
                        ),
                        str(dex_js),
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=8,
                    creationflags=_subprocess_creationflags(),
                )
                if proc.returncode == 0 and proc.stdout:
                    dex_maps = json.loads(proc.stdout)
                    register_canonical_dex_names(dex_maps.get("ab") or {}, dex_maps.get("it") or {})
            except Exception as exc:
                logger.debug(f"[pokemon_battle] 加载 Dex 特性/道具映射跳过: {exc}")

        # Deduplicate Node calc_bridge.js & harden subprocess against closed/dead pipes
        if getattr(damage_mod.DamageCalculator, "_suzu_hardened", False) is False:
            def _ensure_calc_alive(calc_self) -> None:
                proc = getattr(calc_self, "process", None)
                if proc is None or proc.poll() is not None:
                    script_path = str(root / "src" / "calc_bridge.js")
                    calc_self.process = subprocess.Popen(
                        ["node", script_path],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        text=True,
                        bufsize=1,
                        encoding="utf-8",
                        creationflags=_subprocess_creationflags(),
                    )

            orig_calc_call = damage_mod.DamageCalculator.calculate
            orig_get_info = damage_mod.DamageCalculator.get_info

            def _safe_calculate(calc_self, *args, **kwargs):
                _ensure_calc_alive(calc_self)
                # Normalize attacker/defender ability & item names (e.g. 'levitate' -> 'Levitate')!
                args_list = list(args)
                if len(args_list) >= 1:
                    args_list[0] = normalize_calc_side(args_list[0])
                if len(args_list) >= 2:
                    args_list[1] = normalize_calc_side(args_list[1])
                if "attacker" in kwargs:
                    kwargs["attacker"] = normalize_calc_side(kwargs["attacker"])
                if "defender" in kwargs:
                    kwargs["defender"] = normalize_calc_side(kwargs["defender"])
                res = orig_calc_call(calc_self, *args_list, **kwargs)
                if res is None or (isinstance(res, dict) and not res.get("success") and calc_self.process.poll() is not None):
                    _ensure_calc_alive(calc_self)
                    res = orig_calc_call(calc_self, *args_list, **kwargs)
                return res

            def _safe_get_info(calc_self, *args, **kwargs):
                _ensure_calc_alive(calc_self)
                return orig_get_info(calc_self, *args, **kwargs)

            damage_mod.DamageCalculator.calculate = _safe_calculate
            damage_mod.DamageCalculator.get_info = _safe_get_info
            damage_mod.DamageCalculator._suzu_hardened = True

        if damage_mod.DamageCalculator._instance is not None:
            proc = getattr(damage_mod.DamageCalculator._instance, "process", None)
            if proc is None or proc.poll() is not None:
                damage_mod.DamageCalculator._instance = None

        singleton_calc = damage_mod.DamageCalculator.get_instance()
        orig_lm_init = learning_mod.PokemonLearningModel.__init__

        def _patched_lm_init(lm_self, stats_path="data/stats/gen9nationaldex-1760.json"):
            lm_self.stats_path = stats_path
            lm_self.db = {}
            lm_self.calc = singleton_calc
            lm_self._load_knowledge()

        if getattr(learning_mod.PokemonLearningModel, "_suzu_patched", False) is False:
            learning_mod.PokemonLearningModel.__init__ = _patched_lm_init
            learning_mod.PokemonLearningModel._suzu_patched = True

        stats_path = str(root / "data" / "stats" / "gen9nationaldex-1760.json")
        leads_path = str(root / "data" / "stats" / "gen9nationaldex-leads-1760.txt")
        self.calc = singleton_calc
        self.brain = brain_mod.BattleBrain(stats_path=stats_path if os.path.exists(stats_path) else None)
        self.lead_selector = lead_mod.LeadSelector(leads_file=leads_path)
        self.memory = mem_mod.BattleMemory.get_instance()
        self.inference = inf_mod.InferenceEngine.get_instance()
        self.hazard_manager = haz_mod.HazardManager
        self.speed_engine = spd_mod.SpeedTierEngine
        self.mega_manager = mega_mod.MegaManager
        self._loaded = True
        _ = orig_lm_init  # keep reference clean

    def load_teams(self) -> List[Dict[str, Any]]:
        db_file = Path(self.project_dir) / "data" / "teams_database.json"
        teams: List[Dict[str, Any]] = []
        if db_file.exists():
            try:
                data = json.loads(db_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    for tname, tinfo in data.items():
                        packed = str((tinfo or {}).get("packed") or "")
                        if packed:
                            teams.append(
                                {
                                    "name": str(tname),
                                    "packed": packed,
                                    "members": _parse_packed_team_preview(packed),
                                }
                            )
            except Exception as exc:
                logger.warning(f"[pokemon_battle] 读取 teams_database.json 失败: {exc}")
        if not teams:
            fb = dict(DEFAULT_FALLBACK_TEAM)
            fb["members"] = _parse_packed_team_preview(fb["packed"])
            teams.append(fb)
        return teams

    def close(self) -> None:
        if self.calc is not None:
            try:
                self.calc.close()
            except Exception:
                pass
            try:
                damage_mod = sys.modules.get("src.damage_calc")
                if damage_mod is not None and getattr(damage_mod, "DamageCalculator", None) is not None:
                    damage_mod.DamageCalculator._instance = None
            except Exception:
                pass
            self._loaded = False


class PokemonBattleBridge:
    """Manages local/ladder Showdown sessions, tactical evaluation, and WebUI state."""

    def __init__(
        self,
        *,
        settings_getter: Callable[[], Dict[str, Any]],
        on_commentary_event: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    ):
        self._settings_getter = settings_getter
        self._on_commentary_event = on_commentary_event

        self._lock = threading.RLock()
        self._engine: Optional[PokemonEngineLoader] = None
        self._server_proc: Optional[subprocess.Popen] = None
        self._client_proc: Optional[subprocess.Popen] = None
        self._ws = None
        self._ws_task: Optional[asyncio.Task] = None
        self._pending_action_task: Optional[asyncio.Task] = None
        self._pending_skip_event: Optional[asyncio.Event] = None
        self._pending_cancel_flag = False
        self._stop_requested = False

        self._mode: str = "idle"  # idle | local | ladder
        self._ladder_control_mode: str = "copilot"  # copilot | auto
        self._neural_override: Optional[bool] = None
        self._connection_state: str = "disconnected"  # disconnected | connecting | connected | error
        self._last_error: str = ""
        self._username: str = "ren"
        self._teams: List[Dict[str, Any]] = [
            {**DEFAULT_FALLBACK_TEAM, "members": _parse_packed_team_preview(DEFAULT_FALLBACK_TEAM["packed"])}
        ]
        self._current_team_index: int = 0

        self._battles: Dict[str, Dict[str, Any]] = {}
        self._active_room: str = ""
        self._commentary_log: List[Dict[str, Any]] = []
        self._event_log: List[Dict[str, Any]] = []
        self._updated_at: float = 0.0
        self._subscribers: Set[Callable[[Dict[str, Any]], Awaitable[None]]] = set()

        # Testing hook: optional custom wire sender
        self._custom_ws_sender: Optional[Callable[[str], Awaitable[None]]] = None

    # ------------------------------------------------------------------
    # Settings & Subscription helpers
    # ------------------------------------------------------------------
    def _cfg(self, key: str, default: Any = None) -> Any:
        settings = self._settings_getter() or {}
        raw = settings.get(key)
        if isinstance(raw, dict):
            if "default" in raw:
                val = raw.get("default")
                return default if val is None else val
            if "value" in raw:
                val = raw.get("value")
                return default if val is None else val
        return default if raw is None else raw

    def project_dir(self) -> str:
        return str(
            self._cfg("project_dir", r"D:\Desktop\乱七八糟\小巧思\宝可梦") or ""
        ).strip()

    def local_server_port(self) -> int:
        try:
            return int(self._cfg("local_server_port", 8000))
        except (TypeError, ValueError):
            return 8000

    def local_client_port(self) -> int:
        try:
            return int(self._cfg("local_client_port", 8080))
        except (TypeError, ValueError):
            return 8080

    def subscribe(self, callback: Callable[[Dict[str, Any]], Awaitable[None]]) -> None:
        self._subscribers.add(callback)

    def unsubscribe(self, callback: Callable[[Dict[str, Any]], Awaitable[None]]) -> None:
        self._subscribers.discard(callback)

    def _append_log(self, kind: str, text: str) -> None:
        entry = {
            "ts": time.strftime("%H:%M:%S"),
            "kind": kind,
            "text": str(text),
        }
        with self._lock:
            self._event_log.append(entry)
            if len(self._event_log) > 80:
                self._event_log = self._event_log[-80:]
            self._updated_at = time.time()

    def record_commentary(self, text: str, emotion: str, event_type: str, turn: int) -> None:
        entry = {
            "ts": time.strftime("%H:%M:%S"),
            "text": str(text),
            "emotion": str(emotion or "calm"),
            "event_type": str(event_type or "turn"),
            "turn": int(turn or 0),
        }
        with self._lock:
            self._commentary_log.append(entry)
            if len(self._commentary_log) > 60:
                self._commentary_log = self._commentary_log[-60:]
            self._updated_at = time.time()
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._broadcast_snapshot())
        except RuntimeError:
            pass

    async def _broadcast_snapshot(self) -> None:
        if not self._subscribers:
            return
        snap = self.get_snapshot()
        dead = []
        for cb in list(self._subscribers):
            try:
                await cb(snap)
            except Exception:
                dead.append(cb)
        for cb in dead:
            self._subscribers.discard(cb)

    def _ensure_engine_sync(self) -> PokemonEngineLoader:
        pdir = self.project_dir()
        if self._engine is None or self._engine.project_dir != str(Path(pdir).expanduser().resolve()):
            if self._engine is not None:
                self._engine.close()
            self._engine = PokemonEngineLoader(pdir)
        self._engine.ensure_loaded()
        teams = self._engine.load_teams()
        with self._lock:
            self._teams = teams
            if self._current_team_index >= len(self._teams):
                self._current_team_index = 0
        return self._engine

    def load_teams_preview(self) -> List[Dict[str, Any]]:
        pdir = self.project_dir()
        db_file = Path(pdir) / "data" / "teams_database.json"
        if db_file.exists():
            try:
                data = json.loads(db_file.read_text(encoding="utf-8"))
                out = []
                for tname, tinfo in (data or {}).items():
                    packed = str((tinfo or {}).get("packed") or "")
                    if packed:
                        out.append(
                            {
                                "name": str(tname),
                                "packed": packed,
                                "members": _parse_packed_team_preview(packed),
                            }
                        )
                if out:
                    with self._lock:
                        self._teams = out
                        if self._current_team_index >= len(self._teams):
                            self._current_team_index = 0
                    return out
            except Exception:
                pass
        with self._lock:
            return list(self._teams)

    def select_team(self, index_or_name: Any) -> Dict[str, Any]:
        self.load_teams_preview()
        with self._lock:
            if not self._teams:
                return DEFAULT_FALLBACK_TEAM
            idx = self._current_team_index
            if isinstance(index_or_name, int):
                idx = max(0, min(len(self._teams) - 1, index_or_name))
            else:
                raw = str(index_or_name or "").strip()
                if raw.isdigit():
                    idx = max(0, min(len(self._teams) - 1, int(raw)))
                elif raw:
                    for i, team in enumerate(self._teams):
                        if raw.lower() in team["name"].lower():
                            idx = i
                            break
                else:
                    idx = (self._current_team_index + 1) % len(self._teams)
            self._current_team_index = idx
            chosen = dict(self._teams[idx])
        self._append_log("team", f"已切换阵容：{chosen['name']}")
        if self._ws is not None and self._connection_state == "connected":
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self._send_raw(f"|/utm {chosen['packed']}"))
                loop.create_task(self._broadcast_snapshot())
            except RuntimeError:
                pass
        return chosen

    def set_ladder_control_mode(self, mode: str) -> str:
        clean = "auto" if str(mode or "").strip().lower() in {"auto", "自动", "托管"} else "copilot"
        with self._lock:
            self._ladder_control_mode = clean
            if clean == "copilot":
                self._cancel_pending_action_sync()
        label = "自动托管（带长考缓冲）" if clean == "auto" else "纯军师建议模式"
        self._append_log("mode", f"天梯控制已切换为：{label}")
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._broadcast_snapshot())
        except RuntimeError:
            pass
        return clean

    def is_neural_enabled(self) -> bool:
        if self._neural_override is not None:
            return bool(self._neural_override)
        return bool(self._cfg("use_neural_policy", True))

    def set_neural_enabled(self, enabled: bool) -> bool:
        self._neural_override = bool(enabled)
        self._append_log("mode", f"PyTorch 神经网络混合决策已{'开启' if self._neural_override else '关闭'}")
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._broadcast_snapshot())
        except RuntimeError:
            pass
        return self._neural_override

    def skip_pending_countdown(self) -> bool:
        ev = self._pending_skip_event
        if ev is not None:
            ev.set()
            return True
        return False

    def cancel_pending_action(self) -> bool:
        with self._lock:
            return self._cancel_pending_action_sync()

    def _cancel_pending_action_sync(self) -> bool:
        task = self._pending_action_task
        if task is not None and not task.done():
            self._pending_cancel_flag = True
            task.cancel()
            self._pending_action_task = None
            room = self._active_room
            if room and room in self._battles:
                self._battles[room]["pending_action"] = None
            return True
        return False

    # ------------------------------------------------------------------
    # Start / Stop local services & WS session
    # ------------------------------------------------------------------
    async def start_local_battle(self, *, username: str = "") -> str:
        await self.stop_session()
        pdir = self.project_dir()
        root = Path(pdir)
        if not root.is_dir():
            self._last_error = f"找不到宝可梦项目目录：{pdir}"
            self._connection_state = "error"
            await self._broadcast_snapshot()
            raise FileNotFoundError(self._last_error)

        self._stop_requested = False
        self._mode = "local"
        self._connection_state = "connecting"
        self._last_error = ""
        self._username = str(username or self._cfg("bot_username", "ren") or "ren").strip()
        self.load_teams_preview()
        await self._broadcast_snapshot()

        # Load heavy BattleBrain + 1760 stats in worker thread
        await asyncio.to_thread(self._ensure_engine_sync)

        # Start local Showdown server (8000) & client static server (8080) silently
        srv_port = self.local_server_port()
        cli_port = self.local_client_port()
        await asyncio.to_thread(self._ensure_local_processes_sync, root, srv_port, cli_port)

        ws_url = f"ws://127.0.0.1:{srv_port}/showdown/websocket"
        self._append_log("system", f"本地对战环境就绪，正在以【{self._username}】连接 {ws_url}")
        self._ws_task = asyncio.create_task(self._ws_loop(ws_url, is_official=False))
        await self._broadcast_snapshot()
        return f"本地 1v1 宝可梦对战已启动（账号：{self._username}，对战网页：http://127.0.0.1:{cli_port}）"

    async def start_ladder_copilot(
        self,
        *,
        username: str = "",
        password: str = "",
        control_mode: str = "",
    ) -> str:
        await self.stop_session()
        pdir = self.project_dir()
        if not Path(pdir).is_dir():
            self._last_error = f"找不到宝可梦项目目录：{pdir}"
            self._connection_state = "error"
            await self._broadcast_snapshot()
            raise FileNotFoundError(self._last_error)

        user = str(username or self._cfg("ladder_username", "") or "").strip()
        if not user:
            self._last_error = "请先在插件设置或 WebUI 中填写官服天梯账号（未注册测试小号可留空密码）"
            self._connection_state = "error"
            await self._broadcast_snapshot()
            raise ValueError(self._last_error)

        self._stop_requested = False
        self._mode = "ladder"
        self._ladder_control_mode = (
            "auto"
            if str(control_mode or self._cfg("ladder_default_mode", "copilot")).lower() == "auto"
            else "copilot"
        )
        self._username = user
        self._ladder_password = str(password or self._cfg("ladder_password", "") or "")
        self._connection_state = "connecting"
        self._last_error = ""
        self.load_teams_preview()
        await self._broadcast_snapshot()

        await asyncio.to_thread(self._ensure_engine_sync)
        self._append_log(
            "system",
            f"正在连接官方 Showdown 天梯（账号：{self._username}，模式：{self._ladder_control_mode}，房间 100% 静音）",
        )
        self._ws_task = asyncio.create_task(self._ws_loop(OFFICIAL_WS_URL, is_official=True))
        await self._broadcast_snapshot()
        mode_text = "自动托管（可随时抢点接管）" if self._ladder_control_mode == "auto" else "纯军师建议"
        return f"官服天梯副驾驶已启动（账号：{self._username}，{mode_text}，房间 100% 零发言）"

    def _ensure_local_processes_sync(self, root: Path, srv_port: int, cli_port: int) -> None:
        flags = _subprocess_creationflags()
        if not _is_port_open("127.0.0.1", srv_port):
            ps_dir = root / "pokemon-showdown"
            ps_entry = ps_dir / "pokemon-showdown"
            if not ps_entry.exists():
                raise FileNotFoundError(f"未找到本地 Showdown 服务端：{ps_entry}")
            cmd = ["node", str(ps_entry), "start", str(srv_port)]
            # Avoid running esbuild (which can hit Windows VirtualAlloc OOM) when dist/ is already built!
            if (ps_dir / "dist" / "server" / "index.js").exists():
                cmd.append("--skip-build")
            self._server_proc = subprocess.Popen(
                cmd,
                cwd=str(ps_dir),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
            deadline = time.time() + 12.0
            while time.time() < deadline:
                if _is_port_open("127.0.0.1", srv_port):
                    break
                time.sleep(0.25)

        # Local Showdown web client is now served directly by WebUI (/showdown-client/play/...)
        # with compiled full Chinese+English BattleText, so no separate port-8080 serve_client.py is needed.
        _ = cli_port

    async def stop_session(self) -> str:
        self._stop_requested = True
        with self._lock:
            self._cancel_pending_action_sync()
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        task = self._ws_task
        self._ws_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._terminate_local_procs()
        with self._lock:
            self._mode = "idle"
            self._connection_state = "disconnected"
            self._last_error = ""
            self._active_room = ""
        self._append_log("system", "宝可梦对战服务已停止")
        await self._broadcast_snapshot()
        return "已停止宝可梦对战服务并回收后台连接。"

    def _terminate_local_procs(self) -> None:
        for attr in ("_server_proc", "_client_proc"):
            proc = getattr(self, attr, None)
            setattr(self, attr, None)
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

    def shutdown_sync(self) -> None:
        self._terminate_local_procs()
        if self._engine is not None:
            self._engine.close()

    # ------------------------------------------------------------------
    # Hard-guarded wire sender (100% zero room chat!)
    # ------------------------------------------------------------------
    async def _send_raw(self, message: str) -> bool:
        if not is_allowed_showdown_wire_message(message):
            logger.warning(f"[pokemon_battle] 已拦截非协议消息（严格禁止房间发言）: {message[:80]}")
            return False
        if self._custom_ws_sender is not None:
            await self._custom_ws_sender(message)
            return True
        ws = self._ws
        if ws is None:
            return False
        await ws.send(message)
        return True

    # ------------------------------------------------------------------
    # WebSocket loop & Showdown protocol parser
    # ------------------------------------------------------------------
    async def _ws_loop(self, ws_url: str, *, is_official: bool) -> None:
        import websockets

        backoff = 2.0
        while not self._stop_requested:
            try:
                async with websockets.connect(ws_url, max_size=2**24) as ws:
                    self._ws = ws
                    self._connection_state = "connected"
                    self._last_error = ""
                    backoff = 2.0
                    await self._broadcast_snapshot()
                    async for raw_msg in ws:
                        if self._stop_requested:
                            break
                        await self.handle_message(str(raw_msg), is_official=is_official)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if self._stop_requested:
                    break
                self._connection_state = "error"
                self._last_error = str(exc)
                self._append_log("warn", f"Showdown 连接断开：{exc}，{backoff:.0f}s 后重连")
                await self._broadcast_snapshot()
                await asyncio.sleep(backoff)
                backoff = min(15.0, backoff * 1.5)
            finally:
                self._ws = None

    def get_battle(self, room: str) -> Dict[str, Any]:
        with self._lock:
            if room not in self._battles:
                team_name = (
                    self._teams[self._current_team_index]["name"]
                    if self._teams
                    else DEFAULT_FALLBACK_TEAM["name"]
                )
                self._battles[room] = {
                    "room": room,
                    "mode": self._mode,
                    "my_side": "p2" if self._mode == "local" else "p1",
                    "opp_side": "p1" if self._mode == "local" else "p2",
                    "opp_username": "opponent",
                    "my_team_name": team_name,
                    "my_team_roster": {},
                    "my_team_list": [],
                    "our_active": {
                        "name": "Unknown",
                        "hp_percent": 100,
                        "current_hp": 100,
                        "max_hp": 100,
                        "speed": 200,
                        "item": "",
                        "ability": "",
                        "moves": [],
                    },
                    "opp_active": {"name": "Unknown", "hp_percent": 100},
                    "opp_team": {},
                    "opp_revealed_moves": {},
                    "opp_revealed_abilities": {},
                    "opp_revealed_items": {},
                    "opp_inferred": {},
                    "opp_switched_in_turn": 0,
                    "opp_moves_this_stay": [],
                    "opp_non_choice_mons": [],
                    "my_switched_in_turn": 0,
                    "my_fainted_count": 0,
                    "recent_action_types": [],
                    "replay_lines": [],
                    "turn_decisions": [],
                    "field": {"terrain": None, "weather": None, "trickroom": False},
                    "my_side_conditions": {
                        "stealthrock": False,
                        "spikes": 0,
                        "toxicspikes": 0,
                        "stickyweb": False,
                        "tailwind": False,
                    },
                    "opp_side_conditions": {
                        "stealthrock": False,
                        "spikes": 0,
                        "toxicspikes": 0,
                        "stickyweb": False,
                        "tailwind": False,
                    },
                    "boosts": {
                        "my_active": {"spe": 0, "atk": 0, "def": 0, "spa": 0, "spd": 0},
                        "opp_active": {"spe": 0, "atk": 0, "def": 0, "spa": 0, "spd": 0},
                    },
                    "status": {"my_active": None, "opp_active": None},
                    "opp_has_mega_evolved": False,
                    "last_action_type": "",
                    "turn_moves": [],
                    "last_attacker": None,
                    "last_damage_was_crit": False,
                    "turn_number": 0,
                    "win_rate": 50.0,
                    "prev_win_rate": 50.0,
                    "win_rate_history": [],
                    "last_eval": None,
                    "speed_summary": None,
                    "pending_action": None,
                    "winner": "",
                    "last_rqid": 0,
                    "last_req_data": None,
                    "error_retries": 0,
                    "finished": False,
                }
            self._active_room = room
            self._updated_at = time.time()
            return self._battles[room]

    async def handle_message(self, raw_msg: str, *, is_official: bool = False) -> None:
        lines = str(raw_msg or "").split("\n")
        room = self._active_room
        dirty = False
        for line in lines:
            if not line:
                continue
            if line.startswith(">"):
                room = line[1:].strip()
                if room.startswith("battle-"):
                    self._active_room = room
                continue
            parts = line.split("|")
            if len(parts) < 2:
                continue
            msg_type = parts[1]
            if room.startswith("battle-") and msg_type in {
                "player", "poke", "turn", "switch", "drag", "replace", "detailschange",
                "-mega", "move", "-damage", "-heal", "faint", "-weather", "-fieldstart",
                "-fieldend", "-sidestart", "-sideend", "-boost", "-unboost", "-status",
                "-curestatus", "-ability", "-item", "-enditem", "-crit", "win",
            }:
                b_rec = self.get_battle(room)
                if len(b_rec["replay_lines"]) < 2000:
                    b_rec["replay_lines"].append(line)

            if msg_type == "challstr":
                challstr = "|".join(parts[2:])
                await self._handle_challstr(challstr, is_official=is_official)
                dirty = True
            elif msg_type == "updateuser":
                user = parts[2].strip() if len(parts) > 2 else ""
                if user.lstrip(" ").lower() == self._username.lower():
                    self._append_log("system", f"账号【{self._username}】上线认证成功")
                    dirty = True
            elif msg_type == "pm" and self._mode == "local":
                if len(parts) > 4 and parts[4].startswith("/challenge"):
                    challenger = parts[2].strip()
                    await self._accept_local_challenge(challenger)
                    dirty = True
            elif msg_type == "updatechallenges" and self._mode == "local":
                try:
                    data = json.loads(parts[2])
                    for challenger in (data.get("challengesFrom") or {}).keys():
                        await self._accept_local_challenge(challenger)
                        dirty = True
                except Exception:
                    pass
            elif msg_type == "player" and len(parts) > 3 and room.startswith("battle-"):
                battle = self.get_battle(room)
                side = parts[2].strip()
                pname = parts[3].strip()
                if pname.lower() == self._username.lower():
                    battle["my_side"] = side
                    battle["opp_side"] = "p1" if side == "p2" else "p2"
                elif pname:
                    battle["opp_username"] = pname
                    self._append_log("battle", f"匹配对手：{pname}（房间 {room}）")
                    await self._emit_commentary(
                        {
                            "event_type": "match_start",
                            "priority": "high",
                            "mode": self._mode,
                            "ladder_control": self._ladder_control_mode,
                            "room": room,
                            "turn": 0,
                            "opp_username": pname,
                            "my_team_name": battle.get("my_team_name", ""),
                            "facts": f"新对局开始，对手是 {pname}，我方出战阵容为 {battle.get('my_team_name', '')}。",
                            "emotion_hint": "happy",
                        }
                    )
                dirty = True
            elif msg_type == "poke" and len(parts) > 3 and room.startswith("battle-"):
                battle = self.get_battle(room)
                side_id = parts[2][:2]
                pname = parts[3].split(",")[0].strip()
                if side_id == battle["opp_side"]:
                    battle["opp_team"][pname] = 100
                dirty = True
            elif msg_type == "turn" and room.startswith("battle-"):
                battle = self.get_battle(room)
                tnum = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else battle["turn_number"] + 1
                battle["turn_number"] = tnum
                battle["turn_moves"] = []
                battle["last_attacker"] = None
                battle["last_damage_was_crit"] = False
                # If a turn advanced while pending auto-move existed, user manually took over!
                if self._cancel_pending_action_sync():
                    self._append_log("battle", f"回合 {tnum}：检测到网页端已手动操作，自动让出控制权")
                dirty = True
            elif msg_type in {"switch", "drag", "replace"} and len(parts) > 3 and room.startswith("battle-"):
                battle = self.get_battle(room)
                side_id = parts[2][:2]
                poke_name = parts[3].split(",")[0].strip()
                cond_tokens = (parts[4].strip().split() if len(parts) > 4 else ["100/100"]) or ["100/100"]
                cond = cond_tokens[0]
                switch_status = (
                    cond_tokens[1].lower()
                    if len(cond_tokens) > 1 and cond_tokens[1].lower() in {"par", "brn", "psn", "tox", "slp", "frz"}
                    else None
                )
                hp_pct = 0 if "fnt" in cond else self._parse_hp_percent(cond)
                if side_id == battle["opp_side"]:
                    old_poke = battle["opp_active"].get("name")
                    if old_poke and old_poke != poke_name and self._engine and self._engine.inference:
                        self._engine.inference.on_switch_out(room, old_poke)
                    mega_ab = get_mega_ability(poke_name)
                    if mega_ab:
                        battle["opp_revealed_abilities"][poke_name] = mega_ab
                        battle["opp_inferred"][poke_name] = {
                            **battle["opp_inferred"].get(poke_name, {}),
                            "item": "Mega Stone",
                            "ability": mega_ab,
                            "ability_cn": format_ability_cn(mega_ab),
                            "is_mega": True,
                        }
                    known_ab = battle["opp_revealed_abilities"].get(poke_name) or mega_ab or ""
                    battle["opp_active"] = {
                        "name": poke_name,
                        "hp_percent": hp_pct,
                        "ability": known_ab,
                        "ability_cn": format_ability_cn(known_ab),
                    }
                    battle["opp_team"][poke_name] = hp_pct
                    battle["opp_switched_in_turn"] = battle.get("turn_number", 0)
                    battle["opp_moves_this_stay"] = []
                    battle["boosts"]["opp_active"] = {"spe": 0, "atk": 0, "def": 0, "spa": 0, "spd": 0}
                    battle["status"]["opp_active"] = switch_status
                elif side_id == battle["my_side"]:
                    clean = poke_name.lower().replace("-mega", "")
                    roster = battle.get("my_team_roster", {}).get(clean, {})
                    curr_hp, max_hp = self._parse_hp_raw(cond, roster.get("max_hp", 100))
                    battle["our_active"].update(
                        {
                            "name": poke_name,
                            "hp_percent": hp_pct,
                            "current_hp": curr_hp,
                            "max_hp": max_hp,
                            "speed": roster.get("speed", battle["our_active"].get("speed", 200)),
                            "item": roster.get("item", battle["our_active"].get("item", "")),
                            "ability": roster.get("ability", battle["our_active"].get("ability", "")),
                        }
                    )
                    battle["my_switched_in_turn"] = battle.get("turn_number", 0)
                    battle["boosts"]["my_active"] = {"spe": 0, "atk": 0, "def": 0, "spa": 0, "spd": 0}
                    battle["status"]["my_active"] = switch_status
                dirty = True
            elif msg_type == "detailschange" and len(parts) > 3 and room.startswith("battle-"):
                battle = self.get_battle(room)
                side_id = parts[2][:2]
                poke_name = parts[3].split(",")[0].strip()
                if side_id == battle["opp_side"]:
                    old_name = battle["opp_active"].get("name", "")
                    battle["opp_active"]["name"] = poke_name
                    if old_name and old_name != poke_name:
                        prev_moves = list(battle.get("opp_revealed_moves", {}).get(old_name) or [])
                        if prev_moves:
                            cur_moves = battle["opp_revealed_moves"].setdefault(poke_name, [])
                            for mv in prev_moves:
                                if mv not in cur_moves:
                                    cur_moves.append(mv)
                    mega_ab = get_mega_ability(poke_name)
                    if mega_ab:
                        battle["opp_has_mega_evolved"] = True
                        battle["opp_revealed_abilities"][poke_name] = mega_ab
                        battle["opp_active"]["ability"] = mega_ab
                        battle["opp_active"]["ability_cn"] = format_ability_cn(mega_ab)
                        battle["opp_inferred"][poke_name] = {
                            **battle["opp_inferred"].get(old_name, {}),
                            **battle["opp_inferred"].get(poke_name, {}),
                            "item": "Mega Stone",
                            "ability": mega_ab,
                            "ability_cn": format_ability_cn(mega_ab),
                            "is_mega": True,
                        }
                    if old_name in battle["opp_team"] and old_name != poke_name:
                        battle["opp_team"][poke_name] = battle["opp_team"].pop(old_name)
                elif side_id == battle["my_side"]:
                    battle["our_active"]["name"] = poke_name
                    my_mega_ab = get_mega_ability(poke_name)
                    if my_mega_ab:
                        battle["our_active"]["ability"] = my_mega_ab
                dirty = True
            elif msg_type == "-mega" and len(parts) > 2 and room.startswith("battle-"):
                battle = self.get_battle(room)
                side_id = parts[2][:2]
                poke_raw = (parts[3].strip() if len(parts) > 3 and parts[3].strip() else parts[2].split(":")[-1].strip()).split(",")[0].strip()
                stone_raw = parts[4].strip() if len(parts) > 4 else ""
                if side_id == battle["opp_side"]:
                    battle["opp_has_mega_evolved"] = True
                    mega_name = resolve_mega_form(poke_raw, stone_raw)
                    mega_ab = get_mega_ability(mega_name) or ""
                    mega_ab_cn = format_ability_cn(mega_ab)
                    battle["opp_active"]["name"] = mega_name
                    if poke_raw and poke_raw != mega_name:
                        prev_moves = list(battle.get("opp_revealed_moves", {}).get(poke_raw) or [])
                        if prev_moves:
                            cur_moves = battle["opp_revealed_moves"].setdefault(mega_name, [])
                            for mv in prev_moves:
                                if mv not in cur_moves:
                                    cur_moves.append(mv)
                    if mega_ab:
                        battle["opp_active"]["ability"] = mega_ab
                        battle["opp_active"]["ability_cn"] = mega_ab_cn
                        battle["opp_revealed_abilities"][mega_name] = mega_ab
                    if poke_raw in battle["opp_team"] and poke_raw != mega_name:
                        battle["opp_team"][mega_name] = battle["opp_team"].pop(poke_raw)
                    battle["opp_inferred"][mega_name] = {
                        **battle["opp_inferred"].get(poke_raw, {}),
                        "item": stone_raw or "Mega Stone",
                        "ability": mega_ab,
                        "ability_cn": mega_ab_cn,
                        "is_mega": True,
                    }
                    if self._engine and self._engine.inference:
                        for key in (poke_raw, mega_name):
                            rec = self._engine.inference.get_poke_record(room, key)
                            rec["is_mega"] = True
                            rec["inferred_item"] = "Mega Stone"
                    ab_log = f"，特性变为【{mega_ab_cn}】" if mega_ab_cn else ""
                    self._append_log("inference", f"对手超级进化：{mega_name}（进化石锁定{ab_log}）")
                    await self._emit_commentary(
                        {
                            "event_type": "inference",
                            "priority": "high",
                            "mode": self._mode,
                            "ladder_control": self._ladder_control_mode,
                            "room": room,
                            "turn": battle["turn_number"],
                            "facts": (
                                f"对手让 {poke_raw} 超级进化成了 {mega_name}，"
                                f"{f'特性变为 {mega_ab_cn}，' if mega_ab_cn else ''}"
                                f"本局对方的 Mega 名额已用完，道具锁定为进化石。"
                            ),
                            "emotion_hint": "surprised",
                        }
                    )
                dirty = True
            elif msg_type == "-ability" and len(parts) > 3 and room.startswith("battle-"):
                battle = self.get_battle(room)
                side_id = parts[2][:2]
                ability_name = parts[3].strip()
                if side_id == battle["opp_side"] and ability_name:
                    opp_name = battle["opp_active"].get("name") or parts[2].split(":")[-1].strip()
                    ab_cn = format_ability_cn(ability_name)
                    battle["opp_revealed_abilities"][opp_name] = ability_name
                    battle["opp_active"]["ability"] = ability_name
                    battle["opp_active"]["ability_cn"] = ab_cn
                    battle["opp_inferred"][opp_name] = {
                        **battle["opp_inferred"].get(opp_name, {}),
                        "ability": ability_name,
                        "ability_cn": ab_cn,
                    }
                    self._append_log("inference", f"情报确认：对手 {opp_name} 特性为【{ab_cn}】")
                    dirty = True
            elif msg_type in {"-item", "-enditem"} and len(parts) > 3 and room.startswith("battle-"):
                battle = self.get_battle(room)
                side_id = parts[2][:2]
                item_name = parts[3].strip()
                if side_id == battle["opp_side"]:
                    opp_name = battle["opp_active"].get("name") or parts[2].split(":")[-1].strip()
                    if msg_type == "-item" and item_name:
                        battle["opp_revealed_items"][opp_name] = item_name
                        battle["opp_inferred"][opp_name] = {
                            **battle["opp_inferred"].get(opp_name, {}),
                            "item": item_name,
                        }
                    elif msg_type == "-enditem":
                        battle["opp_revealed_items"][opp_name] = ""
                        battle["opp_inferred"][opp_name] = {
                            **battle["opp_inferred"].get(opp_name, {}),
                            "item": f"已失去 {item_name}" if item_name else "",
                        }
                    dirty = True
            elif msg_type == "-crit" and len(parts) > 2 and room.startswith("battle-"):
                battle = self.get_battle(room)
                if parts[2][:2] == battle["my_side"]:
                    battle["last_damage_was_crit"] = True
            elif msg_type == "move" and len(parts) > 3 and room.startswith("battle-"):
                await self._handle_move_event(room, parts)
                dirty = True
            elif msg_type in {"-damage", "-heal"} and len(parts) > 3 and room.startswith("battle-"):
                await self._handle_damage_event(room, msg_type, parts)
                dirty = True
            elif msg_type == "faint" and len(parts) > 2 and room.startswith("battle-"):
                battle = self.get_battle(room)
                side_id = parts[2][:2]
                pname = parts[2].split(":")[-1].strip().split(",")[0].strip()
                if side_id == battle["opp_side"]:
                    battle["opp_active"]["hp_percent"] = 0
                    for k in list(battle["opp_team"].keys()):
                        if k.lower().startswith(pname.lower()):
                            battle["opp_team"][k] = 0
                dirty = True
            elif msg_type in {"-fieldstart", "-fieldend"} and len(parts) > 2 and room.startswith("battle-"):
                battle = self.get_battle(room)
                tname = parts[2].lower()
                active = msg_type == "-fieldstart"
                if "trick room" in tname or "trickroom" in tname:
                    battle["field"]["trickroom"] = active
                elif active:
                    for key, label in (
                        ("psychic", "Psychic"),
                        ("electric", "Electric"),
                        ("grassy", "Grassy"),
                        ("misty", "Misty"),
                    ):
                        if key in tname:
                            battle["field"]["terrain"] = label
                else:
                    battle["field"]["terrain"] = None
                dirty = True
            elif msg_type in {"-sidestart", "-sideend"} and len(parts) > 3 and room.startswith("battle-"):
                battle = self.get_battle(room)
                side_id = parts[2][:2]
                tkey = "my_side_conditions" if side_id == battle["my_side"] else "opp_side_conditions"
                eff = parts[3].lower()
                is_add = msg_type == "-sidestart"
                if "stealth rock" in eff or "stealthrock" in eff:
                    battle[tkey]["stealthrock"] = is_add
                elif "sticky web" in eff or "stickyweb" in eff:
                    battle[tkey]["stickyweb"] = is_add
                elif "toxic spikes" in eff:
                    battle[tkey]["toxicspikes"] = min(2, battle[tkey].get("toxicspikes", 0) + 1) if is_add else 0
                elif "spikes" in eff:
                    battle[tkey]["spikes"] = min(3, battle[tkey].get("spikes", 0) + 1) if is_add else 0
                elif "tailwind" in eff:
                    battle[tkey]["tailwind"] = is_add
                elif "aurora veil" in eff or "auroraveil" in eff:
                    battle[tkey]["auroraveil"] = is_add
                elif "light screen" in eff or "lightscreen" in eff:
                    battle[tkey]["lightscreen"] = is_add
                elif "reflect" in eff:
                    battle[tkey]["reflect"] = is_add
                dirty = True
            elif msg_type in {"-boost", "-unboost"} and len(parts) > 4 and room.startswith("battle-"):
                battle = self.get_battle(room)
                side_id = parts[2][:2]
                stat = parts[3].lower()
                amt = int(parts[4]) if parts[4].lstrip("-").isdigit() else 1
                tboost = battle["boosts"]["my_active"] if side_id == battle["my_side"] else battle["boosts"]["opp_active"]
                if msg_type == "-boost":
                    tboost[stat] = min(6, tboost.get(stat, 0) + amt)
                else:
                    tboost[stat] = max(-6, tboost.get(stat, 0) - amt)
                dirty = True
            elif msg_type == "-clearboost" and len(parts) > 2 and room.startswith("battle-"):
                battle = self.get_battle(room)
                side_id = parts[2][:2]
                tboost = battle["boosts"]["my_active"] if side_id == battle["my_side"] else battle["boosts"]["opp_active"]
                for k in list(tboost.keys()):
                    tboost[k] = 0
                dirty = True
            elif msg_type == "-clearallboost" and room.startswith("battle-"):
                battle = self.get_battle(room)
                for side_key in ("my_active", "opp_active"):
                    battle["boosts"][side_key] = {"spe": 0, "atk": 0, "def": 0, "spa": 0, "spd": 0}
                dirty = True
            elif msg_type == "-status" and len(parts) > 3 and room.startswith("battle-"):
                battle = self.get_battle(room)
                side_id = parts[2][:2]
                st = parts[3].lower()
                battle["status"]["opp_active" if side_id == battle["opp_side"] else "my_active"] = st
                dirty = True
            elif msg_type == "-curestatus" and len(parts) > 2 and room.startswith("battle-"):
                battle = self.get_battle(room)
                side_id = parts[2][:2]
                battle["status"]["opp_active" if side_id == battle["opp_side"] else "my_active"] = None
                dirty = True
            elif msg_type == "-weather" and len(parts) > 2 and room.startswith("battle-"):
                battle = self.get_battle(room)
                wname = parts[2].lower()
                if "rain" in wname:
                    battle["field"]["weather"] = "Rain"
                elif "sun" in wname:
                    battle["field"]["weather"] = "Sun"
                elif "sand" in wname:
                    battle["field"]["weather"] = "Sand"
                elif "snow" in wname or "hail" in wname:
                    battle["field"]["weather"] = "Snow"
                elif "none" in wname:
                    battle["field"]["weather"] = None
                # Also extract [from] ability: Drought / Drizzle / Sand Stream / Snow Warning & [of] side
                from_ab = ""
                of_side = ""
                for tok in parts[3:]:
                    t = tok.strip()
                    if t.startswith("[from] ability:"):
                        from_ab = t.split(":", 1)[1].strip()
                    elif t.startswith("[of] "):
                        of_side = t[5:].strip()[:2]
                if from_ab and of_side == battle["opp_side"]:
                    opp_cur = battle["opp_active"].get("name", "")
                    if from_ab.lower() == "drought" and clean_species_key(opp_cur) == "charizard":
                        battle["opp_has_mega_evolved"] = True
                        if opp_cur in battle["opp_team"]:
                            battle["opp_team"]["Charizard-Mega-Y"] = battle["opp_team"].pop(opp_cur)
                        opp_cur = "Charizard-Mega-Y"
                        battle["opp_active"]["name"] = opp_cur
                    if opp_cur:
                        ab_cn = format_ability_cn(from_ab)
                        battle["opp_revealed_abilities"][opp_cur] = from_ab
                        battle["opp_active"]["ability"] = from_ab
                        battle["opp_active"]["ability_cn"] = ab_cn
                        battle["opp_inferred"][opp_cur] = {
                            **battle["opp_inferred"].get(opp_cur, {}),
                            "ability": from_ab,
                            "ability_cn": ab_cn,
                            **({"item": "Mega Stone", "is_mega": True} if opp_cur == "Charizard-Mega-Y" else {}),
                        }
                dirty = True
            elif msg_type == "request" and len(parts) > 2 and room.startswith("battle-"):
                req_json = parts[2].strip()
                if req_json:
                    try:
                        req_data = json.loads(req_json)
                        await self.handle_battle_turn(room, req_data)
                        dirty = True
                    except Exception as exc:
                        logger.warning(f"[pokemon_battle] 处理回合请求异常: {exc}")
            elif msg_type == "error" and len(parts) > 2 and room.startswith("battle-"):
                err_text = "|".join(parts[2:]).strip()
                await self._handle_invalid_choice_recovery(room, err_text)
                dirty = True
            elif msg_type == "win" and len(parts) > 2 and room.startswith("battle-"):
                winner = parts[2].strip()
                battle = self.get_battle(room)
                battle["winner"] = winner
                battle["finished"] = True
                self._cancel_pending_action_sync()
                won = winner.lower() == self._username.lower()
                self._append_log("battle", f"对局结束！获胜方：{winner}")
                if self._engine and self._engine.memory:
                    try:
                        self._engine.memory.record_match_end(
                            battle.get("opp_username", "opponent"),
                            winner,
                            room,
                            {
                                "opp_team": list(battle.get("opp_team", {}).keys()),
                                "opp_has_mega_evolved": battle.get("opp_has_mega_evolved", False),
                            },
                        )
                    except Exception:
                        pass
                self._save_battle_replay_sync(battle, winner)
                await self._emit_commentary(
                    {
                        "event_type": "match_end",
                        "priority": "high",
                        "mode": self._mode,
                        "ladder_control": self._ladder_control_mode,
                        "room": room,
                        "turn": battle["turn_number"],
                        "winner": winner,
                        "won": won,
                        "facts": f"本局对战结束，获胜者是 {winner}（{'我方获胜' if won else '我方落败'}），一共打了 {battle['turn_number']} 回合。",
                        "emotion_hint": "happy" if won else "sad",
                    }
                )
                dirty = True

        if dirty:
            await self._broadcast_snapshot()

    async def _handle_challstr(self, challstr: str, *, is_official: bool) -> None:
        team = self._teams[self._current_team_index] if self._teams else DEFAULT_FALLBACK_TEAM
        if is_official:
            assertion = await asyncio.to_thread(
                _get_official_assertion,
                self._username,
                getattr(self, "_ladder_password", ""),
                challstr,
            )
            await self._send_raw(f"|/trn {self._username},0,{assertion}")
        else:
            await self._send_raw(f"|/trn {self._username},0,;")
            await self._send_raw(f"|/utm {team['packed']}")
            await self._send_raw("|/avatar cynthia-gen4")

    async def _accept_local_challenge(self, challenger: str) -> None:
        team = self._teams[self._current_team_index] if self._teams else DEFAULT_FALLBACK_TEAM
        self._append_log("battle", f"接受来自【{challenger}】的本地挑战，出战阵容：{team['name']}")
        await self._send_raw(f"|/utm {team['packed']}")
        await self._send_raw(f"|/accept {challenger}")

    @staticmethod
    def _parse_hp_percent(cond: str) -> int:
        if not cond or "fnt" in cond:
            return 0
        if "/" in cond:
            parts = cond.split("/", 1)
            try:
                cur = float(parts[0])
                mx = float(parts[1].split()[0])
                return int(round(max(0.0, min(100.0, (cur / mx) * 100.0)))) if mx > 0 else 0
            except ValueError:
                return 100
        return 100

    @staticmethod
    def _parse_hp_raw(cond: str, fallback_max: int = 100) -> tuple[int, int]:
        if not cond or "fnt" in cond:
            return 0, fallback_max
        if "/" in cond:
            parts = cond.split("/", 1)
            try:
                cur = int(parts[0])
                mx = int(parts[1].split()[0])
                return cur, mx
            except ValueError:
                pass
        return fallback_max, fallback_max

    async def _handle_move_event(self, room: str, parts: List[str]) -> None:
        battle = self.get_battle(room)
        side_id = parts[2][:2]
        poke_name = parts[2].split(":")[-1].strip().split(",")[0].strip()
        move_name = parts[3].strip()
        battle["turn_moves"].append((side_id, poke_name, move_name))
        battle["last_attacker"] = {"side": side_id, "poke": poke_name, "move": move_name}

        if side_id == battle["opp_side"]:
            opp_cur_name = battle["opp_active"]["name"]
            revealed = battle["opp_revealed_moves"].setdefault(opp_cur_name, [])
            if move_name and move_name not in revealed:
                revealed.append(move_name)
            stay_moves = battle.setdefault("opp_moves_this_stay", [])
            if move_name and move_name not in stay_moves:
                stay_moves.append(move_name)
            # Proof: using 2 distinct moves without switching proves 100% NOT Choice-locked!
            if len(stay_moves) >= 2:
                non_choice = battle.setdefault("opp_non_choice_mons", [])
                key_l = opp_cur_name.lower()
                if key_l not in non_choice:
                    non_choice.append(key_l)
                inf_entry = battle["opp_inferred"].get(opp_cur_name)
                if isinstance(inf_entry, dict):
                    if str(inf_entry.get("item") or "").lower().startswith("choice "):
                        inf_entry["item"] = ""
                    inf_entry["is_scarf"] = False
                    inf_entry["choice_locked_move"] = ""
                if self._engine and self._engine.inference:
                    for k in (poke_name, opp_cur_name):
                        rec = self._engine.inference.get_poke_record(room, k)
                        rec["choice_locked_move"] = None
                        rec["is_scarf"] = False
                        rec["is_band"] = False
                        rec["is_specs"] = False
                        rec["cannot_be_scarf"] = True
                        if str(rec.get("inferred_item") or "").lower().startswith("choice "):
                            rec["inferred_item"] = None
            elif self._engine and self._engine.inference:
                self._engine.inference.record_choice_move(room, poke_name, move_name)
            if self._engine and self._engine.memory:
                try:
                    self._engine.memory.record_pokemon_seen(
                        battle.get("opp_username", "opponent"),
                        battle["opp_active"]["name"],
                        move=move_name,
                    )
                except Exception:
                    pass

        if len(battle["turn_moves"]) == 2 and self._engine and self._engine.inference:
            m1, m2 = battle["turn_moves"][0], battle["turn_moves"][1]
            if m1[0] != m2[0]:
                if m1[0] == battle["opp_side"]:
                    opp_first, opp_p, opp_m, our_p, our_m = True, m1[1], m1[2], m2[1], m2[2]
                else:
                    opp_first, opp_p, opp_m, our_p, our_m = False, m2[1], m2[2], m1[1], m1[2]
                if battle.get("opp_has_mega_evolved") and "mega" in battle["opp_active"]["name"].lower():
                    opp_p = battle["opp_active"]["name"]
                our_spe = int(battle["our_active"].get("speed", 200))
                diag = await asyncio.to_thread(
                    self._engine.inference.analyze_turn,
                    room=room,
                    opp_poke=opp_p,
                    opp_move=opp_m,
                    our_poke=our_p,
                    our_move=our_m,
                    our_actual_speed=our_spe,
                    opp_moved_first=opp_first,
                    field=battle.get("field", {}),
                    our_boosts=battle["boosts"]["my_active"],
                    opp_boosts=battle["boosts"]["opp_active"],
                    our_side_conditions=battle["my_side_conditions"],
                    opp_side_conditions=battle["opp_side_conditions"],
                    our_status=battle["status"]["my_active"],
                    opp_status=battle["status"]["opp_active"],
                    opp_has_mega=battle.get("opp_has_mega_evolved", False),
                )
                self._sync_inferred_record(battle, room, opp_p)
                if diag:
                    self._append_log("inference", diag)
                    await self._emit_commentary(
                        {
                            "event_type": "inference",
                            "priority": "high",
                            "mode": self._mode,
                            "ladder_control": self._ladder_control_mode,
                            "room": room,
                            "turn": battle["turn_number"],
                            "facts": f"速度线反推情报：{diag}",
                            "emotion_hint": "surprised",
                        }
                    )

    async def _handle_damage_event(self, room: str, msg_type: str, parts: List[str]) -> None:
        battle = self.get_battle(room)
        side_id = parts[2][:2]
        cond = parts[3].split()[0]
        if side_id == battle["opp_side"]:
            hp_pct = self._parse_hp_percent(cond)
            battle["opp_active"]["hp_percent"] = hp_pct
            battle["opp_team"][battle["opp_active"]["name"]] = hp_pct
            return

        if side_id == battle["my_side"]:
            prev_hp = int(battle["our_active"].get("current_hp", battle["our_active"].get("max_hp", 100)))
            curr_hp, max_hp = self._parse_hp_raw(cond, int(battle["our_active"].get("max_hp", 100)))
            battle["our_active"]["current_hp"] = curr_hp
            battle["our_active"]["max_hp"] = max_hp
            battle["our_active"]["hp_percent"] = self._parse_hp_percent(cond)
            dmg = max(0, prev_hp - curr_hp)
            attacker = battle.get("last_attacker")
            if (
                dmg > 0
                and msg_type == "-damage"
                and attacker
                and attacker.get("side") == battle["opp_side"]
                and self._engine
                and self._engine.inference
            ):
                opp_p = attacker["poke"]
                opp_active_name = battle["opp_active"]["name"]
                if "-mega" in opp_active_name.lower():
                    opp_p = opp_active_name
                opp_known_item = str(battle.get("opp_revealed_items", {}).get(opp_active_name) or "").lower()
                is_proven_non_choice = (
                    opp_active_name.lower() in (battle.get("opp_non_choice_mons") or [])
                    or (bool(opp_known_item) and not opp_known_item.startswith("choice"))
                )
                actual_pct = (dmg / max(1, max_hp)) * 100.0
                was_crit = bool(battle.get("last_damage_was_crit", False))
                battle["last_damage_was_crit"] = False
                diag = None
                if not is_proven_non_choice and actual_pct >= 18.0:
                    diag = await asyncio.to_thread(
                        self._engine.inference.analyze_damage_taken,
                        room=room,
                        opp_poke=opp_p,
                        opp_move=attacker["move"],
                        our_poke_dict=dict(battle["our_active"]),
                        actual_damage_dealt=dmg,
                        field=battle.get("field", {}),
                        opp_boosts=battle["boosts"]["opp_active"],
                        our_boosts=battle["boosts"]["my_active"],
                        is_crit=was_crit,
                        opp_has_mega=("-mega" in opp_p.lower()),
                    )
                self._sync_inferred_record(battle, room, opp_p)
                if diag:
                    self._append_log("inference", diag)
                    await self._emit_commentary(
                        {
                            "event_type": "inference",
                            "priority": "high",
                            "mode": self._mode,
                            "ladder_control": self._ladder_control_mode,
                            "room": room,
                            "turn": battle["turn_number"],
                            "facts": f"伤害反推抓包：{diag}",
                            "emotion_hint": "serious",
                        }
                    )

    def _sync_inferred_record(self, battle: Dict[str, Any], room: str, opp_poke: str) -> None:
        if not (self._engine and self._engine.inference):
            return
        try:
            rec = self._engine.inference.get_poke_record(room, opp_poke)
            existing = dict(battle["opp_inferred"].get(opp_poke) or {})
            known_ab = (
                existing.get("ability")
                or battle.get("opp_revealed_abilities", {}).get(opp_poke)
                or get_mega_ability(opp_poke)
                or ""
            )
            battle["opp_inferred"][opp_poke] = {
                "item": rec.get("inferred_item") or existing.get("item") or "",
                "ability": known_ab,
                "ability_cn": format_ability_cn(known_ab) if known_ab else existing.get("ability_cn", ""),
                "is_scarf": bool(rec.get("is_scarf")),
                "choice_locked_move": rec.get("choice_locked_move") or "",
                "is_mega": bool(rec.get("is_mega") or existing.get("is_mega")),
            }
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Turn handling: Team Preview, Smart ForceSwitch, Boost-aware Eval
    # ------------------------------------------------------------------
    async def handle_battle_turn(self, room: str, req_data: Dict[str, Any]) -> None:
        battle = self.get_battle(room)
        rqid = int(req_data.get("rqid") or 0)
        if rqid and rqid == battle.get("last_rqid"):
            return
        battle["last_rqid"] = rqid
        battle["last_req_data"] = req_data
        battle["error_retries"] = 0

        # Always sync my_side / opp_side from Showdown request payload (source of truth!)
        req_side_id = str((req_data.get("side") or {}).get("id") or "")
        if req_side_id in ("p1", "p2"):
            battle["my_side"] = req_side_id
            battle["opp_side"] = "p2" if req_side_id == "p1" else "p1"

        # Always refresh our side roster (including true EVs & Nature from packed team)
        cur_team_obj = (
            self._teams[self._current_team_index]
            if self._teams and self._current_team_index < len(self._teams)
            else DEFAULT_FALLBACK_TEAM
        )
        packed_sets = parse_packed_team_sets(cur_team_obj.get("packed") or "")

        side_pokes = (req_data.get("side") or {}).get("pokemon") or []
        my_team_list = []
        bench = []
        my_fainted_count = 0
        for idx, p in enumerate(side_pokes):
            name = str(p.get("details") or "").split(",")[0].strip()
            cond = str(p.get("condition") or "100/100")
            hp_pct = self._parse_hp_percent(cond)
            if hp_pct <= 0:
                my_fainted_count += 1
            curr_hp, max_hp = self._parse_hp_raw(cond, 100)
            stats = p.get("stats") or {}
            spe = int(stats.get("spe") or 200)
            item = normalize_item_name(p.get("item") or "")
            ability = str(p.get("ability") or p.get("baseAbility") or "")
            clean = name.lower().replace("-mega", "")
            set_meta = packed_sets.get(clean_species_key(name)) or packed_sets.get(clean) or {}
            nature = set_meta.get("nature")
            evs = set_meta.get("evs")
            battle["my_team_roster"][clean] = {
                "name": name,
                "speed": spe,
                "item": item,
                "ability": ability,
                "nature": nature,
                "evs": evs,
                "max_hp": max_hp,
                "current_hp": curr_hp,
                "hp_percent": hp_pct,
                "moves": list(p.get("moves") or []),
            }
            my_team_list.append(
                {
                    "slot": idx + 1,
                    "name": name,
                    "hp_percent": hp_pct,
                    "active": bool(p.get("active")),
                    "item": item,
                    "speed": spe,
                }
            )
            if p.get("active"):
                battle["our_active"].update(
                    {
                        "name": name,
                        "hp_percent": hp_pct,
                        "current_hp": curr_hp,
                        "max_hp": max_hp,
                        "speed": spe,
                        "item": item,
                        "ability": ability,
                        "nature": nature,
                        "evs": evs,
                    }
                )
            elif hp_pct > 0:
                bench.append(
                    {
                        "slot": idx + 1,
                        "name": name,
                        "hp_percent": hp_pct,
                        "item": item,
                        "speed": spe,
                        "ability": ability,
                        "nature": nature,
                        "evs": evs,
                        "moves": list(p.get("moves") or []),
                    }
                )
        battle["my_team_list"] = my_team_list
        battle["my_fainted_count"] = my_fainted_count

        # 1. Team Preview (Lead selection)
        if req_data.get("teamPreview"):
            my_preview = [
                {"slot": idx + 1, "name": str(p.get("details") or "").split(",")[0].strip(), "moves": p.get("moves") or []}
                for idx, p in enumerate(side_pokes)
            ]
            opp_names = list(battle.get("opp_team", {}).keys())
            best_slot, best_name, reason = 1, (my_preview[0]["name"] if my_preview else ""), "默认首发"
            if self._engine and self._engine.lead_selector:
                best_slot, best_name, reason, _ = await asyncio.to_thread(
                    self._engine.lead_selector.choose_best_lead,
                    my_preview,
                    opp_names,
                    opp_username=battle.get("opp_username", "opponent"),
                )
            # Weather archetype discipline: NEVER lead a weather sweeper (e.g. Swampert-Mega / Barraskewda)
            # before weather is up when our weather setter (Pelipper / Torkoal) is right there!
            w_syn = detect_team_weather_synergy(my_preview, {})
            w_arch = w_syn["archetype"]
            if w_arch and is_weather_sweeper(best_name, w_arch):
                setter_entry = next(
                    (p for p in my_preview if is_weather_setter(p["name"], w_arch)),
                    None,
                )
                if setter_entry is not None:
                    best_slot = int(setter_entry["slot"])
                    best_name = str(setter_entry["name"])
                    reason = f"{w_arch}队体系优先首发天气手 {best_name} 开启天气，避免核手无天气白吃伤害"
            battle["last_eval"] = {
                "best_action": f"team {best_slot}",
                "best_label": f"首发 {best_name}",
                "reasoning": reason,
                "top_candidates": [
                    {"name": f"首发 {best_name}", "action": f"team {best_slot}", "score": 100.0, "tag": "智能首发", "damage_range": "-", "desc": reason}
                ],
                "predicted_opponent": {},
            }
            self._append_log("decision", f"首发建议：{best_name}（{reason}）")
            spoke_first = await self._emit_commentary(
                {
                    "event_type": "lead",
                    "priority": "high",
                    "mode": self._mode,
                    "ladder_control": self._ladder_control_mode,
                    "room": room,
                    "turn": 0,
                    "facts": f"开局首发选择：{best_name}。对手阵容有 {', '.join(opp_names[:6]) or '未知'}。选择理由：{reason}",
                    "emotion_hint": "confident",
                },
                wait_if_local=True,
            )
            await self._dispatch_action(
                room, f"/team {best_slot}", label=f"首发 {best_name}", already_waited_speech=spoke_first
            )
            return

        # 2. Smart ForceSwitch (upgraded from blind first-alive pick!)
        if req_data.get("forceSwitch"):
            if not bench:
                return
            best_choice = await asyncio.to_thread(self._choose_smart_force_switch, battle, bench)
            slot = best_choice["slot"]
            battle["last_eval"] = {
                "best_action": f"switch {slot}",
                "best_label": f"救场上场 {best_choice['name']}",
                "reasoning": best_choice["reason"],
                "top_candidates": best_choice["candidates"][:4],
                "predicted_opponent": {},
            }
            self._append_log("decision", f"换人上场：{best_choice['name']}（{best_choice['reason']}）")
            spoke_first = await self._emit_commentary(
                {
                    "event_type": "force_switch",
                    "priority": "high",
                    "mode": self._mode,
                    "ladder_control": self._ladder_control_mode,
                    "room": room,
                    "turn": battle["turn_number"],
                    "facts": f"前场倒下或中转后，决定派 {best_choice['name']} 登场面对对手 {battle['opp_active']['name']}。原因：{best_choice['reason']}",
                    "emotion_hint": "serious",
                },
                wait_if_local=True,
            )
            battle["last_action_type"] = "switch"
            await self._dispatch_action(
                room,
                f"/choose switch {slot}",
                label=f"换入 {best_choice['name']}",
                already_waited_speech=spoke_first,
            )
            return

        # 3. Normal battle turn
        if req_data.get("wait"):
            return
        active_list = req_data.get("active") or []
        if not active_list:
            return
        active_data = active_list[0] or {}
        moves_raw = active_data.get("moves") or []
        moves = [str(m.get("move") or "") for m in moves_raw]
        disabled_moves = [str(m.get("move") or "") for m in moves_raw if m.get("disabled")]
        can_mega = bool(active_data.get("canMegaEvo"))
        is_trapped = bool(active_data.get("trapped"))
        battle["our_active"]["moves"] = moves
        # If trapped (e.g. Heatran Magma Storm / Shadow Tag / Arena Trap), switching is illegal!
        available_bench = [] if is_trapped else bench

        opp_active = dict(battle.get("opp_active") or {"name": "Unknown", "hp_percent": 100})
        opp_name_cur = opp_active["name"]
        opp_revealed_ab = (
            battle.get("opp_revealed_abilities", {}).get(opp_name_cur)
            or opp_active.get("ability")
            or get_mega_ability(opp_name_cur)
        )
        opp_revealed_it = battle.get("opp_revealed_items", {}).get(opp_name_cur) or opp_active.get("item")
        opp_turns_on_field = max(
            0, int(battle.get("turn_number", 0)) - int(battle.get("opp_switched_in_turn", 0)) - 1
        )
        my_turns_on_field = max(
            0, int(battle.get("turn_number", 0)) - int(battle.get("my_switched_in_turn", 0)) - 1
        )
        opp_bench = [
            {"name": n, "hp_percent": hp}
            for n, hp in (battle.get("opp_team") or {}).items()
            if n != opp_name_cur and hp > 0
        ]
        recent_acts = list(battle.get("recent_action_types") or [])
        recent_switches = sum(1 for a in recent_acts[-4:] if a == "switch")
        opp_inf_cur = battle.get("opp_inferred", {}).get(opp_name_cur) or {}
        opp_confirmed_choice_locked = bool(
            opp_inf_cur.get("choice_locked_move")
            and opp_name_cur.lower() not in (battle.get("opp_non_choice_mons") or [])
            and str(opp_inf_cur.get("item") or "").lower().startswith("choice ")
        )
        bot_state = {
            "room": room,
            "my_active": {
                "name": battle["our_active"]["name"],
                "hp_percent": battle["our_active"]["hp_percent"],
                "moves": moves,
                "disabled_moves": disabled_moves,
                "speed": battle["our_active"].get("speed", 200),
                "item": battle["our_active"].get("item") or None,
                "ability": battle["our_active"].get("ability") or None,
                "nature": battle["our_active"].get("nature"),
                "evs": battle["our_active"].get("evs"),
                "boosts": dict(battle["boosts"]["my_active"]),
                "status": battle["status"]["my_active"],
            },
            "opp_active": {
                "name": opp_name_cur,
                "hp_percent": opp_active.get("hp_percent", 100),
                "ability": opp_revealed_ab,
                "item": opp_revealed_it,
                "boosts": dict(battle["boosts"]["opp_active"]),
                "status": battle["status"]["opp_active"],
            },
            "opp_bench": opp_bench,
            "opp_team_all": list((battle.get("opp_team") or {}).keys()),
            "my_bench": available_bench,
            "full_my_bench": bench,
            "is_trapped": is_trapped,
            "my_fainted_count": int(battle.get("my_fainted_count", 0)),
            "opp_revealed_moves": list(battle.get("opp_revealed_moves", {}).get(opp_name_cur) or []),
            "opp_revealed_ability": opp_revealed_ab,
            "opp_revealed_item": opp_revealed_it,
            "opp_turns_on_field": opp_turns_on_field,
            "my_turns_on_field": my_turns_on_field,
            "field": dict(battle.get("field") or {}),
            "my_side_conditions": dict(battle.get("my_side_conditions") or {}),
            "opp_side_conditions": dict(battle.get("opp_side_conditions") or {}),
            "my_boosts": dict(battle["boosts"]["my_active"]),
            "opp_boosts": dict(battle["boosts"]["opp_active"]),
            "my_status": battle["status"]["my_active"],
            "opp_status": battle["status"]["opp_active"],
            "opp_has_mega_evolved": bool(battle.get("opp_has_mega_evolved")),
            "last_action_type": battle.get("last_action_type", ""),
            "recent_switches": recent_switches,
            "opp_confirmed_choice_locked": opp_confirmed_choice_locked,
            "turn_number": int(battle.get("turn_number") or 1),
            "use_neural_policy": self.is_neural_enabled(),
            "neural_policy_weight": float(self._cfg("neural_policy_weight", 48) or 48),
        }

        eval_res = await asyncio.to_thread(self._evaluate_turn_with_state_injection, bot_state)
        best_action = str(eval_res.get("best_action") or "move 1")
        win_rate = float(eval_res.get("win_rate", 50.0) or 50.0)
        prev_wr = float(battle.get("win_rate", 50.0) or 50.0)
        battle["prev_win_rate"] = prev_wr
        battle["win_rate"] = win_rate
        battle["win_rate_history"].append({"turn": battle["turn_number"], "win_rate": round(win_rate, 1)})
        if len(battle["win_rate_history"]) > 30:
            battle["win_rate_history"] = battle["win_rate_history"][-30:]

        top_cands = list(eval_res.get("all_candidates") or eval_res.get("top_candidates") or [])[:4]
        best_cand = top_cands[0] if top_cands else {}
        battle["last_eval"] = {
            "best_action": best_action,
            "best_label": str(best_cand.get("name") or best_action),
            "best_tag": str(best_cand.get("tag") or ""),
            "reasoning": str(eval_res.get("reasoning") or ""),
            "win_rate": round(win_rate, 1),
            "top_candidates": [
                {
                    "name": c.get("name", ""),
                    "action": c.get("action", ""),
                    "score": round(float(c.get("score", 0.0)), 1),
                    "damage_range": c.get("damage_range", ""),
                    "ko_chance": c.get("ko_chance") or "",
                    "tag": c.get("tag", ""),
                    "desc": c.get("desc", ""),
                    "prediction_note": c.get("prediction_note", ""),
                    "faster": c.get("faster"),
                    "neural_prob": c.get("neural_prob"),
                }
                for c in top_cands
            ],
            "predicted_opponent": eval_res.get("predicted_opponent") or {},
        }
        battle["speed_summary"] = self._build_speed_summary(battle, eval_res)

        best_tag = str(best_cand.get("tag") or "")
        wr_delta = abs(win_rate - prev_wr)
        is_key_turn = (
            wr_delta >= 12.0
            or any(
                kw in best_tag
                for kw in ("收割", "斩杀", "垫刀", "冷笑话", "保核", "先读", "反杀", "暴毙", "完封")
            )
            or battle["turn_number"] <= 1
        )
        self._append_log(
            "decision",
            f"T{battle['turn_number']} {battle['our_active']['name']} vs {opp_active['name']} -> {best_cand.get('name', best_action)} [{best_tag}] (胜率 {win_rate:.0f}%)",
        )
        spoke_first = await self._emit_commentary(
            {
                "event_type": "key_turn" if is_key_turn else "turn",
                "priority": "high" if is_key_turn else "normal",
                "mode": self._mode,
                "ladder_control": self._ladder_control_mode,
                "room": room,
                "turn": battle["turn_number"],
                "win_rate": round(win_rate, 1),
                "win_rate_delta": round(win_rate - prev_wr, 1),
                "our_active": battle["our_active"]["name"],
                "our_hp": battle["our_active"]["hp_percent"],
                "opp_active": opp_active["name"],
                "opp_hp": opp_active.get("hp_percent", 100),
                "best_move": best_cand.get("name", best_action),
                "best_tag": best_tag,
                "reasoning": eval_res.get("reasoning", ""),
                "top_candidates": battle["last_eval"]["top_candidates"][:3],
                "emotion_hint": (eval_res.get("live2d") or {}).get("emotion", "calm"),
                "facts": (
                    f"第 {battle['turn_number']} 回合，我方 {battle['our_active']['name']}(HP {battle['our_active']['hp_percent']}%) "
                    f"对阵对手 {opp_active['name']}(HP {opp_active.get('hp_percent', 100)}%)。"
                    f"最优选择：{best_cand.get('name', best_action)}（标签：{best_tag}，伤害：{best_cand.get('damage_range', '-')}）。"
                    f"战术思路：{eval_res.get('reasoning', '')}。当前估计胜率 {win_rate:.0f}%。"
                ),
            },
            wait_if_local=True,
        )

        battle["turn_decisions"].append(
            {
                "turn": battle["turn_number"],
                "our_active": battle["our_active"]["name"],
                "our_hp": battle["our_active"]["hp_percent"],
                "opp_active": opp_active["name"],
                "opp_hp": opp_active.get("hp_percent", 100),
                "chosen": best_cand.get("name", best_action),
                "action": best_action,
                "tag": best_tag,
                "win_rate": round(win_rate, 1),
                "top3": [
                    {"name": c.get("name"), "score": c.get("score"), "tag": c.get("tag"), "damage": c.get("damage_range")}
                    for c in battle["last_eval"]["top_candidates"][:3]
                ],
            }
        )

        if best_action.startswith("switch"):
            battle["last_action_type"] = "switch"
            battle["recent_action_types"] = (list(battle.get("recent_action_types") or []) + ["switch"])[-6:]
            wire = f"/choose {best_action}"
        else:
            battle["last_action_type"] = "move"
            battle["recent_action_types"] = (list(battle.get("recent_action_types") or []) + ["move"])[-6:]
            move_num = best_action.replace("move ", "").strip()
            mega_suffix = " mega" if can_mega else ""
            wire = f"/choose move {move_num}{mega_suffix}"

        await self._dispatch_action(
            room,
            wire,
            label=str(best_cand.get("name") or best_action),
            already_waited_speech=spoke_first,
        )

    def _evaluate_turn_with_state_injection(self, bot_state: Dict[str, Any]) -> Dict[str, Any]:
        """Run enhanced tactical evaluator with Mega ability, EV/Nature, Supreme Overlord, and smart status scoring."""
        if self._engine is None or self._engine.brain is None:
            return {
                "best_action": "move 1",
                "reasoning": "引擎未初始化",
                "win_rate": 50.0,
                "top_candidates": [],
                "live2d": {"emotion": "calm", "draft_speech": ""},
            }
        try:
            return evaluate_turn_enhanced(self._engine, bot_state)
        except Exception as exc:
            logger.warning(f"[pokemon_battle] 增强战术评估异常，回退基础引擎: {exc}")
            return self._engine.brain.evaluate_turn(bot_state)

    def _choose_smart_force_switch(self, battle: Dict[str, Any], bench: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Score surviving bench Pokemon by hazard survival, defensive matchup, and revenge-kill threat."""
        opp_active = battle.get("opp_active") or {"name": "Unknown", "hp_percent": 100}
        field = battle.get("field") or {}
        my_hazards = battle.get("my_side_conditions") or {}
        opp_hazards = battle.get("opp_side_conditions") or {}
        opp_bench = [
            {"name": n, "hp_percent": hp}
            for n, hp in (battle.get("opp_team") or {}).items()
            if n != opp_active["name"] and hp > 0
        ]

        scored: List[Dict[str, Any]] = []
        brain = self._engine.brain if self._engine else None
        calc = self._engine.calc if self._engine else None
        haz = self._engine.hazard_manager if self._engine else None

        opp_profile = (
            brain.predict_opponent_profile(opp_active["name"], room=battle.get("room"))
            if brain is not None
            else {"likely_moves": ["Tackle"], "likely_item": None, "likely_ability": None}
        )
        opp_eff_ability = (
            get_mega_ability(opp_active["name"])
            or battle.get("opp_revealed_abilities", {}).get(opp_active["name"])
            or opp_profile.get("likely_ability")
        )
        opp_eff_item = "Mega Stone" if get_mega_ability(opp_active["name"]) else opp_profile.get("likely_item")
        opp_moves = list(opp_profile.get("likely_moves") or ["Tackle"])[:4]
        w_syn = detect_team_weather_synergy(bench, field)
        w_arch = w_syn["archetype"]

        for poke in bench:
            slot = int(poke["slot"])
            name = str(poke["name"])
            hp = float(poke.get("hp_percent", 100))
            hazard_dmg = (
                float(haz.calculate_total_hazard_damage(name, my_hazards, item=poke.get("item")))
                if haz is not None
                else 0.0
            )
            remain = hp - hazard_dmg
            if remain <= 0:
                scored.append(
                    {
                        "slot": slot,
                        "name": name,
                        "action": f"switch {slot}",
                        "score": -999.0,
                        "damage_range": f"钉损 {hazard_dmg:.0f}% 猝死",
                        "tag": "踩钉猝死",
                        "desc": f"入场踩钉 {hazard_dmg:.0f}% 会直接倒下",
                    }
                )
                continue

            max_in = 0.0
            if calc is not None:
                for om in opp_moves:
                    res = calc.calculate(
                        attacker={
                            "name": opp_active["name"],
                            "item": opp_eff_item,
                            "ability": opp_eff_ability,
                            "boosts": battle["boosts"]["opp_active"],
                            "status": battle["status"]["opp_active"],
                        },
                        defender=poke,
                        move=om,
                        field=field,
                    )
                    if res and res.get("success"):
                        max_in = max(max_in, float(res.get("max_percent", 0.0)))

            best_out = 0.0
            best_move = ""
            if calc is not None:
                for mm in list(poke.get("moves") or [])[:4]:
                    res = calc.calculate(
                        attacker=poke,
                        defender={
                            "name": opp_active["name"],
                            "item": opp_profile.get("likely_item"),
                            "ability": opp_profile.get("likely_ability"),
                            "boosts": battle["boosts"]["opp_active"],
                        },
                        move=mm,
                        field=field,
                    )
                    if res and res.get("success") and res.get("category") != "Status":
                        mx = float(res.get("max_percent", 0.0))
                        if mx > best_out:
                            best_out = mx
                            best_move = mm

            opp_hp = float(opp_active.get("hp_percent", 100))
            val = (
                brain.evaluate_pokemon_strategic_value(poke, opp_bench, opp_hazards)
                if brain is not None
                else 0.5
            )
            score = 60.0 + min(best_out, 110.0) * 0.7 - max_in * 0.85 - hazard_dmg * 0.8
            tag = "稳健接场"
            if best_out >= opp_hp and max_in < remain:
                score += 65.0
                tag = "反杀接场"
            elif max_in == 0:
                score += 40.0
                tag = "免疫完封"
            elif max_in >= remain:
                score -= 55.0 + val * 30.0
                tag = "易被收割"

            # Weather archetype forceSwitch discipline: restart Rain/Sun before throwing Swampert-Mega in!
            if w_arch and not w_syn["weather_active"] and w_syn["setter_alive"] and w_syn["sweeper_alive"]:
                if is_weather_setter(name, w_arch) and max_in < remain * 0.85:
                    score += 42.0
                    tag = f"重启{w_arch}天气"
                elif is_weather_sweeper(name, w_arch) and not (best_out >= opp_hp and max_in < 35.0):
                    score -= 38.0
                    tag = f"无{w_arch}保护大核"

            desc = f"入场剩 {remain:.0f}% HP，最高承伤 {max_in:.0f}%，反打 {best_move or '攻击'} 约 {best_out:.0f}%"
            scored.append(
                {
                    "slot": slot,
                    "name": name,
                    "action": f"switch {slot}",
                    "score": round(score, 1),
                    "damage_range": f"反打 {best_out:.0f}% / 承伤 {max_in:.0f}%",
                    "tag": tag,
                    "desc": desc,
                }
            )

        scored.sort(key=lambda item: item["score"], reverse=True)
        winner = scored[0]
        return {
            "slot": winner["slot"],
            "name": winner["name"],
            "reason": winner["desc"],
            "candidates": scored,
        }

    async def _handle_invalid_choice_recovery(self, room: str, err_text: str) -> None:
        """Auto-recover from Showdown [Invalid choice] errors (e.g. trapped by Magma Storm) so battle never hangs."""
        battle = self.get_battle(room)
        self._append_log("warn", f"Showdown 指令提示：{err_text}")
        if "[invalid choice]" not in err_text.lower():
            return
        if self._mode == "ladder" and self._ladder_control_mode == "copilot":
            return
        retries = int(battle.get("error_retries") or 0)
        if retries >= 3:
            logger.warning(f"[pokemon_battle] {room} 连续恢复失败，发送 /choose default 防止卡死")
            await self._send_raw(f"{room}|/choose default")
            return
        battle["error_retries"] = retries + 1
        req_data = battle.get("last_req_data") or {}
        err_l = err_text.lower()

        # Case 1: forceSwitch or need to switch
        if req_data.get("forceSwitch") or "need to switch" in err_l:
            side_pokes = (req_data.get("side") or {}).get("pokemon") or []
            for idx, p in enumerate(side_pokes):
                if not p.get("active") and self._parse_hp_percent(str(p.get("condition") or "")) > 0:
                    self._append_log("action", f"自动纠错防卡死：改派槽位 {idx + 1} 上场")
                    await self._send_raw(f"{room}|/choose switch {idx + 1}")
                    return
            await self._send_raw(f"{room}|/choose default")
            return

        # Case 2: trapped / can't switch / can't mega / disabled move -> pick best legal move
        active_list = req_data.get("active") or []
        moves_raw = (active_list[0] or {}).get("moves") or [] if active_list else []
        legal_indices = [i + 1 for i, m in enumerate(moves_raw) if not m.get("disabled")]

        # Prefer highest-scoring legal move from last_eval
        last_cands = (battle.get("last_eval") or {}).get("top_candidates") or []
        chosen_move_idx = None
        for cand in last_cands:
            act = str(cand.get("action") or "")
            if act.startswith("move "):
                num_s = act.replace("move ", "").strip()
                if num_s.isdigit() and int(num_s) in legal_indices:
                    chosen_move_idx = int(num_s)
                    break
        if chosen_move_idx is None and legal_indices:
            chosen_move_idx = legal_indices[0]

        if chosen_move_idx is not None:
            self._append_log("action", f"检测到被锁场/无效指令，自动改出合法招式 move {chosen_move_idx} 防卡死")
            await self._send_raw(f"{room}|/choose move {chosen_move_idx}")
        else:
            await self._send_raw(f"{room}|/choose default")

    def _save_battle_replay_sync(self, battle: Dict[str, Any], winner: str) -> None:
        """Persist turn-by-turn replay + AI scoring table inside plugins/pokemon_battle/replays/."""
        try:
            replay_dir = Path(__file__).resolve().parent / "replays"
            replay_dir.mkdir(parents=True, exist_ok=True)
            ts = time.strftime("%Y%m%d_%H%M%S")
            room_safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(battle.get("room") or "battle"))
            out_path = replay_dir / f"{ts}_{room_safe}.json"
            payload = {
                "room": battle.get("room"),
                "mode": battle.get("mode"),
                "my_team_name": battle.get("my_team_name"),
                "opp_username": battle.get("opp_username"),
                "winner": winner,
                "turns": battle.get("turn_number", 0),
                "turn_decisions": battle.get("turn_decisions", []),
                "replay_lines": battle.get("replay_lines", []),
            }
            out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            # Keep latest 30 replays only
            files = sorted(replay_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in files[30:]:
                try:
                    old.unlink()
                except Exception:
                    pass
        except Exception as exc:
            logger.debug(f"[pokemon_battle] 保存战报记录跳过: {exc}")

    def _build_speed_summary(self, battle: Dict[str, Any], eval_res: Dict[str, Any]) -> Dict[str, Any]:
        spd_detail = eval_res.get("speed_detail") or {}
        our_spe = int(spd_detail.get("our_speed") or battle["our_active"].get("speed", 200))
        opp_spe = spd_detail.get("opp_speed")
        top = (eval_res.get("top_candidates") or [{}])[0]
        faster = spd_detail.get("our_faster") if "our_faster" in spd_detail else top.get("faster")
        opp_pred = eval_res.get("predicted_opponent") or {}
        opp_name = spd_detail.get("opp_form") or battle["opp_active"]["name"]
        opp_inf = battle.get("opp_inferred", {}).get(battle["opp_active"]["name"], {})
        opp_ab_cn = (
            spd_detail.get("opp_ability_cn")
            or opp_pred.get("likely_ability_cn")
            or opp_inf.get("ability_cn")
            or ""
        )
        return {
            "our_name": battle["our_active"]["name"],
            "our_speed": our_spe,
            "opp_name": opp_name,
            "opp_speed": opp_spe,
            "opp_ability_cn": opp_ab_cn,
            "opp_is_scarf": bool(opp_inf.get("is_scarf") or str(opp_pred.get("likely_item") or "").lower() == "choice scarf"),
            "our_faster": faster,
            "trick_room": bool(battle["field"].get("trickroom")),
        }

    async def _dispatch_action(
        self,
        room: str,
        wire_cmd: str,
        *,
        label: str,
        already_waited_speech: bool = False,
    ) -> None:
        # In ladder copilot mode: NEVER send battle actions automatically!
        if self._mode == "ladder" and self._ladder_control_mode == "copilot":
            return

        if self._mode == "local":
            await asyncio.sleep(0.25 if already_waited_speech else 0.9)
            await self._send_raw(f"{room}|{wire_cmd}")
            return

        # Ladder auto mode: human-paced buffer with live countdown & WebUI skip/cancel
        dmin = max(1.0, float(self._cfg("ladder_delay_min_sec", 5) or 5))
        dmax = max(dmin, float(self._cfg("ladder_delay_max_sec", 8) or 8))
        delay = round(random.uniform(dmin, dmax), 1)

        with self._lock:
            self._cancel_pending_action_sync()
            self._pending_cancel_flag = False
            skip_ev = asyncio.Event()
            self._pending_skip_event = skip_ev

        async def _countdown_and_send() -> None:
            battle = self.get_battle(room)
            end_at = time.time() + delay
            try:
                while True:
                    remain = max(0.0, end_at - time.time())
                    battle["pending_action"] = {
                        "label": label,
                        "wire_cmd": wire_cmd,
                        "remaining_sec": round(remain, 1),
                        "total_sec": delay,
                    }
                    await self._broadcast_snapshot()
                    if remain <= 0.05 or skip_ev.is_set():
                        break
                    try:
                        await asyncio.wait_for(skip_ev.wait(), timeout=0.35)
                    except asyncio.TimeoutError:
                        pass
                if self._pending_cancel_flag or self._ladder_control_mode != "auto":
                    return
                await self._send_raw(f"{room}|{wire_cmd}")
                self._append_log("action", f"自动托管已执行：{label}")
            except asyncio.CancelledError:
                pass
            finally:
                battle["pending_action"] = None
                self._pending_skip_event = None
                await self._broadcast_snapshot()

        self._pending_action_task = asyncio.create_task(_countdown_and_send())

    async def _emit_commentary(
        self,
        payload: Dict[str, Any],
        *,
        wait_if_local: bool = False,
    ) -> bool:
        if callable(self._on_commentary_event):
            want_wait = (
                bool(wait_if_local)
                and self._mode == "local"
                and bool(self._cfg("wait_speech_before_move", True))
            )
            try:
                if want_wait:
                    try:
                        res = await self._on_commentary_event(payload, wait_until_spoken=True)
                        return bool(res)
                    except TypeError:
                        # Fallback for 1-arg test callbacks
                        res = await self._on_commentary_event(payload)
                        return bool(res)
                res = await self._on_commentary_event(payload)
                return bool(res)
            except Exception as exc:
                logger.warning(f"[pokemon_battle] 解说触发异常: {exc}")
        return False

    # ------------------------------------------------------------------
    # Public Snapshots & Chat Context Block
    # ------------------------------------------------------------------
    @staticmethod
    def _get_neural_status() -> tuple[bool, Dict[str, Any]]:
        try:
            from .pokemon_ai_engine.ml.inference import get_neural_advisor

            adv = get_neural_advisor()
            return bool(adv.is_available), adv.metrics
        except Exception:
            return False, {}

    def get_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            battle = self._battles.get(self._active_room) if self._active_room else None
            battle_copy = json.loads(json.dumps(battle, ensure_ascii=False)) if battle else None
            cur_team = (
                dict(self._teams[self._current_team_index])
                if self._teams and self._current_team_index < len(self._teams)
                else DEFAULT_FALLBACK_TEAM
            )
            return {
                "mode": self._mode,
                "ladder_control_mode": self._ladder_control_mode,
                "connection_state": self._connection_state,
                "last_error": self._last_error,
                "username": self._username,
                "local_server_port": self.local_server_port(),
                "local_client_port": self.local_client_port(),
                "local_client_url": f"http://127.0.0.1:{self.local_client_port()}/",
                "room_chat_muted": True,
                "neural_enabled": self.is_neural_enabled(),
                "neural_model_ready": self._get_neural_status()[0],
                "neural_metrics": self._get_neural_status()[1],
                "teams": [{"index": i, "name": t["name"], "members": t.get("members", [])} for i, t in enumerate(self._teams)],
                "current_team_index": self._current_team_index,
                "current_team_name": cur_team.get("name", ""),
                "active_room": self._active_room,
                "battle": battle_copy,
                "commentary_log": list(self._commentary_log[-25:]),
                "event_log": list(self._event_log[-30:]),
                "updated_at": self._updated_at,
            }

    def build_context_block(self, max_age_sec: float = 180.0) -> str:
        """Compact real-time battle context silently injected into main chat brain."""
        with self._lock:
            if self._mode == "idle" or not self._active_room:
                return ""
            if self._updated_at and (time.time() - self._updated_at) > max_age_sec:
                return ""
            battle = self._battles.get(self._active_room)
            if not battle:
                return ""
            our = battle.get("our_active") or {}
            opp = battle.get("opp_active") or {}
            last_eval = battle.get("last_eval") or {}
            top_cands = list(last_eval.get("top_candidates") or [])[:3]
            inferred_bits = []
            for pname, info in (battle.get("opp_inferred") or {}).items():
                bits = [
                    v
                    for v in (
                        info.get("ability_cn") or info.get("ability"),
                        info.get("item"),
                        "围巾" if info.get("is_scarf") else "",
                        info.get("choice_locked_move"),
                    )
                    if v
                ]
                if bits:
                    inferred_bits.append(f"{pname}({'/'.join(bits)})")
            mode_zh = "本地1v1对战(你是Master对手)" if self._mode == "local" else f"官服天梯副驾驶({self._ladder_control_mode})"
            cand_str = "；".join(
                f"{c.get('name')}({c.get('tag')}, 伤{c.get('damage_range')}, 分{c.get('score')})"
                for c in top_cands
            )
            lines = [
                f"[当前宝可梦对战实时状态 | 模式：{mode_zh} | 第{battle.get('turn_number', 0)}回合 | 胜率约{battle.get('win_rate', 50):.0f}%]",
                f"- 场上对位：我方 {our.get('name')}({our.get('hp_percent')}%) vs 对手 {opp.get('name')}({opp.get('hp_percent')}%)",
            ]
            if last_eval.get("best_label"):
                lines.append(f"- 当前决策：{last_eval.get('best_label')} — {last_eval.get('reasoning')}")
            if cand_str:
                lines.append(f"- 候选方案：{cand_str}")
            if inferred_bits:
                lines.append(f"- 反推情报：{', '.join(inferred_bits)}")
            if battle.get("finished"):
                lines.append(f"- 战果：已结束，获胜者 {battle.get('winner')}")
            return "\n".join(lines)

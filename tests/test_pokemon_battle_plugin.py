import asyncio
import json
import os
import socket
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import aiohttp
import pytest

from modules.plugin_model_gateway import PluginModelCallResult
from plugins.pokemon_battle.bridge import (
    PokemonBattleBridge,
    is_allowed_showdown_wire_message,
)
from plugins.pokemon_battle.commentator import PokemonLive2DCommentator
from plugins.pokemon_battle.plugin import Plugin, latest_pokemon_battle_context_block
from plugins.pokemon_battle.webui import PokemonBattleWebUI


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_wire_guard_blocks_all_room_chat_messages():
    # Allowed protocol commands
    assert is_allowed_showdown_wire_message("|/trn ren,0,;") is True
    assert is_allowed_showdown_wire_message("|/utm Scizor||||||") is True
    assert is_allowed_showdown_wire_message("|/accept sakiko") is True
    assert is_allowed_showdown_wire_message("battle-gen9nationaldex-1|/team 2") is True
    assert is_allowed_showdown_wire_message("battle-gen9nationaldex-1|/choose move 1 mega") is True
    assert is_allowed_showdown_wire_message("battle-gen9nationaldex-1|/choose switch 3") is True

    # Strictly blocked room chats & unsafe commands
    assert is_allowed_showdown_wire_message("battle-gen9nationaldex-1|GG! 感谢对决") is False
    assert is_allowed_showdown_wire_message("battle-gen9nationaldex-1|🎙️ [ren Live2D]: 你好") is False
    assert is_allowed_showdown_wire_message("battle-gen9nationaldex-1|/me laughs") is False
    assert is_allowed_showdown_wire_message("battle-gen9nationaldex-1|/choose move 1\nhello") is False
    assert is_allowed_showdown_wire_message("hello world") is False


@pytest.mark.asyncio
async def test_bridge_send_raw_never_emits_room_chat():
    sent = []
    bridge = PokemonBattleBridge(settings_getter=lambda: {})

    async def fake_send(msg: str):
        sent.append(msg)

    bridge._custom_ws_sender = fake_send

    ok_chat = await bridge._send_raw("battle-gen9nationaldex-9|你好呀")
    ok_move = await bridge._send_raw("battle-gen9nationaldex-9|/choose move 2")
    assert ok_chat is False
    assert ok_move is True
    assert sent == ["battle-gen9nationaldex-9|/choose move 2"]


@pytest.mark.asyncio
async def test_ladder_copilot_mode_never_sends_battle_actions():
    sent = []
    commentary_events = []

    async def on_comm(ev):
        commentary_events.append(ev)

    bridge = PokemonBattleBridge(settings_getter=lambda: {}, on_commentary_event=on_comm)
    bridge._mode = "ladder"
    bridge._ladder_control_mode = "copilot"

    async def fake_send(msg: str):
        sent.append(msg)

    bridge._custom_ws_sender = fake_send
    # Mock brain returning a valid decision
    fake_brain = SimpleNamespace(
        calc=SimpleNamespace(calculate=lambda *a, **k: {"success": False}),
        evaluate_turn=lambda state: {
            "best_action": "move 1",
            "reasoning": "铁武者先手月亮之力直接收割",
            "win_rate": 68.5,
            "top_candidates": [
                {
                    "name": "Moonblast",
                    "action": "move 1",
                    "score": 295.0,
                    "damage_range": "96% ~ 112%",
                    "ko_chance": "确定一击击杀",
                    "tag": "先手必定收割",
                    "desc": "Moonblast OHKO",
                    "faster": True,
                }
            ],
            "all_candidates": [
                {
                    "name": "Moonblast",
                    "action": "move 1",
                    "score": 295.0,
                    "damage_range": "96% ~ 112%",
                    "ko_chance": "确定一击击杀",
                    "tag": "先手必定收割",
                    "desc": "Moonblast OHKO",
                    "faster": True,
                }
            ],
            "predicted_opponent": {"name": "Roaring Moon", "likely_item": "Booster Energy"},
            "live2d": {"emotion": "confident", "draft_speech": "ignore"},
        },
    )
    bridge._engine = SimpleNamespace(
        brain=fake_brain,
        calc=fake_brain.calc,
        lead_selector=None,
        memory=None,
        inference=None,
        hazard_manager=None,
    )

    battle = bridge.get_battle("battle-gen9nationaldex-100")
    battle["opp_active"] = {"name": "Roaring Moon", "hp_percent": 80}
    battle["turn_number"] = 4

    req = {
        "rqid": 7,
        "active": [{"moves": [{"move": "Moonblast", "disabled": False}]}],
        "side": {
            "pokemon": [
                {
                    "details": "Iron Valiant",
                    "condition": "289/289",
                    "active": True,
                    "stats": {"spe": 364},
                    "item": "boosterenergy",
                    "moves": ["moonblast"],
                }
            ]
        },
    }
    await bridge.handle_battle_turn("battle-gen9nationaldex-100", req)

    # Copilot mode must NEVER send /choose or chat!
    assert sent == []
    assert len(commentary_events) == 1
    assert commentary_events[0]["event_type"] == "key_turn"
    assert commentary_events[0]["mode"] == "ladder"
    ctx_block = bridge.build_context_block()
    assert "Iron Valiant" in ctx_block
    assert "Roaring Moon" in ctx_block
    assert "Moonblast" in ctx_block


def test_smart_force_switch_avoids_hazard_ko_and_picks_counter():
    bridge = PokemonBattleBridge(settings_getter=lambda: {})

    class FakeHazard:
        @staticmethod
        def calculate_total_hazard_damage(name, side_conds, item=None):
            return 25.0 if name == "Charizard" else 6.0

    class FakeCalc:
        @staticmethod
        def calculate(attacker, defender, move, field=None, move_options=None):
            att = attacker.get("name", "")
            dfn = defender.get("name", "")
            if att == "Heatran" and dfn == "Scizor":
                return {"success": True, "category": "Special", "max_percent": 110.0}
            if att == "Heatran" and dfn == "Alomomola":
                return {"success": True, "category": "Special", "max_percent": 18.0}
            if att == "Alomomola" and dfn == "Heatran":
                return {"success": True, "category": "Special", "max_percent": 65.0}
            return {"success": True, "category": "Physical", "max_percent": 20.0}

    class FakeBrain:
        def predict_opponent_profile(self, name, room=None):
            return {"likely_moves": ["Magma Storm"], "likely_item": "Leftovers", "likely_ability": "Flash Fire"}

        def evaluate_pokemon_strategic_value(self, poke, opp_bench, opp_hazards):
            return 0.7 if poke["name"] == "Scizor" else 0.5

    bridge._engine = SimpleNamespace(
        brain=FakeBrain(),
        calc=FakeCalc(),
        hazard_manager=FakeHazard(),
    )
    battle = bridge.get_battle("battle-gen9nationaldex-200")
    battle["opp_active"] = {"name": "Heatran", "hp_percent": 60}
    battle["my_side_conditions"]["stealthrock"] = True

    bench = [
        {"slot": 2, "name": "Charizard", "hp_percent": 20, "item": "", "moves": ["Flamethrower"]},
        {"slot": 3, "name": "Scizor", "hp_percent": 100, "item": "Scizorite", "moves": ["Bullet Punch"]},
        {"slot": 4, "name": "Alomomola", "hp_percent": 90, "item": "Rocky Helmet", "moves": ["Scald"]},
    ]
    choice = bridge._choose_smart_force_switch(battle, bench)
    # Slot 2 dies to Stealth Rock, Slot 3 gets OHKO'd by Magma Storm -> must pick Slot 4 Alomomola!
    assert choice["slot"] == 4
    assert choice["name"] == "Alomomola"


@pytest.mark.asyncio
async def test_commentator_speaks_via_llm_to_live2d_only_and_throttles():
    presented = []
    chat_logs = []
    spoken_history = []

    class FakePresenter:
        async def present(self, text, emotion, *, interrupt=False, speak=True, show_bubble=True):
            presented.append((text, emotion, speak, show_bubble))

    class FakeEventBus:
        async def emit(self, topic, **kwargs):
            if topic == "chat.log":
                chat_logs.append(kwargs)

    class FakeGateway:
        def __init__(self):
            self.calls = 0

        async def invoke_text(self, messages, **kwargs):
            self.calls += 1
            return PluginModelCallResult(
                ok=True,
                text="[EMO:happy] 抓到你围巾啦，这一发直接拿下！",
                model_id="mock-chat",
            )

    fake_chat = SimpleNamespace(
        presenter=FakePresenter(),
        event_bus=FakeEventBus(),
        app=SimpleNamespace(dnd_mode=False),
    )
    gw = FakeGateway()
    comm = PokemonLive2DCommentator(
        settings_getter=lambda: {
            "commentary_enabled": {"default": True},
            "commentary_voice_enabled": {"default": True},
            "commentary_cooldown_sec": {"default": 15},
        },
        context_getter=lambda: {"chat_service": fake_chat},
        on_spoken=lambda text, emo, et, turn: spoken_history.append((text, emo, et, turn)),
        model_gateway=gw,
    )

    accepted = await comm.enqueue(
        {
            "event_type": "key_turn",
            "priority": "high",
            "mode": "local",
            "turn": 3,
            "facts": "先手斩杀对手",
            "emotion_hint": "confident",
        }
    )
    assert accepted is True
    await asyncio.sleep(0.08)

    assert gw.calls == 1
    assert len(presented) == 1
    assert presented[0][0] == "抓到你围巾啦，这一发直接拿下！"
    assert presented[0][1] == "happy"
    assert presented[0][2] is True
    assert len(chat_logs) == 1
    assert len(spoken_history) == 1

    # Immediate normal turn inside cooldown should be rejected
    accepted_normal = await comm.enqueue(
        {
            "event_type": "turn",
            "priority": "normal",
            "mode": "local",
            "turn": 4,
            "facts": "普通试探",
        }
    )
    assert accepted_normal is False
    await comm.stop()


@pytest.mark.asyncio
async def test_webui_http_and_websocket_endpoints():
    port = _free_port()
    bridge = PokemonBattleBridge(settings_getter=lambda: {})
    comm_state = {"enabled": True}
    webui = PokemonBattleWebUI(
        bridge,
        host="127.0.0.1",
        port=port,
        on_toggle_commentary=lambda v: comm_state.__setitem__("enabled", bool(v)) or comm_state["enabled"],
        commentary_enabled_getter=lambda: comm_state["enabled"],
    )
    await webui.start()
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"http://127.0.0.1:{port}/") as resp:
                assert resp.status == 200
                html = await resp.text()
                assert "宝可梦战术指挥台" in html
                assert "房间聊天 100% 静音" in html

            async with session.get(f"http://127.0.0.1:{port}/api/state") as resp:
                assert resp.status == 200
                data = await resp.json()
                assert data["mode"] == "idle"
                assert data["room_chat_muted"] is True

            async with session.post(
                f"http://127.0.0.1:{port}/api/ladder_mode",
                json={"mode": "auto"},
            ) as resp:
                data = await resp.json()
                assert data["ok"] is True
                assert data["mode"] == "auto"

            async with session.post(
                f"http://127.0.0.1:{port}/api/commentary_toggle",
                json={"enabled": False},
            ) as resp:
                data = await resp.json()
                assert data["ok"] is True
                assert data["commentary_enabled"] is False

            async with session.ws_connect(f"http://127.0.0.1:{port}/ws") as ws:
                msg = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                assert msg["ladder_control_mode"] == "auto"
                assert msg["room_chat_muted"] is True
    finally:
        await webui.stop()


def test_plugin_capabilities_and_editor_webui_link():
    plugin = Plugin()
    caps = plugin.get_capabilities()
    assert len(caps) == 1
    m_local = caps[0].match("帮我开一局宝可梦对战", {})
    assert m_local is not None and m_local.args["action"] == "local"
    m_ladder = caps[0].match("开启宝可梦天梯军师", {})
    assert m_ladder is not None and m_ladder.args["action"] == "ladder"
    m_ui = caps[0].match("打开宝可梦面板", {})
    assert m_ui is not None and m_ui.args["action"] == "webui"
    m_stop = caps[0].match("关闭宝可梦对战", {})
    assert m_stop is not None and m_stop.args["action"] == "stop"

    try:
        from PySide6 import QtWidgets
        from modules.gui.dialogs.plugin_manager import PluginEditorDialog
    except ImportError:
        return

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    # Verify config.json integrates seamlessly with redesigned PluginEditorDialog
    cfg_path = Path("plugins") / "pokemon_battle" / "config.json"
    if not cfg_path.exists():
        cfg_path = Path("pokemon_battle") / "config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    class _FakePM:
        def get_plugin_config(self, trigger):
            return json.loads(json.dumps(cfg))

        def get_plugin_config_schema(self, trigger):
            return {"fields": []}

        def is_plugin_enabled(self, trigger):
            return True

    dlg = PluginEditorDialog(plugin_manager=_FakePM(), trigger="pokemon_battle")
    field_type, link_edit = dlg.config_fields["status_ui_url"]
    assert field_type == "link"
    assert link_edit.text() == "http://127.0.0.1:18790/"
    dlg.close()
    _ = app
    assert latest_pokemon_battle_context_block() == ""


def _make_mock_tactics_engine(damage_table):
    """Build a lightweight fake engine compatible with evaluate_turn_enhanced."""

    class _FakeCalc:
        def calculate(self, attacker, defender, move, field=None, move_options=None):
            a_name = attacker["name"] if isinstance(attacker, dict) else str(attacker)
            d_name = defender["name"] if isinstance(defender, dict) else str(defender)
            mv = str(move)
            key = (a_name, d_name, mv)
            if key in damage_table:
                return dict(damage_table[key])
            # Fallback by move name
            if mv.lower().replace(" ", "").replace("-", "") in {
                "willowisp", "swordsdance", "stealthrock", "painsplit", "thunderwave", "toxic",
                "synthesis", "morningsun", "moonlight", "shoreup", "auroraveil", "spore",
                "sleeppowder", "yawn", "rest", "growth", "roost", "reflect", "lightscreen",
            }:
                return {"success": True, "category": "Status", "min_percent": 0.0, "max_percent": 0.0, "move_priority": 0}
            return {"success": True, "category": "Physical", "min_percent": 20.0, "max_percent": 25.0, "move_priority": 0}

        def get_info(self, species=None, move=None):
            base_map = {
                "Swampert": 60,
                "Swampert-Mega": 70,
                "Iron Valiant": 116,
                "Kingambit": 50,
                "Rotom-Wash": 86,
                "Gholdengo": 84,
                "Lopunny-Mega": 135,
            }
            return {"success": True, "base_speed": base_map.get(species, 100), "move_priority": 0}

    class _FakeLM:
        def predict_opponent_actions(self, my_name, opp_name, opp_bench):
            return {"stay": 0.85}

        def evaluate_action_expectimax(self, cand, my_active, opp_active, opp_bench, probs, field=None):
            return cand["score"], "常规对攻"

        def calculate_board_value(self, my_team, opp_team):
            return 55.0

    class _FakeBrain:
        def __init__(self):
            self.calc = _FakeCalc()
            self.learning_model = _FakeLM()
            self.weights = {"speed_advantage_bonus": 15.0, "ping_pong_switch_penalty": -60.0, "endgame_switch_penalty": -75.0}

        def predict_opponent_profile(self, opp_name, revealed_item=None, revealed_ability=None, room=None):
            moves_map = {
                "Swampert": ["Waterfall", "Earthquake", "Ice Punch", "Flip Turn"],
                "Swampert-Mega": ["Waterfall", "Earthquake", "Ice Punch", "Flip Turn"],
                "Iron Valiant": ["Close Combat", "Moonblast", "Knock Off", "Thunderbolt"],
                "Gholdengo": ["Shadow Ball", "Make It Rain", "Focus Blast", "Recover"],
            }
            return {
                "name": opp_name,
                "likely_item": revealed_item,
                "likely_ability": revealed_ability,
                "likely_moves": moves_map.get(opp_name, ["Earthquake"]),
                "is_scarf": False,
            }

        def evaluate_pokemon_strategic_value(self, poke, opp_bench, opp_sc, is_active=False):
            return 0.85 if "kingambit" in poke.get("name", "").lower() else 0.55

    class _FakeHaz:
        @staticmethod
        def calculate_total_hazard_damage(name, sc, item=None):
            return 0.0

        @staticmethod
        def check_sticky_web_slowdown(name, sc, item=None):
            return False

    class _FakeMega:
        @staticmethod
        def get_possible_forms(opp_name, has_mega):
            if "-mega" in opp_name.lower() or has_mega:
                return [opp_name]
            if opp_name.lower() == "swampert":
                return ["Swampert-Mega", "Swampert"]
            return [opp_name]

        @staticmethod
        def is_scrappy_active(name):
            return "lopunny" in name.lower()

    class _FakeInf:
        @staticmethod
        def calc_max_natural_speed(base_spe):
            return int(((2 * base_spe + 31 + 63) + 5) * 1.1)

    brain = _FakeBrain()
    return SimpleNamespace(
        brain=brain,
        calc=brain.calc,
        hazard_manager=_FakeHaz,
        mega_manager=_FakeMega,
        inference=_FakeInf,
    )


@pytest.mark.asyncio
async def test_mega_swampert_swift_swim_ability_and_rain_speed_awareness():
    from plugins.pokemon_battle.tactics import (
        compute_effective_speed,
        evaluate_turn_enhanced,
        get_mega_ability,
        resolve_mega_form,
    )

    assert get_mega_ability("Swampert-Mega") == "Swift Swim"
    assert resolve_mega_form("Charizard", "Charizardite Y") == "Charizard-Mega-Y"
    assert get_mega_ability("Charizard-Mega-Y") == "Drought"

    # Under Rain, Swampert-Mega (262 raw max Spe) with Swift Swim doubles to 524 (> Lopunny-Mega 405!)
    eff_rain = compute_effective_speed("Swampert-Mega", 262, field={"weather": "Rain"})
    assert eff_rain == 524

    # Verify protocol handling records Mega ability & preserves boosts on detailschange
    bridge = PokemonBattleBridge(settings_getter=lambda: {})
    bridge._mode = "local"
    bridge._username = "ren"
    room = "battle-gen9nationaldex-mega1"
    await bridge.handle_message(
        "\n".join(
            [
                f">{room}",
                "|player|p1|ren|1|",
                "|player|p2|admin|2|",
                "|switch|p2a: Swampert|Swampert, M|100/100",
                "|-weather|RainDance",
                "|-boost|p2a: Swampert|atk|1",
                "|-mega|p2a: Swampert|Swampert|Swampertite",
                "|detailschange|p2a: Swampert|Swampert-Mega, M",
            ]
        )
    )
    battle = bridge.get_battle(room)
    assert battle["opp_active"]["name"] == "Swampert-Mega"
    assert battle["opp_active"]["ability"] == "Swift Swim"
    assert "轻快" in battle["opp_active"]["ability_cn"]
    assert battle["opp_inferred"]["Swampert-Mega"]["ability"] == "Swift Swim"
    # detailschange must NOT wipe opponent boosts!
    assert battle["boosts"]["opp_active"]["atk"] == 1

    # Evaluator must recognize Swampert-Mega outspeeds Lopunny-Mega (405) under Rain!
    eng = _make_mock_tactics_engine(
        {
            ("Swampert-Mega", "Lopunny-Mega", "Waterfall"): {
                "success": True, "category": "Physical", "min_percent": 95.0, "max_percent": 112.0, "move_priority": 0
            },
            ("Lopunny-Mega", "Swampert-Mega", "High Jump Kick"): {
                "success": True, "category": "Physical", "min_percent": 65.0, "max_percent": 77.0, "move_priority": 0
            },
        }
    )
    res = evaluate_turn_enhanced(
        eng,
        {
            "room": room,
            "my_active": {
                "name": "Lopunny-Mega", "hp_percent": 100, "speed": 405,
                "moves": ["High Jump Kick"], "disabled_moves": [], "ability": "Scrappy", "item": "Lopunnite",
            },
            "opp_active": {"name": "Swampert-Mega", "hp_percent": 100, "ability": "Swift Swim"},
            "my_bench": [],
            "opp_bench": [],
            "field": {"weather": "Rain"},
            "my_side_conditions": {},
            "opp_side_conditions": {},
            "my_boosts": {},
            "opp_boosts": {},
            "opp_has_mega_evolved": True,
        },
    )
    assert res["speed_detail"]["opp_speed"] >= 500
    assert res["speed_detail"]["our_faster"] is False
    assert res["predicted_opponent"]["likely_ability"] == "Swift Swim"


def test_will_o_wisp_discipline_prefers_attack_over_redundant_or_bad_burn():
    from plugins.pokemon_battle.tactics import evaluate_turn_enhanced

    eng = _make_mock_tactics_engine(
        {
            # Case 1: Rotom-Wash vs already-burned Swampert-Mega (Hydro Pump does 52~62%)
            ("Rotom-Wash", "Swampert-Mega", "Hydro Pump"): {
                "success": True, "category": "Special", "min_percent": 52.0, "max_percent": 62.0, "move_priority": 0
            },
            ("Swampert-Mega", "Rotom-Wash", "Earthquake"): {
                "success": True, "category": "Physical", "min_percent": 0.0, "max_percent": 0.0, "is_immune": True, "move_priority": 0
            },
            ("Swampert-Mega", "Rotom-Wash", "Waterfall"): {
                "success": True, "category": "Physical", "min_percent": 18.0, "max_percent": 22.0, "move_priority": 0
            },
            # Case 2: Rotom-Wash vs Gholdengo (Good as Gold & Special attacker)
            ("Rotom-Wash", "Gholdengo", "Hydro Pump"): {
                "success": True, "category": "Special", "min_percent": 48.0, "max_percent": 57.0, "move_priority": 0
            },
            ("Gholdengo", "Rotom-Wash", "Shadow Ball"): {
                "success": True, "category": "Special", "min_percent": 42.0, "max_percent": 50.0, "move_priority": 0
            },
        }
    )

    # Already burned opponent -> Will-O-Wisp MUST be banned (-999) and Hydro Pump selected!
    res_burned = evaluate_turn_enhanced(
        eng,
        {
            "my_active": {
                "name": "Rotom-Wash", "hp_percent": 90, "speed": 222,
                "moves": ["Hydro Pump", "Will-O-Wisp", "Pain Split"], "disabled_moves": [], "ability": "Levitate",
            },
            "opp_active": {"name": "Swampert-Mega", "hp_percent": 80},
            "my_bench": [],
            "opp_bench": [],
            "opp_status": "brn",
            "opp_has_mega_evolved": True,
        },
    )
    assert res_burned["best_action"] == "move 1"  # Hydro Pump
    wisp_cand = next(c for c in res_burned["all_candidates"] if c["name"] == "Will-O-Wisp")
    assert wisp_cand["score"] == -999.0

    # Special attacker with Good as Gold -> Will-O-Wisp banned, picks Hydro Pump!
    res_ghold = evaluate_turn_enhanced(
        eng,
        {
            "my_active": {
                "name": "Rotom-Wash", "hp_percent": 100, "speed": 222,
                "moves": ["Hydro Pump", "Will-O-Wisp"], "disabled_moves": [], "ability": "Levitate",
            },
            "opp_active": {"name": "Gholdengo", "hp_percent": 100, "ability": "Good as Gold"},
            "my_bench": [],
            "opp_bench": [],
            "opp_revealed_ability": "Good as Gold",
        },
    )
    assert res_ghold["best_action"] == "move 1"  # Hydro Pump


def test_kingambit_sucker_punch_with_supreme_overlord_and_priority_rescue():
    from plugins.pokemon_battle.tactics import evaluate_turn_enhanced, parse_packed_team_sets

    # Verify packed team EV & Nature parsing
    packed = "Kingambit||BlackGlasses|SupremeOverlord|KowtowCleave,SuckerPunch,IronHead,SwordsDance|Adamant|212,252,,,,44|||||"
    sets = parse_packed_team_sets(packed)
    assert sets["kingambit"]["nature"] == "Adamant"
    assert sets["kingambit"]["evs"] == {"hp": 212, "atk": 252, "spe": 44}

    eng = _make_mock_tactics_engine(
        {
            # Iron Valiant OHKOs Kingambit with Close Combat and is much faster
            ("Iron Valiant", "Kingambit", "Close Combat"): {
                "success": True, "category": "Physical", "min_percent": 140.0, "max_percent": 165.0, "move_priority": 0
            },
            # Base calc before Supreme Overlord (4 fainted allies -> 1.4x):
            # Sucker Punch base 54~64% -> x1.4 = 75.6~89.6% (KOs 70% Iron Valiant!)
            ("Kingambit", "Iron Valiant", "Sucker Punch"): {
                "success": True, "category": "Physical", "min_percent": 54.0, "max_percent": 64.0, "move_priority": 1
            },
            ("Kingambit", "Iron Valiant", "Kowtow Cleave"): {
                "success": True, "category": "Physical", "min_percent": 65.0, "max_percent": 77.0, "move_priority": 0
            },
            ("Kingambit", "Iron Valiant", "Iron Head"): {
                "success": True, "category": "Physical", "min_percent": 90.0, "max_percent": 108.0, "move_priority": 0
            },
        }
    )

    res = evaluate_turn_enhanced(
        eng,
        {
            "my_active": {
                "name": "Kingambit", "hp_percent": 100, "speed": 147,
                "moves": ["Kowtow Cleave", "Sucker Punch", "Iron Head", "Swords Dance"],
                "disabled_moves": [], "ability": "Supreme Overlord", "item": "Black Glasses",
                "nature": "Adamant", "evs": {"hp": 212, "atk": 252, "spe": 44},
            },
            "opp_active": {"name": "Iron Valiant", "hp_percent": 70},
            "my_bench": [],
            "opp_bench": [],
            "my_fainted_count": 4,
        },
    )
    assert res["best_action"] == "move 2"  # Sucker Punch!
    sp_cand = next(c for c in res["all_candidates"] if c["name"] == "Sucker Punch")
    assert "大将×4" in sp_cand["damage_range"]
    assert "先制" in sp_cand["tag"]
    # Swords Dance must NOT outscore Sucker Punch in lethal danger
    sd_cand = next(c for c in res["all_candidates"] if c["name"] == "Swords Dance")
    assert sd_cand["score"] < 20.0


@pytest.mark.asyncio
async def test_webui_serves_showdown_client_with_compiled_chinese_battle_text():
    pdir = Path(r"D:\Desktop\乱七八糟\小巧思\宝可梦")
    if not (pdir / "pokemon-showdown" / "dist" / "sim" / "dex.js").exists():
        pytest.skip("External Pokemon Showdown directory not present")

    port = _free_port()
    cli_port = _free_port()
    bridge = PokemonBattleBridge(
        settings_getter=lambda: {"pokemon_project_dir": str(pdir), "local_client_port": cli_port}
    )
    webui = PokemonBattleWebUI(bridge, host="127.0.0.1", port=port)
    await webui.start()
    try:
        cport = webui.client_port
        async with aiohttp.ClientSession() as session:
            # 1. Main Showdown test client HTML & Worker script load at ROOT /
            async with session.get(f"http://127.0.0.1:{cport}/testclient-new.html") as resp:
                assert resp.status == 200
                html = await resp.text()
                assert "data/text/en.js" in html

            async with session.get(f"http://127.0.0.1:{cport}/js/client-connection-worker.js") as resp:
                assert resp.status == 200
                worker_js = await resp.text()
                assert "WebSocket" in worker_js or "websocket" in worker_js.lower()

            # 2. Empty 100-byte en.js stub is intercepted and replaced with full compiled Chinese+English BattleText!
            async with session.get(f"http://127.0.0.1:{cport}/data/text/en.js") as resp:
                assert resp.status == 200
                js = await resp.text()
                assert len(js) > 500_000
                assert 'window.BattleText["en"]' in js
                assert "使出了**{MOVE}**！" in js
                assert "赢得了这场对战！" in js

            # 3. Local Showdown login/getassertion action.php works at root
            async with session.get(
                f"http://127.0.0.1:{cport}/~~showdown/action.php?act=getassertion&userid=admin"
            ) as resp:
                assert resp.status == 200
                assert await resp.text() == "authed"

            async with session.post(
                f"http://127.0.0.1:{cport}/~~showdown/action.php",
                data="act=login&name=admin",
            ) as resp:
                assert resp.status == 200
                raw = await resp.text()
                assert raw.startswith("]")
                assert json.loads(raw[1:])["actionsuccess"] is True
    finally:
        await webui.stop()


@pytest.mark.asyncio
async def test_anti_overswitching_multi_move_wall_check_and_choice_disproof():
    from plugins.pokemon_battle.tactics import evaluate_turn_enhanced

    # Scenario A: Swampert-Mega threatens Heatran with Earthquake, but ALSO has Waterfall/Ice Punch
    # that OHKO Landorus-Therian! Landorus-T must NOT be rated as "完封联防 (+88)"!
    eng = _make_mock_tactics_engine(
        {
            ("Swampert-Mega", "Heatran", "Earthquake"): {
                "success": True, "category": "Physical", "min_percent": 150.0, "max_percent": 180.0, "move_priority": 0
            },
            ("Swampert-Mega", "Heatran", "Waterfall"): {
                "success": True, "category": "Physical", "min_percent": 110.0, "max_percent": 130.0, "move_priority": 0
            },
            ("Swampert-Mega", "Landorus-Therian", "Earthquake"): {
                "success": True, "category": "Physical", "min_percent": 0.0, "max_percent": 0.0, "is_immune": True, "move_priority": 0
            },
            ("Swampert-Mega", "Landorus-Therian", "Waterfall"): {
                "success": True, "category": "Physical", "min_percent": 105.0, "max_percent": 124.0, "move_priority": 0
            },
            ("Swampert-Mega", "Landorus-Therian", "Ice Punch"): {
                "success": True, "category": "Physical", "min_percent": 120.0, "max_percent": 144.0, "move_priority": 0
            },
            ("Swampert-Mega", "Rotom-Wash", "Earthquake"): {
                "success": True, "category": "Physical", "min_percent": 0.0, "max_percent": 0.0, "is_immune": True, "move_priority": 0
            },
            ("Swampert-Mega", "Rotom-Wash", "Waterfall"): {
                "success": True, "category": "Physical", "min_percent": 18.0, "max_percent": 22.0, "move_priority": 0
            },
            ("Swampert-Mega", "Rotom-Wash", "Ice Punch"): {
                "success": True, "category": "Physical", "min_percent": 10.0, "max_percent": 12.0, "move_priority": 0
            },
            ("Rotom-Wash", "Swampert-Mega", "Hydro Pump"): {
                "success": True, "category": "Special", "min_percent": 52.0, "max_percent": 62.0, "move_priority": 0
            },
            ("Heatran", "Swampert-Mega", "Earth Power"): {
                "success": True, "category": "Special", "min_percent": 35.0, "max_percent": 42.0, "move_priority": 0
            },
        }
    )
    res = evaluate_turn_enhanced(
        eng,
        {
            "my_active": {
                "name": "Heatran", "hp_percent": 100, "speed": 220,
                "moves": ["Earth Power"], "disabled_moves": [], "ability": "Flash Fire",
            },
            "opp_active": {"name": "Swampert-Mega", "hp_percent": 100, "ability": "Swift Swim"},
            "my_bench": [
                {"slot": 2, "name": "Landorus-Therian", "hp_percent": 100, "speed": 222, "moves": ["Earthquake"]},
                {"slot": 3, "name": "Rotom-Wash", "hp_percent": 100, "speed": 222, "moves": ["Hydro Pump"]},
            ],
            "opp_bench": [],
            "field": {"weather": "Rain"},
            "opp_has_mega_evolved": True,
        },
    )
    lando_sw = next(c for c in res["all_candidates"] if c["action"] == "switch 2")
    rotom_sw = next(c for c in res["all_candidates"] if c["action"] == "switch 3")
    assert lando_sw["score"] <= -120.0  # Recognizes Waterfall/Ice Punch OHKO (+ NN agrees!)
    assert rotom_sw["score"] > lando_sw["score"]
    assert res["best_action"] == "switch 3"  # Picks real wall Rotom-Wash, NOT fake-immune Landorus-T!

    # Scenario B: Staying & attacking at 100% HP when opponent deals 86% (survivable!) and we deal 65%
    eng_trade = _make_mock_tactics_engine(
        {
            ("Iron Valiant", "Kingambit", "Moonblast"): {
                "success": True, "category": "Special", "min_percent": 74.0, "max_percent": 86.0, "move_priority": 0
            },
            ("Kingambit", "Iron Valiant", "Iron Head"): {
                "success": True, "category": "Physical", "min_percent": 110.0, "max_percent": 130.0, "move_priority": 0
            },
            ("Iron Valiant", "Rotom-Wash", "Moonblast"): {
                "success": True, "category": "Special", "min_percent": 15.0, "max_percent": 18.0, "move_priority": 0
            },
        }
    )
    eng_trade.brain.predict_opponent_profile = lambda opp_name, **kw: {
        "name": opp_name, "likely_item": None, "likely_ability": None, "likely_moves": ["Moonblast"], "is_scarf": False
    }
    res_stay = evaluate_turn_enhanced(
        eng_trade,
        {
            "my_active": {
                "name": "Kingambit", "hp_percent": 100, "speed": 147,
                "moves": ["Iron Head"], "disabled_moves": [], "ability": "Supreme Overlord",
            },
            "opp_active": {"name": "Iron Valiant", "hp_percent": 100},
            "my_bench": [
                {"slot": 2, "name": "Rotom-Wash", "hp_percent": 100, "speed": 222, "moves": ["Hydro Pump"]},
            ],
            "opp_bench": [],
        },
    )
    assert res_stay["best_action"] == "move 1"  # Survives 86% and OHKOs back! Does NOT panic-switch!

    # Scenario C: Opponent using 2 distinct moves without switching disproves Choice Band lock!
    bridge = PokemonBattleBridge(settings_getter=lambda: {})
    bridge._mode = "local"
    bridge._username = "ren"
    room = "battle-gen9nationaldex-choice1"
    battle = bridge.get_battle(room)
    battle["opp_inferred"]["Pelipper"] = {"item": "Choice Band", "is_scarf": False, "choice_locked_move": "Hurricane"}
    await bridge.handle_message(
        "\n".join(
            [
                f">{room}",
                "|player|p1|admin|1|",
                "|player|p2|ren|2|",
                "|switch|p1a: Pelipper|Pelipper, M|100/100",
                "|move|p1a: Pelipper|Hurricane|p2a: Rotom-Wash",
                "|move|p1a: Pelipper|Scald|p2a: Rotom-Wash",
            ]
        )
    )
    assert battle["opp_inferred"]["Pelipper"]["choice_locked_move"] == ""
    assert battle["opp_inferred"]["Pelipper"]["item"] == ""
    assert "pelipper" in battle["opp_non_choice_mons"]


@pytest.mark.asyncio
async def test_trapped_recovery_and_rain_team_discipline():
    from plugins.pokemon_battle.tactics import detect_team_weather_synergy

    # 1. Invalid choice recovery when trapped (e.g. Heatran Magma Storm on Ferrothorn)
    sent = []

    async def fake_send(msg):
        sent.append(msg)

    bridge = PokemonBattleBridge(settings_getter=lambda: {})
    bridge._mode = "local"
    bridge._username = "ren"
    bridge._custom_ws_sender = fake_send
    room = "battle-gen9nationaldex-trap1"
    battle = bridge.get_battle(room)
    battle["last_req_data"] = {
        "active": [
            {
                "trapped": True,
                "moves": [
                    {"move": "Stealth Rock", "disabled": False},
                    {"move": "Knock Off", "disabled": False},
                ],
            }
        ],
        "side": {"id": "p2", "pokemon": []},
    }
    battle["last_eval"] = {
        "top_candidates": [
            {"action": "switch 1", "name": "换入 Pelipper", "score": 80.0},
            {"action": "move 2", "name": "Knock Off", "score": 45.0},
        ]
    }
    await bridge.handle_message(
        f">{room}\n|error|[Invalid choice] Can't switch: The active Pokémon is trapped"
    )
    assert sent == [f"{room}|/choose move 2"]

    # 2. Rain team archetype detection & forceSwitch prefers Pelipper over dry Swampert-Mega
    rain_team = [
        {"slot": 1, "name": "Pelipper", "hp_percent": 90, "moves": ["Scald", "U-turn"]},
        {"slot": 2, "name": "Swampert-Mega", "hp_percent": 100, "moves": ["Waterfall", "Earthquake"]},
    ]
    syn_dry = detect_team_weather_synergy(rain_team, {"weather": None})
    assert syn_dry["archetype"] == "Rain"
    assert syn_dry["weather_active"] is False
    assert syn_dry["setter_alive"] is True and syn_dry["sweeper_alive"] is True

    eng = _make_mock_tactics_engine(
        {
            ("Iron Valiant", "Pelipper", "Moonblast"): {
                "success": True, "category": "Special", "min_percent": 32.0, "max_percent": 38.0, "move_priority": 0
            },
            ("Iron Valiant", "Swampert-Mega", "Moonblast"): {
                "success": True, "category": "Special", "min_percent": 36.0, "max_percent": 43.0, "move_priority": 0
            },
            ("Pelipper", "Iron Valiant", "Scald"): {
                "success": True, "category": "Special", "min_percent": 40.0, "max_percent": 48.0, "move_priority": 0
            },
            ("Swampert-Mega", "Iron Valiant", "Earthquake"): {
                "success": True, "category": "Physical", "min_percent": 55.0, "max_percent": 65.0, "move_priority": 0
            },
        }
    )
    eng.brain.predict_opponent_profile = lambda opp_name, **kw: {
        "name": opp_name, "likely_item": None, "likely_ability": None, "likely_moves": ["Moonblast"], "is_scarf": False
    }
    bridge._engine = eng
    battle["opp_active"] = {"name": "Iron Valiant", "hp_percent": 100}
    battle["field"] = {"weather": None, "terrain": None, "trickroom": False}
    fs = bridge._choose_smart_force_switch(battle, rain_team)
    assert fs["name"] == "Pelipper"  # Restarts Rain instead of throwing Swampert-Mega in dry!


def test_lowercase_ability_and_item_canonicalization_preserves_immunities():
    from plugins.pokemon_battle.tactics import normalize_calc_side

    s1 = normalize_calc_side({"name": "Rotom-Wash", "ability": "levitate", "item": "leftovers"})
    assert s1["ability"] == "Levitate"
    assert s1["item"] == "Leftovers"

    s2 = normalize_calc_side({"name": "Heatran", "ability": "flashfire", "item": "heavydutyboots"})
    assert s2["ability"] == "Flash Fire"
    assert s2["item"] == "Heavy-Duty Boots"

    s3 = normalize_calc_side({"name": "Ogerpon-Wellspring", "ability": "waterabsorb", "item": "wellspringmask"})
    assert s3["ability"] == "Water Absorb"
    assert s3["item"] == "Wellspring Mask"

    # Unknown lowercase garbage must be stripped so @smogon/calc keeps species' default ability
    s4 = normalize_calc_side({"name": "Rotom-Wash", "ability": "unknown_id", "item": "nothing"})
    assert "ability" not in s4
    assert "item" not in s4


@pytest.mark.asyncio
async def test_standalone_pokemon_ai_engine_and_neural_toggle_api():
    from plugins.pokemon_battle.pokemon_ai_engine.ml.inference import get_neural_advisor

    adv = get_neural_advisor()
    assert adv.is_available is True
    assert adv.metrics.get("top3_acc", 0) > 0.5

    port = _free_port()
    cli_port = _free_port()
    bridge = PokemonBattleBridge(settings_getter=lambda: {"local_client_port": cli_port})
    webui = PokemonBattleWebUI(bridge, host="127.0.0.1", port=port)
    await webui.start()
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"http://127.0.0.1:{port}/api/state") as resp:
                data = await resp.json()
                assert data["neural_model_ready"] is True
                assert data["neural_enabled"] is True

            async with session.post(
                f"http://127.0.0.1:{port}/api/neural_toggle",
                json={"enabled": False},
            ) as resp:
                res = await resp.json()
                assert res["ok"] is True
                assert res["neural_enabled"] is False
    finally:
        await webui.stop()


@pytest.mark.asyncio
async def test_local_battle_waits_for_live2d_speech_before_sending_move():
    timeline = []

    class _SlowGateway:
        async def invoke_text(self, messages, **kwargs):
            await asyncio.sleep(0.08)
            return SimpleNamespace(ok=True, text="[EMO:happy] 看我这招直接拿下！", error_message="")

    class _FakePresenter:
        async def present(self, text, emotion, **kwargs):
            timeline.append(("speak", text))

    class _FakeBus:
        async def emit(self, *args, **kwargs):
            pass

    fake_chat = SimpleNamespace(
        presenter=_FakePresenter(),
        event_bus=_FakeBus(),
        app=SimpleNamespace(dnd_mode=True),  # bubble-only short beat for fast test
    )
    comm = PokemonLive2DCommentator(
        settings_getter=lambda: {
            "commentary_enabled": {"default": True},
            "commentary_voice_enabled": {"default": False},
            "commentary_cooldown_sec": {"default": 12},
        },
        context_getter=lambda: {"chat_service": fake_chat},
        model_gateway=_SlowGateway(),
    )

    async def fake_send(msg):
        timeline.append(("move", msg))

    bridge = PokemonBattleBridge(
        settings_getter=lambda: {"wait_speech_before_move": {"default": True}},
        on_commentary_event=comm.enqueue,
    )
    bridge._mode = "local"
    bridge._username = "ren"
    bridge._custom_ws_sender = fake_send
    bridge._engine = _make_mock_tactics_engine(
        {
            ("Kingambit", "Swampert-Mega", "Sucker Punch"): {
                "success": True, "category": "Physical", "min_percent": 60.0, "max_percent": 72.0, "move_priority": 1
            },
        }
    )

    room = "battle-gen9nationaldex-sync1"
    battle = bridge.get_battle(room)
    battle["my_side"] = "p2"
    battle["opp_side"] = "p1"
    battle["opp_active"] = {"name": "Swampert-Mega", "hp_percent": 50}
    battle["turn_number"] = 1

    await bridge.handle_battle_turn(
        room,
        {
            "rqid": 2,
            "active": [{"moves": [{"move": "Sucker Punch", "disabled": False}]}],
            "side": {
                "id": "p2",
                "pokemon": [
                    {
                        "details": "Kingambit, M",
                        "condition": "300/300",
                        "active": True,
                        "stats": {"spe": 147},
                        "moves": ["suckerpunch"],
                        "item": "blackglasses",
                        "ability": "supremeoverlord",
                    }
                ],
            },
        },
    )
    await comm.stop()

    assert len(timeline) == 2
    assert timeline[0][0] == "speak"
    assert timeline[1][0] == "move"
    assert "/choose move 1" in timeline[1][1]


def test_sun_thunder_hurricane_accuracy_penalty_vs_rain_and_volt_switch():
    from plugins.pokemon_battle.pokemon_ai_engine.tactics import evaluate_turn_enhanced, get_effective_move_accuracy

    assert get_effective_move_accuracy("Thunder", {"weather": "Sun"}) == 0.50
    assert get_effective_move_accuracy("Hurricane", {"weather": "Sun"}) == 0.50
    assert get_effective_move_accuracy("Thunder", {"weather": "Rain"}) == 1.0
    assert get_effective_move_accuracy("Thunder", {"weather": None}) == 0.70
    assert get_effective_move_accuracy("Hurricane", {"weather": "Sun"}, attacker_ability="No Guard") == 1.0

    eng = _make_mock_tactics_engine(
        {
            ("Zapdos", "Charizard-Mega-Y", "Thunder"): {
                "success": True, "category": "Special", "min_percent": 85.5, "max_percent": 101.7, "move_priority": 0
            },
            ("Zapdos", "Charizard-Mega-Y", "Hurricane"): {
                "success": True, "category": "Special", "min_percent": 42.8, "max_percent": 50.8, "move_priority": 0
            },
            ("Zapdos", "Charizard-Mega-Y", "Volt Switch"): {
                "success": True, "category": "Special", "min_percent": 55.2, "max_percent": 65.3, "move_priority": 0
            },
            ("Charizard-Mega-Y", "Zapdos", "Fire Blast"): {
                "success": True, "category": "Special", "min_percent": 75.0, "max_percent": 88.0, "move_priority": 0
            },
        }
    )
    eng.brain.predict_opponent_profile = lambda opp_name, **kw: {
        "name": opp_name,
        "likely_item": "Mega Stone",
        "likely_ability": "Drought",
        "likely_moves": ["Fire Blast", "Solar Beam", "Focus Blast", "Roost"],
        "is_scarf": False,
    }

    # Case 1: Under SUN vs 8% HP paralyzed Charizard-Mega-Y -> MUST pick 100%-acc Volt Switch, NOT 50%-acc Thunder!
    res_sun_ko = evaluate_turn_enhanced(
        eng,
        {
            "my_active": {
                "name": "Zapdos", "hp_percent": 59, "speed": 236,
                "moves": ["Thunder", "Hurricane", "Volt Switch", "Roost"],
                "disabled_moves": [], "ability": "Static",
            },
            "opp_active": {"name": "Charizard-Mega-Y", "hp_percent": 8, "ability": "Drought"},
            "opp_status": "par",
            "opp_has_mega_evolved": True,
            "my_bench": [{"slot": 2, "name": "Pelipper", "hp_percent": 80, "speed": 166, "moves": ["Scald", "U-turn"]}],
            "opp_bench": [],
            "field": {"weather": "Sun"},
        },
    )
    assert res_sun_ko["best_action"] == "move 3"  # Volt Switch (100% acc)!
    th_cand = next(c for c in res_sun_ko["all_candidates"] if c["name"] == "Thunder")
    assert "50%" in th_cand["tag"] or "50%" in (th_cand.get("ko_chance") or "")

    # Case 2: Under SUN vs 100% HP Charizard-Mega-Y -> STILL picks 100%-acc Volt Switch over 50%-acc Thunder!
    res_sun_full = evaluate_turn_enhanced(
        eng,
        {
            "my_active": {
                "name": "Zapdos", "hp_percent": 100, "speed": 236,
                "moves": ["Thunder", "Hurricane", "Volt Switch", "Roost"],
                "disabled_moves": [], "ability": "Static",
            },
            "opp_active": {"name": "Charizard-Mega-Y", "hp_percent": 100, "ability": "Drought"},
            "opp_has_mega_evolved": True,
            "my_bench": [{"slot": 2, "name": "Pelipper", "hp_percent": 100, "speed": 166, "moves": ["Scald", "U-turn"]}],
            "opp_bench": [],
            "field": {"weather": "Sun"},
        },
    )
    assert res_sun_full["best_action"] == "move 3"  # Volt Switch!

    # Case 3: Under RAIN vs 100% HP Charizard-Mega-Y -> Thunder is 100% accurate and cleanly wins!
    res_rain = evaluate_turn_enhanced(
        eng,
        {
            "my_active": {
                "name": "Zapdos", "hp_percent": 100, "speed": 236,
                "moves": ["Thunder", "Hurricane", "Volt Switch", "Roost"],
                "disabled_moves": [], "ability": "Static",
            },
            "opp_active": {"name": "Charizard-Mega-Y", "hp_percent": 100, "ability": "Drought"},
            "opp_has_mega_evolved": True,
            "my_bench": [],
            "opp_bench": [],
            "field": {"weather": "Rain"},
        },
    )
    assert res_rain["best_action"] == "move 1"  # 100%-acc Rain Thunder!


def test_charizard_dual_mega_infers_y_on_balance_sun_team_and_x_on_clues():
    from plugins.pokemon_battle.pokemon_ai_engine.tactics import evaluate_turn_enhanced, resolve_opponent_mega_forms

    # User's exact team: Charizard + Great Tusk + Ting-Lu + Gholdengo + Slowking-Galar + Rillaboom -> Charizard-Mega-Y!
    user_team = ["Charizard", "Great Tusk", "Ting-Lu", "Gholdengo", "Slowking-Galar", "Rillaboom"]
    forms_y, conf_y = resolve_opponent_mega_forms(
        "Charizard",
        opp_has_mega_evolved=False,
        possible_forms=["Charizard-Mega-X", "Charizard-Mega-Y"],
        opp_team_all=user_team,
    )
    assert forms_y[0] == "Charizard-Mega-Y"
    assert conf_y is True

    # Team with another dedicated Sun setter (Torkoal) + Screens HO -> Charizard-Mega-X!
    forms_x_team, _ = resolve_opponent_mega_forms(
        "Charizard",
        opp_has_mega_evolved=False,
        possible_forms=["Charizard-Mega-X", "Charizard-Mega-Y"],
        opp_team_all=["Charizard", "Torkoal", "Grimmsnarl", "Ribombee", "Dragonite", "Volcarona"],
    )
    assert forms_x_team[0] == "Charizard-Mega-X"

    # Revealed Dragon Dance -> locks Charizard-Mega-X immediately!
    forms_x_move, _ = resolve_opponent_mega_forms(
        "Charizard",
        opp_has_mega_evolved=False,
        possible_forms=["Charizard-Mega-X", "Charizard-Mega-Y"],
        opp_revealed_moves=["Dragon Dance"],
        opp_team_all=user_team,
    )
    assert forms_x_move == ["Charizard-Mega-X"]

    # Full evaluate_turn_enhanced check: Turn 1 Zapdos vs un-Mega'd Charizard on user_team treats it as Charizard-Mega-Y!
    eng = _make_mock_tactics_engine(
        {
            # Against Charizard-Mega-Y (Fire/Flying), Volt Switch is 2x super effective (55~65%)!
            ("Zapdos", "Charizard-Mega-Y", "Volt Switch"): {
                "success": True, "category": "Special", "min_percent": 55.2, "max_percent": 65.3, "move_priority": 0
            },
            ("Zapdos", "Charizard-Mega-Y", "Hurricane"): {
                "success": True, "category": "Special", "min_percent": 42.8, "max_percent": 50.8, "move_priority": 0
            },
            # Against Charizard-Mega-X (Fire/Dragon), Volt Switch would be resisted (17~21%)
            ("Zapdos", "Charizard-Mega-X", "Volt Switch"): {
                "success": True, "category": "Special", "min_percent": 17.5, "max_percent": 20.9, "move_priority": 0
            },
            ("Zapdos", "Charizard-Mega-X", "Hurricane"): {
                "success": True, "category": "Special", "min_percent": 55.6, "max_percent": 65.7, "move_priority": 0
            },
            ("Charizard-Mega-Y", "Zapdos", "Fire Blast"): {
                "success": True, "category": "Special", "min_percent": 55.0, "max_percent": 65.0, "move_priority": 0
            },
        }
    )
    eng.mega_manager.get_possible_forms = lambda name, has_mega: (
        ["Charizard-Mega-X", "Charizard-Mega-Y"] if name == "Charizard" and not has_mega else [name]
    )
    eng.brain.predict_opponent_profile = lambda opp_name, **kw: {
        "name": opp_name,
        "likely_item": "Mega Stone",
        "likely_ability": "Drought" if "Y" in opp_name else "Tough Claws",
        "likely_moves": ["Fire Blast", "Solar Beam"] if "Y" in opp_name else ["Dragon Dance", "Flare Blitz"],
        "is_scarf": False,
    }
    res = evaluate_turn_enhanced(
        eng,
        {
            "my_active": {
                "name": "Zapdos", "hp_percent": 100, "speed": 236,
                "moves": ["Hurricane", "Volt Switch", "Roost"], "disabled_moves": [], "ability": "Static",
            },
            "opp_active": {"name": "Charizard", "hp_percent": 100},
            "opp_has_mega_evolved": False,
            "opp_team_all": user_team,
            "my_bench": [{"slot": 2, "name": "Pelipper", "hp_percent": 100, "speed": 166, "moves": ["Scald"]}],
            "opp_bench": [{"name": "Great Tusk", "hp_percent": 100}],
            "field": {"weather": None},
        },
    )
    assert res["predicted_opponent"]["name"] == "Charizard-Mega-Y"
    assert res["predicted_opponent"]["likely_ability"] == "Drought"
    assert res["predicted_opponent"]["role"] == "special"
    assert res["best_action"] == "move 2"  # Volt Switch (55~65%, 100% acc) instead of Hurricane!


@pytest.mark.asyncio
async def test_bridge_weather_drought_promotes_charizard_y_and_switch_preserves_par():
    bridge = PokemonBattleBridge(settings_getter=lambda: {})
    bridge._mode = "local"
    bridge._username = "ren"
    room = "battle-gen9nationaldex-zardy1"
    await bridge.handle_message(
        "\n".join(
            [
                f">{room}",
                "|player|p1|master|265|",
                "|player|p2|ren|cynthia-gen4|",
                "|poke|p1|Charizard, M|",
                "|switch|p1a: Charizard|Charizard, M|100/100",
                "|-weather|SunnyDay|[from] ability: Drought|[of] p1a: Charizard",
            ]
        )
    )
    battle = bridge.get_battle(room)
    assert battle["field"]["weather"] == "Sun"
    assert battle["opp_active"]["name"] == "Charizard-Mega-Y"
    assert battle["opp_active"]["ability"] == "Drought"
    assert battle["opp_has_mega_evolved"] is True

    # Switching back in with "8/100 par" MUST keep status == "par" (fixes Turn 13 speed bug!)
    await bridge.handle_message(
        f">{room}\n|switch|p1a: Charizard|Charizard-Mega-Y, M|8/100 par|[from] Chilly Reception"
    )
    assert battle["status"]["opp_active"] == "par"
    assert battle["opp_active"]["hp_percent"] == 8


def test_weather_dependent_moves_charge_healing_and_aurora_veil():
    from plugins.pokemon_battle.pokemon_ai_engine.tactics import (
        evaluate_turn_enhanced,
        get_charge_move_status,
        get_effective_heal_percent,
    )

    assert get_charge_move_status("Solar Beam", {"weather": "Sun"})[0] is False
    assert get_charge_move_status("Solar Beam", {"weather": None})[0] is True
    assert get_charge_move_status("Solar Beam", {"weather": "Rain"})[0] is True
    assert get_charge_move_status("Solar Beam", {"weather": None}, item="Power Herb")[0] is False
    assert get_charge_move_status("Electro Shot", {"weather": "Rain"})[0] is False
    assert get_charge_move_status("Electro Shot", {"weather": None})[0] is True
    assert get_effective_heal_percent("synthesis", {"weather": "Sun"}) == 66.7
    assert get_effective_heal_percent("synthesis", {"weather": "Rain"}) == 25.0
    assert get_effective_heal_percent("shoreup", {"weather": "Sand"}) == 66.7

    # 1. Solar Beam in Clear weather vs Sun: NEVER treat 2-turn Solar Beam as instant OHKO outside Sun!
    eng = _make_mock_tactics_engine(
        {
            ("Charizard-Mega-Y", "Swampert", "Solar Beam"): {
                "success": True, "category": "Special", "min_percent": 160.0, "max_percent": 190.0, "move_priority": 0
            },
            ("Charizard-Mega-Y", "Swampert", "Scorching Sands"): {
                "success": True, "category": "Special", "min_percent": 42.0, "max_percent": 50.0, "move_priority": 0
            },
            ("Swampert", "Charizard-Mega-Y", "Waterfall"): {
                "success": True, "category": "Physical", "min_percent": 65.0, "max_percent": 78.0, "move_priority": 0
            },
        }
    )
    eng.brain.predict_opponent_profile = lambda opp_name, **kw: {
        "name": opp_name, "likely_item": None, "likely_ability": None, "likely_moves": ["Waterfall"], "is_scarf": False
    }
    res_clear = evaluate_turn_enhanced(
        eng,
        {
            "my_active": {
                "name": "Charizard-Mega-Y", "hp_percent": 100, "speed": 328,
                "moves": ["Solar Beam", "Scorching Sands"], "disabled_moves": [], "ability": "Drought",
            },
            "opp_active": {"name": "Swampert", "hp_percent": 100},
            "my_bench": [], "opp_bench": [], "field": {"weather": None},
        },
    )
    assert res_clear["best_action"] == "move 2"  # Scorching Sands, NOT 2-turn Solar Beam!
    sb_clear = next(c for c in res_clear["all_candidates"] if c["name"] == "Solar Beam")
    assert "蓄力" in sb_clear["tag"]

    res_sun = evaluate_turn_enhanced(
        eng,
        {
            "my_active": {
                "name": "Charizard-Mega-Y", "hp_percent": 100, "speed": 328,
                "moves": ["Solar Beam", "Scorching Sands"], "disabled_moves": [], "ability": "Drought",
            },
            "opp_active": {"name": "Swampert", "hp_percent": 100},
            "my_bench": [], "opp_bench": [], "field": {"weather": "Sun"},
        },
    )
    assert res_sun["best_action"] == "move 1"  # Instant Sun Solar Beam OHKO!

    # 2. Synthesis: 67% heal in Sun vs 25% heal in Rain
    eng_heal = _make_mock_tactics_engine(
        {
            ("Venusaur", "Rotom-Wash", "Giga Drain"): {
                "success": True, "category": "Special", "min_percent": 45.0, "max_percent": 54.0, "move_priority": 0
            },
            ("Rotom-Wash", "Venusaur", "Volt Switch"): {
                "success": True, "category": "Special", "min_percent": 18.0, "max_percent": 22.0, "move_priority": 0
            },
        }
    )
    eng_heal.brain.predict_opponent_profile = lambda opp_name, **kw: {
        "name": opp_name, "likely_item": None, "likely_ability": "Levitate", "likely_moves": ["Volt Switch"], "is_scarf": False
    }
    res_syn_rain = evaluate_turn_enhanced(
        eng_heal,
        {
            "my_active": {
                "name": "Venusaur", "hp_percent": 40, "speed": 259,
                "moves": ["Synthesis", "Giga Drain"], "disabled_moves": [], "ability": "Chlorophyll",
            },
            "opp_active": {"name": "Rotom-Wash", "hp_percent": 100},
            "my_bench": [], "opp_bench": [], "field": {"weather": "Rain"},
        },
    )
    assert res_syn_rain["best_action"] == "move 2"  # Attacks instead of 25% Rain Synthesis!
    syn_rain = next(c for c in res_syn_rain["all_candidates"] if c["name"] == "Synthesis")
    assert "25%" in syn_rain["tag"]

    # 3. Aurora Veil: banned (-999) outside Snow, top priority in Snow!
    eng_veil = _make_mock_tactics_engine(
        {
            ("Ninetales-Alola", "Ting-Lu", "Freeze-Dry"): {
                "success": True, "category": "Special", "min_percent": 28.0, "max_percent": 34.0, "move_priority": 0
            },
            ("Ting-Lu", "Ninetales-Alola", "Earthquake"): {
                "success": True, "category": "Physical", "min_percent": 42.0, "max_percent": 50.0, "move_priority": 0
            },
        }
    )
    eng_veil.brain.predict_opponent_profile = lambda opp_name, **kw: {
        "name": opp_name, "likely_item": None, "likely_ability": "Vessel of Ruin", "likely_moves": ["Earthquake"], "is_scarf": False
    }
    res_veil_clear = evaluate_turn_enhanced(
        eng_veil,
        {
            "my_active": {
                "name": "Ninetales-Alola", "hp_percent": 100, "speed": 348,
                "moves": ["Aurora Veil", "Freeze-Dry"], "disabled_moves": [], "ability": "Snow Warning",
            },
            "opp_active": {"name": "Ting-Lu", "hp_percent": 100},
            "my_bench": [], "opp_bench": [], "field": {"weather": None},
        },
    )
    veil_clear = next(c for c in res_veil_clear["all_candidates"] if c["name"] == "Aurora Veil")
    assert veil_clear["score"] == -999.0
    assert res_veil_clear["best_action"] == "move 2"

    res_veil_snow = evaluate_turn_enhanced(
        eng_veil,
        {
            "my_active": {
                "name": "Ninetales-Alola", "hp_percent": 100, "speed": 348,
                "moves": ["Aurora Veil", "Freeze-Dry"], "disabled_moves": [], "ability": "Snow Warning",
            },
            "opp_active": {"name": "Ting-Lu", "hp_percent": 100},
            "my_bench": [], "opp_bench": [], "field": {"weather": "Snow"},
        },
    )
    assert res_veil_snow["best_action"] == "move 1"  # Aurora Veil in Snow!


def test_terrain_rules_immunities_psychic_priority_and_dex_scaling():
    from plugins.pokemon_battle.pokemon_ai_engine.dex_db import get_fast_dex
    from plugins.pokemon_battle.pokemon_ai_engine.tactics import evaluate_turn_enhanced

    # 1. Misty Terrain blocks Will-O-Wisp on grounded Great Tusk, NOT on Flying Dragonite!
    eng_t = _make_mock_tactics_engine(
        {
            ("Rotom-Wash", "Great Tusk", "Hydro Pump"): {
                "success": True, "category": "Special", "min_percent": 90.0, "max_percent": 105.0, "move_priority": 0
            },
            ("Great Tusk", "Rotom-Wash", "Close Combat"): {
                "success": True, "category": "Physical", "min_percent": 45.0, "max_percent": 54.0, "move_priority": 0
            },
            ("Amoonguss", "Ting-Lu", "Giga Drain"): {
                "success": True, "category": "Special", "min_percent": 25.0, "max_percent": 30.0, "move_priority": 0
            },
            ("Ting-Lu", "Amoonguss", "Earthquake"): {
                "success": True, "category": "Physical", "min_percent": 32.0, "max_percent": 38.0, "move_priority": 0
            },
        }
    )
    res_misty = evaluate_turn_enhanced(
        eng_t,
        {
            "my_active": {
                "name": "Rotom-Wash", "hp_percent": 100, "speed": 222,
                "moves": ["Will-O-Wisp", "Hydro Pump"], "disabled_moves": [], "ability": "Levitate",
            },
            "opp_active": {"name": "Great Tusk", "hp_percent": 100},
            "my_bench": [], "opp_bench": [], "field": {"terrain": "Misty"},
        },
    )
    wisp_m = next(c for c in res_misty["all_candidates"] if c["name"] == "Will-O-Wisp")
    assert wisp_m["score"] == -999.0
    assert "薄雾场地" in wisp_m["desc"]

    # 2. Electric Terrain blocks Spore on grounded Ting-Lu!
    res_elec = evaluate_turn_enhanced(
        eng_t,
        {
            "my_active": {
                "name": "Amoonguss", "hp_percent": 100, "speed": 96,
                "moves": ["Spore", "Giga Drain"], "disabled_moves": [], "ability": "Regenerator",
            },
            "opp_active": {"name": "Ting-Lu", "hp_percent": 100},
            "my_bench": [], "opp_bench": [], "field": {"terrain": "Electric"},
        },
    )
    spore_e = next(c for c in res_elec["all_candidates"] if c["name"] == "Spore")
    assert spore_e["score"] == -999.0
    assert "电气场地" in spore_e["desc"]

    # 3. Psychic Terrain protects our grounded Tapu Lele from opponent Kingambit's lethal Sucker Punch!
    eng_psy = _make_mock_tactics_engine(
        {
            ("Kingambit", "Tapu Lele", "Sucker Punch"): {
                "success": True, "category": "Physical", "min_percent": 95.0, "max_percent": 115.0, "move_priority": 1
            },
            ("Tapu Lele", "Kingambit", "Focus Blast"): {
                "success": True, "category": "Special", "min_percent": 150.0, "max_percent": 180.0, "move_priority": 0
            },
        }
    )
    eng_psy.brain.predict_opponent_profile = lambda opp_name, **kw: {
        "name": opp_name, "likely_item": "Black Glasses", "likely_ability": "Supreme Overlord",
        "likely_moves": ["Sucker Punch"], "is_scarf": False,
    }
    res_psy = evaluate_turn_enhanced(
        eng_psy,
        {
            "my_active": {
                "name": "Tapu Lele", "hp_percent": 60, "speed": 317,
                "moves": ["Focus Blast"], "disabled_moves": [], "ability": "Psychic Surge",
            },
            "opp_active": {"name": "Kingambit", "hp_percent": 100},
            "my_bench": [], "opp_bench": [], "field": {"terrain": "Psychic"},
        },
    )
    fb_cand = next(c for c in res_psy["all_candidates"] if c["name"] == "Focus Blast")
    assert fb_cand["faster"] is True  # Sucker Punch blocked by Psychic Terrain!

    # 4. FastDexDB Weather & Terrain dynamic damage scaling
    dex = get_fast_dex()
    _, wb_sun, eff_sun, _ = dex.estimate_damage_pct("Charizard-Mega-Y", "Ferrothorn", "Weather Ball", field={"weather": "Sun"})
    _, wb_clr, eff_clr, _ = dex.estimate_damage_pct("Charizard-Mega-Y", "Ferrothorn", "Weather Ball", field={})
    assert eff_sun == 4.0 and wb_sun > wb_clr * 5

    _, rv_gnd, _, _ = dex.estimate_damage_pct("Tapu Koko", "Ferrothorn", "Rising Voltage", field={"terrain": "Electric"})
    _, rv_clr, _, _ = dex.estimate_damage_pct("Tapu Koko", "Ferrothorn", "Rising Voltage", field={})
    assert rv_gnd > rv_clr * 2.2  # 2x BP + 1.3x Electric Terrain

    _, eq_grass, _, _ = dex.estimate_damage_pct("Great Tusk", "Heatran", "Earthquake", field={"terrain": "Grassy"})
    _, eq_clr, _, _ = dex.estimate_damage_pct("Great Tusk", "Heatran", "Earthquake", field={})
    assert eq_grass < eq_clr * 0.6  # Halved in Grassy Terrain!

    _, hs_sun, _, _ = dex.estimate_damage_pct("Walking Wake", "Ting-Lu", "Hydro Steam", field={"weather": "Sun"})
    _, hs_clr, _, _ = dex.estimate_damage_pct("Walking Wake", "Ting-Lu", "Hydro Steam", field={})
    assert hs_sun > hs_clr * 1.35  # Boosted 1.5x in Sun!

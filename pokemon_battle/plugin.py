"""Pokemon Showdown dual-mode battle plugin for Live2D-Suzu.

Provides:
  - Local 1v1 battle mode (silently manages local Showdown server + client)
  - Official ladder copilot / auto-play mode (100% zero room chat)
  - Standalone aiohttp tactical WebUI (default http://127.0.0.1:8790/)
  - Active-character LLM commentary delivered strictly to Live2D desktop
  - Silent live-battle context injection into main chat brain
"""

from __future__ import annotations

import asyncio
import json
import os
import webbrowser
from pathlib import Path
from typing import Any, Dict, Optional

try:
    from core.logger import get_logger
except ImportError:
    import logging as _logging

    def get_logger(name: str = "pokemon_battle"):
        return _logging.getLogger(name)

from .bridge import PokemonBattleBridge
from .commentator import PokemonLive2DCommentator
from .webui import PokemonBattleWebUI

try:
    from services.capability_manager import ToolCapability, ToolCapabilityMatch
except ImportError:
    from dataclasses import dataclass, field

    @dataclass
    class ToolCapability:  # type: ignore[no-redef]
        id: str = ""
        plugin: str = ""
        trigger_mode: str = "natural"
        match: Any = None
        description: str = ""
        examples: list = field(default_factory=list)

    @dataclass
    class ToolCapabilityMatch:  # type: ignore[no-redef]
        capability_id: str = ""
        plugin: str = ""
        score: float = 0.0
        args: Any = None
        raw_text: str = ""
        reason: str = ""

logger = get_logger()

_ACTIVE_PLUGIN: Optional["Plugin"] = None


def latest_pokemon_battle_context_block(max_age_sec: float = 180.0) -> str:
    """Return compact live battle context for silent injection into natural chat."""
    inst = _ACTIVE_PLUGIN
    if inst is None or inst.bridge is None:
        return ""
    try:
        return inst.bridge.build_context_block(max_age_sec=max_age_sec)
    except Exception:
        return ""


class Plugin:
    name = "宝可梦对战"
    trigger = "pokemon_battle"
    type = "react"
    description = (
        "宝可梦 Showdown 双模式对战与天梯副驾驶（含独立 WebUI 战术指挥台）。"
        "Showdown 房间 100% 静音，仅在 Live2D 桌面端用当前角色大模型实时解说。"
    )

    def __init__(self):
        global _ACTIVE_PLUGIN
        self._ctx: Dict[str, Any] = {}
        self._config_path = Path(__file__).resolve().parent / "config.json"
        self._commentary_override: Optional[bool] = None

        self.commentator = PokemonLive2DCommentator(
            settings_getter=self._settings,
            context_getter=lambda: self._ctx,
            on_spoken=self._on_commentary_spoken,
        )
        self.bridge = PokemonBattleBridge(
            settings_getter=self._settings,
            on_commentary_event=self.commentator.enqueue,
        )
        self.webui = PokemonBattleWebUI(
            self.bridge,
            host="127.0.0.1",
            port=self._webui_port(),
            on_toggle_commentary=self._set_commentary_override,
            commentary_enabled_getter=self._is_commentary_enabled,
        )
        _ACTIVE_PLUGIN = self

    # ------------------------------------------------------------------
    # Settings helpers
    # ------------------------------------------------------------------
    def _load_config_dict(self) -> Dict[str, Any]:
        cfg = getattr(self, "config", None)
        if isinstance(cfg, dict) and cfg:
            return cfg
        try:
            if self._config_path.exists():
                return json.loads(self._config_path.read_text(encoding="utf-8"))
        except Exception:
            pass
        return {}

    def _settings(self) -> Dict[str, Any]:
        settings = dict(self._load_config_dict().get("settings") or {})
        if self._commentary_override is not None:
            raw = settings.get("commentary_enabled")
            if isinstance(raw, dict):
                settings["commentary_enabled"] = {**raw, "default": self._commentary_override}
            else:
                settings["commentary_enabled"] = self._commentary_override
        return settings

    def _setting_val(self, key: str, default: Any = None) -> Any:
        raw = self._settings().get(key)
        if isinstance(raw, dict):
            val = raw.get("default", raw.get("value", default))
            return default if val is None else val
        return default if raw is None else raw

    def _webui_port(self) -> int:
        try:
            port = int(self._setting_val("status_ui_port", 18790))
            return port if 1024 <= port <= 65535 else 18790
        except (TypeError, ValueError):
            return 18790

    def _set_commentary_override(self, enabled: bool) -> bool:
        self._commentary_override = bool(enabled)
        return self._commentary_override

    def _is_commentary_enabled(self) -> bool:
        return bool(self._setting_val("commentary_enabled", True))

    def _on_commentary_spoken(self, text: str, emotion: str, event_type: str, turn: int) -> None:
        self.bridge.record_commentary(text, emotion, event_type, turn)

    # ------------------------------------------------------------------
    # Lifecycle hooks
    # ------------------------------------------------------------------
    async def start(self, context: Optional[dict] = None):
        if isinstance(context, dict):
            self._ctx.update(context)
        self.bridge.load_teams_preview()
        self.webui.port = self._webui_port()
        try:
            await self.webui.start()
            # Keep runtime config in sync if fallback port was used
            cfg = getattr(self, "config", None)
            if isinstance(cfg, dict):
                st = cfg.get("settings")
                if isinstance(st, dict) and isinstance(st.get("status_ui_port"), dict):
                    st["status_ui_port"]["default"] = self.webui.port
        except OSError as exc:
            logger.warning(f"[pokemon_battle] WebUI 启动端口 {self.webui.port} 失败: {exc}")

    async def stop(self):
        await self.commentator.stop()
        await self.bridge.stop_session()
        await self.webui.stop()
        self.bridge.shutdown_sync()

    # ------------------------------------------------------------------
    # Tool schema & Natural language capabilities
    # ------------------------------------------------------------------
    def get_tool_schema(self):
        return {
            "name": "pokemon_battle",
            "description": (
                "控制宝可梦 Showdown 对战与天梯副驾驶（本地 1v1 对战、官服天梯军师/自动托管、"
                "打开 WebUI 指挥台、切换模式或队伍、查看战局、停止服务）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "local",
                            "ladder",
                            "copilot",
                            "auto",
                            "webui",
                            "team",
                            "status",
                            "stop",
                        ],
                        "description": (
                            "local=启动本地1v1对战; ladder=连接官服天梯; copilot=切纯军师; "
                            "auto=切自动托管; webui=打开指挥台网页; team=切换队伍; status=查看状态; stop=停止"
                        ),
                    },
                    "value": {
                        "type": "string",
                        "description": "可选参数（例如队伍名称/序号、官服账号名等）",
                    },
                },
                "required": ["action"],
            },
        }

    def format_invocation(self, arguments):
        args = dict(arguments or {})
        action = str(args.get("action") or "status").strip() or "status"
        value = str(args.get("value") or "").strip()
        return f"{action} {value}".strip() if value else action

    def get_capabilities(self):
        return [
            ToolCapability(
                id="pokemon.control",
                plugin="pokemon_battle",
                trigger_mode="natural",
                match=self._match_natural,
                description="启动/停止宝可梦本地 1v1 对战、官服天梯军师/自动托管或打开宝可梦战术 WebUI",
                examples=[
                    "开一局宝可梦对战",
                    "来打宝可梦",
                    "开启宝可梦天梯军师",
                    "打开宝可梦面板",
                    "关闭宝可梦对战",
                ],
            )
        ]

    def _match_natural(self, text: str, ctx):
        del ctx
        raw = str(text or "").strip()
        low = raw.lower()
        if not any(k in low for k in ("宝可梦", "showdown", "pokemon", "口袋妖怪")):
            return None
        action_hints = (
            "对战",
            "开一局",
            "打一局",
            "来打",
            "天梯",
            "军师",
            "副驾驶",
            "托管",
            "面板",
            "webui",
            "网页",
            "关闭",
            "停止",
            "退出",
            "换队",
            "阵容",
            "状态",
        )
        if not any(h in low for h in action_hints):
            return None
        parsed_action, parsed_val = self._parse_intent(raw)
        return ToolCapabilityMatch(
            capability_id="pokemon.control",
            plugin="pokemon_battle",
            score=0.92,
            args={"action": parsed_action, "value": parsed_val},
            raw_text=raw,
            reason="pokemon_battle_control",
        )

    @staticmethod
    def _parse_intent(raw: str) -> tuple[str, str]:
        text = str(raw or "").strip()
        low = text.lower()
        parts = text.split(maxsplit=1)
        head = parts[0].lower() if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""

        if head in {"local", "ladder", "copilot", "auto", "webui", "team", "status", "stop"}:
            return head, rest
        if any(w in low for w in ("关闭", "停止", "退出", "结束", "关掉")):
            return "stop", ""
        if any(w in low for w in ("面板", "webui", "指挥台", "网页")):
            return "webui", ""
        if any(w in low for w in ("纯军师", "切军师", "切换军师", "手动")):
            return "copilot", ""
        if any(w in low for w in ("自动托管", "切自动", "自动打")):
            return "auto", ""
        if any(w in low for w in ("天梯", "官服", "军师", "副驾驶")):
            return "ladder", rest
        if any(w in low for w in ("换队", "换阵容", "切换队伍", "切换阵容")):
            return "team", rest
        if any(w in low for w in ("状态", "战况", "胜率")):
            return "status", ""
        return "local", ""

    async def _ensure_webui_running(self) -> str:
        if not self.webui.is_running:
            self.webui.port = self._webui_port()
            try:
                await self.webui.start()
            except OSError as exc:
                logger.warning(f"[pokemon_battle] WebUI 启动失败: {exc}")
        return self.webui.url

    def _maybe_open_browser(self, url: str) -> None:
        if bool(self._setting_val("auto_open_browser", True)):
            try:
                webbrowser.open(url)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Command entry point
    # ------------------------------------------------------------------
    async def run(self, args: str, ctx: Optional[dict] = None) -> str:
        if isinstance(ctx, dict):
            # Capture fallback host references without overwriting chat_service
            for key in ("app", "brain", "tts", "model_gateway"):
                if ctx.get(key) is not None and self._ctx.get(key) is None:
                    self._ctx[key] = ctx[key]

        action, value = self._parse_intent(args)
        url = await self._ensure_webui_running()

        if action == "webui":
            try:
                webbrowser.open(url)
            except Exception:
                pass
            return f"已为你打开宝可梦战术指挥台 WebUI：{url}"

        if action == "stop":
            return await self.bridge.stop_session()

        if action == "copilot":
            self.bridge.set_ladder_control_mode("copilot")
            return f"已切换为纯军师建议模式（绝不自动代点，仅在 Live2D 桌面与 WebUI 报点）。指挥台：{url}"

        if action == "auto":
            if self.bridge.get_snapshot()["mode"] == "idle":
                try:
                    msg = await self.bridge.start_ladder_copilot(control_mode="auto")
                    self._maybe_open_browser(url)
                    return f"{msg}\n战术指挥台：{url}"
                except Exception as exc:
                    return f"未能启动官服自动托管：{exc}\n你也可以直接在指挥台里填账号启动：{url}"
            self.bridge.set_ladder_control_mode("auto")
            return f"已切换为自动托管模式（带拟人长考缓冲，网页点击可瞬间接管）。指挥台：{url}"

        if action == "team":
            chosen = self.bridge.select_team(value)
            return f"已切换出战阵容为【{chosen['name']}】。"

        if action == "status":
            snap = self.bridge.get_snapshot()
            block = self.bridge.build_context_block(max_age_sec=600.0)
            if block:
                return f"{block}\n战术指挥台：{url}"
            return f"宝可梦对战当前处于「{snap['mode']}」状态（连接：{snap['connection_state']}）。战术指挥台：{url}"

        if action == "ladder":
            try:
                msg = await self.bridge.start_ladder_copilot(username=value)
                self._maybe_open_browser(url)
                return f"{msg}\n战术指挥台：{url}"
            except Exception as exc:
                self._maybe_open_browser(url)
                return f"打开指挥台了（{url}），但官服连接需要补充信息：{exc}"

        # Default: local 1v1 battle
        try:
            msg = await self.bridge.start_local_battle()
            self._maybe_open_browser(url)
            return (
                f"{msg}\n"
                f"已为你准备同屏战术指挥台：{url}（左边可直接选名并向【{self.bridge.get_snapshot()['username']}】发起挑战，右边实时看分析，我在 Live2D 这边陪你解说！）"
            )
        except Exception as exc:
            return f"启动本地宝可梦对战失败：{exc}\n请检查插件设置中的「宝可梦项目目录」是否正确。"

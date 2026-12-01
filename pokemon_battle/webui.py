"""Standalone aiohttp WebUI server for the Pokemon Battle plugin.

Serves the single-page tactical cockpit (static/index.html), REST control
endpoints, and a real-time WebSocket stream pushing live battle state,
candidate scores, inference radar, countdown buffers, and Live2D commentary.
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Set

from aiohttp import web

try:
    from core.logger import get_logger
except ImportError:
    import logging as _logging

    def get_logger(name: str = "pokemon_battle"):
        return _logging.getLogger(name)

logger = get_logger()

STATIC_DIR = Path(__file__).resolve().parent / "static"

_BUILD_BATTLE_TEXT_NODE_SCRIPT = r"""
const path = require('path');
const dexPath = process.argv[1];
const { Dex } = require(dexPath);

function deepMerge(base, overlay) {
  if (!overlay || typeof overlay !== 'object') return base;
  if (!base || typeof base !== 'object') return overlay;
  const out = Array.isArray(base) ? base.slice() : Object.assign({}, base);
  for (const k of Object.keys(overlay)) {
    const v = overlay[k];
    if (v === null || v === undefined || v === '') continue;
    if (typeof v === 'object' && !Array.isArray(v) && typeof out[k] === 'object' && out[k] !== null && !Array.isArray(out[k])) {
      out[k] = deepMerge(out[k], v);
    } else {
      out[k] = v;
    }
  }
  return out;
}

const en = Dex.loadTextData('en');
let zh = null;
try { zh = Dex.loadTextData('zh-cn'); } catch (e) {}
const merged = zh ? deepMerge(en, zh) : en;
if (merged && merged.Default && merged.Default.default) {
  const d = merged.Default.default;
  if (!d.startBattle || d.startBattle.includes('Battle started')) {
    d.startBattle = '{TRAINER1} 与 {TRAINER2} 的对战开始了！';
  }
  if (!d.winBattle || d.winBattle.includes('won the battle')) {
    d.winBattle = '**{TRAINER}** 赢得了这场对战！';
  }
  if (!d.tieBattle || d.tieBattle.includes('Tie between')) {
    d.tieBattle = '{TRAINER1} 与 {TRAINER2} 打成了平局！';
  }
  if (!d.turn || d.turn.includes('Turn')) {
    d.turn = '== 第 {NUMBER} 回合 ==';
  }
  if (!d.fullName) {
    d.fullName = '{NICKNAME} ({SPECIES})';
  }
}
const jsonStr = JSON.stringify(merged);
const js =
  'window.BattleText = window.BattleText || {};\n' +
  'window.BattleText["en"] = ' + jsonStr + ';\n' +
  'window.BattleText["zh-cn"] = window.BattleText["en"];\n' +
  'window.BattleUIText = window.BattleUIText || {};\n' +
  'if (typeof exports !== "undefined") { exports.BattleText = window.BattleText; exports.BattleUIText = window.BattleUIText; }\n';
process.stdout.write(js);
"""


def compile_battle_text_js(project_dir: str) -> Optional[str]:
    """Compile complete Chinese+English Showdown BattleText JS from local dist/sim/dex."""
    dex_js = Path(project_dir) / "pokemon-showdown" / "dist" / "sim" / "dex.js"
    if not dex_js.exists():
        return None
    flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)) if sys.platform == "win32" else 0
    try:
        proc = subprocess.run(
            ["node", "-e", _BUILD_BATTLE_TEXT_NODE_SCRIPT, str(dex_js)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            creationflags=flags,
        )
        if proc.returncode == 0 and len(proc.stdout) > 1000:
            return proc.stdout
        logger.warning(f"[pokemon_battle] 编译战报文本失败 (rc={proc.returncode}): {proc.stderr[:200]}")
    except Exception as exc:
        logger.warning(f"[pokemon_battle] 编译战报文本异常: {exc}")
    return None


class PokemonBattleWebUI:
    """Lightweight aiohttp HTTP + WS server bound to 127.0.0.1."""

    def __init__(
        self,
        bridge,
        *,
        host: str = "127.0.0.1",
        port: int = 8790,
        on_toggle_commentary: Optional[Callable[[bool], bool]] = None,
        commentary_enabled_getter: Optional[Callable[[], bool]] = None,
    ):
        self.bridge = bridge
        self.host = str(host or "127.0.0.1").strip() or "127.0.0.1"
        self.port = int(port or 8790)
        self._on_toggle_commentary = on_toggle_commentary
        self._commentary_enabled_getter = commentary_enabled_getter

        self._app: Optional[web.Application] = None
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None
        self._client_app: Optional[web.Application] = None
        self._client_runner: Optional[web.AppRunner] = None
        self._client_site: Optional[web.TCPSite] = None
        self._client_port: int = int(getattr(bridge, "local_client_port", lambda: 8080)() or 8080)
        self._ws_clients: Set[web.WebSocketResponse] = set()
        self._started = False
        self._battle_text_cache: Dict[str, str] = {}
        self._battle_text_lock = asyncio.Lock()

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/"

    @property
    def client_port(self) -> int:
        return self._client_port

    @property
    def is_running(self) -> bool:
        return self._started

    def build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self._handle_index)
        app.router.add_get("/api/state", self._handle_state)
        app.router.add_get("/ws", self._handle_ws)
        app.router.add_post("/api/start_local", self._handle_start_local)
        app.router.add_post("/api/start_ladder", self._handle_start_ladder)
        app.router.add_post("/api/stop", self._handle_stop)
        app.router.add_post("/api/ladder_mode", self._handle_ladder_mode)
        app.router.add_post("/api/team", self._handle_select_team)
        app.router.add_post("/api/skip_countdown", self._handle_skip_countdown)
        app.router.add_post("/api/cancel_countdown", self._handle_cancel_countdown)
        app.router.add_post("/api/commentary_toggle", self._handle_commentary_toggle)
        app.router.add_post("/api/neural_toggle", self._handle_neural_toggle)
        return app

    def build_showdown_client_app(self) -> web.Application:
        """Root-mounted Showdown client app so /js/client-connection-worker.js & action.php work natively."""
        capp = web.Application()
        capp.router.add_route("*", "/{subpath:.*}", self._handle_showdown_client)
        return capp

    async def start(self) -> str:
        if self._started:
            return self.url
        self._app = self.build_app()
        self._runner = web.AppRunner(self._app, access_log=None)
        await self._runner.setup()

        # Bind WebUI with automatic fallback if Windows Hyper-V/WinNAT reserves the preferred port (Errno 13)
        webui_candidates = [self.port]
        for fb in (18790, 18791, 28790, 38790, 0):
            if fb not in webui_candidates:
                webui_candidates.append(fb)
        bound = False
        last_err: Optional[Exception] = None
        for wport in webui_candidates:
            try:
                site = web.TCPSite(self._runner, self.host, wport)
                await site.start()
                self._site = site
                socks = getattr(site, "_server", None)
                if wport == 0 and socks and getattr(socks, "sockets", None):
                    self.port = int(socks.sockets[0].getsockname()[1])
                else:
                    self.port = int(wport)
                bound = True
                break
            except OSError as exc:
                last_err = exc
                continue
        if not bound:
            await self._runner.cleanup()
            self._runner = None
            raise OSError(f"WebUI 无法绑定任何本地端口（最后错误：{last_err}）")

        # Start root-mounted Showdown client server (prefer configured cli_port 8080 for localStorage continuity)
        self._client_app = self.build_showdown_client_app()
        self._client_runner = web.AppRunner(self._client_app, access_log=None)
        await self._client_runner.setup()
        preferred = int(self.bridge.local_client_port() or 8080)
        candidates = [preferred]
        for fallback in (self.port + 1, self.port + 2, 0):
            if fallback not in candidates and fallback != self.port:
                candidates.append(fallback)
        for cport in candidates:
            try:
                site = web.TCPSite(self._client_runner, self.host, cport)
                await site.start()
                self._client_site = site
                # Resolve actual port if cport == 0
                socks = getattr(site, "_server", None)
                if cport == 0 and socks and getattr(socks, "sockets", None):
                    self._client_port = int(socks.sockets[0].getsockname()[1])
                else:
                    self._client_port = int(cport)
                logger.info(
                    f"[pokemon_battle] Showdown 本地对战客户端(含中文战报)已启动: http://{self.host}:{self._client_port}/"
                )
                break
            except OSError:
                continue

        self._started = True
        self.bridge.subscribe(self._push_to_clients)
        logger.info(f"[pokemon_battle] WebUI 战术指挥台已启动: {self.url}")
        return self.url

    async def stop(self) -> None:
        self.bridge.unsubscribe(self._push_to_clients)
        for ws in list(self._ws_clients):
            try:
                await ws.close()
            except Exception:
                pass
        self._ws_clients.clear()
        for runner in (self._client_runner, self._runner):
            if runner is not None:
                try:
                    await runner.cleanup()
                except Exception:
                    pass
        self._client_runner = None
        self._client_site = None
        self._client_app = None
        self._runner = None
        self._site = None
        self._app = None
        self._started = False

    def _enriched_snapshot(self) -> Dict[str, Any]:
        snap = self.bridge.get_snapshot()
        snap["webui_url"] = self.url
        srv_port = int(snap.get("local_server_port") or 8000)
        snap["local_client_port"] = self._client_port
        snap["local_client_url"] = (
            f"http://{self.host}:{self._client_port}/testclient-new.html?~~localhost:{srv_port}"
        )
        snap["commentary_enabled"] = (
            bool(self._commentary_enabled_getter())
            if callable(self._commentary_enabled_getter)
            else True
        )
        return snap

    async def _push_to_clients(self, _snapshot: Dict[str, Any]) -> None:
        if not self._ws_clients:
            return
        payload = json.dumps(self._enriched_snapshot(), ensure_ascii=False)
        dead = []
        for ws in list(self._ws_clients):
            try:
                await ws.send_str(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._ws_clients.discard(ws)

    async def _handle_index(self, _request: web.Request) -> web.Response:
        html_path = STATIC_DIR / "index.html"
        if not html_path.exists():
            return web.Response(text="Pokemon Battle WebUI static/index.html missing", status=404)
        return web.Response(
            text=html_path.read_text(encoding="utf-8"),
            content_type="text/html",
            charset="utf-8",
        )

    async def _handle_state(self, _request: web.Request) -> web.Response:
        return web.json_response(self._enriched_snapshot())

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=25.0)
        await ws.prepare(request)
        self._ws_clients.add(ws)
        try:
            await ws.send_str(json.dumps(self._enriched_snapshot(), ensure_ascii=False))
            async for msg in ws:
                if msg.type == web.WSMsgType.TEXT and msg.data.strip() == "ping":
                    await ws.send_str(json.dumps({"pong": True}))
        finally:
            self._ws_clients.discard(ws)
        return ws

    @staticmethod
    async def _read_json(request: web.Request) -> Dict[str, Any]:
        try:
            body = await request.json()
            return body if isinstance(body, dict) else {}
        except Exception:
            return {}

    async def _handle_start_local(self, request: web.Request) -> web.Response:
        data = await self._read_json(request)
        try:
            msg = await self.bridge.start_local_battle(
                username=str(data.get("username") or "").strip()
            )
            return web.json_response({"ok": True, "message": msg, "state": self._enriched_snapshot()})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_start_ladder(self, request: web.Request) -> web.Response:
        data = await self._read_json(request)
        try:
            msg = await self.bridge.start_ladder_copilot(
                username=str(data.get("username") or "").strip(),
                password=str(data.get("password") or ""),
                control_mode=str(data.get("control_mode") or "").strip(),
            )
            return web.json_response({"ok": True, "message": msg, "state": self._enriched_snapshot()})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_stop(self, _request: web.Request) -> web.Response:
        msg = await self.bridge.stop_session()
        return web.json_response({"ok": True, "message": msg, "state": self._enriched_snapshot()})

    async def _handle_ladder_mode(self, request: web.Request) -> web.Response:
        data = await self._read_json(request)
        mode = self.bridge.set_ladder_control_mode(str(data.get("mode") or "copilot"))
        return web.json_response({"ok": True, "mode": mode, "state": self._enriched_snapshot()})

    async def _handle_select_team(self, request: web.Request) -> web.Response:
        data = await self._read_json(request)
        team = self.bridge.select_team(data.get("index", data.get("name", 0)))
        return web.json_response({"ok": True, "team": team, "state": self._enriched_snapshot()})

    async def _handle_skip_countdown(self, _request: web.Request) -> web.Response:
        ok = self.bridge.skip_pending_countdown()
        return web.json_response({"ok": ok})

    async def _handle_cancel_countdown(self, _request: web.Request) -> web.Response:
        ok = self.bridge.cancel_pending_action()
        return web.json_response({"ok": ok, "state": self._enriched_snapshot()})

    async def _handle_commentary_toggle(self, request: web.Request) -> web.Response:
        data = await self._read_json(request)
        enabled = bool(data.get("enabled", True))
        if callable(self._on_toggle_commentary):
            enabled = bool(self._on_toggle_commentary(enabled))
        await self._push_to_clients(self.bridge.get_snapshot())
        return web.json_response({"ok": True, "commentary_enabled": enabled})

    async def _handle_neural_toggle(self, request: web.Request) -> web.Response:
        data = await self._read_json(request)
        enabled = self.bridge.set_neural_enabled(bool(data.get("enabled", True)))
        await self._push_to_clients(self.bridge.get_snapshot())
        return web.json_response({"ok": True, "neural_enabled": enabled})

    async def _get_compiled_battle_text(self, project_dir: str) -> Optional[str]:
        cached = self._battle_text_cache.get(project_dir)
        if cached:
            return cached
        async with self._battle_text_lock:
            cached = self._battle_text_cache.get(project_dir)
            if cached:
                return cached
            compiled = await asyncio.to_thread(compile_battle_text_js, project_dir)
            if compiled:
                self._battle_text_cache[project_dir] = compiled
            return compiled

    async def _handle_showdown_client(self, request: web.Request) -> web.StreamResponse:
        """Serve local Showdown web client with full Chinese+English BattleText & local auth."""
        subpath = str(request.match_info.get("subpath") or "").lstrip("/")

        if request.method == "OPTIONS":
            return web.Response(
                status=200,
                headers={
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                    "Access-Control-Allow-Headers": "*",
                },
            )

        # Handle Showdown local login/getassertion action.php
        if subpath.endswith("action.php") or request.path.endswith("action.php"):
            qs = dict(request.query)
            post_qs: Dict[str, str] = {}
            if request.method == "POST":
                try:
                    raw_body = await request.text()
                    parsed_post = urllib.parse.parse_qs(raw_body)
                    post_qs = {k: v[0] for k, v in parsed_post.items() if v}
                except Exception:
                    pass
            act = qs.get("act") or post_qs.get("act") or ""
            name = (
                qs.get("name")
                or post_qs.get("name")
                or qs.get("userid")
                or post_qs.get("userid")
                or "admin"
            )
            if act == "getassertion":
                body = "authed"
            elif act == "login":
                body = "]" + json.dumps(
                    {
                        "actionsuccess": True,
                        "curuser": {"loggedin": True, "username": name},
                        "assertion": "authed",
                    }
                )
            else:
                body = "]" + json.dumps({"actionsuccess": True})
            return web.Response(
                text=body,
                content_type="text/plain",
                charset="utf-8",
                headers={"Access-Control-Allow-Origin": "*"},
            )

        pdir = self.bridge.project_dir()
        client_root = (Path(pdir) / "pokemon-showdown-client").resolve()
        play_root = (client_root / "play.pokemonshowdown.com").resolve()

        # Intercept empty stub data/text/en.js & zh-cn.js with complete compiled BattleText!
        norm_sub = subpath.lower()
        if norm_sub in ("data/text/en.js", "data/text/zh-cn.js"):
            compiled = await self._get_compiled_battle_text(pdir)
            if compiled:
                return web.Response(
                    text=compiled,
                    content_type="application/javascript",
                    charset="utf-8",
                    headers={
                        "Access-Control-Allow-Origin": "*",
                        "Cache-Control": "no-cache",
                    },
                )

        if not subpath or subpath == "index.html":
            srv_port = int(self.bridge.local_server_port())
            raise web.HTTPFound(f"/testclient-new.html?~~localhost:{srv_port}")

        target: Optional[Path] = None
        for base in (play_root, client_root):
            try:
                cand = (base / subpath).resolve()
                cand.relative_to(base)
                if cand.is_file():
                    target = cand
                    break
            except Exception:
                continue

        if target is None:
            return web.Response(text="Not Found", status=404)

        ctype, _ = mimetypes.guess_type(str(target))
        if target.suffix.lower() == ".js":
            ctype = "application/javascript"
        elif target.suffix.lower() == ".css":
            ctype = "text/css"
        return web.FileResponse(
            target,
            headers={
                "Access-Control-Allow-Origin": "*",
                **({"Content-Type": ctype} if ctype else {}),
            },
        )

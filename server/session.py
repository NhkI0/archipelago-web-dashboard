"""
Per-browser AP WebSocket sessions.

A browser cookie ("bag") can hold several logged-in slots at once, each its
own AP WebSocket connection, reusing one cached room password across all of
them. /api/hint issues `!hint <item>` / `!hint_location <location>` chat
commands on a given slot's socket; the AP server charges its hint points and
broadcasts the result, which the persistent Tracker connection picks up.

When `world` is given, each connection also feeds its own slot's checks and
received items into `WorldState` live instead of waiting on RoomPoller's poll
cycle (a harmless no-op duplicate in self-hosted mode).

When `tracker` is given, the first login claims its observer duty (subscribes
to every slot's hint/status keys, stops Tracker's placeholder). On logout,
duty passes to another logged-in session, or back to Tracker if none remain.

When `deathlink` is given (archipelago.gg rooms only), a login as a
DeathLink-enabled slot tags its Connect with "DeathLink" and feeds Bounces
into the shared `DeathLinkCounter`, see server/deathlink.py for why.

archipelago.gg can restart a room on a new port without closing the old one,
so `set_port` moves every open connection over in place (same sid, new socket)
instead of waiting for a drop that may never come.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import uuid
from dataclasses import dataclass, field
from typing import Any

import websockets

from .deathlink import DeathLinkCounter
from .hint_usage import HintUsageStore
from .multidata import MultiData
from .state import WorldState
from .tracker import Tracker

log = logging.getLogger("ap.session")


def _render_print_json(parts: list[dict], md: "MultiData | None") -> str:
    """Resolve typed PrintJSON parts (player_id/item_id/location_id) to names."""
    out: list[str] = []
    for p in parts or []:
        ptype = p.get("type") or "text"
        text = p.get("text") or ""
        if md is None or ptype in ("text", "color"):
            out.append(text)
            continue
        try:
            num = int(text)
        except (TypeError, ValueError):
            out.append(text)
            continue
        if ptype == "player_id":
            slot = md.slots.get(num)
            out.append(slot.name if slot else text)
        elif ptype == "item_id":
            recv = int(p.get("player") or 0)
            out.append(md.item_name(recv, num))
        elif ptype == "location_id":
            send = int(p.get("player") or 0)
            out.append(md.location_name(send, num))
        else:
            out.append(text)
    return "".join(out)


@dataclass
class Session:
    sid: str
    slot: str
    ws: "websockets.WebSocketClientProtocol"
    bag_id: str = ""  # the browser cookie this connection belongs to
    inbox: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=64))
    hint_points: int = 0
    last_text: str = ""
    slot_num: int | None = None  # resolved at login; None if slot isn't in multidata
    deathlink: bool = False  # True if this login's Connect was tagged "DeathLink"
    game: str = ""  # replayed on a port move
    uri: str = ""  # the AP address this socket is on

    async def close(self) -> None:
        try:
            await self.ws.close()
        except Exception:
            pass


# Bounds how many AP sockets one browser cookie can spin up.
MAX_SLOTS_PER_BAG = 8


class SessionManager:
    def __init__(
        self,
        host: str = "localhost",
        port: int = 38281,
        multidata: "MultiData | None" = None,
        secure: bool = False,
        hint_usage: "HintUsageStore | None" = None,
        world: "WorldState | None" = None,
        tracker: "Tracker | None" = None,
        deathlink: "DeathLinkCounter | None" = None,
    ) -> None:
        self._scheme = "wss" if secure else "ws"
        self._host = host
        self.uri = f"{self._scheme}://{host}:{port}"
        self._sessions: dict[str, Session] = {}  # per-connection sid -> Session
        self._bags: dict[str, list[str]] = {}  # bag id (cookie value) -> [connection sid, ...]
        self._bag_password: dict[str, str] = {}  # bag id -> room password, cached from the first login
        self._lock = asyncio.Lock()
        self.multidata = multidata
        self.hint_usage = hint_usage  # archipelago.gg rooms only; see hint_usage.py
        self.world = world  # optional; see module docstring
        self.tracker = tracker  # self-hosted only; see module docstring
        self._observer_sid: str | None = None
        self.deathlink = deathlink  # optional; see module docstring

    def get(self, sid: str) -> Session | None:
        return self._sessions.get(sid)

    def bag_sessions(self, bag_id: str) -> list[Session]:
        """Every slot connection currently open under this browser cookie."""
        out = []
        for sid in self._bags.get(bag_id, []):
            sess = self._sessions.get(sid)
            if sess is not None:
                out.append(sess)
        return out

    def bag_slot_names(self, bag_id: str) -> set[str]:
        return {s.slot for s in self.bag_sessions(bag_id)}

    def get_in_bag(self, bag_id: str, slot: str) -> Session | None:
        for sid in self._bags.get(bag_id, []):
            sess = self._sessions.get(sid)
            if sess is not None and sess.slot == slot:
                return sess
        return None

    def _forget(self, sess: Session) -> None:
        """Drop one connection from both the sid table and its bag."""
        self._sessions.pop(sess.sid, None)
        if (self.world is not None and sess.slot_num is not None
                and not any(s.slot_num == sess.slot_num for s in self._sessions.values())):
            self.world.clear_live_hint_points(sess.slot_num)
        bag_list = self._bags.get(sess.bag_id)
        if bag_list and sess.sid in bag_list:
            bag_list.remove(sess.sid)
            if not bag_list:
                del self._bags[sess.bag_id]
                self._bag_password.pop(sess.bag_id, None)

    async def _send_hint_status_subscription(self, sess: Session) -> None:
        """Upgrade this session to full observer duty: subscribe to every
        slot's hint/status keys, same as Tracker's own observer connection."""
        if self.world is None:
            return
        keys = []
        for slot in self.world.slots.values():
            keys.append(f"_read_hints_0_{slot.slot}")
            keys.append(f"_read_client_status_0_{slot.slot}")
        await sess.ws.send(json.dumps([{"cmd": "Get", "keys": keys}]))
        await sess.ws.send(json.dumps([{"cmd": "SetNotify", "keys": keys}]))

    async def _handle_session_gone(self, sid: str) -> None:
        """Reassign observer duty if the departing session held it."""
        if sid != self._observer_sid:
            return
        self._observer_sid = None
        other = next(iter(self._sessions.items()), None)
        if other is not None:
            other_sid, other_sess = other
            self._observer_sid = other_sid
            await self._send_hint_status_subscription(other_sess)
        elif self.tracker is not None:
            await self.tracker.release_observer()

    async def login(self, slot: str, password: str = "", game: str = "", bag_id: str | None = None) -> tuple[str, Session]:
        """Open one slot connection; without `bag_id` mints a fresh bag, with one it joins that bag."""
        # Decided up front so the tag rides the initial Connect, not a follow-up.
        slot_info = self.multidata.slot_by_name(slot) if self.multidata else None
        wants_deathlink = (
            self.deathlink is not None
            and slot_info is not None
            and self.multidata.deathlink_enabled(slot_info.slot)
        )
        uri = self.uri
        ws, packet = await self._open(uri, slot, password, game, wants_deathlink)

        sid = secrets.token_urlsafe(24)
        resolved_bag_id = bag_id or secrets.token_urlsafe(24)
        # hint_points sometimes ships on Connected otherwise it lands on the next RoomUpdate.
        hp = int(packet.get("hint_points", 0) or 0)
        sess = Session(sid=sid, slot=slot, ws=ws, bag_id=resolved_bag_id, hint_points=hp,
                        slot_num=slot_info.slot if slot_info else None,
                        deathlink=wants_deathlink, game=game, uri=uri)
        self._sessions[sid] = sess
        self._bags.setdefault(resolved_bag_id, []).append(sid)
        self._bag_password[resolved_bag_id] = password
        self._apply_connected(sess, packet)
        if wants_deathlink and self.deathlink is not None:
            self.deathlink.note_session_open()
        asyncio.create_task(self._pump(sess), name=f"sess-{sid[:8]}")
        if self.tracker is not None and self._observer_sid is None:
            if await self.tracker.try_claim_observer():
                self._observer_sid = sid
                await self._send_hint_status_subscription(sess)
        # The port moved while we were connecting.
        async with self._lock:
            if sess.uri != self.uri and self._sessions.get(sid) is sess:
                await self._migrate(sess)
                if self._sessions.get(sid) is not sess:
                    raise ConnectionError(f"AP server moved and {self.uri} is unreachable")
        return resolved_bag_id, sess

    async def _open(self, uri: str, slot: str, password: str, game: str,
                    deathlink: bool) -> tuple[Any, dict]:
        """Connect and log one slot in; returns the socket and its Connected packet."""
        tags = ["TextOnly"] + (["DeathLink"] if deathlink else [])
        try:
            ws = await websockets.connect(uri, max_size=2**24)
        except (OSError, asyncio.TimeoutError, websockets.exceptions.WebSocketException) as e:
            raise ConnectionError(f"AP server unreachable at {uri}: {e}") from e
        try:
            await asyncio.wait_for(ws.recv(), timeout=10)  # RoomInfo
        except asyncio.TimeoutError:
            await ws.close()
            raise ConnectionError(f"AP server at {uri} sent no RoomInfo")

        await ws.send(json.dumps([{
            "cmd": "Connect",
            "password": password,
            "game": game or "Archipelago",
            "name": slot,
            "uuid": str(uuid.uuid4()),
            "tags": tags,
            "version": {"major": 0, "minor": 6, "build": 7, "class": "Version"},
            "items_handling": 0b111,  # receive ReceivedItems (see _pump)
        }]))

        # Wait for Connected/Refused
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=8)
        except asyncio.TimeoutError:
            await ws.close()
            raise PermissionError("server did not reply to Connect")

        for packet in json.loads(raw):
            cmd = packet.get("cmd")
            if cmd == "Connected":
                return ws, packet
            if cmd == "ConnectionRefused":
                await ws.close()
                raise PermissionError(", ".join(packet.get("errors", []) or ["refused"]))

        await ws.close()
        raise PermissionError("unexpected reply from server")

    def _apply_connected(self, sess: Session, packet: dict) -> None:
        if self.world is not None and sess.slot_num is not None:
            cl = packet.get("checked_locations")
            if isinstance(cl, list):
                self.world.apply_slot_checks(sess.slot_num, [int(x) for x in cl], replace=True)
            if "hint_points" in packet:
                self.world.set_live_hint_points(sess.slot_num, sess.hint_points)

    async def set_port(self, port: int) -> None:
        """Move every open connection to a new AP port, keeping sids."""
        async with self._lock:
            uri = f"{self._scheme}://{self._host}:{port}"
            if uri == self.uri:
                return
            log.info("AP port changed; moving %d session(s) to %s", len(self._sessions), uri)
            self.uri = uri
            results = await asyncio.gather(
                *(self._migrate(s) for s in list(self._sessions.values())), return_exceptions=True)
            for r in results:
                if isinstance(r, Exception):
                    log.warning("session move failed: %s", r)

    async def _migrate(self, sess: Session) -> None:
        """Swap one session's socket for a fresh login on `self.uri`; logs it out on failure."""
        uri = self.uri
        password = self._bag_password.get(sess.bag_id, "")
        try:
            ws, packet = await self._open(uri, sess.slot, password, sess.game, sess.deathlink)
        except Exception as e:
            log.warning("session %s could not move to %s: %s", sess.sid[:8], uri, e)
            await self.logout_slot(sess.sid)
            return
        if self._sessions.get(sess.sid) is not sess:
            await ws.close()  # logged out meanwhile
            return
        old_ws = sess.ws
        sess.ws, sess.uri = ws, uri
        if "hint_points" in packet:
            sess.hint_points = int(packet["hint_points"] or 0)
        self._apply_connected(sess, packet)
        asyncio.create_task(self._pump(sess), name=f"sess-{sess.sid[:8]}")
        try:
            await old_ws.close()
        except Exception:
            pass
        if sess.sid == self._observer_sid:
            await self._send_hint_status_subscription(sess)

    async def add_slot(self, bag_id: str, slot: str, game: str = "") -> Session:
        """Log another slot into an already-logged-in bag, reusing its cached room password."""
        password = self._bag_password.get(bag_id, "")
        _, sess = await self.login(slot, password, game, bag_id=bag_id)
        return sess

    async def logout_slot(self, sid: str) -> None:
        """Close one slot connection (used for both single-slot removal and,
        by `logout_bag`, a full logout)."""
        sess = self._sessions.get(sid)
        if sess:
            self._note_deathlink_session_closed(sess)
            self._forget(sess)
            await sess.close()
        await self._handle_session_gone(sid)

    async def logout_bag(self, bag_id: str) -> None:
        for sid in list(self._bags.get(bag_id, [])):
            await self.logout_slot(sid)

    def _note_deathlink_session_closed(self, sess: Session) -> None:
        # Idempotent (clears sess.deathlink) so both logout() and _pump()'s
        # finally can call this for the same session without double-counting.
        if sess.deathlink and self.deathlink is not None:
            self.deathlink.note_session_close()
            sess.deathlink = False

    async def send_hint(self, sid: str, kind: str, target: str) -> dict[str, Any]:
        sess = self._sessions.get(sid)
        if not sess:
            return {"ok": False, "error": "session expired"}
        if kind == "item":
            cmd = f"!hint {target}"
        elif kind == "location":
            cmd = f"!hint_location {target}"
        else:
            return {"ok": False, "error": f"unknown hint kind {kind!r}"}

        log.info("send_hint sid=%s slot=%s -> %r (hp=%d)", sid[:8], sess.slot, cmd, sess.hint_points)
        hint_points_before = sess.hint_points
        await sess.ws.send(json.dumps([{"cmd": "Say", "text": cmd}]))
        # Drain any replies that arrive within a window: AP often emits
        # several PrintJSON lines (chat echo, error, hint result).
        replies: list[str] = []
        deadline = asyncio.get_event_loop().time() + 4
        while True:
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                break
            try:
                replies.append(await asyncio.wait_for(sess.inbox.get(), timeout=remaining))
            except asyncio.TimeoutError:
                break
        log.info("send_hint sid=%s replies=%r", sid[:8], replies)

        # A real balance drop means the hint was genuinely paid for (never
        # inferred from reply text).
        if self.hint_usage is not None and sess.hint_points < hint_points_before:
            slot_info = self.multidata.slot_by_name(sess.slot) if self.multidata else None
            if slot_info is not None:
                self.hint_usage.record_used(slot_info.slot)
        if not replies:
            return {"ok": True, "queued": True}
        return {"ok": True, "reply": replies[-1], "all": replies}

    async def _pump(self, sess: Session) -> None:
        ws = sess.ws
        try:
            async for raw in ws:
                for packet in json.loads(raw):
                    cmd = packet.get("cmd")
                    if cmd == "RoomUpdate":
                        if "hint_points" in packet:
                            hp = packet["hint_points"]
                            if isinstance(hp, dict):
                                for v in hp.values():
                                    sess.hint_points = int(v)
                                    break
                            else:
                                try:
                                    sess.hint_points = int(hp)
                                except Exception:
                                    pass
                            if self.world is not None and sess.slot_num is not None:
                                self.world.set_live_hint_points(sess.slot_num, sess.hint_points)
                        if self.world is not None and sess.slot_num is not None:
                            cl = packet.get("checked_locations")
                            if isinstance(cl, list):
                                self.world.apply_slot_checks(sess.slot_num, [int(x) for x in cl], replace=False)
                    elif cmd == "ReceivedItems" and self.world is not None:
                        # `player` is the finder's slot, not us; marking their
                        # check feeds our received-items log for free.
                        for item in packet.get("items") or []:
                            try:
                                sender_slot = int(item["player"])
                                location_id = int(item["location"])
                            except (KeyError, TypeError, ValueError):
                                continue
                            self.world.apply_slot_checks(sender_slot, [location_id], replace=False)
                    elif cmd == "PrintJSON":
                        text = _render_print_json(packet.get("data") or [], self.multidata)
                        sess.last_text = text
                        log.info("session %s PrintJSON type=%s text=%r", sess.sid[:8], packet.get("type"), text)
                        try:
                            sess.inbox.put_nowait(text)
                        except asyncio.QueueFull:
                            pass
                        # Goal is room-wide; Hint only if our slot is involved.
                        if self.world is not None and packet.get("type") in ("Hint", "Goal"):
                            self.world.apply_print_json(packet)
                        # ItemSend is room-wide too: any check on the team
                        # reaches us, not just our own slot's.
                        if self.world is not None and packet.get("type") == "ItemSend":
                            item = packet.get("item") or {}
                            try:
                                finder_slot = int(item["player"])
                                location_id = int(item["location"])
                            except (KeyError, TypeError, ValueError):
                                pass
                            else:
                                self.world.apply_slot_checks(finder_slot, [location_id], replace=False)
                    elif cmd == "Retrieved" and self.world is not None:
                        # Only arrives if we subscribed (see _send_hint_status_subscription).
                        for key, value in (packet.get("keys") or {}).items():
                            if key.startswith("_read_hints_"):
                                self.world.apply_hint_store(key, value)
                            elif key.startswith("_read_client_status_"):
                                self.world.apply_client_status(key, value)
                    elif cmd == "SetReply" and self.world is not None:
                        key = packet.get("key")
                        if key and key.startswith("_read_hints_"):
                            self.world.apply_hint_store(key, packet.get("value"))
                        elif key and key.startswith("_read_client_status_"):
                            self.world.apply_client_status(key, packet.get("value"))
                    elif cmd == "Bounced" and sess.deathlink and self.deathlink is not None:
                        if "DeathLink" in (packet.get("tags") or []):
                            data = packet.get("data") or {}
                            who = str(data.get("source") or "unknown")
                            if self.deathlink.record(who, data.get("time")) and self.world is not None:
                                self.world.apply_death(who, data.get("cause"))
                    else:
                        log.debug("session %s packet cmd=%s", sess.sid[:8], cmd)
        except Exception as e:
            log.info("session %s closed: %s", sess.sid[:8], e)
        finally:
            # A port move swapped the socket; the new pump owns the session now.
            if sess.ws is ws:
                self._forget(sess)
                await self._handle_session_gone(sess.sid)
                self._note_deathlink_session_closed(sess)

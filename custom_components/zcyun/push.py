"""智城云 SockJS/STOMP 实时推送客户端。

官方 H5 SDK 使用的通道为 ws.zcyun.cn/webSocketServer，外层 SockJS、
内层 STOMP。设备状态通过 /user/queue/device/post 主动推送，无需轮询。
"""
import asyncio
from contextlib import suppress
import hashlib
import json
import logging
import uuid
from urllib.parse import quote

import aiohttp
from aiohttp import WSMsgType as WMsgType

_LOGGER = __name__
_LOG = logging.getLogger(_LOGGER)

WS_URL = "ws://ws.zcyun.cn/webSocketServer/000/{session}/websocket?id={account}"
LOGIN_DEST = "/app/login"
HEARTBEAT_DEST = "/app/heartBeat"
USER_DEST = "/user/queue/user/opt"
DEVICE_DEST = "/user/queue/device/post"


class ZcyunPushClient:
    """维护实时连接、登录、心跳与自动重连。"""

    def __init__(self, account, password, platform_id, did, on_status, on_connection):
        self._account = account
        self._password_md5 = hashlib.md5(password.encode()).hexdigest()
        self._platform_id = platform_id
        self._did = did
        self._on_status = on_status
        self._on_connection = on_connection
        self._task = None
        self._session = None
        self._ws = None
        self.connected = False

    async def async_start(self):
        self._task = asyncio.create_task(self._run())

    async def async_stop(self):
        if self._task:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
        await self._async_close()

    async def _async_close(self):
        if self._ws is not None:
            await self._ws.close()
            self._ws = None
        if self._session is not None:
            await self._session.close()
            self._session = None

    @staticmethod
    def _frame(command, headers=None, body=""):
        headers = dict(headers or {})
        if body:
            headers.setdefault("content-length", str(len(body.encode())))
        text = command + "\n"
        text += "".join(f"{key}:{value}\n" for key, value in headers.items())
        return text + "\n" + body + "\x00"

    async def _send(self, command, headers=None, body=""):
        await self._ws.send_str(json.dumps([self._frame(command, headers, body)]))

    @staticmethod
    def _parse_stomp(text):
        if not text or text in {"o", "h"}:
            return None
        if text.startswith("c"):
            raise ConnectionError("SockJS 关闭连接")
        if text.startswith("a["):
            try:
                messages = json.loads(text[1:])
            except ValueError:
                return None
            if not messages:
                return None
            text = messages[0]
        command, _, rest = text.partition("\n")
        header_text, _, body = rest.partition("\n\n")
        headers = {}
        for line in header_text.splitlines():
            key, sep, value = line.partition(":")
            if sep:
                headers[key] = value
        body = body.removesuffix("\x00")
        return command, headers, body

    async def _run(self):
        delay = 2
        while True:
            try:
                await self._connect_once()
                delay = 2
            except asyncio.CancelledError:
                raise
            except Exception as err:
                self.connected = False
                self._on_connection(False)
                _LOG.warning("zcyun 推送连接断开，%s 秒后重连: %s", delay, err)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
            finally:
                await self._async_close()

    async def _connect_once(self):
        url = WS_URL.format(session=uuid.uuid4().hex, account=quote(self._account))
        timeout = aiohttp.ClientTimeout(total=0, connect=15, sock_read=None)
        self._session = aiohttp.ClientSession(timeout=timeout)
        self._ws = await self._session.ws_connect(
            url, heartbeat=None, autoping=True,
            headers={
                "Origin": "http://ws.zcyun.cn",
                "User-Agent": "Mozilla/5.0",
            },
        )
        self.connected = True
        self._on_connection(True)
        await self._send(
            "CONNECT",
            {"id": self._account, "accept-version": "1.1,1.0", "heart-beat": "10000,10000"},
        )
        await self._wait_command("CONNECTED")
        await self._send("SUBSCRIBE", {"id": "user", "destination": USER_DEST})
        await self._send("SUBSCRIBE", {"id": "device", "destination": DEVICE_DEST})
        login = {
            "id": self._account,
            "cmd": "login",
            "mid": 1,
            "type": 1,
            "usr": self._account,
            "platformId": self._platform_id,
            "pwd": self._password_md5,
            "kickType": 2,
            "loginType": 2,
        }
        await self._send(
            "SEND",
            {
                "id": self._account,
                "accept-version": "1.1,1.0",
                "heart-beat": "10000,10000",
                "destination": LOGIN_DEST,
            },
            json.dumps(login, separators=(",", ":")),
        )
        await self._wait_login()
        _LOG.info("zcyun 实时推送已登录: %s", self._account)
        query = {"id": self._account, "cmd": "query", "mid": 2, "to": self._did}
        await self._send(
            "SEND",
            {"id": self._account, "destination": "/app/query"},
            json.dumps(query, separators=(",", ":")),
        )
        await self._listen()

    async def _wait_command(self, expected):
        async for raw in self._ws:
            if raw.type == WMsgType.TEXT:
                parsed = self._parse_stomp(raw.data)
                if parsed and parsed[0] == expected:
                    return
        raise ConnectionError(f"未收到 {expected}")

    async def _wait_login(self):
        async for raw in self._ws:
            if raw.type != WMsgType.TEXT:
                continue
            parsed = self._parse_stomp(raw.data)
            if not parsed:
                continue
            _, headers, body = parsed
            if headers.get("destination") != USER_DEST:
                continue
            try:
                envelope = json.loads(body)
                result = json.loads(envelope.get("message", "{}"))
            except (ValueError, TypeError):
                continue
            status = envelope.get("status")
            _LOG.debug("zcyun 登录响应: status=%s result=%s", status, result)
            if status == 6 and str(result.get("success")) == "1":
                return
            if status == 7:
                raise ConnectionError(f"推送登录失败: {result.get('msg', 'unknown')}")
        raise ConnectionError("登录期间连接关闭")

    async def _listen(self):
        heartbeat = asyncio.create_task(self._heartbeat_loop())
        try:
            async for raw in self._ws:
                if raw.type == WMsgType.TEXT:
                    self._handle_message(raw.data)
                elif raw.type in (WMsgType.CLOSED, WMsgType.CLOSING):
                    raise ConnectionError("推送连接已关闭")
                elif raw.type == WMsgType.ERROR:
                    raise ConnectionError(str(self._ws.exception()))
        finally:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat

    async def _heartbeat_loop(self):
        while True:
            await asyncio.sleep(30)
            body = json.dumps({"id": self._account, "cmd": "hb", "data": 0})
            await self._send(
                "SEND", {"id": self._account, "destination": HEARTBEAT_DEST}, body
            )

    def _handle_message(self, text):
        parsed = self._parse_stomp(text)
        if not parsed:
            return
        _, headers, body = parsed
        if headers.get("destination") != DEVICE_DEST:
            return
        try:
            envelope = json.loads(body)
            message = json.loads(envelope.get("message", "{}"))
        except (ValueError, TypeError):
            _LOG.debug("忽略无法解析的推送: %s", body)
            return
        if message.get("cmd") != "post" or str(message.get("from")) != str(self._did):
            return
        attrs = message.get("as")
        if isinstance(attrs, dict) and attrs:
            # info 级别打印实际推送的 aid，便于现场核对哪些信号实时翻转。
            # 心跳帧走 /app/heartBeat 不会进这里，只有设备状态推送才打印，不会刷屏。
            kv = " ".join(f"{k}={v}" for k, v in attrs.items())
            _LOG.info("zcyun 推送帧 did=%s: %s", self._did, kv)
            self._on_status({str(key): value for key, value in attrs.items()})

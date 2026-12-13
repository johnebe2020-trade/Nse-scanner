"""Dhan Live Market Feed (websocket) - shared price feed for the paper strategies.

No extra packages: a small websocket client built on the standard library only.
  * runs in a background thread, reconnects by itself, re-subscribes after a reconnect
  * keeps the latest tick of every subscribed instrument (price, volume, OI, best bid / ask)
  * a strategy reads ticks with feed.get(...) and falls back to the REST quote when feed.healthy() is False
Packet layout: Dhan docs v2 "Live Market Feed" (little endian, 8 byte header)."""
import os, ssl, socket, struct, time, json, base64, hashlib, threading
from urllib.parse import urlparse

URL = "wss://api-feed.dhan.co?version=2&token={token}&clientId={client}&authType=2"
MODES = {"ticker": (15, 16), "quote": (17, 18), "full": (21, 22)}      # (subscribe, unsubscribe)
SEG = {"IDX_I": 0, "NSE_EQ": 1, "NSE_FNO": 2, "NSE_CURRENCY": 3, "BSE_EQ": 4,
       "MCX_COMM": 5, "BSE_CURRENCY": 7, "BSE_FNO": 8}
SIZE = {2: 16, 4: 50, 5: 12, 6: 16, 8: 162, 50: 10}                     # packet length by response code
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
IDLE_LIMIT = 45                    # no byte at all for this long -> reconnect (server pings every 10 s)
FATAL = set(range(805, 815))       # disconnect reasons that retrying cannot fix (805 = too many connections)


class Feed:
    def __init__(self, client_id, token, log=print, url=None):
        self.url = url or URL.format(token=token, client=client_id)
        self.log = log
        self.ticks = {}            # (segment byte, security id) -> dict
        self.by_id = {}            # security id -> dict (backup lookup)
        self.subs = {}             # (segment name, security id) -> mode
        self.connected = False
        self.fatal = None          # set when retrying is pointless (reason text)
        self.last_packet = 0.0
        self.n_packets = 0
        self.segments_seen = set()
        self._sock = None
        self._buf = b""
        self._last_rx = 0.0
        self._lock = threading.Lock()
        self._stop = False
        self._thread = None

    # ---------- public ----------
    def start(self):
        if not self._thread:
            self._thread = threading.Thread(target=self._run, daemon=True, name="dhan-feed")
            self._thread.start()
        return self

    def stop(self):
        self._stop = True
        try:
            self._send(8, b"")      # websocket close frame
        except Exception:
            pass
        try:
            if self._sock:
                self._sock.close()
        except Exception:
            pass

    def healthy(self, max_age=15):
        return bool(self.connected and not self.fatal and time.time() - self.last_packet <= max_age)

    def subscribe(self, items, mode="quote"):
        """items: [(segment name, security id)]. Remembered, so a reconnect re-subscribes."""
        new = []
        for seg, sid in items:
            k = (seg, int(sid))
            order = {"ticker": 0, "quote": 1, "full": 2}
            if k in self.subs and order[self.subs[k]] >= order[mode]:
                continue
            self.subs[k] = mode
            new.append(k)
        if new and self.connected:
            try:
                self._send_subs(new, mode)
            except Exception as e:
                self.log(f"feed subscribe error: {e}")

    def unsubscribe(self, items):
        for seg, sid in items:
            k = (seg, int(sid))
            mode = self.subs.pop(k, None)
            if mode and self.connected:
                try:
                    self._send_json(MODES[mode][1], [k])
                except Exception as e:
                    self.log(f"feed unsubscribe error: {e}")

    def get(self, seg, sid, max_age=None):
        t = self.ticks.get((SEG[seg], int(sid))) or self.by_id.get(int(sid))
        if t is None:
            return None
        if max_age is not None and time.time() - t["ts"] > max_age:
            return None
        return t

    def status(self):
        return (f"connected={self.connected} packets={self.n_packets} ticks={len(self.ticks)} "
                f"segments={sorted(self.segments_seen)} fatal={self.fatal}")

    # ---------- connection ----------
    def _run(self):
        wait = 1
        while not self._stop and not self.fatal:
            try:
                self._connect()
                wait = 1
                self.log("Live feed connected")
                self._resubscribe()
                self._loop()
            except Exception as e:
                if not self._stop:
                    self.log(f"Live feed down: {e}")
            self.connected = False
            try:
                if self._sock:
                    self._sock.close()
            except Exception:
                pass
            if self._stop or self.fatal:
                break
            time.sleep(wait)
            wait = min(wait * 2, 60)

    def _connect(self):
        u = urlparse(self.url)
        port = u.port or (443 if u.scheme == "wss" else 80)
        s = socket.create_connection((u.hostname, port), timeout=15)
        if u.scheme == "wss":
            s = ssl.create_default_context().wrap_socket(s, server_hostname=u.hostname)
        s.settimeout(5)
        key = base64.b64encode(os.urandom(16)).decode()
        path = (u.path or "/") + ("?" + u.query if u.query else "")
        s.sendall((f"GET {path} HTTP/1.1\r\nHost: {u.hostname}\r\nUpgrade: websocket\r\n"
                   f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                   f"Sec-WebSocket-Version: 13\r\n\r\n").encode())
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = s.recv(4096)
            if not chunk:
                raise ConnectionError("closed during handshake")
            data += chunk
            if len(data) > 65536:
                raise ConnectionError("bad handshake")
        head, _, rest = data.partition(b"\r\n\r\n")
        lines = head.decode("latin1").split("\r\n")
        if " 101" not in lines[0]:
            if any(c in lines[0] for c in (" 401", " 403")):
                self.fatal = "token rejected: " + lines[0]
            raise ConnectionError("handshake refused: " + lines[0])
        want = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        got = {l.split(":", 1)[0].strip().lower(): l.split(":", 1)[1].strip()
               for l in lines[1:] if ":" in l}
        if got.get("sec-websocket-accept") != want:
            raise ConnectionError("bad websocket accept key")
        self._sock, self._buf, self._last_rx = s, rest, time.time()
        self.connected = True

    def _resubscribe(self):
        for mode in ("quote", "full", "ticker"):
            items = [k for k, m in self.subs.items() if m == mode]
            if items:
                self._send_subs(items, mode)

    # ---------- frames ----------
    def _fill(self, n):
        while len(self._buf) < n:
            if self._stop:
                raise ConnectionError("stopped")
            try:
                chunk = self._sock.recv(65536)
            except socket.timeout:
                if time.time() - self._last_rx > IDLE_LIMIT:
                    raise ConnectionError(f"no data for {IDLE_LIMIT}s")
                continue
            if not chunk:
                raise ConnectionError("server closed the connection")
            self._last_rx = time.time()
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _read_frame(self):
        b0, b1 = self._fill(2)
        op, ln = b0 & 0x0F, b1 & 0x7F
        if ln == 126:
            ln = struct.unpack(">H", self._fill(2))[0]
        elif ln == 127:
            ln = struct.unpack(">Q", self._fill(8))[0]
        mask = self._fill(4) if b1 & 0x80 else None
        payload = self._fill(ln) if ln else b""
        if mask:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return b0 & 0x80, op, payload

    def _send(self, op, payload=b""):
        n = len(payload)
        head = bytes([0x80 | op])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        body = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self._lock:
            self._sock.sendall(head + mask + body)

    def _send_json(self, code, keys):
        for i in range(0, len(keys), 100):                     # Dhan: at most 100 instruments per message
            part = keys[i:i + 100]
            msg = {"RequestCode": code, "InstrumentCount": len(part),
                   "InstrumentList": [{"ExchangeSegment": seg, "SecurityId": str(sid)}
                                      for seg, sid in part]}
            self._send(1, json.dumps(msg).encode())
            time.sleep(0.05)

    def _send_subs(self, keys, mode):
        self._send_json(MODES[mode][0], keys)

    def _loop(self):
        text = b""
        while not self._stop:
            fin, op, payload = self._read_frame()
            if op == 9:                                        # ping -> pong
                self._send(10, payload)
            elif op == 8:
                raise ConnectionError("server sent close")
            elif op in (1, 2, 0):
                text = text + payload if op == 0 else payload
                if fin:
                    if op != 1:
                        self._parse(text)
                    text = b""

    # ---------- packets ----------
    def _parse(self, data):
        i, n = 0, len(data)
        while i + 8 <= n:
            code, seg = data[i], data[i + 3]
            sid = struct.unpack_from("<i", data, i + 4)[0]
            size = SIZE.get(code)
            if size is None:
                ln = struct.unpack_from("<h", data, i + 1)[0]
                size = ln if 8 <= ln <= n - i else n - i
            if i + size > n:
                break
            p = data[i:i + size]
            i += size
            if code == 50:
                reason = struct.unpack_from("<h", p, 8)[0] if len(p) >= 10 else 0
                self.log(f"Live feed disconnect packet, reason {reason}")
                if reason in FATAL:
                    self.fatal = f"disconnect reason {reason}"
                raise ConnectionError(f"disconnect reason {reason}")
            key = (seg, sid)
            t = dict(self.ticks.get(key) or {})
            t["ts"] = time.time()
            t["seg"] = seg
            if code == 2:                                      # ticker
                t["ltp"], t["ltt"] = struct.unpack_from("<fi", p, 8)
            elif code == 4:                                    # quote
                (t["ltp"], t["ltq"], t["ltt"], t["atp"], t["vol"], t["sell_qty"], t["buy_qty"],
                 t["open"], t["close"], t["high"], t["low"]) = struct.unpack_from("<fhifiiiffff", p, 8)
            elif code == 5:                                    # OI
                t["oi"] = struct.unpack_from("<i", p, 8)[0]
            elif code == 6:                                    # previous close
                t["prev_close"], t["prev_oi"] = struct.unpack_from("<fi", p, 8)
            elif code == 8:                                    # full
                (t["ltp"], t["ltq"], t["ltt"], t["atp"], t["vol"], t["sell_qty"], t["buy_qty"],
                 t["oi"], t["oi_high"], t["oi_low"], t["open"], t["close"], t["high"],
                 t["low"]) = struct.unpack_from("<fhifiiiiiiffff", p, 8)
                depth = []
                for k in range(5):
                    bq, aq, bo, ao, bp, ap = struct.unpack_from("<iihhff", p, 62 + 20 * k)
                    depth.append((bq, aq, bp, ap))
                t["depth"] = depth
                t["bid"], t["ask"] = depth[0][2], depth[0][3]
                t["bid_qty"], t["ask_qty"] = depth[0][0], depth[0][1]
            else:
                continue
            if code in (2, 4, 8):
                self.last_packet = t["ts"]
            self.ticks[key] = t
            self.by_id[sid] = t
            self.n_packets += 1
            if len(self.segments_seen) < 8:
                self.segments_seen.add(seg)

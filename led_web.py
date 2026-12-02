import os, sys, json, fcntl, struct, threading, signal, time, random, subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROWS = COLS = 15
N = ROWS * COLS
MAX_MA = float(sys.argv[1]) if len(sys.argv) > 1 else 1000
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 8080
HERE = os.path.dirname(os.path.abspath(__file__))
ORIENT_FILE = os.path.join(HERE, "orient.json")
DRY = bool(os.environ.get("LED_DRY"))
WIN = 5
TICK = {"pong": 0.12, "tennis": 0.14}
CYAN = (0, 200, 255)
PINK = (255, 0, 200)

lock = threading.RLock()
brightness = 0.2
frame = [(0, 0, 0)] * N
grid = None
last_ma = 0
zigzag = True
flipv = False
fliph = False
LOBBY = None
saved = None
NEXT = 0.0

if DRY:
    spi = os.open(os.devnull, os.O_WRONLY)
else:
    need = N * 9 + 100
    try:
        bufsiz = int(open("/sys/module/spidev/parameters/bufsiz").read())
    except Exception:
        bufsiz = 4096
    if bufsiz < need:
        sys.exit("spidev bufsiz=%d меньше нужного %d" % (bufsiz, need))
    spi = os.open("/dev/spidev0.0", os.O_RDWR)
    fcntl.ioctl(spi, 0x40016B01, struct.pack("B", 0))
    fcntl.ioctl(spi, 0x40016B03, struct.pack("B", 8))
    fcntl.ioctl(spi, 0x40046B04, struct.pack("I", 2400000))

# 3 бита SPI на 1 бит ленты при 2.4 МГц: 0 -> 100 (0.42 мкс), 1 -> 110 (0.83 мкс)
LUT = []
for _v in range(256):
    _x = 0
    for _b in range(7, -1, -1):
        _x = (_x << 3) | (0b110 if (_v >> _b) & 1 else 0b100)
    LUT.append(_x)


def encode(px):
    out = bytearray()
    for r, g, b in px:
        out += ((LUT[g] << 48) | (LUT[r] << 24) | LUT[b]).to_bytes(9, "big")
    return bytes(out) + bytes(100)


def render():
    global last_ma
    k = brightness
    total = sum(r + g + b for r, g, b in frame)
    ma = total / 255 * 20 * k
    if ma > MAX_MA and ma > 0:
        k *= MAX_MA / ma
        ma = MAX_MA
    last_ma = int(ma)
    px = [(int(r * k), int(g * k), int(b * k)) for r, g, b in frame]
    os.write(spi, encode(px))


def load_orient():
    global zigzag, flipv, fliph
    try:
        with open(ORIENT_FILE) as f:
            d = json.load(f)
        zigzag = bool(d.get("zig", True))
        flipv = bool(d.get("flipv", False))
        fliph = bool(d.get("fliph", False))
    except (OSError, ValueError):
        pass


def set_orient(zig, fv, fh):
    global zigzag, flipv, fliph
    with lock:
        if zig is not None:
            zigzag = bool(zig)
        if fv is not None:
            flipv = bool(fv)
        if fh is not None:
            fliph = bool(fh)
        try:
            with open(ORIENT_FILE, "w") as f:
                json.dump({"zig": zigzag, "flipv": flipv, "fliph": fliph}, f)
        except OSError:
            pass


def lobby_busy():
    return LOBBY is not None and LOBBY["state"] in ("countdown", "playing", "over")


def parse_px(pixels):
    if not isinstance(pixels, list):
        pixels = []
    px = []
    for p in pixels[:N]:
        try:
            px.append((int(p[0]) & 255, int(p[1]) & 255, int(p[2]) & 255))
        except (TypeError, ValueError, IndexError):
            px.append((0, 0, 0))
    px += [(0, 0, 0)] * (N - len(px))
    return px


def set_frame(pixels, g=None):
    global frame, grid
    px = parse_px(pixels)
    with lock:
        if lobby_busy():
            return False
        frame = px
        grid = g
        render()
        return True


def set_brightness(percent):
    global brightness
    p = max(0.0, min(100.0, float(percent)))
    with lock:
        brightness = p / 100
        render()


def state():
    with lock:
        return {"brightness": round(brightness * 100), "ma": last_ma,
                "grid": grid, "busy": lobby_busy(),
                "zig": zigzag, "flipv": flipv, "fliph": fliph}


def blank():
    global frame
    with lock:
        frame = [(0, 0, 0)] * N
        render()


def restore():
    global frame, grid, saved
    if saved is not None:
        frame, grid = saved
        saved = None
        render()


def new_player(pid, name):
    return {"pid": pid, "name": (name.strip() or "Игрок")[:12], "ready": False,
            "target": 6, "pos": 6, "seen": time.time()}


def find_slot(L, pid):
    if not L:
        return -1
    for i, p in enumerate(L["players"]):
        if p["pid"] == pid:
            return i
    return -1


def remove_player(slot):
    global LOBBY
    L = LOBBY
    L["players"].pop(slot)
    for p in L["players"]:
        p["ready"] = False
    if L["state"] != "waiting":
        L["state"] = "waiting"
        L["score"] = [0, 0]
        restore()
    if not L["players"]:
        LOBBY = None


def start_countdown():
    global saved
    L = LOBBY
    if saved is None:
        saved = (list(frame), grid)
    L["state"] = "countdown"
    L["cd_end"] = time.time() + 3
    L["score"] = [0, 0]
    L["last"] = ""
    for p in L["players"]:
        p["pos"] = p["target"] = 6


def serve(L, toward):
    L["bu"] = 7
    L["bv"] = random.randint(3, 11)
    L["du"] = -1 if toward == 0 else 1
    L["dv"] = random.choice((-1, 1))
    L["pause"] = 8
    L["rally"] = 0
    L["interval"] = TICK[L["game"]]
    if max(L["score"]) >= WIN:
        L["state"] = "over"
        L["winner"] = 0 if L["score"][0] > L["score"][1] else 1
        L["over_end"] = time.time() + 4
        L["last"] = "Победил(а) %s, %d:%d" % (
            L["players"][L["winner"]]["name"], L["score"][0], L["score"][1])


def move_paddles(L):
    for p in L["players"]:
        d = p["target"] - p["pos"]
        p["pos"] += max(-2, min(2, d))


def step_game(L):
    move_paddles(L)
    if L["pause"] > 0:
        L["pause"] -= 1
        return
    bu, bv, du, dv = L["bu"], L["bv"], L["du"], L["dv"]
    nv = bv + dv
    if nv < 0 or nv >= ROWS:
        dv = -dv
        nv = bv + dv
    nu = bu + du
    if nu <= 0 or nu >= COLS - 1:
        who = 0 if nu <= 0 else 1
        pos = L["players"][who]["pos"]
        if pos <= nv <= pos + 2:
            du = 1 if who == 0 else -1
            nu = 1 if who == 0 else COLS - 2
            if nv == pos:
                dv = -1
            elif nv == pos + 2:
                dv = 1
            L["rally"] += 1
            if L["game"] == "tennis" and L["rally"] % 4 == 0:
                L["interval"] = max(0.06, L["interval"] - 0.01)
        else:
            L["score"][1 - who] += 1
            serve(L, who)
            return
    L["bu"], L["bv"], L["du"], L["dv"] = nu, nv, du, dv


def draw_lobby(L):
    global frame
    scr = [[(0, 0, 0)] * COLS for _ in range(ROWS)]

    def put(u, v, col):
        if not (0 <= u < 15 and 0 <= v < 15):
            return
        if L["game"] == "pong":
            y, x = v, u
        else:
            y, x = 14 - u, v
        scr[y][x] = col

    if L["state"] == "over":
        col = CYAN if L["winner"] == 0 else PINK
        for i in range(15):
            for u, v in ((0, i), (14, i), (i, 0), (i, 14)):
                put(u, v, col)
    else:
        for i, p in enumerate(L["players"]):
            for k in range(3):
                put(0 if i == 0 else 14, p["pos"] + k, CYAN if i == 0 else PINK)
        put(L["bu"], L["bv"], (255, 255, 255))
    rows = scr[::-1] if flipv else scr
    px = []
    for y in range(ROWS):
        row = rows[y][::-1] if fliph else rows[y]
        if zigzag and y % 2 == 1:
            row = row[::-1]
        px.extend(row)
    frame = px
    render()


def tick_once(now):
    global LOBBY, NEXT
    with lock:
        L = LOBBY
        if not L:
            return
        for i in range(len(L["players"]) - 1, -1, -1):
            if now - L["players"][i]["seen"] > 6:
                remove_player(i)
                if LOBBY is None:
                    return
        L = LOBBY
        st = L["state"]
        if st == "countdown" and now >= L["cd_end"]:
            L["state"] = st = "playing"
            serve(L, random.randint(0, 1))
        if st in ("countdown", "playing") and now >= NEXT:
            if L["state"] == "playing":
                step_game(L)
            else:
                move_paddles(L)
            NEXT = now + (L["interval"] if L["state"] == "playing" else 0.1)
            draw_lobby(L)
        elif st == "over" and now >= L["over_end"]:
            L["state"] = "waiting"
            L["score"] = [0, 0]
            for p in L["players"]:
                p["ready"] = False
            restore()


def ticker():
    while True:
        time.sleep(0.02)
        try:
            tick_once(time.time())
        except Exception as e:
            print("ticker error:", e, flush=True)


def lobby_view(pid):
    L = LOBBY
    if not L:
        return {"me": -1, "lobby": None}
    cd = 0
    if L["state"] == "countdown":
        cd = max(0, int(L["cd_end"] - time.time()) + 1)
    return {"me": find_slot(L, pid), "lobby": {
        "game": L["game"], "state": L["state"], "score": L["score"], "cd": cd,
        "players": [{"name": p["name"], "ready": p["ready"], "pos": p["pos"]}
                    for p in L["players"]],
        "ball": [L["bu"], L["bv"]], "winner": L["winner"], "last": L["last"]}}


def lobby_action(pid, name, action, m):
    global LOBBY
    now = time.time()
    with lock:
        L = LOBBY
        slot = find_slot(L, pid)
        if slot >= 0:
            L["players"][slot]["seen"] = now
        if action == "create" and L is None:
            game = m.get("game")
            if game in TICK:
                LOBBY = {"game": game, "state": "waiting",
                         "players": [new_player(pid, name)], "score": [0, 0],
                         "bu": 7, "bv": 7, "du": 1, "dv": 1, "pause": 0,
                         "rally": 0, "interval": TICK[game], "cd_end": 0,
                         "over_end": 0, "winner": -1, "last": ""}
        elif action == "join" and L and slot < 0 and len(L["players"]) < 2 \
                and L["state"] == "waiting":
            L["players"].append(new_player(pid, name))
        elif action == "leave" and slot >= 0:
            remove_player(slot)
        elif action == "ready" and slot >= 0 and L["state"] == "waiting" \
                and len(L["players"]) == 2:
            L["players"][slot]["ready"] = not L["players"][slot]["ready"]
            if all(p["ready"] for p in L["players"]):
                start_countdown()
        elif action == "move" and slot >= 0:
            try:
                t = int(m.get("p", 6))
            except (TypeError, ValueError):
                t = 6
            L["players"][slot]["target"] = max(0, min(12, t))
        return lobby_view(pid)


def do_shutdown():
    blank()
    try:
        r = subprocess.run(["sudo", "-n", "/usr/sbin/shutdown", "-h", "now"],
                           capture_output=True, text=True, timeout=10)
    except Exception as e:
        return False, str(e)
    if r.returncode != 0:
        return False, (r.stderr or "shutdown failed").strip()[:200]
    return True, ""


class H(BaseHTTPRequestHandler):
    def _send(self, body, ctype, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(json.dumps(obj).encode(), "application/json", code)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            try:
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    body = f.read()
            except OSError:
                return self._send("index.html не найден рядом с led_web.py".encode(),
                                  "text/plain; charset=utf-8", 500)
            self._send(body, "text/html; charset=utf-8")
        elif self.path == "/api/state":
            self._json(state())
        else:
            self._send(b"not found", "text/plain", 404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        if n > 1000000:
            return self._json({"error": "too big"}, 413)
        try:
            m = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(m, dict):
                raise ValueError
        except ValueError:
            return self._json({"error": "bad json"}, 400)
        if self.path == "/api/frame":
            set_frame(m.get("pixels", []), m.get("grid"))
            self._json(state())
        elif self.path == "/api/orient":
            set_orient(m.get("zig"), m.get("flipv"), m.get("fliph"))
            self._json(state())
        elif self.path == "/api/brightness":
            try:
                set_brightness(m.get("v", 0))
            except (TypeError, ValueError):
                return self._json({"error": "bad value"}, 400)
            self._json(state())
        elif self.path == "/api/clear":
            set_frame([(0, 0, 0)] * N, None)
            self._json(state())
        elif self.path == "/api/shutdown":
            if m.get("confirm") != "shutdown":
                return self._json({"error": "no confirm"}, 400)
            ok, err = do_shutdown()
            self._json({"ok": ok, "error": err}, 200 if ok else 500)
        elif self.path == "/api/lobby":
            pid = str(m.get("pid", ""))[:40]
            if not pid:
                return self._json({"error": "no pid"}, 400)
            self._json(lobby_action(pid, str(m.get("name", "")),
                                    str(m.get("action", "poll")), m))
        else:
            self._json({"error": "not found"}, 404)

    def log_message(self, *args):
        pass


def stop(*_):
    raise SystemExit


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop)
    load_orient()
    with lock:
        render()
    threading.Thread(target=ticker, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    print("Открой http://10.42.0.1:%d" % PORT, flush=True)
    try:
        srv.serve_forever()
    finally:
        blank()
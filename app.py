import json
import os
import sqlite3
import time
import urllib.request
import uuid
from flask import Flask, jsonify, make_response, request, send_from_directory

app = Flask(__name__, static_folder="static")

DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(os.path.dirname(__file__), "data")
DB_PATH = os.path.join(DATA_DIR, "plaza.db")
STOCK_CODE = "066570"
MAX_SEATS = 100
ONLINE_WINDOW_SEC = 12
CHAT_KEEP = 80
BUBBLE_SEC = 14


def get_uid():
    uid = request.headers.get("X-User") or request.cookies.get("lgp_uid")
    is_new = False
    if not uid:
        uid = "web-" + uuid.uuid4().hex[:12]
        is_new = True
    return uid, is_new


def attach_cookie(resp, uid, is_new):
    if is_new:
        resp.set_cookie("lgp_uid", uid, max_age=60 * 60 * 24 * 365, httponly=True, samesite="Lax")
    return resp


def get_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id TEXT PRIMARY KEY,
            nickname TEXT NOT NULL,
            seat INTEGER NOT NULL DEFAULT -1,
            tie TEXT NOT NULL DEFAULT 'lgred',
            last_seen REAL NOT NULL,
            last_msg TEXT DEFAULT '',
            last_msg_at REAL DEFAULT 0,
            pos_x REAL DEFAULT 0.5,
            pos_y REAL DEFAULT 0.88,
            sitting INTEGER DEFAULT 0,
            action_at REAL DEFAULT 0,
            yaw REAL DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            nickname TEXT NOT NULL,
            seat INTEGER NOT NULL,
            text TEXT NOT NULL,
            created_at REAL NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS stock_cache (
            code TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
            fetched_at REAL NOT NULL
        )
        """
    )
    return conn


def _parse_int(s):
    try:
        return int(str(s).replace(",", "").strip())
    except Exception:
        return 0


def _fetch_stock_live():
    hdrs = {"User-Agent": "Mozilla/5.0"}
    req = urllib.request.Request(f"https://m.stock.naver.com/api/stock/{STOCK_CODE}/basic", headers=hdrs)
    with urllib.request.urlopen(req, timeout=5) as r:
        basic = json.loads(r.read().decode("utf-8"))

    info = {}
    try:
        ireq = urllib.request.Request(f"https://m.stock.naver.com/api/stock/{STOCK_CODE}/integration", headers=hdrs)
        with urllib.request.urlopen(ireq, timeout=5) as ir:
            idata = json.loads(ir.read().decode("utf-8"))
            for row in idata.get("totalInfos") or []:
                if row.get("code"):
                    info[row["code"]] = row.get("value")
    except Exception:
        pass

    bars = []
    try:
        preq = urllib.request.Request(f"https://m.stock.naver.com/api/stock/{STOCK_CODE}/price?pageSize=30&page=1", headers=hdrs)
        with urllib.request.urlopen(preq, timeout=5) as pr:
            pdata = json.loads(pr.read().decode("utf-8"))
            if isinstance(pdata, list):
                for row in reversed(pdata):
                    bars.append({
                        "date": str(row.get("localTradedAt") or "")[-5:],
                        "o": _parse_int(row.get("openPrice")),
                        "h": _parse_int(row.get("highPrice")),
                        "l": _parse_int(row.get("lowPrice")),
                        "c": _parse_int(row.get("closePrice")),
                        "v": _parse_int(row.get("accumulatedTradingVolume")),
                    })
    except Exception:
        pass

    price_str = basic.get("closePrice") or "0"
    diff_num = _parse_int(basic.get("compareToPreviousClosePrice") or "0")
    ratio_num = 0.0
    try:
        ratio_num = float(str(basic.get("fluctuationsRatio") or "0").replace(",", ""))
    except Exception:
        pass

    cmp_code = str((basic.get("compareToPreviousPrice") or {}).get("code") or "")
    if cmp_code in ("4", "5") or ratio_num < 0:
        sign = -1
    elif cmp_code in ("1", "2") or ratio_num > 0:
        sign = 1
    else:
        sign = 0

    if sign < 0 and diff_num > 0:
        diff_num = -diff_num
    if sign < 0 and ratio_num > 0:
        ratio_num = -ratio_num

    return {
        "code": STOCK_CODE,
        "name": basic.get("stockName") or "LG전자",
        "price": price_str,
        "price_num": _parse_int(price_str),
        "diff": diff_num,
        "ratio": ratio_num,
        "sign": sign,
        "market_status": basic.get("marketStatus") or "CLOSE",
        "traded_at": basic.get("localTradedAt") or "",
        "open": info.get("openPrice") or "-",
        "high": info.get("highPrice") or "-",
        "low": info.get("lowPrice") or "-",
        "volume": info.get("accumulatedTradingVolume") or "-",
        "market_cap": info.get("marketValue") or "-",
        "foreign_rate": info.get("foreignRate") or "-",
        "bars": bars,
    }


def get_stock(conn, max_age=10):
    now = time.time()
    row = conn.execute("SELECT payload, fetched_at FROM stock_cache WHERE code = ?", (STOCK_CODE,)).fetchone()
    if row and (now - row["fetched_at"]) < max_age:
        try:
            cached = json.loads(row["payload"])
            if cached.get("bars"):
                return cached
        except Exception:
            pass
    try:
        data = _fetch_stock_live()
        conn.execute("REPLACE INTO stock_cache (code, payload, fetched_at) VALUES (?, ?, ?)", (STOCK_CODE, json.dumps(data, ensure_ascii=False), now))
        conn.commit()
        return data
    except Exception:
        if row:
            try:
                return json.loads(row["payload"])
            except Exception:
                pass
        return {"code": STOCK_CODE, "name": "LG전자", "price": "-", "diff": 0, "ratio": 0.0, "sign": 0, "bars": []}


def _ensure_user(conn, user_id, now, nickname=None, tie=None):
    row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    if row is None:
        nick = (nickname or "구광모").strip()[:12] or "구광모"
        t = tie if tie in ("lgred", "navy", "gold", "mint", "sky", "pink") else "lgred"
        conn.execute(
            "INSERT INTO users (user_id, nickname, seat, tie, last_seen, pos_x, pos_y, sitting, action_at, yaw) VALUES (?, ?, -1, ?, ?, 0.5, 0.88, 0, 0, 0)",
            (user_id, nick, t, now),
        )
        conn.commit()
        return conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()

    new_nick = row["nickname"]
    new_tie = row["tie"]
    if nickname is not None:
        cleaned = str(nickname).strip()[:12]
        if cleaned:
            new_nick = cleaned
    if tie in ("lgred", "navy", "gold", "mint", "sky", "pink"):
        new_tie = tie
    conn.execute("UPDATE users SET nickname = ?, tie = ?, last_seen = ? WHERE user_id = ?", (new_nick, new_tie, now, user_id))
    conn.commit()
    return conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()


def _snapshot(conn, now, include_me=None):
    # Immediately remove users who have stopped pinging / left
    conn.execute("DELETE FROM users WHERE last_seen <= ?", (now - ONLINE_WINDOW_SEC,))
    conn.commit()
    rows = conn.execute(
        "SELECT user_id, nickname, seat, tie, last_msg, last_msg_at, pos_x, pos_y, sitting, action_at, yaw FROM users WHERE last_seen > ? ORDER BY pos_y ASC",
        (now - ONLINE_WINDOW_SEC,),
    ).fetchall()
    users = []
    for u in rows:
        msg_alive = (now - (u["last_msg_at"] or 0)) <= BUBBLE_SEC
        bowing = (now - (u["action_at"] or 0)) <= 2.4
        users.append({
            "id": u["user_id"], "nickname": u["nickname"], "seat": u["seat"], "tie": u["tie"],
            "x": u["pos_x"], "y": u["pos_y"], "yaw": u["yaw"],
            "sitting": bool(u["sitting"]), "bowing": bowing,
            "bubble": u["last_msg"] if msg_alive else "",
        })
    msg_rows = conn.execute(
        "SELECT id, user_id, nickname, seat, text, created_at FROM messages ORDER BY id DESC LIMIT ?", (CHAT_KEEP,)
    ).fetchall()
    msgs = [dict(m) for m in reversed(msg_rows)]
    return {"max_seats": MAX_SEATS, "online_count": len(users), "users": users, "messages": msgs, "me_id": include_me or ""}


@app.get("/")
def index():
    return send_from_directory("static", "index.html")


@app.get("/api/load")
def load():
    uid, is_new = get_uid()
    conn = get_db()
    try:
        stock = get_stock(conn, max_age=30)
        snap = _snapshot(conn, time.time(), include_me=uid)
        snap["stock"] = stock
        return attach_cookie(make_response(jsonify(snap)), uid, is_new)
    finally:
        conn.close()


@app.get("/api/state")
def get_state():
    uid, is_new = get_uid()
    conn = get_db()
    try:
        now = time.time()
        conn.execute("UPDATE users SET last_seen = ? WHERE user_id = ?", (now, uid))
        conn.commit()
        snap = _snapshot(conn, now, include_me=uid)
        snap["stock"] = get_stock(conn, max_age=10)
        return attach_cookie(make_response(jsonify(snap)), uid, is_new)
    finally:
        conn.close()


@app.post("/api/join")
def join():
    uid, is_new = get_uid()
    body = request.get_json(silent=True) or {}
    conn = get_db()
    try:
        now = time.time()
        me = _ensure_user(conn, uid, now, nickname=body.get("nickname"), tie=body.get("tie"))
        snap = _snapshot(conn, now, include_me=uid)
        snap["stock"] = get_stock(conn, max_age=10)
        snap["me"] = {"id": me["user_id"], "nickname": me["nickname"], "seat": me["seat"], "tie": me["tie"], "x": me["pos_x"], "y": me["pos_y"], "yaw": me["yaw"], "sitting": bool(me["sitting"])}
        return attach_cookie(make_response(jsonify(snap)), uid, is_new)
    finally:
        conn.close()


@app.post("/api/move")
def move():
    uid, is_new = get_uid()
    body = request.get_json(silent=True) or {}
    px = max(0.05, min(0.95, float(body.get("x", 0.5))))
    py = max(0.18, min(0.96, float(body.get("y", 0.88))))
    yaw = float(body.get("yaw", 0))
    seat = int(body.get("seat", -1))
    sitting = 1 if body.get("sitting") else 0
    conn = get_db()
    try:
        now = time.time()
        _ensure_user(conn, uid, now)
        if seat >= 0:
            occ = conn.execute("SELECT user_id FROM users WHERE seat = ? AND user_id != ? AND last_seen > ?", (seat, uid, now - ONLINE_WINDOW_SEC)).fetchone()
            if occ:
                seat = -1
                sitting = 0
        conn.execute("UPDATE users SET seat = ?, pos_x = ?, pos_y = ?, yaw = ?, sitting = ?, last_seen = ? WHERE user_id = ?", (seat, px, py, yaw, sitting, now, uid))
        conn.commit()
        snap = _snapshot(conn, now, include_me=uid)
        snap["ok"] = True
        return attach_cookie(make_response(jsonify(snap)), uid, is_new)
    finally:
        conn.close()


@app.post("/api/bow")
def bow():
    uid, is_new = get_uid()
    conn = get_db()
    try:
        now = time.time()
        me = _ensure_user(conn, uid, now)
        conn.execute("UPDATE users SET action_at = ?, yaw = 0, last_msg = ?, last_msg_at = ?, last_seen = ? WHERE user_id = ?", (now, "빨간불 기원 🙏", now, now, uid))
        conn.execute("INSERT INTO messages (user_id, nickname, seat, text, created_at) VALUES (?, ?, ?, ?, ?)", (uid, me["nickname"], me["seat"], "빨간불 기원 🙏", now))
        conn.commit()
        snap = _snapshot(conn, now, include_me=uid)
        snap["ok"] = True
        return attach_cookie(make_response(jsonify(snap)), uid, is_new)
    finally:
        conn.close()


@app.post("/api/chat")
def chat():
    uid, is_new = get_uid()
    body = request.get_json(silent=True) or {}
    text = str(body.get("text") or "").strip()[:60]
    if not text:
        return jsonify(ok=False, error="empty"), 400
    conn = get_db()
    try:
        now = time.time()
        me = _ensure_user(conn, uid, now, nickname=body.get("nickname"), tie=body.get("tie"))
        conn.execute("UPDATE users SET last_msg = ?, last_msg_at = ?, last_seen = ? WHERE user_id = ?", (text, now, now, uid))
        conn.execute("INSERT INTO messages (user_id, nickname, seat, text, created_at) VALUES (?, ?, ?, ?, ?)", (uid, me["nickname"], me["seat"], text, now))
        conn.execute("DELETE FROM messages WHERE id NOT IN (SELECT id FROM messages ORDER BY id DESC LIMIT ?)", (CHAT_KEEP,))
        conn.commit()
        snap = _snapshot(conn, now, include_me=uid)
        snap["ok"] = True
        return attach_cookie(make_response(jsonify(snap)), uid, is_new)
    finally:
        conn.close()


@app.post("/api/leave")
def leave():
    uid, is_new = get_uid()
    conn = get_db()
    try:
        conn.execute("DELETE FROM users WHERE user_id = ?", (uid,))
        conn.commit()
        return jsonify(ok=True)
    finally:
        conn.close()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)

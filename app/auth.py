from flask import Blueprint, request, jsonify, session
import pandas as pd
import hashlib
import os
import csv
import json
from datetime import datetime
import time
import tempfile

auth_bp = Blueprint("auth", __name__)
BASE_DIR = os.path.dirname(os.path.dirname(__file__))
EXCEL_PATH = os.path.join(BASE_DIR, "users.xlsx")
CSV_PATH = os.path.join(BASE_DIR, os.environ.get("USERS_CSV", "users.csv"))

SESSIONS_FILE = os.path.join(BASE_DIR, "active_sessions.json")
INACTIVITY_SECONDS = 30 * 60


def load_active_sessions():
    try:
        with open(SESSIONS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_active_sessions(sessions):
    directory = os.path.dirname(SESSIONS_FILE) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix="active_sessions_", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(sessions, f)
        for attempt in range(5):
            try:
                os.replace(tmp_path, SESSIONS_FILE)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


@auth_bp.before_app_request
def _enforce_single_session():
    u = session.get("user")
    sid = session.get("sid")
    if not u or not sid:
        return
    sessions = load_active_sessions()
    rec = sessions.get(u)
    now = time.time()
    if not rec:
        # Session file was reset or missing; revive the current cookie state.
        sessions[u] = {"sid": sid, "last_seen": now}
        save_active_sessions(sessions)
        return

    if rec.get("sid") != sid:
        session.clear()
        return

    last_seen = rec.get("last_seen", 0)
    if not isinstance(last_seen, (int, float)):
        last_seen = 0
    if now - last_seen > INACTIVITY_SECONDS:
        sessions.pop(u, None)
        save_active_sessions(sessions)
        session.clear()
        return

    rec["last_seen"] = now
    sessions[u] = rec
    save_active_sessions(sessions)


def _parse_dt(val):
    if val in (None, "", "null", "None"):
        return datetime.max
    try:
        dt = pd.to_datetime(val, errors="coerce")
        if pd.isna(dt):
            return datetime.max
        return dt.to_pydatetime()
    except Exception:
        try:
            return datetime.fromisoformat(str(val))
        except Exception:
            return datetime.max


def load_users():
    users = {}
    # prefer CSV if present
    if os.path.isfile(CSV_PATH):
        try:
            with open(CSV_PATH, "r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    username = str(row.get("username", "")).strip()
                    if not username:
                        continue
                    pwd_hash = str(row.get("password_hash", "")).strip()
                    expire_dt = _parse_dt(row.get("expire_at"))
                    active = str(row.get("active", "true")).strip().lower() not in ("0", "false", "no")
                    role = (row.get("role") or "user").strip() or "user"
                    users[username] = {
                        "password_hash": pwd_hash,
                        "expire_at": expire_dt,
                        "active": active,
                        "role": role,
                    }
            return users
        except Exception:
            pass
    # fallback to Excel
    if os.path.isfile(EXCEL_PATH):
        df = pd.read_excel(EXCEL_PATH, engine="openpyxl")
        for _, row in df.iterrows():
            username = str(row.get("username", "")).strip()
            if not username:
                continue
            pwd_hash = str(row.get("password_hash", "")).strip()
            expire_dt = _parse_dt(row.get("expire_at"))
            users[username] = {
                "password_hash": pwd_hash,
                "expire_at": expire_dt,
                "active": True,
                "role": "user",
            }
    return users


@auth_bp.post("/login")
def login():
    data = request.get_json(silent=True) or request.form.to_dict() or {}
    u = (data.get("username") or "").strip()
    p = data.get("password") or ""
    if not u or not p:
        return jsonify({"ok": False, "msg": "用户名或密码为空"}), 400
    users = load_users()
    info = users.get(u)
    if not info:
        return jsonify({"ok": False, "msg": "用户不存在"}), 401
    if not info.get("active", True):
        return jsonify({"ok": False, "msg": "账号已停用"}), 401
    if datetime.utcnow() > info["expire_at"]:
        return jsonify({"ok": False, "msg": "密码已过期"}), 401
    if hashlib.sha256(p.encode()).hexdigest() != info["password_hash"]:
        return jsonify({"ok": False, "msg": "密码错误"}), 401

    import secrets, time
    now = time.time()
    sessions = load_active_sessions()
    rec = sessions.get(u)
    if rec and now - rec.get("last_seen", 0) <= INACTIVITY_SECONDS:
        return jsonify({"ok": False, "msg": "该账号已在其他位置登录"}), 409

    sid = secrets.token_urlsafe(24)
    session.permanent = True
    session["user"] = u
    session["sid"] = sid
    session["role"] = info.get("role", "user")

    sessions[u] = {"sid": sid, "last_seen": now}
    save_active_sessions(sessions)

    return jsonify({"ok": True, "user": u, "role": session["role"]})


@auth_bp.get("/auth/status")
def status():
    u = session.get("user")
    if not u:
        return jsonify({"ok": False}), 401
    return jsonify({"ok": True, "user": u, "role": session.get("role", "user")})


@auth_bp.get("/logout")
def logout():
    u = session.get("user")
    sid = session.get("sid")
    sessions = load_active_sessions()
    rec = sessions.get(u)
    if rec and rec.get("sid") == sid:
        sessions.pop(u, None)
        save_active_sessions(sessions)
    session.clear()
    return jsonify({"ok": True})

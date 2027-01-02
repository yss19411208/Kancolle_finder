#!/usr/bin/env python3
"""艦これ ドロップ検索 管理画面。

このサーバーは poi のダンプを取得・解析しない。行うのは
  - ログイン
  - GitHub 上の設定ファイル (admin_config.json / Normal_Drop_Ship.json / Update.json) の読み書き
  - GitHub Actions の再集計の起動と状況表示
だけで、集計はすべて GitHub Actions 側で行われる。
"""
import base64
import calendar
import gzip
import hashlib
import hmac
import json
import os
import secrets
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from functools import wraps

from flask import Flask, abort, jsonify, redirect, render_template, request, session, url_for
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash

HERE = os.path.dirname(os.path.abspath(__file__))


def load_env(path):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env(os.path.join(HERE, ".env"))

REPO = os.environ.get("GITHUB_REPO", "yss19411208/Kancolle_finder")
BRANCH = os.environ.get("GITHUB_BRANCH", "main")
WORKFLOW = os.environ.get("GITHUB_WORKFLOW", "update.yml")
KANLOG_WORKFLOW = "kanlog.yml"     # 艦ろぐの取得 (2 時間ごと)
TOKEN = os.environ.get("GITHUB_TOKEN", "")
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_HASH = os.environ.get("ADMIN_PASSWORD_HASH", "")
SITE_URL = os.environ.get("SITE_URL", f"https://{REPO.split('/')[0]}.github.io/{REPO.split('/')[1]}/")

# 編集できるファイル / 読むだけのファイル
WRITABLE = {"config": "admin_config.json", "resident": "Normal_Drop_Ship.json", "history": "Update.json"}
READABLE = dict(WRITABLE, drop="Drop_Data.json", master="data/ship_master.json", routes="data/map_routes.json",
                log="data/update_log.json", lastdrop="data/last_drop.json", limpage="data/limited_page.json",
                judge="data/judge.json", limstatus="data/limited_src/status.json")
# 限定ページ (艦これ攻略Wiki) を保存した HTML の置き場所。送ると GitHub Actions が読み取って再集計する
LIMSRC = {"current": ("data/limited_src/current.html", "期間限定ドロップイベント"),
          "archive": ("data/limited_src/archive.html", "アーカイブ")}
MAX_BODY = 3 * 1024 * 1024

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "1") == "1",
    PERMANENT_SESSION_LIFETIME=60 * 60 * 12,
    MAX_CONTENT_LENGTH=MAX_BODY,
)

# ---------------------------------------------------------------- ログイン
FAILS = {}          # ip -> [回数, 最終失敗時刻]
LOCK_AFTER = 5
LOCK_SECONDS = 600
GLOBAL_LOCK_AFTER = 30      # 10 分間に全体でこれだけ失敗したら、全員のログインを 10 分止める (IP を変えての総当たり対策)
FAIL_TIMES = []             # 全体の失敗時刻
FAIL_LOCK = threading.Lock()


def global_locked():
    with FAIL_LOCK:
        cut = time.time() - LOCK_SECONDS
        FAIL_TIMES[:] = [t for t in FAIL_TIMES if t >= cut]
        return len(FAIL_TIMES) >= GLOBAL_LOCK_AFTER


def note_fail(ip):
    with FAIL_LOCK:
        now = time.time()
        FAIL_TIMES.append(now)
        n, _ = FAILS.get(ip, (0, 0))
        FAILS[ip] = (n + 1, now)
        if len(FAILS) > 1000:       # 古い記録を捨てる (メモリを使い続けないように)
            for k in [k for k, (_, t) in FAILS.items() if now - t >= LOCK_SECONDS]:
                FAILS.pop(k, None)


def client_ip():
    return request.headers.get("CF-Connecting-IP") or request.remote_addr or "?"


def locked(ip):
    n, t = FAILS.get(ip, (0, 0))
    if n >= LOCK_AFTER and time.time() - t < LOCK_SECONDS:
        return True
    if time.time() - t >= LOCK_SECONDS:
        FAILS.pop(ip, None)
    return False


def login_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not session.get("user"):
            if request.path.startswith("/api/"):
                return jsonify(error="ログインが必要です"), 401
            return redirect(url_for("login"))
        if request.method not in ("GET", "HEAD"):
            sent = request.headers.get("X-CSRF-Token", "")
            if not hmac.compare_digest(sent, session.get("csrf", "")):
                return jsonify(error="不正なリクエストです (再読み込みしてください)"), 403
        return f(*a, **kw)
    return wrapper


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        ip = client_ip()
        if locked(ip) or global_locked():
            error = "試行回数が多すぎます。10分後にやり直してください。"
        else:
            user = request.form.get("user", "")
            pw = request.form.get("password", "")
            ok = (ADMIN_HASH and hmac.compare_digest(user, ADMIN_USER)
                  and check_password_hash(ADMIN_HASH, pw))
            if ok:
                FAILS.pop(ip, None)
                session.clear()
                session.permanent = True
                session["user"] = user
                session["csrf"] = secrets.token_urlsafe(32)
                return redirect(url_for("index"))
            note_fail(ip)
            time.sleep(float(os.environ.get("LOGIN_DELAY", "1")))
            error = "ユーザー名またはパスワードが違います。"
    return render_template("login.html", error=error, configured=bool(ADMIN_HASH and TOKEN))


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_required
def index():
    return render_template("admin.html", csrf=session["csrf"], repo=REPO, site_url=SITE_URL,
                           user=session["user"])


@app.after_request
def headers(resp):
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'")
    return resp


# ---------------------------------------------------------------- GitHub API
class GitHubError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def gh(method, path, body=None, raw=False):
    url = f"https://api.github.com/repos/{REPO}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "kancolle-finder-admin",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            payload = r.read()
            if raw:
                return payload
            return json.loads(payload) if payload else {}
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("message", "")
        except Exception:  # noqa: BLE001
            msg = ""
        raise GitHubError(e.code, msg or e.reason) from None
    except urllib.error.URLError as e:
        raise GitHubError(502, f"GitHub に接続できません: {e.reason}") from None


@app.errorhandler(GitHubError)
def on_gh_error(e):
    hint = {401: "GITHUB_TOKEN が無効です", 403: "GITHUB_TOKEN の権限が不足しています",
            404: "ファイルまたはリポジトリが見つかりません",
            409: "他で更新されています。再読み込みしてからやり直してください",
            422: "他で更新されています。再読み込みしてからやり直してください"}.get(e.status, "")
    return jsonify(error=f"GitHub エラー {e.status}: {hint or e}"), 502


def file_sha(path):
    try:
        return gh("GET", f"/contents/{path}?ref={BRANCH}").get("sha")
    except GitHubError as e:
        if e.status == 404:
            return None
        raise


# ---------------------------------------------------------------- 検証
def is_str(x, n=200):
    return isinstance(x, str) and len(x) <= n


def validate(key, c):
    if key == "config":
        if not isinstance(c, dict):
            return "形式が不正です"
        for k in ("updates", "limited_manual", "limited_exclude"):
            if not isinstance(c.get(k), list):
                return f"{k} がありません"
        if c.get("rate_mode", "node_s") not in ("node_s", "node_all", "map_all"):
            return "ドロップ率の計算方法が不正です"
        for u in c["updates"]:
            if not (isinstance(u, dict) and is_str(u.get("at"), 19) and len(u["at"]) == 19):
                return "アップデート日時は YYYY/MM/DD HH:MM:SS で入力してください"
        if not isinstance(c.get("limited_keep", []), list):
            return "limited_keep が不正です"
        for k in ("auto_resident_exclude", "resident_force"):
            if not isinstance(c.get(k, []), list):
                return f"{k} が不正です"
        for k in ("kanlog_rates", "kanlog_limited", "kanlog_auto_update"):
            if not isinstance(c.get(k, True), bool):
                return f"{k} が不正です"
        if c.get("rate_period", "table") not in ("table", "all"):
            return "常設の率を出す期間が不正です"
        kx = c.get("kanlog_exclude", [])
        if not isinstance(kx, list) or not all(
                isinstance(e, dict) and is_str(e.get("map"), 8) and e["map"]
                and all(is_str(e.get(k, "")) for k in ("node", "ship")) for e in kx):
            return "艦ろぐを使わないものの指定が不正です（海域は必須）"
        hm = c.get("history_months", 12)
        if not (isinstance(hm, int) and 3 <= hm <= 48):
            return "集計する期間は 3〜48 か月で指定してください"
        for e in (c["limited_manual"] + c["limited_exclude"] + c.get("limited_keep", [])
                  + c.get("auto_resident_exclude", []) + c.get("resident_force", [])):
            if not (isinstance(e, dict) and all(is_str(e.get(k)) and e[k] for k in ("map", "node", "ship"))):
                return "海域 / マス / 艦名 を確認してください"
    elif key == "resident":
        if not isinstance(c, dict) or not c:
            return "形式が不正です"
        for m, nodes in c.items():
            if not (is_str(m, 8) and isinstance(nodes, dict)):
                return f"{m}: 形式が不正です"
            for node, cols in nodes.items():
                if not (is_str(node, 8) and isinstance(cols, list) and len(cols) == 8
                        and all(isinstance(col, list) and all(is_str(n) for n in col) for col in cols)):
                    return f"{m}-{node}: 8 分類の配列になっていません"
    elif key == "history":
        if not isinstance(c, list):
            return "形式が不正です"
        for e in c:
            if not (isinstance(e, dict) and is_str(e.get("更新日時"), 30)
                    and isinstance(e.get("更新内容"), list) and all(is_str(x, 500) for x in e["更新内容"])):
                return "更新履歴の形式が不正です"
    return None


# ---------------------------------------------------------------- API
@app.route("/api/file/<key>")
@login_required
def get_file(key):
    if key not in READABLE:
        abort(404)
    path = READABLE[key]
    try:
        content = json.loads(gh("GET", f"/contents/{path}?ref={BRANCH}", raw=True))
    except GitHubError as e:
        if e.status == 404:
            return jsonify(content=None, sha=None)
        raise
    return jsonify(content=content, sha=file_sha(path) if key in WRITABLE else None)


@app.route("/api/file/<key>", methods=["POST"])
@login_required
def put_file(key):
    if key not in WRITABLE:
        abort(404)
    body = request.get_json(silent=True) or {}
    content = body.get("content")
    err = validate(key, content)
    if err:
        return jsonify(error=err), 400
    path = WRITABLE[key]
    indent = 1 if key == "resident" else 2
    text = json.dumps(content, ensure_ascii=False, indent=indent) + "\n"
    payload = {
        "message": (body.get("message") or f"管理画面: {path} を更新")[:200],
        "content": base64.b64encode(text.encode("utf-8")).decode(),
        "branch": BRANCH,
    }
    if body.get("sha"):
        payload["sha"] = body["sha"]
    res = gh("PUT", f"/contents/{path}", payload)
    return jsonify(ok=True, sha=res.get("content", {}).get("sha"))


@app.route("/api/limsrc/<which>", methods=["POST"])
@login_required
def put_limsrc(which):
    """限定ページを保存した HTML を受け取って、リポジトリに置く。"""
    if which not in LIMSRC:
        abort(404)
    body = request.get_json(silent=True) or {}
    err = save_limsrc(which, body.get("html"),
                      f"管理画面: 限定ページ ({'今のページ' if which == 'current' else 'アーカイブ'}) の HTML を更新")
    if err:
        return jsonify(error=err), 400
    return jsonify(ok=True, encrypted=bool(RAW_KEY))


def check_limsrc(which, html):
    """艦これ攻略Wiki の限定ページの HTML か確かめる。おかしければ理由を返す。"""
    path, must = LIMSRC[which]
    if not isinstance(html, str) or len(html) < 1000:
        return "HTML が空か短すぎます"
    head = html[:20000]
    if "期間限定ドロップ" not in head or must not in head or "ドロップ対象" not in html:
        return (f"艦これ攻略Wiki「{'期間限定ドロップイベント' if which == 'current' else '期間限定ドロップイベント/アーカイブ_終了済ドロップ'}」"
                "のページを保存した HTML ではないようです")
    if which == "current" and "アーカイブ" in (head.split("<title>", 1)[-1].split("</title>", 1)[0]):
        return "これはアーカイブのページです。「アーカイブのページ」の方から送ってください"
    return ""


def save_limsrc(which, html, message):
    """限定ページの HTML をリポジトリに置く (push で集計が始まる)。おかしければ理由を返す。"""
    err = check_limsrc(which, html)
    if err:
        return err
    path, _ = LIMSRC[which]
    # 公開リポジトリに Wiki のページを読める形で置かないよう、RAW_KEY があれば暗号化して「.enc」で置く
    # (GitHub Actions 側の scripts/rawstore.py と同じ方式・同じ鍵)
    data = html.encode("utf-8")
    plain = path
    if RAW_KEY:
        data = encrypt_raw(data)
        path = path + ".enc"
    payload = {"message": message, "content": base64.b64encode(data).decode(), "branch": BRANCH}
    sha = file_sha(path)
    if sha:
        payload["sha"] = sha
    gh("PUT", f"/contents/{path}", payload)
    if RAW_KEY:
        old = file_sha(plain)       # 平文の古い原本が残っていれば消す
        if old:
            gh("DELETE", f"/contents/{plain}", {"message": "管理画面: 平文の原本を削除 (暗号化したものに置き換え)",
                                                "sha": old, "branch": BRANCH})
    return ""


RAW_KEY = os.environ.get("RAW_KEY", "").strip()


def encrypt_raw(data):
    r = subprocess.run(["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-salt", "-pass", "env:RAW_KEY"],
                       input=data, capture_output=True, check=False, env={**os.environ, "RAW_KEY": RAW_KEY})
    if r.returncode != 0:
        raise GitHubError(500, "暗号化できませんでした (openssl)")
    return r.stdout


@app.route("/api/rerun", methods=["POST"])
@login_required
def rerun():
    gh("POST", f"/actions/workflows/{WORKFLOW}/dispatches", {"ref": BRANCH})
    return jsonify(ok=True)


@app.route("/api/kanlog")
@login_required
def kanlog_status():
    """艦ろぐの取得状況 (kanlog ブランチの meta.json) と、取得の実行履歴。"""
    try:
        meta = json.loads(gh("GET", "/contents/meta.json?ref=kanlog", raw=True))
    except GitHubError as e:
        if e.status != 404:
            raise
        meta = None
    try:
        res = gh("GET", f"/actions/workflows/{KANLOG_WORKFLOW}/runs?per_page=6")
        runs_ = [{"id": r["id"], "status": r["status"], "conclusion": r["conclusion"], "event": r["event"],
                  "created_at": r["created_at"], "url": r["html_url"]} for r in res.get("workflow_runs", [])]
    except GitHubError:
        runs_ = []
    return jsonify(meta=meta, runs=runs_, watch=WATCH, wiki=WIKI)


@app.route("/api/kanlog/run", methods=["POST"])
@login_required
def kanlog_run():
    """艦ろぐを今すぐ取りに行く (サイトが更新されていなくても取る)。取れたら再集計も自動で始まる。"""
    gh("POST", f"/actions/workflows/{KANLOG_WORKFLOW}/dispatches", {"ref": BRANCH, "inputs": {"force": "true"}})
    return jsonify(ok=True)


@app.route("/api/runs")
@login_required
def runs():
    res = gh("GET", f"/actions/workflows/{WORKFLOW}/runs?per_page=8")
    out = [{
        "id": r["id"], "status": r["status"], "conclusion": r["conclusion"], "event": r["event"],
        "created_at": r["created_at"], "updated_at": r["updated_at"], "url": r["html_url"],
    } for r in res.get("workflow_runs", [])]
    return jsonify(runs=out)


# ---------------------------------------------------------------- 艦ろぐの取得の見張り
# GitHub Actions の時刻指定 (schedule) は、混んでいると遅れたり飛ばされたりする。
# そこでこのサーバーが、奇数時 (日本時間) の 20〜50 分の間に「その時間の取得がまだ動いていない」ことを
# 確かめ、動いていなければ kanlog.yml を起動する (取得そのものは GitHub 側で行う。このサーバーでは何も取らない)。
# 止めるには .env に KANLOG_WATCHDOG=0 と書く。
WATCH = {"enabled": os.environ.get("KANLOG_WATCHDOG", "1") != "0", "last_check": 0, "last_dispatch": 0, "message": ""}


def _kanlog_watch_once(now):
    jst = time.gmtime(now + 9 * 3600)
    if jst.tm_hour % 2 == 0 or not (20 <= jst.tm_min < 50):
        return None
    slot_start = now - jst.tm_min * 60 - jst.tm_sec          # この奇数時の 00 分
    if WATCH["last_check"] >= slot_start:
        return None                                            # この時間はもう確かめた
    WATCH["last_check"] = now
    cfg = json.loads(gh("GET", f"/contents/admin_config.json?ref={BRANCH}", raw=True))
    if cfg.get("kanlog_rates") is False and cfg.get("kanlog_limited") is False:
        WATCH["message"] = "艦ろぐを使わない設定なので起動しませんでした"
        return False
    try:
        meta = json.loads(gh("GET", "/contents/meta.json?ref=kanlog", raw=True))
    except GitHubError as e:
        if e.status != 404:
            raise
        meta = {}
    if (meta.get("checked_at") or 0) >= slot_start:
        WATCH["message"] = "GitHub の時刻指定で取得済み"
        return False
    res = gh("GET", f"/actions/workflows/{KANLOG_WORKFLOW}/runs?per_page=5")
    for r in res.get("workflow_runs", []):
        t = calendar.timegm(time.strptime(r["created_at"], "%Y-%m-%dT%H:%M:%SZ"))
        if t >= slot_start and r["status"] != "completed":
            WATCH["message"] = "取得の実行中"
            return False
    gh("POST", f"/actions/workflows/{KANLOG_WORKFLOW}/dispatches", {"ref": BRANCH})
    WATCH["last_dispatch"] = now
    WATCH["message"] = "GitHub の時刻指定が動いていなかったので、サーバーから起動しました"
    return True


# ---------------------------------------------------------------- Wiki の限定ページの取得 (1 日 1 回)
# 艦これ攻略Wiki が GitHub Actions からの取得を 403 で断るようになったので、このサーバーから 1 日 1 回、
# 「期間限定ドロップイベント」のページを 1 枚だけ取って、変わっていればリポジトリに置く (置くと集計が始まる)。
# ブラウザのふりはせず、何のプログラムかと連絡先が分かる名前で取りに行く。前回と同じなら送らない。
# 止めるには .env に WIKI_FETCH=0 と書く。
WIKI_URL = "https://wikiwiki.jp/kancolle/" + urllib.parse.quote("期間限定ドロップイベント")
WIKI_UA = f"Kancolle_finder/1.0 (drop-rate site; once a day; +https://github.com/{REPO})"
WIKI_HOUR = int(os.environ.get("WIKI_FETCH_HOUR", "6"))      # 日本時間のこの時台に取る
WIKI_STATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".wiki_fetch.json")          # 前回の取得 (ETag・中身のハッシュ・日付)
WIKI = {"enabled": os.environ.get("WIKI_FETCH", "1") != "0", "last_try": 0, "last_ok": 0, "last_change": 0,
        "message": ""}


def _wiki_state():
    try:
        with open(WIKI_STATE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _wiki_fetch_once(now, force=False):
    jst = time.gmtime(now + 9 * 3600)
    st = _wiki_state()
    today = time.strftime("%Y-%m-%d", jst)
    if not force and (jst.tm_hour != WIKI_HOUR or st.get("date") == today):
        return None
    st["date"] = today
    WIKI["last_try"] = now
    headers = {"User-Agent": WIKI_UA, "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
               "Accept-Language": "ja,en;q=0.5", "Accept-Encoding": "gzip"}
    if st.get("etag"):
        headers["If-None-Match"] = st["etag"]
    if st.get("modified"):
        headers["If-Modified-Since"] = st["modified"]
    try:
        raw, rh = _wiki_get(headers)
        st["etag"] = rh.get("etag") or ""
        st["modified"] = rh.get("last-modified") or ""
    except urllib.error.HTTPError as e:
        if e.code == 304:
            WIKI.update(last_ok=now, message="Wiki のページは前回から変わっていません")
            _wiki_save(st)
            return False
        WIKI["message"] = f"Wiki から取得できませんでした: HTTP {e.code}（管理画面から手動で送ることもできます）"
        _wiki_save(st)
        return False
    html = raw.decode("utf-8", errors="replace")
    h = hashlib.sha256(raw).hexdigest()
    WIKI["last_ok"] = now
    if h == st.get("hash"):
        WIKI["message"] = "Wiki のページは前回から変わっていません"
        _wiki_save(st)
        return False
    err = save_limsrc("current", html, f"サーバー: Wiki の限定ページを取得 ({time.strftime('%Y/%m/%d %H:%M', jst)})")
    if err:
        WIKI["message"] = f"取得したページがおかしいので送りませんでした: {err}"
        _wiki_save(st)
        return False
    st["hash"] = h
    _wiki_save(st)
    WIKI.update(last_change=now, message="Wiki のページが変わっていたので送りました（集計が始まります）")
    return True


def _wiki_get(headers):
    """Wiki のページを取る。Python の標準の通信は Cloudflare に断られることがあるので、
    そのときは同じ名前・同じヘッダーのまま curl で取り直す (ブラウザのふりはしない)。
    戻り値: (中身, {小文字のヘッダー名: 値})"""
    req = urllib.request.Request(WIKI_URL, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return raw, {k.lower(): v for k, v in r.headers.items()}
    except urllib.error.HTTPError as e:
        if e.code != 403:
            raise
    args = ["curl", "-s", "--compressed", "-m", "60", "-D", "-", "-o", "-"]
    for k, v in headers.items():
        if k != "Accept-Encoding":
            args += ["-H", f"{k}: {v}"]
    r = subprocess.run(args + [WIKI_URL], capture_output=True, check=False)
    if r.returncode != 0:
        raise urllib.error.HTTPError(WIKI_URL, 599, "curl failed", {}, None)
    out = r.stdout
    # 途中に「HTTP/1.1 100」などが挟まることがあるので、最後のヘッダーの塊を使う
    while True:
        head, sep, body = out.partition(b"\r\n\r\n")
        if body.startswith(b"HTTP/"):
            out = body
            continue
        break
    lines = head.decode("latin-1").split("\r\n")
    code = int(lines[0].split()[1]) if lines and len(lines[0].split()) > 1 else 599
    rh = {}
    for ln in lines[1:]:
        k, _, v = ln.partition(":")
        rh[k.strip().lower()] = v.strip()
    if code != 200:
        raise urllib.error.HTTPError(WIKI_URL, code, "HTTP error", {}, None)
    return body, rh


def _wiki_save(st):
    try:
        with open(WIKI_STATE, "w", encoding="utf-8") as f:
            json.dump(st, f)
    except OSError:
        pass


@app.route("/api/wiki/run", methods=["POST"])
@login_required
def wiki_run():
    """Wiki の限定ページを今すぐ取りに行く。"""
    try:
        r = _wiki_fetch_once(time.time(), force=True)
    except Exception as e:  # noqa: BLE001
        return jsonify(error=f"取得できませんでした: {e}"), 502
    return jsonify(ok=True, changed=bool(r), message=WIKI["message"])


def _kanlog_watch_loop():
    while True:
        time.sleep(60)
        if WATCH["enabled"]:
            try:
                _kanlog_watch_once(time.time())
            except Exception as e:  # noqa: BLE001  見張りが止まらないように、何があっても続ける
                WATCH["message"] = f"見張りでエラー: {e}"
        if WIKI["enabled"]:
            try:
                _wiki_fetch_once(time.time())
            except Exception as e:  # noqa: BLE001
                WIKI["message"] = f"Wiki の取得でエラー: {e}"


if (WATCH["enabled"] or WIKI["enabled"]) and TOKEN:
    threading.Thread(target=_kanlog_watch_loop, name="kanlog-watch", daemon=True).start()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "8787")), debug=False)

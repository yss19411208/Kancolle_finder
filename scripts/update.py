#!/usr/bin/env python3
"""poi-server のダンプから ドロップ / 建造データを集計して JSON を出力する。

GitHub Actions から毎日実行される想定。手元で試す場合:
    pip install pymongo
    python scripts/update.py --state-dir state
    python scripts/update.py --state-dir state --drop-file dropshiprecords.gz --create-file createshiprecords.gz

入力 (リポジトリ直下):
    Normal_Drop_Ship.json   常駐ドロップ (管理画面で編集)
    admin_config.json       アップデート日時 / 終了日 / 手動限定 / 除外 (管理画面で編集)
出力:
    Drop_Data.json  Build_Data.json  Update.json  data/ship_master.json  data/map_routes.json
状態 (state ブランチに保存。月ごとの集計結果):
    state/drop_YYYY-MM.json.gz  state/build_YYYY-MM.json.gz
"""
import argparse
import bisect
import calendar
import gzip
import hashlib
import json
import os
import struct
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JST = timezone(timedelta(hours=9))
DT_FMT = "%Y/%m/%d %H:%M:%S"

DUMP_BASE = os.environ.get("POI_DUMP_BASE", "https://api.poi.moe/dump/")
# 過去月のアーカイブ。ファイル名は <種別>-<翌月1日0時(UTC)のUNIX時刻を16進>.gz
ARCHIVE_BASE = os.environ.get("POI_ARCHIVE_BASE", "https://db.poi.moe/")
STATE_VERSION = 7
HISTORY_MONTHS = 12       # 常設の判定に使う期間 (か月)。admin_config.json の history_months で変更できる
ARCHIVE_PER_RUN = 6       # 1 回の実行で取り込む過去月の数。残りがあれば GitHub Actions が続けて自分を起動する
DAY = 86400
WEEK = 7 * DAY
RECENT_DROPS = 20          # 「最後に出たころの率」を出すのに使うドロップ数
GAP_EXPECT = 8            # その期間に「8 回以上は出るはず」なのに 0 回なら、本当に出ていないとみなす (偶然 0 回の確率は約 0.03%)
NEW_DAYS = 60             # 出始めてからこの日数より短いものは「最近出始めた」(限定の可能性) とする
RATE_MODES = ("node_s", "node_all", "map_all")
# 艦ろぐ: 運営者の方のご希望で、出典は「艦ろぐ」へのリンクのみ (データの提供元の名前は書かない)
KL_ALWAYS_DAYS = 365     # 途切れずにこの日数より前から出ている艦は、艦ろぐの印があっても常設
KL_STOP_OVERRIDE = 2    # poi で出なくなった艦でも、艦ろぐで poi の最後より後にこれだけ出ていれば常設のまま
LIM_WAIT_EXPECT = 3     # 限定で継続中なのにアップデート後まだ出ていない艦: 出るはずの回数がこれ未満なら載せたまま
TABLE_MIN_DAYS = 30     # 「今のドロップ表になってから」で率を出すのは、表が変わって 30 日たってから
KANLOG_SOURCE = {"name": "艦ろぐ", "url": "https://kanlog.info/", "use": "ドロップ率・期間限定の確認"}

SOURCES = [
    {"name": "poi-db ドロップ記録・建造記録 (poi-server)", "url": "https://github.com/poooi/poi-server/wiki",
     "use": "ドロップ率・常設/限定の判定・建造レシピ"},
    {"name": "艦これ攻略Wiki 期間限定ドロップイベント", "url": "https://wikiwiki.jp/kancolle/%E6%9C%9F%E9%96%93%E9%99%90%E5%AE%9A%E3%83%89%E3%83%AD%E3%83%83%E3%83%97%E3%82%A4%E3%83%99%E3%83%B3%E3%83%88",
     "use": "限定ドロップの確認"},
    {"name": "api_start2 (Tibowl)", "url": "https://github.com/Tibowl/api_start2", "use": "艦ID→艦名・艦種・レア度 (api_backs)"},
    {"name": "poi 海域データ (fcd/map.json)", "url": "https://github.com/poooi/poi", "use": "セルID→マス名"},
    {"name": "KC3改 edges.json", "url": "https://github.com/KC3Kai/KC3Kai", "use": "セルID→マス名の補完"},
    {"name": "KC3改 abyssal_stats.json", "url": "https://github.com/KC3Kai/KC3Kai", "use": "敵艦の耐久・装甲・火力などと装備"},
]
START2_URLS = [
    "https://raw.githubusercontent.com/Tibowl/api_start2/master/start2.json",
]
POI_MAP_URL = "https://raw.githubusercontent.com/poooi/poi/master/assets/data/fcd/map.json"
KC3_EDGES_URL = "https://raw.githubusercontent.com/KC3Kai/KC3Kai/master/src/data/edges.json"
KC3_ABYSSAL_URL = "https://raw.githubusercontent.com/KC3Kai/KC3Kai/master/src/data/abyssal_stats.json"
# 敵編成
COMP_VERSION = 3         # 2: 編成ごとに出た艦を、アップデート日時 (cuts) で区切った期間ごとに持つ
                         # 3: 誤記録として捨てた記録は編成からも除き、編成は数を絞らずにすべて持つ
COMP_MAX = 300           # 1 マス・1 期間で持つ編成の上限 (異常なデータへの備え。普通はこれよりずっと少ない)
COMP_MIN_RECORDS = 300   # 当月の記録がこれより少ないマスは、前の月の分も合わせて出す
FORMATIONS = {1: "単縦陣", 2: "複縦陣", 3: "輪形陣", 4: "梯形陣", 5: "単横陣", 6: "警戒陣",
              11: "第一警戒航行序列", 12: "第二警戒航行序列", 13: "第三警戒航行序列", 14: "第四警戒航行序列"}

TYPE_LABELS = ["戦艦級", "航空母艦", "重巡級", "軽巡級", "駆逐艦", "海防艦", "潜水艦", "補助艦艇"]
# api_stype -> 8 分類の添字 (艦これWikiの出撃ドロップ表と同じ並び)
STYPE_TI = {8: 0, 9: 0, 10: 0, 12: 0, 7: 1, 11: 1, 18: 1, 5: 2, 6: 2,
            3: 3, 4: 3, 21: 3, 2: 4, 1: 5, 13: 6, 14: 6}
MAX_WORLD = 7            # 通常海域のみ (イベント海域は対象外)
BUILD_TOP_RECIPES = 60   # 1 艦あたりに出力するレシピ数の上限
BUILD_TOP_SECRETARY = 12
HISTORY_DETAIL_MAX = 20
LOG_KEEP = 40             # 管理画面に出す「データ更新の記録」の保持件数
LOG_DETAIL_MAX = 15       # 更新履歴に個別に書く件数の上限 (超えたら件数だけ)
FLEET_HOLD = 50           # 敵編成の確認: この回数以下しか出ていない編成は、記録を後で取り消せるよう控えておく
FLEET_MIN_SHARE = 0.001  # その月のマスの戦闘の 0.1% 未満しか出ない敵編成 (かつ FLEET_HOLD 回以下) の記録は誤記録として捨てる
REP_KEEP = 30             # 艦ごとに控える報告者の数の上限
MIN_NODE_BATTLES = 100   # 判定期間の戦闘がこれ未満のマスは載せない (戦闘の無いマスの誤った記録など)
SINGLE_MIN_BATTLES = 2000    # 報告 1 件だけで、そのマスの戦闘数がこれ以上なら誤報告とみなして掲載しない


def log(*a):
    print(*a, flush=True)


def warn(msg):
    print(f"::warning::{msg}", flush=True)


# ---------------------------------------------------------------- 入出力
def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, obj, compact=False):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        if compact:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        else:
            json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")


def http_get(url, dest=None, timeout=120, tries=8):
    """URL を取得する。dest を渡すとファイルに保存し、途中で切れたら続きから取り直す (Range)。
    Content-Length と受け取ったサイズが合うまで完了とみなさない。"""
    ua = {"User-Agent": "Kancolle_finder-updater (+https://github.com/yss19411208/Kancolle_finder)"}
    last, size, total = None, 0, None
    if dest is not None:
        open(dest, "wb").close()
    for i in range(tries):
        try:
            headers = dict(ua)
            if dest is not None and size:
                headers["Range"] = f"bytes={size}-"
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
                if dest is None:
                    return r.read()
                if size and r.status != 206:   # 続きから取れないサーバーなら最初から
                    log("  続きからの取得に対応していないため、最初から取り直します")
                    size = 0
                    open(dest, "wb").close()
                cl = r.headers.get("Content-Length")
                if r.status == 206:
                    cr = r.headers.get("Content-Range", "")
                    if "/" in cr and cr.rsplit("/", 1)[1].isdigit():
                        total = int(cr.rsplit("/", 1)[1])
                elif cl and cl.isdigit():
                    total = int(cl)
                with open(dest, "ab") as f:
                    while True:
                        chunk = r.read(1 << 20)
                        if not chunk:
                            break
                        f.write(chunk)
                        size += len(chunk)
            if total is None or size >= total:
                return size
            raise IOError(f"途中で切れました ({size / 1e6:.1f} / {total / 1e6:.1f} MB)")
        except Exception as e:  # noqa: BLE001
            if isinstance(e, urllib.error.HTTPError) and e.code == 404:
                raise RuntimeError(f"ファイルがありません (404): {url}") from e
            last = e
            more = f"、{size / 1e6:.1f} MB まで受信済み・続きから再開" if dest is not None and size else ""
            log(f"  取得失敗 ({i + 1}/{tries}) {url}: {e}{more}")
            time.sleep(min(60, 5 * (i + 1)))
    raise RuntimeError(f"取得できませんでした: {url}: {last}")


def http_head(url, timeout=30):
    """ダンプの更新を調べるため、Last-Modified と Content-Length だけを取る。失敗したら None。"""
    try:
        req = urllib.request.Request(url, method="HEAD", headers={
            "User-Agent": "Kancolle_finder-updater (+https://github.com/yss19411208/Kancolle_finder)"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            lm, cl = r.headers.get("Last-Modified"), r.headers.get("Content-Length")
            return f"{lm}|{cl}" if (lm or cl) else None
    except Exception as e:  # noqa: BLE001
        log(f"  更新の確認に失敗 ({url}): {e}")
        return None


def parse_dt(s):
    """'YYYY/MM/DD HH:MM:SS' (日本時間) -> epoch 秒。秒や時刻は省略可。"""
    s = (s or "").strip().replace("-", "/").replace("T", " ")
    for fmt in (DT_FMT, "%Y/%m/%d %H:%M", "%Y/%m/%d"):
        try:
            return int(datetime.strptime(s, fmt).replace(tzinfo=JST).timestamp())
        except ValueError:
            pass
    raise ValueError(f"日時の形式が不正です: {s!r}")


def fmt_dt(epoch):
    return datetime.fromtimestamp(epoch, JST).strftime(DT_FMT)


# ---------------------------------------------------------------- マスターデータ
def norm_name(s):
    return "".join(str(s).split()).replace("　", "").lower()


def refresh_enemy_master(s2):
    """深海棲艦の名前・艦種 (api_start2) と、耐久・装甲・火力など (KC3改) を data/enemy_master.json に保存する。
    {艦ID: {"n": 名前, "y": elite/flagship, "t": 艦種名, "hp", "ar", "fp", "tp", "aa", "ev", "asw", "los", "luck",
            "spd", "rng", "eq": [装備名]}}"""
    path = os.path.join(ROOT, "data", "enemy_master.json")
    stype = {x["api_id"]: x["api_name"] for x in s2.get("api_mst_stype", [])}
    items = {x["api_id"]: x["api_name"] for x in s2.get("api_mst_slotitem", [])}
    try:
        aby = json.loads(http_get(KC3_ABYSSAL_URL, timeout=60))
    except Exception as e:  # noqa: BLE001
        warn(f"敵艦の性能 (KC3改) を取得できず、名前だけにします: {e}")
        aby = {}
    out = {}
    for x in s2.get("api_mst_ship", []):
        if x["api_id"] <= 1500 or not x.get("api_name"):
            continue
        e = {"n": x["api_name"], "y": x.get("api_yomi") if x.get("api_yomi") not in ("", "-") else "",
             "t": stype.get(x.get("api_stype"), "")}
        a = aby.get(str(x["api_id"])) or {}
        for k, src in (("hp", "api_taik"), ("ar", "api_souk"), ("fp", "api_houg"), ("tp", "api_raig"),
                       ("aa", "api_tyku"), ("ev", "kc3_evas"), ("asw", "kc3_asw"), ("los", "kc3_los"),
                       ("luck", "api_luck"), ("spd", "api_soku"), ("rng", "api_leng")):
            if isinstance(a.get(src), (int, float)):
                e[k] = a[src]
        if a.get("kc3_slots"):
            e["eq"] = [items.get(i, f"#{i}") for i in a["kc3_slots"] if i and i > 0]
        out[str(x["api_id"])] = e
    if len(out) > 300 and out != load_json(path, {}):
        save_json(path, out, compact=True)


def refresh_masters(offline=False):
    """艦ID->艦名、海域のセルID->マス名 を取得。失敗時はリポジトリ内のキャッシュを使う。"""
    ship_path = os.path.join(ROOT, "data", "ship_master.json")
    route_path = os.path.join(ROOT, "data", "map_routes.json")
    ships = load_json(ship_path, {})
    routes = load_json(route_path, {})
    if not offline:
        for url in START2_URLS:
            try:
                s2 = json.loads(http_get(url, timeout=60))
                new = {}
                for s in s2["api_mst_ship"]:
                    if s["api_id"] >= 1500 or not s.get("api_name"):
                        continue  # 1500 以上は深海棲艦
                    new[str(s["api_id"])] = {
                        "name": s["api_name"],
                        "ti": STYPE_TI.get(s.get("api_stype"), 7),
                        "base": 1 if s.get("api_sortno") or s.get("api_sort_id") else 0,
                        "backs": s.get("api_backs") or 0,     # 背景の色 = レア度 (1〜8)
                    }
                if len(new) > 300:
                    if new != ships:
                        save_json(ship_path, new, compact=True)
                    ships = new
                    refresh_enemy_master(s2)
                    break
            except Exception as e:  # noqa: BLE001
                warn(f"艦マスターの更新に失敗 (キャッシュを使用): {e}")
        try:
            new = {}
            data = json.loads(http_get(POI_MAP_URL, timeout=60))["data"]
            for m, v in data.items():
                a = m.split("-")
                if len(a) == 2 and a[0].isdigit() and int(a[0]) <= MAX_WORLD:
                    new[m] = {e: r[1] for e, r in v.get("route", {}).items() if r and r[1]}
            try:  # poi に無い辺は KC3改 のデータで補う
                kc3 = json.loads(http_get(KC3_EDGES_URL, timeout=60))
                for k, v in kc3.items():
                    m = k.replace("World ", "")
                    a = m.split("-")
                    if len(a) == 2 and a[0].isdigit() and int(a[0]) <= MAX_WORLD:
                        d = new.setdefault(m, {})
                        for e, r in v.items():
                            d.setdefault(e, r[1])
            except Exception as e:  # noqa: BLE001
                log(f"  KC3 edges は取得できず (poi のみ使用): {e}")
            if len(new) >= 30:
                if new != routes:
                    save_json(route_path, new, compact=True)
                routes = new
        except Exception as e:  # noqa: BLE001
            warn(f"海域ルートの更新に失敗 (キャッシュを使用): {e}")
    if not ships or not routes:
        raise SystemExit("マスターデータがありません (data/ship_master.json, data/map_routes.json)")
    return ships, routes


# ---------------------------------------------------------------- mongodump アーカイブ
def iter_archive_docs(path):
    """mongodump --archive (gzip) を流し読みして BSON ドキュメントを順に返す。

    アーカイブは [magic][header][collection metadata...][0xFFFFFFFF] の後に
    [namespace header][doc...][0xFFFFFFFF] が繰り返される。データ以外の
    ドキュメント (_id を持たない) は呼び出し側で読み飛ばす。
    """
    import bson  # pymongo 同梱

    opener = gzip.open
    with open(path, "rb") as probe:
        if probe.read(2) != b"\x1f\x8b":
            opener = open
    with opener(path, "rb") as f:
        head = f.read(4)
        if head != b"\x6d\xe2\x99\x81":      # magic が無ければ素の BSON 連結として扱う
            buf = head
        else:
            buf = b""
        read = f.read
        while True:
            sz = buf + read(4 - len(buf))
            buf = b""
            if len(sz) < 4:
                return
            if sz == b"\xff\xff\xff\xff":
                continue
            n = struct.unpack("<i", sz)[0]
            if n < 5 or n > 16 * 1024 * 1024:
                raise ValueError(f"BSON のサイズが不正です ({n})。ダンプ形式が変わった可能性があります")
            body = read(n - 4)
            if len(body) < n - 4:
                warn("ダンプが途中で切れています")
                return
            yield bson.decode(sz + body)


def oid_ts(doc):
    oid = doc.get("_id")
    try:
        return int.from_bytes(oid.binary[:4], "big")
    except AttributeError:
        return None


def month_of(ts):
    return time.strftime("%Y-%m", time.gmtime(ts))  # ダンプは UTC の月初でリセットされる


def month_start(month):
    y, m = map(int, month.split("-"))
    return calendar.timegm((y, m, 1, 0, 0, 0))


def next_month(month):
    y, m = map(int, month.split("-"))
    return f"{y + (m == 12)}-{m % 12 + 1:02d}"


def archive_url(kind_file, month):
    """month (UTC) の全記録が入った過去月アーカイブの URL。"""
    return f"{ARCHIVE_BASE}{kind_file}-{month_start(next_month(month)):x}.gz"


# ---------------------------------------------------------------- ドロップ集計
def day_bucket(ts, cuts):
    """日本時間の 1 日ごとの区間の開始時刻。登録済みのアップデート日時 (cuts) でも区切る。"""
    b = ts - (ts + 9 * 3600) % DAY
    if cuts:
        i = bisect.bisect_right(cuts, ts)
        if i and cuts[i - 1] > b:
            b = cuts[i - 1]
    return b


def aggregate_drops(path, routes, cuts=()):
    """戻り値: {month: state}。

    state = {
      month, records, first, last, cuts, final,
      tot:  {map: {node: {"bn": isBossの記録数, "S": [戦闘数, {艦ID: 数}], "O": [..A/B勝利..]}}},
      dden: {map: {node: {区間の開始時刻: [S戦闘数, A/B戦闘数]}}},
      dsid: {map: {node: {艦ID: {区間の開始時刻: [S, A/B]}}}},     # 全艦
      lastdrop: {map: {node: {艦ID: 最後にドロップした時刻}}},
      rep:  {map: {node: {艦ID: [報告者(最大30), {ツール: 数}, 1時間の最大件数]}}},
      orig: {map: {node: {ツール: 数}}},     # マス全体のツールの内訳
      rej:  {map: {node: {理由: 数}}}        # 誤記録として捨てた件数
    }
    誤記録として捨てるもの: 海域名 (quest) が無い / 敵編成が空 / そのマスでほとんど出ない敵編成
    (別のマスの記録が紛れ込んだもの)。
    区間は日本時間の 1 日ごと。さらにアップデート日時でも区切るので、
    登録済みの日時については秒単位で正確に「それ以降」だけを取り出せる。
    """
    cuts = sorted(set(cuts))
    cnt = defaultdict(int)       # (month, mapId, cell, rank, sid) -> n
    dden = defaultdict(int)      # (month, mapId, cell, bucket, rank) -> n
    dsid = defaultdict(int)      # (month, mapId, cell, bucket, rank, sid) -> n
    bosscnt = defaultdict(int)   # (month, mapId, cell) -> isBoss が付いた記録の数
    lastdrop = {}
    meta = {}
    total = used = 0
    fcnt = defaultdict(int)      # (month, mapId, cell, 敵編成) -> n
    # (month, mapId, cell, 本隊, 随伴, 陣形, 艦隊名) -> [n, 基本経験値, S勝利数, A/B勝利数, {艦ID: [S, A/B]}]
    comp = defaultdict(lambda: [0, 0, 0, 0, defaultdict(lambda: [0, 0])])   # キーの最後に期間の開始 (cuts で区切る)
    hold = {}                    # 同上 -> [(bk, rc, sid)] (FLEET_HOLD 回まで)
    rej = defaultdict(int)       # (month, mapId, cell, 理由) -> n
    repo = {}                    # (month, mapId, cell, sid) -> [set(報告者), Counter(ツール), Counter(時)]
    orig = defaultdict(int)      # (month, mapId, cell, ツール) -> n
    quests = defaultdict(lambda: defaultdict(int))
    for d in iter_archive_docs(path):
        if "mapId" not in d or "_id" not in d:
            continue
        total += 1
        try:
            map_id = int(d["mapId"])
            if map_id // 10 > MAX_WORLD or map_id < 11 or (d.get("mapLv") or 0) != 0:
                continue
            rank = d.get("rank")
            if rank == "S":
                rc = 0
            elif rank in ("A", "B"):
                rc = 1
            else:
                continue
            ts = oid_ts(d)
            if ts is None:
                continue
            cell = int(d.get("cellId", -1))
            sid = int(d.get("shipId") or 0)
            if sid < 0:
                sid = 0
        except (TypeError, ValueError):
            continue
        mo = month_of(ts)
        q = d.get("quest")
        fleet = tuple(d.get("enemyShips1") or ())
        if not q:
            rej[(mo, map_id, cell, "海域名なし")] += 1
            continue
        if not fleet:
            rej[(mo, map_id, cell, "敵編成なし")] += 1
            continue
        quests[map_id][q] += 1
        bk = day_bucket(ts, cuts)
        used += 1
        fk = (mo, map_id, cell, fleet)
        fcnt[fk] += 1
        ck = None
        try:
            ci = bisect.bisect_right(cuts, ts)
            sg = cuts[ci - 1] if ci and cuts[ci - 1] >= month_start(mo) - 9 * 3600 else month_start(mo) - 9 * 3600
            ck = (mo, map_id, cell, fleet, tuple(d.get("enemyShips2") or ()),
                  int(d.get("enemyFormation") or 0), str(d.get("enemy") or "")[:30], sg)
            cv = comp[ck]
            cv[0] += 1
            cv[1] = max(cv[1], int(d.get("baseExp") or 0))
            cv[2 + rc] += 1
            if sid:
                cv[4][sid][rc] += 1
        except (TypeError, ValueError):
            pass
        if fcnt[fk] <= FLEET_HOLD:
            hold.setdefault(fk, []).append((bk, rc, sid, q, ck))
        elif fk in hold:
            del hold[fk]
        ok = str(d.get("origin") or "?").split("/")[0]
        orig[(mo, map_id, cell, ok)] += 1
        if sid:
            fp = d.get("teitokuId") or f"{d.get('origin')}|{d.get('teitokuLv')}"
            rp = repo.get((mo, map_id, cell, sid))
            if rp is None:
                rp = repo[(mo, map_id, cell, sid)] = [set(), defaultdict(int), defaultdict(int), 0]
            rp[3] += 1
            if len(rp[0]) < REP_KEEP:
                rp[0].add(hashlib.sha1(str(fp).encode()).hexdigest()[:10])
            rp[1][ok] += 1
            if rp[3] <= 500:
                rp[2][ts // 3600] += 1
        cnt[(mo, map_id, cell, rc, sid)] += 1
        dden[(mo, map_id, cell, bk, rc)] += 1
        if sid:
            dsid[(mo, map_id, cell, bk, rc, sid)] += 1
            k = (mo, map_id, cell, sid)
            if ts > lastdrop.get(k, 0):
                lastdrop[k] = ts
        if d.get("isBoss"):
            bosscnt[(mo, map_id, cell)] += 1
        m = meta.setdefault(mo, [0, ts, ts])
        m[0] += 1
        if ts < m[1]:
            m[1] = ts
        if ts > m[2]:
            m[2] = ts
    # 誤記録の取り消し: そのマスでほとんど出ない敵編成 / 海域名が他と違う
    node_n = defaultdict(int)
    for (mo, map_id, cell, rc, sid), n in cnt.items():
        node_n[(mo, map_id, cell)] += n
    main_q = {m: max(qs.items(), key=lambda kv: kv[1])[0] for m, qs in quests.items()}
    dropped = 0
    for (mo, map_id, cell, fleet), lst in hold.items():
        bad_fleet = fcnt[(mo, map_id, cell, fleet)] / max(1, node_n[(mo, map_id, cell)]) < FLEET_MIN_SHARE
        for bk, rc, sid, q, ck in lst:
            reason = ("ほかのマスの敵編成" if bad_fleet else
                      "海域名が違う" if q != main_q.get(map_id) else None)
            if not reason:
                continue
            dropped += 1
            cv = comp.get(ck) if ck else None       # 敵編成の集計からも除く
            if cv:
                cv[0] -= 1
                cv[2 + rc] -= 1
                if sid:
                    cv[4][sid][rc] -= 1
            rej[(mo, map_id, cell, reason)] += 1
            cnt[(mo, map_id, cell, rc, sid)] -= 1
            dden[(mo, map_id, cell, bk, rc)] -= 1
            if sid:
                dsid[(mo, map_id, cell, bk, rc, sid)] -= 1
                rp = repo.get((mo, map_id, cell, sid))
                if rp:
                    rp[3] -= 1
    for dct in (cnt, dden, dsid):
        for k in [k for k, v in dct.items() if v <= 0]:
            del dct[k]
    for k in [k for k, v in comp.items() if v[0] <= 0]:
        del comp[k]
    for v in comp.values():
        for sid_ in [x for x, ab in v[4].items() if ab[0] + ab[1] <= 0]:
            del v[4][sid_]
    alive = {(k[0], k[1], k[2], k[5]) for k in dsid}
    for k in [k for k in lastdrop if k not in alive]:
        del lastdrop[k]
    log(f"  ドロップ: {total:,} 件中 {used - dropped:,} 件を集計 (通常海域・S/A/B勝利)。"
        f"誤記録として除外 {sum(rej.values()):,} 件")

    def place(map_id, cell):
        m = f"{map_id // 10}-{map_id % 10}"
        return m, routes.get(m, {}).get(str(cell), f"#{cell}")

    out = {}
    for mo, (n, first, last) in meta.items():
        out[mo] = {"v": STATE_VERSION, "month": mo, "records": n, "first": first, "last": last,
                   "cuts": cuts, "final": False, "tot": {}, "dden": {}, "dsid": {}, "lastdrop": {},
                   "rep": {}, "orig": {}, "rej": {}, "comp": {}, "compv": COMP_VERSION}
    unknown = set()
    for (mo, map_id, cell, rc, sid), n in cnt.items():
        m, node = place(map_id, cell)
        if node.startswith("#"):
            unknown.add(f"{m}{node}")
        t = out[mo]["tot"].setdefault(m, {}).setdefault(node, {"bn": 0, "S": [0, {}], "O": [0, {}]})
        r = t["S" if rc == 0 else "O"]
        r[0] += n
        if sid:
            r[1][str(sid)] = r[1].get(str(sid), 0) + n
    for (mo, map_id, cell), n in bosscnt.items():
        m, node = place(map_id, cell)
        t = out[mo]["tot"].get(m, {}).get(node)
        if t is not None:
            t["bn"] += n
    for (mo, map_id, cell, bk, rc), n in dden.items():
        m, node = place(map_id, cell)
        h = out[mo]["dden"].setdefault(m, {}).setdefault(node, {}).setdefault(str(bk), [0, 0])
        h[rc] += n
    for (mo, map_id, cell, bk, rc, sid), n in dsid.items():
        m, node = place(map_id, cell)
        h = (out[mo]["dsid"].setdefault(m, {}).setdefault(node, {})
             .setdefault(str(sid), {}).setdefault(str(bk), [0, 0]))
        h[rc] += n
    for (mo, map_id, cell, sid), ts in lastdrop.items():
        m, node = place(map_id, cell)
        d = out[mo]["lastdrop"].setdefault(m, {}).setdefault(node, {})
        if ts > d.get(str(sid), 0):
            d[str(sid)] = ts
    for (mo, map_id, cell, sid), (fps, oks, hrs, n) in repo.items():
        if n <= 0 or (mo, map_id, cell, sid) not in alive:
            continue
        m, node = place(map_id, cell)
        # 同じマス名に複数のセル番号がある海域 (ルート違い) は足し合わせる
        cur = out[mo]["rep"].setdefault(m, {}).setdefault(node, {}).get(str(sid))
        if cur is None:
            cur = out[mo]["rep"][m][node][str(sid)] = [[], {}, 0]
        cur[0] = sorted(set(cur[0]) | fps)[:REP_KEEP]
        for ok, v in oks.items():
            cur[1][ok] = cur[1].get(ok, 0) + v
        cur[2] = max(cur[2], max(hrs.values()) if hrs else 0)
    for (mo, map_id, cell, ok), n in orig.items():
        m, node = place(map_id, cell)
        o = out[mo]["orig"].setdefault(m, {}).setdefault(node, {})
        o[ok] = o.get(ok, 0) + n
    for (mo, map_id, cell, reason), n in rej.items():
        if mo not in out:
            continue
        m, node = place(map_id, cell)
        o = out[mo]["rej"].setdefault(m, {}).setdefault(node, {})
        o[reason] = o.get(reason, 0) + n
    # 敵編成: マスごと (セル番号違いの同じマスは足す) に、すべて
    # 編成ごとに、その編成の戦闘で出た艦の数も残す (「この編成で出た」「この編成での率」の表示用)
    tmp = defaultdict(lambda: defaultdict(lambda: [0, 0, 0, 0, defaultdict(lambda: [0, 0])]))
    for (mo, map_id, cell, f1, f2, fm, nm, sg), (n, ex, bS, bO, dr) in comp.items():
        m, node = place(map_id, cell)
        v = tmp[(mo, m, node)][(f1, f2, fm, nm, sg)]
        v[0] += n
        v[1] = max(v[1], ex)
        v[2] += bS
        v[3] += bO
        for sid, (a, b) in dr.items():
            v[4][sid][0] += a
            v[4][sid][1] += b
    for (mo, m, node), fl in tmp.items():
        if mo not in out:
            continue
        tot = sum(v[0] for v in fl.values())
        # 期間 (アップデートで区切った区間) ごとに、すべて (異常なデータへの備えとして COMP_MAX 個まで)
        bysg = defaultdict(list)
        for kk, vv in fl.items():
            bysg[kk[4]].append((kk, vv))
        top = [x for lst in bysg.values() for x in sorted(lst, key=lambda kv: -kv[1][0])[:COMP_MAX]]
        out[mo]["comp"].setdefault(m, {})[node] = {
            "n": tot, "f": [[list(f1), list(f2), fm, nm, n, ex, bS, bO, {str(k): v for k, v in dr.items()}, sg]
                            for (f1, f2, fm, nm, sg), (n, ex, bS, bO, dr) in top]}
    if unknown:
        warn("マス名が不明なセルがあります (#番号で表示): " + ", ".join(sorted(unknown)[:30]))
    return out


def build_enemy_data(states, now, ships_by_id=None, judge=None, cutoff=None):
    """公開ページの「敵編成」用 (data/enemy.json)。最新の月 (記録が少ないマスは前の月も合わせて) の敵編成を、
    出た割合の多い順に、誤記録として捨てた編成以外をすべて出す。"""
    em = load_json(os.path.join(ROOT, "data", "enemy_master.json"), {}) or {}
    ships_by_id = ships_by_id or {}
    months = sorted((mo for mo, st in states.items() if st.get("comp")), reverse=True)
    maps, used = {}, set()
    # 誤記録の編成は、COMP_VERSION 3 で取り込んだ月では集計の段階で除いてある。それより前の形式の月が
    # 混じっている間は、取り込みのときの誤記録の目安 (FLEET_MIN_SHARE 未満) で除く
    min_share = 0.0 if all(states[mo].get("compv", 0) >= 3 for mo in months[:2]) else FLEET_MIN_SHARE
    places = {(m, node) for mo in months[:2] for m, v in states[mo]["comp"].items() for node in v}
    for m, node in places:
        acc, n, src = defaultdict(lambda: [0, 0, 0, 0, {}]), 0, []
        for mo in months[:2]:
            c = states[mo]["comp"].get(m, {}).get(node)
            if not c:
                continue
            for row in c["f"]:
                f1, f2, fm, nm, k, ex = row[:6]
                v = acc[(tuple(f1), tuple(f2), fm, nm)]
                v[0] += k
                v[1] = max(v[1], ex)
                if len(row) >= 9:      # 編成ごとの S/A/B 勝利の数と、出た艦
                    v[2] += row[6]
                    v[3] += row[7]
                    for sid, (a, b) in row[8].items():
                        w = v[4].setdefault(sid, [0, 0])
                        w[0] += a
                        w[1] += b
            n += c["n"]
            src.append(mo)
            if n >= COMP_MIN_RECORDS:
                break
        # 同じ顔ぶれで陣形だけ違うものは 1 つにまとめ、陣形ごとの割合を付ける
        grp = {}
        for (f1, f2, fm, nm), (k, ex, bS, bO, dr) in acc.items():
            g = grp.setdefault((f1, f2, nm), {"k": 0, "exp": 0, "fm": defaultdict(int), "b": [0, 0], "d": {}})
            g["k"] += k
            g["exp"] = max(g["exp"], ex)
            g["fm"][fm] += k
            g["b"][0] += bS
            g["b"][1] += bO
            for sid, (a, b) in dr.items():
                w = g["d"].setdefault(sid, [0, 0])
                w[0] += a
                w[1] += b
        fl = []
        for (f1, f2, nm), g in sorted(grp.items(), key=lambda kv: -kv[1]["k"]):
            if n and g["k"] / n >= min_share:
                fms = [[fm, round(k / g["k"] * 100)] for fm, k in sorted(g["fm"].items(), key=lambda kv: -kv[1])
                       if k / g["k"] >= 0.02]
                fl.append({"s": list(f1), "s2": list(f2), "nm": nm, "r": round(g["k"] / n * 100, 1), "k": g["k"],
                           "exp": g["exp"], "fm": fms, "b": g["b"]})
                used.update(f1)
                used.update(f2)
        if fl:
            maps.setdefault(m, {})[node] = {"n": n, "months": sorted(src), "fleets": fl}
    drops = build_enemy_drops(states, maps, ships_by_id, judge, cutoff, used)
    ships = {str(i): em[str(i)] for i in sorted(used) if str(i) in em}
    for i in sorted(used):
        ships.setdefault(str(i), {"n": f"#{i}", "y": "", "t": ""})
    return {"generated": fmt_dt(now), "formations": {str(k): v for k, v in FORMATIONS.items()},
            "sources": [{"name": "poi-db ドロップ記録 (poi-server)", "url": "https://github.com/poooi/poi-server/wiki",
                         "use": "敵編成・陣形・出た割合"},
                        {"name": "KC3改 abyssal_stats.json", "url": "https://github.com/KC3Kai/KC3Kai",
                         "use": "敵艦の耐久・装甲・火力など"},
                        {"name": "api_start2 (Tibowl)", "url": "https://github.com/Tibowl/api_start2", "use": "敵艦の名前・艦種"}],
            "ships": ships, "maps": maps}, drops


def build_enemy_drops(states, maps, ships_by_id, judge, cutoff, used):
    """艦ごとの「ドロップした編成」(data/enemy_drop/海域.json)。
    常設の艦は判定期間のすべての記録、限定の艦は最新のアップデート以降 (限定ドロップの期間) の記録で、
    その艦が出た編成と、その編成で S / A/B 勝利したうちの何回出たか (ドロップ率) を出す。
    {マス: {"fl": [{s, s2, nm, c: 今の編成一覧 (enemy.json) での番号 or -1}],
            "ships": {艦名: {"from": 期間の開始 or "", "lim": 0/1, "n": 期間の記録数, "tot": [S, A/B],
                             "d": [[fl の番号, S で出た数, A/B で出た数, S 勝利数, A/B 勝利数, 出た割合%]],
                             "other": [S, A/B]}}}}"""
    name_of = {str(k): v.get("name") for k, v in (ships_by_id or {}).items()}
    sid_of = {v: k for k, v in name_of.items() if v}
    cols = (judge or {}).get("columns", [])
    pubs = defaultdict(dict)        # (海域, マス) -> {艦ID: 期間の開始 (None = すべて)}
    for r in (judge or {}).get("rows", []):
        x = dict(zip(cols, r))
        if x.get("published") not in ("常設", "限定") or x.get("ship") not in sid_of:
            continue
        lim = x["published"] == "限定"
        pubs[(x["map"], x["node"])][sid_of[x["ship"]]] = (cutoff if (lim and cutoff) else None, lim)
    # 編成の組み合わせごとに全期間の記録を集める: (海域, マス) -> [(期間の開始, 編成キー, k, bS, bO, {艦ID: [S, A/B]})]
    rows = defaultdict(list)
    min_share = 0.0 if all(st.get("compv", 0) >= 3 for st in states.values() if st.get("comp")) else FLEET_MIN_SHARE
    recent = sorted((mo for mo, st in states.items() if st.get("comp")), reverse=True)[:2]
    seen_recent = defaultdict(set)      # (海域, マス) -> 最近 2 か月に出た編成 (割合に関係なく)
    for mo in recent:
        for m, nodes in states[mo]["comp"].items():
            for node, c in nodes.items():
                seen_recent[(m, node)].update((tuple(r[0]), tuple(r[1]), r[3]) for r in c["f"])
    for mo in sorted(states):
        for m, nodes in (states[mo].get("comp") or {}).items():
            for node, c in nodes.items():
                if (m, node) not in pubs:
                    continue
                for row in c["f"]:
                    if len(row) < 9:
                        continue
                    sg = row[9] if len(row) >= 10 else month_start(mo) - 9 * 3600
                    rows[(m, node)].append((sg, (tuple(row[0]), tuple(row[1]), row[3]), row[4], row[6], row[7], row[8]))
    out = {}
    for (m, node), lst in rows.items():
        cur = {(tuple(f["s"]), tuple(f["s2"]), f["nm"]): i
               for i, f in enumerate(((maps.get(m) or {}).get(node) or {}).get("fleets", []))}
        aggs = {}

        def agg(start):
            if start not in aggs:
                a, n = {}, 0
                for sg, key, k, bS, bO, dr in lst:
                    if start is not None and sg < start:
                        continue
                    v = a.setdefault(key, [0, 0, 0, {}])
                    v[0] += k
                    v[1] += bS
                    v[2] += bO
                    for sid, (x, y) in dr.items():
                        w = v[3].setdefault(sid, [0, 0])
                        w[0] += x
                        w[1] += y
                    n += k
                aggs[start] = (a, n)
            return aggs[start]
        fl, fidx, ships = [], {}, {}
        for sid, (start, lim) in pubs[(m, node)].items():
            a, n = agg(start)
            if not n:
                continue
            got = []
            other = [0, 0]
            tot = [0, 0]
            for key, (k, bS, bO, dr) in a.items():
                x = dr.get(str(sid))
                if not x or not (x[0] + x[1]):
                    continue
                tot[0] += x[0]
                tot[1] += x[1]
                if k / n < min_share:           # 誤記録の編成 (古い形式の月が混じっている間だけ)
                    other[0] += x[0]
                    other[1] += x[1]
                    continue
                got.append((key, x, bS, bO, k))
            got.sort(key=lambda t: -(t[1][0] + t[1][1]))
            d = []
            for key, x, bS, bO, k in got:       # 誤記録以外は、すべての編成を出す
                if key not in fidx:
                    fidx[key] = len(fl)
                    fl.append({"s": list(key[0]), "s2": list(key[1]), "nm": key[2], "c": cur.get(key, -1),
                               "recent": int(key in seen_recent[(m, node)])})
                    used.update(key[0])
                    used.update(key[1])
                d.append([fidx[key], x[0], x[1], bS, bO, round(k / n * 100, 1)])
            ships[name_of[str(sid)]] = {"from": fmt_dt(start)[:16] if start else "", "lim": int(lim), "n": n,
                                        "tot": tot, "d": d, "other": other}
        if ships:
            out.setdefault(m, {})[node] = {"fl": fl, "ships": ships}
    return out


# ---------------------------------------------------------------- 建造集計
def aggregate_builds(path):
    """戻り値: {month: {month, records, recipes: {"燃/弾/鋼/ボ/資材": {n, large, ships: {艦ID: [数, {秘書艦ID: 数}]}}}}}"""
    out = {}
    total = 0
    for d in iter_archive_docs(path):
        if "items" not in d or "_id" not in d:
            continue
        try:
            items = [int(x) for x in d["items"]][:5]
            sid = int(d.get("shipId") or 0)
            sec = int(d.get("secretary") or 0)
            ts = oid_ts(d)
        except (TypeError, ValueError):
            continue
        if len(items) < 5 or sid <= 0 or ts is None:
            continue
        total += 1
        st = out.setdefault(month_of(ts), {"month": month_of(ts), "records": 0, "recipes": {}})
        st["records"] += 1
        r = st["recipes"].setdefault("/".join(map(str, items)), {"n": 0, "large": 0, "ships": {}})
        r["n"] += 1
        if d.get("largeFlag"):
            r["large"] = 1
        s = r["ships"].setdefault(str(sid), [0, {}])
        s[0] += 1
        s[1][str(sec)] = s[1].get(str(sec), 0) + 1
    log(f"  建造: {total:,} 件を集計")
    return out


# ---------------------------------------------------------------- 状態 (月ごと)
def state_path(state_dir, kind, month):
    return os.path.join(state_dir, f"{kind}_{month}.json.gz")


def load_state(state_dir, kind):
    res = {}
    if not os.path.isdir(state_dir):
        return res
    for fn in sorted(os.listdir(state_dir)):
        if fn.startswith(kind + "_") and fn.endswith(".json.gz"):
            try:
                with gzip.open(os.path.join(state_dir, fn), "rt", encoding="utf-8") as f:
                    st = json.load(f)
                if kind == "drop" and st.get("v") != STATE_VERSION:
                    log(f"  {fn}: 旧形式のため作り直します")
                    continue
                res[st["month"]] = st
            except (OSError, ValueError, KeyError) as e:
                warn(f"状態ファイルを読めません: {fn}: {e}")
    return res


def merge_state(state_dir, kind, old, new, force=False):
    """ダンプは当月分の全件なので、月ごとに丸ごと置き換える。
    月初リセット直後など件数が減っている場合は、保存済みの方を残す。
    force=True (過去月アーカイブ由来) は常に置き換える。"""
    os.makedirs(state_dir, exist_ok=True)
    for mo, st in new.items():
        prev = old.get(mo)
        if not force and prev and (prev.get("final") or prev.get("records", 0) > st["records"]):
            log(f"  {kind} {mo}: 保存済み {prev['records']:,} 件 > 今回 {st['records']:,} 件 のため据え置き")
            continue
        old[mo] = st
        with gzip.open(state_path(state_dir, kind, mo), "wt", encoding="utf-8", compresslevel=6) as f:
            json.dump(st, f, ensure_ascii=False, separators=(",", ":"))
        log(f"  {kind} {mo}: {st['records']:,} 件を保存")
    return old


# ---------------------------------------------------------------- 設定
def load_config():
    cfg = load_json(os.path.join(ROOT, "admin_config.json"), {}) or {}
    cfg.setdefault("updates", [])
    cfg.setdefault("limited_manual", [])
    cfg.setdefault("limited_exclude", [])
    cfg.setdefault("limited_keep", [])     # 1 件報告でも掲載する (管理画面の「復元」)
    cfg.setdefault("auto_resident_exclude", [])   # データで常設と判定されても、常設から外す
    cfg.setdefault("resident_force", [])          # データの判定に関係なく、常設にする
    cfg.setdefault("kanlog_rates", True)          # ドロップ率に艦ろぐの件数を足す
    cfg.setdefault("kanlog_limited", True)        # 艦ろぐの「期間限定」の印を、限定の判定に使う
    cfg.setdefault("kanlog_exclude", [])          # 艦ろぐの数・印を使わないもの (海域・マス・艦)
    cfg.setdefault("kanlog_auto_update", True)    # 艦ろぐを取ったら再集計する (kanlog.yml が見る)
    # 常設の率を出す期間: table = 今のドロップ表になってから (艦ろぐの「集計開始」の日から) / all = 判定期間すべて
    if cfg.get("rate_period") not in ("table", "all"):
        cfg["rate_period"] = "table"
    try:
        cfg["history_months"] = max(3, min(48, int(cfg.get("history_months") or HISTORY_MONTHS)))
    except (TypeError, ValueError):
        cfg["history_months"] = HISTORY_MONTHS
    if cfg.get("rate_mode") not in RATE_MODES:
        cfg["rate_mode"] = "node_s"
    return cfg


def effective_cutoff(cfg, now):
    """現在時刻以前で最も新しいアップデート日時。未来の日時はその時刻になるまで無視。"""
    best = None
    for u in cfg["updates"]:
        try:
            t = parse_dt(u.get("at"))
        except ValueError as e:
            warn(str(e))
            continue
        if t <= now and (best is None or t > best):
            best = t
    return best


# ---------------------------------------------------------------- 出力の計算
def history_start(now, months):
    """判定に使う期間の最初の月 (今月を含めて months か月)。"""
    mo = month_of(now)
    for _ in range(months - 1):
        y, m = map(int, mo.split("-"))
        mo = f"{y - (m == 1)}-{(m - 2) % 12 + 1:02d}"
    return mo


def load_limited_page():
    """期間限定ドロップのページ (data/limited_page.json) から、限定の艦を取り出す。
    戻り値: (継続中 {(海域, マス, 艦)}, 継続中・海域単位 {(海域, 艦)}, 終了済み {(海域, マス|None, 艦): 終了日})
    「○○では平時にもドロップする」と書かれたマスは WIKI_NORMAL に入れる (艦ろぐの限定の印より優先する)"""
    page = load_json(os.path.join(ROOT, "data", "limited_page.json"), {}) or {}
    events = page.get("events", [])
    on_node, on_map, ended = set(), set(), {}
    for m, names in page.get("ongoing", {}).items():
        for n in names:
            on_map.add((m, norm_name(n)))
    for mp, nd, n, ei, was_ended in page.get("entries", []):
        nn = norm_name(n)
        if not was_ended:
            (on_map.add((mp, nn)) if nd is None else on_node.add((mp, nd, nn)))
        else:
            end = (events[ei].get("end") if ei < len(events) else None) or ""
            k = (mp, nd, nn)
            ended[k] = max(ended.get(k, ""), end)
    WIKI_NORMAL.clear()
    WIKI_NORMAL.update((mp, nd, norm_name(n)) for mp, nd, n in page.get("normal", []))
    return on_node, on_map, ended


WIKI_NORMAL = set()


JUDGE_LABEL = {
    "continuous": "全期間で出ている",
    "added": "途中から出始め、定着",
    "new": "最近出始めた",
    "stopped": "出なくなった",
    "intermittent": "途切れた期間あり・今は出ている",
    "misreport": "誤報告の疑い",
    "none": "期間内に出ていない",
    "fewnode": "記録が少ないマス",
}


def classify_series(c, n, now, w0):
    """週ごとのドロップ数 c と戦闘数 n から出方を判定する (1 つの勝利ランク分)。"""
    nweeks = len(c)
    act = [w for w in range(nweeks) if c[w]]
    if not act:
        return None
    first, last = act[0], act[-1]
    C = sum(c)
    span_n = sum(n[first:last + 1]) or 1
    r = sum(c[first:last + 1]) / span_n
    lead = r * sum(n[:first])
    # 出なくなったかどうかは「最後に出たころの率」で見る。率は年々下がる艦が多く (表に艦が増えるため)、
    # 3 年の平均で見ると、出るはずの回数を多く見積もって早く「出なくなった」としてしまう。
    # 最後に出た週から、RECENT_DROPS 件たまるまでさかのぼった期間の率と、全体の率の小さい方を使う
    w, got = last, 0
    while w > first and got < RECENT_DROPS:
        got += c[w]
        w -= 1
    rt = min(r, sum(c[w:last + 1]) / (sum(n[w:last + 1]) or 1))
    trail = rt * sum(n[last + 1:])
    # seg: 今続いている出方が始まった週 (途切れた期間の後、または出始め)。0 なら期間のはじめから
    seg = first if lead >= GAP_EXPECT else 0
    gap, run = 0.0, 0.0
    segs, s0, prev = [], first, first     # 出ていた期間 [(始めの週, 終わりの週)]
    for w in range(first, last + 1):
        if c[w]:
            if run >= GAP_EXPECT:
                seg = w
                segs.append((s0, prev))
                s0 = w
            gap, run = max(gap, run), 0.0
            prev = w
        else:
            run += r * n[w]
    segs.append((s0, last))
    gap = max(gap, run)
    if C <= 2 and sum(n[first:]) >= SINGLE_MIN_BATTLES:
        cls = "misreport"      # 出始めてから今までに戦闘が十分あるのに 2 件以下
    elif trail >= GAP_EXPECT:
        cls = "stopped"
    elif gap >= GAP_EXPECT:
        cls = "intermittent"
    elif lead >= GAP_EXPECT:
        cls = "added" if now - (w0 + first * WEEK) >= NEW_DAYS * DAY else "new"
    else:
        cls = "continuous"
    return {"cls": cls, "C": C, "seg": (w0 + seg * WEEK) if seg else None,
            "segs": [(b - a + 1) for a, b in segs], "lw": last, "fw": first, "r": r, "rt": rt}


# 勝利ランクごとの判定をまとめるときの優先順 (どれかのランクで今も出ていれば出ている)
CLS_ORDER = ["continuous", "added", "intermittent", "new", "stopped", "misreport"]


def judge_pairs(states, months, now):
    """データだけで、各マス・各艦の出方を判定する。

    期間を週ごとに区切り、その艦のふだんの率から「その週に何回出るはずか」を求める。
    出るはずの回数の合計が GAP_EXPECT 回以上の区間で 1 回も出ていなければ、その区間は「出ていない」とみなす。
    S 勝利と A/B 勝利ではドロップ表が違う (ボスの A/B 勝利でしか出ない艦がある) ので、別々に判定してまとめる。

    戻り値: {(海域, マス, 艦ID): {"cls", "rank", "C", "N", "first", "last", "seg", "rep"}}
    """
    if not months:
        return {}
    w0 = month_start(months[0]) - 9 * 3600          # 日本時間の月初
    nweeks = (now - w0) // WEEK + 1
    den = defaultdict(lambda: ([0] * nweeks, [0] * nweeks))
    for mo in months:
        for m, nodes in states[mo]["dden"].items():
            for node, bks in nodes.items():
                if node.startswith("#"):
                    continue
                arr = den[(m, node)]
                for bk, ab in bks.items():
                    w = (int(bk) - w0) // WEEK
                    if 0 <= w < nweeks:
                        arr[0][w] += ab[0]
                        arr[1][w] += ab[1]
    raw = {}
    for mo in months:
        for m, nodes in states[mo]["dsid"].items():
            for node, sids in nodes.items():
                if node.startswith("#"):
                    continue
                for sid, bks in sids.items():
                    k = (m, node, int(sid))
                    rec = raw.get(k)
                    if rec is None:
                        rec = raw[k] = {"c": ([0] * nweeks, [0] * nweeks), "b0": None, "b1": None,
                                        "fp": set(), "ok": defaultdict(int), "hr": 0}
                    for bk, ab in bks.items():
                        w = (int(bk) - w0) // WEEK
                        if 0 <= w < nweeks and ab[0] + ab[1]:
                            rec["c"][0][w] += ab[0]
                            rec["c"][1][w] += ab[1]
                            bk = int(bk)
                            rec["b0"] = bk if rec["b0"] is None else min(rec["b0"], bk)
                            rec["b1"] = bk if rec["b1"] is None else max(rec["b1"], bk)
        for m, nodes in states[mo].get("rep", {}).items():
            for node, sids in nodes.items():
                for sid, (fps, oks, hr) in sids.items():
                    rec = raw.get((m, node, int(sid)))
                    if rec is None:
                        continue
                    if len(rec["fp"]) < REP_KEEP:
                        rec["fp"].update(fps[:REP_KEEP - len(rec["fp"])])
                    for ok, v in oks.items():
                        rec["ok"][ok] += v
                    rec["hr"] = max(rec["hr"], hr)
    out = {}
    for (m, node, sid), rec in raw.items():
        if rec["b0"] is None:
            continue
        nS, nO = den[(m, node)]
        res = {}
        for ri, (c, n) in enumerate(zip(rec["c"], (nS, nO))):
            x = classify_series(c, n, now, w0)
            if x:
                res["S" if ri == 0 else "AB"] = x
        # ランクごとの判定をまとめる。
        # 片方のランク (多くは S) で「出なくなった」とはっきり分かるとき、もう片方 (多くは戦闘の少ない A/B) が
        # 「出ている」と言えるのは、そちらで止まった後にも出ている場合だけ。A/B の戦闘が少ないマスでは
        # A/B 側は何か月出なくても「出なくなった」と言えないため、それだけで常設に残してしまわないようにする
        # そこで、どちらかのランクで「出なくなった」ときは、艦として最後に出た週より後に
        # 「S と A/B を合わせて何回出るはずだったか」を数え、GAP_EXPECT 回以上なら艦として出なくなったとみなす
        if any(x["cls"] == "stopped" for x in res.values()):
            # (ただし、そのランクがもっと前に単独で止まっていたなら — 例えば S では前から出なくなり、A/B でだけ
            #  出続けている艦 — その後のそのランクの戦闘は数えない。艦が両方の表から一緒に外れた場合だけ足す)
            L = max(x["lw"] for x in res.values())
            exp = 0.0
            for k, x in res.items():
                n = (nS, nO)[0 if k == "S" else 1]
                if x["cls"] == "stopped" and x["rt"] * sum(n[x["lw"] + 1:L + 1]) >= GAP_EXPECT:
                    continue
                exp += x["rt"] * sum(n[L + 1:])
            if exp >= GAP_EXPECT:
                res = {k: x for k, x in res.items() if x["cls"] in ("stopped", "misreport")}
        best = min(res.items(), key=lambda kv: CLS_ORDER.index(kv[1]["cls"]))
        C = sum(sum(c) for c in rec["c"])
        # 誤報告: ランク別では戦闘数が足りなくても、S と A/B を合わせて十分な戦闘があるのに 2 件以下
        fw = min(x["fw"] for x in res.values())
        if C <= 2 and best[1]["cls"] != "misreport" and sum(nS[fw:]) + sum(nO[fw:]) >= SINGLE_MIN_BATTLES:
            best = (best[0], dict(best[1], cls="misreport"))
        out[(m, node, sid)] = {
            "cls": best[1]["cls"], "rank": best[0], "C": C, "N": sum(nS) + sum(nO),
            "first": rec["b0"], "last": rec["b1"], "seg": best[1]["seg"], "segs": best[1]["segs"],
            "rep": {"fp": len(rec["fp"]), "ok": dict(rec["ok"]), "hr": rec["hr"]},
        }
    return out


def suspicious(j, node_orig):
    """少ない報告が 1 人・1 時間・1 種類のツールに偏っていないか。偏っていれば理由を返す。"""
    rp = j.get("rep") or {}
    C = j.get("C", 0)
    if C < 2 or not rp:
        return ""
    fp = rp.get("fp", 0)
    if not fp:
        return ""          # 報告者の情報が無い (古い形式のデータ)
    if (C >= 2 and fp <= 1) or (C >= 20 and fp <= 3):      # 2 件以上あって全部同じ 1 人の報告
        return f"報告者が {fp} 人だけ ({C} 件)"
    # 1 時間への集中: 報告者も少ないときだけ (新しい海域の公開直後などは、みんなが同じ時間に出撃するため)
    if C >= 5 and rp.get("hr", 0) >= C * 0.5 and fp <= max(2, C // 3):
        return f"{rp['hr']} 件が同じ 1 時間に集中 (報告者 {fp} 人)"
    # ツールの偏り: そのマスでのツールの割合から見て、偶然では 0.1% 未満でしか起きない偏りのときだけ
    ok = rp.get("ok") or {}
    tot = sum(node_orig.values()) or 1
    # (A/B 勝利のドロップは報告するツールが偏る (ほぼ poi だけ) ので、S 勝利のときだけ調べる)
    if len(ok) == 1 and j.get("rank") == "S":
        tool = next(iter(ok))
        share = node_orig.get(tool, 0) / tot
        if share ** C < 0.001:
            return f"{C} 件すべて {tool} からの報告 (ふだんの割合 {share * 100:.0f}%)"
    return ""


def rarity_level(backs):
    """api_backs をレア度の 3 段階にする: 1〜3 → 1 (コモン)、4〜5 → 2 (レア)、6〜8 → 3 (スーパーレア)。"""
    b = int(backs or 0)
    return 1 if 1 <= b <= 3 else 2 if b in (4, 5) else 3 if b >= 6 else 0


def rarity_of_names(ships, maps):
    """公開ページに出る艦名 -> レア度。同じ名前の艦が複数あるときは、改造前 (ID が小さい方) を使う。"""
    by_name = {}
    for k in sorted(ships, key=int):
        v = ships[k]
        by_name.setdefault(v["name"], rarity_level(v.get("backs")))
    names = {r[0] for nodes in maps.values() for v in nodes.values() for r in v["ships"]}
    return {n: by_name[n] for n in sorted(names) if by_name.get(n)}


def reason_text(pub, why, cls, j, nt, sus, since_drops, since_battles, cutoff, node_battles, kl_lab=""):
    """公開ページでの扱いの理由を、管理画面に出す文章にする (公開していないものは必ず理由を書く)。"""
    C, N = j.get("C", 0), j.get("N", 0)
    cut = fmt_dt(cutoff)[:16] if cutoff is not None else "なし"
    change = nt.get("change", "")
    last = fmt_dt(j["last"])[:10] if j else ""
    if pub == "常設":
        return {
            "manual": "手動で「常設にする」にしている",
            "continuous": "判定期間のはじめから今まで出続けている",
            "added": f"途中から出始め、60 日以上出続けている（{change}）" if change else "途中から出始め、60 日以上出続けている",
            "new": f"出始めて 60 日未満だが、最新のアップデート（{cut}）後にも出ている（{change}）",
            "intermittent": f"途中で出ない期間があったが、今は出ている（{change}）",
            "was_limited": "限定ページでは終了済みだが、その後も出続けている",
        }.get(why, "今も出ている")
    if pub == "限定":
        if why == "kanlog":
            return f"艦ろぐで「期間限定 {kl_lab}」になっている。最新のアップデート（{cut}）以降に {since_drops} 件出ている"
        if why == "manual_lim":
            return f"手動で「限定にする」にしている。最新のアップデート（{cut}）以降に {since_drops} 件"
        return f"限定ページで継続中。最新のアップデート（{cut}）以降に {since_drops} 件出ている"
    if pub == "1隻報告":
        return (f"最新のアップデート（{cut}）以降の報告が 1 件だけで、その間にこのマスでその艦が出るランクの勝利が "
                f"{since_battles:,} 回ある（{SINGLE_MIN_BATTLES:,} 回以上で 1 件だけのものは載せない）")
    if pub == "除外":
        return "除外リストに入れている"
    # ---- 公開していないもの
    if why == "page":
        return f"限定ページで継続中だが、最新のアップデート（{cut}）以降は 1 回も出ていない"
    if why == "kanlog":
        return f"艦ろぐで「期間限定 {kl_lab}」になっているが、最新のアップデート（{cut}）以降は 1 回も出ていない"
    if why == "kanlog_only":
        return "艦ろぐでだけ出ていて、poi にはまだ記録が無い（誤報告と見分けられないため、poi で確かめるまで載せない）"
    if why == "manual_off":
        return "手動で「常設から外す」にしている"
    few = (f"このマスの戦闘が判定期間に {node_battles:,} 回しかない（{MIN_NODE_BATTLES} 回未満）。"
           "戦闘の無いマスに紛れ込んだ記録の可能性が高い")
    if why == "suspect":
        return f"報告が偏っている: {sus}（誤報告・いたずらの疑い）" + (f"。また、{few}" if cls == "fewnode" else "")
    if why == "fewnode" or cls == "fewnode":
        return few
    if why == "hold":
        return "この海域で今まで一度も出たことがない艦が出始めた。「常設にする」か「限定にする」を押すまで載せない"
    if why == "unconfirmed":
        if C <= 2 and cls == "new":
            return f"出始めたばかりで {C} 件しかなく、誤報告と見分けられない（3 件以上になったら判定する）"
        return (f"出始めて（または再開して）60 日未満で、最新のアップデート（{cut}）以降に出ていない。"
                "終わったばかりの限定の可能性があるため、アップデート後に出るのを確かめるまで載せない")
    if cls == "stopped" or why == "stopped":
        return f"最近は出ていない（{change or f'最終ドロップ {last}'}）。常設から外れたか、限定が終わったとみなした"
    if cls == "misreport" or why == "misreport":
        return (f"判定期間にこのマスで戦闘 {N:,} 回あるのに {C} 件しか出ていない"
                f"（出始めてから {SINGLE_MIN_BATTLES:,} 回以上戦闘があって 2 件以下は誤報告の疑い）")
    if cls == "none" or why == "none":
        return "Wiki の出撃ドロップには載っているが、判定期間に 1 回も出ていない"
    return "理由不明（管理者に知らせてください）"


def change_notes(judged, cfg, now, on_node, on_map):
    """出始め・出なくなった日を、メンテナンスの日に合わせて文章にする。限定の可能性も付ける。

    メンテナンスの日 = 管理画面に登録したアップデート日時の日 + 同じ日に 2 海域以上・3 組以上が
    いっせいに出始めた (または出なくなった) 日。率の低い艦はアプデから数日後に初めて出ることがあるので、
    出始めはその日以前で一番近いメンテ日 (14 日以内) に、出なくなったのは最終ドロップ以後で一番近いメンテ日にあてる。
    """
    day = lambda ts: (ts + 9 * 3600) // DAY  # noqa: E731  日本時間の日番号
    ev = defaultdict(set)    # 日 -> 海域
    evn = defaultdict(int)
    for (m, node, sid), j in judged.items():
        if j["cls"] in ("new", "added"):
            ev[day(j["first"])].add(m)
            evn[day(j["first"])] += 1
        elif j["cls"] == "stopped":
            ev[day(j["last"]) + 1].add(m)
            evn[day(j["last"]) + 1] += 1
    maint = {d for d in ev if len(ev[d]) >= 2 and evn[d] >= 3}
    for u in cfg.get("updates", []):
        try:
            maint.add(day(parse_dt(u.get("at") if isinstance(u, dict) else u)))
        except (ValueError, TypeError, AttributeError):
            pass
    ms = sorted(maint)
    fmt = lambda d: fmt_dt(d * DAY - 9 * 3600)[:10]  # noqa: E731

    def before(d):
        c = [x for x in ms if d - 14 <= x <= d]
        return c[-1] if c else None

    def after(d):
        c = [x for x in ms if d < x <= d + 14]
        return c[0] if c else None

    starts = defaultdict(int)   # (海域, メンテ日) -> 出始めた組の数
    res = {}
    for k, j in judged.items():
        m = k[0]
        if j["cls"] in ("new", "added"):
            d = before(day(j["first"]))
            res[k] = {"change": f"{fmt(d)} のメンテから出始め" if d else f"{fmt(day(j['first']))} ごろから出始め",
                      "_d": d if j["cls"] == "new" else None}
            if d:
                starts[(m, d)] += 1
        elif j["cls"] == "stopped":
            d = after(day(j["last"]))
            res[k] = {"change": f"{fmt(d)} のメンテから出ていない" if d else f"{fmt(day(j['last']))} 以降出ていない"}
        elif j["cls"] == "intermittent":
            res[k] = {"change": f"{fmt_dt(j['seg'])[:10]} ごろ再開（途切れた期間あり）" if j.get("seg") else "途切れた期間あり"}
            # 以前の出ていた期間が短く (20 週以内)、今の期間も始まって 120 日以内なら、季節ごとの限定の可能性
            past = (j.get("segs") or [])[:-1]
            if past and min(past) <= 20 and j.get("seg") and now - j["seg"] <= 120 * DAY:
                res[k]["lim"] = f"以前にも {min(past)} 週ほど出て止まったことがある（季節ごとの限定の可能性）"
    for k, x in res.items():
        d = x.pop("_d", None)
        if d and starts[(k[0], d)] >= 3 and not x.get("lim"):
            x["lim"] = f"同じメンテで同じ海域の {starts[(k[0], d)]} 組がいっせいに出始めた（限定の可能性）"
    return res


def jst_date(ts):
    return time.strftime("%Y-%m-%d", time.gmtime(ts + 9 * 3600))


def build_drop_data(states, cfg, ships, now, wiki=None, kanlog=None):
    """公開ページ用の Drop_Data.json と、管理画面用の判定一覧 (data/judge.json) を作る。

    限定 = 期間限定ドロップのページで継続中になっている艦 (アップデート日時以降に出ているもの)。
    常設 = それ以外で、今も出続けている艦 (途中から出始めた艦・新艦・ドロップ表が変わった艦も含む)。
           率は、今の出方が始まってから (途切れた期間の後) の分で出す。
    載せない = 出なくなった艦 (常設から外れた・限定が終わった)、誤報告の疑い。
    データだけで常設を限定にすることはしない。

    kanlog (艦ろぐ、scripts/parse_kanlog.py の出力) があれば:
      - 艦ろぐで「期間限定」の印が付いている艦も限定にする (設定 kanlog_limited)
      - 艦ろぐのドロップ数・戦闘数を poi の数に足して率を出す (設定 kanlog_rates)
      - poi にまだ記録が無く艦ろぐだけで出ている艦は、限定の印があれば限定として載せ、無ければ載せない
    """
    name_of = {int(k): v["name"] for k, v in ships.items()}
    ti_of = {int(k): v["ti"] for k, v in ships.items()}
    id_by_norm = {}
    for k, v in sorted(ships.items(), key=lambda kv: int(kv[0])):
        id_by_norm.setdefault(norm_name(v["name"]), int(k))

    cutoff = effective_cutoff(cfg, now)
    start = cutoff if cutoff is not None else 0
    norm3 = lambda e: (e.get("map"), e.get("node"), norm_name(e.get("ship", "")))  # noqa: E731
    exclude = {norm3(e) for e in cfg["limited_exclude"]}
    keep = {norm3(e) for e in cfg["limited_keep"]}
    res_off = {norm3(e) for e in cfg["auto_resident_exclude"]}
    res_force = {norm3(e) for e in cfg["resident_force"]}
    on_node, on_map, ended = load_limited_page()
    wiki_set = {(m, node, norm_name(n)) for m, nodes in (wiki or {}).items()
                for node, cols in nodes.items() for col in cols for n in col}

    months = sorted(states)
    hist = [mo for mo in months if mo >= history_start(now, cfg["history_months"])]
    judged = judge_pairs(states, hist, now)
    mode = cfg.get("rate_mode", "node_s")

    # 手動で限定にしたもの (追加日時が基準日時より前のものは外れる)
    manual_lim = set()
    for e in cfg["limited_manual"]:
        try:
            added = parse_dt(e.get("added")) if e.get("added") else now
        except ValueError:
            added = now
        if added >= (cutoff if cutoff is not None else 0):
            manual_lim.add(norm3(e))
    # マスごとのツールの内訳 (報告の偏りを調べるため)
    node_orig = defaultdict(lambda: defaultdict(int))
    for mo in hist:
        for m, nodes in states[mo].get("orig", {}).items():
            for node, oks in nodes.items():
                for ok, v in oks.items():
                    node_orig[(m, node)][ok] += v
    # その海域で、その艦が最初に出た時刻 (どのマスでも)
    map_first = {}
    for (m, node, sid), j in judged.items():
        k = (m, sid)
        map_first[k] = min(map_first.get(k, j["first"]), j["first"])
    hist_from = month_start(hist[0]) - 9 * 3600 if hist else now
    notes = change_notes(judged, cfg, now, on_node, on_map)
    single = []

    # ---- 艦ろぐ
    KL = (kanlog or {}).get("maps", {})
    kl_rates = bool(KL) and cfg.get("kanlog_rates", True)
    kl_limited = bool(KL) and cfg.get("kanlog_limited", True)
    kl_ex = {norm3(e) for e in cfg.get("kanlog_exclude", [])}
    kl_ex_maps = {e.get("map") for e in cfg.get("kanlog_exclude", []) if e.get("map") and not e.get("node")}

    def kl_node(m, node):
        if m in kl_ex_maps:
            return None
        return (KL.get(m) or {}).get("nodes", {}).get(node)

    def kl_counts(m, node, sid, after=None, strict=False):
        """艦ろぐの (S, A/B, S戦闘, A/B戦闘)。after (時刻) があれば、その日以降 (strict なら翌日以降) の分だけ。"""
        nd = kl_node(m, node)
        if not nd:
            return 0, 0, 0, 0
        sid = str(sid)
        if after is None:
            c = nd["ships"].get(sid, [0, 0])
            return c[0], c[1], nd["tot"][0], nd["tot"][1]
        d0 = jst_date(after)
        st = KL[m].get("start") or ""
        if st and (st > d0 if strict else st >= d0):
            c = nd["ships"].get(sid, [0, 0])           # 艦ろぐの集計がその日より後から始まっている: 全部
            return c[0], c[1], nd["tot"][0], nd["tot"][1]
        dates = KL[m].get("dates") or []
        ok = {str(i) for i, d in enumerate(dates) if (d > d0 if strict else d >= d0)}
        a = b = x = y = 0
        for di, v in nd["days"]["ships"].get(sid, {}).items():
            if di in ok:
                a += v[0]
                b += v[1]
        for di, v in nd["days"]["tot"].items():
            if di in ok:
                x += v[0]
                y += v[1]
        return a, b, x, y

    _kl_md = {}

    def lim_rate(m, node, sid, j):
        """今の出方が始まってから (途切れた後なら再開してから) のドロップ率 (1 戦あたり)。"""
        a, b, c1, c2 = seg_sum(m, node, sid, j.get("seg") or j["first"])
        return (c1 + c2) / (a + b) if a + b else 0.0

    def kl_start_ts(m):
        """艦ろぐがその海域を集計し始めた日 (= 今のドロップ表になった日) の 0 時 (日本時間)。"""
        st = (KL.get(m) or {}).get("start")
        if not st or m in kl_ex_maps:
            return None
        try:
            return calendar.timegm(time.strptime(st[:10], "%Y-%m-%d")) - 9 * 3600
        except ValueError:
            return None

    def kl_map_den(m, after=None, strict=False):
        key = (m, after, strict)
        if key not in _kl_md:
            t = 0
            for node in (KL.get(m) or {}).get("nodes", {}):
                _, _, x, y = kl_counts(m, node, 0, after, strict)
                t += x + y
            _kl_md[key] = t
        return _kl_md[key]

    def rate(ds, do, ns, no, m=None, mden=None):
        """率 [%], ドロップ数, 分母, 基準。
        node_s: そのマスの S勝利のうち (S で出ていなければ A/B も含める) / node_all: S/A/B 勝利のうち /
        map_all: その海域の全マスの S/A/B 勝利のうち、このマスで出た割合"""
        if mode == "map_all":
            d = ds + do
            return (round(d / mden * 100, 2 if d / mden >= 0.0001 else 3), d, mden, "MAP") if d and mden else (None, 0, mden, "")
        if mode == "node_s" and ds and ns:
            return round(ds / ns * 100, 2), ds, ns, "S"
        if (ds + do) and (ns + no):
            return round((ds + do) / (ns + no) * 100, 2), ds + do, ns + no, "SAB"
        return None, 0, ns if mode == "node_s" else ns + no, ""

    # 常設の率: 判定期間の合計 / 限定の率: アップデート日時以降
    tot = defaultdict(lambda: [0, 0, defaultdict(int), defaultdict(int), 0])   # (m,node) -> [nS, nO, dS, dO, bossの記録数]
    for mo in months:
        for m, nodes in states[mo]["tot"].items():
            for node, t in nodes.items():
                x = tot[(m, node)]
                if mo not in hist:
                    continue
                x[4] += t.get("bn", 0)
                x[0] += t["S"][0]
                x[1] += t["O"][0]
                for sid, n in t["S"][1].items():
                    x[2][int(sid)] += n
                for sid, n in t["O"][1].items():
                    x[3][int(sid)] += n
    since_den = defaultdict(lambda: [0, 0])
    since_sid = defaultdict(lambda: [0, 0])
    for mo in months:
        if month_start(next_month(mo)) <= start:
            continue
        for m, nodes in states[mo]["dden"].items():
            for node, bks in nodes.items():
                for bk, (a, b) in bks.items():
                    if int(bk) >= start:
                        x = since_den[(m, node)]
                        x[0] += a
                        x[1] += b
        for m, nodes in states[mo]["dsid"].items():
            for node, sids in nodes.items():
                for sid, bks in sids.items():
                    for bk, (a, b) in bks.items():
                        if int(bk) >= start:
                            x = since_sid[(m, node, int(sid))]
                            x[0] += a
                            x[1] += b
    map_den_all = defaultdict(int)
    map_den_since = defaultdict(int)
    for (m, node), x in tot.items():
        map_den_all[m] += x[0] + x[1]
    for (m, node), x in since_den.items():
        map_den_since[m] += x[0] + x[1]

    # 今の出方が始まってから (seg 以降) の合計。途中から出始めた艦の率を薄めないため
    hist_months = [mo for mo in months if mo in hist]

    def seg_sum(m, node, sid, seg):
        a = b = c1 = c2 = 0
        for mo in hist_months:
            if month_start(next_month(mo)) <= seg - DAY:
                continue
            for bk, (x, y) in states[mo]["dden"].get(m, {}).get(node, {}).items():
                if int(bk) >= seg:
                    a += x
                    b += y
            for bk, (x, y) in states[mo]["dsid"].get(m, {}).get(node, {}).get(str(sid), {}).items():
                if int(bk) >= seg:
                    c1 += x
                    c2 += y
        return a, b, c1, c2

    _segmap = {}

    def seg_map(m, seg):
        if (m, seg) not in _segmap:
            t = 0
            for mo in hist_months:
                for node, bks in states[mo]["dden"].get(m, {}).items():
                    t += sum(x + y for bk, (x, y) in bks.items() if int(bk) >= seg)
            _segmap[(m, seg)] = t
        return _segmap[(m, seg)]

    maps, judge_rows = {}, []
    places = set(tot) | {(e["map"], e["node"]) for e in cfg["limited_manual"] if e.get("map") and e.get("node")}
    if kl_rates or kl_limited:
        places |= {(m, node) for m, v in KL.items() for node in v.get("nodes", {}) if m not in kl_ex_maps}
    for m, node in sorted(places, key=lambda p: (map_key(p[0]), p[1])):
        if node.startswith("#"):
            continue
        nS, nO, dS, dO, bn = tot.get((m, node), [0, 0, {}, {}, 0])
        # ボスマス: 記録の半分以上に isBoss が付いているマス (一部のツールが誤って付けることがあるため多数決)
        boss = 1 if nS + nO and bn >= (nS + nO) * 0.5 else 0
        rows, seen = [], set()
        sids = {sid for (mm, nd, sid) in judged if mm == m and nd == node}
        sids |= {sid for (mm, nd, sid) in since_sid if mm == m and nd == node}
        kln = kl_node(m, node) if (kl_rates or kl_limited) else None
        kln_raw = (KL.get(m) or {}).get("nodes", {}).get(node)      # 表示用 (使わない設定でも数は見せる)
        if kln:
            sids |= {int(x) for x in kln["ships"]}
        for e in cfg["resident_force"]:
            if e.get("map") == m and e.get("node") == node and id_by_norm.get(norm_name(e.get("ship", ""))):
                sids.add(id_by_norm[norm_name(e["ship"])])
        for sid in sorted(sids):
            nm = name_of.get(sid, f"ID:{sid}")
            nn = norm_name(nm)
            k3 = (m, node, nn)
            j = judged.get((m, node, sid), {})
            cls = j.get("cls", "")
            if j and nS + nO < MIN_NODE_BATTLES:
                cls = "fewnode"     # 戦闘の無いマス (資源マスなど) に紛れ込んだ記録。率も意味をなさない
            kb = (m, "ボス", nn) if boss else None      # 限定ページの古い書き方「1-5ボス」
            page = ("ongoing" if (k3 in on_node or (m, nn) in on_map or kb in on_node)
                    else "ended" if (k3 in ended or (m, None, nn) in ended or kb in ended) else "")
            lim_wait = False
            kl_always = False

            def rank_battles(sid_, a, b):
                # 最近 (90 日) どのランクで出ているか。記録が無ければ判定期間すべてで見る
                _, _, hs, ho = seg_sum(m, node, sid_, now - 90 * DAY)
                if not hs + ho:
                    hs, ho = dS.get(sid_, 0), dO.get(sid_, 0)
                if hs and not ho:
                    return a
                if ho and not hs:
                    return b
                return a + b
            # 艦ろぐ: この艦の数と「期間限定」の印
            use_kl = bool(kln) and k3 not in kl_ex
            kl_lab = (kln["lim"].get(str(sid), "") if kln else "")
            # 艦ろぐで「期間限定」の印が付いていれば、何年出続けていても限定にする
            # (2019 年の秋刀魚祭りの朝霜のように、限定のまま何年も続いているものがある)
            kl_lim_use = kl_lab if (use_kl and k3 not in WIKI_NORMAL) else ""   # Wiki で「平時にも出る」マスは除く
            # ただし、途切れずに 1 年以上出続けている艦は常設のまま。艦ろぐは、イベント中に出る艦の一覧に
            # 入っていれば常設の艦にも印を付ける (1-1-C の曙に【年の瀬2026】など)。
            # 何年も続いている限定 (1-6-B の磯風など) は Wiki の限定ページで限定になる
            kl_always = bool(kl_lim_use) and bool(j) and j.get("cls") == "continuous" \
                and j["first"] <= now - KL_ALWAYS_DAYS * DAY
            if kl_always:
                kl_lim_use = ""
            klS, klO, klnS, klnO = kl_counts(m, node, sid) if use_kl else (0, 0, 0, 0)
            # poi では「出なくなった」でも、艦ろぐでは poi の最終ドロップより後に 2 件以上出ていれば、
            # まだ出ているとみなす (2-4-M の浦波: poi は 11/06 が最後、艦ろぐでは 12/12 まで出ていた)
            kl_after = 0
            if cls == "stopped" and use_kl and j:
                lastd = jst_date(j["last"])
                dates = KL[m].get("dates") or []
                kl_after = sum(v[0] + v[1] for di, v in kln["days"]["ships"].get(str(sid), {}).items()
                               if int(di) < len(dates) and dates[int(di)] > lastd)
                if kl_after >= KL_STOP_OVERRIDE:
                    cls = "intermittent"
            # 公開ページでの扱い
            if k3 in res_force:
                pub, why = "常設", "manual"
            elif page == "ongoing":
                pub, why = "限定", "page"
            elif kl_limited and kl_lim_use:
                pub, why = "限定", "kanlog"
            elif k3 in manual_lim:
                pub, why = "限定", "manual_lim"
            elif cls == "fewnode":
                pub, why = "", cls
            elif k3 in res_off:
                pub, why = "", "manual_off"
            elif cls in ("continuous", "added", "new", "intermittent"):
                pub, why = "常設", ("was_limited" if page == "ended" else cls)
            elif not j and use_kl and klS + klO:
                pub, why = "", "kanlog_only"    # poi にまだ記録が無く、艦ろぐだけで出ている
            else:
                pub, why = "", cls          # stopped / misreport / 記録なし: 載せない
            ds, do = since_sid.get((m, node, sid), (0, 0))
            ns_poi, no_poi = since_den.get((m, node), (0, 0))
            # アップデート日時以降の数に、艦ろぐの分 (アップデートの翌日以降) を足す
            kls = kl_counts(m, node, sid, start, strict=True) if (use_kl and cutoff is not None) else \
                ((klS, klO, klnS, klnO) if use_kl else (0, 0, 0, 0))
            if use_kl and (kl_rates or kl_limited):
                ds, do = ds + kls[0], do + kls[1]
            # 出始めて (再開して) 60 日未満の艦は、最新のアップデート後にも出ていることを確かめてから常設にする。
            # 限定がメンテナンスで終わった直後は「出なくなった」と言えるだけの戦闘数がまだ無いため
            if pub == "常設" and why != "manual" and cutoff is not None and not (ds + do):
                began = j.get("seg") or (j.get("first") if cls == "new" else None)
                if began and now - began < NEW_DAYS * DAY and began < cutoff:
                    pub, why = "", "unconfirmed"
            # 出始めたばかりで 2 件以下は、まだ誤報告と見分けられないので載せない
            if pub == "常設" and why == "new" and j.get("C", 0) <= 2:
                pub, why = "", "unconfirmed"
            # 報告が 1 人・1 時間・1 種類のツールに偏っているものは載せない (誤報告・いたずら対策)
            sus = suspicious(j, node_orig[(m, node)]) if j else ""
            if sus and why not in ("manual", "page", "manual_lim"):
                pub, why = "", "suspect"
            # その海域で初めて出た艦 (判定期間のはじめから 60 日以上たってから出始めた) は、管理画面で承認するまで載せない
            if (pub == "常設" and why not in ("manual",) and cls == "new"
                    and map_first.get((m, sid)) == j.get("first") and j["first"] - hist_from >= NEW_DAYS * DAY):
                pub, why = "", "hold"
            add_kl = kl_rates and use_kl
            # 常設の率を出す期間: 今の出方が始まってから (seg)、または今のドロップ表になってから (艦ろぐの集計開始) の新しい方
            tbl = kl_start_ts(m) if cfg.get("rate_period") == "table" else None
            if tbl and tbl > now - TABLE_MIN_DAYS * DAY:
                tbl = None      # 表が変わって日が浅い (限定の追加などで艦ろぐが数え直した直後) うちは、件数が少なすぎるので使わない
            wstart = max(j.get("seg") or 0, tbl or 0) or None
            if pub == "常設":
                seg = wstart
                if seg:
                    a, b, c1, c2 = seg_sum(m, node, sid, seg)
                    ka = kl_counts(m, node, sid, seg) if add_kl else (0, 0, 0, 0)
                    r, d, n, basis = rate(c1 + ka[0], c2 + ka[1], a + ka[2], b + ka[3], m,
                                          seg_map(m, seg) + (kl_map_den(m, seg) if add_kl else 0))
                else:
                    r, d, n, basis = rate(dS.get(sid, 0) + (klS if add_kl else 0), dO.get(sid, 0) + (klO if add_kl else 0),
                                          nS + (klnS if add_kl else 0), nO + (klnO if add_kl else 0), m,
                                          map_den_all[m] + (kl_map_den(m) if add_kl else 0))
                rows.append([nm, ti_of.get(sid, 7), 0, r, d, n, basis, why])
                seen.add(nn)
            elif pub == "":
                pass
            elif ds + do and k3 not in exclude:
                ns, no = ns_poi + (kls[2] if add_kl else 0), no_poi + (kls[3] if add_kl else 0)
                if not add_kl:      # 率には足さないが、限定の判定には艦ろぐの数を使った
                    ds, do = since_sid.get((m, node, sid), (0, 0))
                    if not ds + do:
                        ds, do = kls[0], kls[1]
                        ns, no = kls[2], kls[3]
                # 「1 件だけ」の判定に使う戦闘数は、その艦が出るランクの分だけ
                # (2-5-O の秋雲のように A/B 勝利でしか出ない艦なら、A/B 勝利の数だけ)
                sb = rank_battles(sid, ns, no)
                if ds + do == 1 and sb >= SINGLE_MIN_BATTLES and k3 not in keep:
                    single.append([m, node, nm, sb])
                    pub = "1隻報告"
                else:
                    r, d, n, basis = rate(ds, do, ns, no, m, map_den_since[m] + (
                        kl_map_den(m, start, strict=True) if add_kl and cutoff is not None else 0))
                    rows.append([nm, ti_of.get(sid, 7), 1, r, d, n, basis, why])
                    seen.add(nn)
            elif k3 not in exclude and j and (nS + nO) and cls in ("continuous", "added", "intermittent", "new") \
                    and j.get("C", 0) >= 5 and j["last"] >= now - 60 * DAY and \
                    lim_rate(m, node, sid, j) * (ns_poi + no_poi + kls[2] + kls[3]) < LIM_WAIT_EXPECT:
                # 限定ページ・艦ろぐで継続中なのに、アップデート後にまだ出ていない。ただ、もともと出にくい艦で
                # 戦闘もまだ少なく、出るはずの回数が LIM_WAIT_EXPECT 回に届かない (1-6-J の磯風など) ので、
                # 終わったとは言えない。それまでの率で載せておく
                lim_wait = True
                seg = wstart
                if seg:
                    a, b, c1, c2 = seg_sum(m, node, sid, seg)
                    r, d, n, basis = rate(c1, c2, a, b, m, seg_map(m, seg))
                else:
                    r, d, n, basis = rate(dS.get(sid, 0), dO.get(sid, 0), nS, nO, m, map_den_all[m])
                rows.append([nm, ti_of.get(sid, 7), 1, r, d, n, basis, why])
                seen.add(nn)
            else:
                pub = "除外" if k3 in exclude else ""
            if j or pub or (kln_raw and kln_raw["ships"].get(str(sid))):
                nt = dict(notes.get((m, node, sid), {}))
                if kl_lab and pub == "常設":
                    nt["lim"] = (nt.get("lim", "") + " / " if nt.get("lim") else "") + \
                        f"艦ろぐでは「期間限定 {kl_lab}」（" + ("Wiki の限定ページに、このマスでは平時にも出ると書かれているため常設）"
                                                          if k3 in WIKI_NORMAL else
                                                          f"{fmt_dt(j['first'])[:10]} から途切れずに出ている（イベント中の出現一覧に入っているだけと判断）ので常設）"
                                                          if kl_always else "艦ろぐを使わない設定のため常設）")
                if kl_after >= KL_STOP_OVERRIDE and pub == "常設":
                    nt = dict(nt, change=f"poi では {fmt_dt(j['last'])[:10]} が最後だが、艦ろぐではその後も {kl_after} 件出ている")
                reason = reason_text(pub, why, cls, j, nt, sus, ds + do,
                                     rank_battles(sid, ns_poi + kls[2], no_poi + kls[3]),
                                     cutoff, nS + nO, kl_lab)
                if lim_wait:
                    reason = (("限定ページで継続中" if why == "page" else f"艦ろぐで「期間限定 {kl_lab}」" if why == "kanlog" else "限定")
                              + f"。最新のアップデート（{fmt_dt(cutoff)[:16] if cutoff else '—'}）以降はまだ出ていないが、"
                              f"もともと出にくく戦闘もまだ少ない（出るはずの回数が {LIM_WAIT_EXPECT} 回未満）ので、それまでの率で載せている")
                if wstart:
                    a, b, c1, c2 = seg_sum(m, node, sid, wstart)
                    poi_r = rate(c1, c2, a, b, m, seg_map(m, wstart))[0] if a + b else None
                else:
                    poi_r = rate(dS.get(sid, 0), dO.get(sid, 0), nS, nO, m, map_den_all[m])[0] if (nS + nO) else None
                raw = kln_raw["ships"].get(str(sid), [0, 0]) if kln_raw else [0, 0]
                # poi と艦ろぐの S 勝利のドロップ率が、偶然では説明できないほど違うか (同じ期間で比べる。z 値)
                kl_z = None
                t0 = kl_start_ts(m) if kln_raw else None
                if t0 and kln_raw["tot"][0]:
                    pa, _, pc, _ = seg_sum(m, node, sid, t0)
                    n2, c2_ = kln_raw["tot"][0], raw[0]
                    if pa and pc + c2_:
                        pp = (pc + c2_) / (pa + n2)
                        se = (pp * (1 - pp) * (1 / pa + 1 / n2)) ** 0.5
                        kl_z = round((c2_ / n2 - pc / pa) / se, 1) if se else None
                kl_r = (rate(raw[0], raw[1], kln_raw["tot"][0], kln_raw["tot"][1], m, kl_map_den(m) or sum(kln_raw["tot"]))[0]
                        if (kln_raw and sum(kln_raw["tot"])) else None)
                judge_rows.append([m, node, nm, cls, j.get("C", 0), j.get("N", 0),
                                   fmt_dt(j["first"])[:10] if j else "", fmt_dt(min(j["last"], now))[:10] if j else "",
                                   int(k3 in wiki_set), page, pub, why,
                                   j.get("rank", ""), nt.get("change", ""), nt.get("lim", ""), sus, reason,
                                   (raw[0] + raw[1]) if kln_raw else None, sum(kln_raw["tot"]) if kln_raw else None,
                                   (kln_raw["lim"].get(str(sid), "") if kln_raw else ""),
                                   (kln_raw["last"].get(str(sid), "") if kln_raw else ""), poi_r, kl_r,
                                   int(k3 in kl_ex or m in kl_ex_maps), kl_z])
        # 手動で追加した限定 (追加日時が基準日時より前のものは自動的に外れる)
        for e in cfg["limited_manual"]:
            if e.get("map") != m or e.get("node") != node or not e.get("ship"):
                continue
            nn = norm_name(e["ship"])
            if nn in seen or (m, node, nn) not in manual_lim:
                continue
            sid = id_by_norm.get(nn)
            rows.append([name_of.get(sid, e["ship"]), ti_of.get(sid, 7), 1, None, 0, 0, "", "manual"])
            seen.add(nn)
        if rows:
            rows.sort(key=lambda r: (r[1], r[2], r[0]))
            n_kl = (kln["tot"][0] if kln and kl_rates else 0)
            maps.setdefault(m, {})[node] = {"boss": boss, "n": nS + n_kl, "ships": rows}
    # Wiki にあるのに、判定期間に 1 回も出ていないもの (管理画面の照合用)
    seen_pairs = {(r[0], r[1], norm_name(r[2])) for r in judge_rows}
    for (m, node, nn) in sorted(wiki_set - seen_pairs):
        if (m, node) in tot:
            nm = next((n for col in wiki[m][node] for n in col if norm_name(n) == nn), nn)
            x = tot[(m, node)]
            judge_rows.append([m, node, nm, "none", 0, x[0] + x[1], "", "", 1, "", "", "none", "", "", "", "",
                               f"Wiki の出撃ドロップには載っているが、判定期間（{hist[0]}〜{hist[-1]}）の"
                               f"戦闘 {x[0] + x[1]:,} 回で 1 回も出ていない", None, None, "", "", None, None, 0, None])

    rejected = sum(v for mo in hist for nodes in states[mo].get("rej", {}).values()
                   for rs in nodes.values() for v in rs.values())
    first = min((states[mo]["first"] for mo in hist), default=None)
    last = max((states[mo]["last"] for mo in months), default=None)
    data = {
        "rejected": rejected,
        "generated": fmt_dt(now),
        "data_from": fmt_dt(first) if first else None,
        "data_to": fmt_dt(last) if last else None,
        "cutoff": fmt_dt(cutoff) if cutoff is not None else None,
        "records": sum(states[mo]["records"] for mo in hist),
        "months": hist,
        "limited_months": [mo for mo in months if cutoff is not None and mo >= month_of(cutoff)] or hist,
        "rate_mode": mode,
        "sources": SOURCES + ([KANLOG_SOURCE] if KL and (kl_rates or kl_limited) else []),
        "kanlog": ({"site_updated": kanlog.get("site_updated", ""), "fetched_at": kanlog.get("fetched_at", 0),
                    "maps": len(KL), "rates": kl_rates, "limited": kl_limited,
                    "pairs": sum(len(n["ships"]) for v in KL.values() for n in v.get("nodes", {}).values()),
                    "limited_pairs": sum(len(n["lim"]) for v in KL.values() for n in v.get("nodes", {}).values()),
                    "starts": {m: v.get("start") for m, v in KL.items()}} if KL else None),
        # レア度 (api_backs): 1 = コモン (1〜3) / 2 = レア (4〜5) / 3 = スーパーレア (6〜8)
        "rarity": rarity_of_names(ships, maps),
        "single_hidden": single,
        "types": TYPE_LABELS,
        "columns": ["name", "type", "limited", "rate", "drops", "battles", "basis", "source"],
        "maps": maps,
    }
    judge = {
        "generated": fmt_dt(now),
        "months": hist,
        "labels": JUDGE_LABEL,
        "columns": ["map", "node", "ship", "class", "drops", "battles", "first", "last", "wiki", "page", "published", "why",
                    "rank", "change", "lim", "suspect", "reason",
                    "kl", "kl_n", "kl_lim", "kl_last", "poi_rate", "kl_rate", "kl_off", "kl_z"],
        "rows": judge_rows,
    }
    return data, judge


BUILD_SCORE_K = 100   # スコアで「十分な試行数」とみなす目安


def build_score(hit, n):
    """建造レシピのスコア = 確率[%] × 試行数 / (試行数 + 100)。
    試行数が少ないレシピは大きく割り引かれ、試行数が多く確率も高いレシピが上位になる。
    (例: 1/1 回 = 100% は 0.99 点、3/26 回 = 11.5% は 2.38 点、127/4013 回 = 3.16% は 3.09 点)"""
    if not n:
        return 0.0
    return round(hit / n * 100 * n / (n + BUILD_SCORE_K), 2)


def build_build_data(states, ships, now):
    name_of = {int(k): v["name"] for k, v in ships.items()}
    ti_by_name = {v["name"]: v["ti"] for v in ships.values()}
    recipes = {}
    for mo in sorted(states):
        for key, r in states[mo]["recipes"].items():
            a = recipes.setdefault(key, {"n": 0, "large": 0, "ships": {}})
            a["n"] += r["n"]
            a["large"] |= r.get("large", 0)
            for sid, (n, secs) in r["ships"].items():
                s = a["ships"].setdefault(sid, [0, {}])
                s[0] += n
                for sec, c in secs.items():
                    s[1][sec] = s[1].get(sec, 0) + c
    by_ship = defaultdict(list)
    for key, r in recipes.items():
        recipe = [int(x) for x in key.split("/")]
        for sid, (n, secs) in r["ships"].items():
            top = sorted(secs.items(), key=lambda kv: -kv[1])[:BUILD_TOP_SECRETARY]
            by_ship[name_of.get(int(sid), f"ID:{sid}")].append({
                "recipe": recipe,
                "Count": r["n"],
                "hit": n,
                "rate": round(n / r["n"] * 100, 2),
                "score": build_score(n, r["n"]),
                "big": bool(r["large"]),
                "FirstShip": [name_of.get(int(s), f"ID:{s}") for s, _ in top],
            })
    ships_out = {}
    for name, lst in by_ship.items():
        lst.sort(key=lambda e: (-e["score"], -e["Count"]))
        ships_out[name] = lst[:BUILD_TOP_RECIPES]
    # 掲載するレシピごとに、出やすい艦種と出やすい艦 TOP5
    used = {"/".join(map(str, e["recipe"])) for lst in ships_out.values() for e in lst}
    recipe_out = {}
    for key in used:
        r = recipes[key]
        by_type = defaultdict(int)
        by_ship = []
        for sid, (n, _) in r["ships"].items():
            nm = name_of.get(int(sid), f"ID:{sid}")
            by_type[ti_by_name.get(nm, 7)] += n
            by_ship.append((n, nm))
        by_ship.sort(key=lambda x: (-x[0], x[1]))
        recipe_out[key] = {
            "n": r["n"],
            "types": [[ti, round(c / r["n"] * 100, 1)] for ti, c in sorted(by_type.items(), key=lambda kv: -kv[1])],
            "top": [[nm, round(c / r["n"] * 100, 1)] for c, nm in by_ship[:5]],
        }
    return {
        "generated": fmt_dt(now),
        "records": sum(states[mo]["records"] for mo in states),
        "months": sorted(states),
        "types": {n: ti_by_name.get(n, 7) for n in sorted(ships_out)},
        "type_labels": TYPE_LABELS,
        "recipes": recipe_out,
        "ships": dict(sorted(ships_out.items())),
    }


def build_last_drop(states, ships, now):
    """各海域・各マスで、各艦が最後にドロップした日時と、保存している全期間のドロップ数 (管理画面用)。
    maps[海域][マス][艦名] = [最終ドロップ日時, ドロップ数]"""
    name_of = {int(k): v["name"] for k, v in ships.items()}
    best, count = {}, defaultdict(int)
    for mo in states:
        for m, nodes in states[mo].get("lastdrop", {}).items():
            for node, d in nodes.items():
                if node.startswith("#"):
                    continue
                for sid, ts in d.items():
                    k = (m, node, name_of.get(int(sid), f"ID:{sid}"))
                    if ts > best.get(k, 0):
                        best[k] = ts
        for m, nodes in states[mo]["tot"].items():
            for node, t in nodes.items():
                for rc in ("S", "O"):
                    for sid, n in t[rc][1].items():
                        count[(m, node, name_of.get(int(sid), f"ID:{sid}"))] += n
    maps = {}
    for (m, node, name), ts in sorted(best.items(), key=lambda kv: (map_key(kv[0][0]), kv[0][1], kv[0][2])):
        maps.setdefault(m, {}).setdefault(node, {})[name] = [fmt_dt(ts)[:16], count.get((m, node, name), 0)]
    return {"months": sorted(states), "maps": maps}


ROUTINE_NOTES = ("当月ダンプは取得済みのものを使用",)


def write_update_log(old, new, build, old_build, now, notes, changed=True):
    """1 回の集計で何が変わったかを data/update_log.json に残す (管理画面の「データ更新の記録」)。
    データが何も変わらず、いつもの知らせしか無い実行は記録しない (無駄なコミットを避ける)。"""
    if not changed and all(n.startswith(ROUTINE_NOTES) for n in notes):
        log("データの変化なし: 更新の記録は追加しません")
        return
    on, ol = drop_sets(old)
    nn, nl = drop_sets(new)
    label = lambda s: [f"{m}-{node} {name}" for m, node, name in  # noqa: E731
                       sorted(s, key=lambda x: (map_key(x[0]), x[1], x[2]))][:LOG_DETAIL_MAX]
    has_old = bool(old and old.get("maps"))
    entry = {
        "at": fmt_dt(now),
        "trigger": os.environ.get("GITHUB_EVENT_NAME", "manual"),
        "drop_records": new.get("records", 0),
        "drop_added": new.get("records", 0) - (old or {}).get("records", 0) if has_old else None,
        "build_records": build.get("records", 0),
        "build_added": build.get("records", 0) - (old_build or {}).get("records", 0) if old_build else None,
        "data_to": new.get("data_to"),
        "months": new.get("months"),
        "cutoff": new.get("cutoff"),
        "limited": len(nl),
        "resident": len(nn),
        "limited_added_n": len(nl - ol) if has_old else None,
        "limited_removed_n": len(ol - nl) if has_old else None,
        "resident_added_n": len(nn - on) if has_old else None,
        "resident_removed_n": len(on - nn) if has_old else None,
        "limited_added": label(nl - ol) if has_old else [],
        "limited_removed": label(ol - nl) if has_old else [],
        "resident_added": label(nn - on) if has_old else [],
        "resident_removed": label(on - nn) if has_old else [],
        "notes": notes,
    }
    path = os.path.join(ROOT, "data", "update_log.json")
    log_list = load_json(path, [])
    if not isinstance(log_list, list):
        log_list = []
    log_list.append(entry)
    save_json(path, log_list[-LOG_KEEP:])


# ---------------------------------------------------------------- 更新履歴
def drop_sets(data):
    normal, limited = set(), set()
    for m, nodes in (data or {}).get("maps", {}).items():
        for node, v in nodes.items():
            for row in v["ships"]:
                (limited if row[2] else normal).add((m, node, row[0]))
    return normal, limited


def map_key(m):
    a = m.split("-")
    return tuple(int(x) if x.isdigit() else 99 for x in a)


def append_history(old, new, now, state_dir=None):
    """公開ページの更新履歴 (Update.json)。集計は 2 時間ごとだが、履歴は「その日の最初」と「今」の差だけを書く。
    途中で外れてまた載った艦 (アップデート直後の限定など) は書かない。常設と限定を入れ替わった艦は 1 行にまとめる。"""
    if not old or not old.get("maps"):
        return False
    today = datetime.fromtimestamp(now, JST).strftime("%Y/%m/%d")
    snap_path = os.path.join(state_dir or ROOT, "history_day.json")
    snap = load_json(snap_path, {}) or {}
    if snap.get("date") != today:
        on, ol = drop_sets(old)            # その日の最初の集計の前の状態
        snap = {"date": today, "cutoff": old.get("cutoff"),
                "normal": sorted("|".join(x) for x in on), "limited": sorted("|".join(x) for x in ol)}
        save_json(snap_path, snap, compact=True)
    on = {tuple(x.split("|", 2)) for x in snap["normal"]}
    ol = {tuple(x.split("|", 2)) for x in snap["limited"]}
    nn, nl = drop_sets(new)
    moved_nl = on & nl - ol          # 常設 → 限定
    moved_ln = ol & nn - on          # 限定 → 常設
    groups = (("常駐ドロップ追加", nn - on - moved_ln), ("常駐ドロップ削除", on - nn - moved_nl),
              ("限定ドロップ追加", nl - ol - moved_nl), ("限定ドロップ終了", ol - nl - moved_ln),
              ("常駐から限定に", moved_nl), ("限定から常駐に", moved_ln))
    items = []
    for label, s_ in groups:
        if not s_:
            continue
        if len(s_) > HISTORY_DETAIL_MAX:
            items.append(f"{label}: {len(s_)}件")
            continue
        grouped = defaultdict(list)
        for m, node, name in s_:
            grouped[(m, node)].append(name)
        for (m, node), names in sorted(grouped.items(), key=lambda kv: (map_key(kv[0][0]), kv[0][1])):
            items.append(f"{label}: {m}-{node} {'、'.join(sorted(names))}")
    if snap.get("cutoff") != new.get("cutoff") and new.get("cutoff"):
        items.insert(0, f"アップデート({new['cutoff']})以降のデータで限定ドロップを再集計")
    path = os.path.join(ROOT, "Update.json")
    hist = load_json(path, [])
    if not isinstance(hist, list):
        hist = []
    if hist and hist[-1].get("auto") and hist[-1].get("更新日時") == today:
        if hist[-1]["更新内容"] == items:
            return False
        if items:
            hist[-1]["更新内容"] = items          # その日の分は毎回まとめ直す
        else:
            hist.pop()                            # 一日のうちに元に戻った: その日の記録は消す
    elif items:
        hist.append({"更新日時": today, "更新内容": items, "auto": True})
    else:
        return False
    save_json(path, hist)
    log("  更新履歴 (今日の分): " + (" / ".join(items[:5]) + (" ..." if len(items) > 5 else "") if items else "変化なし"))
    return True


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--state-dir", default=os.path.join(ROOT, "state"))
    ap.add_argument("--drop-file", help="ダウンロード済みの dropshiprecords.gz を使う")
    ap.add_argument("--create-file", help="ダウンロード済みの createshiprecords.gz を使う")
    ap.add_argument("--no-download", action="store_true", help="ダンプを取得せず、保存済みの状態だけで再出力")
    ap.add_argument("--offline", action="store_true", help="マスターデータも取得しない")
    ap.add_argument("--smart", action="store_true",
                    help="当日すでにダンプを取得済みで、アップデート日時と常駐リストが同じなら再取得しない")
    ap.add_argument("--now", help="現在時刻を上書き (テスト用, 'YYYY/MM/DD HH:MM:SS' 日本時間)")
    ap.add_argument("--kanlog", help="艦ろぐの読み取り結果 (scripts/parse_kanlog.py の出力)")
    args = ap.parse_args()

    now = parse_dt(args.now) if args.now else int(time.time())
    log(f"実行時刻: {fmt_dt(now)} (日本時間)")
    ships, routes = refresh_masters(offline=args.offline)
    log(f"艦マスター {len(ships)} 件 / 海域ルート {len(routes)} 海域")
    wiki = load_json(os.path.join(ROOT, "Normal_Drop_Ship.json"), {}) or {}   # 管理画面の照合にだけ使う
    cfg = load_config()

    drop_states = load_state(args.state_dir, "drop")
    build_states = load_state(args.state_dir, "build")
    failed = []
    notes = []
    cuts = []
    for u in cfg["updates"]:
        try:
            cuts.append(parse_dt(u.get("at")))
        except ValueError:
            pass
    cutoff = effective_cutoff(cfg, now)
    # ダンプは 24 時間に 1 回しか更新されない。除外や手動追加だけの変更なら取得し直す必要はない
    meta_path = os.path.join(args.state_dir, "meta.json")
    meta = load_json(meta_path, {}) or {}
    sig = hashlib.sha1(json.dumps([sorted(cuts), STATE_VERSION], sort_keys=True).encode()).hexdigest()
    # 当月の保存データに敵編成 (comp) が無いとき (この機能を入れた直後) は、取り直して作る
    _cm = (drop_states.get(month_of(now)) or {}).get("comp") or {}
    has_comp = bool(_cm) and (drop_states.get(month_of(now)) or {}).get("compv") == COMP_VERSION
    skip_dump = (args.smart and meta.get("sig") == sig and now - meta.get("fetched_at", 0) < 20 * 3600
                 and month_of(now) in drop_states and has_comp)
    # 毎朝 5〜9 時に何度か起動するので、ダンプが前回から更新されていなければ取り直さない
    dump_ver = {}
    if not skip_dump and not args.no_download and not args.drop_file and month_of(now) in drop_states:
        for fname in ("dropshiprecords.gz", "createshiprecords.gz"):
            dump_ver[fname] = http_head(DUMP_BASE + fname)
        same_dump = all(v and v == (meta.get("dump_ver") or {}).get(k) for k, v in dump_ver.items())
        if same_dump and meta.get("sig") == sig and has_comp:
            skip_dump = True
            log("ダンプは前回の取得から更新されていないため、取り直しません")
    if skip_dump:
        log(f"当月ダンプは {fmt_dt(meta['fetched_at'])} に取得済みのため再取得しません")
        notes.append(f"当月ダンプは取得済みのものを使用 ({fmt_dt(meta['fetched_at'])} 取得)")
    with tempfile.TemporaryDirectory() as tmp:
        jobs = [("drop", args.drop_file, "dropshiprecords.gz"),
                ("build", args.create_file, "createshiprecords.gz")]
        for kind, given, fname in jobs:
            path = given
            if not path and not args.no_download and not skip_dump:
                path = os.path.join(tmp, fname)
                try:
                    log(f"ダウンロード: {DUMP_BASE}{fname}")
                    size = http_get(DUMP_BASE + fname, dest=path, timeout=300)
                    log(f"  {size / 1e6:.1f} MB")
                except Exception as e:  # noqa: BLE001
                    warn(f"{fname} を取得できませんでした。保存済みデータで続行します: {e}")
                    notes.append(f"{fname} を取得できず、保存済みデータで集計")
                    failed.append(fname)
                    path = None
            if not path:
                continue
            try:
                if kind == "drop":
                    new = aggregate_drops(path, routes, cuts)
                    drop_states = merge_state(args.state_dir, "drop", drop_states, new)
                    if not given:
                        os.makedirs(args.state_dir, exist_ok=True)
                        if not dump_ver:
                            dump_ver = {f: http_head(DUMP_BASE + f) for f in ("dropshiprecords.gz", "createshiprecords.gz")}
                        meta.update(sig=sig, fetched_at=now, dump_ver=dump_ver)
                        save_json(meta_path, meta)
                else:
                    new = aggregate_builds(path)
                    build_states = merge_state(args.state_dir, "build", build_states, new)
            except Exception as e:  # noqa: BLE001
                warn(f"{fname} の解析に失敗しました。保存済みデータで続行します: {e}")
                notes.append(f"{fname} の解析に失敗")
                failed.append(fname)
            if not given:
                try:
                    os.remove(path)   # 解析が済んだダンプは残さない
                except OSError:
                    pass

        # 過去の月はアーカイブから取り込む (一度取り込んだ月は再取得しない)。
        #  - 常設の判定用: history_months か月前から前月まで
        #  - 限定ドロップ用: 有効なアップデート日時の月から前月まで (例: 10/22 なら 10 月分)
        # 1 回の実行では新しい月から ARCHIVE_PER_RUN か月ずつ。残りは次の実行で取り込む
        if not args.no_download:
            cur = month_of(now)
            months = []
            mo = history_start(now, cfg["history_months"])
            if cutoff is not None:
                mo = min(mo, month_of(cutoff))
            while mo < cur:
                months.append(mo)
                mo = next_month(mo)
            # db.poi.moe に無い月 (2 か月分まとめたファイルに入っている月など) は 7 日間は探し直さない
            missing = {k: v for k, v in (meta.get("archive_missing") or {}).items() if now - v < 7 * DAY}
            todo = []
            for mo in reversed(months):
                if mo in missing:
                    continue
                st = drop_states.get(mo)
                in_month = cutoff is not None and month_start(mo) <= cutoff < month_start(next_month(mo))
                if st and st.get("final") and (not in_month or cutoff in st.get("cuts", [])) \
                        and st.get("compv") == COMP_VERSION:
                    continue   # 取り込み済み (敵編成の記録が古い形式の月は、取り込み直す)
                todo.append(mo)
            if len(todo) > ARCHIVE_PER_RUN:
                notes.append(f"過去月は残り {len(todo) - ARCHIVE_PER_RUN} か月を次回以降に取り込みます")
                log(f"過去月: 今回 {ARCHIVE_PER_RUN} か月、残り {len(todo) - ARCHIVE_PER_RUN} か月は次回以降")
                todo = todo[:ARCHIVE_PER_RUN]
                # 続きがあることを workflow に伝える (次の実行を自動で起動する)
                if os.environ.get("GITHUB_OUTPUT"):
                    with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                        f.write("pending=1\n")
            def complete(st, mo):
                """ファイルにその月が丸ごと入っているか (前後 2 日の余裕をみる)"""
                return (st["first"] <= month_start(mo) + 2 * DAY
                        and st["last"] >= month_start(next_month(mo)) - 2 * DAY)

            done = set()
            for mo in todo:
                if mo in done:
                    continue   # この実行で、別の月のファイルからすでに取り込んだ
                # その月のファイル。無ければ翌月のファイル (2 か月分まとめて入っていることがある)
                urls = [archive_url("dropshiprecords", mo)]
                if next_month(mo) < cur:
                    urls.append(archive_url("dropshiprecords", next_month(mo)))
                path = os.path.join(tmp, f"archive_{mo}.gz")
                err, not_found = None, False
                for url in urls:
                    try:
                        log(f"過去月アーカイブ {mo}: {url}")
                        size = http_get(url, dest=path, timeout=600)
                        log(f"  {size / 1e6:.1f} MB")
                        new = aggregate_drops(path, routes, cuts)
                        if mo not in new or not complete(new[mo], mo):
                            raise RuntimeError(f"{mo} の記録が丸ごとは含まれていません")
                        # 目的の月と、同じファイルに丸ごと入っていた他の月 (判定期間内のもの) を保存
                        got = {}
                        for k, st in new.items():
                            if k in months and (k == mo or (complete(st, k) and not (drop_states.get(k) or {}).get("final"))):
                                st["final"] = True
                                got[k] = st
                        drop_states = merge_state(args.state_dir, "drop", drop_states, got, force=True)
                        done |= set(got)
                        for k in sorted(got):
                            notes.append(f"{k} の過去月アーカイブを取り込み ({got[k]['records']:,} 件)")
                            missing.pop(k, None)
                        err = None
                        break
                    except Exception as e:  # noqa: BLE001
                        err = e
                        log(f"  {e}")
                        if url == urls[0]:
                            not_found = "404" in str(e)
                            if not not_found:
                                break   # その月のファイルはあるのに失敗した (途中で切れた等): 次回取り直す
                    finally:
                        try:
                            os.remove(path)
                        except OSError:
                            pass
                if err is not None:
                    if not_found:
                        missing[mo] = now
                        warn(f"{mo} の過去月アーカイブは db.poi.moe にありません。7 日後にもう一度探します")
                        notes.append(f"{mo} の過去月アーカイブは公開されていないため取り込めず")
                    else:
                        warn(f"{mo} の過去月アーカイブを取り込めませんでした。次回もう一度取り込みます: {err}")
                        notes.append(f"{mo} の過去月アーカイブを取り込めず")
            if missing != (meta.get("archive_missing") or {}):
                meta["archive_missing"] = missing
                os.makedirs(args.state_dir, exist_ok=True)
                save_json(meta_path, meta)

    old_drop = load_json(os.path.join(ROOT, "Drop_Data.json"))
    # 判定期間より古い月は使わないので消す (容量を抑えるため)
    keep_from = history_start(now, cfg["history_months"])
    if cutoff is not None:
        keep_from = min(keep_from, month_of(cutoff))
    for mo in [mo for mo in drop_states if mo < keep_from]:
        drop_states.pop(mo)
        try:
            os.remove(state_path(args.state_dir, "drop", mo))
        except OSError:
            pass
    kanlog = load_json(args.kanlog) if args.kanlog and os.path.exists(args.kanlog) else None
    if kanlog:
        log(f"艦ろぐ: {len(kanlog.get('maps', {}))} 海域（サイトの更新 {kanlog.get('site_updated') or '不明'}）"
            f" / 率に足す: {'はい' if cfg['kanlog_rates'] else 'いいえ'} / 期間限定の印を使う: {'はい' if cfg['kanlog_limited'] else 'いいえ'}")
    drop, judge = build_drop_data(drop_states, cfg, ships, now, wiki, kanlog)
    # 中身が変わらない日はファイルを書き換えない (作成日時だけの違いで毎回コミットされるのを避ける)
    def same(a, b):
        strip = lambda d: {k: v for k, v in (d or {}).items() if k != "generated"}  # noqa: E731
        return strip(a) == strip(b)

    if not same(load_json(os.path.join(ROOT, "data", "judge.json")), judge):
        save_json(os.path.join(ROOT, "data", "judge.json"), judge, compact=True)
    # 限定ページ (Wiki) の取得結果 (scripts/fetch_limited_page.py) を記録に残す
    lst = load_json(os.path.join(ROOT, "data", "limited_src", "status.json"), {}) or {}
    if now - lst.get("changed_at", 0) < 3 * 3600 and lst.get("page"):
        pg = lst["page"]
        notes.append(f"限定ページを更新: イベント {pg['events']} 件・艦 {pg['entries']} 件・継続中一覧 {pg['ongoing']} 海域")
    if now - lst.get("message_at", 0) < 3 * 3600 and lst.get("ok") is False:
        notes.append(lst.get("message", "限定ページを取得できませんでした"))
    build = build_build_data(build_states, ships, now)
    append_history(old_drop, drop, now, args.state_dir)
    old_build = load_json(os.path.join(ROOT, "Build_Data.json"))
    changed = not same(old_drop, drop) or not same(old_build, build)
    write_update_log(old_drop, drop, build, old_build, now, notes, changed)
    last = build_last_drop(drop_states, ships, now)
    if load_json(os.path.join(ROOT, "data", "last_drop.json")) != last:
        save_json(os.path.join(ROOT, "data", "last_drop.json"), last, compact=True)

    if not same(old_drop, drop):
        save_json(os.path.join(ROOT, "Drop_Data.json"), drop, compact=True)
    enemy, edrops = build_enemy_data(drop_states, now, ships, judge, effective_cutoff(cfg, now))
    epath = os.path.join(ROOT, "data", "enemy.json")
    if enemy["maps"] and not same(load_json(epath), enemy):
        save_json(epath, enemy, compact=True)
    # 編成ごとに出た艦: 海域ごとのファイル data/enemy_drop/海域.json (艦を開いたときにその海域の分だけ読む)
    ddir = os.path.join(ROOT, "data", "enemy_drop")
    if edrops:
        os.makedirs(ddir, exist_ok=True)
        for m, v in edrops.items():
            fp = os.path.join(ddir, f"{m}.json")
            if load_json(fp) != v:
                save_json(fp, v, compact=True)
        for f in os.listdir(ddir):
            if f.endswith(".json") and f[:-5] not in edrops:
                os.remove(os.path.join(ddir, f))
    if not same(load_json(os.path.join(ROOT, "Build_Data.json")), build):
        save_json(os.path.join(ROOT, "Build_Data.json"), build, compact=True)
    n_lim = sum(1 for m in drop["maps"].values() for v in m.values() for r in v["ships"] if r[2])
    log(f"出力: {len(drop['maps'])} 海域 / 限定 {n_lim} 件 / 建造 {len(build['ships'])} 艦 "
        f"/ 基準日時 {drop['cutoff'] or 'なし'}")
    if failed and len(failed) == 2 and not drop_states:
        sys.exit("ダンプを取得できず、保存済みデータもありません")


if __name__ == "__main__":
    main()

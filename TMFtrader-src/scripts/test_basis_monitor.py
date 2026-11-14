"""basis_monitor 修正版的離線模擬測試。不連永豐:用假的 shioaji 模組與假時鐘驅動 Monitor.step()。
用法: python test_basis_monitor.py [模組檔名,預設 basis_monitor]
模組先找本檔所在目錄,再找 ~/TMFtrader-src/scripts(VPS 上直接跑: .venv/bin/python3 ~/basis_monitor/test_basis_monitor.py)。
測試全程使用暫存家目錄,不會碰到真正的 .env、CSV 或 log。"""
import csv
import glob
import importlib
import os
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone

TPE = timezone(timedelta(hours=8))
REAL_SCRIPTS = os.path.join(os.path.expanduser("~"), "TMFtrader-src", "scripts")   # 改家目錄之前先記下真正的程式位置
tmp = tempfile.mkdtemp(prefix="bmtest_")
os.environ["USERPROFILE"] = tmp
os.environ["HOME"] = tmp
os.makedirs(os.path.join(tmp, "TMFtrader-src", "scripts"))
with open(os.path.join(tmp, "TMFtrader-src", "." + "env"), "w", encoding="utf-8") as f:
    f.write("SHIOAJI_API_KEY=k\nSHIOAJI_SECRET_KEY=s\n")
with open(os.path.join(tmp, "TMFtrader-src", "scripts", "market_holidays.txt"), "w", encoding="utf-8") as f:
    f.write("# fake\n2026-11-25\n")

CUR = [datetime(2026, 11, 12, 8, 0, tzinfo=TPE)]
PUSHED, LOGS = [], []
SECRET_ID, SECRET_TOKEN = "A123456789", "eyJSECRETTOKEN"


class World:
    def reset(self):
        self.login_ok = True
        self.snap_mode = "ok"        # ok | timeout | stale | empty
        self.token_hours = None      # 權杖壽命(小時);None=不過期
        self.logins = []             # 每次登入嘗試的時間(成功或失敗)
        self.logouts = 0
        self.instances = []


W = World()
W.reset()


class TokenError(Exception):
    pass


class C:
    def __init__(self, code, delivery, strike=None, right=None):
        self.code, self.delivery_date, self.strike_price, self.option_right = code, delivery, strike, right


class Snap:
    def __init__(self, bid, ask, ts):
        self.buy_price, self.sell_price, self.close, self.ts = bid, ask, (bid + ask) / 2, ts


def sj_ts(dt):
    """Shioaji 式時間戳:奈秒,換算成 UTC 後的牆上時間就是台北時間。"""
    return int(dt.replace(tzinfo=timezone.utc).timestamp() * 1e9)


class FakeApi:
    def __init__(self):
        fut = [C("MXFK6", "2026/11/18"), C("MXFL6", "2026/12/16"), C("MXFR1", "2026/11/18"), C("MXFR2", "2026/12/16")]
        cats = []
        for root, d in (("TXV", "2026/11/13"), ("TXO", "2026/11/18"), ("TXX", "2026/11/20"), ("TXO", "2026/12/16")):
            cat = []
            for k in range(44000, 45001, 100):
                cat.append(C(f"{root}{k}C{d[-2:]}", d, float(k), "OptionRight.Call"))
                cat.append(C(f"{root}{k}P{d[-2:]}", d, float(k), "OptionRight.Put"))
            cats.append(cat)
        self.Contracts = types.SimpleNamespace(Futures=types.SimpleNamespace(MXF=fut), Options=cats)
        self.login_at = None
        self.dead = False
        W.instances.append(self)

    def login(self, **kw):
        assert kw.get("api_key") == "k" and kw.get("secret_key") == "s"
        W.logins.append(CUR[0])
        if not W.login_ok:
            raise TimeoutError(f"login timeout, Client: PYAPI/{SECRET_ID}/x, payload: {{'token': '{SECRET_TOKEN}'}}")
        self.login_at = CUR[0]

    def logout(self):
        W.logouts += 1

    def snapshots(self, cs):
        if self.dead or (W.token_hours and CUR[0] - self.login_at > timedelta(hours=W.token_hours)):
            raise TokenError("StatusCode: 401, Detail: Token is expired")
        if W.snap_mode == "timeout":
            raise TimeoutError(f"Topic: api/v1/data/snapshots, Corr: c1, Client: PYAPI/{SECRET_ID}/1029/x, "
                               f"payload: {{'token': '{SECRET_TOKEN}'}}")
        ts = sj_ts(CUR[0] - (timedelta(minutes=20) if W.snap_mode == "stale" else timedelta(seconds=2)))
        out = []
        for c in cs:
            if W.snap_mode == "empty":
                s = Snap(0, 0, ts); s.close = 0
            elif c.strike_price is None:
                s = Snap(44469.0, 44471.0, ts)                      # MXF mid 44470
            else:
                fwd = 44450.0                                       # 隱含遠期,dev 約 +10(不觸發基差告警)
                intrinsic = fwd - c.strike_price
                px = max(intrinsic, 0) + 300 if "Call" in c.option_right else max(-intrinsic, 0) + 300
                s = Snap(px - 1, px + 1, ts)
            out.append(s)
        return out


sys.modules["shioaji"] = types.SimpleNamespace(Shioaji=FakeApi)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(1, REAL_SCRIPTS)
bm = importlib.import_module(sys.argv[1] if len(sys.argv) > 1 else "basis_monitor")
bm.now_tpe = lambda: CUR[0]
bm.discord = lambda text: PUSHED.append(text)
bm.log = lambda m: LOGS.append(f"{CUR[0]:%m-%d %H:%M:%S} {m}")


def T(y, mo, d, h, mi, s=0):
    return datetime(y, mo, d, h, mi, s, tzinfo=TPE)


def fresh():
    W.reset(); PUSHED.clear(); LOGS.clear()
    for p in glob.glob(os.path.join(bm.OUT_DIR, "*")):
        os.remove(p)
    bm._last_alert.clear()
    return bm.Monitor(dry=False)


def run(m, start, end, hook=None):
    """模擬主迴圈:step 回 None 就跳到下一個整分,回秒數就前進那麼多秒。"""
    t = start
    while t <= end:
        CUR[0] = t
        if hook: hook(t)
        w = m.step(t)
        t = (t.replace(second=0, microsecond=0) + timedelta(minutes=1)) if not w else t + timedelta(seconds=w)


def rows():
    out = []
    for p in sorted(glob.glob(os.path.join(bm.OUT_DIR, "dev_*.csv"))):
        with open(p, encoding="utf-8") as f:
            out += list(csv.DictReader(f))
    return out


def by_day(times):
    d = {}
    for t in times: d[t.date().isoformat()] = d.get(t.date().isoformat(), 0) + 1
    return d


RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


# ---- 1. 正常一天:每盤登入一次、收盤登出、筆數正確
m = fresh()
run(m, T(2026, 11, 12, 8, 0), T(2026, 11, 13, 5, 10))
r = rows()
check("1 正常日:登入 2 次", len(W.logins) == 2, str([f"{t:%H:%M}" for t in W.logins]))
check("1 正常日:日盤 300 筆+夜盤 838 筆", len(r) == 1138, f"rows={len(r)}")
check("1 正常日:登出 2 次且盤外無連線", W.logouts == 2 and m.api is None, f"logouts={W.logouts}")
check("1 正常日:沒有任何推播", PUSHED == [], str(PUSHED[:1]))

# ---- 2. 回歸測試:權杖 24 小時到期,連跑一週不得有任何失敗(原版在第 2 天就永久失敗)
m = fresh(); W.token_hours = 24
run(m, T(2026, 11, 12, 8, 0), T(2026, 11, 19, 8, 0))
fails = [x for x in LOGS if "sample fail" in x or "login fail" in x]
check("2 權杖 24h:一週 0 次失敗", fails == [], str(fails[:2]))
check("2 權杖 24h:每個交易日登入 2 次", set(by_day(W.logins).values()) == {2}, str(by_day(W.logins)))
check("2 權杖 24h:週末沒有登入", not any(t.weekday() >= 5 for t in W.logins))

# ---- 3. 盤中權杖突然失效:只漏 1 分鐘,自動重登,不告警
m = fresh()
def kill_at(t):
    if t == T(2026, 11, 12, 10, 30): W.instances[-1].dead = True
run(m, T(2026, 11, 12, 8, 46), T(2026, 11, 12, 11, 0), hook=kill_at)
got = {x["ts"][11:16] for x in rows()}
check("3 盤中失效:只缺 10:30 一筆", "10:30" not in got and "10:29" in got and "10:31" in got, f"n={len(got)}")
check("3 盤中失效:多登入 1 次、無告警", len(W.logins) == 2 and PUSHED == [], str([f"{t:%H:%M}" for t in W.logins]))

# ---- 4. 行情查詢持續逾時 3 天:登入次數受控、告警只推一次、恢復推一次
m = fresh(); W.snap_mode = "timeout"
run(m, T(2026, 11, 12, 15, 1), T(2026, 11, 17, 8, 45))
per = by_day(W.logins)
check("4 持續逾時:每日登入 ≤ 25 次且低於上限", max(per.values()) <= 25 and max(per.values()) < bm.LOGIN_CAP, str(per))
gaps = [(b - a).total_seconds() for a, b in zip(W.logins, W.logins[1:]) if b.date() == a.date() and bm.session_key(a, set()) and (b - a) < timedelta(hours=2)]
check("4 持續逾時:穩態重登間隔約 1 小時", sorted(gaps)[len(gaps) // 2] >= 3600, f"median gap={sorted(gaps)[len(gaps) // 2]:.0f}s")
check("4 持續逾時:告警恰 1 次", len([p for p in PUSHED if "連續失敗" in p]) == 1, f"pushed={len(PUSHED)}")
check("4 持續逾時:沒有落任何資料", rows() == [])
W.snap_mode = "ok"
run(m, T(2026, 11, 17, 8, 46), T(2026, 11, 17, 9, 0))
check("4 恢復:恢復通知恰 1 次且資料續寫", len([p for p in PUSHED if "已恢復" in p]) == 1 and len(rows()) == 15, f"rows={len(rows())}")

# ---- 5. 登入一直失敗:指數退避、每日上限、上限告警每日一次
m = fresh(); W.login_ok = False
run(m, T(2026, 11, 12, 8, 46), T(2026, 11, 12, 13, 45))
g = [(b - a).total_seconds() for a, b in zip(W.logins, W.logins[1:])]
check("5 登入失敗:間隔 60/120/240… 遞增到 3600", g[:6] == [60, 120, 240, 480, 960, 1920] and max(g) == 3600, str(g))
check("5 登入失敗:日盤 5 小時只登入 10 次", len(W.logins) == 10, f"n={len(W.logins)}")
check("5 登入失敗:告警恰 1 次", len([p for p in PUSHED if "連續失敗" in p]) == 1)
m = fresh(); W.login_ok = False; old_cap = bm.LOGIN_CAP; bm.LOGIN_CAP = 5
run(m, T(2026, 11, 12, 8, 46), T(2026, 11, 13, 13, 45))
per = by_day(W.logins)
check("5 每日上限:每天最多 5 次,隔日歸零", per == {"2026-11-12": 5, "2026-11-13": 5}, str(per))
check("5 每日上限:上限告警每天 1 次", len([p for p in PUSHED if "已達上限" in p]) == 2, f"n={len([p for p in PUSHED if '已達上限' in p])}")
bm.LOGIN_CAP = old_cap

# ---- 6. 交易時段判斷:週末、假日、夜盤跨日
H = {"2026-11-25"}
cases = [(T(2026, 11, 12, 8, 45), None), (T(2026, 11, 12, 8, 46), "D20261112"), (T(2026, 11, 12, 13, 45), "D20261112"),
         (T(2026, 11, 12, 13, 46), None), (T(2026, 11, 12, 15, 0), None), (T(2026, 11, 12, 15, 1), "N20261112"),
         (T(2026, 11, 13, 4, 58), "N20261112"), (T(2026, 11, 13, 4, 59), None),
         (T(2026, 11, 14, 2, 0), "N20261113"), (T(2026, 11, 14, 10, 0), None), (T(2026, 11, 14, 20, 0), None),
         (T(2026, 11, 15, 2, 0), None), (T(2026, 11, 16, 2, 0), None), (T(2026, 11, 16, 8, 46), "D20261116"),
         (T(2026, 11, 25, 2, 0), "N20261124"), (T(2026, 11, 25, 10, 0), None), (T(2026, 11, 25, 20, 0), None),
         (T(2026, 11, 26, 2, 0), None), (T(2026, 11, 26, 9, 0), "D20261126")]
bad = [(f"{t:%m-%d %a %H:%M}", bm.session_key(t, H), exp) for t, exp in cases if bm.session_key(t, H) != exp]
check("6 時段判斷:19 個時間點全對", bad == [], str(bad))
m = fresh()
run(m, T(2026, 11, 13, 15, 1), T(2026, 11, 16, 8, 50))
ts = [datetime.strptime(x["ts"], "%Y-%m-%d %H:%M:%S") for x in rows()]
wk = [t for t in ts if (t.weekday() == 5 and t.hour >= 5) or t.weekday() == 6 or (t.weekday() == 0 and t.hour < 8)]
check("6 跨週末:週六 05:00 到週一開盤前 0 筆、只登入 2 次", wk == [] and len(W.logins) == 2, f"rows={len(ts)} logins={len(W.logins)}")

# ---- 7. STOP 檔:暫停並登出,移除後恢復
m = fresh()
def stop_hook(t):
    if t == T(2026, 11, 12, 9, 10): open(bm.STOP_FILE, "w").close()
    if t == T(2026, 11, 12, 9, 20): os.remove(bm.STOP_FILE)
run(m, T(2026, 11, 12, 9, 0), T(2026, 11, 12, 9, 30), hook=stop_hook)
got = sorted({x["ts"][11:16] for x in rows()})
check("7 STOP 檔:09:10~09:19 沒有資料,前後都有", got[:10] == [f"09:0{i}" for i in range(10)] and "09:15" not in got and "09:20" in got, str(got[8:13]))
check("7 STOP 檔:暫停時登出、恢復時重登", W.logouts >= 1 and len(W.logins) == 2, f"logins={len(W.logins)} logouts={W.logouts}")

# ---- 8. 快照過舊(例如未列入假日檔的颱風假):不落檔、不重登、不告警
m = fresh(); W.snap_mode = "stale"
run(m, T(2026, 11, 12, 8, 46), T(2026, 11, 12, 13, 45))
nd = [x for x in LOGS if "no data" in x]
check("8 過舊快照:0 筆資料、只登入 1 次、無告警", rows() == [] and len(W.logins) == 1 and PUSHED == [], f"logins={len(W.logins)}")
check("8 過舊快照:提示每 10 分鐘最多一行", 25 <= len(nd) <= 31, f"lines={len(nd)}")
m = fresh(); W.snap_mode = "empty"
run(m, T(2026, 11, 12, 8, 46), T(2026, 11, 12, 9, 0))
check("8 無報價:0 筆資料、不重登", rows() == [] and len(W.logins) == 1)

# ---- 9. 結算日換月:13:30 後近月與選擇權都換到下一檔
m = fresh()
run(m, T(2026, 11, 18, 13, 25), T(2026, 11, 18, 13, 40))
r = {x["ts"][11:16]: (x["mxf_code"], x["opt_exp"], x["carry_days"]) for x in rows()}
check("9 換月:13:29 用 MXFK6+11/18 選擇權", r["13:29"] == ("MXFK6", "2026-11-18", "0"), str(r["13:29"]))
check("9 換月:13:30 起用 MXFL6+11/20 選擇權", r["13:30"] == ("MXFL6", "2026-11-20", "26") and r["13:40"][0] == "MXFL6", str(r["13:30"]))
m = fresh()
run(m, T(2026, 11, 19, 2, 0), T(2026, 11, 19, 2, 2))
check("9 換月:結算日隔天凌晨登入也挑 MXFL6", rows()[0]["mxf_code"] == "MXFL6" and rows()[0]["opt_exp"] == "2026-11-20", str(rows()[0]["opt_exp"]))
m = fresh()
run(m, T(2026, 11, 13, 13, 25), T(2026, 11, 13, 13, 35))
r = {x["ts"][11:16]: x["opt_exp"] for x in rows()}
check("9 週選到期日:13:30 起選擇權換到 11/18", r["13:29"] == "2026-11-13" and r["13:30"] == "2026-11-18", str((r["13:29"], r["13:30"])))

# ---- 10. --once 路徑:不看時段與 STOP 檔
m = fresh(); open(bm.STOP_FILE, "w").close()
CUR[0] = T(2026, 11, 14, 10, 0)
m.step(CUR[0], force=True); m.logout()
check("10 --once:週六且有 STOP 檔仍跑一筆並登出", len(rows()) == 1 and W.logouts == 1 and len(W.logins) == 1)
os.remove(bm.STOP_FILE)

# ---- 11. 敏感資訊不得進 log 或 Discord(上面所有情境累計)
m = fresh(); W.snap_mode = "timeout"
run(m, T(2026, 11, 12, 8, 46), T(2026, 11, 12, 9, 30))
W.login_ok = False
run(m, T(2026, 11, 12, 9, 31), T(2026, 11, 12, 12, 0))
blob = "\n".join(LOGS + PUSHED)
check("11 遮蔽:log 與推播都不含身分與權杖", SECRET_ID not in blob and SECRET_TOKEN not in blob and "sample fail" in blob and "login fail" in blob)
check("11 遮蔽:short_err 保留型別與主題", bm.short_err(TimeoutError(f"Topic: a/b, Corr: c1, Client: PYAPI/{SECRET_ID}, payload: x")) == "TimeoutError: Topic: a/b, Corr: c1")

bad = [n for n, ok, _ in RESULTS if not ok]
print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} passed" + (f"; FAILED: {bad}" if bad else ""))
sys.exit(1 if bad else 0)

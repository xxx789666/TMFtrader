"""基差監視(1 分鐘版,唯讀 Shioaji,不下單、不 activate_ca)。

每分鐘:MXF 近月 vs 最近到期選擇權隱含遠期(價平附近 3 檔 K+C−P 中位)− 理論持有成本 → 偏離 dev。
落檔 ~/basis_monitor/dev_YYYYMMDD.csv;偏離 |dev| ≥ ABS_PTS 且 |z20| ≥ Z_TH 時推 Discord(DISCORD_WEBHOOK_BASIS),同側冷卻 COOLDOWN_MIN。
用法:
  python basis_monitor.py --once [--dry]      # 跑一筆(測試;不看時段與 STOP 檔)
  python basis_monitor.py                     # 常駐:盤中每 60s 一筆,盤外登出休眠
連線(2026-11-12 修。原版只在啟動時登入一次,權杖約 24 小時到期後每分鐘失敗、不重登、無告警,停擺 13 天):
  - 每盤開盤登入一次、收盤登出,不跨盤沿用連線;近月 MXF 與最近到期選擇權在每次登入、跨日、過 13:30 時重挑。
  - 取樣收到 Token 錯誤或連續失敗 FAIL_RELOGIN 次 → 登出重登。重登間隔指數退避(60 秒起、上限 60 分),
    每日登入次數上限 LOGIN_CAP。永豐每日登入上限 1000 次,重登風暴會鎖住整個帳號,所以兩道限制都不可拿掉。
  - 連續失敗 FAIL_ALERT 次(或連續 3 次登入都救不回)推一次 Discord 告警,恢復時推一次。
  - 非交易日(週末、scripts/market_holidays.txt)不登入不取樣;MXF 快照超過 STALE_SEC 秒沒更新就不落檔。
  - ~/basis_monitor/STOP 檔存在時暫停並登出。cron 守護只看行程在不在,要停它就建這個檔,不必動 crontab。
環境(.env):SHIOAJI_API_KEY / SHIOAJI_SECRET_KEY / DISCORD_WEBHOOK_BASIS;可選 BASIS_RATE(年利率,預設 0.017)、
BASIS_ABS_PTS(100)、BASIS_Z_TH(2.0)、BASIS_COOLDOWN_MIN(30)、BASIS_FAIL_RELOGIN(3)、BASIS_FAIL_ALERT(5)、
BASIS_LOGIN_CAP(40)、BASIS_STALE_SEC(300)。
"""
import argparse
import csv
import json
import os
import re
import statistics
import time
import traceback
import urllib.request
from datetime import datetime, timedelta, timezone

import shioaji as sj

ROOT = os.path.expanduser("~/TMFtrader-src")
for ln in open(os.path.join(ROOT, ".env"), encoding="utf-8"):
    ln = ln.strip()
    if ln and not ln.startswith("#") and "=" in ln:
        k, v = ln.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

TPE = timezone(timedelta(hours=8))
OUT_DIR = os.path.expanduser("~/basis_monitor")
STOP_FILE = os.path.join(OUT_DIR, "STOP")
HOLIDAY_FILE = os.path.join(ROOT, "scripts", "market_holidays.txt")
RATE = float(os.environ.get("BASIS_RATE", "0.017"))
ABS_PTS = float(os.environ.get("BASIS_ABS_PTS", "100"))
Z_TH = float(os.environ.get("BASIS_Z_TH", "2.0"))
COOLDOWN = int(os.environ.get("BASIS_COOLDOWN_MIN", "30"))
WEBHOOK = os.environ.get("DISCORD_WEBHOOK_BASIS", "")
FAIL_RELOGIN = int(os.environ.get("BASIS_FAIL_RELOGIN", "3"))   # 連續取樣失敗幾次就登出重登
FAIL_ALERT = int(os.environ.get("BASIS_FAIL_ALERT", "5"))       # 連續取樣失敗幾次推一次告警
LOGIN_CAP = int(os.environ.get("BASIS_LOGIN_CAP", "40"))        # 每日登入次數上限(正常每日 2 次)
STALE_SEC = int(os.environ.get("BASIS_STALE_SEC", "300"))       # MXF 快照多久沒更新視為無資料
BACKOFF_BASE, BACKOFF_MAX = 60, 3600


def now_tpe():
    return datetime.now(TPE)


def log(msg):
    print(f"{now_tpe().strftime('%m-%d %H:%M:%S')} {msg}", flush=True)


def discord(text):
    if not WEBHOOK:
        log("no webhook; skip push")
        return
    req = urllib.request.Request(WEBHOOK, data=json.dumps({"content": text}).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=5).read()
    except Exception as e:  # 推播失敗不影響主流程
        log(f"discord fail {e!r}")


def short_err(e):
    """錯誤訊息只留型別與前段。Shioaji 逾時訊息的 Client / payload 段帶身分與權杖,不可進 log 或 Discord。"""
    s = str(e)
    for cut in ("Client:", "payload"):
        i = s.find(cut)
        if i >= 0:
            s = s[:i]
    return f"{type(e).__name__}: {s.strip(' ,')[:120]}"


def backoff_sec(n):
    """自上次成功取樣以來第 n 次登入之後,至少隔多久才准再登入:60、120、240 … 上限 3600 秒。"""
    return min(BACKOFF_MAX, BACKOFF_BASE * 2 ** max(0, n - 1))


def load_holidays():
    try:
        with open(HOLIDAY_FILE, encoding="utf-8") as f:
            return {x.strip() for x in f if re.fullmatch(r"\d{4}-\d{2}-\d{2}", x.strip())}
    except OSError:
        return set()


def is_trading_day(d, holidays):
    return d.weekday() < 5 and d.isoformat() not in holidays


def session_key(t, holidays):
    """t 落在哪一盤:日盤 'D20261112'、夜盤 'N20261112'(以開盤日命名,跨到隔日 04:58);非交易時段回 None。"""
    hm = t.hour * 60 + t.minute
    d = t.date()
    if 8 * 60 + 46 <= hm <= 13 * 60 + 45:
        return f"D{d:%Y%m%d}" if is_trading_day(d, holidays) else None
    if hm >= 15 * 60 + 1:
        return f"N{d:%Y%m%d}" if is_trading_day(d, holidays) else None
    if hm <= 4 * 60 + 58:
        p = d - timedelta(days=1)
        return f"N{p:%Y%m%d}" if is_trading_day(p, holidays) else None
    return None


def past_1330(t):
    return t.hour * 60 + t.minute >= 13 * 60 + 30


def cutoff_date(t):
    """13:30 前今天到期的合約還活著;13:30 後它已結算,要從明天起算。日期一律用台北時間(VPS 時鐘是 UTC)。"""
    return t.date() + timedelta(days=1) if past_1330(t) else t.date()


def near_month_mxf(api, t):
    """近月 = 到期最近且尚未結算的 MXF(非 R1 代號,snapshot 要真實合約)。"""
    cutoff = cutoff_date(t)
    cands = []
    for c in api.Contracts.Futures.MXF:
        code = str(c.code)
        if not code.startswith("MXF") or code.endswith(("R1", "R2")):
            continue
        try:
            d = datetime.strptime(str(c.delivery_date), "%Y/%m/%d").date()
        except Exception:
            continue
        if d >= cutoff:
            cands.append((d, c))
    if not cands:
        raise RuntimeError("找不到尚未結算的 MXF 合約")
    return min(cands, key=lambda x: x[0])[1]


def nearest_expiry_options(api, t):
    """回 (expiry_date, {strike: {'C': contract, 'P': contract}})。到期日 >= cutoff_date(t)。"""
    best = None
    cats = api.Contracts.Options
    cutoff = cutoff_date(t)
    for cat in cats:
        for c in cat:
            try:
                d = datetime.strptime(str(c.delivery_date), "%Y/%m/%d").date()
            except Exception:
                continue
            if d < cutoff:
                continue
            if best is None or d < best:
                best = d
    if best is None:
        raise RuntimeError("找不到尚未到期的選擇權")
    strikes = {}
    for cat in cats:
        for c in cat:
            try:
                d = datetime.strptime(str(c.delivery_date), "%Y/%m/%d").date()
            except Exception:
                continue
            if d != best:
                continue
            k = float(c.strike_price)
            cp = "C" if "CALL" in str(c.option_right).upper() else "P"
            strikes.setdefault(k, {})[cp] = c
    return best, strikes


def mid(snap):
    b, a = float(getattr(snap, "buy_price", 0) or 0), float(getattr(snap, "sell_price", 0) or 0)
    if b > 0 and a > 0:
        return (a + b) / 2, a - b
    c = float(getattr(snap, "close", 0) or 0)
    return (c, None) if c > 0 else (None, None)


class NoData(Exception):
    """這一分鐘沒有可用資料(快照過舊等)。不算連線失敗,不觸發重登。"""


def snap_age_sec(snap):
    """快照距今幾秒。Shioaji 的 ts 是奈秒,換算後直接就是台北牆上時間。拿不到 ts 回 None(不擋)。"""
    ts = getattr(snap, "ts", None)
    if not ts:
        return None
    wall = datetime.fromtimestamp(ts / 1e9, tz=timezone.utc).replace(tzinfo=None)
    return (now_tpe().replace(tzinfo=None) - wall).total_seconds()


def sample(api, mxf_r1, opt_cache):
    s = api.snapshots([mxf_r1])[0]
    age = snap_age_sec(s)
    if age is not None and age > STALE_SEC:
        raise NoData(f"{mxf_r1.code} 快照已 {age:.0f} 秒沒更新")
    f_mxf, _ = mid(s)
    if not f_mxf:
        return None
    exp, strikes = opt_cache
    ks = sorted(strikes)
    if not ks:
        return None
    atm = min(ks, key=lambda k: abs(k - f_mxf))
    i = ks.index(atm)
    pick = [k for k in ks[max(0, i - 1): i + 2] if "C" in strikes[k] and "P" in strikes[k]]
    contracts = [strikes[k][cp] for k in pick for cp in ("C", "P")]
    snaps = api.snapshots(contracts)
    by = {str(c.code): sn for c, sn in zip(contracts, snaps)}
    fwds, spreads = [], []
    for k in pick:
        cm, cs = mid(by[str(strikes[k]["C"].code)])
        pm, ps = mid(by[str(strikes[k]["P"].code)])
        if cm is None or pm is None:
            continue
        fwds.append(k + cm - pm)
        spreads.append((cs or 0) + (ps or 0))
    if not fwds:
        return None
    f_opt = statistics.median(fwds)
    mxf_exp = datetime.strptime(str(mxf_r1.delivery_date), "%Y/%m/%d").date()
    days = (mxf_exp - exp).days
    carry = f_opt * RATE * days / 365.0
    dev = f_mxf - f_opt - carry
    return {"ts": now_tpe().strftime("%Y-%m-%d %H:%M:%S"), "mxf": round(f_mxf, 1), "mxf_code": str(mxf_r1.code),
            "opt_exp": exp.isoformat(), "f_opt": round(f_opt, 1), "n_strikes": len(fwds),
            "spread_sum": round(statistics.median(spreads), 1), "carry_days": days, "carry": round(carry, 1),
            "dev": round(dev, 1)}


def load_hist(days=20):
    xs = []
    today = now_tpe().date()
    for i in range(days + 3):
        p = os.path.join(OUT_DIR, f"dev_{(today - timedelta(days=i)).strftime('%Y%m%d')}.csv")
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                xs += [float(r["dev"]) for r in csv.DictReader(f) if r.get("dev")]
    return xs


def append(row):
    os.makedirs(OUT_DIR, exist_ok=True)
    p = os.path.join(OUT_DIR, f"dev_{now_tpe().strftime('%Y%m%d')}.csv")
    new = not os.path.exists(p)
    with open(p, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(row))
        if new:
            w.writeheader()
        w.writerow(row)


_last_alert = {}


def maybe_alert(row, dry):
    hist = load_hist()
    z = None
    if len(hist) >= 200:
        mu, sd = statistics.mean(hist), statistics.pstdev(hist)
        z = (row["dev"] - mu) / sd if sd > 0 else 0.0
        row["z20"] = round(z, 2)
    side = "premium" if row["dev"] > 0 else "discount"
    hit = abs(row["dev"]) >= ABS_PTS and (z is None or abs(z) >= Z_TH)
    if not hit:
        return
    last = _last_alert.get(side)
    if last and (time.time() - last) < COOLDOWN * 60:
        return
    _last_alert[side] = time.time()
    zs = f" z20={z:+.1f}" if z is not None else " (z 樣本不足,只用絕對門檻)"
    txt = (f"📐 基差偏離 {row['dev']:+.0f} 點 [{'期貨溢價' if side == 'premium' else '期貨折價'}]{zs}\n"
           f"{row['ts']} {row['mxf_code']}={row['mxf']} 隱含遠期({row['opt_exp']})={row['f_opt']} "
           f"理論持有成本={row['carry']}(到期差 {row['carry_days']} 天)")
    log("ALERT " + txt.replace("\n", " | "))
    if not dry:
        discord(txt)


class Monitor:
    """連線與取樣的狀態機。step(t) 跑一圈,所有時間都由呼叫端傳入,方便離線模擬。"""

    def __init__(self, dry=False):
        self.dry = dry
        self.api = None
        self.session = None          # 目前這條連線是為哪一盤登入的
        self.r1 = None
        self.opt_cache = None
        self.cache_key = None        # (台北日期, 是否過 13:30);變了就重挑合約
        self.holidays = load_holidays()
        self.sample_fail = 0         # 連續取樣失敗次數
        self.attempts = 0            # 自上次成功取樣以來的登入次數(決定退避)
        self.next_login_ts = 0.0     # 這個時間點之前不再登入
        self.login_day = None
        self.logins_today = 0
        self.cap_alerted = False
        self.outage_alerted = False
        self.stopped = False
        self.nodata_logged = 0.0

    def push(self, text):
        log("NOTICE " + text.replace("\n", " | "))
        if not self.dry:
            discord(text)

    def logout(self):
        api, self.api, self.session, self.cache_key = self.api, None, None, None
        if api is not None:
            try:
                api.logout()
            except Exception:
                pass

    def refresh_contracts(self, t):
        self.r1 = near_month_mxf(self.api, t)
        self.opt_cache = nearest_expiry_options(self.api, t)
        self.cache_key = (t.date(), past_1330(t))

    def try_login(self, t, sk):
        ts = t.timestamp()
        if self.login_day != t.date():
            self.login_day, self.logins_today, self.cap_alerted = t.date(), 0, False
        if self.logins_today >= LOGIN_CAP:
            if not self.cap_alerted:
                self.cap_alerted = True
                self.push(f"⚠️ 基差監視器:今日登入已達上限 {LOGIN_CAP} 次,停止重登到明天。請查 ~/basis_monitor/monitor.log")
            return False
        if ts < self.next_login_ts:
            return False
        self.logins_today += 1
        self.attempts += 1
        self.next_login_ts = ts + backoff_sec(self.attempts)
        api = None
        try:
            api = sj.Shioaji()
            api.login(api_key=os.environ["SHIOAJI_API_KEY"], secret_key=os.environ["SHIOAJI_SECRET_KEY"],
                      fetch_contract=True, contracts_timeout=30000)
            self.api, self.session = api, sk
            self.refresh_contracts(t)
        except Exception as e:
            self.api = api          # 讓 logout() 把半開的連線關掉
            self.logout()
            log(f"login fail(今日第 {self.logins_today} 次、連續第 {self.attempts} 次){short_err(e)};"
                f"最快 {backoff_sec(self.attempts)} 秒後再試")
            self.maybe_outage(e)
            return False
        log(f"login ok [{sk}] 今日第 {self.logins_today} 次; mxf={self.r1.code} exp={self.r1.delivery_date}; "
            f"opt_exp={self.opt_cache[0]} strikes={len(self.opt_cache[1])}")
        return True

    def maybe_outage(self, e):
        """連續取樣失敗達 FAIL_ALERT 次,或連續 3 次登入都救不回 → 推一次告警;恢復前不重複。"""
        if self.outage_alerted or not (self.sample_fail >= FAIL_ALERT or self.attempts >= 3):
            return
        self.outage_alerted = True
        nxt = datetime.fromtimestamp(self.next_login_ts, TPE).strftime("%H:%M")
        self.push(f"⚠️ 基差監視器連續失敗:取樣失敗 {self.sample_fail} 次,已登入 {self.attempts} 次仍未恢復\n"
                  f"最後錯誤:{short_err(e)}\n會自動退避重登,下次最快 {nxt}。要停請建 ~/basis_monitor/STOP")

    def on_fail(self, e):
        self.sample_fail += 1
        log(f"sample fail #{self.sample_fail} {short_err(e)}")
        if "Token" in repr(e) or self.sample_fail % FAIL_RELOGIN == 0:
            log("登出,等待重登(受退避與每日上限約束)")
            self.logout()
        self.maybe_outage(e)

    def on_ok(self, row):
        if self.outage_alerted:
            self.outage_alerted = False
            self.push(f"✅ 基差監視器已恢復(中斷期間取樣失敗 {self.sample_fail} 次、登入 {self.attempts} 次)")
        self.sample_fail = 0
        self.attempts = 0
        maybe_alert(row, self.dry)
        append(row)
        log(json.dumps(row, ensure_ascii=False))

    def note_nodata(self, t, why):
        if t.timestamp() - self.nodata_logged >= 600:
            self.nodata_logged = t.timestamp()
            log(f"no data: {why}(不落檔,不算連線失敗)")

    def step(self, t, force=False):
        """跑一圈。回傳要睡的秒數;回 None 表示睡到下一個整分。force=True(--once)不看時段與 STOP 檔。"""
        if not force and os.path.exists(STOP_FILE):
            if not self.stopped:
                self.stopped = True
                log("STOP 檔存在:暫停取樣並登出")
                self.logout()
            return 30
        if self.stopped:
            self.stopped = False
            log("STOP 檔已移除:恢復")
        if self.api is None:
            self.holidays = load_holidays()     # 沒連線時才重讀,颱風假當天補檔可即時生效
        sk = session_key(t, self.holidays) or ("ONCE" if force else None)
        if sk is None:
            if self.api is not None:
                log(f"盤外,登出 [{self.session}]")
                self.logout()
            return 30
        if self.api is not None and self.session != sk:
            self.logout()                       # 換盤就換一條新連線,權杖不跨盤沿用
        if self.api is None and not self.try_login(t, sk):
            return 30
        try:
            if self.cache_key != (t.date(), past_1330(t)):
                self.refresh_contracts(t)
            row = sample(self.api, self.r1, self.opt_cache)
        except NoData as e:
            self.note_nodata(t, str(e))
            return None
        except Exception as e:
            self.on_fail(e)
            return None
        if not row:
            self.note_nodata(t, "快照沒有報價")
            return None
        self.on_ok(row)
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry", action="store_true", help="不推 Discord")
    a = ap.parse_args()
    m = Monitor(dry=a.dry)
    log(f"start pid={os.getpid()} once={a.once} dry={a.dry}")
    try:
        if a.once:
            m.step(now_tpe(), force=True)
            return
        while True:
            try:
                wait = m.step(now_tpe())
            except Exception as e:  # 主迴圈任何意外都不讓行程死掉,也不可因此反覆登入
                frames = "".join(traceback.format_tb(e.__traceback__))[-400:].replace("\n", " / ")
                log(f"loop error {short_err(e)} | {frames}")
                wait = 60
            time.sleep(wait if wait else 60 - time.time() % 60)
    finally:
        m.logout()


if __name__ == "__main__":
    main()

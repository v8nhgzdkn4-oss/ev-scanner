#!/usr/bin/env python3
"""
EV+ scanner v2 – Kambi (Unibet) mot Pinnacle + Betfair, med Telegram-notiser.

Nytt i v2:
  * Logg över alla notifierade spel (bets_log.csv)
  * CLV: Pinnacles odds strax före avspark sparas för varje spel
  * Automatisk rättning + veckorapport i Telegram (måndagar kl 08)
  * Säkrare fair odds: Pinnacle vägs tyngre, tunna/gamla Betfair-marknader och gamla odds ignoreras
  * EV-krav beroende på oddsnivå
  * Kelly-insats (1/4 Kelly) i kronor utifrån bankrullen
  * Felnotiser (⚠️) och valfri separat statuskanal

Kör:  python3 ev_scanner.py --cloud    (schemalagt, cron-job.org var 5:e minut)
      python3 ev_scanner.py --demo     (testnotis med de 3 bästa spelen)
      python3 ev_scanner.py --broad / --lineup / --report / --test
"""
import os, sys, csv, json, math, time, datetime as dt
import requests

# ================= INSTÄLLNINGAR =================
ODDS_API_KEY       = os.getenv("ODDS_API_KEY", "")
TELEGRAM_TOKEN     = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID   = os.getenv("TELEGRAM_CHAT_ID", "")         # EV+-notiser (kommaseparera för flera)
TELEGRAM_STATUS_ID = os.getenv("TELEGRAM_STATUS_CHAT_ID", "")  # valfritt: tysta statusnotiser hit
BOOK               = "unibet_se"                               # Kambi

BANKROLL_KR        = 150_000
KELLY_FRACTION     = 0.25     # 1/4 Kelly
MAX_STAKE_PCT      = 0.015    # max 1,5 % av bankrullen per spel
STAKE_ROUND        = 50       # avrunda insats till närmaste 50 kr

# EV-krav beroende på odds: (max_odds, min_ev)
# Minsta EV per oddsintervall: (max-odds, min-EV)
EV_TIERS_BROAD     = [(2.50, 0.03), (5.00, 0.04), (999, 0.05)]  # breda scanningen 08/13/18
EV_TIERS_LINEUP    = [(999, 0.01)]                               # startelva-scanningen: 1 % på alla odds
EV_TIERS           = EV_TIERS_LINEUP
MIN_EV_PIN         = 0.0      # och aldrig negativt mot Pinnacle ensam
PIN_WEIGHT         = 0.70     # vikt för Pinnacle i fair-sannolikheten (resten Betfair)
MAX_ODDS_AGE_MIN   = 15       # ignorera odds som inte uppdaterats på X minuter

# Schema för --cloud (cron-job.org var 5:e minut)
BROAD_HOURS        = [8, 13, 18]   # bred scan (svensk tid), alla matcher BROAD_DAYS framåt
BROAD_DAYS         = 7
BROAD_MIN_WINDOW   = 5
LINEUP_MIN, LINEUP_MAX = 20, 75    # startelvescan: matcher som börjar om 20–75 min
LINEUP_HOURS       = list(range(7, 24)) + [0, 1]
REPORT_WEEKDAY     = 0             # 0 = måndag, veckorapport vid första breda scannen
STATUS_LINEUP      = True          # statusnotis även när startelvescannen inte hittar något

LOG_FILE   = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bets_log.csv")
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ev_sent.json")

LEAGUES = [
 "soccer_epl","soccer_efl_champ","soccer_england_league1","soccer_england_league2",
 "soccer_spain_la_liga","soccer_spain_segunda_division","soccer_italy_serie_a","soccer_italy_serie_b",
 "soccer_germany_bundesliga","soccer_germany_bundesliga2","soccer_germany_liga3",
 "soccer_france_ligue_one","soccer_france_ligue_two","soccer_netherlands_eredivisie",
 "soccer_portugal_primeira_liga","soccer_belgium_first_div","soccer_turkey_super_league",
 "soccer_greece_super_league","soccer_denmark_superliga","soccer_sweden_allsvenskan",
 "soccer_sweden_superettan","soccer_norway_eliteserien","soccer_poland_ekstraklasa",
 "soccer_austria_bundesliga","soccer_switzerland_superleague","soccer_spl",
 "soccer_finland_veikkausliiga","soccer_league_of_ireland","soccer_china_superleague",
 "soccer_saudi_arabia_pro_league","soccer_japan_j_league","soccer_korea_kleague1",
 "soccer_australia_aleague","soccer_usa_mls","soccer_mexico_ligamx",
 "soccer_brazil_campeonato","soccer_brazil_serie_b","soccer_argentina_primera_division",
 "soccer_chile_campeonato",
 "soccer_uefa_champs_league","soccer_uefa_europa_league","soccer_uefa_europa_conference_league",
 "soccer_conmebol_copa_libertadores","soccer_conmebol_copa_sudamericana",
 "soccer_fa_cup","soccer_england_efl_cup","soccer_england_efl_trophy","soccer_spain_copa_del_rey",
 "soccer_italy_coppa_italia","soccer_germany_dfb_pokal","soccer_france_coupe_de_france",
 "soccer_uefa_nations_league","soccer_fifa_world_cup_qualifiers_europe",
 "soccer_fifa_world_cup_qualifiers_south_america",
]
API = "https://api.the-odds-api.com/v4"
try:
    from zoneinfo import ZoneInfo
    SE = ZoneInfo("Europe/Stockholm")
except Exception:
    SE = dt.timezone(dt.timedelta(hours=1))

# ================= MATTE =================
def power_devig(odds):
    lo, hi = 0.5, 3.0
    for _ in range(80):
        k = (lo + hi) / 2
        s = sum((1 / o) ** k for o in odds)
        lo, hi = (k, hi) if s > 1 else (lo, k)
    return [(1 / o) ** k for o in odds]

def pois_pmf(n, lam): return math.exp(-lam) * lam ** n / math.factorial(n)
def pois_cdf(n, lam): return sum(pois_pmf(i, lam) for i in range(n + 1)) if n >= 0 else 0.0

def ou_ev(lam, line, side, odds):
    def single(l):
        if abs(l - round(l)) < 1e-9:
            L = int(round(l)); p_push = pois_pmf(L, lam); p_under = pois_cdf(L - 1, lam)
            p_over = 1 - p_under - p_push
        else:
            p_under = pois_cdf(int(math.floor(l)), lam); p_over = 1 - p_under; p_push = 0.0
        win = p_over if side == "Over" else p_under
        return win * (odds - 1) - (1 - win - p_push)
    if round((line * 4) % 4) in (1, 3):
        return (single(line - 0.25) + single(line + 0.25)) / 2
    return single(line)

def fit_lambda(line, o_over, o_under):
    p_over, _ = power_devig([o_over, o_under]); fo = 1 / p_over
    lo, hi = 0.2, 8.0
    for _ in range(80):
        lam = (lo + hi) / 2
        if ou_ev(lam, line, "Over", fo) > 0: hi = lam
        else: lo = lam
    return lam

def fair_odds_ou(lam, line, side):
    lo, hi = 1.01, 50.0
    for _ in range(80):
        m = (lo + hi) / 2
        if ou_ev(lam, line, side, m) > 0: hi = m
        else: lo = m
    return m

def min_ev_for(odds, tiers=None):
    tiers = tiers or EV_TIERS
    for mx, ev in tiers:
        if odds <= mx: return ev
    return tiers[-1][1]

def kelly_stake(p, odds):
    """1/4 Kelly i kronor, med tak. p = fair sannolikhet (för O/U: 1/fair odds)."""
    f = (p * odds - 1) / (odds - 1)
    if f <= 0: return 0
    kr = BANKROLL_KR * min(f * KELLY_FRACTION, MAX_STAKE_PCT)
    return int(round(kr / STAKE_ROUND) * STAKE_ROUND)

# ================= API =================
credits_left = None
def get(url, params):
    global credits_left
    r = requests.get(url, params=params, timeout=25)
    if "x-requests-remaining" in r.headers:
        credits_left = r.headers["x-requests-remaining"]
    if r.status_code != 200:
        if r.status_code in (401, 429):
            raise RuntimeError(f"Odds API svarade {r.status_code}: {r.text[:150]}")
        return None
    return r.json()

def parse_time(s): return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))

def fresh(bm, now):
    lu = bm.get("last_update")
    return True if not lu else (now - parse_time(lu)).total_seconds() <= MAX_ODDS_AGE_MIN * 60

def market(bm, key):
    for m in bm.get("markets", []):
        if m["key"] == key: return m
    return None

def h2h(bm):
    m = market(bm, "h2h")
    return {o["name"]: o["price"] for o in m["outcomes"]} if m else None

def totals(bm):
    m = market(bm, "totals")
    if not m: return None
    d = {}
    for o in m["outcomes"]:
        d[o["name"]] = o["price"]; d["point"] = o.get("point")
    return d if "Over" in d and "Under" in d and d.get("point") is not None else None

# ================= SCAN =================
n_matches, checked = 0, []

def scan(start_min=10, end_min=30 * 60, ignore_thresholds=False, tiers=None):
    """Returnerar lista med spel. Uppdaterar även CLV i loggen för matcher som scannas."""
    global n_matches, checked
    n_matches, checked = 0, []
    now = dt.datetime.now(dt.timezone.utc)
    t0, t1 = now + dt.timedelta(minutes=start_min), now + dt.timedelta(minutes=end_min)
    log = load_log(); log_dirty = False
    open_bets = {}
    for r in log:
        if not r.get("pin_close_fair") or r.get("result") == "":
            open_bets.setdefault(r["event_id"], []).append(r)
    picks = []
    for lg in LEAGUES:
        evs = get(f"{API}/sports/{lg}/events", {"apiKey": ODDS_API_KEY})   # gratis
        if not evs or not any(t0 <= parse_time(e["commence_time"]) <= t1 for e in evs):
            continue
        data = get(f"{API}/sports/{lg}/odds", {"apiKey": ODDS_API_KEY, "markets": "h2h,totals",
                   "oddsFormat": "decimal", "bookmakers": f"pinnacle,betfair_ex_eu,{BOOK}"})
        if not data: continue
        for e in data:
            ko = parse_time(e["commence_time"])
            if not (t0 <= ko <= t1): continue
            n_matches += 1
            bms = {b["key"]: b for b in e.get("bookmakers", [])}
            mins = int((ko - now).total_seconds() // 60)
            ok = "pinnacle" in bms and BOOK in bms and fresh(bms["pinnacle"], now) and fresh(bms[BOOK], now)
            checked.append(f"{e['home_team']} – {e['away_team']} ({mins} min)" + ("" if ok else " (saknar/gamla odds)"))
            if not ok: continue
            home, away = e["home_team"], e["away_team"]
            names, labels = [home, "Draw", away], ["1", "X", "2"]
            pin, ub = h2h(bms["pinnacle"]), h2h(bms[BOOK])
            fp = None
            # ---------- 1X2 ----------
            if pin and ub and all(n in pin for n in names) and all(n in ub for n in names):
                P = [pin[n] for n in names]; U = [ub[n] for n in names]
                fp = power_devig(P)
                fb, B = None, None
                if "betfair_ex_eu" in bms and fresh(bms["betfair_ex_eu"], now):
                    bf = h2h(bms["betfair_ex_eu"])
                    if bf and all(n in bf for n in names):
                        B = [bf[n] for n in names]
                        over = sum(1 / o for o in B)
                        # likvid marknad: liten marginal och rimligt nära Pinnacle
                        if 0.985 <= over <= 1.04 and all(abs(b / p - 1) < 0.25 for b, p in zip(B, P)):
                            fb = power_devig(B)
                f = [PIN_WEIGHT * a + (1 - PIN_WEIGHT) * b for a, b in zip(fp, fb)] if fb else fp
                for i in range(3):
                    ev, ev_pin = U[i] * f[i] - 1, U[i] * fp[i] - 1
                    if ignore_thresholds or (ev >= min_ev_for(U[i], tiers) and ev_pin >= MIN_EV_PIN):
                        picks.append(dict(event_id=e["id"], lg=lg, home=home, away=away, ko=ko,
                            market="h2h", bet=labels[i], line="", odds=U[i], p=f[i], fair=1 / f[i],
                            ev=ev, ev_pin=ev_pin, ev_bf=(U[i] * fb[i] - 1) if fb else None,
                            pin_odds=P[i], bf_odds=B[i] if B else None, bf_used=bool(fb), mins=mins))
            # ---------- Över/under ----------
            pt, ut = totals(bms["pinnacle"]), totals(bms[BOOK])
            lam = fit_lambda(pt["point"], pt["Over"], pt["Under"]) if pt else None
            if lam and ut:
                for side in ("Over", "Under"):
                    ev = ou_ev(lam, ut["point"], side, ut[side])
                    if ignore_thresholds or ev >= min_ev_for(ut[side], tiers):
                        fo = fair_odds_ou(lam, ut["point"], side)
                        picks.append(dict(event_id=e["id"], lg=lg, home=home, away=away, ko=ko,
                            market="totals", bet=f"{'Över' if side == 'Over' else 'Under'} {ut['point']}",
                            line=ut["point"], odds=ut[side], p=1 / fo, fair=fo, ev=ev, ev_pin=ev, ev_bf=None,
                            pin_odds=f"{pt['point']} {pt['Over']}/{pt['Under']}", bf_odds=None,
                            bf_used=False, mins=mins))
            # ---------- CLV: uppdatera loggade spel för denna match ----------
            for r in open_bets.get(e["id"], []):
                close = None
                if r["market"] == "h2h" and fp:
                    close = 1 / fp[labels.index(r["bet"])]
                elif r["market"] == "totals" and lam:
                    side = "Over" if r["bet"].startswith("Över") else "Under"
                    close = fair_odds_ou(lam, float(r["line"]), side)
                if close:
                    r["pin_close_fair"] = f"{close:.3f}"
                    r["clv"] = f"{float(r['odds']) / close - 1:.4f}"
                    log_dirty = True
    if log_dirty: save_log(log)
    return picks

# ================= LOGG / RÄTTNING / RAPPORT =================
LOG_FIELDS = ["logged_at", "event_id", "league", "match", "home", "away", "kickoff", "market", "bet",
              "line", "odds", "fair", "ev", "ev_pin", "pin_odds", "stake_kr", "pin_close_fair", "clv",
              "score", "result", "profit_kr"]

def load_log():
    try:
        with open(LOG_FILE, newline="", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))
    except FileNotFoundError:
        return []

def save_log(rows):
    with open(LOG_FILE, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=LOG_FIELDS); w.writeheader()
        for r in rows: w.writerow({k: r.get(k, "") for k in LOG_FIELDS})

def log_picks(picks):
    rows = load_log()
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    for p in picks:
        rows.append(dict(logged_at=now, event_id=p["event_id"], league=p["lg"],
            match=f"{p['home']} – {p['away']}", home=p["home"], away=p["away"],
            kickoff=p["ko"].isoformat(), market=p["market"], bet=p["bet"], line=p["line"],
            odds=p["odds"], fair=f"{p['fair']:.3f}", ev=f"{p['ev']:.4f}", ev_pin=f"{p['ev_pin']:.4f}",
            pin_odds=p["pin_odds"], stake_kr=p["stake"]))
    save_log(rows)

def grade(r, hs, as_):
    """Returnerar (resultat, vinstfaktor) där vinstfaktor * insats = vinst."""
    odds = float(r["odds"])
    if r["market"] == "h2h":
        out = "1" if hs > as_ else "2" if hs < as_ else "X"
        return ("W", odds - 1) if r["bet"] == out else ("L", -1.0)
    goals, line = hs + as_, float(r["line"])
    over = r["bet"].startswith("Över")
    def single(l):
        if abs(goals - l) < 1e-9: return 0.0
        win = goals > l if over else goals < l
        return (odds - 1) if win else -1.0
    if round((line * 4) % 4) in (1, 3):
        res = (single(line - 0.25) + single(line + 0.25)) / 2
    else:
        res = single(line)
    tag = "W" if res > 0 else "L" if res < 0 else "P"
    if 0 < res < odds - 1: tag = "HW"
    if -1 < res < 0: tag = "HL"
    return tag, res

def settle():
    """Rättar avgjorda spel med The Odds API /scores (2 krediter per liga)."""
    rows = load_log()
    now = dt.datetime.now(dt.timezone.utc)
    pending = [r for r in rows if not r.get("result") and parse_time(r["kickoff"]) < now - dt.timedelta(hours=2.5)]
    if not pending: return 0
    n = 0
    for lg in sorted({r["league"] for r in pending}):
        sc = get(f"{API}/sports/{lg}/scores", {"apiKey": ODDS_API_KEY, "daysFrom": 3}) or []
        res = {}
        for g in sc:
            if g.get("completed") and g.get("scores"):
                s = {x["name"]: int(x["score"]) for x in g["scores"]}
                res[g["id"]] = (s.get(g["home_team"]), s.get(g["away_team"]))
        for r in pending:
            if r["league"] == lg and r["event_id"] in res and None not in res[r["event_id"]]:
                hs, as_ = res[r["event_id"]]
                tag, fac = grade(r, hs, as_)
                r["score"], r["result"] = f"{hs}-{as_}", tag
                r["profit_kr"] = f"{fac * float(r['stake_kr'] or 0):.0f}"
                n += 1
    save_log(rows)
    return n

def report(days=7):
    rows = [r for r in load_log() if r.get("result")]
    now = dt.datetime.now(dt.timezone.utc)
    def summary(rs, label):
        if not rs: return f"<b>{label}:</b> inga avgjorda spel"
        stake = sum(float(r["stake_kr"] or 0) for r in rs)
        prof = sum(float(r["profit_kr"] or 0) for r in rs)
        wins = sum(r["result"] in ("W", "HW") for r in rs)
        exp = sum(float(r["ev"]) * float(r["stake_kr"] or 0) for r in rs)
        clvs = [float(r["clv"]) for r in rs if r.get("clv")]
        clv = (f"CLV snitt {sum(clvs)/len(clvs)*100:+.1f}% · slog stängning {sum(c > 0 for c in clvs)}/{len(clvs)}"
               if clvs else "CLV: –")
        roi = prof / stake * 100 if stake else 0
        return (f"<b>{label}:</b> {len(rs)} spel · {wins} vinster\n"
                f"Netto <b>{prof:+,.0f} kr</b> · ROI {roi:+.1f}% · förväntat {exp:+,.0f} kr\n{clv}").replace(",", " ")
    week = [r for r in rows if parse_time(r["kickoff"]) > now - dt.timedelta(days=days)]
    return "📊 <b>Rapport</b>\n\n" + summary(week, f"Senaste {days} dagarna") + "\n\n" + summary(rows, "Totalt")

# ================= TELEGRAM =================
def telegram(text, status=False):
    ids = TELEGRAM_STATUS_ID if (status and TELEGRAM_STATUS_ID) else TELEGRAM_CHAT_ID
    if not TELEGRAM_TOKEN or not ids:
        print(text); return True
    ok = True
    for cid in [c.strip() for c in str(ids).split(",") if c.strip()]:
        r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                          data={"chat_id": cid, "text": text, "parse_mode": "HTML",
                                "disable_web_page_preview": "true",
                                "disable_notification": "true" if status else "false"}, timeout=20)
        if r.status_code != 200:
            ok = False; print("Telegram-fel:", cid, r.status_code, r.text)
    return ok

def telegram_blocks(head, blocks, limit=3800):
    ok, msg, part = True, head, 1
    for b in blocks:
        if len(msg) + len(b) + 2 > limit:
            ok = bool(telegram(msg)) and ok; part += 1; msg = f"{head} (forts. {part})"
        msg += "\n\n" + b
    return bool(telegram(msg)) and ok

def fmt(p):
    ko = p["ko"].astimezone(SE).strftime("%d/%m %H:%M")
    if 0 < p["mins"] <= 120: ko += f" · ⏱ {p['mins']} min"
    pin = f"{p['pin_odds']:.2f}" if isinstance(p["pin_odds"], (int, float)) else p["pin_odds"]
    bf = f"{p['bf_odds']:.2f}" if p.get("bf_odds") else "–"
    if p.get("bf_odds") and not p.get("bf_used"): bf += " (ej använd)"
    stake = f" · <b>{p['stake']:,} kr</b>".replace(",", " ") if p.get("stake") else ""
    return (f"⚽ <b>{p['home']} – {p['away']}</b> · {ko}\n"
            f"{p['bet']} · Kambi <b>{p['odds']:.2f}</b> · <b>EV {p['ev']*100:+.1f}%</b>{stake}\n"
            f"Pin {pin} · BF {bf} · fair {p['fair']:.2f}")

# ================= KÖRNING =================
def load_state():
    try: return json.load(open(STATE_FILE))
    except Exception: return {}

def run_once(mode="normal"):
    if mode == "broad":   picks = scan(10, BROAD_DAYS * 24 * 60, tiers=EV_TIERS_BROAD)
    elif mode == "lineup": picks = scan(LINEUP_MIN, LINEUP_MAX, tiers=EV_TIERS_LINEUP)
    else:                 picks = scan()
    for p in picks: p["stake"] = kelly_stake(p["p"], p["odds"])
    state = load_state(); new = []
    for p in sorted(picks, key=lambda x: (x["ko"], -x["ev"])):
        key = f"{p['event_id']}|{p['bet']}"
        old = state.get(key)
        if old is None or p["odds"] > old[0] + 1e-9 or p["ev"] >= old[2] + 0.02:
            new.append(p)
    stamp = dt.datetime.now(SE).strftime("%H:%M")
    label = {"broad": "Bred scan", "lineup": "Startelvescan"}.get(mode, "Scan")
    cr = f" · credits {credits_left}" if credits_left else ""
    if new:
        head = "🔔 <b>EV+</b>" + (" ⏱ <b>startelvor</b>" if mode == "lineup" else f" · {label} {stamp} · {len(new)} spel")
        if telegram_blocks(head, [fmt(p) for p in new]):
            first = [p for p in new if f"{p['event_id']}|{p['bet']}" not in state]
            log_picks(first)   # logga bara första notisen per spel
            for p in new:
                state[f"{p['event_id']}|{p['bet']}"] = [p["odds"], time.time(), p["ev"]]
    elif mode == "lineup" and STATUS_LINEUP and n_matches > 0:
        telegram(f"✅ {label} {stamp} – inga EV+{cr}\n" + "\n".join("• " + c for c in checked[:15]), status=True)
    elif mode != "lineup":
        telegram(f"✅ {label} {stamp} – inga nya EV+ ({n_matches} matcher){cr}", status=True)
    state = {k: v for k, v in state.items() if time.time() - v[1] < 10 * 86400}
    json.dump(state, open(STATE_FILE, "w"))
    print(f"[{stamp}] {label}: {n_matches} matcher, {len(picks)} spel, {len(new)} nya. Credits {credits_left}")

def demo():
    picks = sorted(scan(10, 30 * 60, ignore_thresholds=True), key=lambda x: -x["ev"])[:3]
    for p in picks: p["stake"] = kelly_stake(p["p"], p["odds"])
    telegram("🧪 <b>TEST</b> (de 3 bästa just nu – inte nödvändigtvis EV+)\n\n" + "\n\n".join(fmt(p) for p in picks)
             if picks else "🧪 TEST: inga matcher med odds just nu.")

if __name__ == "__main__":
    a = sys.argv
    try:
        if "--test" in a:   telegram("✅ EV-scannern är kopplad till Telegram!")
        elif "--demo" in a: demo()
        elif "--broad" in a: run_once("broad")
        elif "--lineup" in a: run_once("lineup")
        elif "--report" in a:
            settle(); telegram(report())
        elif "--cloud" in a:
            now = dt.datetime.now(SE); h, m = now.hour, now.minute
            if h in BROAD_HOURS and m < BROAD_MIN_WINDOW:
                if h == BROAD_HOURS[0]:
                    n = settle()
                    if now.weekday() == REPORT_WEEKDAY:
                        telegram(report())
                    elif n:
                        print(f"Rättade {n} spel.")
                run_once("broad")
                if credits_left and int(float(credits_left)) < 1000:
                    telegram(f"⚠️ Bara {credits_left} krediter kvar hos The Odds API.")
            elif h in LINEUP_HOURS:
                run_once("lineup")
            else:
                print(f"{now:%H:%M} utanför schemat.")
        else:
            run_once()
    except Exception as ex:
        telegram(f"⚠️ EV-scannern fick ett fel: {type(ex).__name__}: {str(ex)[:300]}")
        raise

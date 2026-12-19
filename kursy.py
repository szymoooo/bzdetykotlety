#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
KURSY v1.0  -  kursy 1H rożnych z Superbet dla meczów z tabeli Supabase `matches`
--------------------------------------------------------------------------------
Tryby:
  python3 kursy.py rano        raz dziennie (np. 09:00): dopasowuje dzisiejsze wiersze
                               z `matches` do meczów Superbet (zapis sb_event_id, sb_url,
                               kickoff) i zapisuje kurs_1
  python3 kursy.py obserwuj    co ok. 10 min z Harmonogramu zadań: bez przeglądarki,
                               tylko zapytania do API dla wierszy z sb_event_id:
                                 kurs_2 = 35-180 min przed meczem
                                 kurs_3 = 0-30 min przed meczem (zamknięcie)
  python3 kursy.py raport      CLV (kurs_1 vs kurs_3) i trafność z ostatnich dni
  python3 kursy.py test        tylko sprawdza, czy Superbet odpowiada (bez Supabase)

Opcje:  --data RRRR-MM-DD   (domyślnie dzisiaj)    --dni N   (raport, domyślnie 30)

Zmienne środowiskowe:
  SUPABASE_KEY   klucz service_role (WYMAGANY, nigdy nie wpisuj go do pliku)
  SUPABASE_URL   opcjonalnie, domyślnie projekt "Analiza typow"

Kurs dotyczy typu z kolumny `type` danego wiersza (jeden wiersz = jeden rynek):
  "Over 3.5 HT"  -> kurs na Powyżej 3.5 rożnych w 1. połowie  (kurs_rynek = O3.5)
  "Under 5.5 HT" -> kurs na Poniżej 5.5 rożnych w 1. połowie  (kurs_rynek = U5.5)
Kolumna `kurs_rynek` zapisuje, którego rynku dotyczą kurs_1..3. Jeśli ten sam mecz ma
dwa wiersze (np. Over 3.5 i Under 5.5), każdy dostaje własne kursy.
Oprócz tego każde pobranie zapisuje w kolumnie `kursy_json` kursy WSZYSTKICH linii
(3.5 / 4.5 / 5.5, Under i Over), pod kluczami "1", "2", "3". Poprzednie pobrania
nie są nadpisywane. Służy to do analizy ruchu całego rynku.
Wiersze z type "?" lub nierozpoznaną linią są pomijane.
"""

import argparse
import difflib
import json
import os
import re
import sys
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Warsaw")
except Exception:  # starszy Python / brak bazy stref
    TZ = datetime.now().astimezone().tzinfo


# ============================================================
# KONFIG
# ============================================================

SUPABASE_URL = os.environ.get(
    "SUPABASE_URL", "https://fhxemxbrnihvazqybfir.supabase.co"
).rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
TABLE = "matches"

FOOTBALL_URL = "https://superbet.pl/zaklady-bukmacherskie/pilka-nozna"
OFFER = "https://production-superbet-offer-pl.freetls.fastly.net/v2/pl-PL/events/{id}"
TARGET_ID = 878
TARGET_NAME = "1. połowa - liczba rzutów rożnych"
LINES = ("3.5", "4.5", "5.5")

HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "pl-PL,pl;q=0.9,en;q=0.8",
}

API_SLEEP = 1.2            # przerwa między zapytaniami do Superbet (sek.)
MAX_SCROLLS = 400
STABLE_ROUNDS_TO_STOP = 12
SWEEP_VIEWPORT_FRACTION = 0.85
SWEEP_WAIT = 0.35

# okna czasowe (minuty do rozpoczęcia meczu)
KURS3_MAX_MIN = 30
KURS2_MIN_MIN = 35
KURS2_MAX_MIN = 180

LOG_FILE = Path(__file__).with_name("kursy.log")
# KURSY_QUIET=1 -> w logach zamiast nazw meczów tylko id wierszy (publiczne repo / GitHub Actions)
QUIET = os.environ.get("KURSY_QUIET") == "1"


def nm(r):
    return f"id{r['id']}" if QUIET else "'" + str(r.get("match")) + "'"


# ============================================================
# NARZĘDZIA
# ============================================================

def log(msg):
    line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}  {msg}"
    try:
        print(line)
    except Exception:
        print(line.encode("ascii", "replace").decode())
    try:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def norm(s):
    s = "".join(
        c for c in unicodedata.normalize("NFKD", s or "")
        if not unicodedata.combining(c)
    )
    s = s.lower().replace("ł", "l").replace("ø", "o")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def now_utc():
    return datetime.now(timezone.utc)


def parse_dt(s):
    if not s:
        return None
    s = s.replace("Z", "+00:00")
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d


# ============================================================
# TYP / NAZWY / GODZINA
# ============================================================

TYPE_RE = re.compile(r"(over|under)\s*(\d+(?:[.,]\d+)?)", re.I)


def parse_type(t):
    """'Over 3.5 HT' -> ('O', '3.5'); nierozpoznane -> None."""
    m = TYPE_RE.search(t or "")
    if not m:
        return None
    side = "O" if m.group(1).lower() == "over" else "U"
    line = m.group(2).replace(",", ".")
    if line not in LINES:
        return None
    return side, line


def split_match(s):
    """'Atletico vs FK Bodo - Glimt' -> ('Atletico', 'FK Bodo - Glimt')."""
    s = (s or "").strip()
    if re.search(r"\svs\.?\s", s, re.I):
        parts = re.split(r"\s+vs\.?\s+", s, maxsplit=1, flags=re.I)
    else:
        parts = re.split(r"\s+-\s+", s, maxsplit=1)
    if len(parts) != 2:
        return None
    h, a = parts[0].strip(), parts[1].strip()
    return (h, a) if h and a else None


def parse_kickoff(row_text, today):
    """Z tekstu karty Superbet ('dzisiaj, 21:00') -> datetime UTC albo None."""
    m = re.search(r"(dzisiaj|jutro),?\s*(\d{1,2}):(\d{2})", (row_text or "").lower())
    if not m:
        return None
    day = today + timedelta(days=1 if m.group(1) == "jutro" else 0)
    local = datetime(day.year, day.month, day.day,
                     int(m.group(2)), int(m.group(3)), tzinfo=TZ)
    return local.astimezone(timezone.utc)


# Nazwy, które Superbet zapisuje inaczej niż Twoja tabela (po norm()). Dopisuj własne.
ALIASES = {
    "red star belgrade": "crvena zvezda",
    "paphos": "pafos",
}


def _sim(a, b):
    na, nb = norm(a), norm(b)
    na, nb = ALIASES.get(na, na), ALIASES.get(nb, nb)
    if not na or not nb:
        return 0.0
    r = difflib.SequenceMatcher(None, na, nb).ratio()
    ta, tb = set(na.split()), set(nb.split())
    if ta and tb and (ta <= tb or tb <= ta):
        r = max(r, 0.9)
    return r


# Oznaczenia drużyn młodzieżowych / kobiecych / rezerw. Mecz pasuje tylko wtedy,
# gdy oba zapisy mają TAKI SAM zestaw oznaczeń (żeby "Amed - Göztepe" nie trafiło
# na "Amed U19 - Göztepe U19").
YOUTH_TOKENS = {"u16", "u17", "u18", "u19", "u20", "u21", "u23", "k", "w",
                "women", "ii", "b", "res", "reserves", "youth"}


# rezerwy bywają zapisane różnie: "Real Sociedad II" w bazie, "Real Sociedad B" w Superbet
_RESERVE = {"ii": "rez", "b": "rez", "res": "rez", "reserves": "rez"}


def _flags(*names):
    out = set()
    for n in names:
        for t in set(norm(n).split()) & YOUTH_TOKENS:
            out.add(_RESERVE.get(t, t))
    return out


def best_match(home, away, events, used):
    """Najlepszy mecz Superbet dla pary nazw. Kolejność drużyn nie ma znaczenia
    (kurs na sumę rożnych jest symetryczny). Zwraca (event, score) albo (None, info)."""
    scored = []
    want = _flags(home, away)
    for ev in events:
        if ev["event_id"] in used:
            continue
        if _flags(ev["home"], ev["away"]) != want:
            continue
        s1 =(_sim(home, ev["home"]), _sim(away, ev["away"]))
        s2 = (_sim(home, ev["away"]), _sim(away, ev["home"]))
        s = max(s1, s2, key=lambda x: x[0] + x[1])
        scored.append((s[0] + s[1], min(s), ev))
    scored.sort(key=lambda x: -x[0])
    if not scored:
        return None, "brak wolnych meczów"
    top = scored[0]
    if top[0] < 1.3 or top[1] < 0.55:
        return None, f"najlepszy {top[2]['home']} - {top[2]['away']} (wynik {top[0]:.2f})"
    if len(scored) > 1 and top[0] - scored[1][0] < 0.05:
        return None, "niejednoznaczne"
    return top[2], top[0]


def due_field(row, mins):
    """Którą kolumnę z kursem uzupełnić teraz (albo None)."""
    if mins <= 0:
        return None
    if mins <= KURS3_MAX_MIN and row.get("kurs_3") is None:
        return "kurs_3"
    if mins > KURS2_MAX_MIN and row.get("kurs_1") is None:
        return "kurs_1"
    if KURS2_MIN_MIN < mins <= KURS2_MAX_MIN and row.get("kurs_2") is None:
        return "kurs_2"
    return None


# ============================================================
# SUPABASE (REST przez urllib, bez dodatkowych bibliotek)
# ============================================================

def sb(method, params=None, body=None):
    if not SUPABASE_KEY:
        raise RuntimeError("Brak zmiennej środowiskowej SUPABASE_KEY.")
    url = f"{SUPABASE_URL}/rest/v1/{TABLE}"
    if params:
        url += "?" + urlencode(params)
    headers = {
        "apikey": SUPABASE_KEY,
        "Content-Type": "application/json",
    }
    if SUPABASE_KEY.startswith("eyJ"):  # klucz JWT (legacy service_role)
        headers["Authorization"] = f"Bearer {SUPABASE_KEY}"
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Prefer"] = "return=minimal"
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=30) as r:
            raw = r.read().decode("utf-8")
            return json.loads(raw) if raw else None
    except HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"Supabase HTTP {e.code}: {detail}")


COLS = ("id,date,match,type,verified,result,kickoff,sb_event_id,sb_url,kurs_rynek,"
        "kurs_1,kurs_1_at,kurs_2,kurs_2_at,kurs_3,kurs_3_at,kursy_json")


def fetch_rows(day):
    return sb("GET", {"date": f"eq.{day}", "select": COLS, "order": "id.asc"}) or []


def patch_row(row_id, fields):
    sb("PATCH", {"id": f"eq.{row_id}"}, fields)


# ============================================================
# SUPERBET: API
# ============================================================

def get_json(url, attempts=3):
    last = None
    for attempt in range(1, attempts + 1):
        try:
            req = Request(url, headers=HEADERS)
            with urlopen(req, timeout=25) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last = e
            if attempt < attempts:
                time.sleep(0.8 * attempt)
    raise last


def walk(x):
    if isinstance(x, dict):
        yield x
        for v in x.values():
            yield from walk(v)
    elif isinstance(x, list):
        for v in x:
            yield from walk(v)


def price(x):
    try:
        return float(str(x).rstrip(".").replace(",", "."))
    except Exception:
        return None


def odds_from_offer(o):
    z = {}
    for d in walk(o):
        if not isinstance(d, dict):
            continue
        if (d.get("marketId") != TARGET_ID
                and d.get("marketName") != TARGET_NAME):
            continue
        ln = d.get("specialBetValue")
        if ln is None:
            ln = (d.get("specifiers") or {}).get("total")
        ln = str(ln)
        if ln not in LINES:
            continue
        n = norm(str(d.get("name", "")))
        pr = price(d.get("price"))
        side = ("U" if ("ponizej" in n or "under" in n)
                else "O" if ("powyzej" in n or "over" in n)
                else None)
        if side and pr is not None:
            z.setdefault(ln, {})[side] = pr
    return z


def fetch_all(eid):
    """Wszystkie kursy 1H rożnych: {'3.5': {'U': x, 'O': y}, '4.5': {...}, '5.5': {...}}."""
    return odds_from_offer(get_json(OFFER.format(id=eid)))


def pick(oo, side, line):
    """Kurs dla jednego rynku z wyniku fetch_all (albo None, gdy brak / nieprawdopodobny)."""
    k = (oo or {}).get(line, {}).get(side)
    if k is None or not (1.01 <= k <= 100):
        return None
    return round(k, 2)


def add_snapshot(existing, n, oo):
    """Dopisuje pobranie nr n (1/2/3) do kursy_json, nie kasując poprzednich."""
    d = dict(existing) if isinstance(existing, dict) else {}
    d[str(n)] = {"at": now_utc().isoformat(), "linie": oo}
    return d


# ============================================================
# SUPERBET: DISCOVERY (Selenium, tylko w trybie "rano")
# ============================================================

def _find_chrome():
    for p in (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        "/usr/bin/google-chrome",
    ):
        if Path(p).exists():
            return p
    return None


def create_driver():
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    o = Options()
    chrome = _find_chrome()
    if chrome:
        o.binary_location = chrome
    o.add_argument("--headless=new")
    o.add_argument("--window-size=1600,1200")
    o.add_argument("--lang=pl-PL")
    o.add_argument("--disable-notifications")
    o.add_argument("--disable-gpu")
    o.add_argument("--no-sandbox")
    o.add_argument("--disable-dev-shm-usage")
    d = webdriver.Chrome(options=o)
    try:  # godziny meczów zawsze w czasie polskim (serwery GitHuba mają UTC)
        d.execute_cdp_cmd("Emulation.setTimezoneOverride",
                          {"timezoneId": "Europe/Warsaw"})
    except Exception:
        pass
    return d


def clear_cookie_overlay(d):
    from selenium.webdriver.common.by import By
    for sel in ("#onetrust-accept-btn-handler",
                "button[aria-label*='Akcept']",
                "button[aria-label*='Accept']"):
        try:
            for el in d.find_elements(By.CSS_SELECTOR, sel):
                if el.is_displayed():
                    d.execute_script("arguments[0].click();", el)
                    time.sleep(0.35)
                    return
        except Exception:
            pass
    try:
        d.execute_script("""
            ['#onetrust-banner-sdk','.onetrust-pc-dark-filter','.ot-sdk-container']
              .forEach(s => document.querySelectorAll(s).forEach(e => e.remove()));
            document.documentElement.style.overflow = 'auto';
            document.body.style.overflow = 'auto';
        """)
    except Exception:
        pass


def click_today_filter(d):
    from selenium.webdriver.common.by import By
    for xp in ("//*[self::button or self::a][normalize-space()='Dziś']",
               "//*[self::button or self::a][normalize-space()='Dzisiaj']",
               "//*[self::button or self::a][contains(normalize-space(),'Dzisiaj')]"):
        try:
            for el in d.find_elements(By.XPATH, xp):
                if el.is_displayed():
                    d.execute_script("arguments[0].click();", el)
                    time.sleep(1.2)
                    return True
        except Exception:
            pass
    return False


def event_id_from_url(url):
    if not url:
        return None
    clean = url.split("?", 1)[0].rstrip("/")
    m = re.search(r"-(\d+)$", clean)
    return m.group(1) if m else None


def collect_visible_events(d):
    from selenium.webdriver.common.by import By
    events = {}
    try:
        rows = d.find_elements(By.CSS_SELECTOR, ".e2e-event-row-container")
    except Exception:
        return events
    for row in rows:
        try:
            home = row.find_element(By.CSS_SELECTOR, ".e2e-event-team1-name").text.strip()
            away = row.find_element(By.CSS_SELECTOR, ".e2e-event-team2-name").text.strip()
            url = row.find_element(By.CSS_SELECTOR, "a.e2e-event-row").get_attribute("href")
            eid = event_id_from_url(url)
            if not eid:
                continue
            txt = row.text.strip()
            n = norm(txt)
            events[eid] = {
                "event_id": str(eid), "home": home, "away": away,
                "url": url, "row_text": txt,
                "is_today": ("dzisiaj" in n) or ("dzis" in n),
                "is_tomorrow": "jutro" in n,
                "is_live": (" live " in f" {n} ") or ("na zywo" in n),
            }
        except Exception:
            continue
    return events


def discover_today_events():
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.common.by import By

    log("Discovery: otwieram Superbet...")
    d = create_driver()
    all_events = {}
    try:
        d.get(FOOTBALL_URL)
        time.sleep(3.0)
        clear_cookie_overlay(d)
        time.sleep(0.6)
        clear_cookie_overlay(d)
        try:
            WebDriverWait(d, 20).until(lambda x: len(
                x.find_elements(By.CSS_SELECTOR, ".e2e-event-row-container")) > 0)
        except Exception:
            raise RuntimeError("Brak kart meczów na stronie Superbet.")

        click_today_filter(d)
        time.sleep(1.2)
        clear_cookie_overlay(d)

        d.execute_script("window.scrollTo(0, 0);")
        time.sleep(0.6)
        vh = int(d.execute_script("return window.innerHeight || 0;") or 1000)
        step_px = max(400, int(vh * SWEEP_VIEWPORT_FRACTION))
        step, stable, last_h = 0, 0, 0
        while step < MAX_SCROLLS and stable < STABLE_ROUNDS_TO_STOP:
            step += 1
            before = len(all_events)
            all_events.update(collect_visible_events(d))
            ph = int(d.execute_script(
                "return Math.max(document.body.scrollHeight,"
                "document.documentElement.scrollHeight);") or 0)
            grew = ph > last_h + 50
            last_h = max(last_h, ph)
            stable = 0 if (len(all_events) > before or grew) else stable + 1
            d.execute_script(f"window.scrollBy(0, {step_px});")
            time.sleep(SWEEP_WAIT)
    finally:
        try:
            d.quit()
        except Exception:
            pass

    observed = list(all_events.values())
    today = [e for e in observed if e["is_today"]]
    if not today:
        today = [e for e in observed if not e["is_tomorrow"]]
    events = [e for e in today if not e["is_live"]]
    log(f"Discovery: kart {len(observed)}, dzisiaj (bez live) {len(events)}")
    return events


# ============================================================
# TRYBY
# ============================================================

def tryb_rano(day):
    rows = fetch_rows(day)
    todo = [r for r in rows
            if not r.get("sb_event_id") and not r.get("verified")
            and parse_type(r.get("type")) and split_match(r.get("match"))]
    log(f"RANO {day}: wierszy w bazie {len(rows)}, do dopasowania {len(todo)}")
    if not todo:
        return
    if day != date.today():
        log("Uwaga: tryb 'rano' dopasowuje tylko mecze z dzisiejszej listy Superbet.")

    events = discover_today_events()
    used = {r["sb_event_id"] for r in rows if r.get("sb_event_id")}
    cache = {}
    ok = miss = 0

    for r in todo:
        h, a = split_match(r["match"])
        key = (norm(h), norm(a))
        ev = cache.get(key)
        if ev is None:
            ev, info = best_match(h, a, events, used)
            if ev is None:
                log(f"  BRAK dopasowania: id={r['id']} {nm(r)}" + ("" if QUIET else f" ({info})"))
                miss += 1
                continue
            cache[key] = ev
            used.add(ev["event_id"])

        side, line = parse_type(r["type"])
        kick = parse_kickoff(ev.get("row_text"), date.today())
        patch = {"sb_event_id": ev["event_id"], "sb_url": ev["url"],
                 "kurs_rynek": f"{side}{line}"}
        if kick:
            patch["kickoff"] = kick.isoformat()

        if kick is None or now_utc() < kick:
            try:
                oo = fetch_all(ev["event_id"])
            except Exception as e:
                oo = {}
                log(f"  blad API id={r['id']}: {type(e).__name__}: {e}")
            time.sleep(API_SLEEP)
            k = pick(oo, side, line)
            if k is not None:
                patch["kurs_1"] = k
                patch["kurs_1_at"] = now_utc().isoformat()
                patch["kursy_json"] = add_snapshot(r.get("kursy_json"), 1, oo)

        patch_row(r["id"], patch)
        ok += 1
        log(f"  OK id={r['id']} {nm(r)}" + ("" if QUIET else f" = {ev['home']} - {ev['away']}") + " "
            f"| {r['type']} kurs_1={patch.get('kurs_1')} "
            f"start={kick.astimezone(TZ).strftime('%H:%M') if kick else '?'}")

    log(f"RANO gotowe: dopasowane {ok}, bez dopasowania {miss}")


def tryb_obserwuj(day):
    rows = fetch_rows(day)
    now = now_utc()
    done = 0
    for r in rows:
        if r.get("verified") or not r.get("sb_event_id"):
            continue
        parsed = parse_type(r.get("type"))
        kick = parse_dt(r.get("kickoff"))
        if not parsed or not kick:
            continue
        mins = (kick - now).total_seconds() / 60
        field = due_field(r, mins)
        if not field:
            continue
        side, line = parsed
        rynek = f"{side}{line}"
        if r.get("kurs_rynek") and r["kurs_rynek"] != rynek:
            log(f"  POMINIETO id={r['id']} {nm(r)}: typ zmieniony "
                f"({r['kurs_rynek']} -> {rynek}), kursy z innego rynku")
            continue
        try:
            oo = fetch_all(r["sb_event_id"])
        except Exception as e:
            log(f"  blad API id={r['id']}: {type(e).__name__}: {e}")
            oo = {}
        time.sleep(API_SLEEP)
        k = pick(oo, side, line)
        if k is None:
            log(f"  brak kursu id={r['id']} {nm(r)} ({field})")
            continue
        patch_row(r["id"], {
            field: k,
            f"{field}_at": now_utc().isoformat(),
            "kursy_json": add_snapshot(r.get("kursy_json"), field[-1], oo),
        })
        done += 1
        log(f"  {field}={k} id={r['id']} {nm(r)} {r['type']} "
            f"(za {mins:.0f} min)")
    log(f"OBSERWUJ {day}: zapisano {done} kursow")


def tryb_test():
    """Sprawdza, czy Superbet odpowiada z tego komputera / serwera (bez Supabase)."""
    log("TEST: otwieram liste meczow Superbet...")
    events = discover_today_events()
    log(f"TEST: znaleziono {len(events)} dzisiejszych meczow (bez live)")
    if not events:
        log("TEST: BLAD - brak meczow (blokada, zmiana strony lub brak oferty)")
        sys.exit(1)
    for ev in events[:3]:
        m = re.search(r"(dzisiaj|jutro),?\s*(\d{1,2}:\d{2})",
                      (ev.get("row_text") or "").lower())
        log(f"TEST: godzina z karty: {m.group(0) if m else '?'} | "
            f"teraz w Warszawie: {datetime.now(TZ).strftime('%H:%M')}")
    withm = 0
    for ev in events[:5]:
        try:
            oo = fetch_all(ev["event_id"])
        except Exception as e:
            log(f"TEST: API oferty blad: {type(e).__name__}: {e}")
            sys.exit(1)
        time.sleep(API_SLEEP)
        if oo:
            withm += 1
    log(f"TEST: API oferty odpowiada; rynek 1H rozne znaleziony w {withm}/5 sprawdzonych")
    log("TEST: OK" if withm else "TEST: API dziala, ale brak rynku rozne w probce")


def _won(row):
    res, parsed = row.get("result"), parse_type(row.get("type"))
    if res is None or not parsed:
        return None
    side, line = parsed
    res, line = float(res), float(line)
    return res > line if side == "O" else res < line


def tryb_raport(dni):
    start = (date.today() - timedelta(days=dni)).isoformat()
    rows = sb("GET", {"date": f"gte.{start}", "select": COLS,
                      "kurs_1": "not.is.null", "kurs_3": "not.is.null",
                      "order": "date.asc,id.asc"}) or []
    print(f"\nRAPORT: ostatnie {dni} dni, wierszy z kurs_1 i kurs_3: {len(rows)}\n")
    if not rows:
        return
    clvs, wins, n_res, profit = [], 0, 0, 0.0
    for r in rows:
        k1, k3 = float(r["kurs_1"]), float(r["kurs_3"])
        clv = (k1 / k3 - 1) * 100
        clvs.append(clv)
        w = _won(r)
        tag = "" if w is None else ("WIN" if w else "LOSE")
        if w is not None:
            n_res += 1
            wins += 1 if w else 0
            profit += (k1 - 1) if w else -1
        print(f"{r['date']}  {r['match'][:34]:34s} {r.get('kurs_rynek') or r['type']:13s} "
              f"k1={k1:5.2f} k2={r.get('kurs_2') or '-':>5} k3={k3:5.2f} "
              f"CLV={clv:+5.1f}%  {tag}")
    pos = sum(1 for c in clvs if c > 0)
    print(f"\nSrednie CLV: {sum(clvs)/len(clvs):+.2f}%  |  CLV>0 w {pos}/{len(clvs)} "
          f"({pos/len(clvs)*100:.0f}%)")
    if n_res:
        print(f"Rozliczone: {n_res}, trafione {wins} ({wins/n_res*100:.0f}%), "
              f"wynik po kurs_1 (stawka 1): {profit:+.2f}")
    print("CLV>0 = kurs z rana lepszy niz zamkniecia. Ocena ma sens dopiero po kilkudziesieciu typach.\n")


# ============================================================
# MAIN
# ============================================================

def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(description="Kursy 1H rożnych -> Supabase")
    ap.add_argument("tryb", choices=["rano", "obserwuj", "raport", "test"])
    ap.add_argument("--data", help="RRRR-MM-DD (domyslnie dzisiaj)")
    ap.add_argument("--dni", type=int, default=30, help="raport: ile dni wstecz")
    args = ap.parse_args()

    if args.tryb != "test" and not SUPABASE_KEY:
        print("Brak SUPABASE_KEY. Ustaw zmienna srodowiskowa (klucz service_role), np.:\n"
              "  Windows (cmd):  setx SUPABASE_KEY \"...\"   (potem otworz nowe okno)\n"
              "  macOS/Linux:    export SUPABASE_KEY=\"...\"")
        sys.exit(2)

    day = date.fromisoformat(args.data) if args.data else date.today()
    try:
        if args.tryb == "test":
            tryb_test()
        elif args.tryb == "rano":
            tryb_rano(day)
        elif args.tryb == "obserwuj":
            tryb_obserwuj(day)
        else:
            tryb_raport(args.dni)
    except KeyboardInterrupt:
        log("Przerwano.")
        sys.exit(130)
    except Exception as e:
        log(f"BLAD: {type(e).__name__}: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()

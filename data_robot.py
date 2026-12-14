import json, requests, re, os, sys, smtplib
from email.mime.text import MIMEText
from bs4 import BeautifulSoup
import yfinance as yf
import pandas as pd
from datetime import datetime

CCMN_RANGE = {"copper": (30_000, 180_000), "aluminum": (8_000, 50_000)}
# Homepage ccmn.cn má u 1#铜 poptávkový formulář (slitina „T2“) — bez rozsahu z toho padne cena 2.
CCMN_REGION_RANK = ("长江现货", "长江综合", "上海地区")
CCMN_UA = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
}


def _ccmn_price_from_text(text, metal):
    lo, hi = CCMN_RANGE[metal]
    for pat in (r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", r"\d{4,6}(?:\.\d+)?"):
        for m in re.finditer(pat, text or ""):
            val = float(m.group(0).replace(",", ""))
            if lo <= val <= hi:
                return val
    return None


def _scrape_ccmn_url(url, target, metal):
    res = requests.get(url, headers=CCMN_UA, timeout=15)
    res.encoding = "utf-8"
    soup = BeautifulSoup(res.text, "lxml")
    best = None
    best_rank = 99
    for block in soup.select("div.content1-text-div"):
        right = block.find("span", class_="right")
        if not right or right.get_text(strip=True) != target:
            continue
        region_el = block.find("span", class_="left")
        region = region_el.get_text(strip=True) if region_el else ""
        span = block.select_one("span.up_down_span")
        price = _ccmn_price_from_text(span.get_text(" ", strip=True) if span else "", metal)
        if not price:
            continue
        rank = 50
        for i, name in enumerate(CCMN_REGION_RANK):
            if name in region:
                rank = i
                break
        if rank < best_rank:
            best = price
            best_rank = rank
    if best:
        return best
    cell = soup.find(lambda tag: tag.name in ["td", "a", "span"] and tag.get_text(strip=True) == target)
    if cell:
        parent_tr = cell.find_parent("tr")
        if parent_tr:
            for col in parent_tr.find_all("td"):
                price = _ccmn_price_from_text(col.get_text(" ", strip=True), metal)
                if price:
                    return price
    return None


def fetch_ccmn_price(metal):
    target = "1#铜" if metal == "copper" else "A00铝"
    home = "https://copper.ccmn.cn/" if metal == "copper" else "https://alu.ccmn.cn/"
    for url in (home, "https://www.ccmn.cn/"):
        try:
            price = _scrape_ccmn_url(url, target, metal)
            if price:
                return price
        except Exception as e:
            print(f"CCMN chyba {metal} ({url}): {e}")
    return None


_ALERT_METAL_DAY_PCT = 3.0
_ALERT_BRENT_DAY_PCT = 3.0
_ALERT_EURCZK_DAY_PCT = 1.5
_ALERT_CCMN_DAY_PCT = 3.0
_SOURCE_LABELS = {
    "ccmn_copper": "CCMN měď",
    "ccmn_aluminum": "CCMN hliník",
    "brent": "Brent (Yahoo BZ=F)",
    "eurusd": "EUR/USD (Yahoo)",
    "history": "Yahoo historie",
}


def _load_prev_robot():
    try:
        with open("robot_data.json", encoding="utf-8") as f:
            prev = json.load(f)
        return prev if isinstance(prev, dict) else {}
    except Exception:
        return {}


def _yf_pct(data, ticker):
    info = (data.get("yf_spot") or {}).get(ticker) or {}
    pct = info.get("delta_pct")
    try:
        return float(pct) if pct is not None else None
    except (TypeError, ValueError):
        return None


def _pct_change(new, old):
    try:
        new_f, old_f = float(new), float(old)
    except (TypeError, ValueError):
        return None
    if old_f == 0:
        return None
    return (new_f - old_f) / old_f * 100.0


def _collect_alerts(data, ccmn_prev):
    lines = []
    health = data.get("_health") or {}
    missing = [_SOURCE_LABELS.get(k, k) for k, ok in health.items() if not ok]
    if missing:
        lines.append("Výpadek zdroje: " + ", ".join(missing))

    def _move(label, pct, thresh, extra=""):
        if pct is None or abs(pct) < thresh:
            return
        bit = extra.strip()
        lines.append(
            f"{label}: {pct:+.1f} % (práh ±{thresh:.1f} %)"
            + (f" · {bit}" if bit else "")
        )

    cu = (data.get("ccmn") or {}).get("copper")
    al = (data.get("ccmn") or {}).get("aluminum")
    prev = ccmn_prev or {}

    def _sane_prev(metal, old):
        lo, hi = CCMN_RANGE[metal]
        try:
            val = float(old)
        except (TypeError, ValueError):
            return None
        return val if lo <= val <= hi else None

    extra_cu = f"{cu:.0f} CNY/t" if isinstance(cu, (int, float)) else ""
    extra_al = f"{al:.0f} CNY/t" if isinstance(al, (int, float)) else ""
    _move("CCMN měď vs včera", _pct_change(cu, _sane_prev("copper", prev.get("copper"))), _ALERT_CCMN_DAY_PCT, extra_cu)
    _move("CCMN hliník vs včera", _pct_change(al, _sane_prev("aluminum", prev.get("aluminum"))), _ALERT_CCMN_DAY_PCT, extra_al)
    hg = (data.get("yf_spot") or {}).get("HG=F") or {}
    hg_extra = f"{hg.get('price')} USD/lb" if hg.get("price") is not None else ""
    _move("Měď COMEX (HG=F) den", _yf_pct(data, "HG=F"), _ALERT_METAL_DAY_PCT, hg_extra)
    ali = (data.get("yf_spot") or {}).get("ALI=F") or {}
    ali_extra = f"{ali.get('price')} USD" if ali.get("price") is not None else ""
    _move("Hliník COMEX (ALI=F) den", _yf_pct(data, "ALI=F"), _ALERT_METAL_DAY_PCT, ali_extra)
    brent = (data.get("yf_spot") or {}).get("BZ=F") or {}
    brent_px = brent.get("price")
    brent_extra = f"${brent_px:.2f}" if isinstance(brent_px, (int, float)) else ""
    _move("Brent den", _yf_pct(data, "BZ=F"), _ALERT_BRENT_DAY_PCT, brent_extra)
    _move("EUR/CZK den", _yf_pct(data, "EURCZK=X"), _ALERT_EURCZK_DAY_PCT)
    return lines


def _alert_signature(alerts):
    day = datetime.now().strftime("%Y-%m-%d")
    return day + "|" + "|".join(sorted(alerts))


def _alert_body(alerts):
    ts = datetime.now().strftime("%d.%m.%Y %H:%M")
    return "\n".join([
        f"pbcable datový robot · {ts}",
        "",
        *alerts,
        "",
        "Dashboard: https://pbcable.streamlit.app/",
        "Měď LME Cash je na Westmetallu v appce; tady COMEX + CCMN + Brent.",
    ])


def _send_telegram(text):
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or os.environ.get("ALERT_TELEGRAM_TOKEN") or "").strip()
    chat = (os.environ.get("TELEGRAM_CHAT_ID") or os.environ.get("ALERT_TELEGRAM_CHAT") or "").strip()
    if not token or not chat:
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": text[:4000], "disable_web_page_preview": True},
            timeout=20,
        )
        if r.status_code >= 300:
            print(f"Telegram HTTP {r.status_code}: {r.text[:200]}")
            return False
        print("Telegram alert odeslan.")
        return True
    except Exception as e:
        print(f"Telegram chyba: {e}")
        return False


def _send_email(subject, body):
    host = (os.environ.get("ALERT_SMTP_HOST") or "").strip()
    to_addr = (os.environ.get("ALERT_EMAIL_TO") or "").strip()
    if not host or not to_addr:
        return False
    port = int(os.environ.get("ALERT_SMTP_PORT") or "587")
    user = (os.environ.get("ALERT_SMTP_USER") or "").strip()
    password = os.environ.get("ALERT_SMTP_PASSWORD") or ""
    from_addr = (os.environ.get("ALERT_EMAIL_FROM") or user or "robot@pbcable").strip()
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_addr
    try:
        with smtplib.SMTP(host, port, timeout=25) as smtp:
            smtp.ehlo()
            try:
                smtp.starttls()
                smtp.ehlo()
            except Exception:
                pass
            if user:
                smtp.login(user, password)
            smtp.sendmail(
                from_addr,
                [addr.strip() for addr in to_addr.split(",") if addr.strip()],
                msg.as_string(),
            )
        print("E-mail alert odeslan.")
        return True
    except Exception as e:
        print(f"E-mail chyba: {e}")
        return False


def _dispatch_alerts(alerts):
    body = _alert_body(alerts)
    print("ALERT:\n" + body)
    sent = _send_telegram(body)
    subject = "pbcable robot: " + (alerts[0][:80] if alerts else "upozornění")
    sent = _send_email(subject, body) or sent
    if not sent:
        print(
            "Alert neodeslan — v GitHub Actions Secrets nastavte TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID "
            "nebo ALERT_SMTP_HOST + ALERT_EMAIL_TO."
        )


# EUR/CNY (jüanů za 1 euro). Soubor se jen doplňuje, staré dny se nemažou.
_EURCNY_CSV = "eurcny_history.csv"
_ECB_DAILY_XML = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
_ECB_HIST_XML = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.xml"
_CFETS_URL = "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-ccpr/CcprHisNew"
_CNB_DAILY_TXT = (
    "https://www.cnb.cz/cs/financni-trhy/devizovy-trh/"
    "kurzy-devizoveho-trhu/kurzy-devizoveho-trhu/denni_kurz.txt"
)
_CNB_YEAR_TXT = (
    "https://www.cnb.cz/cs/financni-trhy/devizovy-trh/"
    "kurzy-devizoveho-trhu/kurzy-devizoveho-trhu/rok.txt?rok={year}"
)
_EURCNY_COLS = ("ECB", "CFETS", "CNB")


def _ecb_cny_from_xml(text):
    rows = []
    for match in re.finditer(
        r"time=['\"](\d{4}-\d{2}-\d{2})['\"](.*?)(?=time=['\"]|\Z)",
        text or "",
        flags=re.S,
    ):
        rate = re.search(
            r"currency=['\"]CNY['\"]\s+rate=['\"]([0-9.]+)['\"]",
            match.group(2),
        )
        if not rate:
            continue
        try:
            value = float(rate.group(1))
        except ValueError:
            continue
        if value > 0:
            rows.append((match.group(1), value))
    return rows


def _fetch_ecb_cny(url, timeout=60):
    resp = requests.get(url, timeout=timeout)
    resp.raise_for_status()
    return _ecb_cny_from_xml(resp.text)


def _fetch_cfets_eur_cny(start, end):
    headers = {
        "User-Agent": CCMN_UA["User-Agent"],
        "Referer": "https://www.chinamoney.com.cn/chinese/bkccpr/index.html?tab=2",
        "Origin": "https://www.chinamoney.com.cn",
    }
    rows = []
    page = 1
    while page <= 20:
        resp = requests.post(
            _CFETS_URL,
            headers=headers,
            data={
                "startDate": start,
                "endDate": end,
                "pageNum": str(page),
                "pageSize": "300",
                "currency": "EUR/CNY",
            },
            timeout=30,
        )
        resp.raise_for_status()
        payload = resp.json()
        data = payload.get("data") or {}
        head = data.get("head") or []
        search = data.get("searchlist") or []
        if search == ["EUR/CNY"]:
            idx = 0
        elif "EUR/CNY" in head:
            idx = head.index("EUR/CNY")
        else:
            idx = 0
        records = payload.get("records") or []
        if not records:
            break
        for rec in records:
            vals = rec.get("values") or []
            if idx >= len(vals):
                continue
            try:
                value = float(str(vals[idx]).replace(",", ""))
            except (TypeError, ValueError):
                continue
            day = str(rec.get("date") or "")[:10]
            if value > 0 and day:
                rows.append((day, value))
        pages = int(data.get("pageTotal") or 1)
        if page >= pages:
            break
        page += 1
    return rows


def _cnb_eur_cny_from_daily(text):
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if len(lines) < 3:
        return None
    try:
        day = datetime.strptime(lines[0].split("#")[0].strip(), "%d.%m.%Y").strftime("%Y-%m-%d")
    except ValueError:
        return None
    rates = {}
    for line in lines[2:]:
        parts = line.split("|")
        if len(parts) != 5:
            continue
        code = parts[3].strip().upper()
        if code not in ("EUR", "CNY"):
            continue
        amount = int(parts[2])
        rates[code] = float(parts[4].replace(",", ".")) / amount
    if not rates.get("EUR") or not rates.get("CNY"):
        return None
    return day, rates["EUR"] / rates["CNY"]


def _cnb_eur_cny_year(year):
    resp = requests.get(_CNB_YEAR_TXT.format(year=int(year)), timeout=30)
    resp.raise_for_status()
    resp.encoding = "utf-8"
    lines = [line.strip() for line in resp.text.splitlines() if line.strip()]
    if len(lines) < 2 or not lines[0].lower().startswith("datum"):
        return []
    headers = [part.strip() for part in lines[0].split("|")]

    def column_for(code):
        for index, header in enumerate(headers):
            found = re.fullmatch(rf"(\d+)\s+{code}", header, re.I)
            if found:
                amount = int(found.group(1)) or 1
                return index, amount
        return None

    eur_col = column_for("EUR")
    cny_col = column_for("CNY")
    if not eur_col or not cny_col:
        return []
    rows = []
    for line in lines[1:]:
        parts = line.split("|")
        if len(parts) <= max(eur_col[0], cny_col[0]):
            continue
        try:
            day = datetime.strptime(parts[0].strip(), "%d.%m.%Y").strftime("%Y-%m-%d")
            eur = float(parts[eur_col[0]].replace(" ", "").replace(",", ".")) / eur_col[1]
            cny = float(parts[cny_col[0]].replace(" ", "").replace(",", ".")) / cny_col[1]
        except (ValueError, IndexError, ZeroDivisionError):
            continue
        if eur > 0 and cny > 0:
            rows.append((day, eur / cny))
    return rows


def _load_eurcny_store():
    store = {}
    if not os.path.exists(_EURCNY_CSV):
        return store
    frame = pd.read_csv(_EURCNY_CSV, dtype={"Date": str})
    for _, row in frame.iterrows():
        day = str(row.get("Date") or "")[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            continue
        cell = store.setdefault(day, {})
        for col in _EURCNY_COLS:
            try:
                value = float(row.get(col))
            except (TypeError, ValueError):
                continue
            if value > 0:
                cell[col] = value
    return store


def _put_eurcny(store, rows, column):
    for day, value in rows:
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number > 0 and day:
            store.setdefault(str(day)[:10], {})[column] = number


def _count_eurcny(store, column):
    return sum(1 for cell in store.values() if cell.get(column))


def _save_eurcny_store(store):
    rows = []
    for day in sorted(store):
        cell = store[day]
        if not any(cell.get(col) for col in _EURCNY_COLS):
            continue
        rows.append({
            "Date": day,
            "ECB": cell.get("ECB"),
            "CFETS": cell.get("CFETS"),
            "CNB": cell.get("CNB"),
        })
    frame = pd.DataFrame(rows, columns=["Date", "ECB", "CFETS", "CNB"])
    frame.to_csv(_EURCNY_CSV, index=False, float_format="%.6f", lineterminator="\n")
    print(f"EUR/CNY historie: {len(frame)} dnu, soubor se jen doplnil.")
    return len(frame)


def update_eurcny_history():
    """Doplní ECB, čínský střed a český lístek. Staré řádky nemaže."""
    store = _load_eurcny_store()
    today = datetime.now().strftime("%Y-%m-%d")
    year_now = datetime.now().year

    try:
        if _count_eurcny(store, "ECB") < 200:
            print("EUR/CNY: doplňuji celou historii ECB...")
            _put_eurcny(store, _fetch_ecb_cny(_ECB_HIST_XML), "ECB")
        else:
            _put_eurcny(store, _fetch_ecb_cny(_ECB_DAILY_XML, timeout=30), "ECB")
    except Exception as exc:
        print(f"EUR/CNY ECB chyba: {exc}")

    try:
        if _count_eurcny(store, "CFETS") < 200:
            print("EUR/CNY: doplňuji čínský střed...")
            for year in range(2010, year_now + 1):
                end = today if year == year_now else f"{year}-12-31"
                _put_eurcny(store, _fetch_cfets_eur_cny(f"{year}-01-01", end), "CFETS")
        else:
            start = (datetime.now() - pd.Timedelta(days=21)).strftime("%Y-%m-%d")
            _put_eurcny(store, _fetch_cfets_eur_cny(start, today), "CFETS")
    except Exception as exc:
        print(f"EUR/CNY čínský střed chyba: {exc}")

    try:
        if _count_eurcny(store, "CNB") < 200:
            print("EUR/CNY: doplňuji český lístek...")
            for year in range(2005, year_now + 1):
                _put_eurcny(store, _cnb_eur_cny_year(year), "CNB")
        else:
            resp = requests.get(_CNB_DAILY_TXT, timeout=20)
            resp.raise_for_status()
            resp.encoding = "utf-8"
            point = _cnb_eur_cny_from_daily(resp.text)
            if point:
                _put_eurcny(store, [point], "CNB")
    except Exception as exc:
        print(f"EUR/CNY ČNB chyba: {exc}")

    if not store:
        print("EUR/CNY: nic nového, historie beze změny.")
        return 0
    return _save_eurcny_store(store)


def main():
    print("Startuji datoveho robota...")
    data = {"ccmn": {}, "yf_spot": {}, "_ts": datetime.now().strftime("%Y-%m-%d %H:%M")}

    print("Stahuji CCMN (Čína)...")
    data["ccmn"]["copper"] = fetch_ccmn_price("copper")
    data["ccmn"]["aluminum"] = fetch_ccmn_price("aluminum")

    print("Stahuji Yahoo Spot ceny...")
    for t in ["HRC=F", "STRE=F", "BZ=F", "CL=F", "EURUSD=X", "EURCZK=X", "HG=F", "ALI=F"]:
        try:
            hist = yf.Ticker(t).history(period="1mo").dropna(subset=["Close"])
            if not hist.empty:
                price = float(hist["Close"].iloc[-1])
                prev = float(hist["Close"].iloc[-2]) if len(hist) > 1 else price
                data["yf_spot"][t] = {
                    "price": round(price, 6), "prev": round(prev, 6),
                    "delta": round(price - prev, 6),
                    "delta_pct": round((price - prev) / prev * 100, 3) if prev else 0
                }
        except: pass

    print("Ukládám denní CCMN historii (append)...")
    today = datetime.now().strftime("%Y-%m-%d")
    cu, al = data["ccmn"]["copper"], data["ccmn"]["aluminum"]
    ccmn_prev = {"copper": None, "aluminum": None}
    try:
        ccmn_hist = pd.read_csv("ccmn_history.csv", dtype={"Date": str})
    except FileNotFoundError:
        ccmn_hist = pd.DataFrame(columns=["Date", "CCMN_Cu", "CCMN_Al"])
    older = ccmn_hist[ccmn_hist["Date"] != today] if not ccmn_hist.empty else ccmn_hist
    if older is not None and not older.empty:
        last = older.sort_values("Date").iloc[-1]
        if pd.notna(last.get("CCMN_Cu")):
            ccmn_prev["copper"] = float(last["CCMN_Cu"])
        if pd.notna(last.get("CCMN_Al")):
            ccmn_prev["aluminum"] = float(last["CCMN_Al"])
    if cu is not None or al is not None:
        ccmn_hist = ccmn_hist[ccmn_hist["Date"] != today]
        new_row = pd.DataFrame([{"Date": today, "CCMN_Cu": cu, "CCMN_Al": al}])
        ccmn_hist = pd.concat([ccmn_hist, new_row], ignore_index=True)
        ccmn_hist.sort_values("Date").to_csv("ccmn_history.csv", index=False)
        print(f"CCMN historie: {len(ccmn_hist)} zaznamu.")
    else:
        print("CCMN ceny nedostupne - historie beze zmeny.")

    print("Stahuji Yahoo Historii (1 rok)...")
    hist_tickers = ["HRC=F", "STRE=F", "BZ=F", "EURUSD=X", "USDCZK=X", "EURCZK=X", "CNYUSD=X", "CNYCZK=X", "HG=F", "ALI=F"]
    hist_dict = {}
    for t in hist_tickers:
        try:
            h = yf.Ticker(t).history(period="1y").dropna(subset=["Close"])
            if not h.empty:
                h.index = h.index.tz_localize(None)
                hist_dict[t] = h["Close"]
        except: pass

    if hist_dict:
        df = pd.DataFrame(hist_dict)
        df.index.name = "Date"
        df.to_csv("robot_history.csv")

    print("Ukládám historii EUR/CNY...")
    try:
        update_eurcny_history()
    except Exception as exc:
        print(f"EUR/CNY historie chyba: {exc}")

    health = {
        "ccmn_copper": data["ccmn"].get("copper") is not None,
        "ccmn_aluminum": data["ccmn"].get("aluminum") is not None,
        "brent": "BZ=F" in data["yf_spot"],
        "eurusd": "EURUSD=X" in data["yf_spot"],
        "history": bool(hist_dict),
    }
    data["_health"] = health
    prev = _load_prev_robot()
    alerts = _collect_alerts(data, ccmn_prev)
    data["_alert_sig"] = _alert_signature(alerts)
    with open("robot_data.json", "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

    if alerts and data["_alert_sig"] != (prev or {}).get("_alert_sig"):
        _dispatch_alerts(alerts)
    elif alerts:
        print("Stejne alerty uz odeslane, preskakuji.")
    else:
        print("Zadne alerty.")

    failed = [k for k, ok in health.items() if not ok]
    if failed:
        print("ALERT vypadek zdroju:", ", ".join(failed))
        sys.exit(1)

    print("Hotovo! Data a historie uložena.")

if __name__ == "__main__":
    main()

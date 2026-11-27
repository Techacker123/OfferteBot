#!/usr/bin/env python3
"""OfferteBot: legge i canali Telegram pubblici di errori di prezzo, tiene uno
storico dei prezzi e ti avvisa su Telegram solo quando l'offerta sembra vera.

Usa solo la libreria standard di Python. Non accede ad Amazon.
Uso:  python3 bot.py [normale|test|chat-id|selftest]
"""
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# ----------------------------------------------------------------------------
# IMPOSTAZIONI (modificabili)
# ----------------------------------------------------------------------------
CHANNELS = ["erroridiprezzoclub", "scontierrati", "solo_errori"]
MIN_DISCOUNT = 50        # sconto minimo (%) per avvisarti
STRONG_DISCOUNT = 70     # da qui in su lo chiamo "possibile errore di prezzo"
SKIP_REPEATS = 2         # se l'abbiamo gia visto cosi tante volte a prezzo simile, lo scarto
SIMILAR_TOL = 1.10       # "prezzo simile" = fino al 10% sopra
HISTORY_DAYS = 120
NOTIFY_COOLDOWN_H = 12   # non riavvisare lo stesso prodotto prima di tot ore
STATE_FILE = "history.json"
UA = ("Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Mobile Safari/537.36")

# ----------------------------------------------------------------------------
# UTILITA
# ----------------------------------------------------------------------------


def now_utc():
    return datetime.now(timezone.utc)


def parse_iso(s):
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d
    except Exception:
        return now_utc()


def num(s):
    s = s.strip().replace(" ", "").rstrip(".,")
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", s):
        s = s.replace(".", "")
    return float(s)


def eur(x):
    return f"{x:.2f}".replace(".", ",") + " €"


def esc(s):
    return html.escape(s, quote=False)


# ----------------------------------------------------------------------------
# LETTURA DEI CANALI
# ----------------------------------------------------------------------------


def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "it"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def to_text(frag):
    frag = re.sub(r"<br\s*/?>", "\n", frag, flags=re.I)
    frag = re.sub(r"<[^>]+>", "", frag)
    return html.unescape(frag)


def split_posts(page):
    """Divide la pagina t.me/s/<canale> in post: lista di (post_id, canale, blocco_html)."""
    marks = [(m.start(), m.group(1)) for m in re.finditer(r'data-post="([^"]+)"', page)]
    out = []
    for i, (pos, dp) in enumerate(marks):
        end = marks[i + 1][0] if i + 1 < len(marks) else len(page)
        if "/" not in dp:
            continue
        ch, pid = dp.rsplit("/", 1)
        if not pid.isdigit():
            continue
        out.append((int(pid), ch, page[pos:end]))
    return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_resolve_cache = {}


def resolve_short(url, hops=4):
    """Segue i link brevi (amzn.to, amzlink.to...) fino ad amazon, senza scaricare la pagina."""
    if url in _resolve_cache:
        return _resolve_cache[url]
    cur = url
    opener = urllib.request.build_opener(_NoRedirect)
    for _ in range(hops):
        if "amazon." in urllib.parse.urlparse(cur).netloc:
            break
        try:
            req = urllib.request.Request(cur, headers={"User-Agent": UA})
            opener.open(req, timeout=10)
            break
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location")
            if e.code in (301, 302, 303, 307, 308) and loc:
                cur = urllib.parse.urljoin(cur, loc)
            else:
                break
        except Exception:
            break
    _resolve_cache[url] = cur
    return cur


ASIN_RE = [
    re.compile(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})", re.I),
    re.compile(r"[?&]asin=([A-Z0-9]{10})", re.I),
]
LABEL_WORDS = re.compile(
    r"errore o affare|probabili errori|probabile errore|grafico prezzo|condiviso da|"
    r"entra nel|venduto e spedito|info prezzi|terminata|troppo tardi|torna disponibile|"
    r"vedi offerta|commenta|affiliate|non durer", re.I)


def find_asin(hrefs):
    for h in hrefs:
        for rx in ASIN_RE:
            m = rx.search(h)
            if m:
                return m.group(1).upper()
    for h in hrefs:
        host = urllib.parse.urlparse(h).netloc.lower()
        if any(s in host for s in ("amzn.", "amzlink.", "amazon.")) and "t.me" not in host:
            real = resolve_short(h)
            for rx in ASIN_RE:
                m = rx.search(real)
                if m:
                    return m.group(1).upper()
    return None


def pick_title(text):
    best = ""
    for line in text.split("\n"):
        l = line.strip()
        if not l or "€" in l or "http" in l or l.startswith("#"):
            continue
        if LABEL_WORDS.search(l):
            continue
        l = re.sub(r"^[^\w\"'(\[]+", "", l)
        if sum(c.isalpha() for c in l) < 8:
            continue
        if len(l) > len(best):
            best = l
    return best[:120] if best else "(senza titolo)"


AMT = r"(\d[\d.,]*)"
P_MAIN = re.compile(AMT + r"\s*€\s*(?:invece\s+di|anziché|anziche|al\s+posto\s+di)\s*" + AMT + r"\s*€", re.I)
P_ANY = re.compile(AMT + r"\s*€")


def parse_post(pid, ch, block):
    """Estrae i dati di un post. Restituisce None se non sembra un'offerta."""
    m = re.search(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', block, re.S)
    if not m:
        return None
    text = to_text(m.group(1))
    full_text = to_text(block)
    hrefs = [html.unescape(h) for h in re.findall(r'<a [^>]*href="([^"]+)"', block)]
    hrefs = [h for h in hrefs if "t.me" not in h]

    price = orig = None
    pm = P_MAIN.search(text)
    try:
        if pm:
            price, orig = num(pm.group(1)), num(pm.group(2))
        else:
            amts = [num(a) for a in P_ANY.findall(text)]
            if len(amts) >= 2 and amts[0] < amts[1]:
                price, orig = amts[0], amts[1]
    except ValueError:
        return None
    if not price or not orig or orig <= price:
        return None

    tm = re.search(r'<time[^>]*datetime="([^"]+)"', block)
    asin = find_asin(hrefs)
    return {
        "ch": ch,
        "id": pid,
        "t": parse_iso(tm.group(1)).isoformat() if tm else now_utc().isoformat(),
        "title": pick_title(text),
        "price": price,
        "orig": orig,
        "asin": asin,
        "ended": bool(re.search(r"TERMINATA|TROPPO TARDI|ESAURIT", full_text, re.I)),
        "error_flag": bool(re.search(r"ERRORE DI PREZZO|PROBABIL[EI] ERRORI?", text, re.I)),
        "link": f"https://www.amazon.it/dp/{asin}" if asin else f"https://t.me/{ch}/{pid}",
    }


# ----------------------------------------------------------------------------
# STORICO E GIUDIZIO
# ----------------------------------------------------------------------------


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
    except Exception:
        s = {}
    s.setdefault("channels", {})
    s.setdefault("asin", {})
    s.setdefault("notified", {})
    return s


def save_state(s):
    cutoff = now_utc() - timedelta(days=HISTORY_DAYS)
    for k in list(s["asin"]):
        s["asin"][k] = [o for o in s["asin"][k] if parse_iso(o["t"]) >= cutoff][-30:]
        if not s["asin"][k]:
            del s["asin"][k]
    for k in list(s["notified"]):
        if parse_iso(s["notified"][k]) < now_utc() - timedelta(days=3):
            del s["notified"][k]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=0, sort_keys=True)


def key_of(deal):
    return deal["asin"] or f"{deal['ch']}:{deal['id']}"


def record(state, deal):
    lst = state["asin"].setdefault(key_of(deal), [])
    if not any(o["ch"] == deal["ch"] and o["id"] == deal["id"] for o in lst):
        lst.append({"t": deal["t"], "p": deal["price"], "o": deal["orig"],
                    "ch": deal["ch"], "id": deal["id"]})


def evaluate(deal, state, now=None):
    """Decide se avvisare. Restituisce (avvisare, motivo, righe_extra, etichetta)."""
    now = now or now_utc()
    disc = round((deal["orig"] - deal["price"]) / deal["orig"] * 100)
    if deal["ended"]:
        return False, "gia terminata", [], ""
    if disc < MIN_DISCOUNT:
        return False, f"sconto basso ({disc}%)", [], ""

    k = key_of(deal)
    prior = [o for o in state["asin"].get(k, [])
             if not (o["ch"] == deal["ch"] and o["id"] == deal["id"])]
    limit = deal["price"] * SIMILAR_TOL
    similar = [o for o in prior
               if parse_iso(o["t"]) >= now - timedelta(days=60) and o["p"] <= limit]
    if len(similar) >= SKIP_REPEATS:
        return False, f"ricorrente ({len(similar)} volte a prezzo simile)", [], ""

    last = state["notified"].get(k)
    if last and parse_iso(last) > now - timedelta(hours=NOTIFY_COOLDOWN_H):
        return False, "gia segnalata da poco", [], ""

    extra = []
    chans = {o["ch"] for o in prior
             if parse_iso(o["t"]) >= now - timedelta(days=3) and o["p"] <= limit}
    chans.add(deal["ch"])
    if len(chans) >= 2:
        extra.append(f"👥 Segnalata da {len(chans)} canali")
    if len(similar) == 1:
        extra.append("🔁 Vista una volta a un prezzo simile")
    lower = [o for o in prior if o["p"] < deal["price"] * 0.95]
    if lower:
        mn = min(lower, key=lambda o: o["p"])
        extra.append(f"📉 Visto a {eur(mn['p'])} il {parse_iso(mn['t']).strftime('%d/%m')}")
    elif not prior:
        extra.append("🆕 Mai vista prima nei canali che seguo")

    strong = disc >= STRONG_DISCOUNT or deal["error_flag"]
    label = "🚨 Possibile errore di prezzo" if strong else "🔥 Buon prezzo"
    return True, "ok", extra, label


def build_message(deal, extra, label):
    disc = round((deal["orig"] - deal["price"]) / deal["orig"] * 100)
    lines = [label, f"<b>{esc(deal['title'])}</b>",
             f"💰 {eur(deal['price'])} invece di {eur(deal['orig'])} (-{disc}%)"]
    lines += extra
    lines.append(f"🔗 {deal['link']}")
    lines.append(f"<i>Fonte: {esc(deal['ch'])} · controlla in pagina il prezzo più basso degli ultimi 30 giorni</i>")
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# TELEGRAM
# ----------------------------------------------------------------------------


def tg_call(token, method, data=None):
    url = f"https://api.telegram.org/bot{token}/{method}"
    body = urllib.parse.urlencode(data).encode() if data else None
    req = urllib.request.Request(url, data=body, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def send(token, chat, text):
    if not token or not chat:
        print("[prova a vuoto] " + text.replace("\n", " | "))
        return True
    try:
        tg_call(token, "sendMessage", {"chat_id": chat, "text": text, "parse_mode": "HTML"})
        return True
    except urllib.error.HTTPError as e:
        print(f"Errore Telegram: HTTP {e.code}")
    except Exception as e:
        print(f"Errore Telegram: {type(e).__name__}")
    return False


# ----------------------------------------------------------------------------
# PROGRAMMA PRINCIPALE
# ----------------------------------------------------------------------------


def run_once(state, fetch, token, chat):
    sent = 0
    for ch in CHANNELS:
        try:
            posts = split_posts(fetch(ch))
        except Exception as e:
            print(f"[{ch}] non riesco a leggere il canale: {type(e).__name__}")
            continue
        if not posts:
            print(f"[{ch}] nessun post trovato")
            continue
        last = state["channels"].get(ch)
        bootstrap = last is None
        newest = last or 0
        for pid, pch, block in sorted(posts, key=lambda p: p[0]):
            newest = max(newest, pid)
            if not bootstrap and pid <= last:
                continue
            deal = parse_post(pid, ch, block)
            if not deal:
                continue
            if bootstrap:
                record(state, deal)
                continue
            ok, why, extra, label = evaluate(deal, state)
            record(state, deal)
            print(f"[{ch}#{pid}] {deal['title'][:40]} {eur(deal['price'])} -> {'AVVISO' if ok else 'scarto: ' + why}")
            if ok and send(token, chat, build_message(deal, extra, label)):
                state["notified"][key_of(deal)] = now_utc().isoformat()
                sent += 1
        state["channels"][ch] = newest
        if bootstrap:
            print(f"[{ch}] primo avvio: salvato lo storico, nessun avviso")
    return sent


def main(azione="normale"):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    if azione == "selftest":
        return selftest()
    if azione == "chat-id":
        if not token:
            print("Manca il segreto TELEGRAM_BOT_TOKEN.")
            return
        res = tg_call(token, "getUpdates")
        ids = {u["message"]["chat"]["id"] for u in res.get("result", []) if "message" in u}
        print("ID chat trovati:", ", ".join(map(str, ids)) if ids else
              "nessuno: scrivi un messaggio al tuo bot e rilancia")
        return
    if azione == "test":
        ok = send(token, chat, "✅ OfferteBot collegato. Ti scrivo qui quando trovo un'offerta vera.")
        print("Messaggio inviato." if ok else "Invio fallito: controlla token e chat id.")
        return

    state = load_state()
    sent = run_once(state, lambda ch: http_get(f"https://t.me/s/{ch}"), token, chat)
    save_state(state)
    print(f"Fatto. Avvisi inviati: {sent}")


# ----------------------------------------------------------------------------
# PROVA SENZA RETE
# ----------------------------------------------------------------------------

_SAMPLE_A = '''
<div class="tgme_widget_message_wrap js-widget_message_wrap"><div class="tgme_widget_message text_not_supported_wrap js-widget_message" data-post="erroridiprezzoclub/3700">
<div class="tgme_widget_message_text js-message_text" dir="auto"><i class="emoji"><b>🚨</b></i> ERRORE O AFFARE ❓<br/><br/>HP Custodia Protettiva Reversibile per Laptop fino a 14 Pollici, Colore Grigio/Malva<br/><br/><i class="emoji"><b>💰</b></i> 2,90 € invece di 21,99 € (-87%)<br/>Venduto e spedito da Amazon<br/><a href="https://www.amazon.it/dp/B094NS9K5S?th=1&amp;psc=1&amp;tag=erroridiprezzoclub-21">link</a><br/><a href="https://t.me/erroridiprezzoclub">x</a></div>
<a class="tgme_widget_message_date" href="https://t.me/erroridiprezzoclub/3700"><time datetime="2026-11-27T19:12:03+00:00" class="time">20:12</time></a></div></div>
'''
_SAMPLE_B = '''
<div class="tgme_widget_message" data-post="solo_errori/1930">
<div class="tgme_widget_message_text js-message_text" dir="auto"><b>Cappellino Columbia per chi cerca un modo economico</b><br/>7,23€ invece di <s>35,00€</s> (-79%)<br/>❌TERMINATA❌<br/>Venduto e spedito da <i>Amazon</i></div>
<a class="tgme_widget_message_inline_button" href="https://www.amazon.it/dp/B008FHJRQI/?tag=x-21&amp;psc=1">Vedi Offerta</a>
<time datetime="2026-11-27T18:00:00+00:00" class="time">19:00</time></div>
<div class="tgme_widget_message" data-post="solo_errori/1931">
<div class="tgme_widget_message_text js-message_text" dir="auto">ERRORE DI PREZZO? Set di 10 macchinine Hot Wheels scala 1:64<br/>9,99€ invece di 27,90€ (-64%)<br/><a href="https://amzlink.to/az0abc">link</a></div>
<time datetime="2026-11-27T18:30:00+00:00" class="time">19:30</time></div>
'''


def selftest():
    errs = []

    def check(cond, msg):
        if not cond:
            errs.append(msg)

    pa = split_posts(_SAMPLE_A)
    check(len(pa) == 1, "split A")
    d = parse_post(*pa[0])
    check(d and d["asin"] == "B094NS9K5S", f"asin A {d}")
    check(d and d["price"] == 2.90 and d["orig"] == 21.99, "prezzi A")
    check(d and d["title"].startswith("HP Custodia"), f"titolo A {d and d['title']}")
    check(d and not d["ended"], "ended A")

    pb = split_posts(_SAMPLE_B)
    check(len(pb) == 2, "split B")
    d1 = parse_post(*pb[0])
    check(d1 and d1["ended"] and d1["asin"] == "B008FHJRQI", f"B1 {d1}")
    check(d1 and d1["price"] == 7.23 and d1["orig"] == 35.0, "prezzi B1")
    _resolve_cache["https://amzlink.to/az0abc"] = "https://www.amazon.it/dp/B01N3374BH/?tag=z"
    d2 = parse_post(*pb[1])
    check(d2 and d2["asin"] == "B01N3374BH" and d2["error_flag"], f"B2 {d2}")
    check(num("1.299,00") == 1299.0 and num("9,99") == 9.99 and num("1.299") == 1299.0, "num")

    # giudizio: prima volta -> avviso
    st = {"channels": {}, "asin": {}, "notified": {}}
    ok, why, extra, label = evaluate(d, st)
    check(ok and "errore" in label.lower(), f"nuovo {ok} {why}")
    record(st, d)
    # stessa offerta ripetuta piu volte -> ricorrente, scartata
    for i in range(2):
        old = dict(d, id=100 + i, t=(now_utc() - timedelta(days=5 + i)).isoformat())
        record(st, old)
    new = dict(d, id=999, t=now_utc().isoformat())
    ok, why, _, _ = evaluate(new, st)
    check(not ok and "ricorrente" in why, f"ricorrente {ok} {why}")
    # terminata e sconto basso
    check(not evaluate(d1, st)[0], "terminata")
    low = dict(d, price=15.0, id=5, asin="B000000000")
    check(not evaluate(low, st)[0], "sconto basso")
    # due canali
    st2 = {"channels": {}, "asin": {}, "notified": {}}
    record(st2, dict(d2, ch="scontierrati", id=1))
    ok, why, extra, _ = evaluate(d2, st2)
    check(ok and any("2 canali" in e for e in extra), f"due canali {ok} {why} {extra}")
    # bootstrap: nessun avviso al primo avvio
    st3 = {"channels": {}, "asin": {}, "notified": {}}
    sent = run_once(st3, lambda ch: _SAMPLE_A if ch == "erroridiprezzoclub" else "", "", "")
    check(sent == 0 and st3["channels"].get("erroridiprezzoclub") == 3700, "bootstrap")
    # secondo giro con un post nuovo
    page2 = _SAMPLE_A + _SAMPLE_A.replace("3700", "3701").replace("B094NS9K5S", "B0AAAAAAAA")
    sent = run_once(st3, lambda ch: page2 if ch == "erroridiprezzoclub" else "", "", "")
    check(sent == 1, f"secondo giro {sent}")
    msg = build_message(d, extra, label)
    check("amazon.it/dp/B094NS9K5S" in msg and "tag=" not in msg, "link pulito")

    print("Prova superata." if not errs else "ERRORI:\n- " + "\n- ".join(errs))
    return not errs


if __name__ == "__main__":
    az = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] else "normale"
    sys.exit(0 if main(az) in (None, True) else 1)

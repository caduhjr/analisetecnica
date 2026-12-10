"""Busca cotações na brapi.dev, calcula as médias móveis e as mudanças de um dia para o outro."""
import json, os, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone, timedelta
from statistics import mean

TOKEN = os.environ.get("BRAPI_TOKEN", "")
RANGE = os.environ.get("BRAPI_RANGE") or "3mo"  # use 1y no plano Startup
URL = "https://brapi.dev/api/quote/{}?range={}&interval=1d"
HIST, OUT, STATUS = "data/history.json", "data/data.json", "data/status.json"
MAS = ("d20", "d200", "w14", "w20")


def today_brt():
    return datetime.now(timezone(timedelta(hours=-3))).strftime("%Y-%m-%d")


class RateLimited(Exception):
    pass


def fetch(ticker):
    req = urllib.request.Request(
        URL.format(ticker, RANGE),
        headers={"Authorization": f"Bearer {TOKEN}", "User-Agent": "ibov-mm"},
    )
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)["results"][0]
        except urllib.error.HTTPError as e:
            if e.code == 429:
                ra = e.headers.get("Retry-After", "")
                if attempt == 0:  # uma única espera curta (máx. 20 s)
                    time.sleep(min(int(ra), 20) if ra.isdigit() else 10)
                    continue
                raise RateLimited(f"HTTP 429 (limite de requisições, Retry-After={ra or '?'})")
            body = e.read()[:200].decode("utf-8", "replace")
            raise RuntimeError(f"HTTP {e.code}: {body}")


def weekly_series(closes):
    """closes: {'AAAA-MM-DD': fechamento}. Retorna [((ano, semana), último fechamento da semana)]."""
    weeks = {}
    for d in sorted(closes):
        y, w, _ = datetime.strptime(d, "%Y-%m-%d").isocalendar()
        weeks[(y, w)] = closes[d]
    return sorted(weeks.items())


def weekly_closes(closes):
    return [c for _, c in weekly_series(closes)]


def streak_info(closes, today):
    """Sequência de semanas consecutivas de alta (+n) ou baixa (-n) no fechamento semanal.
    A semana atual fica de fora enquanto ela não terminou (seg a sex)."""
    series = weekly_series(closes)
    d = datetime.strptime(today, "%Y-%m-%d")
    if d.weekday() < 5 and series and series[-1][0] == tuple(d.isocalendar())[:2]:
        series = series[:-1]
    vals = [c for _, c in series]
    n = sign = 0
    for i in range(len(vals) - 1, 0, -1):
        diff = vals[i] - vals[i - 1]
        s = (diff > 0) - (diff < 0)
        if s == 0 or (sign and s != sign):
            break
        sign = sign or s
        n += 1
    pct = round((vals[-1] / vals[-1 - n] - 1) * 100, 2) if n else None
    return sign * n, pct, [round(v, 2) for v in vals[-8:]]


def sma(vals, n):
    return round(mean(vals[-n:]), 2) if len(vals) >= n else None


def build_row(ticker, sector, idx, res, hist, today):
    for b in res.get("historicalDataPrice") or []:
        if b.get("close") is not None:
            day = datetime.fromtimestamp(b["date"], timezone.utc).strftime("%Y-%m-%d")
            hist.setdefault(ticker, {})[day] = b["close"]
    closes = hist.get(ticker, {})
    daily = [closes[d] for d in sorted(closes)]
    weekly = weekly_closes(closes)
    streak, streak_pct, wk = streak_info(closes, today)
    price = res.get("regularMarketPrice") or (daily[-1] if daily else None)
    return {
        "ticker": ticker,
        "name": res.get("shortName") or ticker,
        "sector": sector,
        "idx": idx,
        "logo": res.get("logourl") or f"https://icons.brapi.dev/icons/{ticker}.svg",
        "price": price,
        "change": res.get("regularMarketChangePercent"),
        "volume": res.get("regularMarketVolume"),
        "d20": sma(daily, 20),
        "d200": sma(daily, 200),
        "w14": sma(weekly, 14),
        "w20": sma(weekly, 20),
        "streak": streak,
        "streak_pct": streak_pct,
        "wk": wk,
        "days": len(daily),
        "weeks": len(weekly),
    }


def statuses(row):
    """Para cada média: 'above' se o preço está acima dela, 'below' se abaixo, None se não há média."""
    p = row.get("price")
    return {k: (None if row.get(k) is None or p is None else ("above" if p > row[k] else "below")) for k in MAS}


def find_changes(rows, prev):
    out = []
    for r in rows:
        before = prev.get(r["ticker"], {})
        for k, now in statuses(r).items():
            if now and before.get(k) and now != before[k]:
                out.append({"ticker": r["ticker"], "ma": k, "to": now, "price": r["price"], "sma": r[k]})
    return out


def main():
    items = []
    for line in open("tickers.txt"):
        if line.strip():
            t, s, i = (line.strip().split(";") + ["", ""])[:3]
            items.append((t.strip(), s.strip() or "Outros", i.strip()))
    today = today_brt()
    hist = json.load(open(HIST)) if os.path.exists(HIST) else {}
    old = {}
    if os.path.exists(OUT):
        old = {r["ticker"]: r for r in json.load(open(OUT)).get("rows", [])}
    rows, stale, limited = [], [], 0
    t0 = time.time()
    for t, sector, idx in items:
        if limited >= 3 or time.time() - t0 > 900:  # desiste cedo: limite estourado ou 15 min
            ok = False
        else:
            try:
                rows.append(build_row(t, sector, idx, fetch(t), hist, today))
                limited, ok = 0, True
            except Exception as e:  # mantém o dado anterior se falhar
                ok = False
                limited = limited + 1 if isinstance(e, RateLimited) else 0
                print(f"{t}: {e}", file=sys.stderr)
            time.sleep(0.3)
        if not ok:
            stale.append(t)
            if t in old:
                old[t]["sector"], old[t]["idx"] = sector, idx
                rows.append(old[t])
    if len(stale) == len(items):
        sys.exit("Nenhum ticker atualizado. Confira o token e o limite da brapi (veja os erros acima).")

    # mudanças: compara com o último dia anterior guardado
    snaps = json.load(open(STATUS)) if os.path.exists(STATUS) else {}
    before = sorted(d for d in snaps if d < today)
    prev_date = before[-1] if before else None
    changes = find_changes(rows, snaps[prev_date]) if prev_date else []
    snaps[today] = {r["ticker"]: statuses(r) for r in rows}
    snaps = {d: snaps[d] for d in sorted(snaps)[-30:]}

    os.makedirs("data", exist_ok=True)
    json.dump(hist, open(HIST, "w"))
    json.dump(snaps, open(STATUS, "w"))
    json.dump(
        {"updated": datetime.now(timezone.utc).isoformat(), "rows": rows,
         "changes": changes, "changes_from": prev_date, "changes_to": today, "stale": stale},
        open(OUT, "w"), ensure_ascii=False,
    )
    print(f"{len(rows)} ativos, {len(stale)} sem atualização, {len(changes)} mudanças")


if __name__ == "__main__":
    main()
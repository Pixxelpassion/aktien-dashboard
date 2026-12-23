"""
Parqet Portfolio Dashboard — Sync-Modul
Holt Holdings via Parqet MCP, berechnet Drawdown + 15J-Rendite via Yahoo Finance,
sendet Discord-Alarme bei Kauf-/Verkaufsmarken.
"""
from __future__ import annotations
import json, time, sqlite3, datetime, re, math
from pathlib import Path
from collections import defaultdict
import requests as http
import yfinance as yf

BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)
DB_PATH = DATA_DIR / "portfolio.db"
# config.json liegt im data/-Ordner (persistiert im Docker-Volume).
CONFIG_PATH = DATA_DIR / "config.json"
OLD_CONFIG_PATH = BASE_DIR / "config.json"  # alter Ort — nur zum Migrieren
MCP_BASE = "https://mcp.parqet.com"
CONNECT_BASE = "https://connect.parqet.com"
UNTAGGED_TAB = "Nicht zugeordnet"


def load_config() -> dict:
    if CONFIG_PATH.exists():
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    if OLD_CONFIG_PATH.exists():
        return json.loads(OLD_CONFIG_PATH.read_text(encoding="utf-8"))
    return {}


def save_config(cfg: dict):
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


# ---------------------------------------------------------------------------
# Parqet MCP Client
# ---------------------------------------------------------------------------

class ParqetMCP:
    def __init__(self, token: str):
        self.token = token
        self._session_id: str | None = None

    def _post(self, method: str, params: dict | None = None) -> dict:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            headers["mcp-session-id"] = self._session_id

        payload = {
            "jsonrpc": "2.0",
            "id": int(time.time() * 1000) % 2**31,
            "method": method,
            "params": params or {},
        }

        resp = http.post(f"{MCP_BASE}/mcp", headers=headers, json=payload, timeout=30)

        sid = resp.headers.get("mcp-session-id") or resp.headers.get("Mcp-Session-Id")
        if sid:
            self._session_id = sid

        ct = resp.headers.get("content-type", "")
        if "text/event-stream" in ct:
            return self._parse_sse(resp.text)

        if resp.status_code >= 400:
            print(f"[MCP] HTTP {resp.status_code}: {resp.text[:300]}")
            return {}

        try:
            return resp.json()
        except Exception:
            return {}

    @staticmethod
    def _parse_sse(text: str) -> dict:
        for line in text.splitlines():
            if line.startswith("data: ") and len(line) > 6:
                try:
                    return json.loads(line[6:])
                except Exception:
                    pass
        return {}

    def initialize(self) -> dict:
        return self._post("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "parqet-dashboard", "version": "1.0"},
        })

    def list_tools(self) -> dict:
        resp = self._post("tools/list")
        # Handle both dict and list responses
        if isinstance(resp, list):
            return {"result": {"tools": resp}}
        return resp

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        return self._post("tools/call", {"name": name, "arguments": arguments or {}})


def _extract_text_content(result: dict) -> str:
    content = result.get("result", {}).get("content", [])
    texts = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            texts.append(item.get("text", ""))
    return "\n".join(texts)


def _parse_json_multiple(text: str) -> dict | list | None:
    """Parse JSON that may contain multiple objects concatenated."""
    text = text.strip()
    if not text:
        return None

    # Try direct parse first (single object)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    # Try to extract multiple JSON objects
    decoder = json.JSONDecoder()
    idx = 0
    objects = []
    while idx < len(text):
        text_slice = text[idx:].lstrip()
        if not text_slice:
            break
        try:
            obj, end_idx = decoder.raw_decode(text_slice)
            # Only keep dict and list objects, skip primitives
            if isinstance(obj, (dict, list)):
                objects.append(obj)
            idx += len(text[idx:]) - len(text_slice) + end_idx
        except json.JSONDecodeError:
            break

    if len(objects) == 1:
        return objects[0]
    elif len(objects) > 1:
        return objects[0]  # Return first meaningful object
    return None


def _parse_holdings_from_text(text: str) -> list[dict]:
    """Try to parse JSON from tool response text."""
    text = text.strip()

    # Try to parse JSON (single or multiple)
    data = _parse_json_multiple(text)
    if data is not None:
        # Handle list of objects
        if isinstance(data, list):
            if len(data) == 1 and isinstance(data[0], dict):
                data = data[0]
            else:
                return data

        # Handle single object
        if isinstance(data, dict):
            for key in ("holdings", "positions", "assets", "items", "data"):
                if key in data and isinstance(data[key], list):
                    return data[key]
            # Might be wrapped in portfolios
            for key in ("portfolios", "portfolio"):
                if key in data:
                    portfolios = data[key]
                    if isinstance(portfolios, list):
                        all_holdings = []
                        for p in portfolios:
                            all_holdings.extend(p.get("holdings", p.get("positions", [])))
                        return all_holdings
                    if isinstance(portfolios, dict):
                        return portfolios.get("holdings", portfolios.get("positions", []))

    # Try to extract JSON block from markdown code fence
    match = re.search(r"```(?:json)?\s*(\[.*?\]|\{.*?\})\s*```", text, re.DOTALL)
    if match:
        try:
            data = _parse_json_multiple(match.group(1))
            if data:
                return _parse_holdings_from_text(json.dumps(data))
        except Exception:
            pass

    return []


def fetch_parqet_tags(access_token: str, portfolio_id: str) -> dict[str, list[str]] | None:
    """Tags je Position ({ISIN/Kuerzel: [Tag, ...]}) aus der Parqet Connect API.
    Der MCP-Server liefert keine Tags. None = Abruf fehlgeschlagen (nicht: keine Tags)."""
    try:
        resp = http.get(f"{CONNECT_BASE}/portfolios/{portfolio_id}/holdings",
                        headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
                        timeout=30)
        resp.raise_for_status()
        tags = {}
        for item in resp.json()["items"]:
            asset = item.get("asset") or {}
            key = (asset.get("isin") or asset.get("symbol") or "").upper().strip()
            if key:
                tags[key] = sorted(t["name"].strip() for t in item.get("tags") or [] if t["name"].strip())
        return tags
    except Exception as e:
        print(f"[Parqet] ⚠️ Tags nicht abrufbar: {str(e)[:150]}")
        return None


def assign_tabs(holdings: list[dict], pf_name: str, tags: dict[str, list[str]] | None,
                previous: dict[str, str]) -> None:
    """Setzt h["portfolio_name"] (= Tab im Dashboard).
    Portfolio ohne Tags: Portfolio-Name. Mit Tags: Tag-Name, ungetaggte Positionen in UNTAGGED_TAB.
    Tags nicht abrufbar: bisherigen Tab behalten, damit ein API-Ausfall nichts umsortiert."""
    def key(h):
        return str(h.get("identifier") or "").upper().strip()

    # Nur gehaltene Positionen zaehlen: ein Tag an einer verkauften Aktie soll kein Portfolio aufteilen
    uses_tags = bool(tags) and any(tags.get(key(h)) for h in holdings if key(h))
    for h in holdings:
        if tags is None:
            h["portfolio_name"] = previous.get(key(h)) or pf_name
        elif uses_tags:
            own = tags.get(key(h))
            h["portfolio_name"] = own[0] if own else UNTAGGED_TAB
        else:
            h["portfolio_name"] = pf_name


def fetch_parqet_holdings(access_token: str) -> list[dict]:
    if not access_token:
        print("[Parqet] ❌ FEHLER: Kein Access Token vorhanden!")
        return []

    client = ParqetMCP(access_token)

    print("[Parqet] Initialisiere MCP-Verbindung...")
    init_resp = client.initialize()
    if "error" in init_resp:
        print(f"[Parqet] ❌ Initialize-Fehler: {init_resp.get('error')}")
    else:
        print(f"[Parqet] ✓ Initialize OK")

    print("[Parqet] Hole Tool-Liste...")
    tools_resp = client.list_tools()
    if isinstance(tools_resp, dict) and "error" in tools_resp:
        print(f"[Parqet] ❌ Tools-Fehler: {tools_resp.get('error')}")
        return []

    tools = tools_resp.get("result", {}).get("tools", []) if isinstance(tools_resp, dict) else (tools_resp if isinstance(tools_resp, list) else [])
    tool_names = [t.get("name", "") if isinstance(t, dict) else str(t) for t in tools]
    print(f"[Parqet] ✓ {len(tools)} Tools gefunden: {tool_names}")

    if not tools:
        print("[Parqet] ⚠️ Keine Tools gefunden — Token ungültig?")
        return []

    # === STRATEGY 1: parqet_list_portfolios + parqet_query_portfolio ===
    if "parqet_list_portfolios" in tool_names:
        print("[Parqet] 📋 Strategie 1: parqet_list_portfolios → Holdings")
        all_holdings = []

        # Step 1: List all portfolios
        print("[Parqet] Rufe parqet_list_portfolios auf...")
        portfolios_resp = client.call_tool("parqet_list_portfolios")
        portfolios_text = _extract_text_content(portfolios_resp)

        try:
            portfolios_data = _parse_json_multiple(portfolios_text) if portfolios_text.strip() else portfolios_resp.get("result", {})
            if isinstance(portfolios_data, dict) and "items" in portfolios_data:
                portfolios = portfolios_data["items"]
            elif isinstance(portfolios_data, list):
                portfolios = portfolios_data
            else:
                portfolios = []

            print(f"[Parqet] ✓ {len(portfolios)} Portfolios gefunden")
            print(f"[Parqet] Portfolio-Daten: {portfolios}")

            # Step 2: For each portfolio, query holdings
            print(f"[Parqet] Prüfe ob 'parqet_query_portfolio' in Tools: {'parqet_query_portfolio' in tool_names}")
            if "parqet_query_portfolio" in tool_names:
                with get_db() as db:
                    previous_tabs = {r["ticker"]: r["portfolio_name"] for r in
                                     db.execute("SELECT ticker, portfolio_name FROM holdings").fetchall()}
                for portfolio in portfolios:
                    if not isinstance(portfolio, dict):
                        continue
                    pf_id = portfolio.get("id", "")
                    pf_name = portfolio.get("name", "")
                    if not pf_id:
                        continue

                    print(f"[Parqet] 📊 Query Holdings für Portfolio '{pf_name}'")
                    holdings_resp = client.call_tool("parqet_query_portfolio", {
                        "portfolioIds": [pf_id],
                        "view": "holdings"
                    })
                    holdings_text = _extract_text_content(holdings_resp)
                    print(f"[Parqet]   Raw response (erste 400 chars): {str(holdings_resp)[:400]}")
                    print(f"[Parqet]   Text response (erste 400 chars): {holdings_text[:400]}")

                    try:
                        holdings_data = _parse_json_multiple(holdings_text) if holdings_text.strip() else holdings_resp.get("result", {})
                        print(f"[Parqet]   Parsed data type: {type(holdings_data).__name__}")

                        holdings = []
                        if isinstance(holdings_data, dict):
                            print(f"[Parqet]   Dict keys: {list(holdings_data.keys())}")
                            if "holdings" in holdings_data:
                                holdings = holdings_data["holdings"]
                            elif "items" in holdings_data:
                                holdings = holdings_data["items"]
                            else:
                                holdings = list(holdings_data.values())
                        elif isinstance(holdings_data, list):
                            holdings = holdings_data

                        if holdings:
                            # Debug: Print complete holding structure from first item
                            if holdings and isinstance(holdings[0], dict):
                                print(f"[Parqet]   DEBUG — Komplettes Holding-Objekt (erstes):")
                                print(f"[Parqet]   Keys: {list(holdings[0].keys())}")
                                print(f"[Parqet]   Daten: {json.dumps(holdings[0], indent=2)[:1500]}")  # Erste 1500 Zeichen

                            # Tab zuordnen: Tag aus Parqet, sonst Portfolio-Name
                            holdings = [h for h in holdings if isinstance(h, dict)]
                            assign_tabs(holdings, pf_name, fetch_parqet_tags(access_token, pf_id), previous_tabs)
                            all_holdings.extend(holdings)
                            tabs = sorted({h["portfolio_name"] for h in holdings})
                            print(f"[Parqet]   ✓ {len(holdings)} Holdings aus '{pf_name}' hinzugefügt (Tabs: {tabs})")
                        else:
                            print(f"[Parqet]   ⚠️ Keine Holdings in dieser Antwort")
                    except Exception as e:
                        print(f"[Parqet]   ❌ Fehler: {str(e)[:150]}")

            if all_holdings:
                print(f"[Parqet] ✅ Insgesamt {len(all_holdings)} Holdings gesammelt")
                return all_holdings

        except json.JSONDecodeError as e:
            print(f"[Parqet] ⚠️ JSON-Parse-Fehler: {e}")

    print("[Parqet] ❌ Konnte keine strukturierten Holdings-Daten extrahieren.")
    return []


def fetch_exchange_rates() -> dict:
    """Fetch current exchange rates from Yahoo Finance."""
    print("[Yahoo] Hole Wechselkurse...")
    rates = {}

    # Wichtigste Währungspaare (vs EUR)
    pairs = [
        ("EURUSD=X", "USD"),
        ("EURDKK=X", "DKK"),
        ("EURGBP=X", "GBP"),
        ("EURSEK=X", "SEK"),
        ("EURCHF=X", "CHF"),
        ("EURJPY=X", "JPY"),
        ("EURCNY=X", "CNY"),
        ("EURINR=X", "INR"),
        ("EURHKD=X", "HKD"),
        ("EURSGD=X", "SGD"),
        ("EURCAD=X", "CAD"),
        ("EURAUD=X", "AUD"),
        ("EURKRW=X", "KRW"),
        ("EURBRL=X", "BRL"),
    ]

    for ticker, currency in pairs:
        try:
            data = yf.Ticker(ticker)
            hist = data.history(period="1d")
            if not hist.empty:
                rate = float(hist["Close"].iloc[-1])
                rates[currency] = rate
                print(f"[Yahoo] ✓ EUR/{currency} = {rate:.4f}")
        except Exception as e:
            print(f"[Yahoo] ⚠️ Fehler bei {currency}: {e}")

    return rates


def _maybe_alert(cfg: dict, webhook: str, title: str, desc: str, color: int = 0xF59E0B):
    """Discord-Alarm, aber hoechstens alle 6 Stunden (gegen Spam beim haeufigen Keepalive)."""
    now = time.time()
    if now - cfg.get("parqet_last_fail_alert_at", 0) < 6 * 3600:
        return
    cfg["parqet_last_fail_alert_at"] = now
    save_config(cfg)
    send_discord_message(webhook, title, desc, color)


def refresh_token_if_needed(cfg: dict, force: bool = False) -> dict:
    expires_at = cfg.get("parqet_token_expires_at", 0)
    refresh = cfg.get("parqet_refresh_token", "")
    if not refresh:
        return cfg
    # Normal: nur erneuern wenn der Access-Token bald ablaeuft. force=True (Keepalive)
    # erneuert immer und rotiert so den refresh_token, damit er nie "einschlaeft".
    if not force and time.time() < expires_at - 300:
        return cfg

    print("[OAuth] Erneuere Access Token...")
    webhook = cfg.get("discord_webhook_url", "")
    try:
        resp = http.post("https://connect.parqet.com/oauth2/token", data={
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "client_id": "019c28d5-e0a0-703f-a790-10c15c2310ee",
        }, timeout=15)
    except Exception as e:
        # Vorübergehender Netzwerkfehler — nächster Versuch läuft automatisch.
        print(f"[OAuth] Netzwerkfehler beim Erneuern: {e}")
        _maybe_alert(
            cfg, webhook,
            "⚠️ Parqet: Token-Erneuerung gestört",
            f"Die Verbindung zu Parqet war kurz nicht erreichbar (`{e}`). "
            f"Der nächste Versuch läuft automatisch — vermutlich nichts zu tun.",
        )
        return cfg

    if resp.status_code == 200:
        data = resp.json()
        cfg["parqet_access_token"] = data.get("access_token", cfg.get("parqet_access_token", ""))
        cfg["parqet_refresh_token"] = data.get("refresh_token", refresh)
        cfg["parqet_token_expires_at"] = int(time.time()) + data.get("expires_in", 3600)
        cfg["parqet_last_refresh_ok"] = True
        save_config(cfg)
        print("[OAuth] Token erneuert.")
    else:
        # Echte Auth-Fehler (Dauer-Schlüssel abgelaufen/ungültig) — Aktion nötig.
        print(f"[OAuth] Fehler beim Erneuern: {resp.status_code} {resp.text[:200]}")
        cfg["parqet_last_refresh_ok"] = False
        save_config(cfg)
        _maybe_alert(
            cfg, webhook,
            "🔴 Parqet-Verbindung abgelaufen — Aktion nötig",
            f"Die automatische Token-Erneuerung ist fehlgeschlagen (HTTP {resp.status_code}). "
            f"Der Dauer-Schlüssel ist abgelaufen.\n\n"
            f"**Bitte einmal lokal neu mit Parqet verbinden** und den Token auf den Server "
            f"übertragen (die bekannte 2-Minuten-Prozedur). Bis dahin pausiert der Sync.",
            color=0xEF4444,
        )

    return cfg


# ---------------------------------------------------------------------------
# Yahoo Finance — historische Daten
# ---------------------------------------------------------------------------

def _yahoo_history(ticker: str, years: int = 16) -> tuple[list[dict], str]:
    """Liefert (Kurse, Waehrung). Waehrung kommt von Yahoo selbst (fast_info),
    nicht aus dem ISIN-Praefix geraten — u.a. weil Londoner Aktien in Pence
    (GBp/GBX) notiert werden, nicht in Pfund (GBP), sonst waere die Umrechnung
    um Faktor 100 falsch."""
    try:
        t = yf.Ticker(ticker)
        raw_currency = ""
        try:
            fi = t.fast_info
            c = fi.get("currency") if hasattr(fi, "get") else None
            if c:
                raw_currency = str(c)
        except Exception:
            pass

        # auto_adjust=False -> "Close" ist nur split-bereinigt (Dividenden NICHT
        # herausgerechnet) = der tatsächliche Kurs von damals. So entspricht die
        # 15J-Rendite dem Kursvergleich ("wo stand die Aktie") statt Total Return.
        hist = t.history(period=f"{years}y", interval="1mo", auto_adjust=False)
        if hist.empty:
            return [], raw_currency

        # Yahoo meldet Pence als "GBp" (kleines p!) oder vereinzelt "GBX" — nur das ist
        # Pence. Echtes "GBP" (Grossbuchstaben) bleibt unangetastet.
        is_pence = raw_currency == "GBp" or raw_currency.upper() == "GBX"
        divisor = 100.0 if is_pence else 1.0
        currency = "GBP" if is_pence else raw_currency

        prices = [
            {"date": str(idx.date()), "price": float(row["Close"]) / divisor}
            for idx, row in hist.iterrows()
            if not row["Close"] != row["Close"]  # skip NaN
        ]
        return prices, currency
    except Exception as e:
        print(f"[Yahoo] Fehler bei {ticker}: {e}")
        return [], ""


def _looks_like_isin(s: str) -> bool:
    return bool(s) and len(s) == 12 and s[:2].isalpha() and s[2:].isalnum()


def _openfigi_ticker(isin: str) -> str | None:
    """ISIN -> Yahoo-Ticker via OpenFIGI (kostenlos). US-Notierung bevorzugt."""
    try:
        r = http.post("https://api.openfigi.com/v3/mapping",
                      json=[{"idType": "ID_ISIN", "idValue": isin}], timeout=12)
        if r.status_code == 200:
            data = r.json()
            entries = data[0].get("data") if (data and isinstance(data, list) and data[0]) else None
            if entries:
                us = [e for e in entries if e.get("exchCode") == "US" and e.get("ticker")]
                pick = us[0] if us else entries[0]
                return pick.get("ticker")
    except Exception as e:
        print(f"[OpenFIGI] Fehler {isin}: {e}")
    return None


def _resolve_symbol(isin: str) -> str | None:
    """Gecachte ISIN->Symbol-Auflösung (symbol_cache-Tabelle)."""
    with get_db() as db:
        row = db.execute("SELECT symbol FROM symbol_cache WHERE isin=?", (isin,)).fetchone()
        if row:
            return row["symbol"] or None
    sym = _openfigi_ticker(isin)
    if sym:
        with get_db() as db:
            db.execute("INSERT OR REPLACE INTO symbol_cache (isin, symbol, updated_at) VALUES (?,?,datetime('now'))",
                       (isin, sym))
    return sym


def fetch_price_history(ticker: str, years: int = 16) -> tuple[list[dict], str]:
    """Liefert (Kurse, Waehrung) — Waehrung stammt von Yahoo, nicht vom ISIN-Praefix."""
    prices, currency = _yahoo_history(ticker, years)
    if prices:
        return prices, currency
    # Yahoo kennt die ISIN nicht -> via OpenFIGI das Symbol auflösen (gecacht) und erneut versuchen
    if _looks_like_isin(ticker):
        sym = _resolve_symbol(ticker)
        if sym and sym != ticker:
            print(f"[Yahoo] {ticker} -> {sym} (OpenFIGI)")
            return _yahoo_history(sym, years)
    return prices, currency


def cut_spliced_history(prices: list[dict], max_jump: float = 20.0) -> list[dict]:
    """Yahoo fuehrt manche Krypto-Symbole erst fuer einen anderen Coin und haengt den neuen an
    (TIA-USD: bis 2024 ~0,01 $, ab 2025 Celestia ~2,70 $). Alles vor dem letzten Monatssprung
    > max_jump verwerfen, sonst sind Drawdown und Rendite Unsinn."""
    s = sorted(prices, key=lambda x: x["date"])
    start = 0
    for i in range(1, len(s)):
        a, b = s[i - 1]["price"], s[i]["price"]
        if a > 0 and b > 0 and (b / a > max_jump or a / b > max_jump):
            start = i
    return s[start:]


def calc_drawdown_metrics(prices: list[dict]) -> dict:
    if len(prices) < 6:
        return {"avg_drawdown_pct": None, "max_drawdown_pct": None, "current_drawdown_pct": None}

    values = [p["price"] for p in sorted(prices, key=lambda x: x["date"])]

    # Peak-to-trough drawdown calculation
    drawdowns: list[float] = []
    peak = values[0]
    trough = values[0]
    in_dd = False

    for v in values[1:]:
        if v >= peak:
            if in_dd:
                drawdowns.append((trough - peak) / peak * 100)
                in_dd = False
            peak = v
            trough = v
        else:
            in_dd = True
            trough = min(trough, v)

    if in_dd:
        drawdowns.append((trough - peak) / peak * 100)

    avg_dd = sum(drawdowns) / len(drawdowns) if drawdowns else 0.0
    max_dd = min(drawdowns) if drawdowns else 0.0

    # Current drawdown vs. all-time high
    all_time_peak = max(values)
    current_dd = (values[-1] - all_time_peak) / all_time_peak * 100 if all_time_peak > 0 else 0.0

    return {
        "avg_drawdown_pct": round(avg_dd, 2),
        "max_drawdown_pct": round(max_dd, 2),
        "current_drawdown_pct": round(current_dd, 2),
    }


def calc_15y_return(prices: list[dict]) -> dict:
    if not prices:
        return {"return_15y_pct": None, "return_15y_cagr": None}

    sorted_prices = sorted(prices, key=lambda x: x["date"])
    today = datetime.date.today()
    # "vor 15 Jahren" = derselbe Kalendermonat vor 15 Jahren (Monats-Bar dieses Monats),
    # nicht der erste Monat danach — sonst springt der Startpunkt einen Monat zu weit.
    target_date = datetime.date(today.year - 15, today.month, 1)

    start_entry = None
    actual_years = 15.0
    for p in sorted_prices:
        pd = datetime.date.fromisoformat(p["date"])
        if pd >= target_date:
            start_entry = p
            actual_years = max((today - pd).days / 365.25, 0.5)
            break

    if start_entry is None:
        start_entry = sorted_prices[0]
        actual_years = max(
            (today - datetime.date.fromisoformat(sorted_prices[0]["date"])).days / 365.25, 0.5
        )

    start_price = start_entry["price"]
    end_price = sorted_prices[-1]["price"]

    if start_price <= 0:
        return {"return_15y_pct": None, "return_15y_cagr": None}

    total_ret = (end_price / start_price - 1) * 100
    cagr = ((end_price / start_price) ** (1 / actual_years) - 1) * 100

    return {
        "return_15y_pct": round(total_ret, 2),
        "return_15y_cagr": round(cagr, 2),
    }


# ---------------------------------------------------------------------------
# Discord
# ---------------------------------------------------------------------------

# ISIN-Prefix → Währung (wie im Frontend), und Symbol-Map
CURRENCY_MAP = {
    'US':'USD','DK':'DKK','DE':'EUR','FR':'EUR','NL':'EUR','GB':'GBP','SE':'SEK',
    'CH':'CHF','JP':'JPY','HK':'HKD','SG':'SGD','CA':'CAD','AU':'AUD','KY':'USD',
    'IE':'EUR','BM':'USD','CN':'CNY','KR':'KRW','BR':'BRL','IN':'INR',
}
CURRENCY_SYMBOLS = {'USD':'$','DKK':'kr','GBP':'£','SEK':'kr','CHF':'CHF','JPY':'¥',
                    'CNY':'¥','INR':'₹','EUR':'€','HKD':'HK$','SGD':'S$','CAD':'C$',
                    'AUD':'A$','KRW':'₩','BRL':'R$'}

def is_crypto(isin: str) -> bool:
    """Krypto hat bei Parqet keine ISIN, dort steht nur das Kuerzel (BTC, CHZ, ...)."""
    return not _looks_like_isin(isin or "")


def currency_for(isin: str, override: str = "") -> str:
    if override:
        return override.upper()
    # Krypto: immer USD (sonst wuerde z. B. CHZ ueber das Praefix "CH" zu CHF)
    if is_crypto(isin):
        return 'USD'
    return CURRENCY_MAP.get(isin[:2].upper(), 'USD')


# Krypto-Kuerzel, die Yahoo nicht unter "<KUERZEL>-USD" fuehrt. "" = keine Yahoo-Quelle
# (ONE ist bei Yahoo Harmony, im Portfolio aber BigONE).
CRYPTO_YAHOO_SYMBOLS = {"SUI": "SUI20947-USD", "RON": "RON14101-USD",
                        "ONE": "", "BEST": "", "VSN": ""}


def yahoo_symbol_for(ticker: str, isin: str, override: str = "") -> str:
    """Yahoo-Symbol fuer Kurshistorie. Manuelles Symbol hat Vorrang, "-" = keine Quelle."""
    override = (override or "").strip().upper()
    if override:
        return "" if override == "-" else override
    if is_crypto(isin):
        return CRYPTO_YAHOO_SYMBOLS.get(ticker, f"{ticker}-USD")
    return ticker


def target_to_eur(target: float | None, target_currency: str, rates: dict) -> float | None:
    """Marken sind in EUR (Altbestand, target_currency leer) oder in target_currency gespeichert."""
    if target is None or not target_currency or target_currency == "EUR":
        return target
    return target / (rates.get(target_currency) or 1.0)

def currency_symbol(code: str) -> str:
    return CURRENCY_SYMBOLS.get((code or '').upper(), code or '')


def fmt_price(v: float) -> str:
    """Kurs ab 1 mit 2 Nachkommastellen, darunter 4 gueltige Ziffern (Krypto wie VET)."""
    a = abs(v or 0)
    d = 2 if (a == 0 or a >= 1) else min(8, max(2, math.ceil(-math.log10(a)) + 3))
    s = f"{v:.{d}f}"
    if d > 2:  # 0.5000 -> 0.50, wie im Dashboard
        s = s.rstrip("0")
        s += "0" * max(0, 2 - len(s.split(".")[1]))
    return s


def send_discord_alert(webhook_url: str, ticker: str, alarm_type: str, price: float, target: float, name: str = "", currency: str = "€"):
    """price/target sind bereits in der anzuzeigenden Währung; `currency` ist das Symbol."""
    if not webhook_url:
        return
    is_buy = alarm_type == "buy"
    color = 0x22C55E if is_buy else 0xEF4444
    emoji = "🟢" if is_buy else "🔴"
    label = "KAUFSIGNAL" if is_buy else "VERKAUFSSIGNAL"
    direction = "über die Kaufmarke gestiegen" if is_buy else "unter die Verkaufsmarke gefallen"
    display = name or ticker  # Name bevorzugen, ISIN/Ticker als Fallback

    payload = {
        "embeds": [{
            "title": f"{emoji} {label}: {display}",
            "description": f"**{display}** ist {direction}.",
            "color": color,
            "fields": [
                {"name": "Aktueller Kurs", "value": f"{fmt_price(price)} {currency}", "inline": True},
                {"name": "Zielmarke", "value": f"{fmt_price(target)} {currency}", "inline": True},
                {"name": "ISIN/Ticker", "value": ticker, "inline": True},
            ],
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
            "footer": {"text": "Parqet Dashboard · Automatischer Alarm"},
        }]
    }
    try:
        r = http.post(webhook_url, json=payload, timeout=10)
        if r.status_code not in (200, 204):
            print(f"[Discord] HTTP {r.status_code}: {r.text[:200]}")
    except Exception as e:
        print(f"[Discord] Fehler: {e}")


def send_discord_message(webhook_url: str, title: str, description: str, color: int = 0xF59E0B):
    """Generische System-Nachricht (z. B. Frühwarnung bei Token-Problemen)."""
    if not webhook_url:
        return
    payload = {
        "embeds": [{
            "title": title,
            "description": description,
            "color": color,
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
            "footer": {"text": "Parqet Dashboard · System"},
        }]
    }
    try:
        r = http.post(webhook_url, json=payload, timeout=10)
        if r.status_code not in (200, 204):
            print(f"[Discord] HTTP {r.status_code}: {r.text[:200]}")
    except Exception as e:
        print(f"[Discord] Fehler: {e}")


# ---------------------------------------------------------------------------
# Main Sync
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Snapshots: Portfolio einfrieren und hypothetisch weiterverfolgen
# ---------------------------------------------------------------------------

def _yahoo_daily(symbol: str, start: str) -> tuple[list[dict], str]:
    """Tagesschlusskurse ab `start` (YYYY-MM-DD) in Yahoo-Waehrung; Pence -> GBP wie bei _yahoo_history."""
    try:
        t = yf.Ticker(symbol)
        raw_currency = ""
        try:
            c = t.fast_info.get("currency")
            if c:
                raw_currency = str(c)
        except Exception:
            pass
        hist = t.history(start=start, interval="1d", auto_adjust=False)
        if hist.empty:
            return [], raw_currency
        is_pence = raw_currency == "GBp" or raw_currency.upper() == "GBX"
        divisor = 100.0 if is_pence else 1.0
        prices = [{"date": str(idx.date()), "price": float(row["Close"]) / divisor}
                  for idx, row in hist.iterrows() if row["Close"] == row["Close"]]
        return prices, ("GBP" if is_pence else raw_currency)
    except Exception as e:
        print(f"[Snapshot] Yahoo-Fehler {symbol}: {e}")
        return [], ""


def create_snapshot(portfolio_name: str, name: str = "") -> int | None:
    """Aktuelle Positionen eines Portfolios samt Annotationen einfrieren. Liefert die Snapshot-ID."""
    with get_db() as db:
        rows = db.execute("""
            SELECT h.ticker, h.name, h.isin, h.quantity, h.purchase_price, h.current_price,
                   a.stock_type, a.sector, a.country, a.notes, a.report_url, a.position_size,
                   a.typical_drawdown, a.currency_override, a.buy_target, a.sell_target,
                   a.target_currency, a.yahoo_symbol,
                   m.avg_drawdown_pct, m.max_drawdown_pct, m.current_drawdown_pct,
                   m.return_15y_pct, m.return_15y_cagr
            FROM holdings h
            LEFT JOIN annotations a ON a.ticker = h.ticker
            LEFT JOIN metrics     m ON m.ticker = h.ticker
            WHERE h.portfolio_name = ? AND h.quantity > 0
        """, (portfolio_name,)).fetchall()
        if not rows:
            return None
        if not name:
            name = f"📸 {portfolio_name} · {datetime.date.today().strftime('%d.%m.%Y')}"
        snap_id = db.execute("INSERT INTO snapshots (name, source_portfolio) VALUES (?, ?)",
                             (name, portfolio_name)).lastrowid
        value = 0.0
        for r in rows:
            symbol = yahoo_symbol_for(r["ticker"], r["isin"] or "", r["yahoo_symbol"] or "")
            db.execute("""
                INSERT INTO snapshot_positions
                    (snapshot_id, ticker, name, isin, quantity, purchase_price, price_at_snapshot,
                     current_price, yahoo_symbol, stock_type, sector, country, notes, report_url,
                     position_size, typical_drawdown, currency_override, buy_target, sell_target,
                     target_currency, avg_drawdown_pct, max_drawdown_pct, current_drawdown_pct,
                     return_15y_pct, return_15y_cagr)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (snap_id, r["ticker"], r["name"], r["isin"], r["quantity"], r["purchase_price"],
                  r["current_price"], r["current_price"], symbol,
                  r["stock_type"] or "", r["sector"] or "", r["country"] or "", r["notes"] or "",
                  r["report_url"] or "", r["position_size"] or "", r["typical_drawdown"],
                  r["currency_override"] or "", r["buy_target"], r["sell_target"],
                  r["target_currency"] or "", r["avg_drawdown_pct"], r["max_drawdown_pct"],
                  r["current_drawdown_pct"], r["return_15y_pct"], r["return_15y_cagr"]))
            value += (r["quantity"] or 0) * (r["current_price"] or 0)
        db.execute("INSERT INTO snapshot_value_history (snapshot_id, date, value_eur) VALUES (?, ?, ?)",
                   (snap_id, datetime.date.today().isoformat(), value))
    print(f"[Snapshot] '{name}' mit {len(rows)} Positionen angelegt (Wert {value:.2f} EUR).")
    return snap_id


def update_snapshots():
    """Kurse aller Snapshots ueber Yahoo fortschreiben und Wertverlauf seit Stichtag neu berechnen.
    Ohne Yahoo-Quelle bleibt eine Position auf dem Kurs vom Stichtag stehen (price_ok = 0).
    Umrechnung nach EUR mit dem aktuellen Wechselkurs (Naeherung wie beim Historien-Chart)."""
    with get_db() as db:
        snaps = db.execute("SELECT id, name, created_at FROM snapshots").fetchall()
        rates = {r["currency"]: r["rate"] for r in
                 db.execute("SELECT currency, rate FROM exchange_rates").fetchall()}
    rates["EUR"] = 1.0

    for snap in snaps:
        start = snap["created_at"][:10]
        with get_db() as db:
            positions = db.execute("SELECT * FROM snapshot_positions WHERE snapshot_id=?",
                                   (snap["id"],)).fetchall()
        print(f"[Snapshot] Aktualisiere '{snap['name']}' ({len(positions)} Positionen)...")

        series = []  # (Menge, Kurs am Stichtag in EUR, {Datum: Kurs in EUR} oder None)
        for p in positions:
            symbol = p["yahoo_symbol"] or ""
            daily, curr = _yahoo_daily(symbol, start) if symbol else ([], "")
            rate = rates.get(curr) if curr else None
            if daily and rate:
                by_date = {d["date"]: d["price"] / rate for d in daily}
                monthly, _ = fetch_price_history(symbol, years=16)
                if monthly and is_crypto(p["isin"]):
                    monthly = cut_spliced_history(monthly)
                dd = calc_drawdown_metrics(monthly) if monthly else {}
                ret = calc_15y_return(monthly) if monthly else {}
                with get_db() as db:
                    db.execute("""
                        UPDATE snapshot_positions SET current_price=?, price_ok=1,
                            avg_drawdown_pct=COALESCE(?, avg_drawdown_pct),
                            max_drawdown_pct=COALESCE(?, max_drawdown_pct),
                            current_drawdown_pct=COALESCE(?, current_drawdown_pct),
                            return_15y_pct=COALESCE(?, return_15y_pct),
                            return_15y_cagr=COALESCE(?, return_15y_cagr)
                        WHERE snapshot_id=? AND ticker=?
                    """, (daily[-1]["price"] / rate, dd.get("avg_drawdown_pct"), dd.get("max_drawdown_pct"),
                          dd.get("current_drawdown_pct"), ret.get("return_15y_pct"),
                          ret.get("return_15y_cagr"), snap["id"], p["ticker"]))
                series.append((p["quantity"] or 0, p["price_at_snapshot"] or 0, by_date))
            else:
                if symbol:
                    print(f"[Snapshot]   {p['ticker']}: keine Kurse ({symbol}) — bleibt auf Stichtagskurs")
                with get_db() as db:
                    db.execute("UPDATE snapshot_positions SET current_price=price_at_snapshot, price_ok=0 "
                               "WHERE snapshot_id=? AND ticker=?", (snap["id"], p["ticker"]))
                series.append((p["quantity"] or 0, p["price_at_snapshot"] or 0, None))

        # Wertverlauf: je Tag Summe aus Menge x Kurs, Luecken (Wochenende bei Aktien) mit
        # dem letzten bekannten Kurs gefuellt, vor dem ersten Kurs der Stichtagskurs
        dates = sorted({d for _, _, by_date in series if by_date for d in by_date})
        last = [base for _, base, _ in series]
        history = []
        for d in dates:
            total = 0.0
            for i, (qty, _, by_date) in enumerate(series):
                if by_date and d in by_date:
                    last[i] = by_date[d]
                total += qty * last[i]
            history.append((d, total))
        with get_db() as db:
            if history:
                db.execute("DELETE FROM snapshot_value_history WHERE snapshot_id=?", (snap["id"],))
                db.executemany("INSERT INTO snapshot_value_history (snapshot_id, date, value_eur) VALUES (?,?,?)",
                               [(snap["id"], d, v) for d, v in history])
            db.execute("UPDATE snapshots SET updated_at=datetime('now') WHERE id=?", (snap["id"],))
    if snaps:
        print(f"[Snapshot] ✓ {len(snaps)} Snapshot(s) aktualisiert")


def _normalize_holding(h: dict) -> dict | None:
    """Normalize Parqet API response into a flat dict."""

    # Extract ticker/identifier
    ticker = (
        h.get("identifier") or
        h.get("ticker") or h.get("symbol") or h.get("isin") or
        h.get("assetTicker") or h.get("wkn") or ""
    ).upper().strip()

    # For crypto, use the identifier as ticker if no better option
    if not ticker and h.get("assetType") == "crypto":
        ticker = h.get("name", "").upper().strip()

    if not ticker:
        return None

    purchase_price = float(
        h.get("purchasePrice") or h.get("avgBuyPrice") or
        h.get("averageBuyPrice") or h.get("buyPrice") or h.get("averagePrice") or 0
    )
    current_price = float(
        h.get("currentPrice") or h.get("lastPrice") or
        h.get("price") or h.get("marketPrice") or h.get("recentPrice") or 0
    )

    # Rendite selbst aus Einstand/Kurs berechnen — Parqet liefert die
    # Rendite-Felder oft nicht (dann stand +/- immer auf 0,00 %).
    # Fallback: ein evtl. doch geliefertes Parqet-Feld.
    parqet_ret = float(
        h.get("returnPct") or h.get("return_pct") or
        h.get("totalReturn") or h.get("return") or h.get("performance") or 0
    )
    if purchase_price > 0 and current_price > 0:
        total_return_pct = (current_price / purchase_price - 1) * 100
    else:
        total_return_pct = parqet_ret

    return {
        "ticker": ticker,
        "name": h.get("name") or h.get("nickname") or h.get("assetName") or h.get("title") or ticker,
        "isin": h.get("isin") or h.get("identifier") or "",
        "quantity": float(h.get("quantity") or h.get("shares") or h.get("amount") or h.get("position") or 0),
        "purchase_price": purchase_price,
        "current_price": current_price,
        "current_value": float(
            h.get("currentValue") or h.get("totalValue") or
            h.get("marketValue") or h.get("value") or 0
        ),
        "total_return_pct": total_return_pct,
        "weight": float(
            h.get("weight") or h.get("portfolioWeight") or
            h.get("allocation") or 0
        ),
        "portfolio_name": h.get("portfolio_name") or "",
    }


def fetch_current_quote(symbol: str) -> tuple:
    """Aktuellen Kurs + Währung eines Symbols von Yahoo holen. (price, currency)."""
    price, curr = None, ""
    try:
        t = yf.Ticker(symbol)
        try:
            fi = t.fast_info
            lp = fi["lastPrice"] if "lastPrice" in fi else None
            if lp:
                price = float(lp)
            c = fi.get("currency") if hasattr(fi, "get") else None
            if c:
                curr = str(c)
        except Exception:
            pass
        if not price:
            h = t.history(period="5d", interval="1d", auto_adjust=True)
            if not h.empty:
                price = float(h["Close"].dropna().iloc[-1])
    except Exception as e:
        print(f"[Watchlist] Kurs-Fehler {symbol}: {e}")
    return price, curr


def sync_watchlist():
    """Watchlist-Werte aktualisieren: Kurs, Drawdown/CAGR-Historie und Alarme."""
    cfg = load_config()
    discord_url = cfg.get("discord_webhook_url", "")
    today_str = datetime.date.today().isoformat()

    with get_db() as db:
        items = [(r["symbol"], r["name"]) for r in
                 db.execute("SELECT symbol, name FROM watchlist").fetchall()]

    print(f"[Watchlist] {len(items)} Werte werden aktualisiert...")
    for symbol, name in items:
        disp_name = name or symbol
        price, curr = fetch_current_quote(symbol)
        hist, _ = fetch_price_history(symbol)
        dd = calc_drawdown_metrics(hist)
        ret = calc_15y_return(hist)

        with get_db() as db:
            db.execute("""
                UPDATE watchlist SET current_price=?, currency=COALESCE(NULLIF(?,''), currency),
                    avg_drawdown_pct=?, max_drawdown_pct=?, current_drawdown_pct=?,
                    return_15y_cagr=?, return_15y_pct=?, synced_at=datetime('now')
                WHERE symbol=?
            """, (price or 0, curr, dd["avg_drawdown_pct"], dd["max_drawdown_pct"],
                  dd["current_drawdown_pct"], ret["return_15y_cagr"], ret["return_15y_pct"], symbol))

            row = db.execute("SELECT buy_target, sell_target, currency FROM watchlist WHERE symbol=?", (symbol,)).fetchone()
            buy_t, sell_t = row["buy_target"], row["sell_target"]
            p = price or 0
            # Watchlist-Kurse sind bereits nativ -> keine Umrechnung, nur Währungssymbol
            wcurr = row["currency"] or ""
            sym = currency_symbol(wcurr) or wcurr or "€"

            # Stop-Loss/Ausbruch-Logik (wie im Portfolio)
            if buy_t and p >= buy_t:
                if not db.execute("SELECT 1 FROM alarm_log WHERE ticker=? AND alarm_type='buy' AND date(triggered_at)=?",
                                  (symbol, today_str)).fetchone():
                    db.execute("INSERT INTO alarm_log (ticker, alarm_type, price, currency, display_price) VALUES (?, 'buy', ?, ?, ?)",
                               (symbol, p, wcurr, p))
                    send_discord_alert(discord_url, symbol, "buy", p, buy_t, disp_name, sym)
                    print(f"[Watchlist-Alarm] KAUF {symbol} {fmt_price(p)} >= {fmt_price(buy_t)}")
            if sell_t and p <= sell_t:
                if not db.execute("SELECT 1 FROM alarm_log WHERE ticker=? AND alarm_type='sell' AND date(triggered_at)=?",
                                  (symbol, today_str)).fetchone():
                    db.execute("INSERT INTO alarm_log (ticker, alarm_type, price, currency, display_price) VALUES (?, 'sell', ?, ?, ?)",
                               (symbol, p, wcurr, p))
                    send_discord_alert(discord_url, symbol, "sell", p, sell_t, disp_name, sym)
                    print(f"[Watchlist-Alarm] VERK {symbol} {fmt_price(p)} <= {fmt_price(sell_t)}")
    print("[Watchlist] fertig.")


def run_sync():
    print(f"\n{'='*50}")
    print(f"[Sync] Start: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"{'='*50}")

    # Snapshots zuerst: haengen nicht an Parqet und sollen auch laufen, wenn der Token klemmt
    try:
        update_snapshots()
    except Exception as e:
        print(f"[Snapshot] Fehler beim Aktualisieren: {e}")

    cfg = load_config()
    cfg = refresh_token_if_needed(cfg)

    access_token = cfg.get("parqet_access_token", "")
    if not access_token:
        print("[Sync] Kein Access Token — bitte zuerst Parqet verbinden.")
        return False

    # === STEP 0: Fetch exchange rates ===
    rates = fetch_exchange_rates()
    if rates:
        with get_db() as db:
            for currency, rate in rates.items():
                db.execute(
                    "INSERT INTO exchange_rates (currency, rate, updated_at) VALUES (?, ?, datetime('now')) ON CONFLICT(currency) DO UPDATE SET rate = excluded.rate, updated_at = excluded.updated_at",
                    (currency, rate)
                )
        print(f"[Sync] ✓ {len(rates)} Wechselkurse aktualisiert")

    # --- Step 1: Fetch holdings from Parqet ---
    raw_holdings = fetch_parqet_holdings(access_token)
    holdings = [n for h in raw_holdings if (n := _normalize_holding(h)) is not None]

    if not holdings:
        print("[Sync] Keine Holdings-Daten — Sync abgebrochen.")
        return False

    print(f"[Sync] {len(holdings)} normalisierte Positionen")

    # --- Step 2: Persist holdings in DB ---
    print(f"[Sync] Sample holdings (erste 3): {holdings[:3] if holdings else 'keine'}")
    with get_db() as db:
        saved_count = 0
        for h in holdings:
            portfolio_name = h.get("portfolio_name", "")
            if portfolio_name:
                saved_count += 1
            db.execute("""
                INSERT INTO holdings
                    (ticker, name, isin, quantity, purchase_price,
                     current_price, current_value, total_return_pct, weight, portfolio_name, synced_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,datetime('now'))
                ON CONFLICT(ticker) DO UPDATE SET
                    name            = excluded.name,
                    quantity        = excluded.quantity,
                    purchase_price  = excluded.purchase_price,
                    current_price   = excluded.current_price,
                    current_value   = excluded.current_value,
                    total_return_pct= excluded.total_return_pct,
                    weight          = excluded.weight,
                    portfolio_name  = excluded.portfolio_name,
                    synced_at       = datetime('now')
            """, (
                h["ticker"], h["name"], h["isin"],
                h["quantity"], h["purchase_price"],
                h["current_price"], h["current_value"],
                h["total_return_pct"], h["weight"], portfolio_name,
            ))
        print(f"[Sync] ✓ {saved_count} Holdings mit Portfolio-Namen gespeichert")

        # --- Cleanup: Lösche Holdings, die Parqet nicht mehr sendet (verkaufte Positionen) ---
        tickers_current = [h["ticker"] for h in holdings]
        placeholders = ",".join("?" * len(tickers_current))
        deleted_count = db.execute(
            f"DELETE FROM holdings WHERE ticker NOT IN ({placeholders})",
            tickers_current
        ).rowcount
        if deleted_count > 0:
            print(f"[Sync] ✓ {deleted_count} alte/verkaufte Positionen gelöscht")

    # --- Step 3: Fetch historical data + compute metrics ---
    with get_db() as db:
        fx_rates = {r["currency"]: r["rate"] for r in
                    db.execute("SELECT currency, rate FROM exchange_rates").fetchall()}

    # portfolio_name -> { "YYYY-MM": kumulierter Wert in EUR }
    history: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))

    with get_db() as db:
        symbol_overrides = {r["ticker"]: r["yahoo_symbol"] or "" for r in
                            db.execute("SELECT ticker, yahoo_symbol FROM annotations").fetchall()}

    for h in holdings:
        ticker = h["ticker"]
        symbol = yahoo_symbol_for(ticker, h["isin"], symbol_overrides.get(ticker, ""))
        print(f"[Yahoo] Historische Daten für {ticker} ({symbol or 'keine Quelle'})...")
        prices, y_currency = fetch_price_history(symbol, years=16) if symbol else ([], "")
        if prices and is_crypto(h["isin"]):
            prices = cut_spliced_history(prices)

        if not prices:
            print(f"[Yahoo] Keine Daten für {ticker} — übersprungen.")
            if is_crypto(h["isin"]):
                # Alte Kennzahlen stammten evtl. von einer gleichnamigen Aktie (z. B. LINK) -> weg damit
                with get_db() as db:
                    db.execute("DELETE FROM metrics WHERE ticker=?", (ticker,))
            continue

        dd = calc_drawdown_metrics(prices)
        ret = calc_15y_return(prices)

        with get_db() as db:
            db.execute("""
                INSERT INTO metrics
                    (ticker, avg_drawdown_pct, max_drawdown_pct,
                     current_drawdown_pct, return_15y_pct, return_15y_cagr, computed_at)
                VALUES (?,?,?,?,?,?,datetime('now'))
                ON CONFLICT(ticker) DO UPDATE SET
                    avg_drawdown_pct     = excluded.avg_drawdown_pct,
                    max_drawdown_pct     = excluded.max_drawdown_pct,
                    current_drawdown_pct = excluded.current_drawdown_pct,
                    return_15y_pct       = excluded.return_15y_pct,
                    return_15y_cagr      = excluded.return_15y_cagr,
                    computed_at          = excluded.computed_at
            """, (
                ticker,
                dd["avg_drawdown_pct"], dd["max_drawdown_pct"],
                dd["current_drawdown_pct"], ret["return_15y_pct"], ret["return_15y_cagr"],
            ))

        # Historische Portfolio-Wertentwicklung: aktuelle Stückzahl * historischer Kurs,
        # umgerechnet in EUR mit dem AKTUELLEN Wechselkurs (Näherung, keine historischen FX-Kurse).
        # Waehrung kommt bevorzugt von Yahoo selbst (siehe _yahoo_history); ISIN-Praefix
        # nur als Fallback, falls Yahoo keine liefert.
        quantity = h["quantity"] or 0
        if quantity <= 0:
            continue
        curr = y_currency or currency_for(h["isin"])
        rate = fx_rates.get(curr, 1.0) or 1.0
        portfolio_name = h.get("portfolio_name") or ""
        current_value = h.get("current_value") or 0

        sorted_prices = sorted(prices, key=lambda x: x["date"])
        latest_date = sorted_prices[-1]["date"] if sorted_prices else None

        for p in sorted_prices:
            month = p["date"][:7]
            value_eur = quantity * p["price"] / rate
            # Fuer den aktuellsten Monat: bei starker Abweichung (z.B. ein Aktiensplit,
            # den Yahoos Monats-Kerze noch nicht beruecksichtigt) den authoritativen
            # current_value von Parqet nehmen statt des moeglicherweise verzerrten Kurses.
            if p["date"] == latest_date and current_value > 0:
                ratio = value_eur / current_value
                if ratio > 2.0 or ratio < 0.5:
                    value_eur = current_value
            history[portfolio_name][month] += value_eur
            history["all"][month] += value_eur

    with get_db() as db:
        for portfolio_name, months in history.items():
            for month, value_eur in months.items():
                db.execute("""
                    INSERT INTO portfolio_value_history (portfolio_name, month, value_eur)
                    VALUES (?, ?, ?)
                    ON CONFLICT(portfolio_name, month) DO UPDATE SET value_eur = excluded.value_eur
                """, (portfolio_name, month, value_eur))
    print(f"[Sync] ✓ Historische Wertentwicklung für {len(history)} Portfolios berechnet")

    # --- Step 4: Check buy/sell alarms ---
    discord_url = cfg.get("discord_webhook_url", "")
    today_str = datetime.date.today().isoformat()

    with get_db() as db:
        rates = {r["currency"]: r["rate"] for r in
                 db.execute("SELECT currency, rate FROM exchange_rates").fetchall()}
        rows = db.execute("""
            SELECT h.ticker, h.name, h.isin, h.current_price,
                   a.buy_target, a.sell_target, a.currency_override, a.target_currency
            FROM holdings h
            JOIN annotations a ON h.ticker = a.ticker
            WHERE a.buy_target IS NOT NULL OR a.sell_target IS NOT NULL
        """).fetchall()

        for row in rows:
            ticker = row["ticker"]
            name = row["name"] or ticker
            price = row["current_price"] or 0.0
            # Vergleich in EUR; Krypto-Marken liegen in USD und werden mit dem Tageskurs umgerechnet,
            # damit die Marke in USD fix bleibt (wie in TradingView)
            buy_t = target_to_eur(row["buy_target"], row["target_currency"] or "", rates)
            sell_t = target_to_eur(row["sell_target"], row["target_currency"] or "", rates)
            # Preise in Originalwährung umrechnen (wie im Dashboard): EUR * Kurs
            curr = currency_for(row["isin"], row["currency_override"] or "")
            rate = rates.get(curr, 1.0)
            sym = currency_symbol(curr)

            if buy_t and price >= buy_t:
                if not db.execute("SELECT 1 FROM alarm_log WHERE ticker=? AND alarm_type='buy' AND date(triggered_at)=?",
                                  (ticker, today_str)).fetchone():
                    db.execute("INSERT INTO alarm_log (ticker, alarm_type, price, currency, display_price) VALUES (?, 'buy', ?, ?, ?)",
                               (ticker, price, curr, price * rate))
                    send_discord_alert(discord_url, ticker, "buy", price * rate, buy_t * rate, name, sym)
                    print(f"[Alarm] KAUF  {ticker} {fmt_price(price)} >= {fmt_price(buy_t)}")

            if sell_t and price <= sell_t:
                if not db.execute("SELECT 1 FROM alarm_log WHERE ticker=? AND alarm_type='sell' AND date(triggered_at)=?",
                                  (ticker, today_str)).fetchone():
                    db.execute("INSERT INTO alarm_log (ticker, alarm_type, price, currency, display_price) VALUES (?, 'sell', ?, ?, ?)",
                               (ticker, price, curr, price * rate))
                    send_discord_alert(discord_url, ticker, "sell", price * rate, sell_t * rate, name, sym)
                    print(f"[Alarm] VERK  {ticker} {fmt_price(price)} <= {fmt_price(sell_t)}")

    # --- Step 5: Watchlist aktualisieren (eigene Werte, unabhängig von Parqet) ---
    try:
        sync_watchlist()
    except Exception as e:
        print(f"[Watchlist] Fehler: {e}")

    print(f"[Sync] Abgeschlossen: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    return True


if __name__ == "__main__":
    run_sync()

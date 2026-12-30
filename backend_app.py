"""
Cripto-ETFs backend — serve NAVs históricos dos fundos Caixa a partir do Yahoo Finance.

Endpoints:
  GET /                      -> health check
  GET /funds                 -> lista de fundos suportados
  GET /<fund_key>/nav        -> última cota conhecida (JSON)
  GET /<fund_key>/history    -> histórico completo (JSON, array de {date, nav})
  GET /refresh               -> força atualização de todos os fundos (protegido por token)

O backend usa o endpoint JSON (não oficial) de gráficos do Yahoo Finance. As cotas são guardadas em Postgres (via DATABASE_URL) ou,
se não existir, num cache em memória + ficheiro local (útil para desenvolvimento).
"""

import os
import json
import time
import logging
from datetime import datetime, timedelta

from curl_cffi import requests  # TLS de um Chrome real; sem isto o Yahoo recusa

from flask import Flask, jsonify, request, abort
from flask_cors import CORS

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("cripto-etfs")

app = Flask(__name__)
CORS(app)  # o dashboard corre no browser (ficheiro local ou outro domínio)

# ---------------------------------------------------------------------------
# Configuração dos fundos
# ---------------------------------------------------------------------------
# `symbol` é o código do fundo no Yahoo Finance.
# Se um fundo parar de funcionar, corre /debug/<fund_key>.
FUNDS = {
    "caixa-arrojado": {
        "name": "Caixa Seleção Global Arrojado",
        "symbol": "0P00000SZ7.F",
    },
    "caixa-lideres": {
        "name": "Caixa Ações Líderes Globais",
        "symbol": "0P0000ZFDE.F",
    },
}

REFRESH_TOKEN = os.environ.get("REFRESH_TOKEN", "")

# ---------------------------------------------------------------------------
# Persistência: Postgres se DATABASE_URL existir, senão ficheiro local
# ---------------------------------------------------------------------------
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
LOCAL_STORE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nav_store.json")

_pg = None


def _get_pg():
    """Devolve uma ligação psycopg2 (cria tabela se necessário). Retorna None se indisponível."""
    global _pg
    if not DATABASE_URL:
        return None
    try:
        import psycopg2
    except Exception:
        log.warning("DATABASE_URL definido mas psycopg2 não instalado — a usar ficheiro local.")
        return None
    if _pg is not None and not _pg.closed:  # ligação caída: liga de novo
        return _pg
    try:
        conn = psycopg2.connect(DATABASE_URL, sslmode=os.environ.get("PGSSLMODE", "require"))
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS nav_history (
                    fund_key TEXT NOT NULL,
                    date     DATE NOT NULL,
                    nav      DOUBLE PRECISION NOT NULL,
                    PRIMARY KEY (fund_key, date)
                );
                """
            )
        _pg = conn
        log.info("Ligado ao Postgres.")
        return _pg
    except Exception as e:
        log.error("Falha a ligar ao Postgres: %s", e)
        return None


def _load_local() -> dict:
    if os.path.exists(LOCAL_STORE):
        try:
            with open(LOCAL_STORE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def _save_local(data: dict) -> None:
    try:
        with open(LOCAL_STORE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log.error("Falha a escrever store local: %s", e)


def upsert_points(fund_key: str, points: list) -> None:
    """points = lista de {date: 'YYYY-MM-DD', nav: float}."""
    if not points:
        return
    conn = _get_pg()
    if conn:
        try:
            with conn.cursor() as cur:
                for p in points:
                    cur.execute(
                        """
                        INSERT INTO nav_history (fund_key, date, nav)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (fund_key, date)
                        DO UPDATE SET nav = EXCLUDED.nav;
                        """,
                        (fund_key, p["date"], float(p["nav"])),
                    )
            return
        except Exception as e:
            log.error("Erro Postgres upsert (%s): %s", fund_key, e)
    # fallback local
    data = _load_local()
    bucket = data.setdefault(fund_key, {})
    for p in points:
        bucket[p["date"]] = float(p["nav"])
    _save_local(data)


def get_history(fund_key: str) -> list:
    conn = _get_pg()
    if conn:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT date, nav FROM nav_history WHERE fund_key = %s ORDER BY date ASC;",
                    (fund_key,),
                )
                rows = cur.fetchall()
            return [{"date": r[0].strftime("%Y-%m-%d"), "nav": float(r[1])} for r in rows]
        except Exception as e:
            log.error("Erro Postgres select (%s): %s", fund_key, e)
    data = _load_local()
    bucket = data.get(fund_key, {})
    return [{"date": d, "nav": float(v)} for d, v in sorted(bucket.items())]


# ---------------------------------------------------------------------------
# Yahoo Finance
# ---------------------------------------------------------------------------
def _yahoo_chart(symbol: str, period: str) -> dict:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    r = requests.get(url, params={"range": period, "interval": "1d"}, impersonate="chrome124", timeout=25)
    r.raise_for_status()
    return r.json()["chart"]["result"][0]


def fetch_history(symbol: str) -> list:
    """Devolve lista de {date, nav} dos últimos 2 anos. Lança exceção se falhar."""
    res = _yahoo_chart(symbol, "2y")
    closes = res["indicators"]["quote"][0].get("close", [])
    points = [
        {"date": datetime.utcfromtimestamp(t).strftime("%Y-%m-%d"), "nav": round(c, 4)}
        for t, c in zip(res.get("timestamp", []), closes)
        if c
    ]
    if not points:
        raise RuntimeError("Yahoo Finance sem pontos")
    return points


def refresh_fund(fund_key: str) -> dict:
    cfg = FUNDS[fund_key]
    result = {"fund": fund_key, "ok": False, "added": 0}
    try:
        points = fetch_history(cfg["symbol"])
        upsert_points(fund_key, points)
        result.update(ok=True, added=len(points), source="yahoo")
        log.info("[%s] atualizado: %d pontos", fund_key, len(points))
        return result
    except Exception as e:
        log.warning("[%s] Yahoo falhou: %s", fund_key, e)
        # sem valores inventados: o dashboard fica com o histórico que já tem
        result["error"] = "não foi possível obter dados"
    return result


# ---------------------------------------------------------------------------
# Rotas
# ---------------------------------------------------------------------------
@app.route("/")
def health():
    return jsonify({
        "status": "ok",
        "service": "cripto-etfs-nav-backend",
        "time": datetime.utcnow().isoformat() + "Z",
        "funds": list(FUNDS.keys()),
        "storage": "postgres" if _get_pg() else "local-file",
    })


@app.route("/funds")
def funds():
    return jsonify([
        {"key": k, "name": v["name"]} for k, v in FUNDS.items()
    ])


def _check_fund(fund_key):
    if fund_key not in FUNDS:
        abort(404, description=f"fundo desconhecido: {fund_key}")


@app.route("/<fund_key>/nav")
def nav(fund_key):
    _check_fund(fund_key)
    hist = get_history(fund_key)
    if not hist:
        # tenta atualizar uma vez antes de desistir
        refresh_fund(fund_key)
        hist = get_history(fund_key)
    if not hist:
        return jsonify({"fund": fund_key, "nav": None, "date": None, "error": "sem dados"}), 404
    last = hist[-1]
    prev = hist[-2] if len(hist) > 1 else None
    change_pct = None
    if prev and prev["nav"]:
        change_pct = round((last["nav"] - prev["nav"]) / prev["nav"] * 100, 4)
    return jsonify({
        "fund": fund_key,
        "name": FUNDS[fund_key]["name"],
        "nav": last["nav"],
        "date": last["date"],
        "change_pct": change_pct,
    })


@app.route("/<fund_key>/history")
def history(fund_key):
    _check_fund(fund_key)
    hist = get_history(fund_key)
    if not hist:
        refresh_fund(fund_key)
        hist = get_history(fund_key)
    return jsonify({"fund": fund_key, "name": FUNDS[fund_key]["name"], "history": hist})


@app.route("/refresh")
def refresh():
    token = request.args.get("token", "")
    if REFRESH_TOKEN and token != REFRESH_TOKEN:
        abort(401, description="token inválido")
    results = {k: refresh_fund(k) for k in FUNDS}
    return jsonify({"refreshed_at": datetime.utcnow().isoformat() + "Z", "results": results})


@app.route("/debug/<fund_key>")
def debug(fund_key):
    """Ajuda a diagnosticar a obtenção de dados de um fundo."""
    _check_fund(fund_key)
    out = {"fund": fund_key, "symbol": FUNDS[fund_key]["symbol"]}
    try:
        points = fetch_history(FUNDS[fund_key]["symbol"])
        out.update(ok=True, points=len(points), sample=points[-3:])
    except Exception as e:
        out.update(ok=False, error=str(e))
    return jsonify(out)


if __name__ == "__main__":
    # desenvolvimento local
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port, debug=True)
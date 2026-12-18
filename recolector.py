import os
import re
import math
import json
import csv
import io
import time
import difflib
import unicodedata
from datetime import datetime, timezone, timedelta
import requests

# PARCHE 4: Dixon-Coles con factor de nivel de goles (si falla, el recolector sigue como antes)
try:
    import dc_modelo
except Exception as _e_dc:
    dc_modelo = None
    print(f"[DC] Modelo Dixon-Coles no disponible: {_e_dc}")

# ==========================================
# CONFIGURACIÓN PRINCIPAL (QUANTFUTBOL V5)
# ==========================================
ODDS_API_KEY = os.environ.get("ODDS_API_KEY", "")
FOOTBALL_DATA_KEY = os.environ.get("FOOTBALL_DATA_KEY", "")
SPORTAPI_KEY = os.environ.get("SPORTAPI_KEY", "")
SPORTAPI_BASE = "https://api.sportapi.ai/api/v1/football"

MAX_PARTIDOS_DIA = 35
HORAS_ADELANTO = 96  # Próximas 96 horas (4 días)
HISTORIAL_FILE = "historial_calibracion.json"

# PARCHE 3: medias de liga reales (local/visita) calculadas con Football-Data
USAR_MEDIAS_REALES = True      # False = vuelve a las medias fijas de LIGAS_OBJETIVO
MEDIAS_MIN_PARTIDOS = 40       # con menos partidos se ignora la muestra
MEDIAS_PARTIDOS_PLENO = 200    # partidos para alcanzar el peso maximo
MEDIAS_PESO_MAX = 0.50         # peso maximo de la media real frente a la fija
FD_MEDIAS_SEDE = {}            # fd_code -> (media goles local, media goles visita, n)

# Ligas domésticas primero para alimentar el pool de estadísticas de las Copas
LIGAS_OBJETIVO = [
    # --- SUDAMÉRICA ---
    {"nombre": "Liga Profesional Argentina", "odds_key": "soccer_argentina_primera_division", "fd_code": None,  "espn": "arg.1",                 "sportapi_query": "Liga Profesional",   "avg_h": 1.28, "avg_a": 0.94},
{"nombre": "Copa Argentina",             "odds_key": None,                                "fd_code": None,  "espn": "arg.copa",              "sportapi_query": "Copa Argentina",     "avg_h": 1.32, "avg_a": 0.92},    {"nombre": "Brasileirão Serie A",        "odds_key": "soccer_brazil_campeonato",          "fd_code": "BSA", "espn": "bra.1",                 "sportapi_query": None,                 "avg_h": 1.48, "avg_a": 1.02},
    # --- EUROPA ---
    {"nombre": "Premier League",             "odds_key": "soccer_epl",                        "fd_code": "PL",  "espn": "eng.1",                 "sportapi_query": None,                 "avg_h": 1.62, "avg_a": 1.32},
    {"nombre": "LaLiga",                     "odds_key": "soccer_spain_la_liga",              "fd_code": "PD",  "espn": "esp.1",                 "sportapi_query": None,                 "avg_h": 1.48, "avg_a": 1.12},
    {"nombre": "Serie A",                    "odds_key": "soccer_italy_serie_a",              "fd_code": "SA",  "espn": "ita.1",                 "sportapi_query": None,                 "avg_h": 1.45, "avg_a": 1.15},
    {"nombre": "Bundesliga",                 "odds_key": "soccer_germany_bundesliga",         "fd_code": "BL1", "espn": "ger.1",                 "sportapi_query": None,                 "avg_h": 1.75, "avg_a": 1.38},
    # --- COPAS INTERNACIONALES ---
    {"nombre": "UEFA Europa League",         "odds_key": "soccer_uefa_europa_league",         "fd_code": None,  "espn": "uefa.europa",           "sportapi_query": "Europa League",      "avg_h": 1.62, "avg_a": 1.24},
    {"nombre": "Champions League",           "odds_key": "soccer_uefa_champs_league",         "fd_code": "CL",  "espn": "uefa.champions",        "sportapi_query": None,                 "avg_h": 1.68, "avg_a": 1.30},
    {"nombre": "Copa Libertadores",          "odds_key": "soccer_conmebol_copa_libertadores", "fd_code": None,  "espn": "conmebol.libertadores", "sportapi_query": "Copa Libertadores",  "avg_h": 1.50, "avg_a": 0.95},
]

HEADERS_FD = {"X-Auth-Token": FOOTBALL_DATA_KEY}
HEADERS_WEB = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
CACHE_CIUDADES = {}

STOP_WORDS = {
    "fc", "cf", "sc", "ec", "ac", "ca", "cd", "rc", "rcd", "ud", "sd",
    "sv", "vfb", "vfl", "tsg", "afc", "club", "de", "del", "la", "el",
    "ba", "sp", "rj", "mg", "rs", "pr", "ce", "pe", "go", "es", "atletico",
}


def normalizar(texto):
    t = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode("ascii")
    t = re.sub(r"[^a-z0-9\s]", " ", t.lower())
    tokens = [tok for tok in t.split() if tok not in STOP_WORDS]
    return " ".join(tokens) if tokens else t.strip()


def nombres_coinciden(a, b):
    na, nb = normalizar(a), normalizar(b)
    if not na or not nb:
        return False
    if na == nb or (len(na) >= 4 and len(nb) >= 4 and (na in nb or nb in na)):
        return True
    return difflib.SequenceMatcher(None, na, nb).ratio() >= 0.62


def buscar_equipo(nombre_objetivo, diccionario):
    if not diccionario or not nombre_objetivo:
        return None
    objetivo_norm = normalizar(nombre_objetivo)
    if not objetivo_norm:
        return None

    mapa_norm = {}
    for k in diccionario.keys():
        kn = normalizar(k)
        if kn and kn not in mapa_norm:
            mapa_norm[kn] = k

    if objetivo_norm in mapa_norm:
        return diccionario[mapa_norm[objetivo_norm]]

    for k_norm, k_orig in mapa_norm.items():
        if len(objetivo_norm) >= 4 and len(k_norm) >= 4:
            if objetivo_norm in k_norm or k_norm in objetivo_norm:
                return diccionario[k_orig]

    toks_obj = set(objetivo_norm.split())
    mejor_k, mejor_score = None, 0.0
    for k_norm, k_orig in mapa_norm.items():
        toks_k = set(k_norm.split())
        if not toks_k:
            continue
        inter = len(toks_obj & toks_k)
        score = inter / max(1, min(len(toks_obj), len(toks_k)))
        if inter >= 1 and score > mejor_score and max(len(t) for t in (toks_obj & toks_k)) >= 5:
            mejor_score = score
            mejor_k = k_orig
    if mejor_k and mejor_score >= 0.75:
        return diccionario[mejor_k]

    match = difflib.get_close_matches(objetivo_norm, mapa_norm.keys(), n=1, cutoff=0.58)
    return diccionario[mapa_norm[match[0]]] if match else None


def soft_cap_goles(goles):
    return goles if goles <= 3.0 else 3.0 + 0.30 * (goles - 3.0)


def clamp(val, minimo, maximo):
    return max(minimo, min(maximo, val))


# ==========================================
# CLIENTE SPORTAPI (COPA ARGENTINA + SUDAMÉRICA)
# ==========================================
SPORTAPI_BASES = [
    "https://api.sportapi.ai/api/v1",
    "https://sportapi.ai/api/v1",
]


def sportapi_get(ruta, params=None):
    if not SPORTAPI_KEY:
        return None
    headers = {
        "Authorization": f"Bearer {SPORTAPI_KEY}",
        "X-Api-Key": SPORTAPI_KEY,
        "Accept": "application/json",
    }
    ultimo_status = None
    for base in SPORTAPI_BASES:
        url = f"{base}{ruta}"
        try:
            r = requests.get(url, headers=headers, params=params or {}, timeout=15)
            ultimo_status = r.status_code
            if r.status_code == 200:
                return r.json()
        except Exception as e:
            ultimo_status = str(e)
    print(f"  [Aviso SportAPI] {ruta} -> Status {ultimo_status}")
    return None


def extraer_lista_eventos_sportapi(payload):
    if not payload:
        return []
    if isinstance(payload, list):
        return payload
    for clave in ("data", "events", "matches", "fixtures", "results", "leagues", "competitions"):
        val = payload.get(clave)
        if isinstance(val, list):
            return val
        if isinstance(val, dict):
            for sub in ("data", "events", "matches", "fixtures", "items"):
                if isinstance(val.get(sub), list):
                    return val[sub]
    return []


def parsear_fecha_sportapi(ev):
    ts = ev.get("startTimestamp") or ev.get("timestamp")
    if isinstance(ts, (int, float)) and ts > 1_000_000_000:
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    raw = ev.get("commence_time") or ev.get("date") or ev.get("start_time") or ev.get("utcDate") or ev.get("starting_at") or ""
    if raw:
        try:
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        except Exception:
            pass
    return ""


def parsear_nombre_equipo_sa(obj):
    if isinstance(obj, str):
        return obj.strip()
    if isinstance(obj, dict):
        return (obj.get("name") or obj.get("displayName") or obj.get("shortName") or "").strip()
    return ""


def parsear_goles_sa(val):
    if isinstance(val, (int, float)):
        return int(val)
    if isinstance(val, dict):
        for k in ("current", "display", "normaltime", "fullTime", "total", "score"):
            if isinstance(val.get(k), (int, float)):
                return int(val[k])
    return None


def obtener_datos_sportapi(ahora_utc):
    """Descubre ligas argentinas en SportAPI y descarga sus partidos próximos y recientes."""
    if not SPORTAPI_KEY:
        print("  [SportAPI] Sin SPORTAPI_KEY configurada; usando respaldo ESPN.")
        return [], {}, {}

    eventos_proximos = []
    historial_sa = {}
    ciudades_sa = {}

    # 1. Consultar catálogo de ligas en SportAPI (1 sola llamada)
    payload_ligas = None
    for ruta_ligas in ("/leagues", "/football/leagues", "/competitions", "/tournaments"):
        payload_ligas = sportapi_get(ruta_ligas, params={"sport": "football"})
        if payload_ligas:
            break

    ligas_lista = extraer_lista_eventos_sportapi(payload_ligas)
    if not ligas_lista:
        print("  [SportAPI] No se pudo leer el catálogo de ligas (revisa ruta o key en sportapi.ai).")
        return [], {}, {}

    ligas_arg = []
    for lg in ligas_lista:
        nombre = str(lg.get("name") or lg.get("title") or "")
        pais = str((lg.get("country") or {}).get("name") if isinstance(lg.get("country"), dict) else lg.get("country") or "")
        texto = normalizar(f"{nombre} {pais}")
        if "argentina" in texto and ("copa" in texto or "profesional" in texto or "primera" in texto):
            lg_id = lg.get("id") or lg.get("league_id")
            if lg_id:
                ligas_arg.append((lg_id, nombre))

    print(f"  [SportAPI] Ligas argentinas detectadas: {ligas_arg}")

    # 2. Descargar fixtures/resultados solo de esas ligas
    limite_utc = ahora_utc + timedelta(hours=HORAS_ADELANTO)
    for lg_id, lg_nombre in ligas_arg:
        payload_ev = None
        for ruta_ev in (f"/leagues/{lg_id}/fixtures", f"/leagues/{lg_id}/matches", f"/football/leagues/{lg_id}/events", "/fixtures"):
            payload_ev = sportapi_get(ruta_ev, params={"league_id": lg_id})
            if payload_ev:
                break

        for ev in extraer_lista_eventos_sportapi(payload_ev):
            h_name = parsear_nombre_equipo_sa(ev.get("homeTeam") or ev.get("home_team") or ev.get("home"))
            a_name = parsear_nombre_equipo_sa(ev.get("awayTeam") or ev.get("away_team") or ev.get("away"))
            fecha_iso = parsear_fecha_sportapi(ev)
            if not h_name or not a_name or not fecha_iso:
                continue

            try:
                dt_ev = datetime.fromisoformat(fecha_iso.replace("Z", "+00:00"))
            except Exception:
                continue

            gh = parsear_goles_sa(ev.get("homeScore") or ev.get("home_score") or (ev.get("score") or {}).get("home"))
            ga = parsear_goles_sa(ev.get("awayScore") or ev.get("away_score") or (ev.get("score") or {}).get("away"))
            status_raw = str((ev.get("status") or {}).get("type") if isinstance(ev.get("status"), dict) else ev.get("status") or "").lower()

            if gh is not None and ga is not None and (dt_ev < ahora_utc or status_raw in ("finished", "ft", "ended", "completed")):
                reg_h = {"date": fecha_iso, "es_local": True, "gf": gh, "ga": ga, "rival": a_name}
                reg_a = {"date": fecha_iso, "es_local": False, "gf": ga, "ga": gh, "rival": h_name}
                for eq, reg in ((h_name, reg_h), (a_name, reg_a)):
                    lista = historial_sa.setdefault(eq, [])
                    if not any(x["date"] == fecha_iso for x in lista):
                        lista.append(reg)
            elif ahora_utc < dt_ev <= limite_utc:
                eventos_proximos.append({
                    "id": f"sa_{ev.get('id') or abs(hash(h_name + a_name + fecha_iso))}",
                    "tournament": lg_nombre,
                    "commence_time": fecha_iso,
                    "home_team": h_name,
                    "away_team": a_name,
                    "venue_city": "",
                    "sa_odds": {},
                })

    for k in historial_sa:
        historial_sa[k].sort(key=lambda x: x["date"], reverse=True)

    print(f"  [SportAPI] {len(eventos_proximos)} eventos próximos y {len(historial_sa)} equipos con historial reciente.")
    return eventos_proximos, historial_sa, ciudades_sa


# ==========================================
# MOTOR DIXON-COLES EN PYTHON (PARA CALIBRACIÓN)
# ==========================================
def calcular_prediccion_modelo(match_obj):
    st = match_obj["stats"]
    ctx = match_obj["context"]
    odds = match_obj["odds"]

    w_xg = 0.65
    w_form = 0.20
    rho = -0.10
    w_pin = ctx.get("recommendedPinnacleWeight", 0.30)

    avg_h = max(0.5, st["leagueAvgHome"])
    avg_a = max(0.5, st["leagueAvgAway"])

    h_att = w_xg * st["homeXG"] + (1 - w_xg) * st["homeGoalsFor"]
    h_def = w_xg * st["homeXGA"] + (1 - w_xg) * st["homeGoalsAgainst"]
    a_att = w_xg * st["awayXG"] + (1 - w_xg) * st["awayGoalsFor"]
    a_def = w_xg * st["awayXGA"] + (1 - w_xg) * st["awayGoalsAgainst"]

    lam_h = (h_att / avg_h) * (a_def / avg_h) * avg_h
    lam_a = (a_att / avg_a) * (h_def / avg_a) * avg_a

    elo_diff = clamp(ctx["homeElo"] - ctx["awayElo"], -400, 400)
    elo_mult = math.exp(elo_diff / 1200.0)
    lam_h *= elo_mult
    lam_a /= elo_mult

    h_f = 0.5 if ctx["homeForm"] == "DDDDD" else ctx["homeFormScore"]
    a_f = 0.5 if ctx["awayForm"] == "DDDDD" else ctx["awayFormScore"]
    lam_h *= (1.0 + w_form * (h_f - 0.5) * 0.45)
    lam_a *= (1.0 + w_form * (a_f - 0.5) * 0.45)

    if ctx["homeRestDays"] <= 3: lam_h *= 0.94
    if ctx["awayRestDays"] <= 3: lam_a *= 0.94
    wf = ctx.get("weatherFactor", 1.0)
    lam_h = clamp(lam_h * wf, 0.20, 4.50)
    lam_a = clamp(lam_a * wf, 0.20, 4.50)

    p_home = p_draw = p_away = p_over25 = 0.0
    total_mass = 0.0
    matriz = []
    for i in range(10):
        pi = math.exp(-lam_h) * (lam_h ** i) / math.factorial(i)
        for j in range(10):
            pj = math.exp(-lam_a) * (lam_a ** j) / math.factorial(j)
            tau = 1.0
            if i == 0 and j == 0: tau = max(0.01, 1.0 - lam_h * lam_a * rho)
            elif i == 0 and j == 1: tau = max(0.01, 1.0 + lam_h * rho)
            elif i == 1 and j == 0: tau = max(0.01, 1.0 + lam_a * rho)
            elif i == 1 and j == 1: tau = max(0.01, 1.0 - rho)
            p = pi * pj * tau
            total_mass += p
            matriz.append((i, j, p))

    for i, j, p in matriz:
        pn = p / total_mass
        if i > j: p_home += pn
        elif i == j: p_draw += pn
        else: p_away += pn
        if (i + j) >= 3: p_over25 += pn
    p_under25 = 1.0 - p_over25

    ph, pd, pa = odds.get("pinnacle_home", 0), odds.get("pinnacle_draw", 0), odds.get("pinnacle_away", 0)
    if ph > 1.01 and pd > 1.01 and pa > 1.01:
        inv_sum = (1 / ph) + (1 / pd) + (1 / pa)
        pin_h, pin_d, pin_a = (1 / ph) / inv_sum, (1 / pd) / inv_sum, (1 / pa) / inv_sum
        p_home = (1 - w_pin) * p_home + w_pin * pin_h
        p_draw = (1 - w_pin) * p_draw + w_pin * pin_d
        p_away = (1 - w_pin) * p_away + w_pin * pin_a

    po, pu = odds.get("pinnacle_over25", 0), odds.get("pinnacle_under25", 0)
    w_ou = w_pin
    if not (po > 1.01 and pu > 1.01):
        po, pu = odds.get("over25", 0), odds.get("under25", 0)
        w_ou = w_pin * 0.5
    if po > 1.01 and pu > 1.01:
        inv_ou = (1 / po) + (1 / pu)
        pin_o, pin_u = (1 / po) / inv_ou, (1 / pu) / inv_ou
        p_over25 = (1 - w_ou) * p_over25 + w_ou * pin_o
        p_under25 = (1 - w_ou) * p_under25 + w_ou * pin_u

    mercados = [
        ("home", p_home, odds.get("home", 0)),
        ("draw", p_draw, odds.get("draw", 0)),
        ("away", p_away, odds.get("away", 0)),
        ("over25", p_over25, odds.get("over25", 0)),
        ("under25", p_under25, odds.get("under25", 0)),
    ]
    picks = []
    for mkey, prob, cuota in mercados:
        if cuota > 1.05 and prob > 0.05:
            ev_pct = round(((prob * cuota) - 1.0) * 100.0, 2)
            if 3.0 <= ev_pct <= 20.0:
                picks.append({
                    "market": mkey,
                    "prob": round(prob, 4),
                    "oddsTaken": cuota,
                    "evPct": ev_pct,
                })

    return {
        "pHome": round(p_home, 4),
        "pDraw": round(p_draw, 4),
        "pAway": round(p_away, 4),
        "pOver25": round(p_over25, 4),
        "pUnder25": round(p_under25, 4),
        "pinnacleWeight": w_pin,
        "lamH": round(lam_h, 3),
        "lamA": round(lam_a, 3),
        "picks": picks,
    }


# ==========================================
# 0. MEMORIA DE APERTURA Y CALIBRACIÓN
# ==========================================
def cargar_cuotas_previas(ruta="partidos_hoy.json"):
    if not os.path.exists(ruta):
        return {}
    try:
        with open(ruta, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        return {str(m.get("id")): m.get("odds", {}) for m in data.get("matches", [])}
    except Exception:
        return {}


def cargar_historial_calibracion(ruta=HISTORIAL_FILE):
    if not os.path.exists(ruta):
        return {"updatedAt": "", "summary": {}, "records": []}
    try:
        with open(ruta, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        if "records" in data:
            return data
    except Exception:
        pass
    return {"updatedAt": "", "summary": {}, "records": []}


def buscar_marcador_final(record, pools):
    home_team = record["homeTeam"]
    away_team = record["awayTeam"]
    try:
        dt_prog = datetime.fromisoformat(record["date"].replace("Z", "+00:00"))
    except Exception:
        return None

    for pool in pools:
        partidos_h = buscar_equipo(home_team, pool)
        if not partidos_h:
            continue
        for p in partidos_h:
            if not p.get("es_local"):
                continue
            try:
                dt_real = datetime.fromisoformat(p["date"].replace("Z", "+00:00"))
                diff_horas = abs((dt_real - dt_prog).total_seconds()) / 3600.0
            except Exception:
                continue
            if diff_horas <= 48 and nombres_coinciden(p.get("rival", ""), away_team):
                return int(p["gf"]), int(p["ga"])
    return None


def _resumir_dc(settled, campo):
    """Compara 1X2 y Over/Under 2.5 del Dixon-Coles, del modelo anterior y del mercado (cuotas de `campo`, sin vig).
    Sugiere un peso para mezclar DC con el mercado cuando hay 200+ partidos (con menos es ruido)."""
    idx = {"home": 0, "draw": 1, "away": 2}
    filas = []
    for r in settled:
        try:
            dcp, cl = r.get("dcPred"), r.get(campo) or {}
            if not dcp or not dcp.get("equiposOK") or r.get("actualResult") not in idx:
                continue
            inv = [1.0 / float(cl["home"]), 1.0 / float(cl["draw"]), 1.0 / float(cl["away"])]
            s = sum(inv)
            gh, ga = [int(x) for x in str(r["finalScore"]).split("-")]
            try:
                io, iu = 1.0 / float(cl["over25"]), 1.0 / float(cl["under25"])
                pm_ou = io / (io + iu)
            except Exception:
                pm_ou = None
            filas.append((idx[r["actualResult"]],
                          [dcp["pHome"], dcp["pDraw"], dcp["pAway"]],
                          [r["pred"]["pHome"], r["pred"]["pDraw"], r["pred"]["pAway"]],
                          [x / s for x in inv],
                          float(dcp["lamH"]) + float(dcp["lamA"]), gh + ga,
                          1.0 if gh + ga >= 3 else 0.0, float(dcp["pOver25"]), float(r["pred"]["pOver25"]), pm_ou))
        except Exception:
            continue
    n = len(filas)
    if n == 0:
        return {"n": 0}

    def brier(p_, o): return sum((p_[i_] - (1.0 if i_ == o else 0.0)) ** 2 for i_ in range(3))
    def logloss(p_, o): return -math.log(max(1e-9, p_[o]))
    def ll2(p_, y): p_ = min(1 - 1e-9, max(1e-9, p_)); return -(y * math.log(p_) + (1 - y) * math.log(1 - p_))
    def prom(f, lista=filas): return sum(f(x) for x in lista) / len(lista)

    out = {
        "n": n,
        "brier1x2": {"dixonColes": round(prom(lambda x: brier(x[1], x[0])), 4),
                     "modeloAnterior": round(prom(lambda x: brier(x[2], x[0])), 4),
                     "mercado": round(prom(lambda x: brier(x[3], x[0])), 4)},
        "logLoss": {"dixonColes": round(prom(lambda x: logloss(x[1], x[0])), 4),
                    "modeloAnterior": round(prom(lambda x: logloss(x[2], x[0])), 4),
                    "mercado": round(prom(lambda x: logloss(x[3], x[0])), 4)},
        "golesEsperadosDC": round(prom(lambda x: x[4]), 2),
        "golesReales": round(prom(lambda x: x[5]), 2),
        "pesoSugeridoDC": None,
    }
    out["sesgoGolesPct"] = round((out["golesEsperadosDC"] / out["golesReales"] - 1.0) * 100.0, 1) if out["golesReales"] else None
    if n >= 2:
        difs = [brier(x[1], x[0]) - brier(x[3], x[0]) for x in filas]
        media = sum(difs) / n
        var = sum((d_ - media) ** 2 for d_ in difs) / (n - 1)
        # negativo = el DC lo hace mejor que el mercado; solo es concluyente si |media| supera ~2 errores estandar
        out["difBrierDcMenosMercado"] = {"media": round(media, 4), "errorEstandar": round(math.sqrt(var / n), 4)}
    filas_ou = [x for x in filas if x[9] is not None]
    if filas_ou:
        out["overUnder25"] = {
            "n": len(filas_ou),
            "logLoss": {"dixonColes": round(prom(lambda x: ll2(x[7], x[6]), filas_ou), 4),
                        "modeloAnterior": round(prom(lambda x: ll2(x[8], x[6]), filas_ou), 4),
                        "mercado": round(prom(lambda x: ll2(x[9], x[6]), filas_ou), 4)},
            "frecuenciaOverReal": round(prom(lambda x: x[6], filas_ou), 3),
            "pOverDC": round(prom(lambda x: x[7], filas_ou), 3),
            "pOverMercado": round(prom(lambda x: x[9], filas_ou), 3),
        }
    if n >= 200:
        mejor_w, mejor_ll = 0.0, None
        for k in range(0, 11):
            w = k / 10.0
            ll = 0.0
            for o, pdc, _, pm, _, _, _, _, _, _ in filas:
                z = [math.exp(w * math.log(max(1e-9, pdc[i_])) + (1 - w) * math.log(max(1e-9, pm[i_]))) for i_ in range(3)]
                ll += -math.log(max(1e-9, z[o] / sum(z)))
            ll /= n
            if mejor_ll is None or ll < mejor_ll - 1e-12:
                mejor_w, mejor_ll = w, ll
        out["pesoSugeridoDC"] = mejor_w
    return out


def resumir_dc_vs_mercado(settled):
    """cierreReal: contra las cuotas de cierre reales de football-data.co.uk (la comparacion fiable).
    capturaDiaria: contra la ultima captura del recolector (puede tener hasta 24 h de atraso)."""
    return {
        "cierreReal": _resumir_dc([r for r in settled if r.get("closingCsv")], "closingCsv"),
        "capturaDiaria": _resumir_dc(settled, "closingOdds"),
    }


def completar_cierres_reales(records, fd_por_liga):
    """Para partidos liquidados, guarda las cuotas de cierre reales de los CSV (closingCsv) y el CLV real de cada pick.
    Si no encuentra la fila, no toca nada y lo reintenta en la siguiente corrida."""
    if dc_modelo is None:
        return 0
    n = 0
    for r in records:
        try:
            if r.get("status") != "settled" or r.get("closingCsv") or not r.get("finalScore"):
                continue
            fd = fd_por_liga.get(r.get("league"))
            if not fd:
                continue
            gh, ga = [int(x) for x in str(r["finalScore"]).split("-")]
            c = dc_modelo.cierre_real(fd, r["homeTeam"], r["awayTeam"], r["date"], (gh, ga))
            if not c:
                continue
            r["closingCsv"] = c
            pin_abierta = (r.get("openOdds") or {}).get("pinnacle") or {}
            for pk in r.get("picks", []):
                mk = pk.get("market")
                c_odd = c.get(mk, 0) or 0
                # mejor precio entre casas vs cierre real: incluye el efecto de elegir la casa mas generosa
                pk["clvPctReal"] = round(((pk["oddsTaken"] / c_odd) - 1.0) * 100.0, 2) if c_odd > 1.01 else None
                # Pinnacle al momento del pick vs Pinnacle al cierre: mide solo si la seleccion mejora la linea
                cierre_es_pin = (c.get("fuente1x2") == "pinnacle") if mk in ("home", "draw", "away") else (c.get("fuenteOU") == "pinnacle")
                o_pin = pin_abierta.get(mk, 0) or 0
                pk["clvPinPct"] = round(((o_pin / c_odd) - 1.0) * 100.0, 2) if (cierre_es_pin and o_pin > 1.01 and c_odd > 1.01) else None
            n += 1
        except Exception:
            continue
    return n


def calcular_resumen_calibracion(records):
    settled = [r for r in records if r.get("status") == "settled"]

    def resumir_grupo(lista):
        if not lista:
            return {"settled": 0, "brier1x2": None, "brierOU25": None, "simBets": 0, "simWins": 0, "simProfitU": 0.0, "simRoiPct": 0.0, "avgClvPct": None, "avgClvRealPct": None, "nClvReal": 0, "avgClvPinPct": None, "nClvPin": 0}
        b1 = sum(r["brier1x2"] for r in lista) / len(lista)
        b2 = sum(r["brierOU25"] for r in lista) / len(lista)
        sim_bets, sim_wins, sim_profit = 0, 0, 0.0
        clvs = []
        clvs_real = []
        clvs_pin = []
        for r in lista:
            for pk in r.get("picks", []):
                if pk.get("clvPctReal") is not None:
                    clvs_real.append(pk["clvPctReal"])
                if pk.get("clvPinPct") is not None:
                    clvs_pin.append(pk["clvPinPct"])
                if "profitU" in pk:
                    sim_bets += 1
                    if pk["won"]: sim_wins += 1
                    sim_profit += pk["profitU"]
                if pk.get("clvPct") is not None:
                    clvs.append(pk["clvPct"])
        roi = (sim_profit / sim_bets * 100.0) if sim_bets > 0 else 0.0
        avg_clv = round(sum(clvs) / len(clvs), 2) if clvs else None
        avg_clv_real = round(sum(clvs_real) / len(clvs_real), 2) if clvs_real else None
        avg_clv_pin = round(sum(clvs_pin) / len(clvs_pin), 2) if clvs_pin else None
        return {
            "settled": len(lista),
            "brier1x2": round(b1, 4),
            "brierOU25": round(b2, 4),
            "simBets": sim_bets,
            "simWins": sim_wins,
            "simProfitU": round(sim_profit, 2),
            "simRoiPct": round(roi, 2),
            "avgClvPct": avg_clv,
            "avgClvRealPct": avg_clv_real,
            "nClvReal": len(clvs_real),
            "avgClvPinPct": avg_clv_pin,
            "nClvPin": len(clvs_pin),
        }

    por_liga = {}
    for liga in sorted(set(r["league"] for r in settled)):
        por_liga[liga] = resumir_grupo([r for r in settled if r["league"] == liga])

    return {
        "totalTracked": len(records),
        "pending": sum(1 for r in records if r.get("status") == "pending"),
        "global": resumir_grupo(settled),
        "byLeague": por_liga,
        "dcVsMercado": resumir_dc_vs_mercado(settled),
    }


# ==========================================
# 1. THE ODDS API + CARTELERA HÍBRIDA
# ==========================================
def obtener_eventos_y_cuotas(odds_key, ahora_utc, limite_utc):
    if not odds_key or not ODDS_API_KEY:
        return []
    url = f"https://api.the-odds-api.com/v4/sports/{odds_key}/odds"
    params = {
        "apiKey": ODDS_API_KEY,
        "regions": "eu",
        "markets": "h2h,totals",
        "oddsFormat": "decimal",
    }
    try:
        # PARCHE 5: pedir solo la ventana de fechas util para no gastar creditos en partidos lejanos.
        # Si la API rechaza el parametro, se repite la peticion como antes.
        ventana = dict(params)
        ventana["commenceTimeFrom"] = ahora_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        ventana["commenceTimeTo"] = limite_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        r = requests.get(url, params=ventana, timeout=15)
        if r.status_code != 200:
            r = requests.get(url, params=params, timeout=15)
        if r.status_code != 200:
            print(f"  [Aviso Odds API] {odds_key} -> Status {r.status_code}")
            return []

        restantes = r.headers.get("x-requests-remaining", "?")
        eventos = r.json()
        proximos = []
        for ev in eventos:
            try:
                dt_ev = datetime.fromisoformat(ev["commence_time"].replace("Z", "+00:00"))
                if ahora_utc < dt_ev <= limite_utc:
                    proximos.append(ev)
            except Exception:
                continue

        print(f"  [Odds API] {odds_key}: {len(proximos)} partidos (Créditos restantes: {restantes})")
        return proximos
    except Exception as e:
        print(f"  [Aviso Odds API] {odds_key}: {e}")
    return []


def obtener_proximos_espn_copa(espn_slug, ahora_utc, limite_utc):
    """Respaldo gratuito para Copa Argentina si no aparece aún en The Odds API."""
    url = f"https://site.api.espn.com/apis/site/v2/sports/soccer/{espn_slug}/scoreboard"
    desde = ahora_utc.strftime("%Y%m%d")
    hasta = limite_utc.strftime("%Y%m%d")
    proximos = []
    try:
        r = requests.get(url, headers=HEADERS_WEB, params={"dates": f"{desde}-{hasta}", "limit": 100}, timeout=15)
        if r.status_code != 200:
            return proximos
        for ev in r.json().get("events", []):
            if ev.get("status", {}).get("type", {}).get("completed"):
                continue
            comp = (ev.get("competitions") or [{}])[0]
            competitors = comp.get("competitors", [])
            if len(competitors) != 2:
                continue
            home_c = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
            away_c = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])
            h_name = home_c.get("team", {}).get("displayName", "")
            a_name = away_c.get("team", {}).get("displayName", "")
            fecha_iso = ev.get("date", "")
            if not h_name or not a_name or not fecha_iso:
                continue
            try:
                dt_ev = datetime.fromisoformat(fecha_iso.replace("Z", "+00:00"))
                if not (ahora_utc < dt_ev <= limite_utc):
                    continue
            except Exception:
                continue
            ciudad = comp.get("venue", {}).get("address", {}).get("city", "")
            proximos.append({
                "id": f"espn_{ev.get('id')}",
                "commence_time": fecha_iso,
                "home_team": h_name,
                "away_team": a_name,
                "venue_city": ciudad,
                "sa_odds": {},
            })
    except Exception:
        pass
    return proximos


def extraer_cuotas_evento(evento, prev_odds):
    cuotas = {
        "home": 0, "draw": 0, "away": 0,
        "over25": 0, "under25": 0,
        "btts_yes": 0, "btts_no": 0,
        "pinnacle_home": 0, "pinnacle_draw": 0, "pinnacle_away": 0,
        "pinnacle_over25": 0, "pinnacle_under25": 0,
    }
    for bookie in evento.get("bookmakers", []):
        es_pin = (bookie.get("key") == "pinnacle")
        for market in bookie.get("markets", []):
            mkey = market.get("key")
            if mkey == "h2h":
                for out in market.get("outcomes", []):
                    name, price = out.get("name"), out.get("price", 0)
                    if name == evento["home_team"]:
                        if es_pin: cuotas["pinnacle_home"] = price
                        cuotas["home"] = max(cuotas["home"], price)
                    elif name == evento["away_team"]:
                        if es_pin: cuotas["pinnacle_away"] = price
                        cuotas["away"] = max(cuotas["away"], price)
                    elif name.lower() == "draw":
                        if es_pin: cuotas["pinnacle_draw"] = price
                        cuotas["draw"] = max(cuotas["draw"], price)
            elif mkey == "totals":
                for out in market.get("outcomes", []):
                    if out.get("point") == 2.5:
                        price = out.get("price", 0)
                        if out.get("name") == "Over":
                            if es_pin: cuotas["pinnacle_over25"] = price
                            cuotas["over25"] = max(cuotas["over25"], price)
                        elif out.get("name") == "Under":
                            if es_pin: cuotas["pinnacle_under25"] = price
                            cuotas["under25"] = max(cuotas["under25"], price)

    # Si vino desde SportAPI sin cuotas de The Odds API, usa las cuotas de SportAPI si existen
    sa_odds = evento.get("sa_odds") or {}
    for campo in ("home", "draw", "away", "over25", "under25"):
        if cuotas[campo] == 0 and sa_odds.get(campo, 0) > 1.01:
            cuotas[campo] = sa_odds[campo]

    steam_moves = []
    for campo in ("home", "draw", "away", "over25", "under25"):
        pin_key = f"pinnacle_{campo}"
        open_key = f"opening_{campo}"
        actual = cuotas.get(pin_key) or cuotas.get(campo) or 0
        apertura_previa = prev_odds.get(open_key) or prev_odds.get(pin_key) or prev_odds.get(campo) or 0
        apertura = apertura_previa if apertura_previa > 1.01 else actual
        cuotas[open_key] = apertura

        if actual > 1.01 and apertura > 1.01:
            cambio_pct = round(((actual - apertura) / apertura) * 100, 1)
            if cambio_pct <= -5.0:
                steam_moves.append({
                    "market": campo,
                    "open": apertura,
                    "now": actual,
                    "dropPct": cambio_pct,
                })

    return cuotas, steam_moves


# ==========================================
# 2. FOOTBALL-DATA.ORG (HISTORIAL + FUERZA DEL RIVAL)
# ==========================================
def obtener_historial_football_data(fd_code):
    if not fd_code or not FOOTBALL_DATA_KEY:
        return {}, {}, 1.35
    url = f"https://api.football-data.org/v4/competitions/{fd_code}/matches"
    historial, totales_equipo = {}, {}
    goles_liga, partidos_validos = 0, 0
    goles_local, goles_visita = 0, 0

    try:
        r = requests.get(url, headers=HEADERS_FD, params={"status": "FINISHED"}, timeout=20)
        if r.status_code == 429:
            print(f"  [Pausa Football-Data] Límite 10 req/min en {fd_code}, esperando 12s...")
            time.sleep(12)
            r = requests.get(url, headers=HEADERS_FD, params={"status": "FINISHED"}, timeout=20)
        if r.status_code != 200:
            print(f"  [Aviso Football-Data] {fd_code} -> Status {r.status_code}")
            return {}, {}, 1.35

        partidos = r.json().get("matches", [])
        for m in partidos:
            ft = m.get("score", {}).get("fullTime", {})
            gh, ga = ft.get("home"), ft.get("away")
            if gh is None or ga is None:
                continue

            partidos_validos += 1
            goles_liga += (gh + ga)
            goles_local += gh
            goles_visita += ga
            fecha = m.get("utcDate", "")
            h_team, a_team = m.get("homeTeam", {}), m.get("awayTeam", {})
            h_name = h_team.get("name") or h_team.get("shortName") or ""
            a_name = a_team.get("name") or a_team.get("shortName") or ""

            for t_nom, gf_m, ga_m in ((h_name, gh, ga), (a_name, ga, gh)):
                st = totales_equipo.setdefault(t_nom, {"pj": 0, "gf": 0, "ga": 0})
                st["pj"] += 1; st["gf"] += gf_m; st["ga"] += ga_m

            reg_h = {"date": fecha, "es_local": True,  "gf": gh, "ga": ga, "rival": a_name}
            reg_a = {"date": fecha, "es_local": False, "gf": ga, "ga": gh, "rival": h_name}

            for clave in (h_team.get("name"), h_team.get("shortName")):
                if clave: historial.setdefault(clave, []).append(reg_h)
            for clave in (a_team.get("name"), a_team.get("shortName")):
                if clave: historial.setdefault(clave, []).append(reg_a)

        for k in historial:
            historial[k].sort(key=lambda x: x["date"], reverse=True)

        avg_g_equipo = max(0.8, goles_liga / max(1, partidos_validos * 2))
        ratings_rivales = {
            t: {"gf_pg": v["gf"] / max(1, v["pj"]), "ga_pg": v["ga"] / max(1, v["pj"])}
            for t, v in totales_equipo.items()
        }
        FD_MEDIAS_SEDE[fd_code] = (goles_local / max(1, partidos_validos), goles_visita / max(1, partidos_validos), partidos_validos)
        print(f"  [Football-Data] {fd_code}: {partidos_validos} partidos | Media/equipo: {avg_g_equipo:.2f}")
        return historial, ratings_rivales, avg_g_equipo
    except Exception as e:
        print(f"  [Aviso Football-Data] {fd_code}: {e}")
    return {}, {}, 1.35


def calcular_desde_historial(partidos, es_local_hoy, fecha_partido_iso, avg_h, avg_a, ratings_rivales=None, avg_liga=1.35):
    base_gf = avg_h if es_local_hoy else avg_a
    base_ga = avg_a if es_local_hoy else avg_h
    ratings_rivales = ratings_rivales or {}

    rest_days = 5
    try:
        dt_hoy = datetime.fromisoformat(fecha_partido_iso.replace("Z", "+00:00"))
        dt_ult = datetime.fromisoformat(partidos[0]["date"].replace("Z", "+00:00"))
        rest_days = max(1, min(14, (dt_hoy - dt_ult).days))
    except Exception:
        pass

    gf_gen_s, ga_gen_s, w_gen = 0.0, 0.0, 0.0
    gf_sed_s, ga_sed_s, w_sed = 0.0, 0.0, 0.0
    xg_gen_s, xga_gen_s = 0.0, 0.0
    xg_sed_s, xga_sed_s = 0.0, 0.0

    ult5_res, pts_tot, dg_tot = [], 0, 0
    n_tot = len(partidos)

    for i, p in enumerate(partidos):
        gf, ga = p["gf"], p["ga"]
        dg_tot += (gf - ga)
        if gf > ga: pts_tot += 3; res = "W"
        elif gf == ga: pts_tot += 1; res = "D"
        else: res = "L"

        if i < 5: ult5_res.append(res)

        if i < 15:
            w = 0.92 ** i
            rival_info = ratings_rivales.get(p.get("rival", ""))
            if rival_info and avg_liga > 0:
                opp_def_ratio = clamp(rival_info["ga_pg"] / avg_liga, 0.72, 1.38)
                opp_att_ratio = clamp(rival_info["gf_pg"] / avg_liga, 0.72, 1.38)
            else:
                opp_def_ratio, opp_att_ratio = 1.0, 1.0

            gf_adj = soft_cap_goles(gf) / opp_def_ratio
            ga_adj = soft_cap_goles(ga) / opp_att_ratio

            gf_gen_s += gf * w; ga_gen_s += ga * w
            xg_gen_s += gf_adj * w; xga_gen_s += ga_adj * w
            w_gen += w

            if p.get("es_local") == es_local_hoy:
                gf_sed_s += gf * w; ga_sed_s += ga * w
                xg_sed_s += gf_adj * w; xga_sed_s += ga_adj * w
                w_sed += w

    gf_gen = (gf_gen_s + 2.0 * base_gf) / (w_gen + 2.0)
    ga_gen = (ga_gen_s + 2.0 * base_ga) / (w_gen + 2.0)
    xg_gen = (xg_gen_s + 3.0 * base_gf) / (w_gen + 3.0)
    xga_gen = (xga_gen_s + 3.0 * base_ga) / (w_gen + 3.0)

    if w_sed >= 1.8:
        gf_sed = (gf_sed_s + 2.0 * base_gf) / (w_sed + 2.0)
        ga_sed = (ga_sed_s + 2.0 * base_ga) / (w_sed + 2.0)
        xg_sed = (xg_sed_s + 3.0 * base_gf) / (w_sed + 3.0)
        xga_sed = (xga_sed_s + 3.0 * base_ga) / (w_sed + 3.0)
        gf_final, ga_final = round(0.65 * gf_sed + 0.35 * gf_gen, 2), round(0.65 * ga_sed + 0.35 * ga_gen, 2)
        xg_final, xga_final = round(0.60 * xg_sed + 0.40 * xg_gen, 2), round(0.60 * xga_sed + 0.40 * xga_gen, 2)
    else:
        gf_final, ga_final = round(gf_gen, 2), round(ga_gen, 2)
        xg_final, xga_final = round(xg_gen, 2), round(xga_gen, 2)

    form_str = "".join(reversed(ult5_res)) or "DDDDD"
    pts_5 = sum(3 if c == "W" else 1 if c == "D" else 0 for c in form_str)
    form_score = round(pts_5 / (len(form_str) * 3), 2)
    pseudo_elo = round(1380 + ((pts_tot / max(1, n_tot)) * 115) + ((dg_tot / max(1, n_tot)) * 45))

    return {
        "gf": gf_final, "ga": ga_final,
        "xg": xg_final, "xga": xga_final,
        "form_str": form_str, "form_score": form_score,
        "rest_days": rest_days, "pseudo_elo": pseudo_elo,
        "source": "Football-Data (SoS)",
    }


# ==========================================
# 3. ESPN API (ARGENTINA / COPAS / CIUDADES / RACHAS)
# ==========================================
def obtener_standings_espn(espn_slug):
    url = f"https://site.api.espn.com/apis/v2/sports/soccer/{espn_slug}/standings"
    equipos = {}
    try:
        r = requests.get(url, headers=HEADERS_WEB, timeout=15)
        if r.status_code != 200:
            return equipos
        data = r.json()
        bloques = []
        if "children" in data:
            for ch in data["children"]:
                bloques.extend(ch.get("standings", {}).get("entries", []))
        elif "standings" in data:
            bloques.extend(data["standings"].get("entries", []))

        for entry in bloques:
            team = entry.get("team", {})
            stats_map = {s.get("name"): s.get("value", 0) for s in entry.get("stats", [])}
            pj = float(stats_map.get("gamesPlayed", 0) or 0)
            gf = float(stats_map.get("pointsFor", 0) or 0)
            ga = float(stats_map.get("pointsAgainst", 0) or 0)
            pts = float(stats_map.get("points", 0) or 0)
            gd = float(stats_map.get("pointDifferential", gf - ga) or 0)

            info = {
                "pj": pj, "gf_pg": gf / max(1.0, pj), "ga_pg": ga / max(1.0, pj),
                "ppg": pts / max(1.0, pj), "gd_pg": gd / max(1.0, pj),
            }
            for clave in (team.get("displayName"), team.get("shortDisplayName"), team.get("name")):
                if clave: equipos[clave] = info
        if bloques:
            print(f"  [ESPN Standings] {espn_slug}: {len(bloques)} equipos.")
    except Exception as e:
        print(f"  [Aviso ESPN Standings] {espn_slug}: {e}")
    return equipos


def obtener_recientes_y_ciudades_espn(espn_slug, ahora_utc):
    url = f"https://site.api.espn.com/apis/site/v2/sports/soccer/{espn_slug}/scoreboard"
    historial, ciudades, formas_directas = {}, {}, {}

    ventanas = [
        ((ahora_utc - timedelta(days=32)).strftime("%Y%m%d"), (ahora_utc - timedelta(days=15)).strftime("%Y%m%d")),
        ((ahora_utc - timedelta(days=14)).strftime("%Y%m%d"), (ahora_utc + timedelta(days=4)).strftime("%Y%m%d")),
    ]

    for desde, hasta in ventanas:
        try:
            r = requests.get(url, headers=HEADERS_WEB, params={"dates": f"{desde}-{hasta}", "limit": 200}, timeout=15)
            if r.status_code != 200:
                continue
            for ev in r.json().get("events", []):
                comp = (ev.get("competitions") or [{}])[0]
                competitors = comp.get("competitors", [])
                if len(competitors) != 2:
                    continue

                ciudad = comp.get("venue", {}).get("address", {}).get("city", "")
                home_c = next((c for c in competitors if c.get("homeAway") == "home"), None)
                if home_c and ciudad:
                    t_home = home_c.get("team", {})
                    for clave in (t_home.get("displayName"), t_home.get("shortDisplayName"), t_home.get("name")):
                        if clave: ciudades[clave] = ciudad

                for c in competitors:
                    forma_ev = (c.get("form") or "").strip().upper()
                    if forma_ev and all(ch in "WDL" for ch in forma_ev):
                        t_info = c.get("team", {})
                        for clave in (t_info.get("displayName"), t_info.get("shortDisplayName"), t_info.get("name")):
                            if clave: formas_directas[clave] = forma_ev[-5:]

                if not ev.get("status", {}).get("type", {}).get("completed"):
                    continue

                fecha_ev = ev.get("date", "")
                for idx, c in enumerate(competitors):
                    rival = competitors[1 - idx]
                    t_info = c.get("team", {})
                    g_f = int(float(c.get("score", 0) or 0))
                    g_c = int(float(rival.get("score", 0) or 0))
                    reg = {
                        "date": fecha_ev, "es_local": (c.get("homeAway") == "home"),
                        "gf": g_f, "ga": g_c,
                        "rival": rival.get("team", {}).get("displayName", ""),
                    }
                    for clave in (t_info.get("displayName"), t_info.get("shortDisplayName"), t_info.get("name")):
                        if clave:
                            lista = historial.setdefault(clave, [])
                            if not any(x["date"] == fecha_ev for x in lista):
                                lista.append(reg)
        except Exception:
            continue

    for t in historial:
        historial[t].sort(key=lambda x: x["date"], reverse=True)
    return historial, ciudades, formas_directas


def construir_metricas_espn_y_sportapi(nombre_equipo, es_local, tabla_espn, hist_combinado, formas_espn, fecha_partido_iso, avg_h, avg_a, fuente_tag="ESPN"):
    base_gf = avg_h if es_local else avg_a
    base_ga = avg_a if es_local else avg_h
    ratio_sede = (avg_h / avg_a) if es_local else (avg_a / avg_h)

    info = buscar_equipo(nombre_equipo, tabla_espn)
    partidos = buscar_equipo(nombre_equipo, hist_combinado) or []
    forma_directa = buscar_equipo(nombre_equipo, formas_espn)

    if info and info["pj"] > 0:
        gf_raw = info["gf_pg"] * (ratio_sede ** 0.35)
        ga_raw = info["ga_pg"] * ((1.0 / ratio_sede) ** 0.35)
        gf_final = round((gf_raw * info["pj"] + 2.5 * base_gf) / (info["pj"] + 2.5), 2)
        ga_final = round((ga_raw * info["pj"] + 2.5 * base_ga) / (info["pj"] + 2.5), 2)
        xg_final = round((gf_raw * info["pj"] + 4.5 * base_gf) / (info["pj"] + 4.5), 2)
        xga_final = round((ga_raw * info["pj"] + 4.5 * base_ga) / (info["pj"] + 4.5), 2)
        pseudo_elo = round(1380 + (info["ppg"] * 115) + (info["gd_pg"] * 45))
    elif len(partidos) >= 3:
        # Si es equipo de ascenso/Copa Argentina sin tabla en primera, calcula desde su historial reciente SportAPI/ESPN
        gf_rec_avg = sum(p["gf"] for p in partidos[:8]) / min(8, len(partidos))
        ga_rec_avg = sum(p["ga"] for p in partidos[:8]) / min(8, len(partidos))
        gf_final = round((gf_rec_avg * 4 + 2.5 * base_gf) / 6.5, 2)
        ga_final = round((ga_rec_avg * 4 + 2.5 * base_ga) / 6.5, 2)
        xg_final, xga_final = gf_final, ga_final
        pseudo_elo = 1485
    else:
        gf_final, ga_final = base_gf, base_ga
        xg_final, xga_final = base_gf, base_ga
        pseudo_elo = 1520

    if len(partidos) >= 3:
        gf_rec = sum(soft_cap_goles(p["gf"]) for p in partidos[:5]) / min(5, len(partidos))
        ga_rec = sum(soft_cap_goles(p["ga"]) for p in partidos[:5]) / min(5, len(partidos))
        xg_final = round(0.70 * xg_final + 0.30 * (gf_rec * (ratio_sede ** 0.25)), 2)
        xga_final = round(0.70 * xga_final + 0.30 * (ga_rec * ((1.0 / ratio_sede) ** 0.25)), 2)

    rest_days = 5
    form_str = ""
    if partidos:
        try:
            dt_hoy = datetime.fromisoformat(fecha_partido_iso.replace("Z", "+00:00"))
            dt_ult = datetime.fromisoformat(partidos[0]["date"].replace("Z", "+00:00"))
            rest_days = max(1, min(14, (dt_hoy - dt_ult).days))
        except Exception:
            pass
        ult5 = ["W" if p["gf"] > p["ga"] else ("L" if p["gf"] < p["ga"] else "D") for p in partidos[:5]]
        form_str = "".join(reversed(ult5))

    if not form_str and forma_directa: form_str = forma_directa
    if not form_str: form_str = "DDDDD"

    pts_5 = sum(3 if c == "W" else 1 if c == "D" else 0 for c in form_str)
    form_score = round(pts_5 / (len(form_str) * 3), 2)

    return {
        "gf": gf_final, "ga": ga_final, "xg": xg_final, "xga": xga_final,
        "form_str": form_str, "form_score": form_score,
        "rest_days": rest_days, "pseudo_elo": pseudo_elo, "source": fuente_tag,
    }


# ==========================================
# 4. OPEN-METEO + CLUB ELO
# ==========================================
def obtener_factor_clima(ciudad, fecha_iso):
    if not ciudad or not fecha_iso:
        return 1.0
    ciudad_limpia = ciudad.split(",")[0].strip()
    if ciudad_limpia not in CACHE_CIUDADES:
        try:
            r = requests.get("https://geocoding-api.open-meteo.com/v1/search", params={"name": ciudad_limpia, "count": 1}, timeout=10)
            res = r.json().get("results", [])
            CACHE_CIUDADES[ciudad_limpia] = (res[0]["latitude"], res[0]["longitude"]) if res else None
        except Exception:
            CACHE_CIUDADES[ciudad_limpia] = None

    coords = CACHE_CIUDADES[ciudad_limpia]
    if not coords:
        return 1.0
    try:
        dt_utc = datetime.fromisoformat(fecha_iso.replace("Z", "+00:00")).astimezone(timezone.utc)
        hora_obj, dia = dt_utc.strftime("%Y-%m-%dT%H:00"), dt_utc.strftime("%Y-%m-%d")
        r = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={"latitude": coords[0], "longitude": coords[1], "hourly": "temperature_2m,precipitation,wind_speed_10m", "timezone": "UTC", "start_date": dia, "end_date": dia},
            timeout=10,
        )
        hourly = r.json().get("hourly", {})
        tiempos = hourly.get("time", [])
        if hora_obj in tiempos:
            idx = tiempos.index(hora_obj)
            temp, lluvia, viento = hourly["temperature_2m"][idx], hourly["precipitation"][idx], hourly["wind_speed_10m"][idx]
            factor = 1.0
            if lluvia >= 4.0: factor -= 0.08
            elif lluvia >= 1.0: factor -= 0.04
            if viento >= 35.0: factor -= 0.06
            elif viento >= 22.0: factor -= 0.03
            if temp >= 33.0 or temp <= 2.0: factor -= 0.03
            return round(max(0.84, factor), 2)
    except Exception:
        pass
    return 1.0


def obtener_tabla_elo(fecha_str):
    elo_map = {}
    try:
        r = requests.get(f"http://api.clubelo.com/{fecha_str}", timeout=15)
        if r.status_code == 200:
            for row in csv.DictReader(io.StringIO(r.text)):
                if row.get("Club") and row.get("Elo"):
                    elo_map[row["Club"].strip()] = round(float(row["Elo"]))
    except Exception:
        pass
    return elo_map


def buscar_elo(nombre_equipo, elo_map):
    if not elo_map:
        return None
    match = difflib.get_close_matches(nombre_equipo, elo_map.keys(), n=1, cutoff=0.6)
    return elo_map[match[0]] if match else None


# ==========================================
# 5. FLUJO PRINCIPAL + AUTO-CALIBRACIÓN
# ==========================================
def medias_liga_efectivas(cfg):
    """Mezcla las medias fijas de la liga con las reales de Football-Data.
    Si algo falla o la muestra es chica, devuelve las medias fijas."""
    base_h, base_a = cfg["avg_h"], cfg["avg_a"]
    if not USAR_MEDIAS_REALES:
        return base_h, base_a
    try:
        real_h, real_a, n = FD_MEDIAS_SEDE.get(cfg.get("fd_code"), (0, 0, 0))
        if n < MEDIAS_MIN_PARTIDOS or real_h <= 0 or real_a <= 0:
            return base_h, base_a
        w = min(MEDIAS_PESO_MAX, n / MEDIAS_PARTIDOS_PLENO)
        ef_h = clamp((1 - w) * base_h + w * real_h, 0.8 * base_h, 1.3 * base_h)
        ef_a = clamp((1 - w) * base_a + w * real_a, 0.8 * base_a, 1.3 * base_a)
        print(f"  [Medias liga] {cfg['nombre']}: local {base_h:.2f}->{ef_h:.2f} | visita {base_a:.2f}->{ef_a:.2f} (n={n}, peso real {w:.2f})")
        return round(ef_h, 3), round(ef_a, 3)
    except Exception as e:
        print(f"  [Aviso medias liga] {cfg.get('nombre')}: {e}")
        return base_h, base_a


def main():
    ahora_utc = datetime.now(timezone.utc)
    limite_utc = ahora_utc + timedelta(hours=HORAS_ADELANTO)
    hoy = ahora_utc.strftime("%Y-%m-%d")
    dc_total = 0
    print(f"Iniciando QuantFutbol V5 (Odds + Football-Data + SportAPI + ESPN) desde {hoy} (+{HORAS_ADELANTO}h)")

    prev_odds_map = cargar_cuotas_previas("partidos_hoy.json")
    cal_data = cargar_historial_calibracion(HISTORIAL_FILE)
    records_by_id = {str(r["id"]): r for r in cal_data.get("records", [])}

    ligas_por_liquidar = set()
    for r in records_by_id.values():
        if r.get("status") == "pending":
            try:
                dt_r = datetime.fromisoformat(r["date"].replace("Z", "+00:00"))
                if (ahora_utc - dt_r).total_seconds() >= 2.5 * 3600:
                    ligas_por_liquidar.add(r["league"])
            except Exception:
                pass

    elo_map = obtener_tabla_elo(hoy)
    sa_eventos_prox, sa_historial, sa_ciudades = obtener_datos_sportapi(ahora_utc)

    global_fd_hist, global_fd_ratings = {}, {}
    global_espn_tablas, global_espn_hist, global_espn_formas, global_espn_ciudades = {}, {}, {}, {}
    # Inicializar pool combinado con datos de SportAPI
    for k, v in sa_historial.items():
        global_espn_hist[k] = list(v)
    global_espn_ciudades.update(sa_ciudades)

    partidos_salida = []

    for cfg in LIGAS_OBJETIVO:
        eventos = obtener_eventos_y_cuotas(cfg["odds_key"], ahora_utc, limite_utc)

        # Si es Copa Argentina u otra copa configurada con SportAPI, fusionar partidos desde SportAPI y ESPN
        sa_query = cfg.get("sportapi_query")
        if sa_query:
            q_norm = normalizar(sa_query)
            candidatos_extra = [
                ev for ev in sa_eventos_prox
                if q_norm in normalizar(ev.get("tournament", ""))
            ]
            if not candidatos_extra and cfg["espn"] == "arg.copa":
                candidatos_extra = obtener_proximos_espn_copa(cfg["espn"], ahora_utc, limite_utc)

            for cand in candidatos_extra:
                ya_existe = any(
                    nombres_coinciden(cand["home_team"], e["home_team"]) and nombres_coinciden(cand["away_team"], e["away_team"])
                    for e in eventos
                )
                if not ya_existe:
                    eventos.append(cand)
            if candidatos_extra:
                print(f"  [SportAPI / Copa] {cfg['nombre']}: {len(eventos)} partidos activos.")

        necesita_liquidar = cfg["nombre"] in ligas_por_liquidar
        if not eventos and not necesita_liquidar:
            continue

        fd_hist, fd_ratings, avg_liga_fd = obtener_historial_football_data(cfg["fd_code"])
        avg_h_ef, avg_a_ef = medias_liga_efectivas(cfg)
        espn_tablas = obtener_standings_espn(cfg["espn"]) if eventos else {}
        espn_recientes, espn_ciudades, espn_formas = obtener_recientes_y_ciudades_espn(cfg["espn"], ahora_utc)

        global_fd_hist.update(fd_hist)
        global_fd_ratings.update(fd_ratings)
        global_espn_tablas.update(espn_tablas)
        for k, v in espn_recientes.items():
            lista = global_espn_hist.setdefault(k, [])
            for item in v:
                if not any(x["date"] == item["date"] for x in lista):
                    lista.append(item)
            lista.sort(key=lambda x: x["date"], reverse=True)
        global_espn_formas.update(espn_formas)
        global_espn_ciudades.update(espn_ciudades)

        for ev in eventos:
            ev_id = str(ev["id"])
            home_name, away_name = ev["home_team"], ev["away_team"]
            fecha_iso = ev["commence_time"]
            print(f"  Procesando: {home_name} vs {away_name} ({cfg['nombre']})...")

            hist_h = buscar_equipo(home_name, fd_hist) or buscar_equipo(home_name, global_fd_hist)
            hist_a = buscar_equipo(away_name, fd_hist) or buscar_equipo(away_name, global_fd_hist)

            tiene_sa_h = bool(buscar_equipo(home_name, sa_historial))
            tiene_sa_a = bool(buscar_equipo(away_name, sa_historial))
            tag_h = "SportAPI + ESPN" if tiene_sa_h else "ESPN"
            tag_a = "SportAPI + ESPN" if tiene_sa_a else "ESPN"

            if hist_h and len(hist_h) >= 4:
                stats_h = calcular_desde_historial(hist_h, True, fecha_iso, avg_h_ef, avg_a_ef, fd_ratings or global_fd_ratings, avg_liga_fd)
            else:
                stats_h = construir_metricas_espn_y_sportapi(
                    home_name, True, global_espn_tablas, global_espn_hist,
                    espn_formas if buscar_equipo(home_name, espn_formas) else global_espn_formas,
                    fecha_iso, avg_h_ef, avg_a_ef, fuente_tag=tag_h,
                )

            if hist_a and len(hist_a) >= 4:
                stats_a = calcular_desde_historial(hist_a, False, fecha_iso, avg_h_ef, avg_a_ef, fd_ratings or global_fd_ratings, avg_liga_fd)
            else:
                stats_a = construir_metricas_espn_y_sportapi(
                    away_name, False, global_espn_tablas, global_espn_hist,
                    espn_formas if buscar_equipo(away_name, espn_formas) else global_espn_formas,
                    fecha_iso, avg_h_ef, avg_a_ef, fuente_tag=tag_a,
                )

            cuotas, steam_moves = extraer_cuotas_evento(ev, prev_odds_map.get(ev_id, {}))
            ciudad = ev.get("venue_city") or buscar_equipo(home_name, espn_ciudades) or buscar_equipo(home_name, global_espn_ciudades) or ""
            weather_factor = obtener_factor_clima(ciudad, fecha_iso)

            elo_h = buscar_elo(home_name, elo_map)
            elo_a = buscar_elo(away_name, elo_map)
            if elo_h is None or elo_a is None:
                elo_h, elo_a = stats_h["pseudo_elo"], stats_a["pseudo_elo"]

            data_source = f"{stats_h['source']} / {stats_a['source']}"
            rec_pin_weight = 0.55 if "ESPN" in data_source else 0.30

            partido_obj = {
                "id": ev_id,
                "league": cfg["nombre"],
                "date": fecha_iso,
                "homeTeam": home_name,
                "awayTeam": away_name,
                "stats": {
                    "homeGoalsFor": stats_h["gf"],
                    "homeGoalsAgainst": stats_h["ga"],
                    "homeXG": stats_h["xg"],
                    "homeXGA": stats_h["xga"],
                    "awayGoalsFor": stats_a["gf"],
                    "awayGoalsAgainst": stats_a["ga"],
                    "awayXG": stats_a["xg"],
                    "awayXGA": stats_a["xga"],
                    "leagueAvgHome": avg_h_ef,
                    "leagueAvgAway": avg_a_ef,
                },
                "context": {
                    "homeElo": elo_h,
                    "awayElo": elo_a,
                    "homeForm": stats_h["form_str"],
                    "awayForm": stats_a["form_str"],
                    "homeFormScore": stats_h["form_score"],
                    "awayFormScore": stats_a["form_score"],
                    "homeRestDays": stats_h["rest_days"],
                    "awayRestDays": stats_a["rest_days"],
                    "homeInjuryImpact": 0.0,
                    "awayInjuryImpact": 0.0,
                    "homeInjuriesList": [],
                    "awayInjuriesList": [],
                    "weatherFactor": weather_factor,
                    "steamMoves": steam_moves,
                    "dataSource": data_source,
                    "recommendedPinnacleWeight": rec_pin_weight,
                },
                "odds": cuotas,
            }
            dc_pred = None
            if dc_modelo is not None:
                dc_pred = dc_modelo.predecir(cfg.get("fd_code"), home_name, away_name)
                if dc_pred:
                    partido_obj["dc"] = dc_pred
                    dc_total += 1
                    if not dc_pred.get("equiposOK"):
                        print(f"  [DC] Aviso: equipo sin emparejar en {cfg['nombre']}: {home_name} / {away_name}")
            partidos_salida.append(partido_obj)

            if ev_id not in records_by_id:
                pred = calcular_prediccion_modelo(partido_obj)
                records_by_id[ev_id] = {
                    "id": ev_id,
                    "league": cfg["nombre"],
                    "date": fecha_iso,
                    "homeTeam": home_name,
                    "awayTeam": away_name,
                    "dataSource": data_source,
                    "status": "pending",
                    "pred": {
                        "pHome": pred["pHome"], "pDraw": pred["pDraw"], "pAway": pred["pAway"],
                        "pOver25": pred["pOver25"], "pUnder25": pred["pUnder25"],
                        "pinnacleWeight": pred["pinnacleWeight"],
                        "lamH": pred["lamH"], "lamA": pred["lamA"],
                    },
                    "picks": pred["picks"],
                    "dcPred": ({k: dc_pred[k] for k in ("pHome", "pDraw", "pAway", "pOver25", "lamH", "lamA", "k", "equiposOK")}
                               if dc_pred else None),
                    "openOdds": {
                        "pinnacle": {"home": cuotas["pinnacle_home"], "draw": cuotas["pinnacle_draw"], "away": cuotas["pinnacle_away"],
                                     "over25": cuotas["pinnacle_over25"], "under25": cuotas["pinnacle_under25"]},
                        "mejorPrecio": {"home": cuotas["home"], "draw": cuotas["draw"], "away": cuotas["away"],
                                        "over25": cuotas["over25"], "under25": cuotas["under25"]},
                    },
                    "closingOdds": {
                        "home": cuotas["pinnacle_home"] or cuotas["home"],
                        "draw": cuotas["pinnacle_draw"] or cuotas["draw"],
                        "away": cuotas["pinnacle_away"] or cuotas["away"],
                        "over25": cuotas["pinnacle_over25"] or cuotas["over25"],
                        "under25": cuotas["pinnacle_under25"] or cuotas["under25"],
                    },
                }
            elif records_by_id[ev_id].get("status") == "pending":
                records_by_id[ev_id]["closingOdds"] = {
                    "home": cuotas["pinnacle_home"] or cuotas["home"],
                    "draw": cuotas["pinnacle_draw"] or cuotas["draw"],
                    "away": cuotas["pinnacle_away"] or cuotas["away"],
                    "over25": cuotas["pinnacle_over25"] or cuotas["over25"],
                    "under25": cuotas["pinnacle_under25"] or cuotas["under25"],
                }

    # Liquidar partidos pendientes ya finalizados
    liquidados_hoy = 0
    pools_liquidacion = (global_fd_hist, sa_historial, global_espn_hist)
    for rec in records_by_id.values():
        if rec.get("status") != "pending":
            continue
        try:
            dt_r = datetime.fromisoformat(rec["date"].replace("Z", "+00:00"))
        except Exception:
            continue
        if (ahora_utc - dt_r).total_seconds() < 2.5 * 3600:
            continue

        marcador = buscar_marcador_final(rec, pools_liquidacion)
        if marcador is None:
            continue

        gh, ga = marcador
        res_1x2 = "home" if gh > ga else ("away" if ga > gh else "draw")
        es_over25 = (gh + ga) >= 3

        pr = rec["pred"]
        y_h = 1.0 if res_1x2 == "home" else 0.0
        y_d = 1.0 if res_1x2 == "draw" else 0.0
        y_a = 1.0 if res_1x2 == "away" else 0.0
        y_o = 1.0 if es_over25 else 0.0

        rec["finalScore"] = f"{gh}-{ga}"
        rec["actualResult"] = res_1x2
        rec["actualOver25"] = es_over25
        rec["brier1x2"] = round((pr["pHome"] - y_h) ** 2 + (pr["pDraw"] - y_d) ** 2 + (pr["pAway"] - y_a) ** 2, 4)
        rec["brierOU25"] = round((pr["pOver25"] - y_o) ** 2, 4)
        rec["status"] = "settled"
        rec["settledAt"] = ahora_utc.isoformat()

        closing = rec.get("closingOdds", {})
        for pk in rec.get("picks", []):
            mk = pk["market"]
            won = (mk == res_1x2) or (mk == "over25" and es_over25) or (mk == "under25" and not es_over25)
            pk["won"] = won
            pk["profitU"] = round(pk["oddsTaken"] - 1.0, 2) if won else -1.0
            c_odd = closing.get(mk, 0)
            pk["clvPct"] = round(((pk["oddsTaken"] / c_odd) - 1.0) * 100.0, 2) if c_odd > 1.01 else None

        liquidados_hoy += 1

    if dc_modelo is not None:
        n_cierres = completar_cierres_reales(list(records_by_id.values()), {c["nombre"]: c.get("fd_code") for c in LIGAS_OBJETIVO})
        con_cierre = sum(1 for r_ in records_by_id.values() if r_.get("closingCsv"))
        print(f"[Cierre real] {n_cierres} registros nuevos con cuotas de cierre de football-data.co.uk ({con_cierre} en total).")

    partidos_salida.sort(key=lambda x: x["date"])
    partidos_salida = partidos_salida[:MAX_PARTIDOS_DIA]
    with open("partidos_hoy.json", "w", encoding="utf-8") as fp:
        json.dump({"updatedAt": ahora_utc.isoformat(), "date": hoy, "matches": partidos_salida}, fp, ensure_ascii=False, indent=2)

    lista_records = sorted(records_by_id.values(), key=lambda x: x["date"], reverse=True)[:400]
    resumen = calcular_resumen_calibracion(lista_records)
    with open(HISTORIAL_FILE, "w", encoding="utf-8") as fp:
        json.dump({"updatedAt": ahora_utc.isoformat(), "summary": resumen, "records": lista_records}, fp, ensure_ascii=False, indent=2)

    print(f"\nListo. partidos_hoy.json: {len(partidos_salida)} partidos | Calibración: {len(lista_records)} registrados, {liquidados_hoy} liquidados hoy.")
    if dc_modelo is not None:
        n_dc_json = sum(1 for p_ in partidos_salida if p_.get("dc"))
        print(f"[DC] Dixon-Coles en {n_dc_json} de {len(partidos_salida)} partidos del JSON ({dc_total} calculados en total).")


if __name__ == "__main__":
    main()

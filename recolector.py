import os
import re
import json
import csv
import io
import time
import difflib
import unicodedata
from datetime import datetime, timezone, timedelta
import requests

# ==========================================
# CONFIGURACIÓN PRINCIPAL (QUANTFUTBOL V3)
# ==========================================
ODDS_API_KEY = os.environ.get("ODDS_API_KEY", "")
FOOTBALL_DATA_KEY = os.environ.get("FOOTBALL_DATA_KEY", "")

MAX_PARTIDOS_DIA = 30
HORAS_ADELANTO = 96  # Próximas 96 horas (4 días)

# Ligas domésticas primero para que sus historiales sirvan de respaldo en Copas
LIGAS_OBJETIVO = [
    # --- SUDAMÉRICA (DOMÉSTICAS) ---
    {"nombre": "Liga Profesional Argentina", "odds_key": "soccer_argentina_primera_division", "fd_code": None,  "espn": "arg.1",                 "avg_h": 1.28, "avg_a": 0.94},
    {"nombre": "Brasileirão Serie A",        "odds_key": "soccer_brazil_campeonato",          "fd_code": "BSA", "espn": "bra.1",                 "avg_h": 1.48, "avg_a": 1.02},
    # --- EUROPA (DOMÉSTICAS) ---
    {"nombre": "Premier League",             "odds_key": "soccer_epl",                        "fd_code": "PL",  "espn": "eng.1",                 "avg_h": 1.62, "avg_a": 1.32},
    {"nombre": "LaLiga",                     "odds_key": "soccer_spain_la_liga",              "fd_code": "PD",  "espn": "esp.1",                 "avg_h": 1.48, "avg_a": 1.12},
    {"nombre": "Serie A",                    "odds_key": "soccer_italy_serie_a",              "fd_code": "SA",  "espn": "ita.1",                 "avg_h": 1.45, "avg_a": 1.15},
    {"nombre": "Bundesliga",                 "odds_key": "soccer_germany_bundesliga",         "fd_code": "BL1", "espn": "ger.1",                 "avg_h": 1.75, "avg_a": 1.38},
    # --- COPAS INTERNACIONALES ---
    {"nombre": "UEFA Europa League",         "odds_key": "soccer_uefa_europa_league",         "fd_code": None,  "espn": "uefa.europa",           "avg_h": 1.62, "avg_a": 1.24},
    {"nombre": "Champions League",           "odds_key": "soccer_uefa_champs_league",         "fd_code": "CL",  "espn": "uefa.champions",        "avg_h": 1.68, "avg_a": 1.30},
    {"nombre": "Copa Libertadores",          "odds_key": "soccer_conmebol_copa_libertadores", "fd_code": None,  "espn": "conmebol.libertadores", "avg_h": 1.50, "avg_a": 0.95},
]

HEADERS_FD = {"X-Auth-Token": FOOTBALL_DATA_KEY}
HEADERS_WEB = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
CACHE_CIUDADES = {}

STOP_WORDS = {
    "fc", "cf", "sc", "ec", "ac", "ca", "cd", "rc", "rcd", "ud", "sd",
    "sv", "vfb", "vfl", "tsg", "afc", "club", "de", "del", "la", "el",
    "ba", "sp", "rj", "mg", "rs", "pr", "ce", "pe", "go", "sc", "es",
}


def normalizar(texto):
    t = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode("ascii")
    t = re.sub(r"[^a-z0-9\s]", " ", t.lower())
    tokens = [tok for tok in t.split() if tok not in STOP_WORDS]
    return " ".join(tokens) if tokens else t.strip()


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

    # Coincidencia parcial segura (solo si tiene >= 4 caracteres)
    for k_norm, k_orig in mapa_norm.items():
        if len(objetivo_norm) >= 4 and len(k_norm) >= 4:
            if objetivo_norm in k_norm or k_norm in objetivo_norm:
                return diccionario[k_orig]

    # Coincidencia por tokens compartidos (ej. "instituto cordoba" vs "instituto")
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
    """Recorte suave (winsorización): evita que un 6-0 aislado rompa Poisson."""
    return goles if goles <= 3.0 else 3.0 + 0.30 * (goles - 3.0)


def clamp(val, minimo, maximo):
    return max(minimo, min(maximo, val))


# ==========================================
# 0. MEMORIA DE APERTURA (STEAM MOVES)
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


# ==========================================
# 1. THE ODDS API (CARTELERA + CUOTAS + PINNACLE O/U)
# ==========================================
def obtener_eventos_y_cuotas(odds_key, ahora_utc, limite_utc):
    url = f"https://api.the-odds-api.com/v4/sports/{odds_key}/odds"
    params = {
        "apiKey": ODDS_API_KEY,
        "regions": "eu",
        "markets": "h2h,totals",
        "oddsFormat": "decimal",
    }
    try:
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

    # Memoria de cuota de apertura y detección de Steam Moves (caída >= 5%)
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
    historial = {}
    totales_equipo = {}
    goles_liga, partidos_validos = 0, 0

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
            fecha = m.get("utcDate", "")
            h_team, a_team = m.get("homeTeam", {}), m.get("awayTeam", {})
            h_name = h_team.get("name") or h_team.get("shortName") or ""
            a_name = a_team.get("name") or a_team.get("shortName") or ""

            for t_nom, gf_m, ga_m in ((h_name, gh, ga), (a_name, ga, gh)):
                st = totales_equipo.setdefault(t_nom, {"pj": 0, "gf": 0, "ga": 0})
                st["pj"] += 1
                st["gf"] += gf_m
                st["ga"] += ga_m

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
            t: {
                "gf_pg": v["gf"] / max(1, v["pj"]),
                "ga_pg": v["ga"] / max(1, v["pj"]),
            }
            for t, v in totales_equipo.items()
        }
        print(f"  [Football-Data] {fd_code}: {partidos_validos} partidos | Media/equipo: {avg_g_equipo:.2f} goles.")
        return historial, ratings_rivales, avg_g_equipo
    except Exception as e:
        print(f"  [Aviso Football-Data] {fd_code}: {e}")
    return {}, {}, 1.35


def calcular_desde_historial(partidos, es_local_hoy, fecha_partido_iso, avg_h, avg_a, ratings_rivales=None, avg_liga=1.35):
    """Calcula goles crudos + xG sintético (winsorizado y ajustado por fuerza del rival)."""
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

    # Acumuladores ajustados por SoS + winsorización (actúan como proxy de xG)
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

        if i < 5:
            ult5_res.append(res)

        if i < 15:
            w = 0.92 ** i

            # Ajuste por fuerza del rival (Strength of Schedule)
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

    # Goles reales ponderados (regresión suave)
    gf_gen = (gf_gen_s + 2.0 * base_gf) / (w_gen + 2.0)
    ga_gen = (ga_gen_s + 2.0 * base_ga) / (w_gen + 2.0)

    # Rendimiento subyacente ajustado por rival + winsorizado (regresión bayesiana más firme)
    xg_gen = (xg_gen_s + 3.0 * base_gf) / (w_gen + 3.0)
    xga_gen = (xga_gen_s + 3.0 * base_ga) / (w_gen + 3.0)

    if w_sed >= 1.8:
        gf_sed = (gf_sed_s + 2.0 * base_gf) / (w_sed + 2.0)
        ga_sed = (ga_sed_s + 2.0 * base_ga) / (w_sed + 2.0)
        xg_sed = (xg_sed_s + 3.0 * base_gf) / (w_sed + 3.0)
        xga_sed = (xga_sed_s + 3.0 * base_ga) / (w_sed + 3.0)

        gf_final = round(0.65 * gf_sed + 0.35 * gf_gen, 2)
        ga_final = round(0.65 * ga_sed + 0.35 * ga_gen, 2)
        xg_final = round(0.60 * xg_sed + 0.40 * xg_gen, 2)
        xga_final = round(0.60 * xga_sed + 0.40 * xga_gen, 2)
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
                "pj": pj,
                "gf_pg": gf / max(1.0, pj),
                "ga_pg": ga / max(1.0, pj),
                "ppg": pts / max(1.0, pj),
                "gd_pg": gd / max(1.0, pj),
            }
            for clave in (team.get("displayName"), team.get("shortDisplayName"), team.get("name")):
                if clave:
                    equipos[clave] = info
        print(f"  [ESPN Standings] {espn_slug}: {len(bloques)} equipos.")
    except Exception as e:
        print(f"  [Aviso ESPN Standings] {espn_slug}: {e}")
    return equipos


def obtener_recientes_y_ciudades_espn(espn_slug, ahora_utc):
    """Consulta dos ventanas de fechas para no perder partidos recientes ni rachas."""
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
                        if clave:
                            ciudades[clave] = ciudad

                # Capturar racha oficial directa de ESPN si viene en el evento
                for c in competitors:
                    forma_ev = (c.get("form") or "").strip().upper()
                    if forma_ev and all(ch in "WDL" for ch in forma_ev):
                        t_info = c.get("team", {})
                        for clave in (t_info.get("displayName"), t_info.get("shortDisplayName"), t_info.get("name")):
                            if clave:
                                formas_directas[clave] = forma_ev[-5:]

                if not ev.get("status", {}).get("type", {}).get("completed"):
                    continue

                fecha_ev = ev.get("date", "")
                for idx, c in enumerate(competitors):
                    rival = competitors[1 - idx]
                    t_info = c.get("team", {})
                    g_f = int(float(c.get("score", 0) or 0))
                    g_c = int(float(rival.get("score", 0) or 0))
                    es_loc = (c.get("homeAway") == "home")
                    reg = {
                        "date": fecha_ev,
                        "es_local": es_loc,
                        "gf": g_f,
                        "ga": g_c,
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


def construir_metricas_espn(nombre_equipo, es_local, tabla_espn, hist_espn, formas_espn, fecha_partido_iso, avg_h, avg_a):
    base_gf = avg_h if es_local else avg_a
    base_ga = avg_a if es_local else avg_h
    ratio_sede = (avg_h / avg_a) if es_local else (avg_a / avg_h)

    info = buscar_equipo(nombre_equipo, tabla_espn)
    partidos = buscar_equipo(nombre_equipo, hist_espn) or []
    forma_directa = buscar_equipo(nombre_equipo, formas_espn)

    # 1. Goles de temporada + ajuste suave de xG sintético
    if info and info["pj"] > 0:
        gf_raw = info["gf_pg"] * (ratio_sede ** 0.35)
        ga_raw = info["ga_pg"] * ((1.0 / ratio_sede) ** 0.35)
        gf_final = round((gf_raw * info["pj"] + 2.5 * base_gf) / (info["pj"] + 2.5), 2)
        ga_final = round((ga_raw * info["pj"] + 2.5 * base_ga) / (info["pj"] + 2.5), 2)
        # xG sintético más conservador (regresión mayor hacia la media + winsorización reciente)
        xg_final = round((gf_raw * info["pj"] + 4.5 * base_gf) / (info["pj"] + 4.5), 2)
        xga_final = round((ga_raw * info["pj"] + 4.5 * base_ga) / (info["pj"] + 4.5), 2)
        pseudo_elo = round(1380 + (info["ppg"] * 115) + (info["gd_pg"] * 45))
    else:
        gf_final, ga_final = base_gf, base_ga
        xg_final, xga_final = base_gf, base_ga
        pseudo_elo = 1550

    # Si tenemos partidos recientes reales en ESPN, mezclamos su señal winsorizada en xG
    if len(partidos) >= 3:
        gf_rec = sum(soft_cap_goles(p["gf"]) for p in partidos[:5]) / min(5, len(partidos))
        ga_rec = sum(soft_cap_goles(p["ga"]) for p in partidos[:5]) / min(5, len(partidos))
        xg_final = round(0.70 * xg_final + 0.30 * (gf_rec * (ratio_sede ** 0.25)), 2)
        xga_final = round(0.70 * xga_final + 0.30 * (ga_rec * ((1.0 / ratio_sede) ** 0.25)), 2)

    # 2. Días reales de descanso y racha real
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

    if not form_str and forma_directa:
        form_str = forma_directa
    if not form_str:
        form_str = "DDDDD"

    pts_5 = sum(3 if c == "W" else 1 if c == "D" else 0 for c in form_str)
    form_score = round(pts_5 / (len(form_str) * 3), 2)

    return {
        "gf": gf_final, "ga": ga_final,
        "xg": xg_final, "xga": xga_final,
        "form_str": form_str, "form_score": form_score,
        "rest_days": rest_days, "pseudo_elo": pseudo_elo,
        "source": "ESPN",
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
# 5. FLUJO PRINCIPAL
# ==========================================
def main():
    ahora_utc = datetime.now(timezone.utc)
    limite_utc = ahora_utc + timedelta(hours=HORAS_ADELANTO)
    hoy = ahora_utc.strftime("%Y-%m-%d")
    print(f"Iniciando QuantFutbol V3 desde {hoy} (+{HORAS_ADELANTO}h)")

    prev_odds_map = cargar_cuotas_previas("partidos_hoy.json")
    elo_map = obtener_tabla_elo(hoy)

    # Pools globales para que equipos de Copas hereden su historial doméstico real
    global_fd_hist, global_fd_ratings = {}, {}
    global_espn_tablas, global_espn_hist, global_espn_formas, global_espn_ciudades = {}, {}, {}, {}

    partidos_salida = []

    for cfg in LIGAS_OBJETIVO:
        eventos = obtener_eventos_y_cuotas(cfg["odds_key"], ahora_utc, limite_utc)
        if not eventos:
            continue

        fd_hist, fd_ratings, avg_liga_fd = obtener_historial_football_data(cfg["fd_code"])
        espn_tablas = obtener_standings_espn(cfg["espn"])
        espn_recientes, espn_ciudades, espn_formas = obtener_recientes_y_ciudades_espn(cfg["espn"], ahora_utc)

        # Alimentar pools globales
        global_fd_hist.update(fd_hist)
        global_fd_ratings.update(fd_ratings)
        global_espn_tablas.update(espn_tablas)
        for k, v in espn_recientes.items():
            global_espn_hist.setdefault(k, []).extend(v)
            global_espn_hist[k].sort(key=lambda x: x["date"], reverse=True)
        global_espn_formas.update(espn_formas)
        global_espn_ciudades.update(espn_ciudades)

        for ev in eventos:
            ev_id = str(ev["id"])
            home_name, away_name = ev["home_team"], ev["away_team"]
            fecha_iso = ev["commence_time"]
            print(f"  Procesando: {home_name} vs {away_name} ({cfg['nombre']})...")

            # Prioridad 1: Football-Data de esta liga -> Prioridad 2: Pool doméstico -> Prioridad 3: ESPN
            hist_h = buscar_equipo(home_name, fd_hist) or buscar_equipo(home_name, global_fd_hist)
            hist_a = buscar_equipo(away_name, fd_hist) or buscar_equipo(away_name, global_fd_hist)

            if hist_h and len(hist_h) >= 4:
                stats_h = calcular_desde_historial(
                    hist_h, True, fecha_iso, cfg["avg_h"], cfg["avg_a"],
                    fd_ratings or global_fd_ratings, avg_liga_fd,
                )
            else:
                stats_h = construir_metricas_espn(
                    home_name, True,
                    espn_tablas or global_espn_tablas,
                    espn_recientes if buscar_equipo(home_name, espn_recientes) else global_espn_hist,
                    espn_formas if buscar_equipo(home_name, espn_formas) else global_espn_formas,
                    fecha_iso, cfg["avg_h"], cfg["avg_a"],
                )

            if hist_a and len(hist_a) >= 4:
                stats_a = calcular_desde_historial(
                    hist_a, False, fecha_iso, cfg["avg_h"], cfg["avg_a"],
                    fd_ratings or global_fd_ratings, avg_liga_fd,
                )
            else:
                stats_a = construir_metricas_espn(
                    away_name, False,
                    espn_tablas or global_espn_tablas,
                    espn_recientes if buscar_equipo(away_name, espn_recientes) else global_espn_hist,
                    espn_formas if buscar_equipo(away_name, espn_formas) else global_espn_formas,
                    fecha_iso, cfg["avg_h"], cfg["avg_a"],
                )

            cuotas, steam_moves = extraer_cuotas_evento(ev, prev_odds_map.get(ev_id, {}))
            ciudad = buscar_equipo(home_name, espn_ciudades) or buscar_equipo(home_name, global_espn_ciudades) or ""
            weather_factor = obtener_factor_clima(ciudad, fecha_iso)

            elo_h = buscar_elo(home_name, elo_map)
            elo_a = buscar_elo(away_name, elo_map)
            if elo_h is None or elo_a is None:
                elo_h, elo_a = stats_h["pseudo_elo"], stats_a["pseudo_elo"]

            partidos_salida.append({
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
                    "leagueAvgHome": cfg["avg_h"],
                    "leagueAvgAway": cfg["avg_a"],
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
                    "dataSource": f"{stats_h['source']} / {stats_a['source']}",
                },
                "odds": cuotas,
            })

    # Orden cronológico (más próximos primero) y recorte a los 30 más cercanos
    partidos_salida.sort(key=lambda x: x["date"])
    partidos_salida = partidos_salida[:MAX_PARTIDOS_DIA]

    salida = {
        "updatedAt": ahora_utc.isoformat(),
        "date": hoy,
        "matches": partidos_salida,
    }

    with open("partidos_hoy.json", "w", encoding="utf-8") as fp:
        json.dump(salida, fp, ensure_ascii=False, indent=2)

    print(f"\nListo. Guardados {len(partidos_salida)} partidos en partidos_hoy.json")


if __name__ == "__main__":
    main()

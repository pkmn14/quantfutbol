"""
Modelo Dixon-Coles para QuantFutbol (solo numpy, sin scipy).

Poisson con ataque/defensa por equipo, ventaja de local, decaimiento temporal y ridge.
Los parametros (XI, RIDGE, RHO) y el factor de nivel de goles vienen del backtest
(carpeta quantfutbol_backtest): ajustados en 2023-26 y probados fuera de muestra en 2026/27.

Datos: CSV de football-data.co.uk dentro de ./datos_historicos (cualquier nombre de archivo;
la liga se lee de la columna Div). Todo falla en silencio: si algo no esta disponible,
predecir() devuelve None y el recolector sigue con su modelo anterior.
"""
import csv
import glob
import math
import os
import re
import unicodedata
import difflib
from datetime import datetime, timezone, date

import numpy as np

CARPETA = os.environ.get("DC_CARPETA", "datos_historicos")
DIV_POR_FD = {"PL": "E0", "PD": "SP1", "SA": "I1", "BL1": "D1"}

XI = 0.0015          # decaimiento por dia
RIDGE = 3.0          # penalizacion sobre ataque/defensa
RHO = -0.10          # correlacion Dixon-Coles en marcadores bajos
MIN_PARTIDOS = 50    # minimo de partidos para ajustar una liga
NIVEL_DIAS = 150     # ventana del factor de nivel de goles
NIVEL_S = 1.0
NIVEL_MIN, NIVEL_MAX = 0.85, 1.15
NIVEL_MIN_PARTIDOS = 30

_STOP = {"fc", "cf", "afc", "sc", "ac", "as", "ca", "ud", "rcd", "cd", "sv", "fsv",
         "vfb", "vfl", "tsg", "ssc", "us", "ss", "club", "de", "1"}

# nombre normalizado del proveedor de cuotas -> nombre exacto en los CSV
ALIAS = {
    # Premier League
    "brighton and hove albion": "Brighton", "coventry city": "Coventry", "hull city": "Hull",
    "ipswich town": "Ipswich", "leeds united": "Leeds", "leicester city": "Leicester",
    "luton town": "Luton", "manchester city": "Man City", "manchester united": "Man United",
    "newcastle united": "Newcastle", "nottingham forest": "Nott'm Forest",
    "tottenham hotspur": "Tottenham", "west ham united": "West Ham",
    "wolverhampton wanderers": "Wolves", "sheffield utd": "Sheffield United",
    "norwich city": "Norwich", "west bromwich albion": "West Brom", "cardiff city": "Cardiff",
    "swansea city": "Swansea", "stoke city": "Stoke", "derby county": "Derby",
    "queens park rangers": "QPR", "preston north end": "Preston", "blackburn rovers": "Blackburn",
    "birmingham city": "Birmingham", "bristol city": "Bristol City", "charlton athletic": "Charlton",
    # LaLiga
    "athletic bilbao": "Ath Bilbao", "athletic club": "Ath Bilbao", "atletico madrid": "Ath Madrid",
    "celta vigo": "Celta", "celta de vigo": "Celta", "deportivo la coruna": "La Coruna",
    "espanyol": "Espanol", "rayo vallecano": "Vallecano", "real betis": "Betis",
    "real racing club de santander": "Santander", "racing de santander": "Santander",
    "real sociedad": "Sociedad", "real oviedo": "Oviedo", "real valladolid": "Valladolid",
    "deportivo alaves": "Alaves", "rcd mallorca": "Mallorca", "ud las palmas": "Las Palmas",
    "sporting gijon": "Sp Gijon", "real zaragoza": "Zaragoza", "real sociedad b": "Sociedad B",
    # Serie A
    "ac milan": "Milan", "as roma": "Roma", "atalanta bc": "Atalanta", "inter milan": "Inter",
    "internazionale": "Inter", "hellas verona": "Verona", "us cremonese": "Cremonese",
    "ssc napoli": "Napoli", "us sassuolo": "Sassuolo", "us lecce": "Lecce", "pisa sc": "Pisa",
    "venezia fc": "Venezia", "spal": "Spal", "us salernitana": "Salernitana",
    # Bundesliga
    "1 fc koln": "FC Koln", "fc koln": "FC Koln", "koln": "FC Koln", "bayer leverkusen": "Leverkusen",
    "bayer 04 leverkusen": "Leverkusen", "borussia dortmund": "Dortmund",
    "borussia monchengladbach": "M'gladbach", "eintracht frankfurt": "Ein Frankfurt",
    "fc schalke 04": "Schalke 04", "fsv mainz 05": "Mainz", "mainz 05": "Mainz",
    "hamburger sv": "Hamburg", "sc freiburg": "Freiburg", "sc paderborn": "Paderborn",
    "sc paderborn 07": "Paderborn", "tsg hoffenheim": "Hoffenheim", "vfb stuttgart": "Stuttgart",
    "fc st pauli": "St Pauli", "vfl wolfsburg": "Wolfsburg", "vfl bochum": "Bochum",
    "1 fc heidenheim": "Heidenheim", "fc heidenheim": "Heidenheim", "sv darmstadt 98": "Darmstadt",
    "fc bayern munchen": "Bayern Munich", "bayern munchen": "Bayern Munich",
    "fc augsburg": "Augsburg", "sv elversberg": "Elversberg", "1 fc union berlin": "Union Berlin",
    "sv werder bremen": "Werder Bremen", "fortuna dusseldorf": "Fortuna Dusseldorf",
}


def _norm(texto):
    t = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode("ascii")
    t = re.sub(r"[^a-z0-9\s]", " ", t.lower())
    toks = [x for x in t.split() if x not in _STOP]
    return " ".join(toks) if toks else t.strip()


def _norm_alias(texto):
    # el alias se compara sin quitar palabras vacias para no confundir equipos
    t = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode("ascii")
    return " ".join(re.sub(r"[^a-z0-9\s]", " ", t.lower()).split())


_ALIAS_N = {_norm_alias(k): v for k, v in ALIAS.items()}


def resolver_equipo(nombre, equipos_csv):
    """Devuelve el nombre exacto del CSV o None si no hay una coincidencia clara."""
    if not nombre or not equipos_csv:
        return None
    if nombre in equipos_csv:
        return nombre
    a = _ALIAS_N.get(_norm_alias(nombre))
    if a and a in equipos_csv:
        return a
    mapa = {}
    for e in equipos_csv:
        mapa.setdefault(_norm(e), e)
    n = _norm(nombre)
    if n in mapa:
        return mapa[n]
    toks = set(n.split())
    cands = [e for k, e in mapa.items() if k and set(k.split()) <= toks]
    if len(cands) == 1:
        return cands[0]
    cands2 = [e for k, e in mapa.items() if toks and toks <= set(k.split())]
    if len(cands2) == 1 and len(n) >= 5:
        return cands2[0]
    mejores = difflib.get_close_matches(n, list(mapa.keys()), n=2, cutoff=0.88)
    if len(mejores) == 1 or (len(mejores) == 2 and
                             difflib.SequenceMatcher(None, n, mejores[0]).ratio() -
                             difflib.SequenceMatcher(None, n, mejores[1]).ratio() > 0.05):
        return mapa[mejores[0]]
    return None


# ------------------------------------------------------------------ datos
def _parse_fecha(txt):
    txt = (txt or "").strip()
    for fmt in ("%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(txt, fmt).date().toordinal()
        except ValueError:
            continue
    return None


_PARTIDOS = None
_CIERRES = {}      # (div, fecha_ord, local, visita) -> cuotas de cierre del CSV
_MARCADORES = {}   # (div, fecha_ord, local, visita) -> (goles_local, goles_visita)
_EQUIPOS = {}      # div -> lista de equipos


def _cuotas_cierre(r):
    """Cuotas de cierre de una fila del CSV: Pinnacle si esta, si no el promedio de casas."""
    def serie(*cols):
        try:
            v = [float(r.get(c) or 0) for c in cols]
        except (TypeError, ValueError):
            return None
        return v if all(x > 1.01 for x in v) else None
    out = {}
    for fuente, cols in (("pinnacle", ("PSCH", "PSCD", "PSCA")), ("pinnacle", ("PPCH", "PPCD", "PPCA")),
                         ("promedio", ("AvgCH", "AvgCD", "AvgCA"))):
        v = serie(*cols)
        if v:
            out.update({"home": v[0], "draw": v[1], "away": v[2], "fuente1x2": fuente})
            break
    for fuente, cols in (("pinnacle", ("PC>2.5", "PC<2.5")), ("promedio", ("AvgC>2.5", "AvgC<2.5"))):
        v = serie(*cols)
        if v:
            out.update({"over25": v[0], "under25": v[1], "fuenteOU": fuente})
            break
    return out


def cargar_partidos(carpeta=None):
    """dict Div -> lista de (ordinal_fecha, local, visita, goles_local, goles_visita), sin duplicados."""
    global _PARTIDOS
    _CIERRES.clear(); _MARCADORES.clear(); _EQUIPOS.clear()
    carpeta = carpeta or CARPETA
    archivos = sorted(glob.glob(os.path.join(carpeta, "*.csv")),
                      key=lambda p: ("_actual" in os.path.basename(p), os.path.basename(p)))
    por_clave = {}
    for ruta in archivos:
        try:
            with open(ruta, encoding="utf-8-sig", newline="") as fp:
                for r in csv.DictReader(fp):
                    div = (r.get("Div") or "").strip()
                    if div not in DIV_POR_FD.values():
                        continue
                    f = _parse_fecha(r.get("Date"))
                    h, a = (r.get("HomeTeam") or "").strip(), (r.get("AwayTeam") or "").strip()
                    try:
                        gh, ga = int(float(r.get("FTHG"))), int(float(r.get("FTAG")))
                    except (TypeError, ValueError):
                        continue
                    if f is None or not h or not a:
                        continue
                    por_clave[(div, f, h, a)] = (div, f, h, a, gh, ga)   # los *_actual.csv pisan a los demas
                    _MARCADORES[(div, f, h, a)] = (gh, ga)
                    cuotas = _cuotas_cierre(r)
                    if cuotas or (div, f, h, a) not in _CIERRES:
                        _CIERRES[(div, f, h, a)] = cuotas
        except Exception as e:
            print(f"  [DC] No se pudo leer {os.path.basename(ruta)}: {e}")
    out = {}
    for div, f, h, a, gh, ga in por_clave.values():
        out.setdefault(div, []).append((f, h, a, gh, ga))
    for div in out:
        out[div].sort()
    _PARTIDOS = out
    return out


# ------------------------------------------------------------------ ajuste
def _ajustar(partidos, t_now):
    """Poisson ponderado con ridge por Newton. Devuelve dict con parametros y factor de nivel."""
    train = [p for p in partidos if p[0] < t_now]
    if len(train) < MIN_PARTIDOS:
        return None
    equipos = sorted({p[1] for p in train} | {p[2] for p in train})
    ix = {e: i for i, e in enumerate(equipos)}
    n, m = len(equipos), len(train)
    hi = np.array([ix[p[1]] for p in train]); ai = np.array([ix[p[2]] for p in train])
    y = np.concatenate([[p[3] for p in train], [p[4] for p in train]]).astype(float)
    dias = np.array([t_now - p[0] for p in train], dtype=float)
    w = np.exp(-XI * dias); W = np.concatenate([w, w])
    X = np.zeros((2 * m, 2 + 2 * n)); r = np.arange(m)
    X[r, 0] = 1; X[r, 1] = 1; X[r, 2 + hi] = 1; X[r, 2 + n + ai] = -1
    X[m + r, 0] = 1; X[m + r, 2 + ai] = 1; X[m + r, 2 + n + hi] = -1
    pen = np.zeros(2 + 2 * n); pen[2:] = RIDGE
    theta = np.zeros(2 + 2 * n); theta[0] = math.log(max(1e-3, y.mean()))
    for _ in range(60):
        lam = np.exp(np.clip(X @ theta, -8, 4))
        g = X.T @ (W * (y - lam)) - 2 * pen * theta
        H = X.T @ (X * (W * lam)[:, None]) + np.diag(2 * pen + 1e-9)
        paso = np.linalg.solve(H, g)
        norma = np.abs(paso).max()
        if norma > 1.0:
            paso *= 1.0 / norma
        theta += paso
        if norma < 1e-9:
            break
    modelo = {"ix": ix, "mu": theta[0], "gam": theta[1], "a": theta[2:2 + n], "d": theta[2 + n:],
              "n_partidos": m, "t_now": t_now, "k": 1.0, "n_recientes": 0}
    # factor de nivel de goles: goles reales / esperados de los ultimos NIVEL_DIAS dias (en muestra)
    rec = [p for p in train if p[0] >= t_now - NIVEL_DIAS]
    if len(rec) >= NIVEL_MIN_PARTIDOS and NIVEL_S > 0:
        esp = sum(sum(_lams(modelo, p[1], p[2])) for p in rec)
        real = sum(p[3] + p[4] for p in rec)
        if esp > 0:
            modelo["k"] = float(min(NIVEL_MAX, max(NIVEL_MIN, 1 + NIVEL_S * (real / esp - 1))))
            modelo["n_recientes"] = len(rec)
    return modelo


def _lams(modelo, h, a):
    ih, ia = modelo["ix"].get(h), modelo["ix"].get(a)
    ah = modelo["a"][ih] if ih is not None else 0.0
    dh = modelo["d"][ih] if ih is not None else 0.0
    aa = modelo["a"][ia] if ia is not None else 0.0
    da = modelo["d"][ia] if ia is not None else 0.0
    return (math.exp(modelo["mu"] + modelo["gam"] + ah - da), math.exp(modelo["mu"] + aa - dh))


def _matriz(lh, la, rho=RHO, n=10):
    k = np.arange(n)
    lg = np.array([math.lgamma(i + 1) for i in k])
    ph = np.exp(-lh + k * math.log(lh) - lg)
    pa = np.exp(-la + k * math.log(la) - lg)
    M = np.outer(ph, pa)
    M[0, 0] *= max(0.01, 1 - lh * la * rho); M[0, 1] *= max(0.01, 1 + lh * rho)
    M[1, 0] *= max(0.01, 1 + la * rho); M[1, 1] *= max(0.01, 1 - rho)
    return M / M.sum()


def probabilidades(lh, la, rho=RHO):
    M = _matriz(lh, la, rho)
    tot = np.add.outer(np.arange(10), np.arange(10))
    return {
        "pHome": float(np.tril(M, -1).sum()), "pDraw": float(np.trace(M)), "pAway": float(np.triu(M, 1).sum()),
        "pOver25": float(M[tot >= 3].sum()), "pBtts": float(M[1:, 1:].sum()),
    }


_FITS = {}


def cierre_real(fd_code, local, visita, fecha, marcador=None):
    """Cuotas de cierre reales (football-data.co.uk) de un partido ya jugado, o None.
    Compara el marcador si se entrega, para no tomar una fila equivocada."""
    try:
        div = DIV_POR_FD.get(fd_code)
        if not div:
            return None
        if _PARTIDOS is None:
            cargar_partidos()
        partidos = (_PARTIDOS or {}).get(div)
        if not partidos:
            return None
        if div not in _EQUIPOS:
            _EQUIPOS[div] = sorted({p[1] for p in partidos} | {p[2] for p in partidos})
        h, a = resolver_equipo(local, _EQUIPOS[div]), resolver_equipo(visita, _EQUIPOS[div])
        if not h or not a:
            return None
        if isinstance(fecha, str):
            fecha = datetime.fromisoformat(fecha.replace("Z", "+00:00"))
        base = (fecha.date() if isinstance(fecha, datetime) else fecha).toordinal()
        for delta in (0, -1, 1):          # la fecha del CSV puede diferir un dia de la UTC
            clave = (div, base + delta, h, a)
            if clave not in _MARCADORES:
                continue
            if marcador is not None and tuple(marcador) != _MARCADORES[clave]:
                continue
            cuotas = _CIERRES.get(clave) or {}
            if not cuotas:
                return None
            return dict(cuotas, fecha=date.fromordinal(base + delta).isoformat())
        return None
    except Exception as e:
        print(f"  [DC] Aviso al buscar cierre de {local} vs {visita}: {e}")
        return None


def _modelo_liga(div, hoy_ord):
    clave = (div, hoy_ord)
    if clave not in _FITS:
        global _PARTIDOS
        if _PARTIDOS is None:
            cargar_partidos()
        try:
            _FITS[clave] = _ajustar((_PARTIDOS or {}).get(div, []), hoy_ord)
        except Exception as e:
            print(f"  [DC] Fallo el ajuste de {div}: {e}")
            _FITS[clave] = None
    return _FITS[clave]


def predecir(fd_code, local, visita, hoy=None):
    """Prediccion Dixon-Coles para un partido, o None si no hay datos suficientes.
    El resultado incluye si ambos equipos fueron reconocidos (equiposOK)."""
    try:
        div = DIV_POR_FD.get(fd_code)
        if not div:
            return None
        hoy_ord = (hoy or datetime.now(timezone.utc).date()).toordinal()
        modelo = _modelo_liga(div, hoy_ord)
        if modelo is None:
            return None
        equipos = list(modelo["ix"].keys())
        h, a = resolver_equipo(local, equipos), resolver_equipo(visita, equipos)
        lh, la = _lams(modelo, h, a)
        k = modelo["k"]
        lh, la = min(4.5, max(0.2, lh * k)), min(4.5, max(0.2, la * k))
        out = {k_: round(v, 4) for k_, v in probabilidades(lh, la).items()}
        out.update({"lamH": round(lh, 3), "lamA": round(la, 3), "k": round(k, 3),
                    "nPartidos": modelo["n_partidos"], "equiposOK": bool(h and a)})
        return out
    except Exception as e:
        print(f"  [DC] Aviso al predecir {local} vs {visita}: {e}")
        return None

"""
Diagnostico de API-Football (plan gratuito): que datos de la temporada actual se pueden leer.
Usa unas 10 peticiones (el plan gratuito tiene 100 por dia). No guarda nada ni imprime la clave.
Uso: APIFOOTBALL_KEY=... python probar_apifootball.py
"""
import os
import json
import requests
from datetime import datetime, timezone

CLAVE = os.environ.get("APIFOOTBALL_KEY", "").strip()
BASE_DIRECTA = "https://v3.football.api-sports.io"
BASE_RAPID = "https://api-football-v1.p.rapidapi.com/v3"
LIGAS = {"Premier League": 39, "LaLiga": 140, "Serie A": 135, "Bundesliga": 78}
TEMPORADA_ACTUAL = (lambda h: h.year if h.month >= 7 else h.year - 1)(datetime.now(timezone.utc))

_modo = {"nombre": None}
_peticiones = {"n": 0, "restantes": "?", "limite": "?"}


def _cabeceras(modo):
    if modo == "rapidapi":
        return {"x-rapidapi-key": CLAVE, "x-rapidapi-host": "api-football-v1.p.rapidapi.com"}
    return {"x-apisports-key": CLAVE}


def llamar(ruta, params=None):
    """Devuelve (status_http, json). Prueba primero el acceso directo y, si la clave no es valida ahi, RapidAPI."""
    modos = [_modo["nombre"]] if _modo["nombre"] else ["directo", "rapidapi"]
    ultimo = (0, {})
    for modo in modos:
        base = BASE_RAPID if modo == "rapidapi" else BASE_DIRECTA
        try:
            r = requests.get(base + ruta, headers=_cabeceras(modo), params=params or {}, timeout=20)
        except Exception as e:
            print(f"   (error de red: {e})")
            continue
        _peticiones["n"] += 1
        _peticiones["restantes"] = r.headers.get("x-ratelimit-requests-remaining", _peticiones["restantes"])
        _peticiones["limite"] = r.headers.get("x-ratelimit-requests-limit", _peticiones["limite"])
        try:
            data = r.json()
        except Exception:
            data = {}
        ultimo = (r.status_code, data)
        errores = data.get("errors") if isinstance(data, dict) else None
        clave_mala = r.status_code in (401, 403) or (isinstance(errores, dict) and ("token" in errores or "Token" in errores))
        if not clave_mala:
            _modo["nombre"] = modo
            return ultimo
    return ultimo


def errores_de(data):
    e = data.get("errors") if isinstance(data, dict) else None
    return e if e else None


def main():
    print(f"== Diagnostico API-Football | temporada actual = {TEMPORADA_ACTUAL} ==")
    if not CLAVE:
        print("No hay APIFOOTBALL_KEY en el entorno (revisa el secret del repositorio).")
        return

    print("\n[1] Estado de la cuenta")
    st, d = llamar("/status")
    if st != 200 or errores_de(d):
        print(f"   FALLO: HTTP {st} | errores: {json.dumps(errores_de(d), ensure_ascii=False)}")
        print("   -> La clave no es valida o el secret APIFOOTBALL_KEY esta mal copiado.")
        return
    resp = d.get("response") or {}
    if isinstance(resp, list):
        resp = resp[0] if resp else {}
    plan = (resp.get("subscription") or {}).get("plan")
    req = resp.get("requests") or {}
    print(f"   acceso: {_modo['nombre']} | plan: {plan} | peticiones hoy: {req.get('current')}/{req.get('limit_day')}")

    print("\n[2] Acceso por temporada (Premier League)")
    acceso = {}
    for temp in (TEMPORADA_ACTUAL, TEMPORADA_ACTUAL - 1, 2023):
        st, d = llamar("/fixtures", {"league": 39, "season": temp, "last": 2})
        err = errores_de(d)
        n = d.get("results") if isinstance(d, dict) else None
        acceso[temp] = bool(n) and not err
        print(f"   season={temp}: HTTP {st} | partidos devueltos: {n} | errores: {json.dumps(err, ensure_ascii=False) if err else 'ninguno'}")

    print(f"\n[3] Proximos partidos por liga (season={TEMPORADA_ACTUAL})")
    fixtures = {}
    for nombre, lid in LIGAS.items():
        st, d = llamar("/fixtures", {"league": lid, "season": TEMPORADA_ACTUAL, "next": 2})
        err = errores_de(d)
        lista = d.get("response") or [] if isinstance(d, dict) else []
        fixtures[nombre] = lista
        if lista:
            f = lista[0]
            print(f"   {nombre}: {f['teams']['home']['name']} vs {f['teams']['away']['name']} | {f['fixture']['date']} | id={f['fixture']['id']}")
        else:
            print(f"   {nombre}: sin partidos | errores: {json.dumps(err, ensure_ascii=False) if err else 'ninguno'}")

    muestra = next((v[0] for v in fixtures.values() if v), None)
    if not muestra:
        print("\nNo hay partidos de la temporada actual con este plan; no se pueden probar bajas ni alineaciones.")
        print_resumen(plan, acceso, None, None)
        return
    fid = muestra["fixture"]["id"]
    fecha = muestra["fixture"]["date"][:10]
    print(f"\n[4] Bajas del partido {muestra['teams']['home']['name']} vs {muestra['teams']['away']['name']} (id={fid})")
    st, d = llamar("/injuries", {"fixture": fid})
    bajas = d.get("response") or [] if isinstance(d, dict) else []
    print(f"   HTTP {st} | jugadores con baja o duda: {len(bajas)} | errores: {json.dumps(errores_de(d), ensure_ascii=False) if errores_de(d) else 'ninguno'}")
    for b in bajas[:6]:
        print(f"   - {b['team']['name']}: {b['player']['name']} ({b['player'].get('type')}: {b['player'].get('reason')})")

    print(f"\n[5] Bajas de todas las ligas en la fecha {fecha} (una sola peticion)")
    st, d = llamar("/injuries", {"date": fecha})
    todas = d.get("response") or [] if isinstance(d, dict) else []
    print(f"   HTTP {st} | registros: {len(todas)} | errores: {json.dumps(errores_de(d), ensure_ascii=False) if errores_de(d) else 'ninguno'}")

    print(f"\n[6] Alineaciones del partido {fid}")
    st, d = llamar("/fixtures/lineups", {"fixture": fid})
    lin = d.get("response") or [] if isinstance(d, dict) else []
    print(f"   HTTP {st} | alineaciones publicadas: {len(lin)} (suelen aparecer ~1 hora antes del partido)")

    print_resumen(plan, acceso, len(bajas) + len(todas), len(lin))


def print_resumen(plan, acceso, n_bajas, n_lin):
    print("\n== RESUMEN ==")
    print(f"plan: {plan} | temporada actual ({TEMPORADA_ACTUAL}): {'SI' if acceso.get(TEMPORADA_ACTUAL) else 'NO'} | "
          f"anterior ({TEMPORADA_ACTUAL - 1}): {'SI' if acceso.get(TEMPORADA_ACTUAL - 1) else 'NO'} | 2023: {'SI' if acceso.get(2023) else 'NO'}")
    print(f"bajas leidas: {n_bajas if n_bajas is not None else 'no probado'} | alineaciones: {n_lin if n_lin is not None else 'no probado'}")
    print(f"peticiones usadas en esta prueba: {_peticiones['n']} | restantes hoy: {_peticiones['restantes']}/{_peticiones['limite']}")


if __name__ == "__main__":
    main()

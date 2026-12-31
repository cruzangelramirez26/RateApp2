"""
Que playlist le toca a cada cosa, POR ANIO.

Hasta el 2026-12-31 los ids eran un diccionario fijo en config.py, sin anio: el
1 de enero de 2027 "perla" habria seguido apuntando a "2026 PT.-1" y calificar
habria escrito en playlists ya cerradas, que son intocables.

- 2026 esta fijo en config.PLAYLISTS_POR_ANIO.
- De 2027 en adelante la app crea las cuatro (tres cuatrimestres + Galeria) y
  guarda sus ids en la tabla `config`, clave `playlists:<anio>`.

REGLA: si a un anio le falta una playlist, su id es None y no se escribe en
ningun lado. NUNCA se cae a la del anio anterior.
"""
import json
import threading

import config
import database
import spotify
import utils

SLOTS_ANUALES = ("perla", "miel", "latte", "anual")

_lock = threading.Lock()
_memo: dict[int, dict] = {}   # solo anios completos


def _clave(anio: int) -> str:
    return f"playlists:{anio}"


def nombre_playlist(slot: str, anio: int) -> str:
    """El nombre en Spotify: '2027 PT.-1', "Galería '27"."""
    if slot == "anual":
        return f"Galería '{anio % 100:02d}"
    return utils.nombre_cuatri(slot, anio)


def _leer(anio: int) -> dict:
    """Los ids guardados de un anio. Lanza si MySQL falla: quien crea no puede
    confundir "no se pudo leer" con "no existen", o las duplicaria."""
    if anio in config.PLAYLISTS_POR_ANIO:
        return config.PLAYLISTS_POR_ANIO[anio]
    if anio in _memo:
        return _memo[anio]
    raw = database.get_config(_clave(anio))
    ids = json.loads(raw) if raw else {}
    if all(ids.get(s) for s in SLOTS_ANUALES):
        _memo[anio] = ids
    return ids


def actuales(anio: int | None = None) -> dict:
    """Las playlists del anio (el actual por default) mas las fijas. Solo lee."""
    if anio is None:
        anio = utils.now_utc().year
    try:
        ids = _leer(anio)
    except Exception as e:
        print(f"[distribucion] no se pudieron leer las playlists de {anio}: {e}")
        ids = {}
    return {**{s: ids.get(s) for s in SLOTS_ANUALES}, **config.PLAYLISTS_FIJAS}


def asegurar(sp, anio: int) -> list[str]:
    """Crea las playlists que le falten a un anio. Devuelve los nombres creados.

    Antes de crear busca una TUYA con el mismo nombre y la adopta: asi no se
    duplica si se creo a mano o si un intento anterior no alcanzo a guardar.
    """
    with _lock:
        ids = dict(_leer(anio))
        faltan = [s for s in SLOTS_ANUALES if not ids.get(s)]
        if not faltan:
            return []
        yo = sp.current_user()["id"]
        mias = [p for p in spotify.get_user_playlists(sp)
                if p and (p.get("owner") or {}).get("id") == yo]
        # Sin acentos ni signos: Angel creo "Galeria '27" y la app busca "Galería '27".
        por_nombre = {utils.norm_text(p["name"]): p["id"] for p in mias}
        # Publica o privada: igual que la del anio anterior.
        publica = {p["id"]: bool(p.get("public")) for p in mias}
        previas = actuales(anio - 1)

        creadas = []
        for slot in faltan:
            nombre = nombre_playlist(slot, anio)
            pid = por_nombre.get(utils.norm_text(nombre))
            if not pid:
                pid = sp.user_playlist_create(
                    yo, nombre, public=publica.get(previas.get(slot), False))["id"]
                creadas.append(nombre)
            ids[slot] = pid
            # Se guarda una por una: si la siguiente falla, esta no se pierde.
            database.set_config(_clave(anio), json.dumps(ids))
        return creadas


def para_escribir(sp) -> dict:
    """Como actuales(), pero si al anio le faltan playlists las crea primero.
    Respaldo del cron de diciembre. Si no se puede, los ids van en None y la
    nota se guarda igual en la base."""
    anio = utils.now_utc().year
    try:
        asegurar(sp, anio)
    except Exception as e:
        print(f"[distribucion] no se pudieron crear las playlists de {anio}: {e}")
    return actuales(anio)

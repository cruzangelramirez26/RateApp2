"""Playlist management routes."""
from fastapi import APIRouter, HTTPException
from datetime import timedelta
from typing import Optional
import pandas as pd

import spotify
import config
import database
import distribucion
import utils

router = APIRouter(prefix="/playlists", tags=["playlists"])


@router.get("/mine")
def get_my_playlists():
    """Return all user playlists from Spotify."""
    sp = spotify.get_client()
    pls = spotify.get_user_playlists(sp)
    return [
        {
            "id": p["id"],
            "name": p["name"],
            "image": (p.get("images") or [{}])[0].get("url"),
            "track_count": (p.get("tracks") or {}).get("total", 0),
        }
        for p in pls
    ]


@router.get("/distribution")
def get_distribution_playlists():
    """IDs de las playlists fijas + como se llaman los cuatrimestres.

    Los nombres viajan aqui, y no en un endpoint aparte, porque el frontend ya
    primea esta llamada al arrancar (App.jsx) y la cachea: asi el mapa de
    nombres llega sin una peticion nueva y sin asincronia extra en las
    pantallas que solo quieren pintar una etiqueta.
    """
    ahora = utils.now_utc()
    # {"2026": {"perla": {nombre, color, img}, ...}, ...}
    cuatris = {
        str(anio): {c: utils.cuatri_info(c, anio) for c in slots}
        for anio, slots in config.CUATRI_NOMBRES.items()
    }
    cuatris.setdefault(str(ahora.year),
                       {c: utils.cuatri_info(c, ahora.year) for c in utils.SLOTS})
    pls = distribucion.actuales(ahora.year)

    # LA PORTADA SALE DE SPOTIFY, que es la unica fuente que no se puede
    # desincronizar: Angel la cambia alla y la app la refleja sin que nadie
    # copie un archivo al repo. Los archivos de frontend/public/portadas/ pasan
    # a ser solo respaldo.
    #
    # SOLO PARA EL ANIO ACTUAL: es el unico que las pantallas pintan con
    # portada. Los historicos se quedan con su archivo local (2025 =
    # Savia/Lirio/Marea), que es correcto porque ese arte ya no cambia.
    #
    # ADITIVO Y NO-FATAL A PROPOSITO: hasta hoy este endpoint no tocaba Spotify,
    # o sea respondia incluso sin token, y es el que lleva el mapa de NOMBRES
    # que App.jsx primea al arrancar. Si Spotify se cae o el token murio, tiene
    # que seguir trayendo los nombres — con la portada de respaldo, no con un
    # 502. Por eso el try envuelve TAMBIEN al get_client().
    slots_actuales = cuatris.get(str(ahora.year))
    if slots_actuales:
        try:
            ids = {c: pls[c] for c in slots_actuales}
            sp = spotify.get_client()
            for c, cover in spotify.get_playlist_covers(sp, ids).items():
                if c in slots_actuales:
                    slots_actuales[c]["img"] = cover["img"]
                    slots_actuales[c]["img_grande"] = cover["img_grande"]
            # En enero la tarjeta de Migracion pinta tambien el PT.-3 del anio pasado.
            prev, prev_anio = utils.cuatri_previo(utils.get_cuatrimestre(ahora), ahora.year)
            if prev_anio != ahora.year:
                slots = cuatris.setdefault(str(prev_anio), {
                    c: utils.cuatri_info(c, prev_anio) for c in utils.SLOTS})
                covers = spotify.get_playlist_covers(
                    sp, {prev: distribucion.actuales(prev_anio)[prev]})
                slots[prev].update(covers.get(prev, {}))
        except Exception:
            pass

    return {
        "calificar": config.CALIFICAR_PLAYLIST_ID,
        **pls,
        "cuatrimestres": cuatris,
        "actual": {"year": ahora.year, "cuatri": utils.get_cuatrimestre(ahora)},
    }


@router.post("/preparar")
def preparar_anio(anio: Optional[int] = None):
    """Crea las playlists que falten: PT.-1/2/3 y Galería.

    Sin `anio`: el de dentro de 31 dias, o sea en diciembre prepara el que
    viene. Lo llama a diario el cron de la VM; si ya existen no hace nada.
    """
    ahora = utils.now_utc()
    if anio is None:
        anio = (ahora + timedelta(days=31)).year
    if anio not in (ahora.year, ahora.year + 1):
        raise HTTPException(400, "Solo se puede preparar este año o el que sigue")
    creadas = distribucion.asegurar(spotify.get_client(), anio)
    pls = distribucion.actuales(anio)
    return {"ok": True, "anio": anio, "creadas": creadas,
            "playlists": {distribucion.nombre_playlist(s, anio): pls[s]
                          for s in distribucion.SLOTS_ANUALES}}


@router.post("/order/{playlist_id}")
def order_playlist(playlist_id: str, min_rating_order: Optional[int] = None):
    """Trigger a reorder on any playlist."""
    from routes.tracks import _order_playlist
    sp = spotify.get_client()
    _order_playlist(sp, playlist_id, min_rating_order=min_rating_order)
    return {"ok": True}


_MONTH_RANGES = {"perla": (1, 4), "miel": (5, 8), "latte": (9, 12)}


@router.post("/rebuild/anual")
def rebuild_anual():
    """
    Rebuild Galería Anual from DB: all TOP_SET (B+/A/A+) songs regardless of cuatrimestre.
    Sorted by rating desc, added_at desc.
    """
    sp = spotify.get_client()
    anual_id = distribucion.para_escribir(sp)["anual"]
    if not anual_id:
        raise HTTPException(400, "No hay playlist configurada para Galería Anual")

    df = database.load_all()
    if df.empty:
        return {"ok": True, "count": 0, "message": "No hay canciones en la base de datos."}

    df["rating_str"] = df["rating"].astype(str).str.upper().str.strip()
    df["rating_order"] = df["rating_str"].map(config.RATING_ORDER)
    df["added_at_dt"] = pd.to_datetime(df["added_at"], errors="coerce")

    import utils as _utils
    current_year = _utils.now_utc().year

    # Una historica que este anio SUBIO a TOP_SET ya esta en la Galeria (la mete
    # rate_track) y se conserva. Una solo MIGRADA del PT.-3 pasado lleva el mismo
    # override pero no esta: esa es de la Galeria de su anio, no de esta.
    en_galeria = set(spotify.get_playlist_track_ids(sp, anual_id))

    top_set_min = config.RATING_ORDER["B+"]
    df_top = df[
        df["rating_order"].notna() &
        (df["rating_order"] >= top_set_min) &
        ((df["added_at_dt"].dt.year == current_year)
         | ((df["cuatrimestre_override_anio"] == current_year)
            & df["track_id"].isin(en_galeria)))
    ].copy()
    # Mismo criterio que _order_playlist, no una copia: si aqui se ordenara por
    # rating puro, apretar "Reconstruir Galeria" desharia el bloque de novedades.
    from routes.tracks import aplicar_novedad
    sort_by, sort_asc = aplicar_novedad(df_top, anual_id)
    df_top = df_top.sort_values(
        sort_by,
        ascending=sort_asc,
        na_position="last",
    )

    track_ids = df_top["track_id"].dropna().drop_duplicates().tolist()
    spotify.replace_playlist(sp, anual_id, track_ids)

    return {
        "ok": True,
        "count": len(track_ids),
        "message": f"Galería Anual reconstruida con {len(track_ids)} canciones TOP SET ({current_year}).",
    }


@router.post("/rebuild/{cuatri}")
def rebuild_playlist(cuatri: str):
    """
    Rebuild a cuatrimestre playlist of THIS year from DB records (filtered by
    year, override included, to avoid pulling songs from past years).
    """
    if cuatri not in _MONTH_RANGES:
        raise HTTPException(400, "cuatri debe ser perla, miel o latte")

    now = utils.now_utc()
    start_m, end_m = _MONTH_RANGES[cuatri]
    target_year = now.year
    # Antes esto caia al anio pasado, y habria llenado la playlist de este anio
    # con las canciones del anterior.
    if now.month < start_m:
        raise HTTPException(400, f"{utils.nombre_cuatri(cuatri)} todavía no empieza")

    sp = spotify.get_client()
    playlist_id = distribucion.para_escribir(sp)[cuatri]
    if not playlist_id:
        raise HTTPException(400, f"No hay playlist configurada para '{cuatri}'")

    df = database.load_all()
    if df.empty:
        return {"ok": True, "count": 0, "message": "No hay canciones en la base de datos."}

    df["added_at_dt"] = pd.to_datetime(df["added_at"], errors="coerce")
    df["rating_str"] = df["rating"].astype(str).str.upper().str.strip()
    df["year"] = df["added_at_dt"].dt.year.fillna(0).astype(int)
    df["month"] = df["added_at_dt"].dt.month.fillna(0).astype(int)
    df["rating_order"] = df["rating_str"].map(config.RATING_ORDER)

    mask_natural = (
        (df["year"] == target_year) &
        (df["month"] >= start_m) &
        (df["month"] <= end_m)
    )

    mask_migrated_in = (
        (df["cuatrimestre_override"] == cuatri) &
        (df["cuatrimestre_override_anio"] == target_year)
    )
    if cuatri == "perla":
        mask = mask_natural | mask_migrated_in
    else:
        mask = (mask_natural & df["cuatrimestre_override"].isna()) | mask_migrated_in

    # Only include tracks with a valid non-D rating
    valid_rating = df["rating_order"].notna() & (df["rating_order"] > 0)
    df_cuatri = df[mask & valid_rating].copy()
    df_cuatri = df_cuatri.sort_values(
        ["rating_order", "added_at_dt"],
        ascending=[False, False],
        na_position="last",
    )

    track_ids = df_cuatri["track_id"].dropna().drop_duplicates().tolist()

    spotify.replace_playlist(sp, playlist_id, track_ids)

    label = utils.nombre_cuatri(cuatri, target_year)
    return {
        "ok": True,
        "count": len(track_ids),
        "message": f"{label} reconstruida con {len(track_ids)} canciones (año {target_year}).",
    }

"""
Database layer — MySQL connection pool + all track queries.
Uses a connection pool so we don't open/close connections on every request.
"""
import time
import mysql.connector
from mysql.connector import pooling, Error
from mysql.connector.errors import PoolError
import pandas as pd
from contextlib import contextmanager
from typing import Optional
import config

# EL POOL DE 5 ERA UN 500 EN PRODUCCION, no una precaucion. App.jsx dispara 9
# peticiones en paralelo al arrancar (likedAll, recent, recentlyPlayed,
# distribution + las 5 playlists que esta encadena) y cada endpoint sincrono de
# FastAPI corre en su propio hilo, o sea toma una conexion. Los logs de Cloud
# Run del 5, 6, 8 y 9 de septiembre traen rafagas de
# "PoolError: Failed getting connection; pool exhausted" en el MISMO segundo,
# dentro de load_all().
POOL_SIZE = 16

# SUBIR EL NUMERO NO ALCANZA, y por eso hay reintento: 32 es el tope duro de
# mysql.connector (CNX_POOL_MAXSIZE) y el threadpool de FastAPI son 40 hilos,
# o sea puede pedir mas conexiones de las que el pool puede tener JAMAS.
# get_connection() no espera: falla en el acto cuando el pool esta vacio. Pero
# una rafaga se drena en milisegundos, porque cada conexion vuelve al pool al
# terminar su query. Esperar 3 x 150 ms es mejor que devolver un 500.
POOL_RETRIES = 4
POOL_RETRY_WAIT = 0.15

_pool: Optional[pooling.MySQLConnectionPool] = None


def _get_pool() -> pooling.MySQLConnectionPool:
    global _pool
    if _pool is None:
        _pool = pooling.MySQLConnectionPool(
            pool_name="rateapp",
            pool_size=POOL_SIZE,
            pool_reset_session=True,
            host=config.MYSQL_HOST,
            user=config.MYSQL_USER,
            password=config.MYSQL_PASSWORD,
            database=config.MYSQL_DATABASE,
            use_pure=True,
            autocommit=False,
        )
    return _pool


def _acquire():
    """Toma una conexion del pool, esperando un poco si esta agotado."""
    pool = _get_pool()
    for intento in range(POOL_RETRIES):
        try:
            return pool.get_connection()
        except PoolError:
            if intento == POOL_RETRIES - 1:
                raise
            time.sleep(POOL_RETRY_WAIT)


@contextmanager
def get_conn():
    """Context manager that yields a pooled connection and auto-closes."""
    conn = _acquire()
    try:
        yield conn
    finally:
        try:
            conn.close()
        except Exception:
            pass


def ensure_table():
    """Create the tracks table if it doesn't exist, and apply schema migrations."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS tracks (
                track_id   VARCHAR(64)  PRIMARY KEY,
                name       VARCHAR(512) NOT NULL DEFAULT '',
                artist     VARCHAR(512) NOT NULL DEFAULT '',
                album      VARCHAR(512) NOT NULL DEFAULT '',
                added_at   DATETIME     NULL,
                rating     VARCHAR(8)   NOT NULL DEFAULT '',
                manual_order INT        NOT NULL DEFAULT 0
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
        """)
        # Migration: add cuatrimestre_override column if absent
        cur.execute("""
            SELECT COUNT(*) FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = 'tracks'
              AND COLUMN_NAME = 'cuatrimestre_override'
        """)
        if cur.fetchone()[0] == 0:
            cur.execute(
                "ALTER TABLE tracks "
                "ADD COLUMN cuatrimestre_override VARCHAR(10) NULL DEFAULT NULL"
            )
        # El ANIO del override. Sin el, un 'perla' de 2026 contaba como perla
        # de 2027. Todos los anteriores a esta columna son de 2026 (el override
        # existe desde mayo de 2026), y set_cuatrimestre_override siempre
        # escribe los dos, asi que el UPDATE es idempotente.
        cur.execute("""
            SELECT COUNT(*) FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = 'tracks'
              AND COLUMN_NAME = 'cuatrimestre_override_anio'
        """)
        if cur.fetchone()[0] == 0:
            cur.execute(
                "ALTER TABLE tracks "
                "ADD COLUMN cuatrimestre_override_anio SMALLINT NULL DEFAULT NULL"
            )
        cur.execute(
            "UPDATE tracks SET cuatrimestre_override_anio = 2026 "
            "WHERE cuatrimestre_override IS NOT NULL "
            "AND cuatrimestre_override_anio IS NULL"
        )
        conn.commit()
        cur.close()


def ensure_config_table():
    """Create the config table if it doesn't exist."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS config (
                `key`   VARCHAR(64) PRIMARY KEY,
                `value` TEXT        NULL
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
        """)
        conn.commit()
        cur.close()


def get_config(key: str) -> Optional[str]:
    """Return a config value by key, or None if not set."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT `value` FROM config WHERE `key` = %s", (key,))
        row = cur.fetchone()
        cur.close()
        return row[0] if row else None


def set_config(key: str, value: str):
    """Insert or update a config value."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO config (`key`, `value`) VALUES (%s, %s) "
            "ON DUPLICATE KEY UPDATE `value` = VALUES(`value`)",
            (key, value),
        )
        conn.commit()
        cur.close()


def delete_config(key: str):
    """Remove a config row. No-op if the key doesn't exist."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM config WHERE `key` = %s", (key,))
        conn.commit()
        cur.close()


def load_all() -> pd.DataFrame:
    """Return all tracks as a DataFrame."""
    with get_conn() as conn:
        try:
            return pd.read_sql("SELECT * FROM tracks", conn)
        except Error:
            return pd.DataFrame(
                columns=["track_id", "name", "artist", "album", "added_at", "rating", "manual_order"]
            )


def get_track(track_id: str) -> Optional[dict]:
    """Return a single track as dict, or None."""
    with get_conn() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT * FROM tracks WHERE track_id = %s", (track_id,))
        row = cur.fetchone()
        cur.close()
        return row


def upsert_track(track_id: str, name: str, artist: str, album: str, added_at, rating: str):
    """Insert or update a single track.

    UN CAMPO VACIO NUNCA PISA UNO LLENO. Hasta el 2026-09-23 el UPDATE hacia
    `name=VALUES(name)` a secas, asi que re-calificar mandando solo track_id y
    rating —como hacian /player y los atajos globales del escritorio— le
    BORRABA el nombre, el artista y el album a una cancion que ya existia. No
    llego a pasar (medido en los logs de Cloud Run: ninguna calificacion salio
    de /player), pero la puerta estaba abierta para cualquier cliente futuro.
    """
    # Normalize added_at
    if isinstance(added_at, pd.Timestamp):
        added_at = added_at.to_pydatetime()
    elif hasattr(added_at, "strftime"):
        added_at = added_at.strftime("%Y-%m-%d %H:%M:%S")

    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            """INSERT INTO tracks (track_id, name, artist, album, added_at, rating, manual_order)
               VALUES (%s, %s, %s, %s, %s, %s, 0)
               ON DUPLICATE KEY UPDATE
                 name=IF(VALUES(name)='', name, VALUES(name)),
                 artist=IF(VALUES(artist)='', artist, VALUES(artist)),
                 album=IF(VALUES(album)='', album, VALUES(album)),
                 rating=VALUES(rating)""",
            (track_id, name, artist, album, added_at, rating),
        )
        conn.commit()
        cur.close()


def bulk_upsert(rows: list[tuple]):
    """
    Bulk insert/update.
    rows: list of (track_id, name, artist, album, added_at, rating, manual_order)
    """
    if not rows:
        return
    with get_conn() as conn:
        cur = conn.cursor()
        cur.executemany(
            """INSERT INTO tracks (track_id, name, artist, album, added_at, rating, manual_order)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON DUPLICATE KEY UPDATE
                 name=VALUES(name), artist=VALUES(artist), album=VALUES(album),
                 added_at=VALUES(added_at), rating=VALUES(rating), manual_order=VALUES(manual_order)""",
            rows,
        )
        conn.commit()
        cur.close()


def bulk_set_rating(track_ids: list[str], rating: str):
    """Set the same rating for multiple tracks."""
    if not track_ids:
        return
    with get_conn() as conn:
        cur = conn.cursor()
        ph = ",".join(["%s"] * len(track_ids))
        cur.execute(
            f"UPDATE tracks SET rating=%s WHERE track_id IN ({ph})",
            [rating] + track_ids,
        )
        conn.commit()
        cur.close()


def search_tracks(query: str, limit: int = 50) -> list[dict]:
    """Search tracks by name or artist (LIKE)."""
    with get_conn() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            """SELECT * FROM tracks
               WHERE name LIKE %s OR artist LIKE %s
               ORDER BY added_at DESC
               LIMIT %s""",
            (f"%{query}%", f"%{query}%", limit),
        )
        rows = cur.fetchall()
        cur.close()
        return rows


def get_recent(limit: int = 50) -> list[dict]:
    """Return the most recently added/updated tracks."""
    with get_conn() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT * FROM tracks ORDER BY added_at DESC LIMIT %s",
            (limit,),
        )
        rows = cur.fetchall()
        cur.close()
        return rows


def get_stats() -> dict:
    """Return rating distribution counts."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT rating, COUNT(*) FROM tracks GROUP BY rating")
        rows = cur.fetchall()
        cur.close()
        return {r: c for r, c in rows}


def get_stats_extended() -> dict:
    """Return extended stats: top artists and cuatrimestre breakdown."""
    with get_conn() as conn:
        cur = conn.cursor()

        cur.execute("""
            SELECT artist, COUNT(*) AS cnt
            FROM tracks
            WHERE rating NOT IN ('D', '') AND rating IS NOT NULL
            GROUP BY artist
            ORDER BY cnt DESC
            LIMIT 5
        """)
        top_artists = [{"artist": a, "count": c} for a, c in cur.fetchall()]

        cur.execute("""
            SELECT artist, COUNT(*) AS cnt
            FROM tracks
            WHERE rating NOT IN ('D', '') AND rating IS NOT NULL
              AND YEAR(added_at) = YEAR(NOW())
            GROUP BY artist
            ORDER BY cnt DESC
            LIMIT 5
        """)
        top_artists_year = [{"artist": a, "count": c} for a, c in cur.fetchall()]

        # Artistas POR CUATRIMESTRE del anio actual, para el Resumen de
        # escritorio: picar una tarjeta muestra los numeros de ese cuatri.
        # Mismo criterio que by_cuatri (mes de added_at, sin D), asi que cuadra
        # con el "N calificadas" de la tarjeta. Una query; el top 5 se corta aqui.
        cur.execute("""
            SELECT
                CASE
                    WHEN MONTH(added_at) BETWEEN 1 AND 4 THEN 'perla'
                    WHEN MONTH(added_at) BETWEEN 5 AND 8 THEN 'miel'
                    ELSE 'latte'
                END AS cuatri,
                artist,
                COUNT(*) AS cnt
            FROM tracks
            WHERE rating NOT IN ('D', '') AND rating IS NOT NULL
              AND YEAR(added_at) = YEAR(NOW())
            GROUP BY cuatri, artist
            ORDER BY cnt DESC, artist
        """)
        top_artists_cuatri = {}
        for c, a, cnt in cur.fetchall():
            lista = top_artists_cuatri.setdefault(c, [])
            if len(lista) < 5:
                lista.append({"artist": a, "count": int(cnt)})

        cur.execute("""
            SELECT
                YEAR(added_at) AS yr,
                CASE
                    WHEN MONTH(added_at) BETWEEN 1 AND 4 THEN 'perla'
                    WHEN MONTH(added_at) BETWEEN 5 AND 8 THEN 'miel'
                    ELSE 'latte'
                END AS cuatri,
                COUNT(*) AS cnt
            FROM tracks
            WHERE rating NOT IN ('D', '') AND rating IS NOT NULL
              AND added_at IS NOT NULL
              AND YEAR(added_at) >= YEAR(NOW()) - 2
            GROUP BY yr, cuatri
            ORDER BY yr DESC, FIELD(cuatri, 'latte', 'miel', 'perla')
        """)
        cuatri_rows = cur.fetchall()

        # Per-cuatri rating breakdown (including D) for filtered metrics in frontend
        cur.execute("""
            SELECT
                YEAR(added_at) AS yr,
                CASE
                    WHEN MONTH(added_at) BETWEEN 1 AND 4 THEN 'perla'
                    WHEN MONTH(added_at) BETWEEN 5 AND 8 THEN 'miel'
                    ELSE 'latte'
                END AS cuatri,
                rating,
                COUNT(*) AS cnt
            FROM tracks
            WHERE rating IS NOT NULL AND rating != ''
              AND added_at IS NOT NULL
              AND YEAR(added_at) >= YEAR(NOW()) - 2
            GROUP BY yr, cuatri, rating
        """)
        rating_map = {}
        for yr, c, rating, cnt in cur.fetchall():
            key = (int(yr), c)
            if key not in rating_map:
                rating_map[key] = {}
            rating_map[key][rating] = int(cnt)

        _top_order = ['A+', 'A', 'B+', 'B', 'C+', 'C', 'D']
        by_cuatri = []
        for yr, c, cnt in cuatri_rows:
            yr = int(yr)
            by_r = rating_map.get((yr, c), {})
            top_r = next((r for r in _top_order if by_r.get(r, 0) > 0), None)
            by_cuatri.append({
                "year": yr, "cuatri": c, "count": int(cnt),
                "by_rating": by_r, "top_rating": top_r,
            })

        cur.close()
        return {"top_artists": top_artists, "top_artists_year": top_artists_year,
                "top_artists_cuatri": top_artists_cuatri, "by_cuatri": by_cuatri}


_CUATRI_MONTHS = {
    "perla": (1, 4),
    "miel": (5, 8),
    "latte": (9, 12),
}


def get_migration_candidates(from_cuatri: str, from_year: int) -> list[dict]:
    """
    Canciones que HOY viven en from_cuatri y todavia se pueden migrar.
    Excluye D y sin calificar.

    Implementa la regla completa de CLAUDE.md: una cancion es de un
    cuatrimestre si su `added_at` cae en el rango de meses, O si su
    `cuatrimestre_override` apunta ahi. Antes esta query solo miraba la fecha,
    asi que las que llegaron por migracion (perla -> miel) quedaban invisibles:
    medido el 2026-09-07, la playlist de Miel tenia 303 canciones y la pantalla
    ofrecia 70.

    El override manda sobre la fecha, no se suma a ella: una cancion fechada en
    miel pero con override='latte' ya se fue, y aqui no debe volver a salir
    (para esas esta get_migrated_out).
    """
    start_m, end_m = _CUATRI_MONTHS[from_cuatri]
    with get_conn() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            """SELECT * FROM tracks
               WHERE rating NOT IN ('D', '')
                 AND rating IS NOT NULL
                 AND (
                       (cuatrimestre_override = %s AND cuatrimestre_override_anio = %s)
                    OR (cuatrimestre_override IS NULL
                        AND YEAR(added_at) = %s
                        AND MONTH(added_at) BETWEEN %s AND %s)
                 )""",
            (from_cuatri, from_year, from_year, start_m, end_m),
        )
        rows = cur.fetchall()
        cur.close()
        return rows


def get_migrated_out(from_cuatri: str, from_year: int, to_cuatri: str, to_year: int) -> list[dict]:
    """
    Canciones que estuvieron en from_cuatri y HOY ya estan en to_cuatri.
    Se muestran marcadas y bloqueadas, para que la pantalla de migracion
    ensene el estado completo del cuatrimestre y no solo lo que falta.

    LIMITE CONOCIDO, y por eso el criterio es la fecha: `cuatrimestre_override`
    es un solo campo sin historia. Una cancion que fue perla -> miel -> latte
    hoy dice 'latte' y esta fechada en marzo, o sea es indistinguible de una
    que fue perla -> latte directo. Esas no se pueden recuperar aqui; solo
    salen las que nacieron en from_cuatri (fecha dentro del rango).

    Ademas: llegar a to_cuatri no implica que el usuario usara esta pantalla.
    `rate_track` pone el override solo cuando una cancion historica sube a
    TOP_SET, asi que la etiqueta correcta es "ya esta en X", no "ya la migraste".
    """
    start_m, end_m = _CUATRI_MONTHS[from_cuatri]
    with get_conn() as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            """SELECT * FROM tracks
               WHERE rating NOT IN ('D', '')
                 AND rating IS NOT NULL
                 AND cuatrimestre_override = %s
                 AND cuatrimestre_override_anio = %s
                 AND YEAR(added_at) = %s
                 AND MONTH(added_at) BETWEEN %s AND %s""",
            (to_cuatri, to_year, from_year, start_m, end_m),
        )
        rows = cur.fetchall()
        cur.close()
        return rows


def set_cuatrimestre_override(track_ids: list[str], to_cuatri: str, anio: int):
    """Mark tracks as migrated to to_cuatri of `anio` without touching added_at or rating."""
    if not track_ids:
        return
    with get_conn() as conn:
        cur = conn.cursor()
        ph = ",".join(["%s"] * len(track_ids))
        cur.execute(
            "UPDATE tracks SET cuatrimestre_override = %s, "
            f"cuatrimestre_override_anio = %s WHERE track_id IN ({ph})",
            [to_cuatri, anio] + track_ids,
        )
        conn.commit()
        cur.close()


def get_virtual_state() -> dict:
    """Return the virtual edit mode state from DB (survives Render restarts)."""
    import json
    val = get_config("virtual_state")
    if not val:
        return {}
    try:
        return json.loads(val)
    except Exception:
        return {}


def set_virtual_state(state: dict):
    """Persist virtual edit mode state to DB."""
    import json
    set_config("virtual_state", json.dumps(state, ensure_ascii=False))


# ---------------------------------------------------------------------------
# Historial de escuchas real  (Mejoras.txt seccion 8)
# ---------------------------------------------------------------------------
#
# Spotify NO expone play counts por API. Este agregado sale del export de
# "Historial de reproduccion extendido" (187,577 reproducciones, 2018-2026) y
# se mantiene al dia capturando /me/player/recently-played.
#
# REGLA DE RENDIMIENTO, y es la unica que importa:
# esta tabla es ~24k filas contra las ~1.3k de `tracks`, pero eso NO es lo que
# puede costar caro. Lo caro seria consultarla FILA POR FILA dentro de un loop:
# la DB vive en us-east-1 y cada viaje cuesta ~80 ms, asi que 500 canciones a
# query por cabeza son 40 SEGUNDOS. Por eso existe get_listening_many(): toda
# vista de lista usa esa, con un solo IN (...). Nunca get_listening() en un for.
#
# La tabla es INDEPENDIENTE de `tracks` a proposito. load_all() no la toca y
# ninguna query existente cambia, asi que los tiempos de carga de hoy quedan
# exactamente igual.

def _utils():
    import utils
    return utils


def ensure_listening_table():
    """Create the listening_stats table if it doesn't exist."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS listening_stats (
                track_id     VARCHAR(64)  PRIMARY KEY,
                name         VARCHAR(512) NOT NULL DEFAULT '',
                artist       VARCHAR(512) NOT NULL DEFAULT '',
                plays        INT          NOT NULL DEFAULT 0,
                skips        INT          NOT NULL DEFAULT 0,
                ms_total     BIGINT       NOT NULL DEFAULT 0,
                first_played DATETIME     NULL,
                last_played  DATETIME     NULL,
                INDEX idx_last_played (last_played),
                INDEX idx_plays (plays)
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
        """)
        conn.commit()
        cur.close()


_LISTENING_COLS = ("track_id, name, artist, plays, skips, ms_total, "
                   "first_played, last_played")


def replace_listening_batch(rows: list, chunk: int = 1000) -> int:
    """Overwrite listening stats for the given tracks. Used by the bulk import.

    `rows` = list of dicts with track_id, name, artist, plays, skips, ms_total,
    first_played, last_played.

    Sends `chunk` rows per round trip. One INSERT per row would be ~24k trips of
    ~80 ms each: over half an hour, and Request Units burned for nothing.
    """
    if not rows:
        return 0
    sql = """
        INSERT INTO listening_stats
            (track_id, name, artist, plays, skips, ms_total, first_played,
             last_played, match_key)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
            match_key    = VALUES(match_key),
            name         = VALUES(name),
            artist       = VALUES(artist),
            plays        = VALUES(plays),
            skips        = VALUES(skips),
            ms_total     = VALUES(ms_total),
            first_played = VALUES(first_played),
            last_played  = VALUES(last_played)
    """
    total = 0
    with get_conn() as conn:
        cur = conn.cursor()
        for i in range(0, len(rows), chunk):
            batch = [
                (r["track_id"], (r.get("name") or "")[:512],
                 (r.get("artist") or "")[:512],
                 int(r.get("plays", 0)), int(r.get("skips", 0)),
                 int(r.get("ms_total", 0)),
                 r.get("first_played"), r.get("last_played"),
                 _utils().listening_key(r.get("name"), r.get("artist")))
                for r in rows[i:i + chunk]
            ]
            cur.executemany(sql, batch)
            conn.commit()
            total += len(batch)
        cur.close()
    return total


def add_listening_batch(rows: list) -> int:
    """Add plays on top of what's already stored. Used by the periodic capture.

    Distinct from replace_listening_batch on purpose: the bulk import knows the
    absolute truth for a track and overwrites it, while the capture only knows
    about the handful of plays since last time and must ADD them. Using replace
    here would reset every track to whatever the last hour happened to see.
    """
    if not rows:
        return 0
    sql = """
        INSERT INTO listening_stats
            (track_id, name, artist, plays, skips, ms_total, first_played,
             last_played, match_key)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
            match_key    = VALUES(match_key),
            name         = VALUES(name),
            artist       = VALUES(artist),
            plays        = plays    + VALUES(plays),
            skips        = skips    + VALUES(skips),
            ms_total     = ms_total + VALUES(ms_total),
            first_played = LEAST(COALESCE(first_played, VALUES(first_played)),
                                 VALUES(first_played)),
            last_played  = GREATEST(COALESCE(last_played, VALUES(last_played)),
                                    VALUES(last_played))
    """
    with get_conn() as conn:
        cur = conn.cursor()
        cur.executemany(sql, [
            (r["track_id"], (r.get("name") or "")[:512],
             (r.get("artist") or "")[:512],
             int(r.get("plays", 0)), int(r.get("skips", 0)),
             int(r.get("ms_total", 0)),
             r.get("first_played"), r.get("last_played"),
             _utils().listening_key(r.get("name"), r.get("artist")))
            for r in rows
        ])
        conn.commit()
        cur.close()
    return len(rows)


def _listening_row(row) -> dict:
    ms_total = int(row[5] or 0)   # ver la nota de Decimal en get_listening_summary
    return {
        "track_id": row[0], "name": row[1], "artist": row[2],
        "plays": int(row[3] or 0), "skips": int(row[4] or 0), "ms_total": ms_total,
        "hours": round(ms_total / 3600000.0, 2),
        "first_played": row[6].isoformat() if row[6] else None,
        "last_played": row[7].isoformat() if row[7] else None,
    }


def get_listening(track_id: str) -> Optional[dict]:
    """Listening stats for ONE track. Single PK lookup: do not call in a loop."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT " + _LISTENING_COLS +
            " FROM listening_stats WHERE track_id = %s",
            (track_id,),
        )
        row = cur.fetchone()
        cur.close()
        return _listening_row(row) if row else None


def get_listening_many(track_ids: list, chunk: int = 900) -> dict:
    """Listening stats for many tracks at once -> {track_id: stats}.

    This is the one to use from any list view. Chunked because a single IN ()
    with thousands of placeholders can blow past the statement size limit.
    """
    out = {}
    ids = [t for t in dict.fromkeys(track_ids) if t]
    if not ids:
        return out
    with get_conn() as conn:
        cur = conn.cursor()
        for i in range(0, len(ids), chunk):
            part = ids[i:i + chunk]
            marks = ",".join(["%s"] * len(part))
            cur.execute(
                "SELECT " + _LISTENING_COLS +
                " FROM listening_stats WHERE track_id IN (" + marks + ")",
                tuple(part),
            )
            for row in cur.fetchall():
                out[row[0]] = _listening_row(row)
        cur.close()
    return out


def get_listening_summary() -> dict:
    """Global totals. One aggregate query, no full table transfer."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT COUNT(*), COALESCE(SUM(plays), 0), COALESCE(SUM(ms_total), 0),
                   MIN(first_played), MAX(last_played)
            FROM listening_stats
        """)
        row = cur.fetchone()
        cur.close()
        # int() antes de dividir NO es cosmetico: SUM() en MySQL devuelve
        # Decimal, y Decimal / float lanza TypeError. Con la tabla vacia el
        # COALESCE entrega un 0 entero y el bug no aparece — solo sale cuando
        # ya hay datos, que es justo cuando importa.
        ms_total = int(row[2] or 0)
        return {
            "tracks": row[0],
            "plays": int(row[1] or 0),
            "hours": round(ms_total / 3600000.0, 1),
            "first_played": row[3].isoformat() if row[3] else None,
            "last_played": row[4].isoformat() if row[4] else None,
        }


# ---------------------------------------------------------------------------
# Emparejamiento por nombre+artista  (arregla el conteo de escuchas)
# ---------------------------------------------------------------------------
#
# Spotify da IDs distintos a la misma cancion segun album, mercado o reedicion,
# asi que cruzar solo por track_id perdia reproducciones: 17 canciones de Angel
# marcaban 0 habiendolas escuchado, 884 salian subcontadas, y en total se
# perdian ~12,000 reproducciones. Ver utils.listening_key().

def ensure_listening_match_key():
    """Agrega la columna match_key si falta. Idempotente."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT COUNT(*) FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = 'listening_stats'
              AND COLUMN_NAME = 'match_key'
        """)
        if cur.fetchone()[0] == 0:
            cur.execute("ALTER TABLE listening_stats "
                        "ADD COLUMN match_key VARCHAR(255) NULL DEFAULT NULL")
            cur.execute("CREATE INDEX idx_match_key ON listening_stats (match_key)")
            conn.commit()
        cur.close()


def reindex_listening_keys(chunk: int = 1000) -> dict:
    """Recalcula match_key para todas las filas.

    Existe para no obligar a re-correr el import de 156 MB (que ademas pide la
    contrasena de MySQL a mano): la tabla ya guarda name y artist, asi que la
    clave se puede derivar de lo que hay.

    Usa INSERT ... ON DUPLICATE KEY UPDATE y NO `executemany` con UPDATE, y la
    diferencia no es de estilo: el conector agrupa los INSERT en una sola
    sentencia multi-valor, pero los UPDATE los manda de uno en uno. Con 24k
    filas a ~80 ms de viaje eso son mas de 30 MINUTOS, y el request de Cloud Run
    muere antes. Medido: la primera version se quedo colgada. Asi son ~24
    viajes y termina en segundos.

    Ningun track_id se inserta de verdad: todos salen de la propia tabla, asi
    que siempre entran por la rama del duplicado.
    """
    import utils
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT track_id, name, artist FROM listening_stats")
        filas = cur.fetchall()
        pares = [(r[0], utils.listening_key(r[1], r[2])) for r in filas]
        for i in range(0, len(pares), chunk):
            lote = pares[i:i + chunk]
            marks = ",".join(["(%s,%s)"] * len(lote))
            plano = [v for par in lote for v in par]
            cur.execute(
                "INSERT INTO listening_stats (track_id, match_key) VALUES "
                + marks +
                " ON DUPLICATE KEY UPDATE match_key = VALUES(match_key)",
                plano)
            conn.commit()
        cur.close()
    return {"filas": len(pares), "claves_unicas": len({p[1] for p in pares})}


def get_listening_for(tracks: list, chunk: int = 500) -> dict:
    """Escuchas de varias canciones -> {track_id: stats}.

    `tracks` = lista de dicts con track_id (o id), name y artist.

    SUMA todas las filas que comparten nombre+artista, que es lo que arregla el
    subconteo: una cancion puede tener varias filas con IDs distintos y las
    reproducciones estan repartidas entre ellas.

    Cae al emparejamiento por track_id cuando la fila todavia no tiene
    match_key (tabla sin reindexar) o cuando la clave no encuentra nada.
    """
    import utils
    if not tracks:
        return {}

    porTrack, claves, ids = {}, {}, []
    for t in tracks:
        tid = t.get("track_id") or t.get("id")
        if not tid:
            continue
        k = utils.listening_key(t.get("name"), t.get("artist"))
        claves[tid] = k
        ids.append(tid)
    if not ids:
        return {}

    # 1) por clave, agregando las filas repartidas entre varios IDs
    porClave = {}
    unicas = sorted({k for k in claves.values() if k and k != "|"})
    with get_conn() as conn:
        cur = conn.cursor()
        for i in range(0, len(unicas), chunk):
            parte = unicas[i:i + chunk]
            marks = ",".join(["%s"] * len(parte))
            cur.execute(
                "SELECT match_key, SUM(plays), SUM(skips), SUM(ms_total), "
                "MIN(first_played), MAX(last_played) "
                "FROM listening_stats WHERE match_key IN (" + marks + ") "
                "GROUP BY match_key", tuple(parte))
            for row in cur.fetchall():
                porClave[row[0]] = row

        # 2) respaldo por track_id, para lo que la clave no cubrio
        faltan = [t for t in ids if claves.get(t) not in porClave]
        porId = {}
        for i in range(0, len(faltan), chunk):
            parte = faltan[i:i + chunk]
            marks = ",".join(["%s"] * len(parte))
            cur.execute(
                "SELECT track_id, SUM(plays), SUM(skips), SUM(ms_total), "
                "MIN(first_played), MAX(last_played) "
                "FROM listening_stats WHERE track_id IN (" + marks + ") "
                "GROUP BY track_id", tuple(parte))
            for row in cur.fetchall():
                porId[row[0]] = row
        cur.close()

    for tid in ids:
        row = porClave.get(claves.get(tid)) or porId.get(tid)
        if not row:
            continue
        ms = int(row[3] or 0)
        porTrack[tid] = {
            "track_id": tid,
            "plays": int(row[1] or 0),
            "skips": int(row[2] or 0),
            "ms_total": ms,
            "hours": round(ms / 3600000.0, 2),
            "first_played": row[4].isoformat() if row[4] else None,
            "last_played": row[5].isoformat() if row[5] else None,
        }
    return porTrack


# ---------------------------------------------------------------------------
# Serie temporal de escuchas  (ventanas de 30 dias / 1 anio / historico)
# ---------------------------------------------------------------------------
#
# POR QUE EXISTE ESTA TABLA APARTE DE listening_stats.
# `listening_stats` es un AGREGADO: una fila por cancion con el total de plays
# y first/last_played. Sirve para "cuanto he escuchado esto en la vida", pero
# NO puede contestar "cuantas veces en los ultimos 30 dias", porque no guarda
# cuando ocurrio cada reproduccion. El sintoma concreto: una cancion escuchada
# 200 veces en 2021 y UNA vez ayer se ve tan reciente como una que suena 50
# veces este mes.
#
# Aqui va una fila por reproduccion, que es lo que hace medibles las ventanas.
#
# TRES DECISIONES QUE IMPORTAN:
#
# 1. PK (track_id, played_at) -> IDEMPOTENCIA GRATIS. La captura corre cada 15
#    min y siempre pide las ultimas 50 reproducciones, o sea re-ve lo que ya
#    guardo. Con esta PK, re-insertar no duplica. El doble conteo es un error
#    silencioso y permanente, asi que se cierra en el esquema y no en la logica.
#
# 2. match_key, igual que listening_stats. Spotify da IDs distintos a la misma
#    cancion; cruzar solo por track_id ya costo ~12,000 reproducciones perdidas
#    una vez. Toda consulta de ventana agrupa por clave, no por id.
#
# 3. Tabla ANGOSTA y separada: no guarda name/artist (viven en
#    listening_stats, y duplicarlos en 118k filas es desperdicio) y ninguna
#    query existente la toca, asi que load_all() y los tiempos de carga quedan
#    exactamente igual.

def ensure_listening_events_table():
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS listening_events (
                track_id   VARCHAR(64)  NOT NULL,
                played_at  DATETIME     NOT NULL,
                ms_played  INT          NOT NULL DEFAULT 0,
                match_key  VARCHAR(255) NULL DEFAULT NULL,
                PRIMARY KEY (track_id, played_at),
                INDEX idx_ev_played (played_at),
                INDEX idx_ev_key_played (match_key, played_at)
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
        """)
        conn.commit()
        cur.close()


def add_events_batch(rows: list, chunk: int = 1000) -> int:
    """Guarda reproducciones individuales. Idempotente por PK.

    OJO CON EL LOTE: se usa INSERT (no UPDATE) a proposito. `executemany` con
    UPDATE no se agrupa — el conector manda una sentencia por fila, y con la DB
    en us-east-1 (~80 ms por viaje) 118k filas serian horas. Ya paso una vez
    con el reindex. Con INSERT si se agrupa: ~119 viajes.

    IGNORE, no ON DUPLICATE KEY UPDATE: una reproduccion ya guardada es un
    hecho inmutable, no hay nada que actualizar.
    """
    if not rows:
        return 0
    sql = ("INSERT IGNORE INTO listening_events "
           "(track_id, played_at, ms_played, match_key) VALUES (%s, %s, %s, %s)")
    escritas = 0
    with get_conn() as conn:
        cur = conn.cursor()
        for i in range(0, len(rows), chunk):
            parte = rows[i:i + chunk]
            cur.executemany(sql, [
                (r["track_id"], r["played_at"], int(r.get("ms_played") or 0),
                 r.get("match_key")
                 or _utils().listening_key(r.get("name"), r.get("artist")))
                for r in parte
            ])
            escritas += len(parte)
        conn.commit()
        cur.close()
    return escritas


def get_events_summary() -> dict:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*), COUNT(DISTINCT match_key), "
                    "MIN(played_at), MAX(played_at) FROM listening_events")
        row = cur.fetchone()
        cur.close()
    return {
        "eventos": int(row[0] or 0),
        "canciones": int(row[1] or 0),
        "primera": row[2].isoformat() if row[2] else None,
        "ultima": row[3].isoformat() if row[3] else None,
    }


def _corte(dias):
    """Fecha de corte de una ventana. None = historico (sin filtro)."""
    if not dias:
        return None
    from datetime import datetime, timedelta, timezone
    # naive a proposito: played_at es DATETIME de MySQL (sin zona), y pasarle un
    # datetime tz-aware desplaza la hora o truena al comparar. Es el mismo
    # detalle que mordio en el bloque de novedades el 2026-08-21.
    # utcnow() esta deprecado y se va a quitar de Python, de ahi el rodeo.
    return (datetime.now(timezone.utc).replace(tzinfo=None)
            - timedelta(days=int(dias)))


def get_top_window(dias=None, limit: int = 100) -> list:
    """Las mas escuchadas de una ventana: 30 dias, 1 anio, o historico.

    ESTO ES LO QUE HACE POSIBLE EL MIX POR VENTANAS y lo que el agregado no
    podia contestar.

    Agrupa por match_key (no por track_id) para no subcontar las canciones que
    Spotify reparte entre varios IDs. Resuelve name/artist en UNA segunda
    query contra listening_stats en vez de una por cancion: la DB esta en
    us-east-1 y una query por fila serian ~80 ms cada una.
    """
    corte = _corte(dias)
    sql = ("SELECT match_key, COUNT(*), SUM(ms_played), MAX(played_at), "
           "MIN(played_at), SUBSTRING_INDEX(GROUP_CONCAT(track_id), ',', 1) "
           "FROM listening_events ")
    args = []
    if corte:
        sql += "WHERE played_at >= %s "
        args.append(corte)
    sql += ("GROUP BY match_key ORDER BY COUNT(*) DESC, MAX(played_at) DESC "
            "LIMIT %s")
    args.append(int(limit))

    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(sql, tuple(args))
        filas = cur.fetchall()

        claves = [f[0] for f in filas if f[0]]
        nombres = {}
        if claves:
            marks = ",".join(["%s"] * len(claves))
            # La misma clave puede tener varias filas (un id por reedicion);
            # basta cualquiera para el nombre visible.
            cur.execute(
                "SELECT match_key, MAX(name), MAX(artist) FROM listening_stats "
                "WHERE match_key IN (" + marks + ") GROUP BY match_key",
                tuple(claves))
            for r in cur.fetchall():
                nombres[r[0]] = (r[1], r[2])
        cur.close()

    salida = []
    for f in filas:
        nom, art = nombres.get(f[0], (None, None))
        salida.append({
            "match_key": f[0],
            "track_id": f[5],
            "name": nom,
            "artist": art,
            "plays": int(f[1] or 0),
            "ms_total": int(f[2] or 0),
            "last_played": f[3].isoformat() if f[3] else None,
            "first_played": f[4].isoformat() if f[4] else None,
        })
    return salida


def get_window_plays_for(tracks: list, dias=None, chunk: int = 500) -> dict:
    """Plays dentro de una ventana para una lista dada -> {track_id: plays}.

    El equivalente de get_listening_for() pero acotado en el tiempo. Existe por
    la misma razon: una query por cancion dentro de un loop son ~80 ms cada
    una, o sea 40 s para 500 canciones.
    """
    if not tracks:
        return {}
    import utils
    corte = _corte(dias)

    claves = {}
    for t in tracks:
        tid = t.get("track_id") or t.get("id")
        if tid:
            claves[tid] = utils.listening_key(t.get("name"), t.get("artist"))

    unicas = sorted({k for k in claves.values() if k and k != "|"})
    porClave = {}
    with get_conn() as conn:
        cur = conn.cursor()
        for i in range(0, len(unicas), chunk):
            parte = unicas[i:i + chunk]
            marks = ",".join(["%s"] * len(parte))
            sql = ("SELECT match_key, COUNT(*) FROM listening_events "
                   "WHERE match_key IN (" + marks + ") ")
            args = list(parte)
            if corte:
                sql += "AND played_at >= %s "
                args.append(corte)
            sql += "GROUP BY match_key"
            cur.execute(sql, tuple(args))
            for row in cur.fetchall():
                porClave[row[0]] = int(row[1] or 0)
        cur.close()

    return {tid: porClave.get(k, 0) for tid, k in claves.items()}


# ─── Avisos de "sin nota" (notificaciones del celular) ───────────────────────
#
# El celular avisa cuando una cancion lleva 5+ escuchas en 30 dias y sigue sin
# nota, UNA SOLA VEZ por cancion (decision de Angel, REDISENO_MOVIL.md fase 5).
# Lo ya avisado vive aqui y no en el telefono: si se reinstala la app o se
# borran sus datos, no vuelven a salir los mismos avisos.
#
# Por match_key, como todo lo de escuchas: la misma cancion con otro track_id
# (reedicion, otro album) ya fue avisada.

def ensure_avisos_table():
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS avisos_sin_nota (
                match_key  VARCHAR(255) NOT NULL PRIMARY KEY,
                track_id   VARCHAR(64)  NULL,
                avisado_at DATETIME     NOT NULL
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
        """)
        conn.commit()
        cur.close()


def get_avisados(claves: list) -> set:
    """Cuales de estas claves ya se avisaron. Una query, nunca una por clave."""
    claves = [k for k in claves if k]
    if not claves:
        return set()
    marks = ",".join(["%s"] * len(claves))
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT match_key FROM avisos_sin_nota WHERE match_key IN (" + marks + ")", tuple(claves))
        fuera = {row[0] for row in cur.fetchall()}
        cur.close()
    return fuera


def marcar_avisados(filas: list):
    """Guarda (match_key, track_id). INSERT IGNORE: avisar dos veces no cambia nada."""
    from datetime import datetime, timezone
    filas = [(k, t) for k, t in filas if k]
    if not filas:
        return
    ahora = datetime.now(timezone.utc).replace(tzinfo=None)
    with get_conn() as conn:
        cur = conn.cursor()
        cur.executemany(
            "INSERT IGNORE INTO avisos_sin_nota (match_key, track_id, avisado_at) VALUES (%s, %s, %s)",
            [(k, t, ahora) for k, t in filas],
        )
        conn.commit()
        cur.close()


# ─── Personas: los invitados del mix ─────────────────────────────────────────
#
# RateApp era de UN solo usuario: un token en `config` bajo `spotify_token`, y
# si alguien mas entraba a /auth/login le PISABA el token a Angel. Los
# invitados del mix viven aqui, una fila por cabeza, y el token de Angel sigue
# donde siempre. Nunca se mezclan: el token de un invitado solo trae scopes de
# LECTURA (`user-top-read user-library-read`), asi que aunque algo lo usara por
# error no podria tocar ninguna playlist.

def ensure_personas_table():
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS personas (
                spotify_id     VARCHAR(64)  NOT NULL PRIMARY KEY,
                nombre         VARCHAR(255) NULL,
                token          TEXT         NULL,
                creado_at      DATETIME     NOT NULL,
                actualizado_at DATETIME     NOT NULL
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
        """)
        conn.commit()
        cur.close()


def _ahora_naive():
    from datetime import datetime, timezone
    # Naive a proposito: la columna es DATETIME sin zona (ver _corte).
    return datetime.now(timezone.utc).replace(tzinfo=None)


def get_personas() -> list:
    """Todas las personas, SIN el token (no tiene por que salir de aqui)."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT spotify_id, nombre, creado_at, actualizado_at FROM personas ORDER BY creado_at")
        filas = cur.fetchall()
        cur.close()
    return [{
        "id": f[0], "nombre": f[1],
        "creado_at": f[2].isoformat() if f[2] else None,
        "actualizado_at": f[3].isoformat() if f[3] else None,
    } for f in filas]


def get_persona_token(spotify_id: str) -> Optional[str]:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT token FROM personas WHERE spotify_id = %s", (spotify_id,))
        row = cur.fetchone()
        cur.close()
    return row[0] if row else None


def upsert_persona(spotify_id: str, nombre: str, token_json: str):
    """Alta o reconexion. `creado_at` solo se escribe al nacer."""
    ahora = _ahora_naive()
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO personas (spotify_id, nombre, token, creado_at, actualizado_at) "
            "VALUES (%s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE nombre = VALUES(nombre), token = VALUES(token), "
            "actualizado_at = VALUES(actualizado_at)",
            (spotify_id, nombre, token_json, ahora, ahora),
        )
        conn.commit()
        cur.close()


def set_persona_token(spotify_id: str, token_json: Optional[str]):
    """Lo usa el refresh del token. Si la persona ya no existe no hace nada."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE personas SET token = %s, actualizado_at = %s WHERE spotify_id = %s",
                    (token_json, _ahora_naive(), spotify_id))
        conn.commit()
        cur.close()


def delete_persona(spotify_id: str):
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM personas WHERE spotify_id = %s", (spotify_id,))
        conn.commit()
        cur.close()

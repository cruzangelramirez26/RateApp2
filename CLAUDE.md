# Rated — Contexto para Claude

**La app se llama Rated** (desde el 2026-10-04; antes RateApp). Solo cambió lo que se ve. Lo interno conserva `rateapp` **a propósito**, por decisión de Angel: `com.angelrg.rateapp` (si cambia, Android y Windows la tratan como otra app), la URL de Cloud Run (redirect de Spotify, Scheduler, workflows y las dos apps), las claves de `localStorage` (`rateapp_theme`...), el repo, `instalador/RateApp.apk` y el `productName`/`mainBinaryName` de Tauri (de ahí salen la carpeta de instalación y la ruta del autostart en el registro). Las playlists que ya existían conservan su nombre: el nuevo solo entra cuando se crean.

@README.md

Arquitectura completa: [`ARQUITECTURA.md`](ARQUITECTURA.md) — stack, modelo de dominio, esquema de DB, flujos, mapa de la API y deuda técnica.

Rediseño móvil en curso: [`REDISENO_MOVIL.md`](REDISENO_MOVIL.md) — decisiones de Angel, fases y qué falta. El diseño (escritorio o móvil) se elige por **tipo de dispositivo**, no por ancho (`hooks/useEscritorio.js`).

## Reglas de trabajo

- Nunca hacer nada sin explicar primero qué entendí y qué voy a hacer
- Siempre preguntar dudas antes de asumir algo
- Solo actuar con visto bueno del usuario
- Al final de cada sesión donde se hagan cambios de código: actualizar `CLAUDE_LOG.md` con la fecha, qué se cambió y por qué, y el commit hash. Luego incluirlo en el push a GitHub.

## Deploy

- **Desde el 2026-11-25 la app vive en una VM e2-micro** (`https://rated.duckdns.org`, Docker + Caddy, `deploy/vm/`) y se despliega con GitHub Actions (`deploy-vm.yml`) en cada push a `main`. Los cron corren dentro de la VM (`deploy/vm/cron-rated`, en UTC). Lo que sigue sobre Cloud Run / Cloud Scheduler es de antes de esa mudanza.
- La app vive en **Google Cloud Run** (`rateapp`, región `us-east4`, proyecto `rateapp-506404`) conectado a **GitHub** (`cruzangelramirez26/RateApp2`, rama `main`) vía Developer Connect + Cloud Build
- URL: `https://rateapp-1043427819721.us-east4.run.app`
- **El backend SIEMPRE corre en la nube, nunca en local. No preguntar dónde corre.**
- Render (`rateapp2.onrender.com`) está **suspendido** desde el 2026-08-25 y ya no sirve de respaldo: la rotación de la contraseña de MySQL lo dejó sin acceso a la base. Revivirlo exigiría actualizarle la variable a mano.
- `MYSQL_PASSWORD` **no** es una variable de entorno en texto plano: sale de Secret Manager (`mysql-password:latest`). Para rotarla: crear una versión nueva del secreto y redesplegar el servicio, porque el valor se resuelve al arrancar la instancia, no al leerlo. `SPOTIPY_CLIENT_SECRET` y `SECRET_KEY` **sí** siguen en texto plano.
- **App de escritorio (Tauri):** el instalador se genera con `npm run build` dentro de `desktop/`, y ese script lo copia **siempre** a `instalador/` en la raiz del proyecto (`desktop/copiar-instalador.mjs`). Es donde Angel lo busca. La carpeta esta en `.gitignore` y `.dockerignore`. Si se compila por otro camino, correr `npm run instalador` para copiarlo.
- **App de Android (Capacitor, `mobile/`):** mismo esquema que Tauri, la WebView carga la URL de Cloud Run. `npm run build` dentro de `mobile/` compila y deja `instalador/RateApp.apk`. Se compila con un **JDK 21 portatil** en `AppData\Local\rateapp-jdk` (el Java 25 de Android Studio no corre Gradle 8.14) y la salida de Gradle va a `AppData\Local\rateapp-android-build` (fuera de OneDrive); `mobile/gradle.mjs` pone todo eso. Instalar en el S24 de Angel: `adb install -r --user 0 instalador/RateApp.apk` (el `--user 0` hace falta: la Carpeta Segura es otro usuario). La WebView del APK debug se inspecciona con `adb forward tcp:9444 localabstract:webview_devtools_remote_<pid>`.
- **Notificacion para calificar (`CalificarService.java`):** depende de que Spotify tenga prendido *Device Broadcast Status*. Es **una sola notificacion**, la del servicio, que cambia de estado: una linea y las 7 notas con cada cancion; al tocar una, "Calificada B+ · Deshacer" y **la nota se manda a los 4 s** (Deshacer la cancela antes: no hay endpoint de deshacer); luego una linea "✓ B+ · cancion". **No usar dos notificaciones:** Android 16 / One UI las junta en un grupo "RateApp" contraido que esconde las notas (paso el 2026-09-26). Por lo mismo los avisos caducan a las 12 h. Califica con el flujo completo, igual que Calificar, o sea **no sirve para la cola de `/backfill`**. La nota que ya tiene sale de `GET /tracks/info/{id}`, **no** de `/now-playing`: la API de Spotify va detras del celular. Se prueba sin musica simulando el broadcast: `adb shell am broadcast -a com.spotify.music.metadatachanged --es id spotify:track:<id> --es track ... --es artist ...`. **Nunca picar un boton en pruebas**: escribe una calificacion real.
- **Avisos (`Avisos.java`, fase 5):** tu cola (cada 3 dias a las 10:00, si hay pendientes), sin nota (5 escuchas en 30 dias, una vez por cancion, a las 20:00; lo ya avisado vive en la tabla `avisos_sin_nota`, via `POST /tracks/avisos/sin-nota`) y cierre de cuatrimestre (1 de ene/may/sep, reintenta hasta el 7). Alarmas inexactas: llegan hasta 1 h tarde. Cada uno con su canal. Se prueban sin esperar, solo en el APK de depuracion: `adb shell am start -n com.angelrg.rateapp/.MainActivity --es prueba_aviso cola|sin_nota|cierre` (`sin_nota` consulta con `marcar=false`, no gasta el aviso). Los botones abren la app en una ruta (`--es ruta /dashboard`), que `MainActivity` valida.
- **Widgets (`Widgets.java`, fase 6):** 4x2 lo que suena, 4x1 solo notas, 2x2 tu cola. **No saben que suena por su cuenta:** `CalificarService` les copia cada cambio de estado (SharedPreferences `widgets` + portadas en `filesDir`), asi que dicen lo mismo que la notificacion. Con el servicio apagado muestran "Lo ultimo que sono", y tocar una nota lo **prende** (`getForegroundService`) y califica la cancion que viaja en el intent, no la que suene ahora. Mismo Deshacer de 4 s y mismo flujo completo (no sirven para `/backfill`). El estado se lee con `adb shell run-as com.angelrg.rateapp cat shared_prefs/widgets.xml`. **Ojo al simular el broadcast:** los textos con espacios van entre comillas simples dentro de un solo `adb shell "..."`, y despues hay que regresar al servicio la cancion real, porque un nombre falso se mandaria a MySQL si Angel califica desde la notificacion.
- Cualquier archivo escrito en disco desaparece al reiniciar — **toda persistencia va a MySQL**
- Después de cada cambio: `git add` archivos modificados → `git commit` → `git push origin HEAD:main`
- Cloud Build compila y redespliega automáticamente al detectar el push. El token de Spotify vive en MySQL (tabla `config`, clave `spotify_token`), así que **la sesión sobrevive al redeploy**. Solo hay que re-loguear cuando se agrega un scope nuevo, y en ese caso `validate_token` lo fuerza solo.

## Base de datos MySQL

Seis tablas:

**`tracks`** — track_id, name, artist, album, added_at, rating, manual_order, cuatrimestre_override, cuatrimestre_override_anio
- `added_at`: fecha de primera calificación. **Nunca se pisa al re-calificar** (upsert solo la escribe en INSERT, no en UPDATE).
- `cuatrimestre_override`: NULL por defecto. Se pone cuando una canción se migra a otro cuatrimestre o cuando una canción histórica sube a TOP_SET y se agrega al cuatrimestre actual.

**`config`** — key/value para config persistente (ej: `aplus_cutoff`)

**`listening_stats`** — escuchas reales: track_id, name, artist, plays, skips, ms_total, first_played, last_played
- Spotify **no expone play counts por API**. Estos datos salieron del export de "Historial de reproducción extendido" (187,577 reproducciones, 2018–2026 → 23,914 canciones) y se mantienen al día con `POST /tracks/listening/capture`, que lee `recently-played`.
- **Quién dispara la captura: Cloud Scheduler** (job `capture-listening`, región `us-east4`), **cada 15 min**. El workflow de GitHub Actions quedó degradado a red de seguridad cada 6 h porque el cron de Actions se atrasaba de 2 a 5 horas. Importa: `recently-played` solo devuelve **las últimas 50** reproducciones (~2.9 h de escucha seguida), así que un hueco largo pierde historial de forma irreversible.
- El POST **debe llevar `Content-Length`**. Cloud Run responde `411` a un POST sin body, así que `curl` va con `--data ''` y Cloud Scheduler con `--message-body='{}'`.
- **Es independiente de `tracks` a propósito.** `load_all()` no la toca y ninguna query existente cambia, así que no afecta los tiempos de carga.
- **REGLA: nunca `get_listening()` dentro de un loop.** La DB está en `us-east-1` (~80 ms por viaje), así que 500 canciones a query por cabeza son 40 segundos. Para listas se usa `get_listening_many()`, con un solo `IN (...)`.
- Los JSON crudos del export viven en `historial/`, que está en `.gitignore` **y** `.dockerignore`: son 156 MB y cada fila trae `ip_addr`.

**`listening_events`** — la **serie temporal**: una fila por reproducción (track_id, played_at, ms_played, match_key)
- Existe porque `listening_stats` es un **agregado** y no puede contestar *"cuántas veces la escuché en los últimos 30 días"*: suma sin guardar cuándo pasó cada cosa. El síntoma es engañoso — una canción con 200 plays en 2021 y **una sola vez ayer** se ve tan reciente como una que suena 50 veces este mes.
- **PK compuesta `(track_id, played_at)` + `INSERT IGNORE`.** Ahí vive la idempotencia: la captura corre cada 15 min y siempre re-ve reproducciones ya guardadas. El doble conteo es silencioso y permanente, así que se cierra en el **esquema**, no en la lógica.
- **Guarda `match_key`, igual que `listening_stats`.** Toda consulta de ventana agrupa por clave, nunca por `track_id` — cruzar por id ya costó ~12,000 reproducciones perdidas una vez.
- **Mismo umbral de 30 s** que el agregado, para que las dos cifras midan lo mismo. **PERO no cuadran exacto, y los eventos son los buenos:** la PK colapsó **917 duplicados exactos** del export (mismo `track_id`, mismo segundo, hasta 4 veces — solapamiento entre `2019.json`/`2019_1.json`/etc.), que `listening_stats.plays` sí cuenta. Medido en producción el 2026-09-07: agregado **118,869** vs eventos **117,827**, o sea el agregado viene inflado ~0.8%. No es un bug: si los dos números se ven distintos, es por esto.
- **Hueco conocido: 2 → 6 de septiembre de 2026, ~125 reproducciones.** El export llega al 1 de sep y el código que guarda la serie se desplegó el 6, así que esos días están en el agregado pero no en los eventos. Irrecuperable (`recently-played` solo da las últimas 50), pero **se autocorrige**: sale solo de la ventana de 30 días conforme pasa el tiempo.
- Consultas: `get_top_window(dias, limit)` para las más escuchadas de una ventana (`dias=None` → histórico) y `get_window_plays_for(tracks, dias)` para listas. **Las dos resuelven en 2 queries, nunca N+1** — la misma regla del `us-east-1`.
- Tabla **angosta y separada**: no duplica name/artist (viven en `listening_stats`), `load_all()` no la toca y ninguna query existente cambia.
- Se rellena con `backend/scripts/import_eventos.py`, hermano de `import_historial.py`: local, con la contraseña en `$env:MYSQL_PASSWORD`, y es idempotente. Son ~118,729 eventos.
- **Ventanas que NO existen del lado de Spotify:** `/me/top/tracks` solo da `short_term` (~4 semanas), `medium_term` (~6 meses) y `long_term`. **No hay ventana de 12 meses**, así que "el último año" solo se puede calcular para Angel, con esta tabla.

**`avisos_sin_nota`** — match_key (PK), track_id, avisado_at. Las canciones que ya recibieron el aviso de "5 escuchas y sin nota" del celular, para que salga **una sola vez por cancion** aunque se reinstale la app. Por `match_key`, como todo lo de escuchas. La llena `POST /tracks/avisos/sin-nota` (con `marcar=false` solo consulta).

**`personas`** — spotify_id (PK), nombre, token, creado_at, actualizado_at. Los **invitados del mix** (`routes/mix.py`), un token por cabeza y **solo con scopes de lectura** (`user-top-read user-library-read`). El token de Angel **no** vive aqui: sigue en `config` (`spotify_token`).

## Mix entre dos personas (`routes/mix.py`)

- El invitado entra con un **link de un solo uso** (`POST /mix/invitacion`, vale 72 h) que abre `/mix/unirme`. Usa el **mismo** `/callback` que Angel (el unico redirect registrado en Spotify) y se distingue por el `state` de OAuth (`inv:<token>`). Le sale una pagina de "Listo", **no la app**.
- **Candado del login normal:** `/callback` solo guarda el token si la cuenta es la de `spotify_owner_id` (config). Antes cualquiera que abriera `/auth/login` le pisaba el token a Angel. El id se siembra solo en `/auth/status`.
- Hay que **dar de alta a cada invitado en el dashboard de Spotify** (User Management): la app esta en development mode. Sin eso, Spotify contesta 403 y la pagina lo explica.
- Estilo Blend: las favoritas de cada quien, una y una, 50 canciones. Cruza por `match_key`, nunca por `track_id`.
- **Sorteado, no top fijo, desde el 2026-12-06** (*"cada semana veo las mismas canciones"*: 18 de 25 se repetian). Cada lado se sortea pesado por escuchas (Angel) o por su lugar (ella); estar en los Me Gusta del otro pesa x2 (`CRUCE_PESO`) pero ya no garantiza entrar. **Las 50 de la semana pasada van al final** (salen de `items` de `mix_ult:<id>`): solo se repiten si no alcanza. Ojo: el top fijo ademas se alimentaba solo, porque el mix suena en la cuenta de Angel.
- **Sin "los dos" desde el 2026-11-12.** El mix suena en la cuenta de Angel, asi que las canciones de ella le suman escuchas A EL y regresaban como "de los dos" (21 de 50 el 9 de nov, casi todas Gracie Abrams / Olivia Rodrigo). Por lo mismo, **lo que esta en el top de ella es solo suyo** aunque Angel tambien lo escuche; si no, se colaba como "tuya".
- Las ventanas no son iguales: Angel = 30 dias reales de `listening_events`; el invitado = `/me/top/tracks` short_term (~4 semanas). A Angel **no** se le pidio `user-top-read` para no forzarle re-login.
- **Minimo de escuchas del lado de Angel** (en la ventana): 3 (`MIN_PLAYS_A`). Sin eso el primer mix metio como suyas cinco de Taylor que oyo UNA vez con ella: su top de 30 dias es mayormente de 1-2 escuchas.
- **Clasicos:** de las 50, **10 son favoritas DE SIEMPRE** (5 y 5), sorteadas cada semana **por artista** (primero el artista pesado por escuchas, luego una de sus canciones; un artista por sorteo) y repartidas una cada 5 posiciones (`elegir_clasicos`, `intercalar`). Angel: **ultimos 3 anios** de `listening_events` (`CLASICOS_DIAS`; *"mis gustos han cambiado mucho"*), no desde 2018; ella: `/me/top/tracks` long_term + medium_term (mismo scope). No repiten las de la semana pasada (`clasicos` en `mix_ult:<id>`). En la UI **no se marcan distinto**, decision de Angel.
- Playlist **privada y colaborativa**, siempre la misma, en la cuenta de Angel (id en `config` `mix_pl:<id>`, resumen en `mix_ult:<id>`). Rehacer **reemplaza** el contenido, asi que lo que alguien agregue a mano se borra el lunes. Se rehace los lunes con `.github/workflows/mix-semanal.yml` (`POST /mix/rehacer`).

## Constantes clave

```
TOP_SET = {B+, A, A+}   → van a MMG playlist, Galería Anual, y Me Gusta nativo
RATING_ORDER = {D:0, C:1, C+:2, B:3, B+:4, A:5, A+:6}
Cuatrimestres: perla (ene-abr), miel (may-ago), latte (sep-dic)
```

## Playlists por año (`backend/distribucion.py`)

- Los ids se piden **siempre** con `distribucion.actuales()` (leer) o `distribucion.para_escribir(sp)` (escribir, crea las que falten). 2026 esta fijo en `config.PLAYLISTS_POR_ANIO`; de 2027 en adelante viven en `config` (MySQL), clave `playlists:<anio>`.
- **Si a un año le falta una playlist el id es `None` y no se escribe. Nunca se cae a la del año anterior.**
- Se crean solas: cron diario en diciembre y enero (`POST /playlists/preparar`), y de respaldo al calificar. Nombres `2027 PT.-1/2/3` y `Galería '27`; si ya hay una tuya con ese nombre, la adopta.
- `cuatrimestre_override` va siempre con **`cuatrimestre_override_anio`**: un `perla` de 2026 no es `perla` de 2027.
- En enero se migra de PT.-3 del año pasado a PT.-1 (`utils.cuatri_previo`). Es aditivo: la de origen no se toca. Las migradas **no** entran a la Galería nueva al reconstruirla; las históricas que subieron a TOP_SET y ya están en ella, sí.
- El año cambia a las 00:00 **UTC** (la tarde del 31 en Mexico).

## Spotify — Scopes y funciones clave

Scope actual: `playlist-read-private playlist-modify-public playlist-modify-private user-library-read user-library-modify`

Funciones en `spotify.py` para Me Gusta nativo:
- `save_tracks(sp, ids)` — da like
- `unsave_tracks(sp, ids)` — quita like
- `are_tracks_saved(sp, ids)` — verifica si están likeados

## Lógica de calificación (rate_track)

**REGLA CRÍTICA: toda query o lógica que construya playlists DEBE filtrar por año actual. Ya ocurrió 2 veces sin filtro y se llenaron playlists con canciones de años anteriores.**

### Distinción histórico vs actual
Una canción es del **cuatrimestre actual** si:
- Su `added_at` cae en el rango de meses del cuatrimestre actual y año actual, O
- Tiene `cuatrimestre_override == cuatrimestre_actual`

Si no cumple ninguna → es **histórica**.

### Tabla de acciones

| Situación | → TOP_SET (B+/A/A+) | → B/C+/C | → D |
|-----------|---------------------|-----------|-----|
| Canción actual | Agrega a cuatri actual + MMG + Galería + like | Sale de MMG + Galería + unlike. **B y C+ se agregan al cuatri actual; C se elimina del cuatri** | Sale de cuatri + MMG + Galería + unlike |
| Canción histórica | Agrega a cuatri **actual** + MMG + Galería + like + pone override | Solo sale de MMG + Galería + unlike (cuatri histórico intocable) | Sale de cuatri actual si estaba + MMG + Galería + unlike (cuatri histórico intocable) |

### Playlists históricas = INTOCABLES
Las playlists de cuatrimestres pasados (ej. Perla cuando estamos en Miel) **nunca se modifican** al re-calificar. Solo se tocan MMG, Galería Anual, el cuatrimestre actual, y Me Gusta nativo.

### Backfill: catalogar los Me Gusta viejos
`POST /tracks/rate` acepta **`added_at`** opcional. Lo usa la cola de
`/backfill` (`GET /tracks/backfill/queue`) para fechar cada cancion con su
**primera escucha real** en vez de con hoy.

**Por que importa:** 1,520 de los 1,537 Me Gusta sin calificar son de antes de
2026. Fechados hoy entrarian todos a Latte 2026 y a la Galeria Anual — y encima
arriba de todo, porque el bloque de novedades los veria recien llegados —
ademas de arruinar la medicion de A+/A de latte 2026 (seccion 6b).

Dos acciones, y el default es el seguro:
- **Calificar** -> `soft=true` + `added_at` historico. Solo cataloga: no toca
  ninguna playlist.
- **A mi rotacion** -> `rate_track` normal. Como la cancion quedo fechada en su
  epoca, la logica de "historica que sube a TOP_SET" ya hace lo correcto:
  cuatrimestre actual + MMG + Galeria + like + override.

**OJO al tocar `rate_track`:** desde que existe `added_at`, una cancion **nueva**
tambien puede nacer historica. Por eso la logica usa la variable `efectivo`
(`old_track` o la fecha recien insertada) y no `old_track is None`. Con lo
segundo, una A+ fechada en 2021 no recibiria `cuatrimestre_override` y
`rebuild/anual` la sacaria de la Galeria donde se acaba de agregar.

### EMPAREJAMIENTO POR NOMBRE+ARTISTA (no solo por track_id)
**Spotify le da IDs DISTINTOS a la misma cancion** segun el album, el mercado o
la reedicion. El id del export de historial no siempre es el que hoy tiene esa
cancion en Me Gusta, asi que cruzar solo por `track_id` PIERDE reproducciones.

Medido con los datos reales: **17 canciones marcaban 0 escuchas habiendolas
escuchado** (LUCES DE COLORES decia 0 y tenia 19) y **884 salian subcontadas**;
en total se perdian **~12,000 reproducciones**. Lo detecto Angel comparando
contra stats.fm.

`listening_stats.match_key` guarda `utils.listening_key(name, artist)` y
`database.get_listening_for(tracks)` **SUMA todas las filas que comparten esa
clave**. Toda vista de lista usa esa funcion, nunca `get_listening_many`.

La normalizacion es **conservadora a proposito**: minusculas, acentos,
invisibles (el export trae U+2060) y puntuacion, y nada mas. Se probo truncar
en " - " o " (feat" y fusionaba `Punto G (Remix)` con `Punto G (feat. Darell)`,
que son canciones distintas. **No la hagas mas agresiva.**

`POST /tracks/listening/reindex` repuebla la clave sin re-correr el import.

**En la UI, `0` y "sin dato" NO son lo mismo** y confundirlos es peligroso: las
sin dato encabezaban la lista de limpieza, o sea eran las primeras candidatas a
borrar. Las colas devuelven `sin_datos` y la UI muestra `?`, no `0`.

### Limpieza de Me Gusta
`GET /tracks/cleanup/queue` — **TODOS** los Me Gusta con sus escuchas, sin
filtrar y ordenados de menos escuchada a mas. El frontend ordena y corta.

**EL UMBRAL LO PONE ANGEL, NO EL BACKEND, y hay una razon.** Aqui se afirmo
que "las menos escuchadas no existen" y **estaba mal medido**: se miro el
umbral 0-2 plays (34 canciones). Con la mediana de sus Me Gusta en **20**
escuchas, 5 SI es casi nada — hay **115** asi y **405** con 10 o menos (17%).
Angel tenia razon y lo dijo dos veces. Un umbral absoluto no sirve para juzgar
una distribucion que no se conoce: se le da la lista ordenada y el corta.

`GET /tracks/abandoned/queue?meses=&min_plays=` — la otra mitad del problema:
las que se escucharon mucho y llevan N meses sin sonar (metrica de recencia).
Sigue vivo, pero la UI ya no lo usa: `cleanup/queue` trae `meses_sin_oir` y el
frontend ordena por eso.

`POST /tracks/unlike` — la **unica accion destructiva de la app**. Nunca se
dispara sola: sale siempre de una seleccion explicita, la UI pide confirmacion,
y el tope son 200 por llamada. **No escribe ninguna calificacion a proposito**:
abandonada no es lo mismo que mala, y marcar estas canciones con un rating
seria poner en la DB un juicio que el usuario no hizo.

`POST /tracks/backfill/playlist?source=backfill|abandoned` — arma una playlist
REAL con las primeras N de la cola y la reproduce, para no ir cancion por
cancion. **Reutiliza siempre la misma playlist** (su id vive en `config`), asi
que reemplaza el contenido en vez de dejar una playlist nueva cada vez. Si la
borras desde Spotify, se recrea sola.

**OJO con el widget de Now Playing del sidebar:** califica con el flujo
completo y sin fecha, asi que usarlo mientras suena la cola de backfill meteria
la cancion al cuatrimestre actual. Por eso `/backfill` tiene su propio panel de
"sonando ahora" con los botones correctos.

### Modo soft
`POST /tracks/rate?soft=true` — guarda solo en DB, no toca Spotify. Se usa cuando el usuario califica desde la vista "Me Gusta" en Biblioteca (solo quiere registrar una nota, no distribuir).

## Me Gusta nativo vs playlist MMG

Son dos cosas distintas:
- **Me Gusta nativo** = corazón de Spotify (`current_user_saved_tracks`). Se maneja con `save_tracks`/`unsave_tracks`. Se sincroniza automáticamente con TOP_SET al calificar.
- **Playlist MMG** (`mis_me_gusta` en `config.PLAYLISTS_FIJAS`) = playlist propia llamada "Mis Me Gusta". Se maneja igual que Galería Anual (entra con TOP_SET, sale al bajar).

## Galería Anual

- Contiene **todas las canciones TOP_SET del año actual**, sin importar de qué cuatrimestre son.
- `POST /playlists/rebuild/anual` — reconstruye desde DB con filtro de año actual. Usar cuando haya inconsistencias.
- Al re-calificar, `rate_track` la mantiene automáticamente (agrega al subir a TOP_SET, quita al bajar).

## Flujo A+ Instantáneo

- Cutoff guardado en tabla `config` clave `aplus_cutoff`
- Se fija la **primera vez** que el usuario escanea y **nunca se mueve**
- `aplus_apply` acepta lista de IDs seleccionados por el usuario (no aplica todo automáticamente)

## Biblioteca (`useBiblioteca`, vistas de escritorio y móvil)

- Abre por defecto mostrando **todos los Me Gusta nativos de Spotify** (hasta 500, newest first)
- Calificar desde la vista Me Gusta usa modo **soft** (solo DB, sin distribución)
- Calificar desde cualquier otro chip (Perla, Miel, Latte, Galería, 3333) usa la lógica completa
- Sort "Recientes" en vistas de playlist usa `rated_at` (fecha de calificación en DB), no la fecha de Spotify

## Changelog

@CLAUDE_LOG.md

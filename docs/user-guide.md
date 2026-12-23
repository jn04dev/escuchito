# Escuchito User Guide / Guía de Usuario (1.0.0)

## English

### 1. Requirements and first setup

Escuchito 1.0.0 runs on Apple Silicon Macs with macOS 26.0 or later.

When you open Escuchito for the first time, setup walks you through:

1. **Consent:** Explains that recordings are processed locally, audio from new recordings is kept for 30 days by default (configurable in Settings), and speakers are labelled locally. Recording and importing stay blocked until consent is accepted.
2. **Source:** Choose an Omi pendant or the Mac's built-in microphone (you can switch at any time).
3. **Export folder:** Pick where exported transcripts are saved (default `~/Documents/Escuchito`).
4. **Models:** Download the local speech model (Parakeet Ultra Q8_0) and speaker models (Nemotron 3 Diarization, marked Recommended because it labels who spoke most accurately, pyannote segmentation 3.0 as its backup, and 3D-Speaker CAM++). Nothing downloads until you press Download and confirm the model's licence notice. If the same verified files already exist in `HF_HUB_CACHE` (`~/.cache/huggingface/hub`), Escuchito can reuse them read-only.

If you are upgrading from 0.2.10, Escuchito migrates your library automatically after taking a backup, preserves your paired pendant and settings, and shows a one-time 1.0.0 notice. You can remove obsolete 0.2.10 models in **Settings > Audio**.

### 2. Recording and importing audio

- **Sidebar record button and menu-bar panel:** Click the circular mark button at the bottom of the sidebar to start, pause, resume, add a timestamped marker, or finish a recording. You can also start and stop recordings from the Escuchito menu-bar panel (left-click the menu-bar icon). Closing the main window leaves Escuchito running in the menu bar; right-click the Escuchito menu-bar icon and choose **Quit** to exit completely.
- **Omi pendant:** Pair your pendant in **Settings > Pendant** while it is awake and disconnected from the phone app. Escuchito automatically pulls stored recordings when the pendant reconnects, shows sync status and storage warnings, and supports **Check pendant**, **Empty pendant**, nicknames, and checking a second recognised pendant without disturbing your paired device.
- **Import audio files:** Click **Import audio** at the bottom of the sidebar or drag and drop audio files onto the window. Imported files are transcribed into your library and follow the same audio retention rule as new recordings.

### 3. Library, day parts, and search

- **Logical days and day parts:** Recordings are grouped by day and split into **Morning**, **Afternoon**, **Evening**, and **Night** (defaults: 04:00, 12:00, 17:00, and 22:00, configurable in **Settings > Day parts**). A day runs from the start of Morning to the next Morning, so an early-hours recording (such as 01:30) stays under the previous evening's Night while showing its real clock time.
- **Calendar:** Click any shaded day in the left sidebar calendar to filter to that day.
- **Time provenance:** Every recording notes when it was recorded and imported, and whether the timestamp came from the Mac's clock or the pendant's clock (which can drift).
- **Search (`Cmd+F`, `Cmd+K`, or `/`):** Search understands dates ("yesterday", "last Tuesday", "November 2026", and Spanish equivalents), known people's names, and words across full transcripts. Understood parts appear as removable chips.
- **No-speech recordings:** Hidden by default; turn on **Show recordings with no speech** to inspect them.

### 4. Reading, listening, and summaries

Click any recording to open the reader:

- **Audio playback:** Recordings transcribed in 1.0.0 play as one seamless timeline with Play/Pause (`Space`), back/forward 15 seconds, scrubber, speed (`0.75x` to `2x`), click-any-line seek, and automatic highlight following. Pre-1.0.0 recordings without kept audio show a plain note.
- **Summaries:** Generated locally by Apple's on-device model (no extra download). If Apple's content filter blocks a passage or the whole recording, or if a summary is incomplete or unavailable, Escuchito flags the exact cause and offers **Retry**.
- **Rename and Retry:** Rename any recording inline from the reader header. If a part failed to transcribe, use **Retry** on that part.

### 5. Speakers, clips, and voice suggestions

- **Naming speakers:** Click a speaker chip in the reader or a card in **Voices to name** on the home screen. Press Play to hear a 5-second voice clip, type or pick a known name, merge two speakers, or move a single turn to another speaker. Every edit saves immediately, and **Undo** reverts your last speaker edit in the open recording. Use **Dismiss** on a queue card if you do not want to name that voice.
- **Voice suggestions (optional):** Off by default. Turn on **Suggest names for voices I have named** in **Settings > Speakers** to save local voiceprints of the people you name. When a new recording matches a saved voice, Escuchito shows "Sounds like <name>" with **Yes** and **Not them**. Saved voiceprints stay until you rename/un-name that speaker, delete the person, or press **Delete all saved voices** in Settings. Escuchito also keeps a voiceprint of each voice you have not named, so it can compare it with people you name later without hearing the audio again; it goes when you dismiss the voice, move its recording to the Trash, or press **Delete all saved voices**.
- **How well a voice is known:** A voiceprint needs 20 seconds of one person speaking alone and uses up to 60. Naming someone in several recordings helps more than one long clip: accuracy grows up to about 5 to 7 recordings, and the newest 20 count. **Settings > Speakers > People** shows each voice as new (1 or 2 recordings), growing (3 to 9) or mature (10 or more).
- **Auto-match (optional):** Off by default. **Auto-match voices I know well** names a voice by itself only when it is a very close match, clearly closer than to anyone else. A new voice is never named by itself; a mature one needs a slightly less close match than a growing one. Each shows **Auto-matched** with **Undo** and **Keep**.
- **Clustering sensitivity:** Adjust the speaker threshold (`0.70` to `1.10`, default `0.80`) in **Settings > Speakers**; it applies when the backup speaker model labels a recording (more than 8 voices, or the main model is not installed), from the next recording on.

### 6. Copying, exporting, and Deleted

- **Copy:** Select any text directly in the transcript and press `Cmd+C`, click a turn's copy icon, or press **Copy transcript** for the full conversation with speaker names.
- **Export:** Press **Export** in the reader (or select multiple recordings in Recent and click **Export**). Choose **Markdown** (full record with metadata, markers, and optional speaker names) or **Plain text** (reading copy with optional speaker names and timestamps). Exports are written atomically to your Export folder and never overwrite an existing file.
- **Deleted and Mac Trash:** Deleting moves recordings to **Deleted** (with an Undo toast). Open **Deleted** from the three-dots menu to restore recordings or press **Empty Deleted** to move their files to the Mac Trash. Automatic retention before Mac Trash is configured in **Settings > Files**.

### 7. Privacy and Health Check

All audio, transcripts, clips, and voiceprints remain strictly on your Mac. Escuchito opens no network listening sockets and sends nothing off device except model downloads you explicitly start. Open **Health Check** from the three-dots menu to inspect storage, permissions, microphone support, audio decoder, models, background services, and consent.

---

## Español

### 1. Requisitos y configuración inicial

Escuchito 1.0.0 funciona en Mac con Apple Silicon y macOS 26.0 o posterior.

Al abrir Escuchito por primera vez, la configuración te guía por:

1. **Consentimiento:** Explica que las grabaciones se procesan en local, que el audio nuevo se conserva 30 días por defecto (configurable en Ajustes) y que las voces se etiquetan en tu Mac. Grabar e importar permanecen bloqueados hasta aceptar el consentimiento.
2. **Fuente:** Elige un colgante Omi o el micrófono integrado del Mac (puedes cambiar en cualquier momento).
3. **Carpeta de exportación:** Elige dónde se guardan las transcripciones exportadas (por defecto `~/Documents/Escuchito`).
4. **Modelos:** Descarga el modelo de voz (Parakeet Ultra Q8_0) y los modelos de hablantes (Nemotron 3 Diarization, con la marca Recomendado porque indica con más precisión quién habló, pyannote segmentation 3.0 como respaldo y 3D-Speaker CAM++). Nada se descarga hasta que pulses Descargar y confirmes el aviso de licencia. Si los mismos archivos verificados ya están en `HF_HUB_CACHE` (`~/.cache/huggingface/hub`), Escuchito puede usarlos en modo solo lectura.

Si actualizas desde 0.2.10, Escuchito hace una copia de seguridad automática antes de migrar tu biblioteca, conserva tu colgante emparejado y tus ajustes, y muestra un aviso único de 1.0.0. Puedes eliminar los modelos obsoletos de 0.2.10 en **Ajustes > Audio**.

### 2. Grabar e importar audio

- **Botón de grabación y panel de barra de menús:** Pulsa la marca circular al pie de la barra lateral para iniciar, pausar, reanudar, añadir un marcador o finalizar una grabación. También puedes iniciar y detener grabaciones desde el panel de la barra de menús (clic izquierdo en el icono de Escuchito). Cerrar la ventana principal deja Escuchito activo en la barra de menús; haz clic derecho en el icono de la barra de menús y elige **Salir** para cerrar por completo.
- **Colgante Omi:** Empareja el colgante en **Ajustes > Colgante** mientras esté despierto y desconectado de la app del teléfono. Escuchito recoge automáticamente las grabaciones guardadas al reconectarse, muestra el estado de sincronización y avisos de almacenamiento, y ofrece **Revisar colgante**, **Vaciar colgante**, apodos y reconocimiento de un segundo colgante sin tocar el principal.
- **Importar archivos de audio:** Pulsa **Importar audio** en la barra lateral o arrastra archivos de audio a la ventana. Los archivos importados se transcriben a tu biblioteca y siguen la misma regla de retención de audio que las grabaciones nuevas.

### 3. Biblioteca, partes del día y búsqueda

- **Días lógicos y partes del día:** Las grabaciones se agrupan por día en **Mañana**, **Tarde**, **Atardecer** y **Noche** (por defecto 04:00, 12:00, 17:00 y 22:00, configurables en **Ajustes > Partes del día**). Cada día va desde el inicio de la Mañana hasta la siguiente Mañana, así que una grabación de madrugada (como 01:30) queda bajo la **Noche** del día anterior manteniendo su hora real.
- **Calendario:** Pulsa cualquier día sombreado en la barra lateral para filtrar ese día.
- **Origen de la hora:** Cada grabación indica cuándo se grabó y cuándo se importó, y si la hora proviene del reloj del Mac o del reloj del colgante (que puede desviarse).
- **Búsqueda (`Cmd+F`, `Cmd+K` o `/`):** Entiende fechas en español e inglés ("ayer", "el martes pasado", "noviembre 2026"), nombres de personas y palabras dentro de todas las transcripciones. Lo interpretado aparece como etiquetas que puedes quitar con un clic.
- **Grabaciones sin voz:** Ocultas por defecto; activa **Mostrar grabaciones sin voz** para verlas.

### 4. Lectura, reproducción y resúmenes

Pulsa una grabación para abrir el lector:

- **Reproducción de audio:** Las grabaciones transcritas en 1.0.0 se reproducen en una sola línea de tiempo con Reproducir/Pausar (`Espacio`), retroceder/avanzar 15 segundos, barra de progreso, velocidad (`0.75x` a `2x`), clic en cualquier línea y seguimiento automático. Las grabaciones anteriores a 1.0.0 sin audio conservado muestran una nota sencilla.
- **Resúmenes:** Generados en el dispositivo con el modelo integrado de Apple (sin descargas extra). Si el filtro de Apple bloquea un fragmento o la grabación completa, o si el resumen queda incompleto o no está disponible, Escuchito indica el motivo exacto y ofrece **Reintentar**.
- **Renombrar y Reintentar:** Renombra cualquier grabación desde el encabezado del lector y reintenta partes fallidas directamente en línea.

### 5. Hablantes, clips y sugerencias de voz

- **Nombrar hablantes:** Pulsa una etiqueta de hablante en el lector o una tarjeta en **Voces por nombrar** en la pantalla principal. Reproduce el clip de 5 segundos, escribe o elige un nombre, combina dos hablantes o mueve un turno. Cada cambio se guarda al instante y **Deshacer** revierte el último cambio en la grabación abierta. Usa **Descartar** si no quieres nombrar esa voz.
- **Sugerencias de voz (opcional):** Desactivadas por defecto. Activa **Sugerir nombres para las voces que he nombrado** en **Ajustes > Hablantes** para guardar huellas locales de las personas que nombras. Escuchito sugiere "Suena como <nombre>" con **Sí** y **No es**. Las huellas se conservan hasta que cambies o quites el nombre, elimines a la persona o pulses **Borrar todas las voces guardadas**. También guarda una huella de cada voz sin nombre, para compararla con las personas que nombres después sin volver a escuchar el audio; se borra cuando descartas la voz, mueves su grabación a la Papelera o pulsas **Borrar todas las voces guardadas**.
- **Cuánto se conoce una voz:** Una huella necesita 20 segundos de una persona hablando sola y usa hasta 60. Nombrar a alguien en varias grabaciones ayuda más que un clip largo: la precisión crece hasta unas 5 a 7 grabaciones, y cuentan las 20 más nuevas. **Ajustes > Hablantes > Personas** muestra cada voz como nueva (1 o 2 grabaciones), en crecimiento (3 a 9) o madura (10 o más).
- **Identificación automática (opcional):** Desactivada por defecto. **Identificar solas las voces que conozco bien** nombra una voz por sí sola solo cuando se parece muchísimo a una persona, claramente más que a cualquier otra. Una voz nueva nunca se nombra sola; una madura necesita un parecido un poco menor que una en crecimiento. Cada una muestra **Identificado automáticamente** con **Deshacer** y **Conservar**.
- **Umbral de agrupación:** Ajusta el umbral de hablantes (`0.70` a `1.10`, por defecto `0.80`) en **Ajustes > Hablantes**; se aplica cuando el modelo de respaldo señala una grabación (más de 8 voces, o el modelo principal no está instalado), desde la siguiente grabación.

### 6. Copiar, exportar y Eliminadas

- **Copiar:** Selecciona texto en la transcripción y pulsa `Cmd+C`, copia un turno individual o pulsa **Copiar transcripción** para copiar toda la conversación con nombres.
- **Exportar:** Pulsa **Exportar** en el lector (o selecciona varias grabaciones en Recientes). Elige **Markdown** (registro completo con metadatos, marcadores y nombres de hablantes opcionales) o **Texto plano** (copia de lectura con nombres y marcas de tiempo opcionales). Cada archivo se escribe de forma atómica en tu Carpeta de exportación sin sobrescribir archivos existentes.
- **Eliminadas y Papelera del Mac:** Eliminar mueve grabaciones a **Eliminadas** (con aviso para Deshacer). Abre **Eliminadas** desde el menú de tres puntos para restaurar o pulsar **Vaciar Eliminadas** y mover los archivos a la Papelera del Mac. El plazo automático antes de pasar a la Papelera del Mac se configura en **Ajustes > Archivos**.

### 7. Privacidad y Salud

Todo el audio, las transcripciones, los clips y las huellas de voz permanecen en tu Mac. Escuchito no abre sockets de red en escucha ni envía datos fuera del equipo, salvo las descargas de modelos que tú inicies. Abre **Salud** desde el menú de tres puntos para comprobar espacio libre, permisos, micrófono, decodificador, modelos, servicios y consentimiento.

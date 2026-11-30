# Kitsune Editor: edición asistida de Mitomaniacos (versión local)

Le pasas el mp3 del episodio sin editar y la herramienta **propone** qué quitar. Tú decides y después monta el episodio final. Nunca toca el audio original.

```
episodio.mp3 ──► 1. ANALIZAR ──► propuestas + transcripción + informe
                                        │
                            2. REVISAR (tú, en Excel o Audacity)
                                        │
                 3. MONTAR ◄────────────┘──► episodio_editado.mp3 (-16 LUFS)
```

**Qué detecta**

| Tipo | Qué es | Por defecto |
|---|---|---|
| silencio | Pausas de más de 1 s; las deja en 0,5 s | `sí` |
| retoma | La misma frase dicha dos veces; propone quitar la peor toma | `sí` si es casi idéntica, si no `revisar` |
| arranque en falso | «Los kitsune son… los kitsune son zorros» | `revisar` |
| tartamudeo | «el el» | `revisar` |
| muletilla | «eh», «em», «mmm» sueltos | `no` |
| orden en voz alta | Habéis dicho «corta», «repito», «esto fuera»… | `aviso` |
| tramo dudoso | La IA entiende mal el tramo: mala pronunciación, ruido o voces pisadas | `aviso` |
| saturación | El sonido distorsiona: puede que haya que regrabar | `aviso` |

Solo se cortan las filas que acaben con `sí`. Los `aviso` son para escuchar, no se cortan.

---

## 0. Instalación (una sola vez)

Instrucciones para **Windows**. En Mac, mira la nota al final de este apartado.

1. **Python 3.12.** Abre *Terminal* (o *PowerShell*) y escribe:
   ```
   winget install Python.Python.3.12
   ```
2. **FFmpeg** (el programa que lee y escribe audio):
   ```
   winget install Gyan.FFmpeg
   ```
   **Cierra la terminal y ábrela de nuevo** para que Windows encuentre los dos programas.
3. Descomprime la carpeta `kitsune-editor` donde quieras, por ejemplo en `Documentos\Mitomaniacos\kitsune-editor`.
4. Entra en esa carpeta e instala las librerías:
   ```
   cd "$HOME\Documents\Mitomaniacos\kitsune-editor"
   py -m pip install -r requirements.txt
   ```
5. Comprueba que todo está bien:
   ```
   ffmpeg -version
   py kitsune_editor.py --help
   ```

> **Mac:** `brew install python ffmpeg`, y luego `pip3 install -r requirements.txt`. Donde ponga `py`, escribe `python3`.

---

## 1. Analizar

**Primero, una prueba con 5 minutos** para ver cuánto tarda en tu ordenador:

```
py kitsune_editor.py analizar "C:\ruta\episodio1.mp3" --glosario glosario.txt --minutos 5
```

- La primera vez descarga el modelo de transcripción, alrededor de 1,5 GB. Solo pasa una vez.
- Sin tarjeta gráfica NVIDIA va despacio: en un portátil normal, un episodio puede tardar en procesarse un tiempo parecido a lo que dura, o más. Si se hace eterno, usa un modelo más ligero: `--modelo medium` o `--modelo small`. Son más rápidos pero se equivocan algo más.

Cuando la prueba salga bien, analiza el episodio completo (sin `--minutos`):

```
py kitsune_editor.py analizar "C:\ruta\episodio1.mp3" --glosario glosario.txt
```

Junto al mp3 se crea la carpeta **`episodio1_edicion`** con:

| Archivo | Para qué |
|---|---|
| `informe.md` | **Empieza por aquí:** resumen, minutos que se ahorran y lista de tramos para escuchar o regrabar |
| `propuestas.csv` | Todas las propuestas; se abre con Excel |
| `marcadores_audacity.txt` | Las mismas propuestas como etiquetas para Audacity |
| `transcripcion.txt` | Transcripción con marcas de tiempo |
| `subtitulos.srt` | Subtítulos del audio original |
| `transcripcion_palabras.json` | Datos internos (no lo borres) |

> **Truco:** si cambias algún ajuste y quieres repetir el análisis, añade `--reusar` y no volverá a transcribir: tarda segundos.

## 2. Revisar

Tienes dos formas de hacerlo; puedes combinarlas.

**A. En Excel.** Abre `propuestas.csv` y cambia la columna **aplicar** a `sí` o `no`. Toca solo esa columna y guarda en el mismo formato (CSV).

**B. En Audacity** (para escuchar cada propuesta):
1. Abre el mp3 original en Audacity.
2. *Archivo → Importar → Etiquetas…* y elige `marcadores_audacity.txt`.
3. Aparece una pista de etiquetas con cada propuesta (`P007 retoma [sí]`). Haz clic en una etiqueta para seleccionar ese tramo y pulsa espacio para escucharlo.
4. Apunta en el CSV lo que decidas.

> Si prefieres editar a mano en Audacity con las etiquetas como guía, también vale: en ese caso, salta el paso 3.

## 3. Montar

```
py kitsune_editor.py montar "C:\ruta\episodio1_edicion"
```

Genera:
- **`episodio1_editado.mp3`**: con los cortes aplicados, pequeños fundidos para que no se oigan clics y el volumen ajustado a −16 LUFS, el estándar de los podcasts.
- `transcripcion_editada.txt` y `subtitulos_editado.srt`: con los tiempos del episodio ya editado, útiles después para las notas del episodio y los clips.

Si no te gusta el resultado, cambia el CSV y vuelve a montar: el original no se toca nunca.

---

## Ajustes útiles

| Opción | Qué hace |
|---|---|
| `--modelo medium` | Modelo más ligero y rápido (por defecto: `large-v3-turbo`) |
| `--minutos 5` | Analiza solo los primeros N minutos |
| `--umbral-db -45` | Cambia el nivel a partir del cual algo cuenta como silencio. Si corta respiraciones o colas de palabras, bájalo (p. ej. `-50`); si no detecta silencios, súbelo (p. ej. `-40`) |
| `--cpu` | No usar la tarjeta gráfica (si da errores de CUDA/cuDNN) |
| `--reusar` | Repite el análisis sin volver a transcribir |
| `montar … --sin-normalizar` | No toca el volumen |
| `montar … --salida final.wav` | Saca un WAV en vez de un mp3 |

Para cambiar los valores de fondo (silencio mínimo, pausa que se deja, parecido mínimo para considerar retoma…), están al principio de `kitsune_editor.py`, en la sección «Ajustes por defecto».

## Limitaciones conocidas (versión 1)

- **Whisper tiende a "limpiar"** lo que oye: a veces no transcribe una repetición y entonces la herramienta no la detecta. Por eso el glosario y el texto inicial le piden una transcripción literal, pero conviene escuchar el resultado.
- **Una sola pista:** cada corte se lleva las dos voces. Si Paco dice «ajá» encima de una retoma tuya, también desaparece. Las zonas con voces pisadas suelen salir como «tramo dudoso».
- **Todavía no distingue quién habla.** Llegará con el DJI Mic Mini (cada voz en su canal) o añadiendo un modelo de diarización.
- La elección de la «peor toma» es una estimación (confianza de la transcripción, muletillas y saturación). Para eso está el paso de revisión.

## Próximas versiones (ideas)

1. Grabaciones en estéreo con el DJI Mic Mini: analizar cada voz por separado.
2. Un LLM que revise la transcripción: retomas más sutiles, datos mitológicos dudosos, capítulos y notas del episodio.
3. Versión web en kitsune-studio.eu con forma de onda y botones de aceptar o rechazar cada corte.

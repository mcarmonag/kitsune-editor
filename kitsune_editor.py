#!/usr/bin/env python3
"""
Kitsune Editor — edición asistida del podcast Mitomaniacos (versión local).

Dos pasos:
  1) analizar  -> transcribe el episodio y PROPONE cortes (silencios largos,
                  retomas, arranques en falso) y avisos (saturación, tramos
                  dudosos, órdenes dichas en voz alta). No toca el audio.
  2) montar    -> aplica solo los cortes marcados con "sí" en propuestas.csv
                  y genera el mp3 editado (con volumen normalizado a -16 LUFS).

Uso rápido:
  python kitsune_editor.py analizar episodio.mp3
  (revisar episodio_edicion/propuestas.csv o los marcadores en Audacity)
  python kitsune_editor.py montar episodio_edicion
"""

import argparse
import csv
import json
import re
import shutil
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

import numpy as np

# --------------------------------------------------------------------------
# Ajustes por defecto (se pueden cambiar con opciones de la línea de comandos)
# --------------------------------------------------------------------------
SILENCIO_MIN_S = 1.0        # silencios más largos que esto se proponen acortar
SILENCIO_DEJAR_S = 0.5      # lo que se deja de pausa tras acortar
VENTANA_S = 0.05            # resolución del análisis de volumen
FUNDIDO_S = 0.010           # fundido en cada corte para evitar "clics"
PAUSA_FRASE_S = 0.5         # una pausa mayor separa frases
SIMILITUD_RETOMA = 80       # 0-100: parecido mínimo entre dos frases para ser retoma
CONFIANZA_BAJA = 0.50       # probabilidad media por debajo de la cual se avisa
SATURACION = 32000          # muestras de 16 bits por encima de esto = saturación

PROMPT_BASE = (
    "Transcripción literal, con titubeos y repeticiones. "
    "Eh... bueno, pues, o sea, vamos a ver. Vale, repito: hoy en Mitomaniacos "
    "hablamos de mitos, dioses y criaturas. "
)

MULETILLAS_SIMPLES = {"eh", "em", "ehm", "mm", "mmm", "hmm", "um", "ah"}
MULETILLAS_CONTAR = ["eh", "em", "ehm", "mm", "mmm", "o sea", "en plan",
                     "bueno", "vale", "pues", "digamos"]
ORDENES = re.compile(
    r"\b(corta|cortamos|cortad|repito|lo repito|vuelvo a empezar|empiezo otra vez|"
    r"otra vez desde|esto lo quitamos|esto (se )?quita|esto fuera|quita esto|"
    r"lo vuelvo a decir|desde el principio)\b"
)
REPETICIONES_NORMALES = {"no", "si", "muy", "ya", "vale", "venga", "ja", "jaja", "bla"}


# --------------------------------------------------------------------------
# Utilidades
# --------------------------------------------------------------------------
def comprobar_ffmpeg():
    for prog in ("ffmpeg", "ffprobe"):
        if shutil.which(prog) is None:
            sys.exit(f"ERROR: no encuentro '{prog}'. Instálalo (ver README) y vuelve a probar.")


def info_audio(ruta):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=sample_rate,channels:format=duration",
         "-of", "json", str(ruta)],
        capture_output=True, text=True, check=True).stdout
    d = json.loads(out)
    st = d["streams"][0]
    return int(st["sample_rate"]), int(st["channels"]), float(d["format"]["duration"])


def hms(t, decimales=1):
    t = max(0.0, t)
    h, resto = divmod(t, 3600)
    m, s = divmod(resto, 60)
    if decimales == 0:
        return f"{int(h):02d}:{int(m):02d}:{int(s):02d}"
    return f"{int(h):02d}:{int(m):02d}:{s:0{3 + decimales}.{decimales}f}"


def srt_tiempo(t):
    ms = int(round(max(0.0, t) * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def normalizar(texto):
    texto = unicodedata.normalize("NFD", texto.lower())
    texto = "".join(c for c in texto if unicodedata.category(c) != "Mn")
    texto = re.sub(r"[^\w\s]", " ", texto)
    return re.sub(r"\s+", " ", texto).strip()


def leer_pcm(ruta, sr=None, mono=True):
    """Devuelve un proceso ffmpeg que emite PCM 16 bits por stdout."""
    cmd = ["ffmpeg", "-v", "error", "-i", str(ruta)]
    if mono:
        cmd += ["-ac", "1"]
    if sr:
        cmd += ["-ar", str(sr)]
    cmd += ["-f", "s16le", "-acodec", "pcm_s16le", "-"]
    return subprocess.Popen(cmd, stdout=subprocess.PIPE)


# --------------------------------------------------------------------------
# Paso 1a: volumen por ventanas (silencios y saturación)
# --------------------------------------------------------------------------
def analizar_volumen(ruta, sr):
    n_vent = max(1, int(sr * VENTANA_S))
    proc = leer_pcm(ruta)
    rms, picos = [], []
    resto = np.zeros(0, dtype=np.int16)
    while True:
        bruto = proc.stdout.read(n_vent * 2 * 200)
        if not bruto:
            break
        x = np.concatenate([resto, np.frombuffer(bruto, dtype=np.int16)])
        n = len(x) // n_vent
        bloques = x[: n * n_vent].reshape(n, n_vent).astype(np.float32)
        rms.append(np.sqrt(np.mean(bloques ** 2, axis=1)))
        picos.append(np.max(np.abs(bloques), axis=1))
        resto = x[n * n_vent:]
    proc.wait()
    rms = np.concatenate(rms) if rms else np.zeros(1)
    picos = np.concatenate(picos) if picos else np.zeros(1)
    db = 20 * np.log10(np.maximum(rms, 1.0) / 32768.0)
    return db, picos


def detectar_silencios(db, palabras, umbral_db=None):
    suelo = float(np.percentile(db, 10))
    umbral = umbral_db if umbral_db is not None else float(np.clip(suelo + 8, -60, -30))
    bajo = db < umbral
    propuestas = []
    i, n = 0, len(bajo)
    while i < n:
        if not bajo[i]:
            i += 1
            continue
        j = i
        while j < n and bajo[j]:
            j += 1
        ini, fin = i * VENTANA_S, j * VENTANA_S
        if fin - ini >= SILENCIO_MIN_S:
            c_ini, c_fin = ini + SILENCIO_DEJAR_S / 2, fin - SILENCIO_DEJAR_S / 2
            # Nunca cortar encima de una palabra transcrita
            centro = (c_ini + c_fin) / 2
            for w in palabras:
                if w["start"] < c_fin and w["end"] > c_ini:
                    if (w["start"] + w["end"]) / 2 < centro:
                        c_ini = max(c_ini, w["end"] + 0.05)
                    else:
                        c_fin = min(c_fin, w["start"] - 0.05)
            if c_fin - c_ini >= 0.3:
                propuestas.append({
                    "tipo": "silencio", "inicio": c_ini, "fin": c_fin, "aplicar": "sí",
                    "motivo": f"Silencio de {fin - ini:.1f} s; se deja una pausa de {SILENCIO_DEJAR_S} s",
                    "texto": ""})
        i = j
    return propuestas, umbral


def detectar_saturacion(picos):
    avisos = []
    idx = np.where(picos >= SATURACION)[0]
    if len(idx) == 0:
        return avisos
    grupo = [idx[0]]
    for k in idx[1:]:
        if (k - grupo[-1]) * VENTANA_S <= 1.0:
            grupo.append(k)
        else:
            avisos.append(grupo)
            grupo = [k]
    avisos.append(grupo)
    return [{"tipo": "saturación", "inicio": g[0] * VENTANA_S, "fin": (g[-1] + 1) * VENTANA_S,
             "aplicar": "aviso",
             "motivo": "El sonido se satura (distorsiona). Escuchar; si se nota, regrabar el tramo",
             "texto": ""} for g in avisos]


# --------------------------------------------------------------------------
# Paso 1b: transcripción
# --------------------------------------------------------------------------
def transcribir(ruta, modelo, glosario, duracion, solo_cpu=False):
    try:
        from faster_whisper import WhisperModel
        import ctranslate2
    except ImportError:
        sys.exit("ERROR: falta faster-whisper. Ejecuta: pip install -r requirements.txt")

    gpu = (not solo_cpu) and ctranslate2.get_cuda_device_count() > 0
    dispositivo, tipo = ("cuda", "float16") if gpu else ("cpu", "int8")
    print(f"  Cargando modelo '{modelo}' en {dispositivo.upper()} "
          "(la primera vez se descarga, puede tardar)...")
    try:
        m = WhisperModel(modelo, device=dispositivo, compute_type=tipo)
    except Exception as e:
        if dispositivo == "cpu":
            raise
        print(f"  No se pudo usar la tarjeta gráfica ({e}). Sigo con la CPU.")
        m = WhisperModel(modelo, device="cpu", compute_type="int8")

    prompt = PROMPT_BASE + (("Nombres: " + ", ".join(glosario) + ".") if glosario else "")
    segmentos, _ = m.transcribe(
        str(ruta), language="es", word_timestamps=True, beam_size=5,
        condition_on_previous_text=False, initial_prompt=prompt,
        vad_filter=True, vad_parameters={"min_silence_duration_ms": 700})

    palabras, t0 = [], time.time()
    for seg in segmentos:
        for w in seg.words or []:
            palabras.append({"word": w.word.strip(), "start": round(w.start, 3),
                             "end": round(w.end, 3), "prob": round(w.probability, 3)})
        pct = 100 * seg.end / duracion if duracion else 0
        print(f"\r  Transcribiendo... {pct:5.1f}%  ({hms(seg.end, 0)} / {hms(duracion, 0)}, "
              f"{time.time() - t0:.0f} s)", end="", flush=True)
    print()
    return palabras


# --------------------------------------------------------------------------
# Paso 1c: frases, retomas, arranques en falso, muletillas, órdenes
# --------------------------------------------------------------------------
def agrupar_frases(palabras):
    frases, actual = [], []
    for w in palabras:
        if actual and (w["start"] - actual[-1]["end"] > PAUSA_FRASE_S or len(actual) >= 30):
            frases.append(actual)
            actual = []
        actual.append(w)
        if re.search(r"[.?!…]$", w["word"]):
            frases.append(actual)
            actual = []
    if actual:
        frases.append(actual)
    return [{"palabras": f, "inicio": f[0]["start"], "fin": f[-1]["end"],
             "texto": " ".join(w["word"] for w in f),
             "norm": normalizar(" ".join(w["word"] for w in f)),
             "prob": float(np.mean([w["prob"] for w in f]))} for f in frases]


def calidad_toma(frase, picos):
    ini, fin = int(frase["inicio"] / VENTANA_S), int(frase["fin"] / VENTANA_S) + 1
    sat = float(np.mean(picos[ini:fin] >= SATURACION)) if fin > ini else 0.0
    mulet = sum(1 for t in frase["norm"].split() if t in MULETILLAS_SIMPLES)
    return frase["prob"] - 0.05 * mulet - 0.5 * sat


def detectar_retomas(frases, picos):
    from rapidfuzz import fuzz
    propuestas = []
    for i, a in enumerate(frases):
        if len(a["norm"].split()) < 3:
            continue
        for j in range(i + 1, min(i + 4, len(frases))):
            b = frases[j]
            if b["inicio"] - a["fin"] > 30 or len(b["norm"].split()) < 3:
                continue
            na, nb = a["norm"], b["norm"]
            sim = fuzz.ratio(na, nb)
            parcial = fuzz.partial_ratio(na, nb) if len(na) <= len(nb) else 0
            # A incompleta: A coincide con el principio de B
            incompleta = (parcial >= 90 and len(na) < 0.8 * len(nb)
                          and nb.startswith(" ".join(na.split()[:2])))
            if sim < SIMILITUD_RETOMA and not incompleta:
                continue
            hueco = b["inicio"] - a["fin"]
            if incompleta:
                quitar, ini, fin = "primera", a["inicio"], (b["inicio"] if hueco < 5 else a["fin"])
                motivo = "Arranque incompleto; se repite completo justo después"
                seguro = True
            else:
                qa, qb = calidad_toma(a, picos), calidad_toma(b, picos)
                if qb > qa - 0.03:
                    quitar, ini, fin = "primera", a["inicio"], (b["inicio"] if hueco < 5 else a["fin"])
                else:
                    quitar, ini, fin = "segunda", (a["fin"] if hueco < 5 else b["inicio"]), b["fin"]
                motivo = (f"Retoma (parecido {sim:.0f}%). Se propone quitar la {quitar} toma "
                          f"(calidad {qa:.2f} vs {qb:.2f})")
                seguro = sim >= 90 and hueco < 5
            propuestas.append({
                "tipo": "retoma", "inicio": ini, "fin": fin,
                "aplicar": "sí" if seguro else "revisar", "motivo": motivo,
                "texto": f"1ª: «{a['texto']}» | 2ª: «{b['texto']}»"})
            break
    return propuestas


def detectar_arranques(palabras):
    """Repeticiones de 2-6 palabras muy seguidas: 'los kitsune son, los kitsune son zorros'."""
    propuestas, norm = [], [normalizar(w["word"]) for w in palabras]
    i, n = 0, len(palabras)
    while i < n:
        hallado = False
        for k in range(i + 1, min(i + 10, n)):
            if norm[k] != norm[i] or not norm[i]:
                continue
            largo = 0
            while k + largo < n and i + largo < k and norm[i + largo] == norm[k + largo]:
                largo += 1
            if palabras[k]["start"] - palabras[i]["start"] > 8:
                break
            if largo >= 2 and largo == k - i or (largo >= 3):
                txt = " ".join(w["word"] for w in palabras[i:k + largo])
                propuestas.append({
                    "tipo": "arranque en falso", "inicio": palabras[i]["start"],
                    "fin": palabras[k]["start"], "aplicar": "revisar",
                    "motivo": "Se empieza la frase y se vuelve a empezar",
                    "texto": txt})
                i, hallado = k, True
                break
            if largo == 1 and k == i + 1 and norm[i] not in REPETICIONES_NORMALES \
                    and palabras[k]["start"] - palabras[i]["end"] < 0.6:
                propuestas.append({
                    "tipo": "tartamudeo", "inicio": palabras[i]["start"],
                    "fin": palabras[k]["start"], "aplicar": "revisar",
                    "motivo": "Palabra repetida seguida", "texto": f"{palabras[i]['word']} {palabras[k]['word']}"})
                i, hallado = k, True
                break
        if not hallado:
            i += 1
    return propuestas


def detectar_muletillas(palabras):
    propuestas = []
    for idx, w in enumerate(palabras):
        if normalizar(w["word"]) in MULETILLAS_SIMPLES:
            antes = w["start"] - palabras[idx - 1]["end"] if idx > 0 else 1
            despues = palabras[idx + 1]["start"] - w["end"] if idx + 1 < len(palabras) else 1
            if antes >= 0.1 and despues >= 0.1:
                propuestas.append({
                    "tipo": "muletilla", "inicio": w["start"], "fin": w["end"], "aplicar": "no",
                    "motivo": "Muletilla aislada (cámbialo a 'sí' si quieres quitarla)",
                    "texto": w["word"]})
    return propuestas


def contar_muletillas(frases):
    texto = " " + " ".join(f["norm"] for f in frases) + " "
    return {m: texto.count(f" {m} ") for m in MULETILLAS_CONTAR if texto.count(f" {m} ")}


def detectar_avisos_frases(frases):
    avisos = []
    for f in frases:
        orden = ORDENES.search(f["norm"])
        if orden:
            avisos.append({"tipo": "orden en voz alta", "inicio": f["inicio"], "fin": f["fin"],
                           "aplicar": "aviso",
                           "motivo": f"Se ha dicho «{orden.group(0)}»: comprobar que el corte está bien hecho",
                           "texto": f["texto"]})
        if f["prob"] < CONFIANZA_BAJA and f["fin"] - f["inicio"] >= 1.5:
            avisos.append({"tipo": "tramo dudoso", "inicio": f["inicio"], "fin": f["fin"],
                           "aplicar": "aviso",
                           "motivo": f"La IA no entiende bien este tramo (confianza {f['prob']:.2f}): "
                                     "posible mala pronunciación, ruido o voces pisadas. Escuchar",
                           "texto": f["texto"]})
    return avisos


def quitar_solapes(propuestas):
    """Si dos propuestas de corte se solapan mucho, se queda la primera (más fiable)."""
    finales = []
    for p in propuestas:
        if p["aplicar"] == "aviso":
            finales.append(p)
            continue
        duplicada = False
        for q in finales:
            if q["aplicar"] == "aviso":
                continue
            solape = min(p["fin"], q["fin"]) - max(p["inicio"], q["inicio"])
            if solape > 0.5 * min(p["fin"] - p["inicio"], q["fin"] - q["inicio"]):
                duplicada = True
                break
        if not duplicada:
            finales.append(p)
    return finales


# --------------------------------------------------------------------------
# Salidas
# --------------------------------------------------------------------------
def escribir_salidas(carpeta, audio, duracion, frases, propuestas, muletillas, umbral):
    carpeta.mkdir(parents=True, exist_ok=True)

    with open(carpeta / "transcripcion.txt", "w", encoding="utf-8") as f:
        for fr in frases:
            f.write(f"[{hms(fr['inicio'], 0)}] {fr['texto']}\n")

    with open(carpeta / "subtitulos.srt", "w", encoding="utf-8") as f:
        for k, fr in enumerate(frases, 1):
            f.write(f"{k}\n{srt_tiempo(fr['inicio'])} --> {srt_tiempo(fr['fin'])}\n{fr['texto']}\n\n")

    with open(carpeta / "propuestas.json", "w", encoding="utf-8") as f:
        json.dump({"audio": str(Path(audio).resolve()), "duracion": duracion,
                   "propuestas": propuestas}, f, ensure_ascii=False, indent=1)

    # CSV pensado para Excel en español: separador ';' y UTF-8 con BOM
    with open(carpeta / "propuestas.csv", "w", encoding="utf-8-sig", newline="") as f:
        wr = csv.writer(f, delimiter=";")
        wr.writerow(["id", "aplicar", "tipo", "inicio", "fin", "segundos", "motivo", "texto"])
        for p in propuestas:
            wr.writerow([p["id"], p["aplicar"], p["tipo"], hms(p["inicio"]), hms(p["fin"]),
                         f"{p['fin'] - p['inicio']:.1f}".replace(".", ","), p["motivo"], p["texto"]])

    with open(carpeta / "marcadores_audacity.txt", "w", encoding="utf-8") as f:
        for p in propuestas:
            f.write(f"{p['inicio']:.3f}\t{p['fin']:.3f}\t{p['id']} {p['tipo']} [{p['aplicar']}]\n")

    # Informe
    por_tipo = {}
    for p in propuestas:
        por_tipo.setdefault(p["tipo"], []).append(p)
    ahorro = sum(p["fin"] - p["inicio"] for p in propuestas if p["aplicar"] == "sí")
    ahorro_rev = sum(p["fin"] - p["inicio"] for p in propuestas if p["aplicar"] == "revisar")
    lineas = [
        f"# Informe de edición — {Path(audio).name}", "",
        f"- Duración original: **{hms(duracion, 0)}**",
        f"- Si aplicas solo los cortes marcados «sí»: **{hms(duracion - ahorro, 0)}** "
        f"(se quitan {ahorro / 60:.1f} min)",
        f"- Si además aceptas los «revisar»: {hms(duracion - ahorro - ahorro_rev, 0)}",
        f"- Umbral de silencio usado: {umbral:.0f} dBFS", "",
        "## Propuestas por tipo", "",
        "| Tipo | Cuántas | «sí» | «revisar» | «no» | Avisos |", "|---|---|---|---|---|---|"]
    for tipo, ps in por_tipo.items():
        c = lambda v: sum(1 for p in ps if p["aplicar"] == v)
        lineas.append(f"| {tipo} | {len(ps)} | {c('sí')} | {c('revisar')} | {c('no')} | {c('aviso')} |")
    lineas += ["", "## Escuchar o regrabar", ""]
    avisos = [p for p in propuestas if p["aplicar"] == "aviso"]
    if avisos:
        for p in avisos:
            lineas.append(f"- **{hms(p['inicio'], 0)}** ({p['id']}, {p['tipo']}): {p['motivo']}"
                          + (f" — «{p['texto'][:90]}»" if p["texto"] else ""))
    else:
        lineas.append("- Nada destacable.")
    lineas += ["", "## Muletillas más frecuentes", ""]
    lineas += [f"- «{m}»: {n}" for m, n in sorted(muletillas.items(), key=lambda x: -x[1])] or ["- Ninguna"]
    lineas += ["", "## Siguiente paso", "",
               "1. Abre `propuestas.csv` y cambia la columna **aplicar** a `sí` o `no` en cada fila "
               "(las de `revisar` y `aviso` no se aplican si no las cambias a `sí`).",
               "2. O bien importa `marcadores_audacity.txt` en Audacity para escuchar cada propuesta.",
               "3. Ejecuta: `python kitsune_editor.py montar <esta carpeta>`"]
    (carpeta / "informe.md").write_text("\n".join(lineas) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------
# Comando: analizar
# --------------------------------------------------------------------------
def cmd_analizar(a):
    comprobar_ffmpeg()
    audio = Path(a.audio)
    if not audio.exists():
        sys.exit(f"ERROR: no existe {audio}")
    carpeta = Path(a.salida) if a.salida else audio.with_name(audio.stem + "_edicion")
    carpeta.mkdir(parents=True, exist_ok=True)

    if a.minutos:
        recorte = carpeta / f"{audio.stem}_primeros_{a.minutos}min.wav"
        print(f"→ Recortando los primeros {a.minutos} minutos para una prueba rápida...")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(audio), "-t", str(a.minutos * 60),
                        str(recorte)], check=True)
        audio = recorte

    sr, ch, duracion = info_audio(audio)
    print(f"→ Audio: {audio.name} · {hms(duracion, 0)} · {sr} Hz · {ch} canal(es)")

    glosario = []
    if a.glosario:
        glosario = [l.strip() for l in Path(a.glosario).read_text(encoding="utf-8").splitlines()
                    if l.strip() and not l.startswith("#")]

    json_palabras = carpeta / "transcripcion_palabras.json"
    if a.reusar and json_palabras.exists():
        print("→ Reutilizando la transcripción ya hecha (transcripcion_palabras.json)")
        palabras = json.loads(json_palabras.read_text(encoding="utf-8"))["palabras"]
    else:
        print("→ 1/3 Transcribiendo con Whisper")
        palabras = transcribir(audio, a.modelo, glosario, duracion, a.cpu)
        json_palabras.write_text(json.dumps({"modelo": a.modelo, "palabras": palabras},
                                            ensure_ascii=False), encoding="utf-8")

    print("→ 2/3 Analizando volumen (silencios y saturación)")
    db, picos = analizar_volumen(audio, sr)

    print("→ 3/3 Buscando retomas, arranques en falso y tramos dudosos")
    frases = agrupar_frases(palabras)
    silencios, umbral = detectar_silencios(db, palabras, a.umbral_db)
    propuestas = (detectar_retomas(frases, picos) + detectar_arranques(palabras)
                  + silencios + detectar_muletillas(palabras)
                  + detectar_saturacion(picos) + detectar_avisos_frases(frases))
    propuestas = quitar_solapes(propuestas)
    propuestas.sort(key=lambda p: p["inicio"])
    for k, p in enumerate(propuestas, 1):
        p["id"] = f"P{k:03d}"
        p["inicio"], p["fin"] = round(p["inicio"], 3), round(p["fin"], 3)

    escribir_salidas(carpeta, audio, duracion, frases, propuestas, contar_muletillas(frases), umbral)
    n = lambda v: sum(1 for p in propuestas if p["aplicar"] == v)
    print(f"\n✓ Listo. {len(propuestas)} propuestas: {n('sí')} «sí», {n('revisar')} «revisar», "
          f"{n('no')} «no», {n('aviso')} avisos.")
    print(f"  Resultados en: {carpeta}")
    print(f"  Empieza por {carpeta / 'informe.md'}")


# --------------------------------------------------------------------------
# Comando: montar
# --------------------------------------------------------------------------
def leer_decisiones(carpeta):
    datos = json.loads((carpeta / "propuestas.json").read_text(encoding="utf-8"))
    decision = {}
    ruta_csv = carpeta / "propuestas.csv"
    if ruta_csv.exists():
        texto = ruta_csv.read_text(encoding="utf-8-sig")
        sep = ";" if texto.count(";") >= texto.count(",") else ","
        for fila in csv.DictReader(texto.splitlines(), delimiter=sep):
            decision[fila["id"].strip()] = fila["aplicar"].strip().lower()
    cortes = []
    for p in datos["propuestas"]:
        valor = decision.get(p["id"], p["aplicar"]).lower()
        if valor in {"sí", "si", "s", "x", "yes", "y", "1"}:
            cortes.append((p["inicio"], p["fin"], p["id"]))
    return datos, sorted(cortes)


def fusionar(cortes):
    res = []
    for ini, fin, _ in cortes:
        if res and ini <= res[-1][1]:
            res[-1][1] = max(res[-1][1], fin)
        else:
            res.append([ini, fin])
    return res


def mapear_tiempo(t, cortes):
    """Tiempo en el audio original -> tiempo en el editado (None si cae en un corte)."""
    quitado = 0.0
    for ini, fin in cortes:
        if t >= fin:
            quitado += fin - ini
        elif t > ini:
            return None
        else:
            break
    return t - quitado


def cmd_montar(a):
    comprobar_ffmpeg()
    carpeta = Path(a.carpeta)
    if not (carpeta / "propuestas.json").exists():
        sys.exit(f"ERROR: {carpeta} no tiene propuestas.json. ¿Has ejecutado antes 'analizar'?")
    datos, cortes_id = leer_decisiones(carpeta)
    audio = Path(a.audio) if a.audio else Path(datos["audio"])
    if not audio.exists():
        sys.exit(f"ERROR: no encuentro el audio original {audio}. Indícalo con --audio")
    cortes = fusionar(cortes_id)
    sr, ch, duracion = info_audio(audio)
    quitado = sum(f - i for i, f in cortes)
    print(f"→ Aplicando {len(cortes_id)} cortes ({quitado / 60:.1f} min) a {audio.name}")

    salida = Path(a.salida) if a.salida else carpeta / f"{audio.stem}_editado.mp3"
    filtros = [] if a.sin_normalizar else ["-af", f"loudnorm=I=-16:TP=-1.5:LRA=11,aresample={sr}"]
    codec = ["-c:a", "libmp3lame", "-b:a", "192k"] if salida.suffix.lower() == ".mp3" else []
    enc = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "s16le", "-ar", str(sr), "-ac", str(ch),
                            "-i", "-", *filtros, *codec, str(salida)], stdin=subprocess.PIPE)
    dec = leer_pcm(audio, mono=False)

    fundido = max(1, int(FUNDIDO_S * sr))
    cortes_m = [(int(i * sr), int(f * sr)) for i, f in cortes]
    pos, bloque = 0, sr * ch * 2  # 1 segundo
    while True:
        bruto = dec.stdout.read(bloque)
        if not bruto:
            break
        x = np.frombuffer(bruto, dtype=np.int16)
        x = x[: len(x) // ch * ch].reshape(-1, ch).astype(np.float32)
        n = len(x)
        idx = np.arange(pos, pos + n)
        mantener = np.ones(n, dtype=bool)
        ganancia = np.ones(n, dtype=np.float32)
        for ci, cf in cortes_m:
            if cf + fundido < pos or ci - fundido > pos + n:
                continue
            mantener &= ~((idx >= ci) & (idx < cf))
            zona = (idx >= ci - fundido) & (idx < ci)              # fundido de salida
            ganancia[zona] = np.minimum(ganancia[zona], (ci - idx[zona]) / fundido)
            zona = (idx >= cf) & (idx < cf + fundido)              # fundido de entrada
            ganancia[zona] = np.minimum(ganancia[zona], (idx[zona] - cf + 1) / fundido)
        y = (x * ganancia[:, None])[mantener]
        enc.stdin.write(np.clip(y, -32768, 32767).astype(np.int16).tobytes())
        pos += n
        if (pos // sr) % 10 == 0:
            print(f"\r  Montando... {min(100, 100 * pos / (sr * duracion)):5.1f}%", end="", flush=True)
    dec.wait()
    enc.stdin.close()
    enc.wait()
    print()

    # Transcripción y subtítulos con los tiempos del audio editado
    json_palabras = carpeta / "transcripcion_palabras.json"
    if json_palabras.exists():
        palabras = json.loads(json_palabras.read_text(encoding="utf-8"))["palabras"]
        quedan = []
        for w in palabras:
            s, e = mapear_tiempo(w["start"], cortes), mapear_tiempo(w["end"], cortes)
            if s is not None and e is not None:
                quedan.append({**w, "start": s, "end": e})
        frases = agrupar_frases(quedan)
        with open(carpeta / "transcripcion_editada.txt", "w", encoding="utf-8") as f:
            for fr in frases:
                f.write(f"[{hms(fr['inicio'], 0)}] {fr['texto']}\n")
        with open(carpeta / "subtitulos_editado.srt", "w", encoding="utf-8") as f:
            for k, fr in enumerate(frases, 1):
                f.write(f"{k}\n{srt_tiempo(fr['inicio'])} --> {srt_tiempo(fr['fin'])}\n{fr['texto']}\n\n")

    print(f"✓ Episodio editado: {salida}")
    print(f"  Duración: {hms(duracion, 0)} → {hms(duracion - quitado, 0)}")


# --------------------------------------------------------------------------
def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="Kitsune Editor: edición asistida de podcast")
    sub = ap.add_subparsers(dest="comando", required=True)

    p = sub.add_parser("analizar", help="Transcribe y propone cortes (no modifica el audio)")
    p.add_argument("audio", help="mp3/wav del episodio sin editar")
    p.add_argument("--modelo", default="large-v3-turbo",
                   help="Modelo de Whisper: large-v3-turbo (defecto), medium, small...")
    p.add_argument("--glosario", help="Fichero .txt con nombres propios, uno por línea")
    p.add_argument("--minutos", type=int, help="Analizar solo los primeros N minutos (para probar)")
    p.add_argument("--salida", help="Carpeta de resultados (por defecto <episodio>_edicion)")
    p.add_argument("--umbral-db", type=float, help="Umbral de silencio en dBFS (por defecto, automático)")
    p.add_argument("--cpu", action="store_true",
                   help="No usar la tarjeta gráfica aunque la haya (si da errores de CUDA/cuDNN)")
    p.add_argument("--reusar", action="store_true",
                   help="Reutilizar la transcripción ya hecha (para repetir el análisis rápido)")
    p.set_defaults(func=cmd_analizar)

    m = sub.add_parser("montar", help="Aplica los cortes aceptados y genera el mp3 editado")
    m.add_argument("carpeta", help="Carpeta <episodio>_edicion creada por 'analizar'")
    m.add_argument("--audio", help="Audio original (si lo has movido de sitio)")
    m.add_argument("--salida", help="Fichero de salida (.mp3 o .wav)")
    m.add_argument("--sin-normalizar", action="store_true", help="No ajustar el volumen a -16 LUFS")
    m.set_defaults(func=cmd_montar)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()

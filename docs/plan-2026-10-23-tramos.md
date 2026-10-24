# Plan: transcribir por tramos durante la reunión

Pedido del 23/10: hoy la transcripción arranca recién al detener. La idea es que vaya
transcribiendo de 5 en 5 minutos mientras se graba, y que al detener quede solo el último tramo.

## Cuánto se gana, con números

Hoy (`_do_transcription`) al detener se hace todo de una: AEC de la reunión entera, Whisper de
los dos canales en trozos de 10 min (`CHUNK_SECS`) y después `drop_echo`, `name_speakers` y el
acta. La reunión de 24 min del 23/10, 17:30:

| Paso | Hoy | Por tramos |
|---|---|---|
| AEC | 18,8 s | ~4 s (solo el último tramo) |
| Whisper, 2 canales en paralelo | ~70 s | ~10-15 s (≤ 5 min de audio) |
| Transcripción lista | **92 s** después de detener | **~20 s**, y no crece con la reunión |
| Acta | 50 s - 3 min (Gemini) | igual |

En una reunión de 1 h 45, la transcripción pasaría de varios minutos a unos 20 s. **El acta no
se acelera**: Gemini la hace de un solo request con la reunión entera, y eso no se puede
adelantar sin trocearla, y trocear es justo lo que la empeora (probado el 09/10 con gpt-oss).
Después de este cambio, el acta es
casi toda la espera.

## Lo que ya existe y se reutiliza

- **`LiveTranscript`** (5.5, preguntas en vivo) ya lee la cola de los `.wav` mientras se escriben
  (`wav_tail`) y sube a Whisper solo lo nuevo. Le falta el AEC, la persistencia y que lo que
  transcribe se use en la transcripción final: hoy se tira al detener y se sube todo de nuevo.
- **`transcribe_channel`** ya acepta trozos sueltos con su `base` de tiempo, y salta los mudos
  (`tramo_mudo`).
- **`aec_mic`** ya procesa en trozos con `carry`. Solo hay que sacar su estado a un objeto.
- La pausa no escribe en los `.wav`: los tramos se cuentan en **muestras del archivo**, no en
  minutos de reloj, así que la pausa no afecta.

## Pasos

### T1. AEC en streaming

Sacar el estado de `aec_mic` (`EchoCanceller`, `skip`, `carry`) a una clase `Aec` con
`feed(mic, loop) -> limpio` y `flush()`. `aec_mic` queda como un bucle sobre ella, con la misma
salida. El canal `micaec` se escribe por tramos, en modo de anexar.

**Check:** con audio sintético (tono en el loop + copia atrasada en el micro), `aec_mic` de una
vez y `Aec` alimentado de a 5 min dan el mismo archivo, muestra por muestra.

### T2. `Tramos`: lo que se transcribe mientras se graba

`LiveTranscript` pasa a ser `Tramos`, con un hilo propio que despierta cada 30 s:

1. Si **los dos** canales tienen `pos + TRAMO_SECS` (300 s) de muestras escritas, lee ese rango
   de los dos. Los canales pueden diferir unos segundos (deriva, cambio de dispositivo), y se
   toma lo que ambos ya tienen.
2. **Corta en un silencio.** En los últimos 15 s del tramo busca la ventana de 0,5 s con menos RMS
   (en la mezcla) y corta ahí. Así Whisper no recibe una palabra partida. Hoy los cortes de
   10 min son duros: esto también los mejora.
3. AEC del tramo (T1) → `micaec` anexado.
4. Whisper del micro limpio y del loopback (`transcribe_channel` con `base = pos / SR`), uno
   tras otro: durante la reunión no hay apuro, y así son 2 requests cada 5 min y no 4 de golpe.
5. Guarda los segmentos y `pos` en `notas/.app/_<sid>_tramos.json` (el guion bajo lo deja fuera
   de la biblioteca, igual que los canales). Escribe con `os.replace` desde un temporal.
6. **Si falla** (sin red, 429, 5xx), no avanza `pos` y lo reintenta en el próximo despertar. Nunca
   toca la grabación, y el log dice `tramo <n>: <error>` una sola vez por tramo.

Solo con la key de Groq y si `label_speakers` está prendido. Con hablantes mezclados, el tramo
se mezcla igual que hoy y no se sube por separado.

### T3. Al detener: solo lo que falta

`_do_transcription` mira si hay `_<sid>_tramos.json`:

- **Sí:** AEC y Whisper solo desde `pos` hasta el final. Si el proceso es otro (reintento desde la
  ventana) o el `Aec` se perdió, arranca un `EchoCanceller` nuevo en `pos`: converge en ~1 s, y
  eso es lo único que se pierde.
- **No, o el JSON no se puede leer:** el camino de hoy, entero. Los canales siguen siendo la
  fuente de verdad.

Después todo sigue igual sobre la lista completa: `drop_echo`, `name_speakers`, turnos, acta. Si
al final un canal salió **mudo** (`mic_silent`/`loop_silent`), se tiran sus segmentos de los
tramos, como hoy se salta el canal.

`_tramos.json` se borra junto con los canales (`cerrar_audio`, `delete_session`). En modo
diagnóstico se renombra a `<sid>_tramos.json`, como los `.wav`.

### T4. Preguntas en vivo con lo ya transcrito

`live_question` usa los segmentos de `Tramos` más la cola desde `pos`. Ya no sube los últimos
10 min aparte: hoy cada pregunta gastaba cuota de audio que después se volvía a gastar.

### T5. Check en el selftest

Canales sintéticos de 12 min y un Whisper falso que devuelve un segmento por tramo. Comprobar:

- `Tramos` cada 5 min + lo que falta al detener da **los mismos segmentos y tiempos** que el
  camino entero.
- Un tramo que falla una vez se reintenta, y `pos` no avanza mientras tanto.
- Un `_tramos.json` roto cae al camino entero.
- La pausa (canales sin escribir 1 min) no corre los tiempos.

## Riesgos y cuentas

- **Red durante la llamada:** cada tramo son 2 × 9,6 MB (WAV de 16 kHz y 16 bits): ~0,5 Mbps de
  subida promedio, en ráfagas. En una conexión floja puede pegarle al video de la reunión. Si
  pasa, subir **FLAC** (Groq lo acepta; la mitad de tamaño). Es una dependencia nueva
  (`soundfile`) y no se hace hasta verlo pasar.
- **Cuota de Whisper:** es el mismo audio total, solo repartido; incluso ayuda, porque una hora
  no cae toda junta contra el límite por hora. Los tramos mudos no se suben (`tramo_mudo`).
- **Requests:** el doble que con trozos de 10 min (2 cada 5 min). El límite por minuto ni se
  acerca.
- **CPU:** el AEC de 5 min tarda ~4 s, en el hilo del tramo. El widget no lo nota.
- **Bordes de tramo:** el corte en silencio (T2.2) los cubre casi siempre. Si alguien habla
  15 s seguidos sin pausa justo en el borde, se corta duro, como hoy.

## Lo que no se hace

- **Adelantar el acta:** ver arriba. Con Groq como relevo sí se podrían resumir los tramos sobre
  la marcha, pero Groq es solo el plan B y su acta por tramos es peor. No vale la complejidad.
- **Mostrar la transcripción en vivo en la ventana:** se puede encima de T2, pero nadie lo pidió.

## Orden

T1 → T2 → T3 → T5 en un commit, y T4 aparte. Probar con `run.bat` en una reunión real de más de
10 min: en el log tienen que salir `tramo 1`, `tramo 2`… durante la grabación, y al detener
`whisper … desde N min` solo para el último tramo.

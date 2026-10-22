"""Mide el eco de una reunión sobre el par de canales que deja el modo diagnóstico
(plan-2026-10-22, E3). No entra en la app: se corre a mano.

    .venv\\Scripts\\python tools\\eco.py notas\\.app\\<sesión>_mic.wav notas\\.app\\<sesión>_loop.wav

1. Retardo: cuántos ms llega el micro después del loopback (negativo = antes), y si hay un pico
   de 200 a 800 ms del otro lado (la voz propia que vuelve por la sala).
2. AEC3 con aec_mic, igual que la app: escribe <micro>_aec.wav y dice cuánto tardó.
3. Eco % y aporte % de drop_echo, con el micro crudo y con el limpio. Sube a Groq el micro dos
   veces y el loopback una (--sin-groq se lo salta).
"""
import os, sys, time, argparse
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import takemynotes as t  # noqa: E402

BLOQUE = t.SR // 100      # 10 ms
MAX = 100                 # ±1 s en bloques


def envolvente(path):
    """RMS por bloques de 10 ms, de a trozos (una hora en float32 no entra cómoda)."""
    out = []
    for x in t.wav_chunks([path]):
        n = len(x) // BLOQUE
        out.append(np.sqrt(np.mean(np.square(x[:n * BLOQUE].reshape(n, BLOQUE)), axis=1)))
    return np.concatenate(out) if out else np.zeros(0)


def correlacion(mic, loop):
    """{lag en ms: correlación}; lag > 0 = el micro llega después."""
    n = min(len(mic), len(loop))
    m, l = mic[:n] - mic[:n].mean(), loop[:n] - loop[:n].mean()
    norm = np.sqrt((m * m).sum() * (l * l).sum()) or 1.0
    return {k * 10: float((m[max(k, 0):n + min(k, 0)] * l[max(-k, 0):n - max(k, 0)]).sum() / norm)
            for k in range(-MAX, MAX + 1)}


def eco(client, mic, loop_segs):
    segs = t.transcribe_channel(client, t.wav_chunks([mic]), t.MIC_LABEL) + loop_segs
    _, e, a = t.drop_echo(sorted(segs), t.MIC_LABEL)
    return e, a


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("mic"); ap.add_argument("loop")
    ap.add_argument("--lag", type=int, default=t.AEC_LAG_MS, help="ms de atraso del micro")
    ap.add_argument("--sin-groq", action="store_true", help="sin el punto 3")
    a = ap.parse_args()

    c = correlacion(envolvente(a.mic), envolvente(a.loop))
    best = max(c, key=c.get)
    print(f"1. retardo micro - loopback: {best:+d} ms (corr {c[best]:.2f})")
    if best < 0:
        print(f"   el micro llega ANTES: --lag tiene que ser mayor que {-best} ms")
    sala = {k: v for k, v in c.items() if -800 <= k <= -200}
    k = max(sala, key=sala.get)
    print(f"   pico de sala (voz propia de vuelta): {k:+d} ms, corr {sala[k]:.2f}")

    t.AEC_LAG_MS = a.lag
    dst = a.mic[:-4] + "_aec.wav"
    t0 = time.time()
    if not t.aec_mic(a.mic, a.loop, dst):
        sys.exit("2. AEC: falló (ver el log)")
    print(f"2. AEC con {a.lag} ms: {time.time() - t0:.1f} s -> {dst}")
    em, el, ea = envolvente(a.mic), envolvente(a.loop), envolvente(dst)
    n = min(len(em), len(el), len(ea))
    pc = el[:n] > t.VOICE                    # donde suena la PC (con doble habla incluida)
    if pc.any():
        db = lambda x: 20 * np.log10(np.sqrt(np.mean(np.square(x[:n][pc]))) + 1e-12)  # noqa: E731
        print(f"   micro donde suena la PC: {db(em):.1f} dB -> {db(ea):.1f} dB")

    if a.sin_groq:
        return
    key = t.load_settings().get("key")
    if not key:
        sys.exit("3. falta la API key de Groq (Configuración)")
    client = t.Groq(api_key=key, max_retries=4)
    loop_segs = t.transcribe_channel(client, t.wav_chunks([a.loop]), t.THEM_LABEL)
    for nombre, p in (("crudo", a.mic), ("con AEC", dst)):
        e, ap_ = eco(client, p, loop_segs)
        print(f"3. {nombre:8s} eco {e:.0%}, aporte propio {ap_:.0%}")


if __name__ == "__main__":
    main()

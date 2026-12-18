"""Cuánto pesa TakeMyNotes (plan-2026-12-17, bloque B). No entra en la app: se corre a mano,
con la app abierta en el estado que se quiera medir (en reposo, grabando, transcribiendo).

    .venv\\Scripts\\python tools\\medir.py            # mide y lo imprime
    .venv\\Scripts\\python tools\\medir.py --check    # además, sale con 1 si algo pasa su umbral

Sin dependencias: los procesos salen de Win32_Process (PowerShell), los tiempos del log de la app.
1. RAM y CPU de cada proceso de la app y de sus WebView2 (msedgewebview2), en SEG segundos.
2. Lo que tarda `import takemynotes` (lo que paga cada arranque antes de dibujar nada).
3. Tamaño del .exe y del instalador.
4. Del log: cuánto tardan aec, whisper, chat, detener y transcribir (mediana y máximo).
"""
import os, re, sys, json, time, subprocess, statistics, argparse

RAIZ = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SEG = 10
# Umbrales del plan (paso 7). Sin PC modesta para medir: van con margen sobre la del usuario.
UMBRAL = {"ram_widget_mb": 150, "ram_ventana_mb": 350, "cpu_reposo_pct": 1.0,
          "import_s": 2.0, "exe_mb": 60}


def procesos():
    """[{pid, ppid, nombre, cmd, ram_mb, cpu_s}] de toda la máquina, en una llamada."""
    ps = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name,"
          "CommandLine,WorkingSetSize,KernelModeTime,UserModeTime | ConvertTo-Json -Compress")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                         capture_output=True, text=True, encoding="utf-8").stdout
    return [{"pid": p["ProcessId"], "ppid": p["ParentProcessId"], "nombre": p["Name"],
             "cmd": p["CommandLine"] or "", "ram_mb": (p["WorkingSetSize"] or 0) / 2**20,
             "cpu_s": ((p["KernelModeTime"] or 0) + (p["UserModeTime"] or 0)) / 1e7}
            for p in json.loads(out)]


def de_la_app(ps):
    """{pid: rol} de los procesos de la app y sus descendientes (los WebView2 cuelgan de la
    ventana). El rol sale de la línea de comandos: --window es la ventana, el resto el widget."""
    roles = {p["pid"]: ("ventana" if "--window" in p["cmd"] else "widget") for p in ps
             if "takemynotes" in p["cmd"].lower() and "medir.py" not in p["cmd"]
             and p["nombre"].lower().startswith(("python", "takemynotes"))}
    hijos = True
    while hijos:                          # descendientes, a cualquier profundidad
        hijos = False
        for p in ps:
            if p["pid"] not in roles and p["ppid"] in roles:
                roles[p["pid"]] = roles[p["ppid"]]
                hijos = True
    return roles


def medir_procesos():
    a = procesos()
    t0 = time.time()
    time.sleep(SEG)
    b = {p["pid"]: p for p in procesos()}
    dt, n = time.time() - t0, os.cpu_count() or 1
    roles = de_la_app(list(b.values()))
    tot = {}
    for p in a:
        if p["pid"] in roles and p["pid"] in b:
            r = tot.setdefault(roles[p["pid"]], {"ram_mb": 0.0, "cpu_pct": 0.0, "procesos": 0})
            r["ram_mb"] += b[p["pid"]]["ram_mb"]
            r["cpu_pct"] += (b[p["pid"]]["cpu_s"] - p["cpu_s"]) / dt / n * 100   # % de la PC
            r["procesos"] += 1
    return tot


def medir_import():
    """El mínimo de 3: lo que cuesta de verdad, sin el ruido del disco frío."""
    py = sys.executable
    ts = []
    for _ in range(3):
        t0 = time.time()
        subprocess.run([py, "-c", "import takemynotes"], cwd=RAIZ, capture_output=True)
        ts.append(time.time() - t0)
    return min(ts)


def tamanos():
    out = {}
    app = os.path.join(RAIZ, "dist", "TakeMyNotes")      # el build en carpeta (1.0007): todo junto
    if os.path.isdir(app):
        mb = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(app) for f in fs) / 2**20
        exe = os.path.join(app, "TakeMyNotes.exe")
        fecha = os.path.getmtime(exe) if os.path.exists(exe) else os.path.getmtime(app)
        out["dist/TakeMyNotes/ (carpeta)"] = (mb, time.strftime("%Y-%m-%d", time.localtime(fecha)))
    for carpeta in ("dist", "Output"):
        d = os.path.join(RAIZ, carpeta)
        for f in os.listdir(d) if os.path.isdir(d) else []:
            if f.lower().endswith(".exe"):
                p = os.path.join(d, f)
                out[f"{carpeta}/{f}"] = (os.path.getsize(p) / 2**20,
                                         time.strftime("%Y-%m-%d", time.localtime(os.path.getmtime(p))))
    return out


# «chat …: 3.0 s» si contestó, «chat …: falló a los 247.9 s» si no: el tiempo perdido cuenta igual
LINEA = re.compile(r"DEBUG (aec|whisper|chat|transcribir)\b.*?(: falló a los |: )([0-9.]+) s$")


def tiempos_log():
    """{paso: [segundos]} de todos los logs de la app (widget y ventana, con sus rotados)."""
    d = os.path.join(RAIZ, "notas", ".app")
    out = {}
    for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        if f.startswith("takemynotes-") and ".log" in f:
            for l in open(os.path.join(d, f), encoding="utf-8", errors="replace"):
                m = LINEA.search(l.rstrip())
                if m:
                    paso = m.group(1) + (" fallido" if "falló" in m.group(2) else "")
                    out.setdefault(paso, []).append(float(m.group(3)))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="sale con 1 si algo pasa su umbral")
    a = ap.parse_args()
    malos = []

    print(f"Procesos de la app ({SEG} s; CPU en % de toda la PC, {os.cpu_count()} núcleos):")
    pr = medir_procesos()
    if not pr:
        print("  la app no está abierta")
    for rol, r in sorted(pr.items()):
        print(f"  {rol:8} {r['procesos']:2} procesos  {r['ram_mb']:7.0f} MB  {r['cpu_pct']:5.1f} % CPU")
        lim = UMBRAL["ram_widget_mb" if rol == "widget" else "ram_ventana_mb"]
        if r["ram_mb"] > lim:
            malos.append(f"RAM de {rol}: {r['ram_mb']:.0f} MB > {lim}")
    if "widget" in pr and pr["widget"]["cpu_pct"] > UMBRAL["cpu_reposo_pct"]:
        print("  (CPU del widget alta: si no está grabando ni transcribiendo, es un problema)")
        malos.append(f"CPU del widget en reposo: {pr['widget']['cpu_pct']:.1f} % > {UMBRAL['cpu_reposo_pct']}")

    imp = medir_import()
    print(f"\nimport takemynotes: {imp:.2f} s")
    if imp > UMBRAL["import_s"]:
        malos.append(f"import: {imp:.2f} s > {UMBRAL['import_s']}")

    print("\nEjecutables:")
    for f, (mb, fecha) in tamanos().items():
        print(f"  {f}: {mb:.0f} MB ({fecha})")
        if mb > UMBRAL["exe_mb"] and "carpeta" not in f:   # 90 MB descomprimida es normal
            malos.append(f"{f}: {mb:.0f} MB > {UMBRAL['exe_mb']}")

    print("\nDel log (segundos):")
    for paso, v in sorted(tiempos_log().items()):
        print(f"  {paso:12} n={len(v):4}  mediana {statistics.median(v):7.1f}  máx {max(v):7.1f}")

    if malos:
        print("\nPASAN EL UMBRAL:\n  " + "\n  ".join(malos))
    return 1 if a.check and malos else 0


if __name__ == "__main__":
    sys.exit(main())

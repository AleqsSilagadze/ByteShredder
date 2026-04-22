"""
╔══════════════════════════════════════════════════════════════╗
║              SecureWipe Pro v4.0  —  Terminal Edition        ║
║  გამოყენება:                                                 ║
║    python SecureWipe.py                  → ყველა დისკი       ║
║    python SecureWipe.py --drives C D     → C და D            ║
║    python SecureWipe.py --passes 3       → 3 pass (DoD)      ║
║    python SecureWipe.py --scan-only      → სკანირება მხოლოდ  ║
║    python SecureWipe.py --chunk-mb 32    → chunk ზომა        ║
╚══════════════════════════════════════════════════════════════╝

ბაგ-ფიქსები v4:
  1. WinError 32  — temp ფაილის სახელი უნიკალური PID-ით (კონფლიქტი აღარ)
  2. "C:_.tmp" → "C_drive_.tmp"  — სიმბოლო ":" ამოღებულია სახელიდან
  3. Streaming write — არასდროს იტვირთება მეხსიერებაში მთლიანი chunk
  4. Free space buffer — 32 MB ყოველთვის რჩება, რომ OS არ გაჭედოს
  5. Real-time progress bar — curses-free, ANSI escape codes
  6. ETA  — მოძრავი საშუალო (rolling average) სიჩქარეზე, არა instant
  7. თანმიმდევრული drives → parallel ოფციონი (--parallel)
  8. ვერ იწყება თუ drive readonly-ია (mount flags შემოწმება)
  9. Status JSON სიმრავლე — ყოველ 2 წმ ახლდება, არა ყოველ chunk-ზე
 10. Ctrl+C graceful shutdown + cleanup
"""

import os, sys, ctypes, shutil, time, json, signal
import argparse, threading, struct, platform
from pathlib import Path
from datetime import datetime, timedelta
from collections import deque

# ─────────────────────────────────────────────
# DEPENDENCY CHECK
# ─────────────────────────────────────────────
try:
    import psutil
except ImportError:
    print("[!] psutil არ არის. ვაყენებ...")
    os.system(f"{sys.executable} -m pip install psutil --quiet")
    import psutil

# ─────────────────────────────────────────────
# CONSTANTS
# ─────────────────────────────────────────────
CHUNK_MB      = 64            # write chunk — RAM გამოყენება: ~64 MB max
FSYNC_EVERY   = 256           # MB — flush/fsync interval
BENCH_MB      = 64            # benchmark ზომა
FREE_BUFFER   = 32 * 1024**2  # 32 MB — ყოველთვის დარჩება თავისუფლად
STATUS_FILE   = Path(__file__).parent / "wipe_status.json"
SPEED_WINDOW  = 20            # rolling average samples
TEMP_PREFIX   = "_SWIPE_"

IS_WIN = sys.platform.startswith("win")
IS_ROOT = False  # set after admin check

# ─────────────────────────────────────────────
# ANSI COLOR HELPERS
# ─────────────────────────────────────────────
if IS_WIN:
    try:
        import ctypes as ct
        ct.windll.kernel32.SetConsoleMode(ct.windll.kernel32.GetStdHandle(-11), 7)
        ANSI = True
    except Exception:
        ANSI = False
else:
    ANSI = True

def _c(code, text):
    return f"\033[{code}m{text}\033[0m" if ANSI else text

def green(t):  return _c("32;1", t)
def red(t):    return _c("31;1", t)
def yellow(t): return _c("33;1", t)
def cyan(t):   return _c("36;1", t)
def bold(t):   return _c("1", t)
def dim(t):    return _c("2", t)

def bar(pct, width=40):
    filled = int(width * pct / 100)
    b = "█" * filled + "░" * (width - filled)
    return f"[{b}] {pct:5.1f}%"

def fmt_bytes(b):
    for u in ("B","KB","MB","GB","TB"):
        if b < 1024:
            return f"{b:.1f} {u}"
        b /= 1024
    return f"{b:.1f} PB"

def fmt_eta(sec):
    if sec <= 0 or sec > 86400 * 3:
        return "---"
    return str(timedelta(seconds=int(sec)))

def fmt_speed(bps):
    return f"{bps/1e6:.1f} MB/s"

def clear_line():
    if ANSI:
        sys.stdout.write("\r\033[K")
    else:
        sys.stdout.write("\r" + " "*80 + "\r")

# ─────────────────────────────────────────────
# ADMIN CHECK
# ─────────────────────────────────────────────
def ensure_admin():
    global IS_ROOT
    if IS_WIN:
        if ctypes.windll.shell32.IsUserAnAdmin():
            IS_ROOT = True
            return
        print(yellow("[UAC] ადმინ უფლებები საჭიროა. ვითხოვ..."))
        args = " ".join(f'"{a}"' for a in sys.argv)
        ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, args, None, 1)
        sys.exit(0)
    else:
        if os.geteuid() == 0:
            IS_ROOT = True
            return
        print(red("[-] sudo საჭიროა. გამოიყენე: sudo python SecureWipe.py"))
        sys.exit(1)

# ─────────────────────────────────────────────
# DISK ENUMERATION
# ─────────────────────────────────────────────
def list_real_drives() -> list:
    seen, drives = set(), []
    skip_prefixes = ("/sys", "/proc", "/dev", "/run", "/snap", "/boot/efi")

    for part in psutil.disk_partitions(all=False):
        mp = part.mountpoint
        if IS_WIN and part.fstype == "":
            continue
        if not IS_WIN and any(mp.startswith(p) for p in skip_prefixes):
            continue
        if mp in seen:
            continue
        seen.add(mp)

        try:
            usage = shutil.disk_usage(mp)
        except (PermissionError, OSError):
            continue

        if usage.total < 100 * 1024**2:
            continue

        # readonly check
        readonly = False
        if IS_WIN:
            try:
                test_path = os.path.join(mp, f"{TEMP_PREFIX}ro_test.tmp")
                with open(test_path, "wb") as f:
                    f.write(b"x")
                os.remove(test_path)
            except (PermissionError, OSError):
                readonly = True
        else:
            readonly = "ro" in part.opts.split(",")

        label = mp[:2] if IS_WIN else (mp if mp != "/" else "ROOT")

        drives.append({
            "label":    label,
            "mount":    mp,
            "device":   part.device,
            "fstype":   part.fstype,
            "total":    usage.total,
            "used":     usage.used,
            "free":     usage.free,
            "readonly": readonly,
        })
    return drives

# ─────────────────────────────────────────────
# TEMP FILE NAME  (bug fix: ":" ამოღებულია)
# ─────────────────────────────────────────────
def safe_label(label: str) -> str:
    """C: → C_drive,  / → ROOT"""
    s = label.replace(":", "_drive").replace("/", "_").replace("\\", "_")
    return s or "DISK"

def temp_path(mount: str, label: str) -> str:
    pid   = os.getpid()
    fname = f"{TEMP_PREFIX}{safe_label(label)}_{pid}.tmp"
    return os.path.join(mount, fname)

# ─────────────────────────────────────────────
# STATUS WRITER  (throttled — ყოველ 2 წმ)
# ─────────────────────────────────────────────
_status_lock = threading.Lock()
_last_status_write = [0.0]

def write_status(data: dict, force=False):
    now = time.time()
    if not force and now - _last_status_write[0] < 2.0:
        return
    _last_status_write[0] = now
    with _status_lock:
        data["ts"] = datetime.now().isoformat()
        try:
            STATUS_FILE.write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8"
            )
        except Exception:
            pass

# ─────────────────────────────────────────────
# BENCHMARK
# ─────────────────────────────────────────────
def benchmark_speed(mount: str, label: str, mb: int = BENCH_MB) -> float:
    tmp = temp_path(mount, f"{label}_bench")
    chunk = os.urandom(1024 * 1024)
    target = mb * 1024 * 1024
    written = 0
    t0 = time.perf_counter()
    try:
        with open(tmp, "wb") as f:
            while written < target:
                f.write(chunk)
                written += len(chunk)
            f.flush()
            try: os.fsync(f.fileno())
            except OSError: pass
        elapsed = time.perf_counter() - t0
        return written / elapsed if elapsed > 0 else 50e6
    except OSError:
        return 50e6
    finally:
        try: os.remove(tmp)
        except OSError: pass

# ─────────────────────────────────────────────
# CORE WIPE  (streaming, no full RAM load)
# ─────────────────────────────────────────────
def wipe_drive(drive: dict, passes: int, chunk_mb: int,
               stop_evt: threading.Event,
               global_state: dict, drive_idx: int, total_drives: int):
    """
    თავისუფალ სივრცეს ავსებს შემთხვევითი ბაიტებით.
    
    Key improvements:
    - chunk = CHUNK_MB, არა მეხსიერებაში მთლიანი pass
    - os.urandom per-chunk (cryptographically random)
    - FREE_BUFFER: ყოველთვის 32 MB რჩება
    - rolling speed average (SPEED_WINDOW samples)
    - temp ფაილი შლება finally-ში ყველა შემთხვევაში
    """
    mount      = drive["mount"]
    label      = drive["label"]
    chunk_size = chunk_mb * 1024 * 1024
    # safe free — 32MB buffer რჩება
    safe_free  = max(0, drive["free"] - FREE_BUFFER)

    tmp = temp_path(mount, label)

    # rolling speed
    speed_samples = deque(maxlen=SPEED_WINDOW)

    def rolling_speed():
        if len(speed_samples) < 2:
            return speed_samples[-1][1] if speed_samples else 0
        t0, b0 = speed_samples[0]
        t1, b1 = speed_samples[-1]
        dt = t1 - t0
        return (b1 - b0) / dt if dt > 0 else 0

    def update_status(phase, written, pass_n, error=None, done=False):
        spd  = rolling_speed()
        remaining = max(0, safe_free - written)
        eta  = remaining / spd if spd > 0 else 0
        pct  = min(100.0, written / safe_free * 100) if safe_free > 0 else 100.0
        global_state.update({
            "phase":        phase,
            "drive_label":  label,
            "drive_idx":    drive_idx,
            "total_drives": total_drives,
            "pass_current": pass_n,
            "pass_total":   passes,
            "free_bytes":   safe_free,
            "written_bytes":written,
            "pct":          round(pct, 2),
            "speed_bps":    spd,
            "eta_sec":      round(eta),
            "error":        error,
            "done":         done,
        })
        write_status(dict(global_state))

    # ── print header ──────────────────────────────────────────────
    print(f"\n  {bold(label)}  {dim(mount)}  "
          f"{fmt_bytes(drive['free'])} თავისუფალი")

    try:
        for pass_n in range(1, passes + 1):
            if stop_evt.is_set():
                break

            written   = 0
            fsync_acc = 0
            t_start   = time.perf_counter()
            speed_samples.clear()
            speed_samples.append((t_start, 0))

            update_status("wiping", 0, pass_n)

            if passes > 1:
                print(f"  {dim(f'Pass {pass_n}/{passes}')} →", end="", flush=True)

            try:
                with open(tmp, "wb") as f:
                    while not stop_evt.is_set():
                        # ── ბუფერი: გავჩერდეთ თუ ლიმიტს მივაღწიეთ ──
                        if written >= safe_free:
                            try: f.flush(); os.fsync(f.fileno())
                            except OSError: pass
                            break

                        # ── chunk ზომა (ბოლო chunk შეიძლება პატარა იყოს) ──
                        to_write = min(chunk_size, safe_free - written)

                        # ── random bytes ──────────────────────────────────
                        data = os.urandom(to_write)

                        try:
                            f.write(data)
                        except OSError as e:
                            # no space left — ნორმალური
                            if e.errno in (28, 39) or "No space" in str(e) or "WinError 112" in str(e):
                                try: f.flush(); os.fsync(f.fileno())
                                except OSError: pass
                                break
                            raise

                        written   += to_write
                        fsync_acc += to_write

                        # ── rolling speed update ───────────────────────────
                        now = time.perf_counter()
                        speed_samples.append((now, written))

                        # ── fsync ────────────────────────────────────────
                        if fsync_acc >= FSYNC_EVERY * 1024 * 1024:
                            try: f.flush(); os.fsync(f.fileno())
                            except OSError: pass
                            fsync_acc = 0

                        # ── terminal progress ──────────────────────────────
                        spd  = rolling_speed()
                        pct  = min(100.0, written / safe_free * 100) if safe_free > 0 else 100
                        rem  = max(0, safe_free - written)
                        eta  = rem / spd if spd > 0 else 0
                        clear_line()
                        sys.stdout.write(
                            f"  {bar(pct)}  {fmt_bytes(written)}/{fmt_bytes(safe_free)}"
                            f"  {fmt_speed(spd)}  ETA: {cyan(fmt_eta(eta))}"
                        )
                        sys.stdout.flush()
                        update_status("wiping", written, pass_n)

            except OSError as e:
                if e.errno in (28, 39) or "No space" in str(e):
                    pass
                else:
                    raise

            finally:
                # ── cleanup temp file ─────────────────────────────────
                if os.path.exists(tmp):
                    try:
                        os.remove(tmp)
                    except OSError as rm_err:
                        print(yellow(f"\n  [!] temp ვერ წაიშალა: {rm_err}"))

            clear_line()
            elapsed = time.perf_counter() - t_start
            print(f"  {green('✓')} {label}  Pass {pass_n}/{passes}  "
                  f"{fmt_bytes(written)} გაწმინდა  "
                  f"{fmt_speed(written/elapsed if elapsed>0 else 0)}  "
                  f"{elapsed:.0f}წმ")

        update_status("done", safe_free, passes, done=True)

    except Exception as e:
        clear_line()
        print(red(f"\n  [✗] {label} — შეცდომა: {e}"))
        update_status("error", 0, 0, error=str(e))
        raise

# ─────────────────────────────────────────────
# SCAN
# ─────────────────────────────────────────────
def scan_drives(drives: list) -> list:
    print(f"\n  {bold('სკანირება...')}  ({BENCH_MB} MB სიჩქარის ტესტი ყველა დისკზე)\n")
    results = []

    for i, d in enumerate(drives):
        label  = d["label"]
        prefix = f"  [{i+1}/{len(drives)}]  {bold(label)}"

        if d["readonly"]:
            print(f"{prefix}  {red('READONLY — გამოტოვება')}")
            d["bench_bps"] = 0
            d["eta_sec"]   = 0
            d["skip"]      = True
            results.append(d)
            continue

        sys.stdout.write(f"{prefix}  სიჩქარე იზომება...")
        sys.stdout.flush()

        spd = benchmark_speed(d["mount"], label, BENCH_MB)
        safe_free = max(0, d["free"] - FREE_BUFFER)
        eta = safe_free / spd if spd > 0 else 0

        d["bench_bps"] = spd
        d["eta_sec"]   = round(eta)
        d["skip"]      = False

        clear_line()
        bar_w = bar(d["used"] / d["total"] * 100, 20)
        print(
            f"  [{i+1}/{len(drives)}]  {bold(label):8s}  "
            f"{fmt_bytes(d['total']):>9s} სულ  "
            f"{fmt_bytes(d['free']):>9s} თავისუფალი  "
            f"{fmt_speed(spd):>12s}  "
            f"ETA {cyan(fmt_eta(eta)):>12s}  "
            f"{dim(d['device'])}"
        )
        results.append(d)

    return results

# ─────────────────────────────────────────────
# INTERACTIVE MENU
# ─────────────────────────────────────────────
def interactive_menu(all_drives: list, passes: int) -> tuple:
    """
    ტერმინალის ინტერაქტიული მენიუ.
    Returns: (selected_drives, passes, scan_only)
    """
    wipeable = [d for d in all_drives if not d.get("skip") and not d.get("readonly")]

    print()
    print("═"*65)
    print(f"  {bold('SecureWipe Pro v4.0')}  —  {dim('Free Space Overwrite Tool')}")
    print("═"*65)
    print()
    print(f"  {bold('ხელმისაწვდომი დისკები:')}\n")

    for i, d in enumerate(all_drives):
        status = red("READONLY") if d.get("readonly") else green("OK")
        print(
            f"    {bold(str(i+1))}.  {bold(d['label']):6s}"
            f"  {fmt_bytes(d['total']):>9s}  "
            f"თავ: {fmt_bytes(d['free']):>9s}  "
            f"გამოყ: {d['used']/d['total']*100:4.1f}%  "
            f"[{status}]"
        )

    print()
    print(f"  {bold('0')}.  ყველა ჩვეულებრივი დისკი")
    print()
    print(f"  {dim('q / quit — გამოსვლა')}")
    print()

    # ─── drive selection ──────────────────────────────────────────
    while True:
        try:
            raw = input(f"  {bold('►')} დისკები (მაგ: 1 2  ან  0  ან  C D): ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n  გაუქმდა.")
            sys.exit(0)

        if raw.lower() in ("q", "quit", "exit"):
            print("  გამოსვლა.")
            sys.exit(0)

        if raw == "0" or raw == "":
            selected = wipeable
            break

        # ცადე ნომრებით
        parts = raw.split()
        by_num, by_label = [], []
        for p in parts:
            if p.isdigit():
                idx = int(p) - 1
                if 0 <= idx < len(all_drives):
                    by_num.append(all_drives[idx])
            else:
                lbl = p.upper().rstrip(":\\")
                for d in all_drives:
                    if d["label"].upper().rstrip(":\\") == lbl:
                        by_label.append(d)

        selected = by_num or by_label
        if not selected:
            print(f"  {yellow('[!] ვერ ვიპოვე. სცადე ხელახლა.')}")
            continue

        # readonly check
        ro = [d for d in selected if d.get("readonly")]
        if ro:
            for d in ro:
                msg = f"[!] {d['label']} READONLY — ვერ გაიწმინდება"
                print(f"  {red(msg)}")
            selected = [d for d in selected if not d.get("readonly")]
            if not selected:
                continue

        break

    # ─── passes ───────────────────────────────────────────────────
    print()
    print(f"  {bold('Pass რაოდენობა:')}")
    print(f"    {bold('1')}. 1 pass  {dim('— სწრაფი, საკმარისი HDD/SSD-ისთვის')}")
    print(f"    {bold('2')}. 3 pass  {dim('— DoD 5220.22-M სტანდარტი')}")
    print(f"    {bold('3')}. 7 pass  {dim('— Gutmann (ძალიან ნელი)')}")
    print(f"    {bold('4')}. მოარგე  {dim('— შეიყვანე ნომერი')}")
    print()
    try:
        raw = input(f"  {bold('►')} [1/2/3/4] (Enter = 1 pass): ").strip()
    except (EOFError, KeyboardInterrupt):
        raw = ""

    passes_map = {"1": 1, "2": 3, "3": 7, "": 1}
    if raw in passes_map:
        passes = passes_map[raw]
    elif raw == "4":
        try:
            custom = input(f"  {bold('►')} pass რაოდენობა: ").strip()
            passes = max(1, int(custom))
        except (ValueError, EOFError):
            passes = 1
    elif raw.isdigit():
        passes = max(1, int(raw))
    else:
        passes = 1

    # ─── scan-only? ───────────────────────────────────────────────
    print()
    try:
        raw = input(f"  {bold('►')} მხოლოდ სკანირება? {dim('[y/N]')}: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        raw = "n"
    scan_only = raw in ("y", "yes", "კი", "დ")

    return selected, passes, scan_only

# ─────────────────────────────────────────────
# CONFIRMATION
# ─────────────────────────────────────────────
def confirm(drives: list, passes: int) -> bool:
    print()
    print("─"*65)
    print(f"  {bold('გასასუფთავებელი:')}")
    total_free = 0
    max_eta    = 0
    for d in drives:
        safe = max(0, d["free"] - FREE_BUFFER)
        eta  = d.get("eta_sec", 0)
        total_free += safe
        max_eta     = max(max_eta, eta)
        print(f"    {bold(d['label']):6s}  {fmt_bytes(safe)} × {passes} pass  →  ETA {cyan(fmt_eta(eta*passes))}")
    print(f"\n  {bold('სულ:')} {fmt_bytes(total_free)}  passes: {passes}  მოსალოდნელი დრო: {cyan(fmt_eta(max_eta*passes))}")
    print()
    print(f"  {yellow('⚠  ყველა თავისუფალი სივრცე გადაიწერება შემთხვევითი ბაიტებით!')}")
    print(f"  {yellow('   არსებული ფაილები არ შეიცვლება.')}")
    print()
    try:
        raw = input(f"  {bold('►')} დაწყება? {dim('[y/N]')}: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return raw in ("y", "yes", "კი", "დ")

# ─────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────
def main():
    # ── argparse ──────────────────────────────────────────────────
    parser = argparse.ArgumentParser(
        description="SecureWipe Pro v4 — Free Space Overwrite",
        formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--drives",    "-d", nargs="*",
                        help="drive labels (C D  ან  / /home)")
    parser.add_argument("--passes",    "-p", type=int, default=1)
    parser.add_argument("--scan-only", action="store_true")
    parser.add_argument("--chunk-mb",  type=int, default=CHUNK_MB,
                        help=f"write chunk MB (default {CHUNK_MB})")
    parser.add_argument("--parallel",  action="store_true",
                        help="drive-ები პარალელურად (ექსპერიმენტული)")
    parser.add_argument("--no-menu",   action="store_true",
                        help="მენიუ გამოტოვება (--drives სავალდებულოა)")
    args = parser.parse_args()

    # ── admin ─────────────────────────────────────────────────────
    ensure_admin()

    # ── drives ────────────────────────────────────────────────────
    all_drives = list_real_drives()
    if not all_drives:
        print(red("[-] დისკები ვერ მოიძებნა."))
        sys.exit(1)

    # ── scan (benchmark) ──────────────────────────────────────────
    all_drives = scan_drives(all_drives)

    if args.no_menu or args.drives:
        # non-interactive mode
        if args.drives:
            chosen = {a.upper().rstrip(":\\") for a in args.drives}
            selected = [d for d in all_drives
                        if d["label"].upper().rstrip(":\\") in chosen
                        and not d.get("readonly")]
        else:
            selected = [d for d in all_drives if not d.get("readonly")]

        if not selected:
            print(red("[-] მითითებული/ჩვეულებრივი დისკები ვერ მოიძებნა."))
            sys.exit(1)

        passes    = args.passes
        scan_only = args.scan_only
    else:
        # interactive
        selected, passes, scan_only = interactive_menu(all_drives, args.passes)

    write_status({
        "phase":   "ready",
        "drives":  selected,
        "passes":  passes,
        "total_free_bytes": sum(max(0, d["free"] - FREE_BUFFER) for d in selected),
    }, force=True)

    if scan_only:
        print(f"\n  {green('--scan-only:')} გასუფთავება გამოტოვდა.")
        return

    if not confirm(selected, passes):
        print("  გაუქმდა.")
        return

    # ── stop event + signal ───────────────────────────────────────
    stop_evt = threading.Event()

    def _on_ctrl_c(sig, frame):
        print(yellow("\n\n  [!] Ctrl+C — ჩერდება (cleanup...)"))
        stop_evt.set()

    signal.signal(signal.SIGINT, _on_ctrl_c)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _on_ctrl_c)

    global_state = {
        "passes_cfg":  passes,
        "all_drives":  [d["label"] for d in selected],
        "chunk_mb":    args.chunk_mb,
    }

    write_status({"phase": "starting", "drives": selected, "passes": passes}, force=True)

    # ── wipe ──────────────────────────────────────────────────────
    t_total = time.perf_counter()
    errors  = []

    if args.parallel and len(selected) > 1:
        # parallel — ყველა drive ერთდროულად
        print(f"\n  {yellow('⚡ პარალელური რეჟიმი')}\n")
        threads = []
        for i, d in enumerate(selected):
            t = threading.Thread(
                target=wipe_drive,
                args=(d, passes, args.chunk_mb, stop_evt, dict(global_state), i, len(selected)),
                daemon=True,
                name=f"wipe-{d['label']}"
            )
            threads.append(t)
        for t in threads: t.start()
        for t in threads: t.join()
    else:
        # sequential
        for i, d in enumerate(selected):
            if stop_evt.is_set():
                break
            try:
                wipe_drive(d, passes, args.chunk_mb, stop_evt, global_state, i, len(selected))
            except Exception as e:
                errors.append(f"{d['label']}: {e}")

    # ── summary ───────────────────────────────────────────────────
    elapsed_total = time.perf_counter() - t_total
    print()
    print("═"*65)
    if stop_evt.is_set():
        print(f"  {yellow('⚠  შეჩერდა მომხმარებლის მოთხოვნით')}")
    elif errors:
        print(f"  {red('✗  შეცდომები:')}")
        for e in errors:
            print(f"     {red(e)}")
    else:
        print(f"  {green('✓  ყველა დისკი გაწმინდა!')}")
    print(f"  სულ დრო: {fmt_eta(elapsed_total)}")
    print("═"*65)

    write_status({**global_state, "phase": "finished", "done": True,
                  "total_elapsed": round(elapsed_total)}, force=True)


if __name__ == "__main__":
    main()
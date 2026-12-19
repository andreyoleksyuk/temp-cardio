#!/usr/bin/env python3
"""TempCardio - «кардиограмма» температур ноутбука для Linux Mint.

  python3 tempcardio.py install     установить (автозапуск + значок в меню), без sudo
  python3 tempcardio.py sensors     показать, какие датчики видны
  python3 tempcardio.py limit 95    свой предел температуры процессора (limit auto - вернуть)
  python3 tempcardio.py run         запустить вручную в терминале
  python3 tempcardio.py uninstall   удалить (история остаётся; --purge удалит и её)

Нужен только Python 3.8+. Данные не покидают компьютер: сервер слушает 127.0.0.1.
"""
import csv, glob, io, json, os, re, shutil, signal, sqlite3, subprocess, sys
import threading, time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

INTERVAL = 2          # секунд между замерами
KEEP_DAYS = 30        # сколько дней хранить историю
FLUSH_EVERY = 10      # как часто писать на диск, секунд
PORT = int(os.environ.get("TEMPCARDIO_PORT", "8787"))
SYS = os.environ.get("TEMPCARDIO_SYS", "/sys")
DATA = os.environ.get("TEMPCARDIO_DATA", os.path.expanduser("~/.local/share/tempcardio"))
URL = "http://127.0.0.1:%d/" % PORT


def read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except (OSError, UnicodeDecodeError):
        return None


def read_num(path):
    try:
        return float(read(path))
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- названия железа
def clean(s):
    s = re.sub(r"\((R|TM|r|tm)\)|\bCorporation\b|\bInc\.?(?=\s|$)|,? Ltd\.?", "", s or "")
    return re.sub(r"\s+", " ", s).strip(" ,")


class Hardware:
    """Настоящие модели: процессор из /proc/cpuinfo, остальное из /sys и баз PCI."""
    # Паспортный Tjmax. Ядро не сообщает его для AMD Zen, поэтому только проверенные серии.
    TJMAX = [(r"Ryzen \d (PRO )?3\d{3}[UCH]", 105)]

    def __init__(self):
        raw = ""
        for line in (read(os.environ.get("TEMPCARDIO_CPUINFO", "/proc/cpuinfo")) or "").splitlines():
            if line.startswith("model name"):
                raw = line.split(":", 1)[1]
                break
        raw = clean(raw)
        self.apu = "Radeon" in raw              # графика внутри процессора
        self.cpu = re.sub(r"( with Radeon.*| w/ Radeon.*| CPU)? ?(@.*)?$", "", raw)
        self.cpu = re.sub(r" \d+-Core Processor$", "", self.cpu) or "Процессор"
        self.tj, self.tj_src = None, ""
        for rx, t in self.TJMAX:
            if re.search(rx, self.cpu):
                self.tj, self.tj_src = t, "паспорт процессора"
        v = read_num(os.path.join(DATA, "limit.txt"))
        self.manual = v is not None
        if self.manual:
            self.tj, self.tj_src = v, "задан вручную"
        dmi = SYS + "/class/dmi/id/"
        vendor = "ASUS" if "ASUS" in (read(dmi + "board_vendor") or "").upper() else clean(
            read(dmi + "board_vendor"))
        self.board = clean(vendor + " " + (read(dmi + "board_name") or ""))
        self.cache = {}

    def pci(self, dev):
        """Название PCI-устройства: сначала база amdgpu.ids, затем lspci."""
        dev = os.path.realpath(dev)
        if dev not in self.cache:
            self.cache[dev] = self._pci(dev)
        return self.cache[dev]

    @staticmethod
    def _pci(dev):
        ids = [(read(dev + "/" + f) or "").replace("0x", "").upper()
               for f in ("vendor", "device", "revision")]
        if ids[0] == "1002":
            for line in (read("/usr/share/libdrm/amdgpu.ids") or "").splitlines():
                f = [x.strip() for x in line.split(",", 2)]
                if len(f) == 3 and f[0].upper() == ids[1] and f[1].upper() == ids[2].zfill(2):
                    return clean(f[2])
        try:
            out = subprocess.run(["lspci", "-vmm", "-s", os.path.basename(dev)], timeout=5,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 universal_newlines=True).stdout
        except (OSError, subprocess.SubprocessError):
            return ""
        f = dict(x.split(":\t", 1) for x in out.splitlines() if ":\t" in x)
        name = f.get("Device", "")
        if not name or re.match(r"Device [0-9a-f]{4}$", name):
            return ""
        vendor = re.sub(r"^Advanced Micro Devices.*", "AMD", f.get("Vendor", ""))
        vendor = re.sub(r" (Semiconductor|Technology|Technologies) .*", "", vendor)
        return clean(vendor + " " + name)

    def gpu(self, dev, integrated):
        return (self.pci(dev) or "Видеокарта AMD") + (
            " (встроена в процессор)" if integrated else "")

    def disk(self, d):
        for p in [d + "/device/model"] + glob.glob(d + "/device/nvme/nvme*/model"):
            if read(p):
                return clean(read(p))
        return ""

    def wifi(self):
        devs = [os.path.dirname(p) + "/device" for p in glob.glob(SYS + "/class/net/*/wireless")]
        return self.pci(devs[0]) if len(devs) == 1 else ""


# ---------------------------------------------------------------- датчики
# Замер: {ключ: (название, группа, показывать_сразу, значение)}
class Sensors:
    def __init__(self):
        self.hw = Hardware()
        self.limits = {}        # ключ: (предел, с какой температуры красить, источник)
        self.cpu_prev = None
        self.procs_prev = {}
        self.procs_at = None
        self.nvsmi = shutil.which("nvidia-smi")
        self.nv_idle = 0
        self.nv_next = 0
        self.ticks = os.sysconf("SC_CLK_TCK")

    def read_all(self):
        out = {}
        for part in (self.hwmon, self.cpu, self.nvidia):
            try:
                part(out)
            except Exception as e:              # один сбойный датчик не роняет запись
                print("датчик %s: %s" % (part.__name__, e), file=sys.stderr)
        return out

    def set_limit(self, key, lim, src, hot=None):
        if key not in self.limits:
            self.limits[key] = (lim, hot or (min(90, lim - 10) if lim else 90), src if lim else "")

    def cpu_limit(self, key, d=None, n=None):
        """Предел: ручной, затем из датчика (Intel, старые AMD), затем из паспорта."""
        v = read_num("%s/%s_crit" % (d, n)) if d else None
        if v and 70000 <= v <= 125000 and not self.hw.manual:
            self.set_limit(key, v / 1000, "датчик процессора")
        else:
            self.set_limit(key, self.hw.tj, self.hw.tj_src)

    def hwmon(self, out):
        hw, cores = self.hw, []
        for d in sorted(glob.glob(SYS + "/class/hwmon/hwmon*")):
            # спящую видеокарту не будим
            if read(d + "/device/power/runtime_status") == "suspended":
                continue
            chip = read(d + "/name") or "?"
            dev = os.path.basename(os.path.realpath(d + "/device"))
            apu, gname = False, ""
            if chip == "amdgpu":
                labels = {read(p) for p in glob.glob(d + "/temp*_label")}
                apu = hw.apu and not labels & {"junction", "mem"}
                gname = hw.gpu(d + "/device", apu)
            for p in sorted(glob.glob(d + "/temp*_input")):
                v = read_num(p)
                if v is None or not 0 < v / 1000 < 150:
                    continue
                v /= 1000
                n = os.path.basename(p)[:-6]
                label = read(d + "/" + n + "_label") or ""
                if chip == "coretemp" and label.startswith("Core"):
                    cores.append(v)
                    continue
                name, main = self.temp_name(chip, label, n, gname, d)
                key = "t:%s:%s:%s" % (chip, dev, label or n)
                out[key] = (name, "temp", main, v)
                if key not in self.limits:
                    if apu or chip in ("coretemp", "k10temp", "zenpower"):
                        self.cpu_limit(key, None if apu else d, n)  # встроенная графика - тот же кристалл
                    elif chip in ("amdgpu", "nouveau", "nvme"):
                        crit, mx = (read_num("%s/%s_%s" % (d, n, x)) for x in ("crit", "max"))
                        crit = crit / 1000 if crit and 60000 <= crit <= 125000 else None
                        if chip == "nvme":
                            mx = mx / 1000 if mx and 50000 <= mx <= 110000 else None
                            if crit or mx:
                                self.set_limit(key, crit or mx, "SSD", mx or crit - 5)
                        else:
                            self.set_limit(key, crit, "видеокарта")
            for p in sorted(glob.glob(d + "/fan*_input")):
                v = read_num(p)
                if v is not None and 0 <= v < 20000:
                    n = os.path.basename(p)[:-6]
                    label = read(d + "/" + n + "_label")
                    nm = "Кулер видеокарты" if chip == "amdgpu" else (
                        "Кулер процессора" if label == "cpu_fan" else
                        "Кулер видеокарты" if label == "gpu_fan" else
                        "Кулер " + (label or n[3:]))
                    if chip != "amdgpu" and hw.board:
                        nm += " (%s)" % hw.board
                    out["f:%s:%s:%s" % (chip, dev, n)] = (nm, "fan", 1, v)
            if chip == "amdgpu":
                v = read_num(d + "/device/gpu_busy_percent")
                if v is not None:
                    out["l:amdgpu:" + dev] = (gname, "load", 1, v)
                v = read_num(d + "/freq1_input")
                if v is not None:
                    out["c:amdgpu:" + dev] = (gname, "freq", 1, v / 1e6)
                v = read_num(d + "/power1_average") or read_num(d + "/power1_input")
                if v is not None:
                    out["p:amdgpu:" + dev] = (gname, "power", 1, v / 1e6)
        if cores:
            out["t:coremax"] = (hw.cpu + ", самое горячее ядро", "temp", 0, max(cores))
            self.cpu_limit("t:coremax")
        if not any(k.startswith(("t:coretemp", "t:k10temp", "t:zenpower")) for k in out):
            for z in glob.glob(SYS + "/class/thermal/thermal_zone*"):
                v = read_num(z + "/temp")
                if read(z + "/type") == "x86_pkg_temp" and v and 0 < v / 1000 < 150:
                    out["t:x86_pkg_temp"] = (hw.cpu, "temp", 1, v / 1000)
                    self.cpu_limit("t:x86_pkg_temp")

    def temp_name(self, chip, label, n, gname, d):
        cpu = self.hw.cpu
        if chip == "coretemp":
            return cpu, 1
        if chip in ("k10temp", "zenpower"):
            if label in ("Tctl", "Tdie", ""):
                return (cpu if label != "Tdie" else cpu + " (Tdie)",
                        int(label != "Tdie"))
            return cpu + " " + label, 0
        if chip == "amdgpu":
            return {"edge": (gname, 1), "junction": (gname + ", hot spot", 1),
                    "mem": (gname + ", память", 0)}.get(label, (gname + " " + label, 0))
        if chip == "nouveau":
            return self.hw.pci(d + "/device") or "Видеокарта NVIDIA", 1
        if chip == "nvme":
            nm = ("SSD " + self.hw.disk(d)).strip()
            return (nm, 1) if label in ("Composite", "") else (nm + ", " + label, 0)
        if chip == "drivetemp":
            return ("Диск " + self.hw.disk(d)).strip(), 1
        if chip.startswith(("iwlwifi", "mt7", "ath", "rtw")):
            w = self.hw.wifi()
            return (w if re.search("wi-?fi|wireless|802", w, re.I) else ("Wi-Fi " + w).strip()), 0
        if chip == "acpitz":
            return ("Плата " + self.hw.board).strip(), 0
        return (chip + " " + (label or n)), 0

    def cpu(self, out):
        line = (read("/proc/stat") or "").split("\n")[0].split()[1:9]
        if len(line) == 8:
            nums = list(map(int, line))
            total, idle = sum(nums), nums[3] + nums[4]
            if self.cpu_prev and total > self.cpu_prev[0]:
                busy = 1 - (idle - self.cpu_prev[1]) / (total - self.cpu_prev[0])
                out["l:cpu"] = (self.hw.cpu, "load", 1, max(0, min(100, busy * 100)))
            self.cpu_prev = (total, idle)
        fr = [read_num(p) for p in
              glob.glob(SYS + "/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq")]
        fr = [f for f in fr if f]
        if fr:
            out["c:cpu"] = (self.hw.cpu + ", среднее по ядрам", "freq", 1, sum(fr) / len(fr) / 1000)

    def nvidia(self, out):
        if not self.nvsmi or time.monotonic() < self.nv_next:
            return
        cards = []
        for d in glob.glob(SYS + "/bus/pci/devices/*"):
            if read(d + "/vendor") == "0x10de" and (read(d + "/class") or "").startswith("0x03"):
                cards.append((read(d + "/power/runtime_status"), read(d + "/power/control")))
        if cards and all(c[0] == "suspended" for c in cards):
            return                              # карта спит - не будим, бережём батарею
        try:
            r = subprocess.run(
                [self.nvsmi, "--format=csv,noheader,nounits", "--query-gpu=index,"
                 "temperature.gpu,utilization.gpu,clocks.gr,power.draw,name"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5,
                universal_newlines=True)
        except subprocess.TimeoutExpired:
            self.nv_next = time.monotonic() + 30
            return
        if r.returncode:
            self.nv_next = time.monotonic() + 60
            return
        busy = False
        for row in r.stdout.splitlines():
            f = [x.strip() for x in row.split(",")]
            if len(f) < 6:
                continue
            nm = f[5]
            self.set_limit("t:nvidia:" + f[0], None, "")
            for key, grp, s in (("t", "temp", f[1]), ("l", "load", f[2]),
                                ("c", "freq", f[3]), ("p", "power", f[4])):
                try:
                    v = float(s)
                except ValueError:              # [N/A]
                    continue
                out["%s:nvidia:%s" % (key, f[0])] = (nm, grp, 1, v)
                busy = busy or (key == "l" and v > 0)
        # На гибридных ноутбуках частый опрос не даёт карте уснуть: в простое реже
        self.nv_idle = 0 if busy else self.nv_idle + 1
        if self.nv_idle >= 10 and any(c[1] == "auto" for c in cards):
            self.nv_next = time.monotonic() + 30

    def top_app(self):
        """Программа, которая сейчас сильнее всех грузит процессор."""
        now, cur, load = time.monotonic(), {}, {}
        dt = now - self.procs_at if self.procs_at else None
        me = str(os.getpid())
        for pid in os.listdir("/proc"):
            if not pid.isdigit() or pid == me:
                continue
            s = read("/proc/" + pid + "/stat")
            if not s:
                continue
            a, b = s.find("("), s.rfind(")")
            f = s[b + 2:].split()
            key, t = (pid, f[19]), int(f[11]) + int(f[12])
            cur[key] = t
            if dt and key in self.procs_prev:
                name = s[a + 1:b]
                load[name] = load.get(name, 0) + (t - self.procs_prev[key]) / self.ticks / dt
        self.procs_prev, self.procs_at = cur, now
        if load:
            name = max(load, key=load.get)
            if load[name] >= 0.15:              # от 15 % одного ядра
                return name
        return None


# ---------------------------------------------------------------- данные для апплета панели
class Live:
    """Текущие показания и 10 минут истории процессора: файл в памяти (/run/user), не на диске."""
    def __init__(self):
        run = os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid()
        self.path = os.path.join(run, "tempcardio.json") if os.path.isdir(run) else None
        self.hist = deque(maxlen=600 // INTERVAL + 1)

    def update(self, t, values, limits):
        if not self.path:
            return
        temps = [k for k, v in values.items() if v[1] == "temp" and v[2]]
        cpu = next((k for p in ("t:coretemp", "t:k10temp", "t:zenpower", "t:x86") for k in temps
                    if k.startswith(p)), temps[0] if temps else None)
        if cpu:
            self.hist.append((t, round(values[cpu][3], 1)))
        while self.hist and t - self.hist[0][0] > 600:
            self.hist.popleft()
        d = dict(t=t, cpu=cpu, history=list(self.hist), metrics=[
            dict(key=k, name=n, grp=g, main=m, v=round(v, 1), hot=limits.get(k, (0, None))[1])
            for k, (n, g, m, v) in values.items()])
        try:
            with open(self.path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            os.replace(self.path + ".tmp", self.path)
        except OSError as e:
            print("апплет: %s" % e, file=sys.stderr, flush=True)

    def close(self):
        for p in (self.path, self.path and self.path + ".tmp"):
            if p and os.path.exists(p):
                os.remove(p)


# ---------------------------------------------------------------- хранилище
class Store:
    def __init__(self):
        os.makedirs(DATA, exist_ok=True)
        self.lock = threading.RLock()
        self.path = os.path.join(DATA, "history.db")
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.executescript("""
            PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS metrics(id INTEGER PRIMARY KEY, key TEXT UNIQUE,
                name TEXT, grp TEXT, main INT, lim REAL, hot REAL, src TEXT);
            CREATE TABLE IF NOT EXISTS samples(mid INT, t INT, v REAL,
                PRIMARY KEY(mid,t)) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS apps(id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            CREATE TABLE IF NOT EXISTS top(t INTEGER PRIMARY KEY, app INT);""")
        have = [c[1] for c in self.db.execute("PRAGMA table_info(metrics)")]
        for col in ("lim REAL", "hot REAL", "src TEXT"):    # история от первой версии
            if col.split()[0] not in have:
                self.db.execute("ALTER TABLE metrics ADD COLUMN " + col)
        self.db.commit()
        self.seen = {}
        self.ids = {k: i for i, k in self.db.execute("SELECT id,key FROM metrics")}
        self.apps = {n: i for i, n in self.db.execute("SELECT id,name FROM apps")}
        self.buf, self.topbuf = [], []

    def describe(self, key, name, grp, main, limit):
        """Записать или обновить название и предел; двум одинаковым дать номер."""
        if key not in self.ids:
            self.ids[key] = self.db.execute("INSERT INTO metrics(key,name,grp,main) VALUES(?,?,?,?)",
                                            (key, "", grp, main)).lastrowid
        mid, shown, n = self.ids[key], name, 1
        taken = {r[0] for r in self.db.execute(
            "SELECT name FROM metrics WHERE grp=? AND id<>?", (grp, mid))}
        while shown in taken:
            n += 1
            shown = "%s #%d" % (name, n)
        self.db.execute("UPDATE metrics SET name=?, main=?, lim=?, hot=?, src=? WHERE id=?",
                        (shown, main) + limit + (mid,))

    def add(self, t, values, app, limits):
        with self.lock:
            for key, (name, grp, main, v) in values.items():
                about = (name, grp, main, limits.get(key, (None, None, "")))
                if self.seen.get(key) != about:
                    self.describe(key, *about)
                    self.seen[key] = about
                self.buf.append((self.ids[key], t, round(v, 1)))
            if app:
                if app not in self.apps:
                    self.apps[app] = self.db.execute(
                        "INSERT INTO apps(name) VALUES(?)", (app,)).lastrowid
                self.topbuf.append((t, self.apps[app]))

    def flush(self):
        with self.lock:
            self.db.executemany("INSERT OR REPLACE INTO samples VALUES(?,?,?)", self.buf)
            self.db.executemany("INSERT OR REPLACE INTO top VALUES(?,?)", self.topbuf)
            self.db.commit()
            self.buf, self.topbuf = [], []

    def prune(self):
        old = int(time.time()) - KEEP_DAYS * 86400
        with self.lock:
            for mid in self.ids.values():
                self.db.execute("DELETE FROM samples WHERE mid=? AND t<?", (mid, old))
            self.db.execute("DELETE FROM top WHERE t<?", (old,))
            self.db.commit()

    def reader(self):
        self.flush()
        c = sqlite3.connect(self.path, timeout=10)
        c.execute("PRAGMA query_only=1")
        return c

    def data(self, a, b):
        step = max(INTERVAL, -(-(b - a) // 900))
        c = self.reader()
        try:
            ms = []
            for mid, key, name, grp, main, lim, hot, src in c.execute(
                    "SELECT id,key,name,grp,main,lim,hot,src FROM metrics ORDER BY id").fetchall():
                pts = c.execute(
                    "SELECT t-t%?, min(v), round(avg(v),1), max(v), count(*), "
                    "sum(v>=?) FROM samples "
                    "WHERE mid=? AND t BETWEEN ? AND ? GROUP BY 1 ORDER BY 1",
                    (step, 1e9 if hot is None else hot, mid, a, b)).fetchall()
                ms.append(dict(id=mid, key=key, name=name, grp=grp, main=main, pts=pts, lim=lim, hot=hot, src=src,
                               gap=max(3 * step, 45 if ":nvidia:" in key else 10)))
            astep = max(INTERVAL, (b - a) // 150)
            best = {}
            for t, app, n in c.execute(
                    "SELECT t-t%?, app, count(*) FROM top WHERE t BETWEEN ? AND ? GROUP BY 1,2",
                    (astep, a, b)):
                if n > best.get(t, (0, 0))[0]:
                    best[t] = (n, app)
            names = dict(c.execute("SELECT id,name FROM apps"))
            segs = []
            for t in sorted(best):
                nm = names.get(best[t][1], "?")
                if segs and segs[-1][2] == nm and t - segs[-1][1] <= astep:
                    segs[-1][1] = t + astep
                else:
                    segs.append([t, t + astep, nm])
            first = c.execute("SELECT min(t) FROM top").fetchone()[0]
            return dict(a=a, b=b, step=step, iv=INTERVAL, now=int(time.time()), metrics=ms, apps=segs,
                        first=first)
        finally:
            c.close()

    def app_stats(self, a, b):
        c = self.reader()
        try:
            def pick(*prefixes):
                for mid, key in c.execute("SELECT id,key FROM metrics WHERE grp='temp' AND main=1 ORDER BY id"):
                    if key.startswith(prefixes):
                        yield mid
            cols = [next(pick("t:coretemp", "t:k10temp", "t:zenpower", "t:x86"), None),
                    next(pick("t:nvidia", "t:nouveau"), None) or next(pick("t:amdgpu"), None)]
            rows = [dict(app=n, sec=k * INTERVAL, id=i) for i, n, k in c.execute(
                "SELECT app, name, count(*) k FROM top JOIN apps ON apps.id=app "
                "WHERE t BETWEEN ? AND ? GROUP BY app ORDER BY k DESC LIMIT 12", (a, b))]
            for j, mid in enumerate(cols):
                st = {} if mid is None else {r[0]: r[1:] for r in c.execute(
                    "SELECT app, avg(v), max(v) FROM top JOIN samples s ON s.mid=? AND s.t=top.t "
                    "WHERE top.t BETWEEN ? AND ? GROUP BY app", (mid, a, b))}
                for r in rows:
                    r["cpu" if j == 0 else "gpu"] = st.get(r["id"])
            return rows
        finally:
            c.close()

    def csv(self, a, b):
        c = self.reader()
        try:
            unit = dict(temp="°C", load="%", freq="МГц", power="Вт", fan="об/мин")
            ms = c.execute("SELECT id,name,grp FROM metrics ORDER BY grp='temp' DESC,grp,id").fetchall()
            rows = {}
            for i, m in enumerate(ms):
                for t, v in c.execute("SELECT t,v FROM samples WHERE mid=? AND t BETWEEN ? AND ?",
                                      (m[0], a, b)):
                    rows.setdefault(t, {})[i] = v
            apps = dict(c.execute("SELECT t,name FROM top JOIN apps ON apps.id=app "
                                  "WHERE t BETWEEN ? AND ?", (a, b)))
            f = io.StringIO()
            w = csv.writer(f)
            w.writerow(["Время"] + ["%s, %s" % (m[1], unit[m[2]]) for m in ms] + ["Программа"])
            for t in sorted(rows):
                w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))] +
                           [rows[t].get(i, "") for i in range(len(ms))] + [apps.get(t, "")])
            return "\ufeff" + f.getvalue()
        finally:
            c.close()


# ---------------------------------------------------------------- веб-страница
def make_handler(store):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, body, ctype, code=200, extra=()):
            body = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in extra:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            # чужие сайты не должны читать данные через подмену DNS
            if self.headers.get("Host") not in ("127.0.0.1:%d" % PORT, "localhost:%d" % PORT):
                return self.send("forbidden", "text/plain", 403)
            u = urlparse(self.path)
            try:
                if u.path == "/":
                    return self.send(PAGE, "text/html")
                q = parse_qs(u.query)
                if u.path in ("/api/data", "/api/apps", "/api/csv"):
                    a, b = int(q["a"][0]), int(q["b"][0])
                    if not 0 <= a < b <= 2 ** 40:
                        raise ValueError
                    if u.path == "/api/csv":
                        nm = time.strftime("tempcardio_%Y-%m-%d_%H-%M.csv", time.localtime(a))
                        return self.send(store.csv(a, b), "text/csv", extra=[
                            ("Content-Disposition", 'attachment; filename="%s"' % nm)])
                    r = store.data(a, b) if u.path == "/api/data" else store.app_stats(a, b)
                    return self.send(json.dumps(r, ensure_ascii=False), "application/json")
                self.send("not found", "text/plain", 404)
            except (KeyError, ValueError, OverflowError):
                self.send("bad request", "text/plain", 400)
            except (BrokenPipeError, ConnectionResetError):
                pass
    return H


# ---------------------------------------------------------------- команды
def cmd_run():
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), BaseHTTPRequestHandler)
    except OSError as e:
        sys.exit("Порт %d занят (%s). Возможно, TempCardio уже работает: %s" % (PORT, e, URL))
    store = Store()
    srv.RequestHandlerClass = make_handler(store)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    stop = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stop.set())
    print("TempCardio пишет историю. Графики: " + URL, flush=True)
    sensors, live = Sensors(), Live()
    sensors.read_all(), sensors.top_app()       # первая точка отсчёта для нагрузки
    flushed, pruned = time.monotonic(), 0
    nxt = time.monotonic() + INTERVAL
    while not stop.wait(max(0, nxt - time.monotonic())):
        nxt = max(nxt + INTERVAL, time.monotonic())
        try:
            now, vals = int(time.time()), sensors.read_all()
            live.update(now, vals, sensors.limits)
            store.add(now, vals, sensors.top_app(), sensors.limits)
            if time.monotonic() - flushed >= FLUSH_EVERY:
                store.flush()
                flushed = time.monotonic()
            if not pruned or time.monotonic() - pruned > 3600:
                store.prune()
                pruned = time.monotonic()
        except sqlite3.Error as e:
            print("база данных: %s" % e, file=sys.stderr, flush=True)
    live.close()
    store.flush()


def cmd_sensors():
    s = Sensors()
    s.read_all()
    time.sleep(1)
    units = dict(temp="°C", load="%", freq="МГц", power="Вт", fan="об/мин")
    vals = s.read_all()
    titles = dict(temp="Температура", load="Загрузка", freq="Частота", power="Мощность",
                  fan="Вентиляторы")
    for g in titles:
        rows = [(k, v) for k, v in vals.items() if v[1] == g]
        if rows:
            print("\n" + titles[g])
        for k, (name, _, _, v) in rows:
            lim, _, src = s.limits.get(k, (None, None, ""))
            print("  %-58s %7.1f %s%s" % (name, v, units[g],
                  "   предел %g °C (%s)" % (lim, src) if lim else ""))
    if not any(v[1] == "temp" for v in vals.values()):
        print("\nТемпературных датчиков не видно. Попробуй: sudo apt install lm-sensors && "
              "sudo sensors-detect, затем перезагрузи ноутбук.")


def cmd_limit():
    arg, path = (sys.argv[2:] or [""])[0], os.path.join(DATA, "limit.txt")
    if arg == "auto":
        if os.path.exists(path):
            os.remove(path)
    elif arg.isdigit() and 50 <= int(arg) <= 125:
        write(path, arg + "\n")
    else:
        sys.exit("Пример: python3 tempcardio.py limit 95   или   limit auto")
    subprocess.call(["systemctl", "--user", "restart", "tempcardio"])
    print("Готово, обнови страницу с графиками.")


UNIT = os.path.expanduser("~/.config/systemd/user/tempcardio.service")
APPLET = os.path.expanduser("~/.local/share/cinnamon/applets/tempcardio@nocontroldev")
DESKTOP = os.path.expanduser("~/.local/share/applications/tempcardio.desktop")


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def cmd_install():
    if os.geteuid() == 0:
        sys.exit("Запусти без sudo: программа ставится только для твоего пользователя.")
    os.makedirs(DATA, exist_ok=True)
    target = os.path.join(DATA, "tempcardio.py")
    if os.path.realpath(__file__) != os.path.realpath(target):
        shutil.copyfile(__file__, target)
    write(UNIT, """[Unit]
Description=TempCardio - история температур

[Service]
ExecStart=/usr/bin/python3 "%s" run
Restart=on-failure
RestartSec=5
Nice=10

[Install]
WantedBy=default.target
""" % target.replace("%", "%%"))
    write(DESKTOP, """[Desktop Entry]
Type=Application
Name=TempCardio
Comment=Графики температур ноутбука
Exec=xdg-open %s
Icon=utilities-system-monitor
Categories=System;Monitor;
""" % URL)
    for args in (["daemon-reload"], ["enable", "tempcardio"], ["restart", "tempcardio"]):
        if subprocess.call(["systemctl", "--user"] + args):
            sys.exit("Не удалось выполнить systemctl --user " + " ".join(args))
    time.sleep(1.5)
    if subprocess.call(["systemctl", "--user", "is-active", "--quiet", "tempcardio"]):
        sys.exit("Служба не запустилась. Подробности: journalctl --user -u tempcardio -n 30")
    print("Готово! Запись идёт и будет включаться сама при входе в систему.\n"
          "Графики: значок TempCardio в меню или " + URL)
    if shutil.which("cinnamon"):
        fresh = not os.path.exists(APPLET)
        for name, text in APPLET_FILES.items():
            write(os.path.join(APPLET, name), text)
        print("\nАпплет: правый клик по панели - Апплеты - TempCardio - кнопка «+»." if fresh else
              "\nАпплет обновлён. Если он уже на панели, выйди из системы и войди снова.")


def cmd_uninstall():
    subprocess.call(["systemctl", "--user", "disable", "--now", "tempcardio"])
    shutil.rmtree(APPLET, ignore_errors=True)
    for p in (UNIT, DESKTOP, os.path.join(DATA, "tempcardio.py")):
        if os.path.exists(p):
            os.remove(p)
    subprocess.call(["systemctl", "--user", "daemon-reload"])
    if "--purge" in sys.argv:
        for p in glob.glob(os.path.join(DATA, "history.db*")):
            os.remove(p)
        print("TempCardio и вся история удалены.")
    else:
        print("TempCardio удалён. История осталась в " + DATA)


APPLET_FILES = {
    "metadata.json": r"""{
  "uuid": "tempcardio@nocontroldev",
  "name": "TempCardio",
  "description": "Температура процессора на панели, мини-график и быстрый доступ к истории TempCardio",
  "version": "1.0",
  "icon": "utilities-system-monitor",
  "max-instances": 1
}
""",
    "settings-schema.json": r"""{
  "head": { "type": "header", "description": "Что показывать на панели" },
  "panel-mode": {
    "type": "combobox", "default": "cpu", "description": "Показатель",
    "options": {
      "Температура процессора": "cpu",
      "Процессор и обороты кулера": "cpu-fan",
      "Процессор и его загрузка": "cpu-load",
      "Самая высокая температура": "max"
    }
  },
  "show-icon": { "type": "switch", "default": true, "description": "Показывать значок" }
}
""",
    "icon-symbolic.svg": r"""<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16"><path d="M1 8.5h3.2L6 5l2 8 2.4-10.5L12 8.5h3" fill="none" stroke="#bebebe" stroke-width="1.7" stroke-linejoin="round" stroke-linecap="round"/></svg>
""",
    "applet.js": r"""// TempCardio: апплет панели Cinnamon. Датчики сам не опрашивает: раз в 2 секунды
// читает маленький файл в памяти, который обновляет служба tempcardio.
const Applet = imports.ui.applet;
const PopupMenu = imports.ui.popupMenu;
const Settings = imports.ui.settings;
const Util = imports.misc.util;
const ByteArray = imports.byteArray;
const Gio = imports.gi.Gio;
const GLib = imports.gi.GLib;
const St = imports.gi.St;

const URL = "http://127.0.0.1:8787/";
const UNITS = { temp: "°C", load: "%", freq: "МГц", power: "Вт", fan: "об/мин" };
const GROUPS = [["temp", "Температура"], ["load", "Загрузка"], ["freq", "Частота"],
                ["power", "Мощность"], ["fan", "Вентиляторы"]];
const RED = "#f0625f";

class TempCardioApplet extends Applet.TextIconApplet {
    constructor(metadata, orientation, panelHeight, instanceId) {
        super(orientation, panelHeight, instanceId);
        this.setAllowedLayout(Applet.AllowedLayout.BOTH);
        this._icon = metadata.path + "/icon-symbolic.svg";
        this._file = Gio.file_new_for_path(GLib.get_user_runtime_dir() + "/tempcardio.json");
        this._data = null;
        this._rowsKey = "";
        this._rows = {};
        this._holdSwitch = 0;
        this._removed = false;

        this.settings = new Settings.AppletSettings(this, metadata.uuid, instanceId);
        this.settings.bind("panel-mode", "panelMode", () => this._showPanel());
        this.settings.bind("show-icon", "showIcon", () => this._showIcon());

        this.menuManager = new PopupMenu.PopupMenuManager(this);
        this.menu = new Applet.AppletPopupMenu(this, orientation);
        this.menuManager.addMenu(this.menu);
        this._buildMenu();
        this.menu.connect("open-state-changed", (m, open) => { if (open) this._showMenu(); });

        this._showIcon();
        this._showPanel();
        this._tick();
        this._timer = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 2, () => {
            this._tick();
            return GLib.SOURCE_CONTINUE;
        });
    }

    _showIcon() {
        if (this.showIcon) this.set_applet_icon_symbolic_path(this._icon);
        else this.hide_applet_icon();
    }

    _buildMenu() {
        let item = new PopupMenu.PopupBaseMenuItem({ reactive: false });
        this._box = new St.BoxLayout({ vertical: true, style: "spacing: 6px; width: 25em;" });
        this._title = new St.Label({ style: "font-weight: bold;" });
        this._graph = new St.DrawingArea({ style: "height: 90px;" });
        this._graph.connect("repaint", area => this._draw(area));
        this._list = new St.BoxLayout({ vertical: true, style: "spacing: 3px;" });
        this._box.add_child(this._title);
        this._box.add_child(this._graph);
        this._box.add_child(this._list);
        item.addActor(this._box, { expand: true, span: -1 });
        this.menu.addMenuItem(item);
        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this._open = new PopupMenu.PopupIconMenuItem("Открыть графики", "utilities-system-monitor", St.IconType.SYMBOLIC);
        this._open.connect("activate", () => Util.spawn(["xdg-open", URL]));
        this.menu.addMenuItem(this._open);
        this._switch = new PopupMenu.PopupSwitchMenuItem("Запись", false);
        this._switch.connect("toggled", (i, on) => this._setService(on));
        this.menu.addMenuItem(this._switch);
    }

    _setService(on) {
        this._holdSwitch = Date.now() + 6000;       // даём службе время запуститься
        try {
            let p = Gio.Subprocess.new(["systemctl", "--user", on ? "start" : "stop", "tempcardio"],
                                       Gio.SubprocessFlags.NONE);
            p.wait_check_async(null, (proc, res) => {
                if (this._removed) return;
                try { proc.wait_check_finish(res); }
                catch (e) {
                    this._holdSwitch = 0;
                    this._title.set_text("Не удалось переключить запись");
                    global.logError("TempCardio: " + e.message);
                }
                if (!on) { this._data = null; this._refresh(); }
            });
        } catch (e) { global.logError("TempCardio: " + e.message); }
    }

    _tick() {
        this._file.load_contents_async(null, (f, res) => {
            if (this._removed) return;
            let d = null;
            try {
                let [ok, bytes] = f.load_contents_finish(res);
                if (ok) d = JSON.parse(ByteArray.toString(bytes));
            } catch (e) { /* служба остановлена - файла нет */ }
            // после сна или сбоя в файле могут лежать старые числа
            if (d && Math.abs(Date.now() / 1000 - d.t) > 12) d = null;
            this._data = d;
            this._refresh();
        });
    }

    _refresh() {
        this._showPanel();
        if (this.menu.isOpen) this._showMenu();
    }

    _find(test) { return this._data ? this._data.metrics.find(test) : undefined; }
    _isHot(m) { return m && m.hot !== null && m.v >= m.hot; }

    _format(m, short) {
        let v = m.grp === "temp" || m.grp === "power" ? m.v.toFixed(short ? 0 : 1).replace(".", ",") : String(Math.round(m.v));
        return short && m.grp === "temp" ? v + "°" : v + " " + UNITS[m.grp];
    }

    _showPanel() {
        if (!this._data) {
            this.set_applet_label("–");
            this._applet_label.set_style(null);
            this.set_applet_tooltip("TempCardio: запись остановлена");
            return;
        }
        let cpu = this._find(m => m.key === this._data.cpu), main = cpu, extra = null;
        if (this.panelMode === "max" || !main) {
            main = this._data.metrics.filter(m => m.grp === "temp" && m.main)
                .sort((a, b) => b.v - a.v)[0];
        }
        if (this.panelMode === "cpu-fan") extra = this._find(m => m.grp === "fan");
        if (this.panelMode === "cpu-load") extra = this._find(m => m.key === "l:cpu");
        let text = main ? this._format(main, true) : "?";
        if (extra) {
            let vertical = this._orientation === St.Side.LEFT || this._orientation === St.Side.RIGHT;
            text += (vertical ? "\n" : "  ") + (vertical ? String(Math.round(extra.v)) : this._format(extra, true));
        }
        this.set_applet_label(text);
        this._applet_label.set_style(this._isHot(main) ? "color: " + RED + "; font-weight: bold;" : null);
        let tip = this._data.metrics.filter(m => m.grp === "temp" && m.main)
            .map(m => m.name + ": " + this._format(m)).join("\n");
        this.set_applet_tooltip(tip || "TempCardio: датчиков температуры не видно");
    }

    _showMenu() {
        let d = this._data;
        if (Date.now() > this._holdSwitch) this._switch.setToggleState(!!d);
        this._graph.visible = !!d && d.history.length > 1;
        this._list.visible = !!d;
        this._open.setSensitive(!!d);               // без службы страница не откроется
        this._title.visible = true;
        if (!d) { this._title.set_text("Запись остановлена"); return; }
        this._title.set_text("Процессор, последние 10 минут");
        this._title.visible = this._graph.visible;

        let order = m => /^t:(coretemp|k10temp|zenpower|x86)|:cpu$/.test(m.key) ? 0 : 1;
        let shown = d.metrics.filter(m => m.main).sort((a, b) => order(a) - order(b));
        let key = shown.map(m => m.key + m.name).join("|");
        if (key !== this._rowsKey) {
            this._rowsKey = key;
            this._rows = {};
            this._list.destroy_all_children();
            for (let [grp, title] of GROUPS) {
                let items = shown.filter(m => m.grp === grp);
                if (!items.length) continue;
                this._list.add_child(new St.Label({ text: title, style: "font-weight: bold; padding-top: 5px;" }));
                for (let m of items) {
                    let row = new St.BoxLayout({ style: "spacing: 12px;" });
                    let value = new St.Label();
                    row.add_child(new St.Label({ text: m.name, x_expand: true }));
                    row.add_child(value);
                    this._list.add_child(row);
                    this._rows[m.key] = value;
                }
            }
        }
        for (let m of shown) {
            let l = this._rows[m.key];
            l.set_text((this._isHot(m) ? "▲ " : "") + this._format(m));
            l.set_style(this._isHot(m) ? "color: " + RED + "; font-weight: bold;" : null);
        }
        this._graph.queue_repaint();
    }

    _draw(area) {
        let cr = area.get_context();
        try {
            let d = this._data;
            if (!d || d.history.length < 2) return;
            let [w, h] = area.get_surface_size(), c = area.get_theme_node().get_foreground_color();
            let k = global.ui_scale || 1, left = 34 * k, top = 8 * k, bottom = h - 8 * k;
            let vals = d.history.map(p => p[1]), lo = Math.min(...vals), hi = Math.max(...vals);
            if (hi - lo < 10) { let mid = (hi + lo) / 2; lo = mid - 5; hi = mid + 5; }
            lo = Math.floor(lo / 5) * 5; hi = Math.ceil(hi / 5) * 5;
            let X = t => left + (1 - (d.t - t) / 600) * (w - left - 3 * k);
            let Y = v => bottom - (v - lo) / (hi - lo) * (bottom - top);
            cr.setFontSize(11 * k);
            cr.setLineWidth(1);
            for (let v of [lo, hi]) {
                cr.setSourceRGBA(c.red / 255, c.green / 255, c.blue / 255, 0.2);
                cr.moveTo(left, Math.round(Y(v)) + 0.5); cr.lineTo(w, Math.round(Y(v)) + 0.5); cr.stroke();
                cr.setSourceRGBA(c.red / 255, c.green / 255, c.blue / 255, 0.75);
                cr.moveTo(0, Y(v) + 4 * k); cr.showText(v + "°");
            }
            let cpu = d.metrics.find(m => m.key === d.cpu), hot = cpu && cpu.hot !== null ? cpu.hot : Infinity;
            cr.setLineWidth(2 * k);
            for (let i = 1; i < d.history.length; i++) {
                let a = d.history[i - 1], b = d.history[i];
                if (b[0] - a[0] > 10) continue;     // пропуск записи
                if (Math.max(a[1], b[1]) >= hot) cr.setSourceRGBA(0.94, 0.38, 0.37, 1);
                else cr.setSourceRGBA(0.2, 0.55, 0.93, 1);
                cr.moveTo(X(a[0]), Y(a[1])); cr.lineTo(X(b[0]), Y(b[1])); cr.stroke();
            }
        } finally { cr.$dispose(); }
    }

    on_applet_clicked() { this.menu.toggle(); }

    on_orientation_changed(orientation) {
        this._orientation = orientation;
        this._showPanel();
    }

    on_applet_removed_from_panel() {
        this._removed = true;
        if (this._timer) GLib.source_remove(this._timer);
        this._timer = 0;
        this.settings.finalize();
    }
}

function main(metadata, orientation, panelHeight, instanceId) {
    return new TempCardioApplet(metadata, orientation, panelHeight, instanceId);
}
""",
}

PAGE = r"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8"><title>TempCardio</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="data:,">
<style>
:root{color-scheme:light;--page:#f5f5f4;--card:#fff;--ink:#191919;--mut:#666;--grid:#e8e8e6;--line:#d6d6d3;
--hot:#dc3c3d;--s1:#257de0;--s2:#f47230;--s3:#00b894;--s4:#f2a600;--s5:#ee7fac;--s6:#008a17;--s7:#6a4ce2;--s8:#ec4647}
@media(prefers-color-scheme:dark){:root{color-scheme:dark;--page:#111;--card:#191919;--ink:#efefef;--mut:#9c9c9c;--grid:#2a2a2a;--line:#3a3a3a;
--s1:#338ced;--s2:#e76624;--s3:#00a888;--s4:#d28e05;--s5:#e24d8b;--s6:#0aac23;--s7:#9887ef;--s8:#eb6263}}
*{box-sizing:border-box}body{margin:0;background:var(--page);color:var(--ink);font:15px/1.45 Ubuntu,system-ui,sans-serif}
main{max-width:1280px;margin:0 auto;padding:20px}
h1{font-size:20px;margin:0}h2{font-size:15px;margin:0;font-weight:600}
.bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:14px 0}
.sp{flex:1}.mut{color:var(--mut)}
button,.btn{font:inherit;color:var(--ink);background:var(--card);border:1px solid var(--line);border-radius:6px;padding:5px 11px;cursor:pointer;text-decoration:none}
button:hover,.btn:hover{border-color:var(--mut)}button[aria-pressed=true]{background:var(--ink);color:var(--card);border-color:var(--ink)}
:focus-visible{outline:2px solid var(--s1);outline-offset:2px}
.card{background:var(--card);border:1px solid var(--grid);border-radius:8px;padding:14px 16px;margin-bottom:12px}
.head{display:flex;flex-wrap:wrap;gap:4px 14px;align-items:center;margin-bottom:8px}
.lg{border:0;background:none;padding:2px 4px;font-size:14px;display:inline-flex;align-items:center;gap:6px}
.lg i{width:14px;height:3px;border-radius:2px;background:var(--c)}.lg[aria-pressed=true]{background:none;color:var(--ink)}
.lg[aria-pressed=false]{color:var(--mut);text-decoration:line-through}.lg[aria-pressed=false] i{background:var(--line)}
canvas{display:block;width:100%;cursor:crosshair;touch-action:pan-y}
#tip{position:fixed;pointer-events:none;background:var(--card);border:1px solid var(--line);border-radius:6px;padding:8px 10px;font-size:13px;box-shadow:0 3px 12px #0003;display:none;z-index:5;max-width:320px}
#tip div{display:flex;gap:8px;align-items:center}#tip i{width:10px;height:3px;background:var(--c);flex:none}#tip b{margin-left:auto;padding-left:12px;font-variant-numeric:tabular-nums}

.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px;margin-top:8px}
th{font-weight:500;color:var(--mut);text-align:right}td{text-align:right;font-variant-numeric:tabular-nums}
th:first-child,td:first-child{text-align:left}th,td{padding:5px 6px;border-bottom:1px solid var(--grid);white-space:nowrap}
#msg{display:none}td.hot{color:var(--hot);font-weight:600}
</style></head><body><main>
<div class="bar" style="margin-top:0"><h1>TempCardio</h1><span class="mut" id="range"></span><span class="sp"></span><span class="mut" id="state" role="status"></span></div>
<div class="bar" id="ctl"></div>
<div class="card" id="msg"></div>
<div id="charts"></div>
<div class="tables">
<section class="card"><h2>За выбранный период</h2><div class="scroll"><table id="stats"></table></div></section>
<section class="card"><h2>По программам</h2><div class="mut" style="font-size:13px">Программа, которая в тот момент сильнее всех грузила процессор</div><div class="scroll"><table id="apps"></table></div></section>
</div></main><div id="tip"></div>
<script>
const $=id=>document.getElementById(id),css=n=>getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const G=[['temp','Температура','°C',300],['load','Загрузка','%',130],['freq','Частота','МГц',130],['power','Мощность','Вт',130],['fan','Вентиляторы','об/мин',130]];
const R=[['15 мин',900],['1 ч',3600],['3 ч',10800],['12 ч',43200],['24 ч',86400],['7 дн',604800],['30 дн',2592000]];
const L=48,RP=10,now=()=>Math.floor(Date.now()/1000);
let span=3600,end=null,D=null,hover=null,drag=null,vis={},seq=0,appsAt=0;
try{vis=JSON.parse(localStorage.tcVis||'{}')}catch(e){}
const shown=m=>m.key in vis?vis[m.key]:!!m.main;
const el=(t,p={},...k)=>{const e=document.createElement(t);for(const a in p)a.startsWith('on')?e[a]=p[a]:a=='style'?e.style.cssText=p[a]:e.setAttribute(a,p[a]);e.append(...k);return e};
const win=()=>{const b=end??now();return[b-span,b]};
const fmt=(t,s)=>new Date(t*1000).toLocaleString('ru',span>=86400||s==2?{day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit',...(s?{second:'2-digit'}:{})}:{hour:'2-digit',minute:'2-digit',...(s||span<600?{second:'2-digit'}:{})});
const num=(v,g)=>v==null?'–':g=='temp'||g=='power'?v.toFixed(1).replace('.',','):Math.round(v).toLocaleString('ru');
function dur(s){const h=Math.floor(s/3600),m=Math.round(s%3600/60);return h?h+' ч '+m+' мин':m?m+' мин':s+' с'}
function go(s,e){span=Math.max(60,Math.round(s));end=e==null||e>=now()?null:Math.round(e);hover=null;ctl();load(true)}
function ctl(){const[a,b]=win();$('ctl').replaceChildren(
 ...R.map(([n,s])=>el('button',{'aria-pressed':span==s,onclick:()=>go(s,null)},n)),el('span',{class:'sp'}),
 el('button',{onclick:()=>go(span,(end??now())-span*.75),'aria-label':'Раньше',title:'Раньше'},'←'),
 el('button',{onclick:()=>go(span,(end??now())+span*.75),'aria-label':'Позже',title:'Позже'},'→'),
 el('button',{'aria-pressed':end==null,onclick:()=>go(span,null)},'Сейчас'),
 el('a',{class:'btn',href:`/api/csv?a=${a}&b=${b}`,download:''},'Скачать CSV'));
 $('range').textContent=fmt(a,2)+' – '+(end==null?'сейчас':fmt(b,2))}
async function load(full){const n=++seq,[a,b]=win();try{
 const d=await(await fetch(`/api/data?a=${a}&b=${b}`)).json();if(n!=seq)return;D=d;
 $('state').textContent=d.metrics.some(m=>m.pts.length&&d.now-m.pts.at(-1)[0]<3*d.step+15)||end!=null?'● Запись идёт':'Жду данные…';
 render();
 if(full||Date.now()-appsAt>30000){appsAt=Date.now();const r=await(await fetch(`/api/apps?a=${a}&b=${b}`)).json();if(n==seq||!full)apps(r)}
}catch(e){if(n==seq)$('state').textContent='Нет связи с программой записи'}}
let sig='';
function render(){
 const has=D.metrics.filter(m=>m.pts.length);G.forEach(([g])=>{let n=3,cpu=0,gpu=0;D.metrics.filter(m=>m.grp==g).forEach(m=>{let i;if(!cpu&&/coretemp|k10temp|zenpower|x86_pkg|:cpu$/.test(m.key))i=cpu=1;else if(!gpu&&/nvidia|nouveau|amdgpu/.test(m.key))i=gpu=2;else i=n++;m.c=i<9?`--s${i}`:'--mut'})});
 const empty=!has.length;$('msg').style.display=empty?'block':'none';
 $('msg').textContent='За этот период записей нет.'+(D.first?' История начинается '+new Date(D.first*1000).toLocaleString('ru')+'.':' Первые точки появятся через несколько секунд.');
 const s=has.map(m=>m.id+shown(m)).join();
 if(s!=sig){sig=s;$('charts').replaceChildren(...G.filter(g=>has.some(m=>m.grp==g[0])).map(([g,t,u,h])=>{
  const c=el('canvas',{'data-g':g,style:`height:${h+(g=='temp'?30:0)}px`,role:'img','aria-label':t+', '+u+'. Значения в таблице ниже'});bind(c);
  return el('section',{class:'card'},el('div',{class:'head'},el('h2',{},t+', '+u),el('span',{class:'sp'}),...has.filter(m=>m.grp==g).map(m=>el('button',{class:'lg','aria-pressed':shown(m),style:`--c:var(${m.c})`,onclick:()=>{vis[m.key]=!shown(m);try{localStorage.tcVis=JSON.stringify(vis)}catch(e){}render()}},el('i'),m.name))),c)}))}
 draw();
 const rows=has.map(m=>{let lo=1/0,hi=-1/0,s=0,n=0,at=0,hs=0;for(const p of m.pts){lo=Math.min(lo,p[1]);if(p[3]>hi){hi=p[3];at=p[0]}s+=p[2]*p[4];n+=p[4];hs+=p[5]}const g=G.find(g=>g[0]==m.grp);return[G.indexOf(g),el('tr',{},el('td',{},m.name+', '+g[2]),...[m.pts.at(-1)[2],lo,s/n,hi].map(v=>el('td',m.hot!=null&&v>=m.hot?{class:'hot'}:{},num(v,m.grp))),el('td',{},fmt(at)),el('td',m.src?{title:'Источник: '+m.src}:{},m.lim?num(m.lim,'x'):'–'),el('td',{},m.hot==null?'–':hs?dur(hs*D.iv)+' (от '+Math.round(m.hot)+' °C)':'нет'))]}).sort((a,b)=>a[0]-b[0]);
 $('stats').replaceChildren(el('tr',{},...['Датчик',end==null?'Сейчас':'В конце','Мин','Средн','Макс','Когда макс','Предел','Горячо'].map(x=>el('th',{},x))),...rows.map(r=>r[1]))}
function apps(r){const c=v=>v?Math.round(v[0])+' / '+Math.round(v[1]):'–';$('apps').replaceChildren(el('tr',{},...['Программа','Время','Процессор, °C','Видеокарта, °C'].map(x=>el('th',{},x))),...r.map(x=>el('tr',{},el('td',{},x.app),el('td',{},dur(x.sec)),el('td',{},c(x.cpu)),el('td',{},c(x.gpu)))),...(r.length?[el('tr',{},el('td',{class:'mut',colspan:4},'Температуры: средняя / максимальная'))]:[el('tr',{},el('td',{class:'mut',colspan:4},'Пока нет заметной нагрузки'))]))}
function ticks(lo,hi,n){const r=(hi-lo)/n,p=10**Math.floor(Math.log10(r)),s=[1,2,5,10].find(k=>k*p>=r)*p,o=[];for(let v=Math.floor(lo/s)*s;v<hi+s;v+=s)o.push(v);return o}
const X=(t,w)=>L+(t-D.a)/(D.b-D.a)*(w-L-RP);
function draw(){if(!D)return;document.querySelectorAll('canvas').forEach(c=>{
 const g=c.dataset.g,w=c.clientWidth,H=c.clientHeight,dp=devicePixelRatio||1;c.width=w*dp;c.height=H*dp;const x=c.getContext('2d');x.scale(dp,dp);x.font='12px Ubuntu,system-ui,sans-serif';
 const strip=g=='temp'?30:0,top=g=='temp'?22:8,bot=H-22-strip,ms=D.metrics.filter(m=>m.grp==g&&m.pts.length&&shown(m));
 let lo=1/0,hi=-1/0;ms.forEach(m=>m.pts.forEach(p=>{lo=Math.min(lo,p[1]);hi=Math.max(hi,p[3])}));
 if(!ms.length){lo=0;hi=100}if(g=='load'){lo=0;hi=100}else if(g!='temp')lo=0;else if(hi-lo<10){hi+=5;lo-=5}if(hi<=lo)hi=lo+1;
 const lims=[];if(g=='temp')ms.filter(m=>m.lim&&!/nvme/.test(m.key)).forEach(m=>{const l=lims.find(l=>l.v==m.lim);l?l.n++:lims.push({v:m.lim,name:m.name,n:1});hi=Math.max(hi,m.lim)});
 const ty=g=='load'?[0,50,100]:ticks(lo,hi,g=='temp'?6:2);lo=ty[0];hi=ty.at(-1);const Y=v=>bot-(v-lo)/(hi-lo)*(bot-top);
 x.lineWidth=1;x.textBaseline='middle';x.textAlign='right';ty.forEach(v=>{x.strokeStyle=css('--grid');x.beginPath();const y=Math.round(Y(v))+.5;x.moveTo(L,y);x.lineTo(w-RP,y);x.stroke();x.fillStyle=css('--mut');x.fillText(v.toLocaleString('ru'),L-8,y)});
 const st=[10,30,60,120,300,600,1800,3600,7200,14400,21600,43200,86400,172800,432000].find(s=>(D.b-D.a)/s<=w/105)||864e3,off=new Date(D.a*1000).getTimezoneOffset()*60;
 x.textAlign='center';for(let t=Math.ceil((D.a-off)/st)*st+off;t<=D.b;t+=st){const q=X(t,w);if(q<L+30||q>w-35)continue;x.fillText(fmt(t),q,H-9)}
 ms.forEach(m=>{const col=css(m.c);let seg=[];const out=()=>{if(!seg.length)return;x.fillStyle=col;x.globalAlpha=.18;x.beginPath();seg.forEach((p,i)=>x[i?'lineTo':'moveTo'](X(p[0],w),Y(p[3])));[...seg].reverse().forEach(p=>x.lineTo(X(p[0],w),Y(p[1])));x.fill();x.globalAlpha=1;
  if(seg.length==1){x.beginPath();x.arc(X(seg[0][0],w),Y(seg[0][2]),1.5,0,7);x.fill()}else{x.strokeStyle=col;x.lineWidth=2;x.lineJoin='round';x.beginPath();seg.forEach((p,i)=>x[i?'lineTo':'moveTo'](X(p[0],w),Y(p[2])));x.stroke()}seg=[]};
  m.pts.forEach(p=>{if(seg.length&&p[0]-seg.at(-1)[0]>m.gap)out();seg.push(p)});out()});
 const red=css('--hot');x.lineCap='round';
 ms.filter(m=>m.hot!=null).forEach(m=>{x.strokeStyle=red;x.lineWidth=4;x.beginPath();let prev=null;m.pts.forEach(p=>{if(p[3]<m.hot){prev=null;return}const q=X(p[0],w);if(prev!=null&&p[0]-prev<=m.gap)x.lineTo(q,Y(p[3]));else{x.moveTo(q,Y(p[3]));x.lineTo(q+.1,Y(p[3]))}prev=p[0]});x.stroke()});x.lineCap='butt';
 lims.forEach(l=>{const y=Math.round(Y(l.v))+.5;x.strokeStyle=red;x.lineWidth=1.5;x.setLineDash([7,5]);x.beginPath();x.moveTo(L,y);x.lineTo(w-RP,y);x.stroke();x.setLineDash([]);x.fillStyle=css('--ink');x.textAlign='left';x.fillText('Предел '+l.v+' °C'+(lims.length>1?' · '+l.name:''),L+6,y-9)});
 if(g=='temp'){let b=null;ms.forEach(m=>m.pts.forEach(p=>{if(!b||p[3]>b.p[3])b={p,m}}));if(b){const h=b.m.hot!=null&&b.p[3]>=b.m.hot,q=X(b.p[0],w),y=Y(b.p[3]),t='Пик '+num(b.p[3],g)+' °C';x.beginPath();x.arc(q,y,4.5,0,7);x.fillStyle=h?red:css('--ink');x.fill();x.strokeStyle=css('--card');x.lineWidth=2;x.stroke();
  const tw=x.measureText(t).width,right=q+tw+22<w-RP,bx=right?q+9:q-tw-19;let by=y-10;const c=lims.find(l=>by-9<Y(l.v)+2&&by+9>Y(l.v)-18);if(c)by=bx>L+(lims.length>1?330:110)?Y(c.v)-11:y+16;x.fillStyle=css('--card');x.globalAlpha=.88;x.fillRect(bx,by-9,tw+10,18);x.globalAlpha=1;x.fillStyle=css('--ink');x.textAlign='left';x.fillText(t,bx+5,by)}}
 if(strip){D.apps.forEach(([a,b,n])=>{const p=Math.max(L,X(a,w)),q=Math.min(w-RP,X(b,w));if(q-p<1)return;x.fillStyle=css('--grid');x.fillRect(p,bot+8,Math.max(1,q-p-2),18);if(q-p>34){x.save();x.beginPath();x.rect(p,bot+8,q-p-4,18);x.clip();x.fillStyle=css('--ink');x.textAlign='left';x.fillText(n,p+6,bot+17.5);x.restore()}})}
 if(drag){x.fillStyle=css('--s1');x.globalAlpha=.15;x.fillRect(Math.min(...drag),top,Math.abs(drag[1]-drag[0]),bot-top);x.globalAlpha=1}
 if(hover!=null){const q=X(hover,w);x.strokeStyle=css('--mut');x.lineWidth=1;x.beginPath();x.moveTo(q,top);x.lineTo(q,bot);x.stroke();ms.forEach(m=>{const p=near(m);if(p){x.beginPath();x.arc(X(p[0],w),Y(p[2]),4,0,7);x.fillStyle=css(m.c);x.fill();x.strokeStyle=css('--card');x.lineWidth=2;x.stroke()}})}
})}
function near(m){let l=0,h=m.pts.length-1;while(l<h){const k=l+h>>1;m.pts[k][0]<hover?l=k+1:h=k}let p=m.pts[l];const q=m.pts[l-1];if(q&&hover-q[0]<Math.abs(p[0]-hover))p=q;return Math.abs(p[0]-hover)<=m.gap?p:null}
function bind(c){const T=px=>{const w=c.clientWidth;return D.a+(Math.min(w-RP,Math.max(L,px))-L)/(w-L-RP)*(D.b-D.a)};
 c.onpointerdown=e=>{if(e.button)return;c.setPointerCapture(e.pointerId);drag=[e.offsetX,e.offsetX]};
 c.onpointermove=e=>{if(!D)return;if(drag)drag[1]=Math.min(c.clientWidth-RP,Math.max(L,e.offsetX));hover=T(e.offsetX);draw();tip(e)};
 c.onpointerup=()=>{const d=drag;drag=null;if(d&&Math.abs(d[1]-d[0])>8){const a=T(Math.min(...d)),b=T(Math.max(...d));$('tip').style.display='none';go(b-a,b)}else draw()};
 c.onpointercancel=()=>{drag=null;draw()};c.onpointerleave=()=>{if(!drag){hover=null;$('tip').style.display='none';draw()}}}
function tip(e){const k=[el('div',{class:'mut'},fmt(hover,1))],a=D.apps.find(s=>s[0]<=hover&&hover<s[1]);if(a)k.push(el('div',{},a[2]));
 for(const[g,t,u]of G)D.metrics.filter(m=>m.grp==g&&m.pts.length&&shown(m)).forEach(m=>{const p=near(m);if(p)k.push(el('div',{style:`--c:var(${m.c})`},el('i'),(g=='temp'?'':t+': ')+m.name,el('b',{},num(p[2],g)+' '+u+(g=='temp'&&p[3]-p[2]>=1?' (до '+Math.round(p[3])+')':''))))});
 const b=$('tip');b.replaceChildren(...k);b.style.display='block';const r=b.getBoundingClientRect();b.style.left=(e.clientX+16+r.width>innerWidth?e.clientX-r.width-16:e.clientX+16)+'px';b.style.top=Math.max(6,Math.min(innerHeight-r.height-6,e.clientY-20))+'px'}
let last=0;setInterval(()=>{if(end!=null||document.hidden||drag||Date.now()-last<(span<=3600?2000:span<=86400?10000:60000))return;last=Date.now();ctlRange();load()},1000);
function ctlRange(){const[a,b]=win();$('range').textContent=fmt(a,2)+' – сейчас';const l=document.querySelector('a.btn');if(l)l.href=`/api/csv?a=${a}&b=${b}`}
onresize=draw;matchMedia('(prefers-color-scheme:dark)').onchange=draw;ctl();load(true);
</script></body></html>
"""

if __name__ == "__main__":
    cmds = dict(run=cmd_run, limit=cmd_limit, sensors=cmd_sensors, install=cmd_install, uninstall=cmd_uninstall)
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd not in cmds:
        sys.exit(__doc__)
    cmds[cmd]()

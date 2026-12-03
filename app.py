"""
Garmin Dashboard – Backend Flask
Lancer : python app.py  →  http://localhost:5000
"""
import os, json, zipfile, tempfile, subprocess, sqlite3, re, base64, uuid, threading, hashlib, time
from pathlib import Path
from datetime import datetime, timezone
from flask import Flask, render_template, request, jsonify, send_from_directory
import rarfile

# Charger .env si présent (ANTHROPIC_API_KEY, etc.)
_env_file = Path(__file__).parent / ".env"
if _env_file.exists():
    for _line in _env_file.read_text(encoding="utf-8").splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _, _v = _line.partition("=")
            os.environ[_k.strip()] = _v.strip()

try:
    import anthropic as _anthropic
    _ANTHROPIC_AVAILABLE = True
except ImportError:
    _ANTHROPIC_AVAILABLE = False

try:
    from openai import OpenAI as _OpenAI
    _OPENAI_AVAILABLE = True
except ImportError:
    _OPENAI_AVAILABLE = False

try:
    from garminconnect import Garmin as _GarminConnect
    _GARMIN_AVAILABLE = True
except ImportError:
    _GARMIN_AVAILABLE = False

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 500 * 1024 * 1024
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", os.urandom(24).hex())

# Le HTML ne doit jamais etre mis en cache (les JS/CSS sont versionnes via ?v=hash)
@app.after_request
def _no_html_cache(resp):
    if resp.mimetype == "text/html":
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
    return resp

def _file_hash(path):
    try:
        with open(path, 'rb') as f:
            return hashlib.md5(f.read()).hexdigest()[:8]
    except:
        return '0'

def _dir_hash(directory):
    """Hash combiné du CONTENU des fichiers du dossier — change dès qu'un fichier est modifié.
    (Ne PAS utiliser les mtimes : Docker peut les normaliser entre deux builds.)"""
    import glob as _glob
    h = hashlib.md5()
    for path in sorted(_glob.glob(os.path.join(directory, '**', '*.*'), recursive=True)):
        try:
            with open(path, 'rb') as f:
                h.update(f.read())
        except Exception:
            pass
    return h.hexdigest()[:8]

# Calculé une seule fois au démarrage (les fichiers ne changent pas en cours d'exécution)
_STATIC_BASE = os.path.dirname(os.path.abspath(__file__))
_CSS_V = _dir_hash(os.path.join(_STATIC_BASE, 'static', 'css'))
_JS_V  = _dir_hash(os.path.join(_STATIC_BASE, 'static', 'js'))

@app.context_processor
def inject_static_version():
    return {'css_v': _CSS_V, 'js_v': _JS_V}

# DATA_DIR : répertoire persistant (volume Railway) ou local par défaut
DATA_DIR       = Path(os.environ.get("DATA_DIR", Path(__file__).parent))
DATABASE       = DATA_DIR / "garmin_data.db"
MEALS_DIR      = DATA_DIR / "meals"
GARMIN_TOKENS  = DATA_DIR / ".garmin_tokens"
MEALS_DIR.mkdir(parents=True, exist_ok=True)

# En production, servir les photos via Flask (Railway n'a pas de static externe)
@app.route("/static/meals/<path:filename>")
def serve_meal_image(filename):
    return send_from_directory(MEALS_DIR, filename)

# ──────────────────────────────────────────────
# SQLITE PERSISTENCE
# ──────────────────────────────────────────────
def init_db():
    with sqlite3.connect(DATABASE) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS latest(
            id INTEGER PRIMARY KEY CHECK(id=1),
            imported_at TEXT,
            data TEXT
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS training_week(
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            uploaded_at TEXT,
            week_label  TEXT,
            sessions    TEXT
        )""")
        # Historique des séances par jour : survit aux réécritures du plan
        # (la routine « Coach matin » remplace le plan en place chaque jour)
        c.execute("""CREATE TABLE IF NOT EXISTS training_log(
            date       TEXT PRIMARY KEY,
            title      TEXT,
            color      TEXT,
            updated_at TEXT
        )""")
        # Notes du coach : matériel, résultats des séances, règles données par Stef.
        # Lues par la routine « Coach matin » à chaque passage (GET /api/coach-notes).
        c.execute("""CREATE TABLE IF NOT EXISTS coach_notes(
            id         INTEGER PRIMARY KEY CHECK(id=1),
            content    TEXT,
            updated_at TEXT
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS meals(
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            analyzed_at TEXT,
            meal_date   TEXT,
            description TEXT,
            calories    INTEGER,
            proteines   INTEGER,
            glucides    INTEGER,
            lipides     INTEGER,
            fibres      INTEGER,
            confiance   TEXT,
            aliments    TEXT,
            image_file  TEXT
        )""")
        # ── Flashcards ──
        c.execute("""CREATE TABLE IF NOT EXISTS fc_decks(
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL UNIQUE,
            created_at TEXT,
            anki_name  TEXT
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS fc_cards(
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            deck_id       INTEGER REFERENCES fc_decks(id) ON DELETE CASCADE,
            front         TEXT NOT NULL,
            back          TEXT NOT NULL,
            anki_note_id  INTEGER,
            interval      INTEGER DEFAULT 1,
            ease_factor   REAL    DEFAULT 2.5,
            repetitions   INTEGER DEFAULT 0,
            due_date      TEXT    DEFAULT (date('now')),
            last_reviewed TEXT,
            total_reviews INTEGER DEFAULT 0,
            correct_reviews INTEGER DEFAULT 0
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS habits(
            date  TEXT NOT NULL,
            habit TEXT NOT NULL,
            PRIMARY KEY (date, habit)
        )""")
        # Mesures à ignorer à l'affichage (ex. FC repos d'une nuit sans montre).
        # Stockées à part : la sync Garmin réécrit les 30 derniers jours et
        # ramènerait sinon la valeur faussée.
        c.execute("""CREATE TABLE IF NOT EXISTS metric_exclusions(
            date   TEXT NOT NULL,
            metric TEXT NOT NULL,
            PRIMARY KEY (date, metric)
        )""")

# Historique conservé : 400 jours couvrent la heatmap (365 j) et les comparaisons.
HISTORY_DAYS = 400

def _merge_by_date(old: list, new: list) -> list:
    """Fusionne deux listes datées ; à date égale, la nouvelle entrée gagne.
    Les activités (plusieurs par jour) sont clées sur date + type + durée :
    le nom diffère entre l'export Garmin et l'API pour une même séance."""
    def key(item):
        if "type" in item and "duration_min" in item:
            return (item.get("date"), item.get("type"), round(item.get("duration_min") or 0))
        return item.get("date")
    by_key = {key(i): i for i in old if i.get("date")}
    for i in new:
        if i.get("date"):
            by_key[key(i)] = i
    return sorted(by_key.values(), key=lambda x: x["date"])

def merge_garmin_data(existing: dict | None, new: dict) -> dict:
    """Fusionne des données Garmin nouvelles dans l'existant, sans jamais
    perdre l'historique (l'auto-sync ne récupère que 30 jours)."""
    from datetime import date as _date, timedelta
    existing = existing or {}
    cutoff = (_date.today() - timedelta(days=HISTORY_DAYS)).isoformat()
    merged = {}
    for k in ("wellness", "sleep", "activities"):
        rows = _merge_by_date(existing.get(k, []), new.get(k) or [])
        merged[k] = [r for r in rows if r["date"] >= cutoff]
    merged["customer"] = new.get("customer") or existing.get("customer", {})
    merged["weight"] = _merge_by_date(existing.get("weight", []), new.get("weight") or [])
    return merged

def load_exclusions() -> list:
    with sqlite3.connect(DATABASE) as c:
        return [{"date": d, "metric": m} for d, m in
                c.execute("SELECT date, metric FROM metric_exclusions ORDER BY date")]

def apply_exclusions(data: dict | None) -> dict | None:
    """Neutralise à l'affichage les mesures déclarées faussées.
    'restingHR' efface aussi minHR, sinon le front retombe sur minHR."""
    if not data:
        return data
    excl = load_exclusions()
    if not excl:
        return data
    by_date = {}
    for e in excl:
        by_date.setdefault(e["date"], set()).add(e["metric"])
    for w in data.get("wellness", []):
        for metric in by_date.get(w.get("date"), ()):
            if metric == "restingHR":
                w["restingHR"] = None
                w["minHR"] = None
            elif metric != "sleep":
                w[metric] = None
    data["sleep"] = [s for s in data.get("sleep", [])
                     if "sleep" not in by_date.get(s.get("date"), ())]
    return data

def save_to_db(data: dict):
    with sqlite3.connect(DATABASE) as c:
        c.execute("""INSERT INTO latest(id,imported_at,data) VALUES(1,?,?)
            ON CONFLICT(id) DO UPDATE SET
                imported_at=excluded.imported_at,
                data=excluded.data""",
            [datetime.now(timezone.utc).isoformat(), json.dumps(data, ensure_ascii=False)])

def load_from_db() -> dict | None:
    try:
        with sqlite3.connect(DATABASE) as c:
            row = c.execute("SELECT data FROM latest WHERE id=1").fetchone()
            return json.loads(row[0]) if row else None
    except Exception:
        return None

init_db()

# ──────────────────────────────────────────────
# RAR READER
# ──────────────────────────────────────────────
_UNRAR_CANDIDATES = [
    r"C:\Program Files\WinRAR\unrar.exe",
    r"C:\Program Files (x86)\WinRAR\unrar.exe",
    "unrar", "bsdtar",
]

def _find_unrar():
    for c in _UNRAR_CANDIDATES:
        try:
            subprocess.run([c], capture_output=True)
            return c
        except FileNotFoundError:
            continue
    return None

_UNRAR_TOOL = _find_unrar()
if _UNRAR_TOOL:
    rarfile.UNRAR_TOOL = _UNRAR_TOOL

def extract_all_from_rar(path: str) -> dict[str, bytes]:
    if _UNRAR_TOOL:
        try:
            files = {}
            with rarfile.RarFile(path) as rf:
                for name in rf.namelist():
                    if name.endswith(".json"):
                        files[name] = rf.read(name)
            return files
        except Exception:
            pass
    with tempfile.TemporaryDirectory() as tmp:
        r = subprocess.run(["tar", "-xf", path, "-C", tmp], capture_output=True)
        if r.returncode != 0:
            raise RuntimeError("Impossible d'extraire le RAR. Installez WinRAR ou 7-Zip.")
        files = {}
        for root, _, fnames in os.walk(tmp):
            for fn in fnames:
                if fn.endswith(".json"):
                    fp = os.path.join(root, fn)
                    rel = os.path.relpath(fp, tmp).replace("\\", "/")
                    with open(fp, "rb") as f:
                        files[rel] = f.read()
        return files

def extract_all_from_zip(path: str) -> dict[str, bytes]:
    files = {}
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            if name.endswith(".json"):
                files[name] = z.read(name)
    return files

# ──────────────────────────────────────────────
# PARSEURS GARMIN
# ──────────────────────────────────────────────
def _stress_avg(uds):
    s = uds.get("allDayStress") or {}
    for agg in s.get("aggregatorList", []):
        if agg.get("type") == "TOTAL":
            return agg.get("averageStressLevel")
    return None

def _body_battery(uds):
    # Try dynamic summary list first
    bb = uds.get("bodyBatteryDynamicSummaryList") or []
    if bb:
        vals = [b.get("bodyBatteryLevel") for b in bb if b.get("bodyBatteryLevel") is not None]
        if vals:
            return max(vals)
    # Fallback to scalar fields (varies by export version)
    for key in ("bodyBatteryChargeMax", "maxBodyBattery", "bodyBatteryHighestValue",
                "highBodyBattery", "endBodyBattery"):
        v = uds.get(key)
        if v is not None:
            return int(v)
    return None

def parse_wellness(files: dict) -> list:
    rows = []
    for name, raw in files.items():
        if "DI-Connect-Aggregator/UDSFile_" in name:
            try:
                data = json.loads(raw)
                if isinstance(data, list):
                    rows.extend(data)
            except Exception:
                pass
    rows.sort(key=lambda x: x.get("calendarDate", ""))
    out = []
    for x in rows:
        if not x.get("totalSteps"):
            continue
        out.append({
            "date":                x["calendarDate"],
            "steps":               x.get("totalSteps", 0),
            "calories":            round(x.get("totalKilocalories", 0) or 0),
            "restingHR":           (x.get("restingHeartRate")
                                    or x.get("averageRestingHeartRate")
                                    or x.get("restingHr")
                                    or x.get("minAvgHeartRate")),      # FC repos Garmin (moy. sommeil)
            "minHR":               x.get("minHeartRate"),              # min absolu (gardé pour compat)
            "maxHR":               x.get("maxHeartRate"),
            "stress":              _stress_avg(x),
            "distance_m":          x.get("totalDistanceMeters", 0),
            "activeSeconds":       x.get("activeSeconds", 0),
            "highlyActiveSeconds": x.get("highlyActiveSeconds", 0),
            "bodyBattery":         _body_battery(x),
            "hrv":                 x.get("hrv5MinHigh") or x.get("lastNightHrvScore") or x.get("hrvScore"),
        })
    return out[-365:]  # 1 an

def parse_weight(files: dict) -> list:
    """Parse weight / body composition data from Garmin ZIP export."""
    rows = []
    for name, raw in files.items():
        if any(k in name.lower() for k in ("weight", "body_comp", "bodycomposition")):
            try:
                data = json.loads(raw)
                if isinstance(data, list):
                    rows.extend(data)
            except Exception:
                pass
    rows.sort(key=lambda x: x.get("calendarDate") or x.get("date") or "")
    out, seen = [], set()
    for r in rows:
        date = r.get("calendarDate") or r.get("date", "")
        if not date or date in seen:
            continue
        w = r.get("weight")
        if w is None:
            continue
        # Garmin stores weight in grams (e.g. 80500 = 80.5 kg)
        if w > 100000:      w_kg = round(w / 1e6, 1)   # milligrams
        elif w > 1000:      w_kg = round(w / 1000, 1)  # grams
        else:               w_kg = round(w, 1)          # already kg
        if not (20 < w_kg < 300):
            continue
        seen.add(date)
        bmi = r.get("bmi")
        out.append({"date": date, "weight_kg": w_kg, "bmi": round(bmi, 1) if bmi else None})
    return out[-365:]

def parse_activities(files: dict) -> list:
    acts = []
    for name, raw in files.items():
        if "summarizedActivities" in name:
            try:
                d = json.loads(raw)
                if isinstance(d, list) and d:
                    acts = d[0].get("summarizedActivitiesExport", [])
                    break
            except Exception:
                pass
    acts.sort(key=lambda x: x.get("beginTimestamp", 0), reverse=True)
    out = []
    for act in acts[:300]:
        ts    = act.get("beginTimestamp", 0) / 1000
        dur_s = (act.get("duration") or 0) / 1000
        dist_km = round((act.get("distance") or 0) / 100000, 2)
        out.append({
            "date":         datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d"),
            "type":         act.get("activityType"),
            "name":         act.get("name"),
            "duration_min": round(dur_s / 60),
            "distance_km":  dist_km,
            "calories":     round(act.get("calories") or 0),
            "maxHR":        act.get("maxHr"),
            "avgHR":        act.get("averageHr"),
            "vo2max":       act.get("vO2MaxValue"),
        })
    return out

def parse_sleep(files: dict) -> list:
    rows = []
    for name, raw in files.items():
        if "sleepData" in name:
            try:
                data = json.loads(raw)
                if isinstance(data, list):
                    rows.extend(data)
            except Exception:
                pass
    rows.sort(key=lambda x: x.get("calendarDate", ""))
    out = []
    for s in rows:
        deep  = s.get("deepSleepSeconds",  0) or 0
        light = s.get("lightSleepSeconds", 0) or 0
        rem   = s.get("remSleepSeconds",   0) or 0
        awake = s.get("awakeSleepSeconds", 0) or 0
        if deep + light < 3600:
            continue
        inbed = 0
        # Prioritise local timestamps (user's timezone) over GMT
        start_str = (s.get("sleepStartTimestampLocal") or s.get("sleepStartTimestampGMT") or "")
        end_str   = (s.get("sleepEndTimestampLocal")   or s.get("sleepEndTimestampGMT")   or "")
        if start_str and end_str:
            try:
                s1 = datetime.fromisoformat(start_str.replace(".0", ""))
                e1 = datetime.fromisoformat(end_str.replace(".0", ""))
                inbed = int((e1 - s1).total_seconds() // 60)
            except Exception:
                pass
        # Sleep score (Garmin Connect ≥ 2022)
        score = None
        ss = s.get("sleepScores")
        if isinstance(ss, dict):
            score = (ss.get("overall") or {}).get("value")
        out.append({
            "date":           s["calendarDate"],
            "sleepTotal_min": round((deep + light + rem) / 60),
            "inBed_min":      inbed,
            "deep_min":       round(deep  / 60),
            "light_min":      round(light / 60),
            "rem_min":        round(rem   / 60),
            "awake_min":      round(awake / 60),
            "bedtime":        start_str[11:16] if start_str else "",
            "wakeTime":       end_str[11:16]   if end_str   else "",
            "score":          score,
        })
    return out[-365:]

def parse_customer(files: dict) -> dict:
    for name, raw in files.items():
        if "customer.json" in name:
            try:
                d = json.loads(raw)
                return {
                    "firstName": d.get("firstName", ""),
                    "username":  d.get("username", ""),
                    "dob":       d.get("dateOfBirth", ""),
                }
            except Exception:
                pass
    return {}

def build_garmin_data(files: dict) -> dict:
    return {
        "wellness":   parse_wellness(files),
        "activities": parse_activities(files),
        "sleep":      parse_sleep(files),
        "customer":   parse_customer(files),
        "weight":     parse_weight(files),
    }

# ──────────────────────────────────────────────
# TRAINING PLAN — PARSER & ROUTES
# ──────────────────────────────────────────────
_JOURS  = ['LUNDI','MARDI','MERCREDI','JEUDI','VENDREDI','SAMEDI','DIMANCHE']
_MOIS   = {
    'JANVIER':1,'FÉVRIER':2,'FEVRIER':2,'MARS':3,'AVRIL':4,'MAI':5,'JUIN':6,
    'JUILLET':7,'AOÛT':8,'AOUT':8,'SEPTEMBRE':9,'OCTOBRE':10,'NOVEMBRE':11,
    'DÉCEMBRE':12,'DECEMBRE':12,
}
# Le titre après le tiret est OPTIONNEL : on accepte aussi "VENDREDI 22 MAI" seul
_DAY_RE = re.compile(
    r'(' + '|'.join(_JOURS) + r')\s+(\d{1,2})\s+(' + '|'.join(_MOIS.keys()) + r')(?:\s*[—–\-]\s*(.+))?',
    re.IGNORECASE,
)
_EMOJI_COLORS = {
    # Cercles colorés (format ancien)
    '🟣':'#8B5CF6','🟢':'#22C55E','🔴':'#EF4444','🟡':'#F59E0B',
    '⚪':'#9CA3AF','🟠':'#F97316',
    # Emojis sport (format titre sur ligne suivante)
    '🏃':'#22C55E',   # course → vert
    '💪':'#F97316',   # muscu → orange
    '🏋️':'#EF4444',  # haltères → rouge
    '🔥':'#F97316',   # recovery intense → orange
    '🧘':'#8B5CF6',   # yoga → violet
    '🚴':'#3B82F6',   # vélo → bleu
    '🏊':'#0EA5E9',   # natation → cyan
    '🔄':'#6B7280',   # récupération → gris
}

def parse_training_plan(text: str) -> list:
    lines = text.split('\n')
    day_starts: list[dict] = []
    for i, line in enumerate(lines):
        m = _DAY_RE.search(line.strip())
        if m:
            # Titre inline (après le tiret) — peut être absent
            inline_title = (m.group(4) or '').strip()

            # Si pas de titre inline, chercher sur les lignes suivantes (max 3)
            title = inline_title
            title_line_idx = None   # index de la ligne où on a trouvé le titre
            if not title:
                for j in range(i + 1, min(i + 4, len(lines))):
                    candidate = lines[j].strip()
                    if candidate:
                        title = candidate
                        title_line_idx = j
                        break

            # Couleur : chercher dans la ligne de date ET dans le titre trouvé
            color = '#4A6CF7'
            search_text = line + ' ' + title
            for emoji, c in _EMOJI_COLORS.items():
                if emoji in search_text:
                    color = c
                    break

            day_starts.append({
                'line_idx':       i,
                'title_line_idx': title_line_idx,  # None si titre était inline
                'day_name': m.group(1).upper(),
                'day_num':  int(m.group(2)),
                'month':    _MOIS.get(m.group(3).upper(), 0),
                'title':    title or '(Sans titre)',
                'color':    color,
            })
    sessions = []
    for idx, ds in enumerate(day_starts):
        start = ds['line_idx'] + 1
        end   = day_starts[idx + 1]['line_idx'] if idx + 1 < len(day_starts) else len(lines)
        raw_lines = lines[start:end]
        # Si le titre vient d'une ligne suivante, l'exclure du contenu pour éviter le doublon
        if ds['title_line_idx'] is not None:
            tl = ds['title_line_idx']
            raw_lines = [l for li, l in enumerate(raw_lines, start=start) if li != tl]
        content = '\n'.join(raw_lines).strip()
        # preview = first non-empty line of content
        preview = next((l.strip() for l in raw_lines if l.strip()), '')
        sessions.append({
            'day_name': ds['day_name'],
            'day_num':  ds['day_num'],
            'month':    ds['month'],
            'title':    ds['title'],
            'color':    ds['color'],
            'content':  content,
            'preview':  preview[:80],
        })
    return sessions


def _session_iso(s: dict, ref) -> str | None:
    """Date AAAA-MM-JJ d'une séance (le plan ne stocke que jour + mois)."""
    from datetime import date as _date, timedelta
    try:
        d = _date(ref.year, int(s.get('month') or 0), int(s.get('day_num') or 0))
    except (ValueError, TypeError):
        return None
    if d < ref - timedelta(days=180):
        d = d.replace(year=d.year + 1)
    elif d > ref + timedelta(days=180):
        d = d.replace(year=d.year - 1)
    return d.isoformat()


def _log_sessions(c, sessions: list):
    """Enregistre chaque séance du plan dans l'historique par jour."""
    from datetime import date as _date
    now = datetime.now(timezone.utc).isoformat()
    today = _date.today()
    for s in sessions:
        iso = _session_iso(s, today)
        if iso:
            c.execute("INSERT OR REPLACE INTO training_log(date,title,color,updated_at) VALUES(?,?,?,?)",
                      [iso, s.get('title', ''), s.get('color', ''), now])


@app.route("/api/upload-training", methods=["POST"])
def api_upload_training():
    body = request.get_json(silent=True) or {}
    text = body.get("text", "").strip()
    if not text:
        return jsonify({"error": "Aucun texte fourni"}), 400
    sessions = parse_training_plan(text)
    if not sessions:
        return jsonify({"error": "Aucune séance détectée. Vérifiez le format (ex: LUNDI 19 MAI — FORCE)"}), 400
    week_label = f"Semaine du {sessions[0]['day_num']} au {sessions[-1]['day_num']}"
    with sqlite3.connect(DATABASE) as c:
        c.execute("INSERT INTO training_week(uploaded_at,week_label,sessions) VALUES(?,?,?)",
                  [datetime.now(timezone.utc).isoformat(),
                   week_label,
                   json.dumps(sessions, ensure_ascii=False)])
        _log_sessions(c, sessions)
    return jsonify({"ok": True, "sessions": sessions, "week_label": week_label})


@app.route("/api/training")
def api_get_training():
    with sqlite3.connect(DATABASE) as c:
        row = c.execute(
            "SELECT sessions, week_label, uploaded_at FROM training_week ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if not row:
        return jsonify({"ok": False, "sessions": []})
    sessions = json.loads(row[0])
    return jsonify({"ok": True, "sessions": sessions, "week_label": row[1], "uploaded_at": row[2]})


@app.route("/api/training/history")
def api_training_history():
    """Toutes les séances connues, datées (AAAA-MM-JJ).
    Sources : chaque plan chargé (training_week), puis l'historique par jour
    (training_log), qui l'emporte car il garde la dernière version de chaque jour."""
    from datetime import date as _date
    with sqlite3.connect(DATABASE) as c:
        rows = c.execute("SELECT sessions, uploaded_at FROM training_week ORDER BY id").fetchall()
        log  = c.execute("SELECT date, title, color FROM training_log").fetchall()
    by_date = {}
    for sessions_json, uploaded_at in rows:
        try:
            up = _date.fromisoformat((uploaded_at or '')[:10])
        except ValueError:
            up = _date.today()
        for s in json.loads(sessions_json or '[]'):
            iso = _session_iso(s, up)
            if iso:
                by_date[iso] = {"date": iso, "title": s.get('title', ''), "color": s.get('color', '')}
    for d, title, color in log:
        by_date[d] = {"date": d, "title": title or '', "color": color or ''}
    return jsonify({"ok": True, "sessions": sorted(by_date.values(), key=lambda x: x['date'])})


@app.route("/api/training/history/import", methods=["POST"])
def api_training_history_import():
    """Ajoute des séances passées à l'historique : {sessions:[{date,title,color?}]}.
    Ne touche pas au plan affiché dans Planning."""
    from datetime import date as _date
    body = request.get_json(silent=True) or {}
    items = body.get("sessions") or []
    now = datetime.now(timezone.utc).isoformat()
    n = 0
    with sqlite3.connect(DATABASE) as c:
        for it in items:
            try:
                iso = _date.fromisoformat(str(it.get("date", ""))[:10]).isoformat()
            except ValueError:
                continue
            title = str(it.get("title", "")).strip()
            if not title:
                continue
            color = it.get("color") or next((col for e, col in _EMOJI_COLORS.items() if e in title), '#4A6CF7')
            c.execute("INSERT OR REPLACE INTO training_log(date,title,color,updated_at) VALUES(?,?,?,?)",
                      [iso, title, color, now])
            n += 1
    return jsonify({"ok": True, "imported": n})


@app.route("/api/update-training-order", methods=["POST"])
def api_update_training_order():
    """Sauvegarde le plan après un drag & drop côté client."""
    data = request.get_json(force=True) or {}
    sessions = data.get("sessions", [])
    if not sessions:
        return jsonify({"error": "Aucune séance fournie"}), 400
    with sqlite3.connect(DATABASE) as c:
        row = c.execute("SELECT id FROM training_week ORDER BY id DESC LIMIT 1").fetchone()
        if not row:
            return jsonify({"error": "Aucun plan trouvé"}), 404
        c.execute("UPDATE training_week SET sessions=? WHERE id=?",
                  [json.dumps(sessions, ensure_ascii=False), row[0]])
        _log_sessions(c, sessions)
    return jsonify({"ok": True})


@app.route("/api/coach-notes", methods=["GET"])
def api_coach_notes_get():
    """Notes du coach (texte libre) : la routine « Coach matin » les lit chaque matin."""
    with sqlite3.connect(DATABASE) as c:
        row = c.execute("SELECT content, updated_at FROM coach_notes WHERE id=1").fetchone()
    return jsonify({"ok": True, "content": row[0] if row else "", "updated_at": row[1] if row else None})


@app.route("/api/coach-notes", methods=["POST"])
def api_coach_notes_post():
    """Remplace les notes ({"content": ...}) ou ajoute une ligne à la fin ({"append": ...})."""
    data = request.get_json(force=True) or {}
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DATABASE) as c:
        row = c.execute("SELECT content FROM coach_notes WHERE id=1").fetchone()
        current = row[0] if row else ""
        if "content" in data:
            content = str(data["content"])
        elif data.get("append"):
            content = (current.rstrip("\n") + "\n" if current else "") + str(data["append"]).strip()
        else:
            return jsonify({"error": "content ou append attendu"}), 400
        if len(content) > 60000:
            return jsonify({"error": "Notes trop longues (60 000 caractères max)"}), 400
        c.execute("INSERT INTO coach_notes(id, content, updated_at) VALUES(1, ?, ?) "
                  "ON CONFLICT(id) DO UPDATE SET content=excluded.content, updated_at=excluded.updated_at",
                  [content, now])
    return jsonify({"ok": True, "updated_at": now})


# ──────────────────────────────────────────────
# GARMIN CONNECT API — SYNC
# ──────────────────────────────────────────────
class GarminTokensMissing(Exception):
    """Pas de token valide, et le login par mot de passe n'est pas autorisé ici."""

class GarminLoginCooldown(Exception):
    """Login par mot de passe en pause après un 429."""


_LOGIN_COOLDOWN_FILE = DATA_DIR / "garmin_login_cooldown"

def _login_cooldown_remaining():
    """Secondes restantes avant d'autoriser un nouveau login par mot de passe."""
    try:
        until = float(_LOGIN_COOLDOWN_FILE.read_text().strip())
        return max(0.0, until - time.time())
    except Exception:
        return 0.0

def _set_login_cooldown(seconds):
    try:
        _LOGIN_COOLDOWN_FILE.write_text(str(time.time() + seconds))
    except Exception:
        pass


def _classify_garmin_error(e):
    """Message clair à partir d'une exception Garmin.

    L'ordre compte : l'URL d'auth de Garmin contient littéralement
    'accepts-mfa-tokens=true', donc un simple test sur 'mfa' classait
    à tort les erreurs 429 en « 2FA requise ».
    """
    raw  = f"{type(e).__name__}: {e}"
    low  = raw.lower()
    name = type(e).__name__.lower()

    # Nos propres exceptions d'abord : leur texte contient « rate limit »,
    # elles seraient sinon absorbées par la branche 429 ci-dessous.
    if isinstance(e, (GarminLoginCooldown, GarminTokensMissing)):
        msg = str(e)
    elif "toomanyrequests" in name or "429" in raw or "rate limit" in low:
        msg = ("Garmin limite les connexions (429). C'est temporaire : attends 1 à 2 h. "
               "Pour supprimer le problème durablement, génère les tokens depuis ton PC "
               "(python outils/garmin_login.py).")
    elif "mfa" in name or "mfa required" in low or "multi-factor" in low or "2fa" in low:
        msg = ("Garmin demande une validation MFA. Génère les tokens depuis ton PC "
               "(python outils/garmin_login.py) : tu saisiras le code toi-même.")
    elif "authentication" in name or "invalid" in low and "credential" in low:
        msg = "Identifiants Garmin refusés — vérifie GARMIN_EMAIL / GARMIN_PASSWORD dans Railway."
    else:
        msg = raw
    return {"progress": msg, "raw_error": raw}


def _dump_garmin_tokens(client, store):
    """Sauvegarde les tokens, quelle que soit la version de garminconnect.

    0.3.x expose le client garth sous .client et ecrit un unique
    garmin_tokens.json ; 0.2.x l'exposait sous .garth avec deux fichiers
    oauth1_token.json / oauth2_token.json. Melanger les deux versions rend
    les tokens illisibles et force un login mot de passe a chaque sync.
    """
    for attr in ("client", "garth"):
        obj = getattr(client, attr, None)
        if obj is not None and hasattr(obj, "dump"):
            try:
                obj.dump(store)
                return True
            except Exception:
                pass
    return False


def _garmin_client(allow_password_login=True):
    """Retourne un client Garmin Connect authentifié.

    allow_password_login=False : n'utilise que les tokens sauvegardés.
    Le login par mot de passe frappe le SSO Garmin, qui rate-limite les IP
    de datacenter — on ne le déclenche donc jamais en tâche de fond.
    """
    email    = os.environ.get("GARMIN_EMAIL", "")
    password = os.environ.get("GARMIN_PASSWORD", "")
    if not email or not password:
        raise ValueError("Variables GARMIN_EMAIL et GARMIN_PASSWORD non configurées dans Railway.")
    GARMIN_TOKENS.mkdir(parents=True, exist_ok=True)
    store = str(GARMIN_TOKENS)

    # 1. Tokens sauvegardés. Le client est construit SANS mot de passe : si les
    #    tokens sont absents ou périmés, garminconnect lève une erreur au lieu
    #    de basculer en douce sur le SSO Garmin (qui rate-limite les IP de
    #    datacenter). C'est notre garantie de ne jamais frapper le SSO ici.
    try:
        token_only = _GarminConnect(email=email, password=None)
        token_only.login(store)
        return token_only
    except Exception as token_err:
        last_token_error = type(token_err).__name__

    if not allow_password_login:
        raise GarminTokensMissing(
            f"Aucun token Garmin valide ({last_token_error}). "
            f"Génère-les depuis ton PC : outils/Generer tokens Garmin.bat"
        )

    client = _GarminConnect(email=email, password=password)

    # 2. Login complet par mot de passe — c'est CE chemin que Garmin
    #    rate-limite depuis les IP de datacenter. On respecte un cooldown
    #    pour ne pas aggraver le blocage à chaque tentative.
    remaining = _login_cooldown_remaining()
    if remaining > 0:
        raise GarminLoginCooldown(
            f"Connexion Garmin en pause encore {int(remaining // 60)} min "
            f"(rate limit Garmin). Tokens absents ou expirés ({last_token_error}). "
            f"Génère-les depuis ton PC pour supprimer définitivement le problème."
        )
    try:
        # En 0.3.x, login(tokenstore) enregistre lui-même les tokens obtenus
        client.login(store)
    except Exception as e:
        if "429" in str(e) or "toomanyrequests" in type(e).__name__.lower():
            _set_login_cooldown(2 * 3600)  # 2 h avant la prochaine tentative
        raise
    _dump_garmin_tokens(client, store)
    return client


def _fetch_garmin_api(client, days=30):
    """Récupère wellness, sleep et activités depuis l'API Garmin Connect."""
    import time as _time
    from datetime import timedelta, date as _date
    end_d   = _date.today()
    start_d = end_d - timedelta(days=days - 1)

    wellness_out, sleep_out = [], []
    errors = []

    def _ms_to_hhmm(ts):
        if not ts: return ""
        try:
            if isinstance(ts, (int, float)) and ts > 1e10:
                return datetime.fromtimestamp(ts / 1000).strftime("%H:%M")
            return str(ts)[11:16]
        except Exception:
            return ""

    current = start_d
    while current <= end_d:
        ds = current.strftime("%Y-%m-%d")

        # ── Wellness (pas, calories, FC, stress, body battery)
        try:
            s = client.get_stats(ds) or {}
            steps = s.get("totalSteps") or 0
            if steps:
                bb = (s.get("bodyBatteryMostRecentValue")
                      or s.get("bodyBatteryChargeMax")
                      or s.get("maxBodyBattery"))
                wellness_out.append({
                    "date":                ds,
                    "steps":               steps,
                    "calories":            round(s.get("totalKilocalories") or 0),
                    "restingHR":           s.get("restingHeartRate"),
                    "minHR":               s.get("minHeartRate"),
                    "maxHR":               s.get("maxHeartRate"),
                    "stress":              s.get("averageStressLevel"),
                    "distance_m":          s.get("totalDistanceMeters") or 0,
                    "activeSeconds":       s.get("activeSeconds") or 0,
                    "highlyActiveSeconds": s.get("highlyActiveSeconds") or 0,
                    "bodyBattery":         int(bb) if bb else None,
                    "hrv":                 s.get("hrv5MinHigh") or s.get("lastNightHrvScore") or s.get("hrvScore"),
                })
        except Exception as e:
            errors.append(f"wellness {ds}: {e}")

        # ── Sommeil
        try:
            raw = client.get_sleep_data(ds) or {}
            dto = raw.get("dailySleepDTO") or raw
            deep  = dto.get("deepSleepSeconds")  or 0
            light = dto.get("lightSleepSeconds") or 0
            rem   = dto.get("remSleepSeconds")   or 0
            awake = dto.get("awakeSleepSeconds") or 0
            if deep + light >= 3600:
                st = dto.get("sleepStartTimestampLocal") or dto.get("sleepStartTimestampGMT")
                et = dto.get("sleepEndTimestampLocal")   or dto.get("sleepEndTimestampGMT")
                inbed = 0
                if st and et:
                    try:
                        s1 = (st / 1000 if isinstance(st, (int, float)) and st > 1e10 else None)
                        e1 = (et / 1000 if isinstance(et, (int, float)) and et > 1e10 else None)
                        if s1 and e1:
                            inbed = int((e1 - s1) / 60)
                    except Exception:
                        pass
                score = None
                ss = dto.get("sleepScores")
                if isinstance(ss, dict):
                    score = (ss.get("overall") or {}).get("value")
                sleep_out.append({
                    "date":           dto.get("calendarDate", ds),
                    "sleepTotal_min": round((deep + light + rem) / 60),
                    "inBed_min":      inbed,
                    "deep_min":       round(deep  / 60),
                    "light_min":      round(light / 60),
                    "rem_min":        round(rem   / 60),
                    "awake_min":      round(awake / 60),
                    "bedtime":        _ms_to_hhmm(st),
                    "wakeTime":       _ms_to_hhmm(et),
                    "score":          score,
                })
        except Exception as e:
            errors.append(f"sleep {ds}: {e}")

        current += timedelta(days=1)
        _time.sleep(0.4)  # évite le rate-limiting Garmin (429)

    # ── Activités (fetch groupé — un seul appel)
    activities_out = []
    try:
        acts = client.get_activities_by_date(
            start_d.strftime("%Y-%m-%d"),
            end_d.strftime("%Y-%m-%d")
        ) or []
        for act in acts[:300]:
            try:
                atype = act.get("activityType") or {}
                if isinstance(atype, dict):
                    atype = atype.get("typeKey", "")
                activities_out.append({
                    "date":         (act.get("startTimeLocal") or "")[:10],
                    "type":         atype,
                    "name":         act.get("activityName", ""),
                    "duration_min": round((act.get("duration") or 0) / 60),
                    "distance_km":  round((act.get("distance") or 0) / 1000, 2),
                    "calories":     round(act.get("calories") or 0),
                    "maxHR":        act.get("maxHR"),
                    "avgHR":        act.get("averageHR"),
                    "vo2max":       act.get("vO2MaxValue"),
                })
            except Exception:
                continue
    except Exception as e:
        errors.append(f"activities: {e}")

    return wellness_out, sleep_out, activities_out, errors


# ──────────────────────────────────────────────
# AUTO-SYNC BACKGROUND THREAD
# ──────────────────────────────────────────────
def _auto_sync_loop():
    time.sleep(60)  # attendre démarrage app
    while True:
        try:
            if _GARMIN_AVAILABLE:
                # Tokens uniquement : jamais de login mot de passe en tâche de
                # fond, sinon on frappe le SSO Garmin toutes les 6 h et on
                # entretient le rate limit.
                # (L'ancien code lisait GARMIN_TOKENS — un DOSSIER — avec
                # read_text() : l'auto-sync échouait donc systématiquement.)
                gc = _garmin_client(allow_password_login=False)
                w, s, a, _ = _fetch_garmin_api(gc, days=30)
                # Fusion, pas remplacement : remplacer ne gardait que 30 jours
                # et effaçait tout l'historique à chaque passage.
                data = merge_garmin_data(load_from_db(),
                                         {"wellness": w, "sleep": s, "activities": a})
                save_to_db(data)
                app.logger.info("Auto-sync Garmin OK (%d wellness, %d activités)", len(w), len(a))
        except GarminTokensMissing as e:
            app.logger.info("Auto-sync en attente de tokens Garmin : %s", e)
        except Exception as e:
            app.logger.warning("Auto-sync Garmin échouée : %s", _classify_garmin_error(e)["raw_error"])
        time.sleep(6 * 3600)  # re-sync toutes les 6h


def _start_auto_sync_once():
    """Démarre l'auto-sync dans UN SEUL worker gunicorn.

    Sans ce verrou, chaque worker lançait sa propre boucle et doublait
    les appels à Garmin — ce qui contribue au rate limiting.
    """
    # Volontairement dans le tmp du conteneur (PAS sur le volume persistant) :
    # il repart à zéro à chaque redémarrage, donc un worker reprend toujours
    # la main après un déploiement.
    lock_path = Path(tempfile.gettempdir()) / "garmin_autosync.lock"
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except (FileExistsError, OSError):
        return
    os.write(fd, str(os.getpid()).encode())
    os.close(fd)
    threading.Thread(target=_auto_sync_loop, daemon=True).start()

_start_auto_sync_once()


# ──────────────────────────────────────────────
# ROUTES
# ──────────────────────────────────────────────
@app.route("/")
def index():
    return render_template("index.html")

@app.route("/reset")
def reset_cache():
    """Page de reset forcé : désinstalle le SW et vide tous les caches navigateur."""
    html = """<!DOCTYPE html><html><head><meta charset="UTF-8">
<title>Mise à jour Mon Coach…</title>
<style>
  body{font-family:system-ui,sans-serif;display:flex;align-items:center;justify-content:center;
       min-height:100vh;margin:0;background:#f1f5f9;flex-direction:column;gap:16px;text-align:center}
  h2{font-size:20px;font-weight:700;margin:0}
  p{color:#64748B;font-size:14px;margin:0}
  .spinner{width:40px;height:40px;border:3px solid #E2E8F0;border-top-color:#4A6CF7;
           border-radius:50%;animation:spin .8s linear infinite}
  @keyframes spin{to{transform:rotate(360deg)}}
</style>
</head><body>
<div class="spinner"></div>
<h2>Mise à jour en cours…</h2>
<p>Suppression du cache et rechargement</p>
<script>
(async function(){
  // 1. Désinstaller tous les service workers
  if('serviceWorker' in navigator){
    const regs = await navigator.serviceWorker.getRegistrations();
    await Promise.all(regs.map(r => r.unregister()));
  }
  // 2. Vider tous les caches
  if('caches' in window){
    const keys = await caches.keys();
    await Promise.all(keys.map(k => caches.delete(k)));
  }
  // 3. Rediriger vers l'accueil en forçant le rechargement
  window.location.replace('/?t=' + Date.now());
})();
</script>
</body></html>"""
    resp = app.make_response(html)
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate'
    return resp

@app.route("/sw.js")
def service_worker():
    resp = send_from_directory("static", "sw.js")
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp

@app.route("/api/data")
def api_data():
    data = apply_exclusions(load_from_db())
    if data is None:
        return jsonify({"ok": False})
    return jsonify({"ok": True, "data": data})


@app.route("/api/metric-exclusions", methods=["GET", "POST", "DELETE"])
def api_metric_exclusions():
    """Liste, ajoute ou retire une mesure à ignorer.
    Corps POST/DELETE : {"date": "YYYY-MM-DD", "metric": "restingHR"|"sleep"|<champ wellness>}"""
    if request.method == "GET":
        return jsonify({"ok": True, "exclusions": load_exclusions()})
    body = request.get_json(silent=True) or {}
    date, metric = body.get("date", ""), body.get("metric", "")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) or not re.fullmatch(r"[A-Za-z_]{2,40}", metric):
        return jsonify({"ok": False, "error": "date ou metric invalide"}), 400
    with sqlite3.connect(DATABASE) as c:
        if request.method == "POST":
            c.execute("INSERT OR IGNORE INTO metric_exclusions(date, metric) VALUES(?,?)", [date, metric])
        else:
            c.execute("DELETE FROM metric_exclusions WHERE date=? AND metric=?", [date, metric])
    return jsonify({"ok": True, "exclusions": load_exclusions()})


@app.route("/api/data-merge", methods=["POST"])
def api_data_merge():
    """Fusionne un lot d'historique (wellness/sleep/activities) dans la base.
    Sert à restaurer l'historique depuis un export Garmin parsé sur le PC.
    Protégé par le même secret que /api/garmin-tokens."""
    import hmac
    secret = os.environ.get("TOKEN_UPLOAD_SECRET", "")
    if not secret:
        return jsonify({"ok": False, "error": "TOKEN_UPLOAD_SECRET non configuré sur le serveur"}), 503
    if not hmac.compare_digest(request.headers.get("X-Upload-Secret", ""), secret):
        return jsonify({"ok": False, "error": "Secret invalide"}), 403
    body = request.get_json(silent=True) or {}
    new = {k: body.get(k) or [] for k in ("wellness", "sleep", "activities")}
    if not any(new.values()):
        return jsonify({"ok": False, "error": "Aucune donnée fournie"}), 400
    merged = merge_garmin_data(load_from_db(), new)
    save_to_db(merged)
    return jsonify({"ok": True, "counts": {k: len(merged[k]) for k in ("wellness", "sleep", "activities")}})


@app.route("/api/coach-data")
def api_coach_data():
    """Résumé compact des 30 derniers jours pour analyse coaching."""
    from datetime import date as _date, timedelta
    data = apply_exclusions(load_from_db())
    if not data:
        return jsonify({"ok": False})
    cutoff = (_date.today() - timedelta(days=60)).isoformat()
    wellness  = [w for w in data.get("wellness",  []) if w.get("date","") >= cutoff]
    sleep     = [s for s in data.get("sleep",     []) if s.get("date","") >= cutoff]
    activities= [a for a in data.get("activities",[]) if a.get("date","") >= cutoff]
    return jsonify({
        "ok": True,
        "customer": data.get("customer", {}),
        "wellness":   wellness,
        "sleep":      sleep,
        "activities": activities,
        "generated":  _date.today().isoformat(),
    })


HABITS_LIST = ['Sport','Yoga','Lecture','Italien','Complément alimentaire','Méditation']

@app.route("/api/habits")
def api_habits_get():
    """Retourne les habitudes cochées pour une plage de dates."""
    from datetime import date as _date, timedelta
    days = int(request.args.get("days", 30))
    cutoff = (_date.today() - timedelta(days=days - 1)).isoformat()
    with sqlite3.connect(DATABASE) as c:
        rows = c.execute(
            "SELECT date, habit FROM habits WHERE date >= ? ORDER BY date",
            [cutoff]
        ).fetchall()
    result = {}
    for date, habit in rows:
        if date not in result:
            result[date] = {}
        result[date][habit] = True
    return jsonify({"ok": True, "habits": result})


@app.route("/api/habits/toggle", methods=["POST"])
def api_habits_toggle():
    """Coche ou décoche une habitude pour une date donnée."""
    body    = request.get_json(force=True)
    date    = body.get("date")
    habit   = body.get("habit")
    desired = body.get("done")  # bool optionnel : état désiré (idempotent) ; absent = flip legacy
    if not date or not habit or habit not in HABITS_LIST:
        return jsonify({"ok": False, "error": "Paramètres invalides"}), 400
    with sqlite3.connect(DATABASE) as c:
        if desired is True:
            c.execute("INSERT OR IGNORE INTO habits(date, habit) VALUES(?,?)", [date, habit])
            done = True
        elif desired is False:
            c.execute("DELETE FROM habits WHERE date=? AND habit=?", [date, habit])
            done = False
        else:
            # Flip legacy, sans fenêtre de course : DELETE d'abord, INSERT si rien supprimé
            cur = c.execute("DELETE FROM habits WHERE date=? AND habit=?", [date, habit])
            if cur.rowcount == 0:
                c.execute("INSERT OR IGNORE INTO habits(date, habit) VALUES(?,?)", [date, habit])
                done = True
            else:
                done = False
    return jsonify({"ok": True, "date": date, "habit": habit, "done": done})


@app.route("/api/debug-hr")
def api_debug_hr():
    """Diagnostic FC repos : affiche restingHR vs minHR sur les 10 derniers jours."""
    data = load_from_db()
    if not data:
        return jsonify({"ok": False, "error": "Pas de données"})
    rows = data.get("wellness", [])[-10:]
    result = [{"date": r["date"],
               "restingHR": r.get("restingHR"),
               "minHR":     r.get("minHR"),
               "used":      r.get("restingHR") or r.get("minHR")} for r in rows]
    return jsonify({"ok": True, "hr_debug": result})

@app.route("/api/import", methods=["POST"])
def api_import():
    if "file" not in request.files:
        return jsonify({"error": "Aucun fichier reçu"}), 400
    f = request.files["file"]
    fname = f.filename.lower()
    suffix = ".rar" if fname.endswith(".rar") else ".zip"
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    f.save(tmp.name)
    tmp.close()
    try:
        files = extract_all_from_rar(tmp.name) if suffix == ".rar" else extract_all_from_zip(tmp.name)
        # Un export date de son téléchargement : on le fusionne pour ne pas
        # écraser les jours plus récents apportés par la sync.
        data = merge_garmin_data(load_from_db(), build_garmin_data(files))
        save_to_db(data)
        return jsonify({"ok": True, "data": data,
                        "summary": {
                            "wellness":   len(data["wellness"]),
                            "activities": len(data["activities"]),
                            "sleep":      len(data["sleep"]),
                        }})
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        os.unlink(tmp.name)

# ──────────────────────────────────────────────
# NUTRITION — HELPERS DB
# ──────────────────────────────────────────────
MACRO_FIELDS = ("calories", "proteines", "glucides", "lipides", "fibres")


def _macro_int(v) -> int:
    """Arrondit une valeur de macro à l'entier. L'IA renvoie parfois 12.399999
    ou "12,4" : sans ça, l'app affichait douze décimales."""
    if v is None or v == "":
        return 0
    try:
        return int(round(float(str(v).replace(",", ".").strip())))
    except (TypeError, ValueError):
        return 0


def round_macros(data: dict) -> dict:
    """Normalise les macros d'une analyse IA, en place."""
    for k in MACRO_FIELDS:
        if k in data or k == "calories":
            data[k] = _macro_int(data.get(k))
    return data


def save_meal(data: dict, image_file: str) -> int:
    round_macros(data)
    today = datetime.now(timezone.utc)
    with sqlite3.connect(DATABASE) as c:
        cur = c.execute("""
            INSERT INTO meals(analyzed_at,meal_date,description,calories,
                proteines,glucides,lipides,fibres,confiance,aliments,image_file)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""", [
            today.isoformat(),
            today.strftime("%Y-%m-%d"),
            data.get("description",""),
            data.get("calories", 0),
            data.get("proteines", 0),
            data.get("glucides", 0),
            data.get("lipides", 0),
            data.get("fibres", 0),
            data.get("confiance",""),
            json.dumps(data.get("aliments",[]), ensure_ascii=False),
            image_file,
        ])
        return cur.lastrowid

def get_meals(date: str | None = None) -> list:
    with sqlite3.connect(DATABASE) as c:
        c.row_factory = sqlite3.Row
        if date:
            rows = c.execute("SELECT * FROM meals WHERE meal_date=? ORDER BY analyzed_at DESC", [date]).fetchall()
        else:
            rows = c.execute("SELECT * FROM meals ORDER BY analyzed_at DESC LIMIT 60").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try: d["aliments"] = json.loads(d["aliments"] or "[]")
        except: d["aliments"] = []
        out.append(d)
    return out

# ──────────────────────────────────────────────
# NUTRITION — ROUTES
# ──────────────────────────────────────────────
@app.route("/api/analyze-meal", methods=["POST"])
def api_analyze_meal():
    if not _OPENAI_AVAILABLE:
        return jsonify({"error": "Package 'openai' manquant."}), 500

    api_key = os.environ.get("OPENAI_API_KEY","")
    if not api_key:
        return jsonify({"error": "Variable OPENAI_API_KEY non définie. Ajoutez-la dans Railway → Variables."}), 500

    if "file" not in request.files:
        return jsonify({"error": "Aucune image reçue"}), 400

    f = request.files["file"]
    img_bytes = f.read()
    fname = (f.filename or "").lower()

    if fname.endswith(".png"):   media_type = "image/png"
    elif fname.endswith(".webp"): media_type = "image/webp"
    elif fname.endswith(".gif"):  media_type = "image/gif"
    else:                         media_type = "image/jpeg"

    # Sauvegarder l'image originale
    ext = media_type.split("/")[1]
    img_filename = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}.{ext}"
    img_path = MEALS_DIR / img_filename
    img_path.write_bytes(img_bytes)

    # Compression si > 4 MB (limite OpenAI API)
    MAX_BYTES = 4 * 1024 * 1024
    if len(img_bytes) > MAX_BYTES:
        try:
            from PIL import Image
            import io as _io
            pil_img = Image.open(_io.BytesIO(img_bytes)).convert("RGB")
            # Réduire dimensions si trop grandes
            max_dim = 1600
            w, h = pil_img.size
            if w > max_dim or h > max_dim:
                pil_img.thumbnail((max_dim, max_dim), Image.LANCZOS)
            # Réduire qualité jusqu'à passer sous MAX_BYTES
            quality = 85
            buf = _io.BytesIO()
            while quality >= 30:
                buf.seek(0); buf.truncate()
                pil_img.save(buf, format="JPEG", quality=quality, optimize=True)
                if buf.tell() <= MAX_BYTES:
                    break
                quality -= 10
            img_bytes = buf.getvalue()
            media_type = "image/jpeg"
        except Exception:
            pass  # fallback : envoyer l'original, Claude renverra l'erreur

    img_b64 = base64.b64encode(img_bytes).decode("utf-8")

    system_prompt = (
        "Tu es un nutritionniste expert et diététicien clinique avec 20 ans d'expérience. "
        "Tu maîtrises parfaitement les tables nutritionnelles Ciqual (France) et USDA. "
        "Tu estimes les portions avec précision en analysant la taille des récipients, des ustensiles visibles et les proportions relatives des aliments. "
        "Tes analyses sont rigoureuses, détaillées et cohérentes avec les standards professionnels. "
        "Tu raisonnes toujours étape par étape avant de donner un résultat."
    )

    prompt = (
        "Analyse cette photo de repas. Raisonne à voix haute étape par étape, PUIS fournis le JSON.\n\n"
        "ÉTAPE 1 — IDENTIFICATION\n"
        "Décris chaque aliment visible avec précision (nom, préparation, couleur, texture).\n\n"
        "ÉTAPE 2 — ESTIMATION DES PORTIONS (en grammes)\n"
        "Pour chaque aliment, raisonne ainsi :\n"
        "  - Quelle est la taille du récipient ? (assiette standard 26cm ≈ surface utile ~450cm², bol 400ml, etc.)\n"
        "  - Quelle fraction de l'assiette/bol occupe cet aliment ?\n"
        "  - Quelle est la hauteur/épaisseur visible ?\n"
        "  - Conclusion : X grammes (justifie)\n\n"
        "ÉTAPE 3 — CALCUL LIGNE PAR LIGNE\n"
        "Pour chaque aliment, écris :\n"
        "  Aliment (Xg) : valeurs pour 100g selon Ciqual = kcal/P/G/L → pour Xg = kcal/P/G/L\n"
        "  Inclure huile/beurre si cuisson à la poêle (estimer 5-15g de matière grasse absorbée).\n\n"
        "ÉTAPE 4 — TOTAUX\n"
        "Additionne chaque colonne et vérifie la cohérence (calories = P×4 + G×4 + L×9).\n\n"
        "ÉTAPE 5 — JSON FINAL\n"
        "Termine ta réponse avec ce bloc JSON (et RIEN après). Valeurs chiffrees ENTIERES, sans decimale :\n"
        "```json\n"
        '{"description":"Nom précis du repas","calories":520,"proteines":32,"glucides":58,'
        '"lipides":16,"fibres":5,"confiance":"haute|moyenne|basse",'
        '"aliments":["Poulet grillé sans peau 160g — 176 kcal, P:33g G:0g L:4g","Riz blanc cuit 200g — 260 kcal, P:5g G:57g L:0g","Haricots verts vapeur 100g — 27 kcal, P:2g G:5g L:0g"]}\n'
        "```"
    )

    try:
        client = _OpenAI(api_key=api_key)
        msg = client.chat.completions.create(
            model="gpt-4o",
            max_tokens=2500,
            temperature=0,
            messages=[
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {
                            "url": f"data:{media_type};base64,{img_b64}",
                            "detail": "high"
                        }},
                        {"type": "text", "text": prompt}
                    ]
                }
            ]
        )
        raw = msg.choices[0].message.content.strip()
        # Extraire le JSON depuis la réponse chain-of-thought
        # Chercher le dernier bloc ```json ... ``` ou le dernier { ... }
        json_match = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", raw)
        if json_match:
            raw = json_match.group(1)
        else:
            # Fallback : extraire le dernier objet JSON de la réponse
            json_match = re.search(r"(\{[^{}]*\"calories\"[^{}]*\})", raw, re.DOTALL)
            if json_match:
                raw = json_match.group(1)
            else:
                raw = re.sub(r"^```(?:json)?\s*", "", raw)
                raw = re.sub(r"\s*```$", "", raw)
        nutrition = json.loads(raw)
    except json.JSONDecodeError as e:
        img_path.unlink(missing_ok=True)
        return jsonify({"error": f"Réponse IA non parseable : {e}"}), 500
    except Exception as e:
        img_path.unlink(missing_ok=True)
        return jsonify({"error": str(e)}), 500

    meal_id = save_meal(nutrition, img_filename)
    nutrition["id"] = meal_id
    nutrition["image_url"] = f"/static/meals/{img_filename}"
    nutrition["analyzed_at"] = datetime.now(timezone.utc).isoformat()
    return jsonify({"ok": True, "nutrition": nutrition})


@app.route("/api/analyze-meal-text", methods=["POST"])
def api_analyze_meal_text():
    """Analyse nutritionnelle à partir d'une description textuelle."""
    if not _OPENAI_AVAILABLE:
        return jsonify({"error": "Package 'openai' manquant."}), 500
    api_key = os.environ.get("OPENAI_API_KEY", "")
    if not api_key:
        return jsonify({"error": "Variable OPENAI_API_KEY non définie."}), 500

    data = request.get_json(force=True) or {}
    description = (data.get("description") or "").strip()
    if not description:
        return jsonify({"error": "Aucune description fournie"}), 400

    system_prompt = (
        "Tu es un nutritionniste expert et diététicien clinique. "
        "Tu maîtrises parfaitement les tables nutritionnelles Ciqual (France) et USDA. "
        "Tu estimes les portions avec précision selon les quantités indiquées ou les standards habituels. "
        "Tu raisonnes toujours étape par étape avant de donner un résultat."
    )

    prompt = (
        f"Analyse ce repas décrit textuellement. Raisonne étape par étape, PUIS fournis le JSON.\n\n"
        f"REPAS DÉCRIT : {description}\n\n"
        "ÉTAPE 1 — IDENTIFICATION\n"
        "Identifie chaque aliment avec sa préparation probable (grillé, bouilli, cru, sauté…).\n\n"
        "ÉTAPE 2 — ESTIMATION DES PORTIONS (en grammes)\n"
        "Pour chaque aliment, estime le poids en grammes selon les quantités indiquées\n"
        "ou les portions standards habituelles (ex: 1 œuf ≈ 60g, 1 verre de lait ≈ 200ml).\n\n"
        "ÉTAPE 3 — CALCUL LIGNE PAR LIGNE\n"
        "Pour chaque aliment : valeurs Ciqual/USDA pour 100g → calculer pour la portion.\n"
        "Inclure les matières grasses de cuisson si applicable.\n\n"
        "ÉTAPE 4 — TOTAUX\n"
        "Additionne et vérifie : calories ≈ P×4 + G×4 + L×9.\n\n"
        "ÉTAPE 5 — JSON FINAL\n"
        "Termine avec ce bloc JSON (rien après). Valeurs chiffrees ENTIERES :\n"
        "```json\n"
        '{"description":"Nom du repas","calories":520,"proteines":32,"glucides":58,'
        '"lipides":16,"fibres":5,"confiance":"haute|moyenne|basse",'
        '"aliments":["Œuf brouillé 120g — 160 kcal, P:12g G:1g L:11g"]}\n'
        "```"
    )

    try:
        client = _OpenAI(api_key=api_key)
        msg = client.chat.completions.create(
            model="gpt-4o",
            max_tokens=2000,
            temperature=0,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user",   "content": prompt},
            ]
        )
        raw = msg.choices[0].message.content.strip()
        json_match = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", raw)
        if json_match:
            raw = json_match.group(1)
        else:
            json_match = re.search(r"(\{[^{}]*\"calories\"[^{}]*\})", raw, re.DOTALL)
            if json_match:
                raw = json_match.group(1)
        nutrition = json.loads(raw)
    except json.JSONDecodeError as e:
        return jsonify({"error": f"Réponse IA non parseable : {e}"}), 500
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    meal_id = save_meal(nutrition, None)
    nutrition["id"]           = meal_id
    nutrition["image_url"]    = None
    nutrition["analyzed_at"]  = datetime.now(timezone.utc).isoformat()
    return jsonify({"ok": True, "nutrition": nutrition})


@app.route("/api/meals")
def api_meals():
    date = request.args.get("date")
    return jsonify({"ok": True, "meals": get_meals(date)})


@app.route("/api/weight", methods=["POST"])
def api_add_weight():
    """Reçoit une mesure de poids depuis le script BLE local."""
    # Vérification clé API simple (optionnelle)
    api_key  = request.headers.get("X-Api-Key", "")
    expected = os.environ.get("WEIGHT_API_KEY", "")
    if expected and api_key != expected:
        return jsonify({"error": "Unauthorized"}), 401

    body = request.get_json(silent=True) or {}
    weight_kg = body.get("weight_kg")
    if not weight_kg or not (20 < float(weight_kg) < 300):
        return jsonify({"error": "Poids invalide"}), 400

    weight_kg = round(float(weight_kg), 2)
    date = body.get("date", datetime.now().strftime("%Y-%m-%d"))
    _store_weight(date, weight_kg, body.get("bmi"))
    return jsonify({"ok": True, "weight_kg": weight_kg, "date": date})


def _store_weight(date: str, weight_kg: float, bmi=None) -> list:
    """Enregistre (ou remplace) la pesée du jour. Retourne la liste des pesées."""
    data = load_from_db()
    if not data:
        data = {"wellness": [], "activities": [], "sleep": [], "customer": {}, "weight": []}
    weight_list = [w for w in data.get("weight", []) if w.get("date") != date]
    weight_list.append({"date": date, "weight_kg": weight_kg, "bmi": bmi})
    weight_list.sort(key=lambda x: x["date"])
    data["weight"] = weight_list[-365:]
    save_to_db(data)
    return data["weight"]


@app.route("/api/weight/manual", methods=["POST"])
def api_add_weight_manual():
    """Pesée saisie à la main dans la vue Nutrition."""
    body = request.get_json(silent=True) or {}
    date = body.get("date") or datetime.now().strftime("%Y-%m-%d")
    try:
        weight_kg = round(float(body.get("weight_kg")), 1)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Poids invalide"}), 400
    if not (40 < weight_kg < 150) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        return jsonify({"ok": False, "error": "Poids ou date invalide"}), 400
    return jsonify({"ok": True, "weight": _store_weight(date, weight_kg)})


@app.route("/api/meals-history")
def api_meals_history():
    """Aggregated macro totals per day for the past N days."""
    days = min(int(request.args.get("days", 7)), 90)
    from datetime import timedelta, date as _date
    start = (_date.today() - timedelta(days=days - 1)).isoformat()
    with sqlite3.connect(DATABASE) as c:
        c.row_factory = sqlite3.Row
        rows = c.execute(
            "SELECT meal_date, SUM(calories) cal, SUM(proteines) prot, "
            "SUM(glucides) gluc, SUM(lipides) lip "
            "FROM meals WHERE meal_date >= ? GROUP BY meal_date ORDER BY meal_date",
            [start]
        ).fetchall()
    return jsonify({"ok": True, "history": [dict(r) for r in rows]})


@app.route("/api/meals/<int:meal_id>", methods=["DELETE"])
def api_delete_meal(meal_id):
    with sqlite3.connect(DATABASE) as c:
        row = c.execute("SELECT image_file FROM meals WHERE id=?", [meal_id]).fetchone()
        if row and row[0]:
            p = MEALS_DIR / row[0]
            if p.exists(): p.unlink()
        c.execute("DELETE FROM meals WHERE id=?", [meal_id])
    return jsonify({"ok": True})


# ──────────────────────────────────────────────
# GARMIN CONNECT — ROUTES
# ──────────────────────────────────────────────
@app.route("/api/garmin-status")
def api_garmin_status():
    configured = bool(os.environ.get("GARMIN_EMAIL") and os.environ.get("GARMIN_PASSWORD"))
    # Présence des tokens OAuth (jamais leur contenu) — utile au diagnostic
    try:
        token_files = sorted(p.name for p in GARMIN_TOKENS.iterdir()) if GARMIN_TOKENS.is_dir() else []
    except Exception:
        token_files = []
    return jsonify({
        "configured": configured,
        "available": _GARMIN_AVAILABLE,
        "tokens": token_files,
        "has_tokens": bool(token_files),
    })


# État du sync en arrière-plan — persisté sur disque pour être partagé
# entre les workers gunicorn (l'état en mémoire n'existe que dans UN worker).
_SYNC_STATE_FILE = DATA_DIR / "sync_state.json"

def _read_sync_state():
    try:
        with open(_SYNC_STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
        # Un "running" vieux de +10 min = worker crashé → considéré comme périmé
        if state.get("status") == "running" and time.time() - state.get("ts", 0) > 600:
            state = {"status": "error", "progress": "Sync interrompue (timeout)", "result": None}
        return state
    except Exception:
        return {"status": "idle", "progress": "", "result": None}

def _write_sync_state(state):
    state["ts"] = time.time()
    tmp = str(_SYNC_STATE_FILE) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, _SYNC_STATE_FILE)

def _run_sync_background(days):
    _write_sync_state({"status": "running", "progress": "Connexion à Garmin Connect…", "result": None})
    try:
        client = _garmin_client()
        _write_sync_state({"status": "running", "progress": f"Récupération des données ({days} jours)…", "result": None})
        new_wellness, new_sleep, new_activities, fetch_errors = _fetch_garmin_api(client, days)

        merged = merge_garmin_data(load_from_db(), {"wellness": new_wellness,
                                                     "sleep": new_sleep,
                                                     "activities": new_activities})
        save_to_db(merged)
        warn = ""
        if fetch_errors and not new_wellness:
            first_err = fetch_errors[0] if fetch_errors else ""
            if "429" in first_err or "rate" in first_err.lower():
                warn = " (rate-limited par Garmin — réessayez dans quelques minutes)"
            else:
                warn = f" — attention : {len(fetch_errors)} erreurs API"
        _write_sync_state({
            "status": "done",
            "progress": f"Synchronisation terminée{warn}",
            "result": {
                "ok": True,
                "data": merged,
                "synced": {"wellness": len(new_wellness), "sleep": len(new_sleep), "activities": len(new_activities)},
                "errors": fetch_errors[:5],
            }
        })
    except Exception as e:
        _write_sync_state({"status": "error", **_classify_garmin_error(e), "result": None})


@app.route("/api/garmin-tokens", methods=["POST"])
def api_upload_garmin_tokens():
    """Reçoit les tokens OAuth générés depuis un PC (IP résidentielle).

    Garmin rate-limite (429) les logins par mot de passe venant des IP de
    datacenter comme Railway. En envoyant des tokens obtenus localement,
    le serveur n'a plus jamais besoin de passer par le SSO Garmin.
    Voir outils/garmin_login.py.
    """
    secret = os.environ.get("TOKEN_UPLOAD_SECRET", "")
    if not secret:
        return jsonify({"ok": False, "error": "TOKEN_UPLOAD_SECRET non configuré sur le serveur"}), 503
    provided = request.headers.get("X-Upload-Secret", "")
    # Comparaison à temps constant
    import hmac
    if not hmac.compare_digest(provided, secret):
        return jsonify({"ok": False, "error": "Secret invalide"}), 403

    files = (request.get_json(silent=True) or {}).get("files")
    if not isinstance(files, dict) or not files:
        return jsonify({"ok": False, "error": "Aucun token fourni"}), 400

    GARMIN_TOKENS.mkdir(parents=True, exist_ok=True)
    written = []
    for name, content in files.items():
        # Pas de traversée de chemin : on ne garde que le nom de fichier
        safe = os.path.basename(str(name))
        if not safe.endswith(".json") or not isinstance(content, str):
            continue
        (GARMIN_TOKENS / safe).write_text(content, encoding="utf-8")
        written.append(safe)
    if not written:
        return jsonify({"ok": False, "error": "Aucun fichier .json valide"}), 400

    # Purger les tokens d'anciens formats (ex: garmin_tokens.json), qui font
    # échouer le login par token et forcent un login mot de passe à chaque sync
    for p in GARMIN_TOKENS.glob("*.json"):
        if p.name not in written:
            try:
                p.unlink()
            except OSError:
                pass

    # Des tokens frais annulent la pause anti-429
    try:
        _LOGIN_COOLDOWN_FILE.unlink()
    except OSError:
        pass
    return jsonify({"ok": True, "written": written})


@app.route("/api/sync-garmin", methods=["POST"])
def api_sync_garmin():
    if not _GARMIN_AVAILABLE:
        return jsonify({"error": "Package 'garminconnect' non installé."}), 500

    body = request.get_json(silent=True) or {}
    days = max(1, min(int(body.get("days", 30)), 180))

    # Si un sync tourne déjà (dans n'importe quel worker), ne pas en lancer un deuxième
    state = _read_sync_state()
    if state.get("status") == "running":
        return jsonify({"ok": True, "status": "running", "progress": state.get("progress", "")})

    # Écrit l'état AVANT de démarrer le thread : le premier poll (peut-être servi
    # par un autre worker) voit déjà "running"
    _write_sync_state({"status": "running", "progress": "Démarrage…", "result": None})
    t = threading.Thread(target=_run_sync_background, args=(days,), daemon=True)
    t.start()
    return jsonify({"ok": True, "status": "started", "progress": "Démarrage…"})


@app.route("/api/sync-garmin/status")
def api_sync_garmin_status():
    state = _read_sync_state()
    state.pop("ts", None)
    return jsonify(state)


# ──────────────────────────────────────────────
# IMPORT .APKG (export AnkiWeb/Anki desktop)
# ──────────────────────────────────────────────
@app.route("/api/flashcards/import-apkg", methods=["POST"])
def fc_import_apkg():
    """Importe un fichier .apkg exporté depuis AnkiWeb ou Anki desktop.
    Format .apkg = ZIP contenant collection.anki2 (SQLite).
    """
    if "file" not in request.files:
        return jsonify({"error": "Aucun fichier reçu"}), 400

    f = request.files["file"]
    if not f.filename.lower().endswith(".apkg"):
        return jsonify({"error": "Format invalide — fichier .apkg requis"}), 400

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".apkg")
    f.save(tmp.name)
    tmp.close()

    try:
        with zipfile.ZipFile(tmp.name) as z:
            names = z.namelist()
            # Chercher la base SQLite — priorité au format récent (anki21b > anki21 > anki2)
            db_name = next(
                (n for n in ("collection.anki21b", "collection.anki21", "collection.anki2")
                 if n in names),
                None
            )
            if not db_name:
                return jsonify({
                    "error": "Base de données introuvable dans le .apkg",
                    "files_found": names
                }), 400

            raw_data = z.read(db_name)
            # Détecter et décompresser zstd (magic bytes: 0x28 0xB5 0x2F 0xFD)
            if raw_data[:4] == b'\x28\xb5\x2f\xfd':
                try:
                    import zstandard as _zstd
                    dctx = _zstd.ZstdDecompressor()
                    raw_data = dctx.decompress(raw_data, max_output_size=200 * 1024 * 1024)
                except Exception as e:
                    return jsonify({"error": f"Décompression zstd échouée : {e}. Exportez en format texte (.txt) depuis Anki."}), 400

            db_tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
            db_tmp.write(raw_data)
            db_tmp.close()

        # Lire les notes depuis la base Anki
        cards_by_deck = {}   # deck_name → [cards]
        debug_info = {}
        with sqlite3.connect(db_tmp.name) as ac:

            # Lister les tables disponibles
            tables = [r[0] for r in ac.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()]
            debug_info['tables'] = tables

            debug_info['db_file_used'] = db_name

            # Récupérer les noms de decks — essayer d'abord la table `decks` (Anki 2.1.45+)
            deck_map = {}
            try:
                # Nouveau schéma : table `decks` séparée
                deck_rows = ac.execute("SELECT id, name FROM decks").fetchall()
                deck_map = {str(r[0]): r[1] for r in deck_rows}
                debug_info['deck_source'] = 'decks_table'
            except Exception:
                pass

            if not deck_map:
                try:
                    # Ancien schéma : JSON dans col.decks
                    conf_row = ac.execute("SELECT decks FROM col").fetchone()
                    decks_json = json.loads(conf_row[0]) if conf_row else {}
                    deck_map = {str(v["id"]): v["name"] for v in decks_json.values()
                                if isinstance(v, dict) and "id" in v and "name" in v}
                    debug_info['deck_source'] = 'col_json'
                except Exception as e:
                    debug_info['deck_map_error'] = str(e)

            debug_info['deck_map'] = deck_map

            # Compter les notes
            note_count = ac.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
            debug_info['note_count'] = note_count

            if note_count == 0:
                return jsonify({"ok": True, "total_added": 0,
                                "decks": [], "decks_created": [],
                                "cards_per_deck": {}, "debug": debug_info})

            # Lire un échantillon pour debug
            sample = ac.execute("SELECT id, flds FROM notes LIMIT 3").fetchall()
            debug_info['sample_flds'] = [
                {'id': r[0], 'fields_count': len(r[1].split('\x1f')),
                 'preview': r[1][:100]}
                for r in sample
            ]

            # Mapping note_id → deck_id depuis la table cards
            nid_to_did = {}
            for row in ac.execute("SELECT nid, did FROM cards"):
                nid_to_did[row[0]] = row[1]
            debug_info['cards_count'] = len(nid_to_did)

            # Parcourir toutes les notes
            for row in ac.execute("SELECT id, flds FROM notes"):
                note_id = row[0]
                flds    = row[1]

                # Ignorer la note factice insérée par les vieilles versions d'Anki
                if "mettre à jour" in flds or "update" in flds.lower() or ".colpkg" in flds:
                    continue

                fields = flds.split("\x1f")
                front = _strip_html_anki(fields[0]) if len(fields) > 0 else ""
                back  = _strip_html_anki(fields[1]) if len(fields) > 1 else ""
                if not front or not back:
                    continue

                did       = str(nid_to_did.get(note_id, ""))
                deck_name = deck_map.get(did, "Importé")

                if deck_name not in cards_by_deck:
                    cards_by_deck[deck_name] = []
                cards_by_deck[deck_name].append({
                    "front": front,
                    "back":  back,
                    "anki_note_id": note_id,
                })

        # Insérer dans notre DB
        today = _date.today().isoformat()
        total_added = 0
        decks_created = []

        with sqlite3.connect(DATABASE) as c:
            for deck_name, cards in cards_by_deck.items():
                if not cards:
                    continue
                # Créer ou récupérer le deck
                existing = c.execute(
                    "SELECT id FROM fc_decks WHERE name=?", [deck_name]
                ).fetchone()
                if existing:
                    deck_id = existing[0]
                else:
                    cur = c.execute(
                        "INSERT INTO fc_decks(name,created_at,anki_name) VALUES(?,?,?)",
                        [deck_name, datetime.now(timezone.utc).isoformat(), deck_name]
                    )
                    deck_id = cur.lastrowid
                    decks_created.append(deck_name)

                # Insérer les cartes (déduplication par anki_note_id)
                for card in cards:
                    existing_card = c.execute(
                        "SELECT id FROM fc_cards WHERE deck_id=? AND anki_note_id=?",
                        [deck_id, card["anki_note_id"]]
                    ).fetchone()
                    if existing_card:
                        c.execute(
                            "UPDATE fc_cards SET front=?, back=? WHERE id=?",
                            [card["front"], card["back"], existing_card[0]]
                        )
                    else:
                        c.execute(
                            "INSERT INTO fc_cards(deck_id,front,back,anki_note_id,due_date) VALUES(?,?,?,?,?)",
                            [deck_id, card["front"], card["back"], card["anki_note_id"], today]
                        )
                        total_added += 1

        return jsonify({
            "ok": True,
            "total_added": total_added,
            "decks": list(cards_by_deck.keys()),
            "decks_created": decks_created,
            "cards_per_deck": {k: len(v) for k, v in cards_by_deck.items()},
            "debug": debug_info,
        })

    except zipfile.BadZipFile:
        return jsonify({"error": "Fichier .apkg corrompu ou invalide"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        os.unlink(tmp.name)
        try: os.unlink(db_tmp.name)
        except: pass


@app.route("/api/flashcards/import-text", methods=["POST"])
def fc_import_text():
    """Import cartes depuis texte brut (Anki export .txt, CSV, ou TSV).
    Format accepté : une ligne par carte, champs séparés par tabulation ou point-virgule.
    Première ligne peut être l'en-tête (ignorée si contient 'front'/'back'/'recto').
    """
    data    = request.get_json(force=True) or {}
    text    = (data.get("text") or "").strip()
    deck_name = (data.get("deck_name") or "Importé").strip()
    separator = data.get("separator", "auto")  # 'tab', 'semicolon', 'auto'

    if not text:
        return jsonify({"error": "Aucun texte fourni"}), 400

    lines = [l for l in text.splitlines() if l.strip()]
    if not lines:
        return jsonify({"error": "Fichier vide"}), 400

    # Détecter le séparateur
    if separator == "auto":
        sep = "\t" if "\t" in lines[0] else ";"
    else:
        sep = "\t" if separator == "tab" else ";"

    cards = []
    for i, line in enumerate(lines):
        if i == 0 and any(k in line.lower() for k in ("front", "back", "recto", "verso", "question", "réponse")):
            continue  # ignorer l'en-tête
        parts = line.split(sep)
        if len(parts) < 2:
            continue
        front = _strip_html_anki(parts[0].strip())
        back  = _strip_html_anki(parts[1].strip())
        if front and back:
            cards.append({"front": front, "back": back})

    if not cards:
        return jsonify({"error": "Aucune carte détectée. Vérifiez le format (tabulation ou ; entre recto et verso)"}), 400

    today = _date.today().isoformat()
    with sqlite3.connect(DATABASE) as c:
        existing = c.execute("SELECT id FROM fc_decks WHERE name=?", [deck_name]).fetchone()
        if existing:
            deck_id = existing[0]
        else:
            cur = c.execute("INSERT INTO fc_decks(name,created_at) VALUES(?,?)",
                            [deck_name, datetime.now(timezone.utc).isoformat()])
            deck_id = cur.lastrowid
        count = 0
        for card in cards:
            c.execute("INSERT INTO fc_cards(deck_id,front,back,due_date) VALUES(?,?,?,?)",
                      [deck_id, card["front"], card["back"], today])
            count += 1

    return jsonify({"ok": True, "added": count, "deck": deck_name})


def _strip_html_anki(html: str) -> str:
    """Retire les balises HTML des champs Anki."""
    import re as _re
    text = _re.sub(r"<[^>]+>", " ", html or "")
    text = text.replace("&nbsp;", " ").replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    return " ".join(text.split()).strip()


# ──────────────────────────────────────────────
# FLASHCARDS — SM-2 + ROUTES
# ──────────────────────────────────────────────
from datetime import date as _date, timedelta as _timedelta

def _sm2(interval: int, ease: float, reps: int, quality: int):
    """Algorithme SM-2 : retourne (interval, ease, reps, due_date)."""
    if quality >= 3:
        if reps == 0:   interval = 1
        elif reps == 1: interval = 6
        else:           interval = round(interval * ease)
        reps += 1
    else:
        interval = 1
        reps = 0
    ease = max(1.3, ease + 0.1 - (5 - quality) * (0.08 + (5 - quality) * 0.02))
    due = (_date.today() + _timedelta(days=interval)).isoformat()
    return interval, round(ease, 4), reps, due

def _deck_stats(c, deck_id: int) -> dict:
    total = c.execute("SELECT COUNT(*) FROM fc_cards WHERE deck_id=?", [deck_id]).fetchone()[0]
    due   = c.execute(
        "SELECT COUNT(*) FROM fc_cards WHERE deck_id=? AND due_date<=?",
        [deck_id, _date.today().isoformat()]
    ).fetchone()[0]
    new   = c.execute(
        "SELECT COUNT(*) FROM fc_cards WHERE deck_id=? AND total_reviews=0",
        [deck_id]
    ).fetchone()[0]
    return {"total": total, "due": due, "new": new}


@app.route("/api/flashcards/decks")
def fc_get_decks():
    with sqlite3.connect(DATABASE) as c:
        c.row_factory = sqlite3.Row
        decks = c.execute("SELECT * FROM fc_decks ORDER BY name").fetchall()
        out = []
        for d in decks:
            s = _deck_stats(c, d["id"])
            out.append({**dict(d), **s})
    return jsonify({"ok": True, "decks": out})


@app.route("/api/flashcards/decks", methods=["POST"])
def fc_create_deck():
    data = request.get_json(force=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Nom requis"}), 400
    with sqlite3.connect(DATABASE) as c:
        try:
            cur = c.execute(
                "INSERT INTO fc_decks(name, created_at, anki_name) VALUES(?,?,?)",
                [name, datetime.now(timezone.utc).isoformat(), data.get("anki_name")]
            )
            deck_id = cur.lastrowid
        except sqlite3.IntegrityError:
            return jsonify({"error": f"Le deck «{name}» existe déjà"}), 409
    return jsonify({"ok": True, "id": deck_id, "name": name})


@app.route("/api/flashcards/decks/<int:deck_id>", methods=["DELETE"])
def fc_delete_deck(deck_id):
    with sqlite3.connect(DATABASE) as c:
        c.execute("DELETE FROM fc_cards WHERE deck_id=?", [deck_id])
        c.execute("DELETE FROM fc_decks WHERE id=?", [deck_id])
    return jsonify({"ok": True})


@app.route("/api/flashcards/decks/<int:deck_id>/cards")
def fc_get_cards(deck_id):
    due_only = request.args.get("due") == "1"
    today    = _date.today().isoformat()
    with sqlite3.connect(DATABASE) as c:
        c.row_factory = sqlite3.Row
        if due_only:
            cards = c.execute(
                "SELECT * FROM fc_cards WHERE deck_id=? AND due_date<=? ORDER BY due_date",
                [deck_id, today]
            ).fetchall()
        else:
            cards = c.execute(
                "SELECT * FROM fc_cards WHERE deck_id=? ORDER BY id", [deck_id]
            ).fetchall()
    return jsonify({"ok": True, "cards": [dict(r) for r in cards]})


@app.route("/api/flashcards/decks/<int:deck_id>/cards", methods=["POST"])
def fc_add_cards(deck_id):
    data  = request.get_json(force=True) or {}
    cards = data.get("cards", [])
    if not cards:
        return jsonify({"error": "Aucune carte"}), 400
    today = _date.today().isoformat()
    with sqlite3.connect(DATABASE) as c:
        # Vérifier que le deck existe
        if not c.execute("SELECT id FROM fc_decks WHERE id=?", [deck_id]).fetchone():
            return jsonify({"error": "Deck introuvable"}), 404
        count = 0
        for card in cards:
            front = (card.get("front") or "").strip()
            back  = (card.get("back")  or "").strip()
            if not front or not back:
                continue
            anki_id = card.get("anki_note_id")
            # Éviter les doublons si import Anki
            if anki_id:
                existing = c.execute(
                    "SELECT id FROM fc_cards WHERE deck_id=? AND anki_note_id=?",
                    [deck_id, anki_id]
                ).fetchone()
                if existing:
                    # Mettre à jour le contenu si modifié dans Anki
                    c.execute(
                        "UPDATE fc_cards SET front=?, back=? WHERE id=?",
                        [front, back, existing[0]]
                    )
                    continue
            c.execute(
                """INSERT INTO fc_cards(deck_id,front,back,anki_note_id,due_date)
                   VALUES(?,?,?,?,?)""",
                [deck_id, front, back, anki_id, today]
            )
            count += 1
    return jsonify({"ok": True, "added": count})


@app.route("/api/flashcards/cards/<int:card_id>/answer", methods=["POST"])
def fc_answer_card(card_id):
    """Enregistre la réponse et applique SM-2."""
    data    = request.get_json(force=True) or {}
    quality = int(data.get("quality", 3))   # 0-5
    quality = max(0, min(5, quality))
    with sqlite3.connect(DATABASE) as c:
        c.row_factory = sqlite3.Row
        card = c.execute("SELECT * FROM fc_cards WHERE id=?", [card_id]).fetchone()
        if not card:
            return jsonify({"error": "Carte introuvable"}), 404
        card = dict(card)
        new_int, new_ease, new_reps, new_due = _sm2(
            card["interval"], card["ease_factor"], card["repetitions"], quality
        )
        correct = 1 if quality >= 3 else 0
        c.execute("""UPDATE fc_cards SET
            interval=?, ease_factor=?, repetitions=?, due_date=?,
            last_reviewed=?, total_reviews=total_reviews+1,
            correct_reviews=correct_reviews+?
            WHERE id=?""",
            [new_int, new_ease, new_reps, new_due,
             datetime.now(timezone.utc).isoformat(), correct, card_id]
        )
    return jsonify({"ok": True, "next_due": new_due, "interval": new_int})


@app.route("/api/flashcards/cards/<int:card_id>", methods=["DELETE"])
def fc_delete_card(card_id):
    with sqlite3.connect(DATABASE) as c:
        c.execute("DELETE FROM fc_cards WHERE id=?", [card_id])
    return jsonify({"ok": True})


@app.route("/api/flashcards/stats")
def fc_stats():
    """Stats globales : cartes dues, streak de révision."""
    today = _date.today().isoformat()
    with sqlite3.connect(DATABASE) as c:
        total_due = c.execute(
            "SELECT COUNT(*) FROM fc_cards WHERE due_date<=?", [today]
        ).fetchone()[0]
        total_cards = c.execute("SELECT COUNT(*) FROM fc_cards").fetchone()[0]
        total_decks = c.execute("SELECT COUNT(*) FROM fc_decks").fetchone()[0]
        reviewed_today = c.execute(
            "SELECT COUNT(*) FROM fc_cards WHERE last_reviewed LIKE ?",
            [today + "%"]
        ).fetchone()[0]
    return jsonify({
        "ok": True,
        "total_due": total_due,
        "total_cards": total_cards,
        "total_decks": total_decks,
        "reviewed_today": reviewed_today,
    })


if __name__ == "__main__":
    is_prod = os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("PORT")
    port = int(os.environ.get("PORT", 5000))
    print("=" * 50)
    print(f"  Garmin Dashboard  ->  http://localhost:{port}")
    print("=" * 50)
    app.run(debug=not is_prod, host="0.0.0.0", port=port)

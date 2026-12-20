import io
import json
import os
import re
import time
import unicodedata
from datetime import datetime
from difflib import SequenceMatcher
from google import genai
from google.genai import types
from google.genai.errors import ClientError, ServerError
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload
import gspread
import firebase_admin
from firebase_admin import credentials, firestore
from PIL import Image, ImageDraw, ImageFont

# --- CONFIG ---
SA_INFO = json.loads(os.environ["GCP_SA_KEY"])
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
DRIVE_FOLDER_ID = os.environ["DRIVE_FOLDER_ID"].strip()
SHEET_ID = os.environ["SHEET_ID"].strip()

PRIMARY_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
FALLBACK_MODEL = os.environ.get("GEMINI_FALLBACK_MODEL", "").strip()
REQUEST_INTERVAL_SECONDS = float(os.environ.get("GEMINI_MIN_INTERVAL", "4.5"))

MIN_TRAIN_POOL = 14
TRAIN_THRESHOLD = 70000
VIP_MIN = 50000
LEAGUE_LIMIT = 4

SCOPES = [
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
]

# --- 1. INIT CLIENTS ---
google_creds = service_account.Credentials.from_service_account_info(SA_INFO, scopes=SCOPES)
drive_service = build("drive", "v3", credentials=google_creds)
gc = gspread.authorize(google_creds)

if not firebase_admin._apps:
    firebase_admin.initialize_app(credentials.Certificate(SA_INFO))
db = firestore.client()

genai_client = genai.Client(api_key=GEMINI_API_KEY)


def get_oauth_drive_service():
    oauth_creds = Credentials(
        token=None,
        refresh_token=os.environ["GDRIVE_REFRESH_TOKEN"].strip(),
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["GDRIVE_CLIENT_ID"].strip(),
        client_secret=os.environ["GDRIVE_CLIENT_SECRET"].strip(),
        scopes=["https://www.googleapis.com/auth/drive"],
    )
    return build("drive", "v3", credentials=oauth_creds)


def get_parent_folder_id(oauth_drive, folder_id: str) -> str:
    meta = oauth_drive.files().get(fileId=folder_id, fields="id, name, parents").execute()
    parents = meta.get("parents") or []
    if parents:
        print(f"Parent folder resolved: {parents[0]} (parent of '{meta.get('name')}')")
        return parents[0]
    return folder_id


def upload_to_drive(oauth_drive, file_path: str, file_name: str, folder_id: str):
    media = MediaFileUpload(file_path, mimetype="image/png", resumable=True)
    file_metadata = {"name": file_name, "parents": [folder_id]}
    f = (
        oauth_drive.files()
        .create(body=file_metadata, media_body=media, fields="id, webViewLink")
        .execute()
    )
    print(f"Uploaded '{file_name}' to Drive folder {folder_id} (ID: {f['id']})")
    return f.get("webViewLink", "")


def load_font(size: int, bold: bool = False):
    paths = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
        ]
    )
    for p in paths:
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


# --- NORMALIZZAZIONE & CANONICALIZZAZIONE ANTI-HOMOGLYPH ---
HOMOGLYPH_MAP = str.maketrans({
    # Maiuscole / simboli simili
    "Ξ": "E", "Ε": "E", "Е": "E", "€": "E",
    "§": "S", "Ѕ": "S", "$": "S",
    "Ϡ": "X", "Χ": "X", "Х": "X", "×": "X", "Ⱬ": "X", "ⱬ": "X",
    "Η": "H", "Н": "H",
    "Α": "A", "А": "A",
    "Β": "B", "В": "B",
    "С": "C", "Ϲ": "C",
    "І": "I", "Ι": "I", "Ӏ": "I",
    "Κ": "K", "К": "K",
    "Μ": "M", "М": "M",
    "О": "O", "Ο": "O", "0": "O",
    "Р": "P", "Ρ": "P",
    "Τ": "T", "Т": "T",
    "Υ": "Y", "У": "Y",
    "Ζ": "Z",
    # Minuscole / simboli simili
    "н": "N", "η": "N",
    "α": "A", "а": "A",
    "σ": "O", "о": "O", "ο": "O",
    "χ": "X", "х": "X",
    "е": "E", "ε": "E",
    "с": "C",
    "і": "I", "ı": "I",
    "к": "K",
    "м": "M",
    "р": "P",
    "т": "T",
    "у": "Y",
    "ѕ": "S",
})


def norm(name: str) -> str:
    return re.sub(r"\s+", " ", name.strip()).lower()


def skeleton_key(name: str) -> str:
    """Chiave canonica anti-homoglyph (es. EL RUBESH / ΞL RUBΞSн / ΞL RUBE§H -> ELRUBESH)."""
    if not name:
        return ""
    s = unicodedata.normalize("NFKC", name.strip())
    s = s.translate(HOMOGLYPH_MAP)
    s = "".join(
        ch for ch in unicodedata.normalize("NFD", s)
        if unicodedata.category(ch) != "Mn"
    )
    s = s.upper()
    s = re.sub(r"[^A-Z0-9]+", "", s)
    return s


def _trailing_digits(s: str) -> str:
    m = re.search(r"(\d+)$", s)
    return m.group(1) if m else ""


def get_official_allies_list(cols) -> list[str]:
    return cols.get("R4", []) + cols.get("R3", []) + cols.get("R2", [])


def resolve_to_official_ally(
    raw_name: str,
    official_allies: list[str],
    auto_threshold: float = 0.88,
    warn_threshold: float = 0.78,
    warnings_out: list[str] | None = None,
) -> str:
    """
    1) Match esatto o skeleton_key identico -> risolve silenziosamente.
    2) Fuzzy >= auto_threshold (senza conflitto di numeri finali) -> risolve + emette warning.
    3) Fuzzy tra warn_threshold e auto_threshold (o numeri finali diversi) -> NON fonde, emette avviso.
    """
    cleaned = re.sub(r"\s+", " ", str(raw_name or "").strip())
    if not cleaned:
        return ""

    # 1. Match esatto (case-insensitive)
    for ally in official_allies:
        if cleaned.casefold() == ally.casefold():
            return ally

    # 2. Match esatto su skeleton_key anti-homoglyph (certo)
    target_key = skeleton_key(cleaned)
    if target_key:
        for ally in official_allies:
            if skeleton_key(ally) == target_key:
                return ally

    # 3. Valutazione fuzzy su skeleton_key
    best_ally = None
    best_score = 0.0
    best_ally_key = ""
    if len(target_key) >= 4:
        for ally in official_allies:
            ally_key = skeleton_key(ally)
            if not ally_key:
                continue
            score = SequenceMatcher(None, target_key, ally_key).ratio()
            if score > best_score:
                best_score = score
                best_ally = ally
                best_ally_key = ally_key

    if best_ally:
        same_digits = _trailing_digits(target_key) == _trailing_digits(best_ally_key)

        if best_score >= auto_threshold and same_digits:
            msg = f"Auto-match ({best_score:.0%}): '{cleaned}' -> '{best_ally}'"
            print(f"  [WARNING] {msg}")
            if warnings_out is not None and msg not in warnings_out:
                warnings_out.append(msg)
            return best_ally

        if best_score >= warn_threshold:
            msg = (
                f"Verifica nome ({best_score:.0%}): '{cleaned}' simile a '{best_ally}' "
                f"(non unito in automatico)"
            )
            print(f"  [ALERT] {msg}")
            if warnings_out is not None and msg not in warnings_out:
                warnings_out.append(msg)

    return cleaned


def extract_league_prefix(col_a_value: str) -> str:
    m = re.match(r"^(Lega\s+\d+)", col_a_value.strip(), re.IGNORECASE)
    return m.group(1).lower() if m else ""


def _parse_retry_delay_seconds(exc: ClientError, default_wait: float) -> float:
    msg = str(exc)
    m = re.search(r"retry in\s+([0-9]+(?:\.[0-9]+)?)s", msg, re.IGNORECASE)
    if m:
        val = float(m.group(1))
        if val > 1.0:
            return min(val + 2.0, 90.0)
    m2 = re.search(r"'retryDelay':\s*'([0-9]+(?:\.[0-9]+)?)s'", msg)
    if m2:
        val = float(m2.group(1))
        if val > 1.0:
            return min(val + 2.0, 90.0)
    return default_wait


def generate_content_with_retry(
    client,
    *,
    model: str,
    contents,
    config=None,
    fallback_model: str = "",
    max_retries: int = 6,
):
    """Esegue generate_content con retry su 429 RESOURCE_EXHAUSTED, 503 UNAVAILABLE ed eventuale fallback."""
    delay_503 = 2
    delay_429 = 15.0
    for attempt in range(1, max_retries + 1):
        try:
            return client.models.generate_content(
                model=model,
                contents=contents,
                config=config,
            )
        except ClientError as e:
            if e.code == 429 and attempt < max_retries:
                wait_s = _parse_retry_delay_seconds(e, delay_429)
                print(
                    f"  [Gemini 429] Quota/RPM temporanea su '{model}' "
                    f"(tentativo {attempt}/{max_retries}), attendo {wait_s:.1f}s..."
                )
                time.sleep(wait_s)
                delay_429 = min(delay_429 * 1.5, 75.0)
                continue
            raise
        except ServerError as e:
            if e.code == 503 and attempt < max_retries:
                print(
                    f"  [Gemini 503] Tentativo {attempt}/{max_retries} su '{model}', "
                    f"nuovo tentativo tra {delay_503}s..."
                )
                time.sleep(delay_503)
                delay_503 *= 2
                continue
            if e.code == 503 and fallback_model and fallback_model != model:
                print(
                    f"  [Gemini 503] '{model}' ancora non disponibile, "
                    f"provo fallback '{fallback_model}'..."
                )
                return client.models.generate_content(
                    model=fallback_model,
                    contents=contents,
                    config=config,
                )
            raise


# --- 2. READ & UPDATE ALLEATI (3 COLONNE: R4 | R3 | R2) ---
def load_alleati(sh):
    ws = sh.worksheet("ALLEATI")
    rows = ws.get_all_values()
    cols = {"R4": [], "R3": [], "R2": []}

    for r in rows[1:]:
        if len(r) > 0 and r[0].strip():
            cols["R4"].append(r[0].strip())
        if len(r) > 1 and r[1].strip():
            cols["R3"].append(r[1].strip())
        if len(r) > 2 and r[2].strip():
            cols["R2"].append(r[2].strip())

    return ws, cols


def build_members_map(cols):
    members = {}
    for rank in ("R4", "R3", "R2"):
        for name in cols[rank]:
            sk = skeleton_key(name) or norm(name)
            members[sk] = {"name": name, "rank": rank}
    return members


def update_alleati_with_r2(ws, cols, r2_extracted, warnings_out=None):
    """Aggiorna la colonna R2 di ALLEATI con i nomi letti dagli screenshot R2/R1."""
    if not r2_extracted:
        return cols

    official_allies = get_official_allies_list(cols)
    new_r2_map = {}
    for raw_n in r2_extracted:
        if not raw_n.strip():
            continue
        resolved = resolve_to_official_ally(raw_n, official_allies, warnings_out=warnings_out)
        sk = skeleton_key(resolved) or norm(resolved)
        new_r2_map[sk] = resolved

    old_r2 = list(cols["R2"])

    new_r4 = [n for n in cols["R4"] if (skeleton_key(n) or norm(n)) not in new_r2_map]
    new_r3 = [n for n in cols["R3"] if (skeleton_key(n) or norm(n)) not in new_r2_map]

    r4_r3_keys = {(skeleton_key(n) or norm(n)) for n in new_r4 + new_r3}
    for old_name in old_r2:
        sk_old = skeleton_key(old_name) or norm(old_name)
        if sk_old not in new_r2_map and sk_old not in r4_r3_keys:
            new_r3.append(old_name)
            r4_r3_keys.add(sk_old)

    existing_map = build_members_map(cols)
    new_r2 = [
        existing_map[k]["name"] if k in existing_map else orig_name
        for k, orig_name in new_r2_map.items()
    ]

    new_r4.sort(key=lambda s: s.lower())
    new_r3.sort(key=lambda s: s.lower())
    new_r2.sort(key=lambda s: s.lower())

    max_len = max(len(new_r4), len(new_r3), len(new_r2))
    out_rows = [[f"R4 ({len(new_r4)})", f"R3 ({len(new_r3)})", f"R2 ({len(new_r2)})"]]
    for i in range(max_len):
        out_rows.append([
            new_r4[i] if i < len(new_r4) else "",
            new_r3[i] if i < len(new_r3) else "",
            new_r2[i] if i < len(new_r2) else "",
        ])

    prev_len = max(len(cols["R4"]), len(cols["R3"]), len(cols["R2"])) + 1
    while len(out_rows) < prev_len:
        out_rows.append(["", "", ""])

    ws.update(range_name=f"A1:C{len(out_rows)}", values=out_rows)
    print(f"Scheda ALLEATI aggiornata: R4={len(new_r4)}, R3={len(new_r3)}, R2={len(new_r2)}")
    return {"R4": new_r4, "R3": new_r3, "R2": new_r2}


# --- 3. DOWNLOAD & CLASSIFY ALL SCREENSHOTS FROM DRIVE ---
def extract_all_from_drive():
    q = f"'{DRIVE_FOLDER_ID}' in parents and mimeType contains 'image/' and trashed = false"
    files = drive_service.files().list(q=q, fields="files(id, name, mimeType)").execute().get("files", [])
    if not files:
        msg = "BLOCCATO: nessun file trovato in 05 Personale > 00. Last War > Donazioni. Carica gli screenshot e riprova."
        write_drive_check("BLOCKED", msg, {"donations": 0, "vs": 0, "r2": 0})
        raise RuntimeError(msg)

    print(f"Trovati {len(files)} screenshot su Drive (intervallo tra chiamate: {REQUEST_INTERVAL_SECONDS}s).")
    donations = {}
    vs_entries = {}
    vs_type = ""
    r2_names = []

    prompt = (
        "Analizza questo screenshot di Last War: Survival Game e classificalo in UNO di questi tipi:\n"
        '1) "DONATIONS": classifica donazioni settimanali alleanza (punteggi tipici 0 - 150.000). '
        "Ignora la riga verde riassuntiva in fondo (duplicato del giocatore corrente).\n"
        '2) "VS": classifica Duello Alleanza / VS (punteggi in milioni es. 12.4M, 45,200,000). '
        'Indica anche "vs_type": "PUSH" se è classifica settimanale/totale, "ECO" se è classifica giornaliera (es. sabato), altrimenti "".\n'
        '3) "RANK_R2": lista membri dell\'alleanza che mostra i gradi R2 o R1.\n'
        '4) "OTHER": qualsiasi altra schermata.\n\n'
        "Rispondi SOLO con un JSON valido in questo formato:\n"
        "{\n"
        '  "type": "DONATIONS" | "VS" | "RANK_R2" | "OTHER",\n'
        '  "vs_type": "PUSH" | "ECO" | "",\n'
        '  "entries": [\n'
        '    {"name": "NomeEsatto", "points": 75400, "rank": 1}\n'
        "  ]\n"
        "}\n"
        "REGOLE IMPORTANTI:\n"
        "- Rimuovi eventuali prefissi di grado (R1, R2, R3, R4, R5) dal nome del giocatore.\n"
        "- Mantieni ESATTAMENTE caratteri speciali, accenti, simboli e alfabeti (cirillico, greco, cinese, ecc.).\n"
        "- Per DONATIONS e VS converti i punti in intero (es. 75,400 -> 75400; 12.4M -> 12400000).\n"
        "- Per RANK_R2 inserisci solo i giocatori di grado R2 o R1 (points=0)."
    )

    for idx, f in enumerate(files):
        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, drive_service.files().get_media(fileId=f["id"]))
        done = False
        while not done:
            _, done = downloader.next_chunk()
        img_bytes = buf.getvalue()

        resp = generate_content_with_retry(
            genai_client,
            model=PRIMARY_MODEL,
            contents=[
                types.Part.from_bytes(data=img_bytes, mime_type=f["mimeType"]),
                prompt,
            ],
            config=types.GenerateContentConfig(response_mime_type="application/json"),
            fallback_model=FALLBACK_MODEL,
            max_retries=6,
        )
        parsed = json.loads(resp.text)
        kind = str(parsed.get("type", "OTHER")).upper()
        entries = parsed.get("entries", [])
        print(f"  - {f['name']}: classificato come {kind} ({len(entries)} voci)")

        if kind == "DONATIONS":
            for item in entries:
                n = str(item.get("name", "")).strip()
                pts = int(float(item.get("points", 0) or 0))
                if not n:
                    continue
                k = skeleton_key(n) or norm(n)
                if k not in donations or pts > donations[k]["points"]:
                    donations[k] = {"name": n, "points": pts}

        elif kind == "VS":
            if parsed.get("vs_type") and not vs_type:
                vs_type = str(parsed["vs_type"]).upper()
            for item in entries:
                n = str(item.get("name", "")).strip()
                pts = int(float(item.get("points", 0) or 0))
                rk = int(item.get("rank", 999) or 999)
                if not n:
                    continue
                k = skeleton_key(n) or norm(n)
                if k not in vs_entries or pts > vs_entries[k]["points"]:
                    vs_entries[k] = {"name": n, "points": pts, "rank": rk}

        elif kind == "RANK_R2":
            for item in entries:
                n = str(item.get("name", "")).strip()
                if n:
                    r2_names.append(n)

        if idx < len(files) - 1 and REQUEST_INTERVAL_SECONDS > 0:
            time.sleep(REQUEST_INTERVAL_SECONDS)

    vs_list = sorted(vs_entries.values(), key=lambda x: (-x["points"], x["rank"]))
    return list(donations.values()), vs_list, vs_type, r2_names


# --- 4. PRE-FLIGHT VALIDATION & FIRESTORE STATUS ---
def write_drive_check(state: str, message: str, counts: dict, warnings: list[str] | None = None):
    db.collection("draws").document("drive_check").set({
        "status": state,  # "OK" | "BLOCKED" | "CONFIRM_R2"
        "message": message,
        "warnings": warnings or [],
        "donationsCount": counts.get("donations", 0),
        "vsCount": counts.get("vs", 0),
        "r2Count": counts.get("r2", 0),
        "updatedAt": firestore.SERVER_TIMESTAMP,
    })


def validate_extracted_data(donations, vs_list, r2_names):
    allow_missing_r2 = os.environ.get("ALLOW_MISSING_R2", "false").strip().lower() == "true"
    counts = {
        "donations": len(donations),
        "vs": len(vs_list),
        "r2": len(r2_names),
    }

    missing_required = []
    if not donations:
        missing_required.append("Donazioni (0 rilevati)")
    if not vs_list:
        missing_required.append("Classifica VS (0 rilevati)")

    if missing_required:
        msg = (
            f"BLOCCATO: mancano schermate obbligatorie — {', '.join(missing_required)}. "
            "Carica gli screenshot mancanti in 05 Personale > 00. Last War > Donazioni e riprova."
        )
        write_drive_check("BLOCKED", msg, counts)
        raise RuntimeError(msg)

    if not r2_names and not allow_missing_r2:
        msg = (
            f"Trovati {len(donations)} giocatori Donazioni e {len(vs_list)} voci VS, "
            "ma 0 screenshot R1/R2. Vuoi procedere comunque mantenendo le impostazioni precedenti?"
        )
        write_drive_check("CONFIRM_R2", msg, counts)
        print(msg)
        return False

    return True


def build_candidate_pools(donations, cols, r2_names, warnings_out=None):
    """Costruisce i pool Train (>= 75.000, minimo 14) e VIP (50.000-74.999) escludendo R2/R1 con matching canonico."""
    official_allies = get_official_allies_list(cols)

    r2_keys = set()
    for n in r2_names:
        resolved = resolve_to_official_ally(n, official_allies, warnings_out=warnings_out)
        r2_keys.add(skeleton_key(resolved) or norm(resolved))
    if not r2_keys:
        r2_keys = {(skeleton_key(n) or norm(n)) for n in cols.get("R2", [])}

    eligible_by_key = {}

    for item in donations:
        raw_name = item["name"].strip()
        pts = int(item.get("points", 0) or 0)
        if not raw_name or pts < VIP_MIN:
            continue
        official_name = resolve_to_official_ally(raw_name, official_allies, warnings_out=warnings_out)
        sk = skeleton_key(official_name) or norm(official_name)
        if sk in r2_keys:
            continue
        if sk not in eligible_by_key or pts > eligible_by_key[sk]["points"]:
            eligible_by_key[sk] = {"name": official_name, "points": pts}

    eligible = sorted(eligible_by_key.values(), key=lambda x: -x["points"])

    above_train = [x for x in eligible if x["points"] >= TRAIN_THRESHOLD]
    if len(above_train) >= MIN_TRAIN_POOL:
        train_items = above_train
    else:
        train_items = eligible[:MIN_TRAIN_POOL]

    train_keys = {(skeleton_key(x["name"]) or norm(x["name"])) for x in train_items}
    vip_items = [
        x for x in eligible
        if (skeleton_key(x["name"]) or norm(x["name"])) not in train_keys and x["points"] >= VIP_MIN
    ]

    return [x["name"] for x in train_items], [x["name"] for x in vip_items]


def get_next_week_r4_slot1_names(sh, official_allies: list[str]):
    """Legge i nomi R4/R5 già assegnati in Fascia 1 (Lun-Mer) della prossima settimana vuota in CALENDARIO."""
    ws = sh.worksheet("CALENDARIO")
    rows = ws.get_all_values()
    for i, r in enumerate(rows):
        val = r[0].strip() if r else ""
        if val.startswith("Lega ") and i + 6 < len(rows):
            e_empty = all(not (rows[i + d][4].strip() if len(rows[i + d]) > 4 else "") for d in range(7))
            if e_empty:
                used = set()
                for d in (0, 1, 2):
                    row_d = rows[i + d]
                    for col_i in (2, 3):
                        if len(row_d) > col_i and row_d[col_i].strip():
                            resolved = resolve_to_official_ally(row_d[col_i], official_allies)
                            used.add(skeleton_key(resolved) or norm(resolved))
                return used
    return set()


def classify_vs_candidates(vs_list, r4_slot1_used, official_allies: list[str], warnings_out=None):
    """Classifica i candidati VS normalizzati su ALLEATI escludendo R4/R5 già in Fascia 1."""
    sorted_vs = sorted(
        [e for e in vs_list if isinstance(e, dict) and str(e.get("name", "")).strip()],
        key=lambda x: x.get("rank", 999999),
    )
    out = []
    seen_vs_keys = set()
    eligible_idx = 0

    for item in sorted_vs:
        raw_name = str(item["name"]).strip()
        official_name = resolve_to_official_ally(raw_name, official_allies, warnings_out=warnings_out)
        sk = skeleton_key(official_name) or norm(official_name)
        if not sk or sk in seen_vs_keys:
            continue
        seen_vs_keys.add(sk)

        if sk in r4_slot1_used:
            role = "R4 SLOT 1"
        else:
            eligible_idx += 1
            if eligible_idx <= 4:
                role = f"TRAIN #{eligible_idx}"
            elif eligible_idx <= 8:
                role = f"VIP #{eligible_idx - 4}"
            else:
                role = f"RESERVE #{eligible_idx - 8}"

        out.append({
            "rank": item.get("rank", len(out) + 1),
            "name": official_name,
            "points": int(item.get("points", 0) or 0),
            "role": role,
        })
    return out


def generate_candidates_image(train_candidates, vip_candidates, vs_classified, vs_type, out_path):
    W = 1080
    f_title = load_font(48, bold=True)
    f_sub = load_font(23, bold=False)
    f_badge = load_font(22, bold=True)
    f_sec = load_font(24, bold=True)
    f_item = load_font(23, bold=True)
    f_num = load_font(21, bold=True)
    f_tag = load_font(18, bold=True)
    f_foot = load_font(19, bold=False)

    sections = [
        ("TRAIN CANDIDATES (DRAW POOL)", [(i + 1, n, "") for i, n in enumerate(train_candidates)], "#38BDF8", "#BAE6FD"),
        ("VIP CANDIDATES (DRAW POOL)", [(i + 1, n, "") for i, n in enumerate(vip_candidates)], "#10B981", "#A7F3D0"),
        (
            "VS RANKING — SLOT 1 (THU–SUN + RESERVES)",
            [(x["rank"], x["name"], x["role"]) for x in vs_classified],
            "#F59E0B",
            "#FDE68A",
        ),
    ]

    row_h = 44
    total_h = 230
    for _, rows_sec, _, _ in sections:
        total_h += 68 + max(len(rows_sec), 1) * row_h + 18 + 22
    H = max(total_h + 110, 1280)

    img = Image.new("RGB", (W, H), "#090E1A")
    draw = ImageDraw.Draw(img)

    date_str = datetime.now().strftime("%d/%m/%Y")
    mode_up = (vs_type or "PUSH").upper()

    draw.rounded_rectangle([32, 24, W - 32, 196], radius=18, fill="#10182B", outline="#24324D", width=2)
    draw.rectangle([32, 24, W - 32, 34], fill="#38BDF8")

    draw.text((64, 76), "ELIGIBLE CANDIDATES", fill="#FFFFFF", font=f_title, anchor="lm")
    draw.text((64, 136), f"HALO ALLIANCE  •  {date_str}", fill="#94A3B8", font=f_sub, anchor="lm")

    mode_fill = "#D97706" if mode_up == "PUSH" else "#059669"
    mode_out = "#FBBF24" if mode_up == "PUSH" else "#34D399"
    draw.rounded_rectangle([W - 275, 58, W - 62, 114], radius=12, fill=mode_fill, outline=mode_out, width=2)
    draw.text((W - 168, 86), f"VS: {mode_up}", fill="#FFFFFF", font=f_badge, anchor="mm")

    y_top = 224
    for title, items, accent, text_col in sections:
        box_h = 68 + max(len(items), 1) * row_h + 16
        draw.rounded_rectangle([32, y_top, W - 32, y_top + box_h], radius=16, fill="#10182B", outline="#24324D", width=2)

        draw.rounded_rectangle([52, y_top + 18, 60, y_top + 46], radius=4, fill=accent)
        draw.text((76, y_top + 32), title, fill="#FFFFFF", font=f_sec, anchor="lm")
        draw.text((W - 56, y_top + 32), f"{len(items)} PLAYERS", fill="#94A3B8", font=f_foot, anchor="rm")
        draw.line([(52, y_top + 60), (W - 52, y_top + 60)], fill="#1E293B", width=2)

        if not items:
            draw.text((64, y_top + 88), "No eligible players", fill="#94A3B8", font=f_item, anchor="lm")
        else:
            y_curr = y_top + 86
            for i, (rk, name, role_tag) in enumerate(items):
                draw.text((64, y_curr), f"#{rk}", fill=accent, font=f_num, anchor="lm")
                draw.text((132, y_curr), str(name), fill=text_col, font=f_item, anchor="lm")
                if role_tag:
                    if role_tag.startswith("TRAIN"):
                        t_bg, t_fg = "#0C4A6E", "#7DD3FC"
                    elif role_tag.startswith("VIP"):
                        t_bg, t_fg = "#064E3B", "#6EE7B7"
                    elif role_tag.startswith("RESERVE"):
                        t_bg, t_fg = "#3B2406", "#FCD34D"
                    else:
                        t_bg, t_fg = "#1E293B", "#94A3B8"
                    pill_w = 185
                    draw.rounded_rectangle(
                        [W - 54 - pill_w, y_curr - 14, W - 54, y_curr + 14],
                        radius=8,
                        fill=t_bg,
                    )
                    draw.text((W - 54 - pill_w // 2, y_curr), role_tag, fill=t_fg, font=f_tag, anchor="mm")
                if i < len(items) - 1:
                    draw.line([(52, y_curr + 22), (W - 52, y_curr + 22)], fill="#172033", width=1)
                y_curr += row_h

        y_top += box_h + 22

    draw.rounded_rectangle([32, H - 96, W - 32, H - 24], radius=14, fill="#10182B", outline="#24324D", width=2)
    draw.text(
        (W // 2, H - 60),
        "Pre-Draw Candidate Pools & VS Reserves (#9+)  •  HALO Alliance",
        fill="#94A3B8",
        font=f_foot,
        anchor="mm",
    )

    img.save(out_path, "PNG")
    print(f"Candidates image generated: {out_path}")


def upsert_weekly_draft(train_candidates, vip_candidates, vs_list, vs_type, warnings=None):
    """Aggiorna la bozza DRAFT esistente (mantenendo i parametri configurati) o ne crea una nuova."""
    existing_drafts = list(
        db.collection("draws").where("status", "==", "DRAFT").limit(1).stream()
    )

    if existing_drafts:
        doc_ref = existing_drafts[0].reference
        doc_ref.update({
            "trainCandidates": train_candidates,
            "vipCandidates": vip_candidates,
            "vsEntries": vs_list,
            "vsType": vs_type or "",
            "matchWarnings": warnings or [],
            "updatedAt": firestore.SERVER_TIMESTAMP,
        })
        print(f"Bozza DRAFT aggiornata ({doc_ref.id}): Train={len(train_candidates)}, VIP={len(vip_candidates)}")
    else:
        doc_ref = db.collection("draws").document()
        doc_ref.set({
            "status": "DRAFT",
            "trainCandidates": train_candidates,
            "vipCandidates": vip_candidates,
            "vsEntries": vs_list,
            "vsType": vs_type or "",
            "matchWarnings": warnings or [],
            "trainCount": 7,
            "trainReserveCount": 5,
            "vipCount": 7,
            "vipReserveCount": 5,
            "replayHours": 6,
            "stepSeconds": 2,
            "createdAt": firestore.SERVER_TIMESTAMP,
            "updatedAt": firestore.SERVER_TIMESTAMP,
        })
        print(f"Nuova bozza DRAFT creata ({doc_ref.id}): Train={len(train_candidates)}, VIP={len(vip_candidates)}")


def main():
    donations, vs_list, vs_type, r2_names = extract_all_from_drive()

    if not validate_extracted_data(donations, vs_list, r2_names):
        return

    match_warnings = []
    sh = gc.open_by_key(SHEET_ID)
    ws_alleati, cols = load_alleati(sh)
    if r2_names:
        cols = update_alleati_with_r2(ws_alleati, cols, r2_names, warnings_out=match_warnings)

    official_allies = get_official_allies_list(cols)

    train_candidates, vip_candidates = build_candidate_pools(donations, cols, r2_names, warnings_out=match_warnings)
    r4_slot1_used = get_next_week_r4_slot1_names(sh, official_allies)
    vs_classified = classify_vs_candidates(vs_list, r4_slot1_used, official_allies, warnings_out=match_warnings)

    counts = {"donations": len(donations), "vs": len(vs_list), "r2": len(r2_names)}
    status_msg = f"Validazione superata: {len(donations)} Donazioni, {len(vs_list)} VS, {len(r2_names)} R1/R2."
    if match_warnings:
        status_msg += " | AVVISI NOMI: " + " ; ".join(match_warnings)
    write_drive_check("OK", status_msg, counts, warnings=match_warnings)

    upsert_weekly_draft(train_candidates, vip_candidates, vs_classified, vs_type, warnings=match_warnings)

    # Genera e carica l'immagine dei candidati nella cartella padre di Donazioni ("00. Last War")
    if os.environ.get("GDRIVE_REFRESH_TOKEN"):
        cand_path = "HALO_Candidates.png"
        generate_candidates_image(train_candidates, vip_candidates, vs_classified, vs_type, cand_path)
        oauth_drive = get_oauth_drive_service()
        parent_folder_id = get_parent_folder_id(oauth_drive, DRIVE_FOLDER_ID)
        date_str = datetime.now().strftime("%Y-%m-%d")
        upload_to_drive(oauth_drive, cand_path, f"HALO_Candidates_{date_str}.png", parent_folder_id)


if __name__ == "__main__":
    main()

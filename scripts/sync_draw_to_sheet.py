import json
import os
import re
import unicodedata
from datetime import datetime
from difflib import SequenceMatcher
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from google.cloud.firestore_v1.base_query import FieldFilter
import gspread
import firebase_admin
from firebase_admin import credentials, firestore
from PIL import Image, ImageDraw, ImageFont

# --- CONFIG ---
SA_INFO = json.loads(os.environ["GCP_SA_KEY"])
DRIVE_FOLDER_ID = os.environ["DRIVE_FOLDER_ID"].strip()  # Cartella "Donazioni"
SHEET_ID = os.environ["SHEET_ID"].strip()

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/datastore",
]

# --- INIT CLIENTS ---
google_creds = service_account.Credentials.from_service_account_info(SA_INFO, scopes=SCOPES)
gc = gspread.authorize(google_creds)

if not firebase_admin._apps:
    firebase_admin.initialize_app(credentials.Certificate(SA_INFO))
db = firestore.client()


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


def get_or_create_subfolder(oauth_drive, parent_folder_id: str, subfolder_name: str = "Old") -> str:
    safe_name = subfolder_name.replace("'", "\\'")
    q = (
        f"'{parent_folder_id}' in parents and name = '{safe_name}' "
        f"and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    )
    res = oauth_drive.files().list(q=q, fields="files(id, name)", pageSize=10).execute()
    files = res.get("files", [])
    if files:
        return files[0]["id"]

    created = (
        oauth_drive.files()
        .create(
            body={
                "name": subfolder_name,
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [parent_folder_id],
            },
            fields="id",
        )
        .execute()
    )
    print(f"Created subfolder '{subfolder_name}' inside {parent_folder_id} (ID: {created['id']})")
    return created["id"]


def move_file_to_folder(oauth_drive, file_id: str, dest_folder_id: str):
    meta = oauth_drive.files().get(fileId=file_id, fields="parents").execute()
    prev_parents = ",".join(meta.get("parents") or [])
    oauth_drive.files().update(
        fileId=file_id,
        addParents=dest_folder_id,
        removeParents=prev_parents,
        fields="id, parents",
    ).execute()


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
    "н": "H", "η": "N",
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
    return re.sub(r"\s+", " ", str(name).strip()).lower()


def skeleton_key(name: str) -> str:
    """Chiave canonica anti-homoglyph (es. EL RUBESH / ΞL RUBΞSн / ΞL RUBE§H -> ELRUBESH)."""
    if not name:
        return ""
    s = unicodedata.normalize("NFKC", str(name).strip())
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


def canonical_key(name: str) -> str:
    return skeleton_key(name) or norm(name)


def load_official_allies(sh) -> list[str]:
    """Carica tutti i nomi ufficiali dalla scheda ALLEATI (colonne R4, R3, R2)."""
    ws_alleati = sh.worksheet("ALLEATI")
    rows = ws_alleati.get_all_values()
    allies = []
    for r in rows[1:]:
        for col_i in (0, 1, 2):
            if len(r) > col_i and r[col_i].strip():
                allies.append(r[col_i].strip())
    return allies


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


def get_latest_completed_draw():
    draws_ref = db.collection("draws")
    docs = (
        draws_ref.where(filter=FieldFilter("status", "==", "COMPLETED"))
        .order_by("completedAt", direction=firestore.Query.DESCENDING)
        .limit(1)
        .stream()
    )
    for d in docs:
        return d.id, d.to_dict()
    return None, None


def upload_to_drive(oauth_drive, file_path, file_name, folder_id):
    media = MediaFileUpload(file_path, mimetype="image/png", resumable=True)
    file_metadata = {"name": file_name, "parents": [folder_id]}
    f = (
        oauth_drive.files()
        .create(body=file_metadata, media_body=media, fields="id, webViewLink")
        .execute()
    )
    print(f"Uploaded '{file_name}' to Drive folder {folder_id} (ID: {f['id']})")
    return f.get("webViewLink", "")


def pick_with_reserves(primary, reserves, blocked_keys, official_allies, count=7, warnings_out=None):
    chosen = []
    used = set(blocked_keys)
    for raw_name in list(primary) + list(reserves):
        official_name = resolve_to_official_ally(raw_name, official_allies, warnings_out=warnings_out)
        k = canonical_key(official_name)
        if not k or k in used:
            continue
        chosen.append(official_name)
        used.add(k)
        if len(chosen) == count:
            break
    while len(chosen) < count:
        chosen.append("")
    return chosen


def extract_vs_ranked_names(draw_data, official_allies, warnings_out=None):
    entries = draw_data.get("vsEntries") or []
    sorted_entries = sorted(
        [e for e in entries if isinstance(e, dict) and str(e.get("name", "")).strip()],
        key=lambda x: x.get("rank", 999999),
    )
    out = []
    seen = set()
    for e in sorted_entries:
        official_name = resolve_to_official_ally(e["name"], official_allies, warnings_out=warnings_out)
        k = canonical_key(official_name)
        if k and k not in seen:
            seen.add(k)
            out.append(official_name)
    return out


def parse_league_header(col_a_text: str) -> str:
    m = re.search(r"Lega\s*(\d+).*?(\d+/\d+)", col_a_text, re.IGNORECASE)
    if m:
        return f"LEAGUE {m.group(1)} (W{m.group(2)})"
    m2 = re.search(r"Lega\s*(\d+)", col_a_text, re.IGNORECASE)
    if m2:
        return f"LEAGUE {m2.group(1)}"
    return col_a_text.upper() if col_a_text else "WEEKLY LEAGUE"


def short_dd_mm(date_str: str) -> str:
    s = date_str.strip()
    # Formato ISO: YYYY-MM-DD (o YYYY/MM/DD)
    m_iso = re.search(r"\b(\d{4})[/.-](\d{1,2})[/.-](\d{1,2})\b", s)
    if m_iso:
        return f"{int(m_iso.group(3)):02d}/{int(m_iso.group(2)):02d}"
    # Formato italiano: DD/MM/YYYY o DD/MM
    m_it = re.search(r"\b(\d{1,2})[/.-](\d{1,2})(?:[/.-]\d{2,4})?\b", s)
    if m_it:
        return f"{int(m_it.group(1)):02d}/{int(m_it.group(2)):02d}"
    return s


def generate_results_image(draw_data, out_path):
    W, H = 1080, 1920
    img = Image.new("RGB", (W, H), "#090E1A")
    draw = ImageDraw.Draw(img)

    f_title = load_font(52, bold=True)
    f_sub = load_font(24, bold=False)
    f_badge = load_font(22, bold=True)
    f_sec = load_font(25, bold=True)
    f_item = load_font(24, bold=True)
    f_num = load_font(22, bold=True)
    f_foot = load_font(19, bold=False)

    date_str = datetime.now().strftime("%d/%m/%Y")

    draw.rounded_rectangle([32, 24, W - 32, 200], radius=18, fill="#10182B", outline="#24324D", width=2)
    draw.rectangle([32, 24, W - 32, 34], fill="#38BDF8")

    draw.text((64, 66), "OFFICIAL DRAW RESULTS", fill="#FFFFFF", font=f_title, anchor="lm")
    draw.text((64, 134), f"HALO ALLIANCE  •  {date_str}", fill="#94A3B8", font=f_sub, anchor="lm")

    draw.rounded_rectangle([W - 280, 56, W - 64, 108], radius=12, fill="#059669", outline="#10B981", width=2)
    draw.text((W - 172, 82), "COMPLETED", fill="#FFFFFF", font=f_badge, anchor="mm")

    sections = [
        ("TRAIN DRIVERS", draw_data.get("trainDrivers", []), "#38BDF8", "#BAE6FD", 228),
        ("TRAIN RESERVES", draw_data.get("trainReserves", []), "#6366F1", "#C7D2FE", 650),
        ("VIP WINNERS", draw_data.get("vipWinners", []), "#FBBF24", "#FDE68A", 990),
        ("VIP RESERVES", draw_data.get("vipReserves", []), "#F59E0B", "#FCD34D", 1412),
    ]

    for title, items, accent, text_col, y_top in sections:
        row_h = 46
        box_h = 68 + max(len(items), 1) * row_h + 14
        draw.rounded_rectangle([32, y_top, W - 32, y_top + box_h], radius=16, fill="#10182B", outline="#24324D", width=2)

        draw.rounded_rectangle([52, y_top + 18, 60, y_top + 46], radius=4, fill=accent)
        draw.text((76, y_top + 32), title, fill="#FFFFFF", font=f_sec, anchor="lm")
        draw.text((W - 56, y_top + 32), f"{len(items)} PLAYERS", fill="#94A3B8", font=f_foot, anchor="rm")
        draw.line([(52, y_top + 60), (W - 52, y_top + 60)], fill="#1E293B", width=2)

        y_curr = y_top + 86
        for i, name in enumerate(items):
            draw.text((64, y_curr), f"#{i + 1}", fill=accent, font=f_num, anchor="lm")
            draw.text((130, y_curr), str(name), fill=text_col, font=f_item, anchor="lm")
            if i < len(items) - 1:
                draw.line([(52, y_curr + 23), (W - 52, y_curr + 23)], fill="#172033", width=1)
            y_curr += row_h

    draw.rounded_rectangle([32, H - 115, W - 32, H - 28], radius=14, fill="#10182B", outline="#24324D", width=2)
    draw.text((W // 2, H - 84), "All 19:00-20:00 CET Slots  •  Donation Draw", fill="#FBBF24", font=f_badge, anchor="mm")
    draw.text((W // 2, H - 50), "Generated automatically  |  Synced to Google Sheets", fill="#94A3B8", font=f_foot, anchor="mm")

    img.save(out_path, "PNG")
    print(f"Results image generated: {out_path}")


def generate_calendar_image(week_rows, league_label, mode_label, out_path):
    W, H = 1080, 1920
    img = Image.new("RGB", (W, H), "#090E1A")
    draw = ImageDraw.Draw(img)

    f_title = load_font(54, bold=True)
    f_sub = load_font(25, bold=False)
    f_mode = load_font(25, bold=True)
    f_slot_note = load_font(20, bold=True)
    f_col_hdr = load_font(22, bold=True)
    f_day = load_font(26, bold=True)
    f_pill = load_font(20, bold=True)
    f_time = load_font(23, bold=False)
    f_name = load_font(27, bold=True)
    f_foot_b = load_font(23, bold=True)
    f_foot = load_font(20, bold=False)

    d_start = short_dd_mm(week_rows[0][1]) if len(week_rows[0]) > 1 else ""
    d_end = short_dd_mm(week_rows[-1][1]) if len(week_rows[-1]) > 1 else ""
    end_raw = week_rows[-1][1].strip() if len(week_rows[-1]) > 1 else ""
    m_year = re.search(r"\b(20\d{2})\b", end_raw)
    if m_year:
        year_str = m_year.group(1)
    else:
        now = datetime.now()
        year_num = now.year + 1 if (d_start.endswith("/12") and d_end.endswith("/01") and now.month == 12) else now.year
        year_str = str(year_num)

    date_range = f"{d_start} - {d_end}/{year_str}" if d_start and d_end else year_str
    league_en = parse_league_header(league_label)
    mode_up = (mode_label or "PUSH").upper()

    draw.rounded_rectangle([32, 24, W - 32, 206], radius=18, fill="#10182B", outline="#24324D", width=2)
    draw.rectangle([32, 24, W - 32, 34], fill="#F59E0B")

    draw.text((64, 88), "WEEKLY TRAIN & VIP", fill="#FFFFFF", font=f_title, anchor="lm")
    draw.text((64, 144), f"{date_range}  •  {league_en}", fill="#94A3B8", font=f_sub, anchor="lm")

    mode_fill = "#D97706" if mode_up == "PUSH" else "#059669"
    mode_out = "#FBBF24" if mode_up == "PUSH" else "#34D399"
    draw.rounded_rectangle([W - 275, 58, W - 62, 114], radius=12, fill=mode_fill, outline=mode_out, width=2)
    draw.text((W - 168, 86), f"MODE: {mode_up}", fill="#FFFFFF", font=f_mode, anchor="mm")
    draw.text((W - 168, 144), "Slot 1: 14-15 CET", fill="#FBBF24", font=f_slot_note, anchor="mm")

    draw.rounded_rectangle([32, 228, W - 32, 282], radius=12, fill="#131C31", outline="#24324D", width=2)
    draw.text((60, 255), "TIME (CET)", fill="#CBD5E1", font=f_col_hdr, anchor="lm")
    draw.text((285, 255), "TRAIN", fill="#38BDF8", font=f_col_hdr, anchor="lm")
    draw.text((685, 255), "VIP", fill="#FBBF24", font=f_col_hdr, anchor="lm")

    day_names = ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"]
    y_start = 300
    card_h = 196
    gap = 18

    for idx in range(7):
        row = week_rows[idx] if idx < len(week_rows) else []
        d_short = short_dd_mm(row[1]) if len(row) > 1 else ""
        t1 = row[2].strip() if len(row) > 2 else "—"
        v1 = row[3].strip() if len(row) > 3 else "—"
        t2 = row[4].strip() if len(row) > 4 else "—"
        v2 = row[5].strip() if len(row) > 5 else "—"

        is_r4 = idx < 3
        bar_col = "#6366F1" if is_r4 else "#F59E0B"
        pill_bg = "#1E1B4B" if is_r4 else "#3B2406"
        pill_out = "#818CF8" if is_r4 else "#F59E0B"
        pill_txt_col = "#E0E7FF" if is_r4 else "#FDE68A"
        pill_text = "14-15: R4/R5" if is_r4 else "14-15: VS"

        y = y_start + idx * (card_h + gap)
        draw.rounded_rectangle([32, y, W - 32, y + card_h], radius=16, fill="#10182B", outline="#24324D", width=2)

        draw.rounded_rectangle([50, y + 16, 58, y + 44], radius=4, fill=bar_col)
        draw.text((74, y + 30), f"{day_names[idx]} {d_short}", fill="#FFFFFF", font=f_day, anchor="lm")

        pill_w = 152 if is_r4 else 122
        draw.rounded_rectangle([W - 50 - pill_w, y + 13, W - 50, y + 47], radius=10, fill=pill_bg, outline=pill_out, width=2)
        draw.text((W - 50 - pill_w // 2, y + 30), pill_text, fill=pill_txt_col, font=f_pill, anchor="mm")

        draw.line([(48, y + 58), (W - 48, y + 58)], fill="#1E293B", width=2)

        draw.text((60, y + 92), "14:00-15:00", fill="#94A3B8", font=f_time, anchor="lm")
        draw.text((285, y + 92), t1 or "—", fill="#FFFFFF", font=f_name, anchor="lm")
        draw.text((685, y + 92), v1 or "—", fill="#FDE68A", font=f_name, anchor="lm")

        draw.line([(48, y + 125), (W - 48, y + 125)], fill="#172033", width=1)

        draw.text((60, y + 159), "19:00-20:00", fill="#94A3B8", font=f_time, anchor="lm")
        draw.text((285, y + 159), t2 or "—", fill="#BAE6FD", font=f_name, anchor="lm")
        draw.text((685, y + 159), v2 or "—", fill="#FCD34D", font=f_name, anchor="lm")

    y_foot = y_start + 7 * (card_h + gap) + 4
    draw.rounded_rectangle([32, y_foot, W - 32, H - 24], radius=14, fill="#10182B", outline="#24324D", width=2)
    cy = (y_foot + H - 24) // 2
    draw.text((W // 2, cy - 18), "Deadlines: 15:00 CET (Slot 1)  •  20:00 CET (Slot 2)", fill="#FBBF24", font=f_foot_b, anchor="mm")
    draw.text((W // 2, cy + 18), "No-show = Slot forfeited to R4  |  All 19:00-20:00 = Donation Draw", fill="#94A3B8", font=f_foot, anchor="mm")

    img.save(out_path, "PNG")
    print(f"Weekly Schedule image generated: {out_path}")


def main():
    doc_id, draw = get_latest_completed_draw()
    if not draw:
        print("No completed draw found in Firestore. Exiting cleanly.")
        return

    if draw.get("syncedToSheet") is True:
        print(f"Draw {doc_id} already synced to Google Sheets. Skipping duplicate write.")
        return

    print(f"Processing draw {doc_id} (vsType={draw.get('vsType')})")

    match_warnings = []
    sh = gc.open_by_key(SHEET_ID)
    official_allies = load_official_allies(sh)

    ws = sh.worksheet("CALENDARIO")
    rows = ws.get_all_values()

    # Trova la prima settimana (7 righe) con Fascia 2 (col E) vuota
    target_idx = None
    for i, r in enumerate(rows):
        val = r[0].strip() if r else ""
        if val.startswith("Lega ") and i + 6 < len(rows):
            e_empty = all(not (rows[i + d][4].strip() if len(rows[i + d]) > 4 else "") for d in range(7))
            if e_empty:
                target_idx = i
                break

    if target_idx is None:
        print("No empty week found in CALENDARIO for Slot 2.")
        return

    week_rows = [list(rows[target_idx + d]) for d in range(7)]
    for d in range(7):
        while len(week_rows[d]) < 7:
            week_rows[d].append("")

    # I primi 3 giorni (d=0,1,2 -> Lun-Mer) hanno la rotazione R4/R5 in C:D e restano intatti.
    # Compiliamo i 4 giorni mancanti (d=3,4,5,6 -> Gio-Dom) in C:D con i vincitori VS normalizzati su ALLEATI.
    vs_ranked = extract_vs_ranked_names(draw, official_allies, warnings_out=match_warnings)
    slot1_r4_used = set()
    for d in (0, 1, 2):
        for col_i in (2, 3):
            if week_rows[d][col_i].strip():
                resolved_r4 = resolve_to_official_ally(week_rows[d][col_i], official_allies)
                slot1_r4_used.add(canonical_key(resolved_r4))

    vs_days = [3, 4, 5, 6]
    vs_train = pick_with_reserves(vs_ranked, [], slot1_r4_used, official_allies, len(vs_days), warnings_out=match_warnings)
    slot1_r4_used |= {canonical_key(x) for x in vs_train if x}
    vs_vip = pick_with_reserves(vs_ranked, [], slot1_r4_used, official_allies, len(vs_days), warnings_out=match_warnings)

    for idx_vs, d in enumerate(vs_days):
        if vs_train[idx_vs]:
            week_rows[d][2] = vs_train[idx_vs]
        if vs_vip[idx_vs]:
            week_rows[d][3] = vs_vip[idx_vs]

    # Fascia 2 (col E/F): 7 giorni da estrazione evitando chi è già in Fascia 1 (col C/D) tramite canonical_key
    slot1_all = set()
    for d in range(7):
        for col_i in (2, 3):
            if week_rows[d][col_i].strip():
                resolved_s1 = resolve_to_official_ally(week_rows[d][col_i], official_allies)
                slot1_all.add(canonical_key(resolved_s1))

    t_final = pick_with_reserves(
        draw.get("trainDrivers", []),
        draw.get("trainReserves", []),
        slot1_all,
        official_allies,
        7,
        warnings_out=match_warnings,
    )
    v_final = pick_with_reserves(
        draw.get("vipWinners", []),
        draw.get("vipReserves", []),
        slot1_all | {canonical_key(x) for x in t_final if x},
        official_allies,
        7,
        warnings_out=match_warnings,
    )

    # Determina PUSH / ECO (rispetta eventuale valore già impostato in col G, altrimenti usa vsType rilevato)
    existing_mode = next((week_rows[d][6].strip().upper() for d in range(7) if week_rows[d][6].strip()), "")
    detected_mode = str(draw.get("vsType") or "").strip().upper()
    mode_label = existing_mode if existing_mode in ("PUSH", "ECO") else (detected_mode if detected_mode in ("PUSH", "ECO") else "PUSH")

    for d in range(7):
        week_rows[d][4] = t_final[d]
        week_rows[d][5] = v_final[d]
        week_rows[d][6] = mode_label

    # Scrivi sul foglio:
    # - C{r+3}:D{r+6} (solo i 4 giorni VS Gio-Dom, senza toccare i 3 giorni R4 Lun-Mer)
    # - E{r}:G{r+6} (tutti i 7 giorni della Fascia 2 + colonna G PUSH/ECO)
    target_row_1based = target_idx + 1
    vs_row_start = target_row_1based + 3
    batch_vs = [[week_rows[d][2], week_rows[d][3]] for d in vs_days]
    batch_slot2_and_mode = [[week_rows[d][4], week_rows[d][5], week_rows[d][6]] for d in range(7)]

    ws.update(range_name=f"C{vs_row_start}:D{target_row_1based + 6}", values=batch_vs)
    ws.update(range_name=f"E{target_row_1based}:G{target_row_1based + 6}", values=batch_slot2_and_mode)
    print(f"Updated CALENDARIO: VS in C{vs_row_start}:D{target_row_1based + 6}, Draw+Mode ({mode_label}) in E{target_row_1based}:G{target_row_1based + 6}.")

    # Normalizza anche le liste salvate su Firestore per l'immagine dei risultati ufficiali
    normalized_draw = dict(draw)
    for field in ("trainDrivers", "trainReserves", "vipWinners", "vipReserves"):
        normalized_draw[field] = [
            resolve_to_official_ally(n, official_allies) for n in (draw.get(field) or [])
        ]

    league_label = week_rows[0][0].strip()

    res_path = "HALO_Draw_Results.png"
    cal_path = "HALO_Weekly_Schedule.png"
    generate_results_image(normalized_draw, res_path)
    generate_calendar_image(week_rows, league_label, mode_label, cal_path)

    # Upload nella cartella padre di Donazioni ("00. Last War") tramite OAuth
    oauth_drive = get_oauth_drive_service()
    parent_folder_id = get_parent_folder_id(oauth_drive, DRIVE_FOLDER_ID)
    date_str = datetime.now().strftime("%Y-%m-%d")
    upload_to_drive(oauth_drive, res_path, f"HALO_Draw_Results_{date_str}.png", parent_folder_id)
    upload_to_drive(oauth_drive, cal_path, f"HALO_Weekly_Schedule_{date_str}.png", parent_folder_id)

#    # Sposta tutti gli screenshot in "Old" dentro "Donazioni" (creando "Old" se non esiste)
#    old_folder_id = get_or_create_subfolder(oauth_drive, DRIVE_FOLDER_ID, "Old")
#    q = f"'{DRIVE_FOLDER_ID}' in parents and mimeType contains 'image/' and trashed = false"
#    files = oauth_drive.files().list(q=q, fields="files(id, name)").execute().get("files", [])
#    for f in files:
#        if not f["name"].startswith("HALO_"):
#            move_file_to_folder(oauth_drive, f["id"], old_folder_id)
#            print(f"Moved screenshot '{f['name']}' to Old.")

    # Marca l'estrazione come sincronizzata (registrando eventuali warning sui nomi)
    db.collection("draws").document(doc_id).update({
        "syncedToSheet": True,
        "syncMatchWarnings": match_warnings,
        "syncedAt": firestore.SERVER_TIMESTAMP,
    })
    print(f"Marked draw {doc_id} as syncedToSheet=True.")


if __name__ == "__main__":
    main()

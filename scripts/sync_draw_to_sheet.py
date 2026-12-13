import json
import os
import re
from datetime import datetime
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
DRIVE_FOLDER_ID = os.environ["DRIVE_FOLDER_ID"].strip()
SHEET_ID = os.environ["SHEET_ID"].strip()

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/datastore",
]

# --- INIT CLIENTS ---
google_creds = service_account.Credentials.from_service_account_info(SA_INFO, scopes=SCOPES)
drive_service = build("drive", "v3", credentials=google_creds)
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
        scopes=["https://www.googleapis.com/auth/drive.file"],
    )
    return build("drive", "v3", credentials=oauth_creds)


def norm(name: str) -> str:
    return re.sub(r"\s+", " ", str(name).strip()).lower()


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


def upload_to_drive(file_path, file_name):
    oauth_drive = get_oauth_drive_service()
    media = MediaFileUpload(file_path, mimetype="image/png", resumable=True)
    file_metadata = {"name": file_name, "parents": [DRIVE_FOLDER_ID]}
    f = (
        oauth_drive.files()
        .create(body=file_metadata, media_body=media, fields="id, webViewLink")
        .execute()
    )
    print(f"Uploaded '{file_name}' to Drive via OAuth (ID: {f['id']})")
    return f.get("webViewLink", "")


def pick_with_reserves(primary, reserves, blocked_set, count=7):
    """Seleziona 'count' giocatori evitando chi è già presente in Fascia 1."""
    chosen = []
    used = set(blocked_set)
    for name in list(primary) + list(reserves):
        k = norm(name)
        if not k or k in used:
            continue
        chosen.append(name)
        used.add(k)
        if len(chosen) == count:
            break
    while len(chosen) < count:
        chosen.append("")
    return chosen


def parse_league_header(col_a_text: str) -> str:
    m = re.search(r"Lega\s*(\d+).*?(\d+/\d+)", col_a_text, re.IGNORECASE)
    if m:
        return f"LEAGUE {m.group(1)} (W{m.group(2)})"
    m2 = re.search(r"Lega\s*(\d+)", col_a_text, re.IGNORECASE)
    if m2:
        return f"LEAGUE {m2.group(1)}"
    return col_a_text.upper() if col_a_text else "WEEKLY LEAGUE"


def short_dd_mm(date_str: str) -> str:
    m = re.search(r"(\d{1,2})[/.-](\d{1,2})", date_str)
    if m:
        return f"{int(m.group(1)):02d}/{int(m.group(2)):02d}"
    return date_str.strip()


# --- IMAGE 1: OFFICIAL DRAW RESULTS (ENGLISH, MATCHING DARK STYLE) ---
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


# --- IMAGE 2: WEEKLY TRAIN & VIP SCHEDULE (1:1 MATCH WITH MOBILE_V2) ---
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
    year_str = datetime.now().strftime("%Y")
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
        draw.text((685, y + 92), v1 or "—", fill="#FDE68A",

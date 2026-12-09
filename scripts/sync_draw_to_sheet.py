import io
import json
import os
import re
from datetime import datetime
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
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


def get_latest_completed_draw():
    draws_ref = db.collection("draws")
    docs = (
        draws_ref.where("status", "==", "COMPLETED")
        .order_by("completedAt", direction=firestore.Query.DESCENDING)
        .limit(1)
        .stream()
    )
    for d in docs:
        return d.id, d.data()
    return None, None


def upload_to_drive(file_path, file_name):
    """Carica un'immagine su Google Drive nella cartella delle estrazioni."""
    media = MediaFileUpload(file_path, mimetype="image/png")
    file_metadata = {
        "name": file_name,
        "parents": [DRIVE_FOLDER_ID]
    }
    file = drive_service.files().create(
        body=file_metadata,
        media_body=media,
        fields="id, webViewLink"
    ).execute()
    print(f"File '{file_name}' caricato con successo su Drive. ID: {file['id']}")
    return file["webViewLink"]


# --- GENERAZIONE IMMAGINE 1: RISULTATI ESTRAZIONE (9:16 Phone) ---
def generate_results_image(draw_data, out_path):
    W, H = 1080, 1920
    img = Image.new("RGB", (W, H), "#0b1120")
    draw = ImageDraw.Draw(img)

    # Griglia di background tactica
    for x in range(0, W, 80):
        draw.line([(x, 0), (x, H)], fill="#0d172e", width=1)
    for y in range(0, H, 80):
        draw.line([(0, y), (W, y)], fill="#0d172e", width=1)

    # Font di sistema / fallbacks
    try:
        f_title = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 60)
        f_subtitle = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 26)
        f_section = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 24)
        f_item = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 22)
        f_small = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 16)
    except Exception:
        f_title = f_subtitle = f_section = f_item = f_small = ImageFont.load_default()

    # Header
    draw.rounded_rectangle([400, 35, 680, 65], radius=6, fill="#131c31", outline="#24324d", width=2)
    draw.text((540, 50), "★ HALO ALLIANCE ★", fill="#94a3b8", font=f_small, anchor="mm")
    draw.text((540, 110), "HALO", fill="#ffffff", font=f_title, anchor="mm")
    draw.text((540, 160), "WEEKLY TRAIN & VIP DRAW", fill="#3b82f6", font=f_subtitle, anchor="mm")
    draw.text((540, 195), "RISULTATI UFFICIALI ESTREZIONE", fill="#f8fafc", font=f_subtitle, anchor="mm")
    
    date_str = datetime.now().strftime("%d/%m/%Y")
    draw.rounded_rectangle([390, 225, 690, 255], radius=6, fill="#10b981", outline="#047857", width=1)
    draw.text((540, 240), f"STATUS: COMPLETED • {date_str}", fill="#ffffff", font=f_small, anchor="mm")

    sections = [
        ("TRAIN DRIVERS (7 WINNERS)", draw_data.get("trainDrivers", []), "#3b82f6", 280),
        ("TRAIN RESERVES (5 RESERVES)", draw_data.get("trainReserves", []), "#60a5fa", 685),
        ("VIP WINNERS (7 WINNERS)", draw_data.get("vipWinners", []), "#10b981", 1025),
        ("VIP RESERVES (5 RESERVES)", draw_data.get("vipReserves", []), "#34d399", 1430),
    ]

    for title, items, color, y_top in sections:
        box_h = 55 + max(len(items), 1) * 42 + 20
        # Card background
        draw.rounded_rectangle([60, y_top, W - 60, y_top + box_h], radius=14, fill="#131c31", outline="#24324d", width=2)
        # Accent bar
        draw.rounded_rectangle([60, y_top, 85, y_top + 45], radius=6, fill=color)
        draw.text((95, y_top + 22), title, fill="#ffffff", font=f_section, anchor="lm")
        
        y_curr = y_top + 60
        for i, name in enumerate(items):
            draw.text((95, y_curr), f"#{i+1}", fill=color, font=f_item, anchor="lm")
            draw.text((150, y_curr), name, fill="#ffffff", font=f_item, anchor="lm")
            draw.text((W - 100, y_curr), "✓", fill=color, font=f_item, anchor="rm")
            y_curr += 42
        if not items:
            draw.text((95, y_curr), "Nessun partecipante", fill="#94a3b8", font=f_item, anchor="lm")

    # Footer
    draw.text((540, H - 55), "HALO ALLIANCE — OFFICIAL RECORD", fill="#94a3b8", font=f_small, anchor="mm")
    draw.text((540, H - 35), f"GENERATO AUTOMATICAMENTE IL {date_str} • SYNC GOOGLE SHEETS", fill="#64748b", font=f_small, anchor="mm")

    img.save(out_path, "PNG")
    print(f"Immagine Risultati generata in {out_path}")


# --- GENERAZIONE IMMAGINE 2: CALENDARIO PER TELEFONO (9:16 Phone) ---
def generate_calendar_image(sheet_rows, draw_data, out_path):
    W, H = 1080, 1920
    img = Image.new("RGB", (W, H), "#0b1120")
    draw = ImageDraw.Draw(img)

    for x in range(0, W, 80):
        draw.line([(x, 0), (x, H)], fill="#0d172e", width=1)
    for y in range(0, H, 80):
        draw.line([(0, y), (W, y)], fill="#0d172e", width=1)

    try:
        f_title = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 55)
        f_sub = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 24)
        f_day = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 22)
        f_slot = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 19)
        f_small = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 15)
    except Exception:
        f_title = f_sub = f_day = f_slot = f_small = ImageFont.load_default()

    draw.text((540, 50), "★ HALO ALLIANCE ★", fill="#94a3b8", font=f_small, anchor="mm")
    draw.text((540, 105), "HALO", fill="#ffffff", font=f_title, anchor="mm")
    draw.text((540, 155), "CALENDARIO SETTIMANALE TRENI & VIP", fill="#3b82f6", font=f_sub, anchor="mm")
    draw.text((540, 190), "PIANIFICAZIONE ORARI E PILOTI • TELEFONO", fill="#f8fafc", font=f_sub, anchor="mm")

    # Estrae schedule reale dalla settimana corrente di CALENDARIO
    days_data = [
        ("LUNEDÌ", "LUN", "#3b82f6", "Rotazione R4/R5"),
        ("MARTEDÌ", "MAR", "#3b82f6", "Rotazione R4/R5"),
        ("MERCOLEDÌ", "MER", "#3b82f6", "Rotazione R4/R5"),
        ("GIOVEDÌ", "GIO • VS PUSH", "#f59e0b", "VS Treno 1 / VIP 1"),
        ("VENERDÌ", "VEN • VS PUSH", "#f59e0b", "VS Treno 1 / VIP 1"),
        ("SABATO", "SAB • VS ECO", "#10b981", "VS Treno 1 / VIP 1"),
        ("DOMENICA", "DOM • VS PUSH", "#f59e0b", "VS Treno 1 / VIP 1"),
    ]

    # Trova blocco settimana corrente
    t_drivers = draw_data.get("trainDrivers", [])
    v_winners = draw_data.get("vipWinners", [])

    y_start = 225
    box_h = 135
    gap = 18

    for idx, (day_name, tag, color, slot1_desc) in enumerate(days_data):
        y_curr = y_start + idx * (box_h + gap)
        draw.rounded_rectangle([60, y_curr, W - 60, y_curr + box_h], radius=12, fill="#131c31", outline="#24324d", width=2)
        
        # Day Tag
        draw.rounded_rectangle([75, y_curr + 12, 115, y_curr + 38], radius=4, fill=color)
        draw.text((95, y_curr + 25), tag[:3], fill="#ffffff", font=f_small, anchor="mm")
        draw.text((130, y_curr + 25), day_name, fill="#ffffff", font=f_day, anchor="lm")
        
        # Se ci sono info nel draw o fittizie
        t1 = t_drivers[idx] if idx < len(t_drivers) else "—"
        v1 = v_winners[idx] if idx < len(v_winners) else "—"
        t2 = t_drivers[(idx + 1) % len(t_drivers)] if idx < len(t_drivers) else "—"
        v2 = v_winners[(idx + 1) % len(v_winners)] if idx < len(v_winners) else "—"

        draw.text((85, y_curr + 62), "Slot 1 (14:00)", fill=color, font=f_slot, anchor="lm")
        draw.text((250, y_curr + 62), f"{slot1_desc}: {t1} (Treno) • {v1} (VIP)", fill="#f8fafc", font=f_slot, anchor="lm")

        draw.text((85, y_curr + 100), "Slot 2 (19:00)", fill="#34d399", font=f_slot, anchor="lm")
        draw.text((250, y_curr + 100), f"Donazioni: {t2} (Treno) • {v2} (VIP)", fill="#f8fafc", font=f_slot, anchor="lm")

    # Regole operative in fondo
    y_foot = y_start + 7 * (box_h + gap) + 5
    draw.rounded_rectangle([60, y_foot, W - 60, y_foot + 145], radius=12, fill="#0f172a", outline="#24324d", width=2)
    draw.text((540, y_foot + 25), "★ REGOLE OPERATIVE ★", fill="#f59e0b", font=f_sub, anchor="mm")
    draw.text((540, y_foot + 58), "Slot 1 (14:00): Rotazione R4/R5 (Lun-Mer) | VS Settimanale (Gio-Dom)", fill="#94a3b8", font=f_small, anchor="mm")
    draw.text((540, y_foot + 85), "Slot 2 (19:00): Estrazione Donazioni (Lun-Dom)", fill="#94a3b8", font=f_small, anchor="mm")
    draw.text((540, y_foot + 112), "Ritardo max 60 min (15:00 / 20:00) -> subentra riserva R4", fill="#fca5a5", font=f_small, anchor="mm")

    # Footer
    draw.text((540, H - 40), "HALO ALLIANCE • GENERATO AUTOMATICAMENTE", fill="#64748b", font=f_small, anchor="mm")

    img.save(out_path, "PNG")
    print(f"Immagine Calendario generata in {out_path}")


# --- MAIN PIPELINE ---
def main():
    doc_id, draw = get_latest_completed_draw()
    if not draw:
        print("Nessuna estrazione completata trovata in Firestore.")
        return

    sh = gc.open_by_key(SHEET_ID)
    ws = sh.worksheet("CALENDARIO")
    rows = ws.get_all_values()

    # 1. Trova riga della settimana target
    target_row = None
    for i, r in enumerate(rows):
        val = r[0].strip() if r else ""
        if val.startswith("Lega ") and not (rows[i+3][4].strip() if len(rows[i+3]) > 4 else ""):
            target_row = i + 1
            break

    if not target_row:
        # Fallback sulla prima settimana libera o ultima
        for i, r in enumerate(rows):
            if r and r[0].startswith("Lega "):
                target_row = i + 1

    t_drivers = draw.get("trainDrivers", [])
    v_winners = draw.get("vipWinners", [])

    # 2. Scrivi su Google Sheets
    print(f"Scrittura estrazione su CALENDARIO alla riga {target_row}...")
    batch_vals = []
    for d in range(7):
        t_name = t_drivers[d] if d < len(t_drivers) else ""
        v_name = v_winners[d] if d < len(v_winners) else ""
        batch_vals.append([t_name, v_name])

    ws.update(range_name=f"E{target_row}:F{target_row+6}", values=batch_vals)
    print("Google Sheet aggiornato con successo.")

    # 3. Generazione automatica Immagini
    res_path = "HALO_Risultati_Estrazione.png"
    cal_path = "HALO_Calendario_Telefono.png"
    
    generate_results_image(draw, res_path)
    generate_calendar_image(rows, draw, cal_path)

    # 4. Upload su Google Drive
    date_str = datetime.now().strftime("%Y-%m-%d")
    upload_to_drive(res_path, f"HALO_Estrazione_Risultati_{date_str}.png")
    upload_to_drive(cal_path, f"HALO_Calendario_Telefono_{date_str}.png")

    # 5. Pulizia della cartella Drive dagli screenshot temporanei
    q = f"'{DRIVE_FOLDER_ID}' in parents and mimeType contains 'image/' and trashed = false"
    files = drive_service.files().list(q=q, fields="files(id, name)").execute().get("files", [])
    for f in files:
        if "HALO_" not in f["name"]:  # non cancellare le grafiche appena create
            drive_service.files().update(fileId=f["id"], body={"trashed": True}).execute()
            print(f"Screenshot temporaneo rimosso: {f['name']}")


if __name__ == "__main__":
    main()

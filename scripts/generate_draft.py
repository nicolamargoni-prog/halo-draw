import io
import json
import os
import re
from google import genai
from google.genai import types
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
import gspread
import firebase_admin
from firebase_admin import credentials, firestore

# --- CONFIG ---
SA_INFO = json.loads(os.environ["GCP_SA_KEY"])
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
DRIVE_FOLDER_ID = os.environ["DRIVE_FOLDER_ID"].strip()
SHEET_ID = os.environ["SHEET_ID"].strip()

MIN_TRAIN_POOL = 14
TRAIN_THRESHOLD = 75000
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


def norm(name: str) -> str:
    return re.sub(r"\s+", " ", name.strip()).lower()


def extract_league_prefix(col_a_value: str) -> str:
    m = re.match(r"^(Lega\s+\d+)", col_a_value.strip(), re.IGNORECASE)
    return m.group(1).lower() if m else ""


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
            members[norm(name)] = {"name": name, "rank": rank}
    return members


def update_alleati_with_r2(ws, cols, r2_extracted):
    """Aggiorna la colonna R2 di ALLEATI con i nomi letti dagli screenshot R2/R1."""
    if not r2_extracted:
        return cols

    new_r2_map = {norm(n): n.strip() for n in r2_extracted if n.strip()}
    old_r2 = list(cols["R2"])

    # Rimuovi i nuovi R2 da R4/R3 se erano lì
    new_r4 = [n for n in cols["R4"] if norm(n) not in new_r2_map]
    new_r3 = [n for n in cols["R3"] if norm(n) not in new_r2_map]

    # Chi era R2 ma non compare più nello screen R2 passa in R3
    r4_r3_keys = {norm(n) for n in new_r4 + new_r3}
    for old_name in old_r2:
        if norm(old_name) not in new_r2_map and norm(old_name) not in r4_r3_keys:
            new_r3.append(old_name)
            r4_r3_keys.add(norm(old_name))

    # Preserva la grafia ufficiale se già presente in ALLEATI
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

    # Pulisci eventuali righe residue in fondo e riscrivi A:C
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
        raise RuntimeError("Nessuno screenshot trovato nella cartella Drive.")

    print(f"Trovati {len(files)} screenshot su Drive.")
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

    for f in files:
        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, drive_service.files().get_media(fileId=f["id"]))
        done = False
        while not done:
            _, done = downloader.next_chunk()
        img_bytes = buf.getvalue()

        resp = genai_client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=[
                types.Part.from_bytes(data=img_bytes, mime_type=f["mimeType"]),
                prompt,
            ],
            config=types.GenerateContentConfig(response_mime_type="application/json"),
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
                k = norm(n)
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
                k = norm(n)
                if k not in vs_entries or pts > vs_entries[k]["points"]:
                    vs_entries[k] = {"name": n, "points": pts, "rank": rk}

        elif kind == "RANK_R2":
            for item in entries:
                n = str(item.get("name", "")).strip()
                if n:
                    r2_names.append(n)

    vs_list = sorted(vs_entries.values(), key=lambda x: (-x["points"], x["rank"]))
    return list(donations.values()), vs_list, vs_type, r2_names

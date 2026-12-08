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
DRIVE_FOLDER_ID = os.environ["DRIVE_FOLDER_ID"]
SHEET_ID = os.environ["SHEET_ID"]

MIN_TRAIN_POOL = 14
TRAIN_THRESHOLD = 75000
VIP_MIN = 50000
LEAGUE_LIMIT = 4

SCOPES = [
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/spreadsheets.readonly",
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


# --- 2. READ GOOGLE SHEET (ALLEATI & RIEPILOGO) ---
def load_alliance_data():
    sh = gc.open_by_key(SHEET_ID)

    # ALLEATI: mappa nome -> {name, rank}
    alleati_ws = sh.worksheet("ALLEATI")
    alleati_rows = alleati_ws.get_all_values()
    members = {}
    for row in alleati_rows[1:]:
        if not row or not row[0].strip():
            continue
        name = row[0].strip()
        rank = row[1].strip().upper() if len(row) > 1 else ""
        members[norm(name)] = {"name": name, "rank": rank}

    # RIEPILOGO: controlla chi ha già raggiunto il limite di 4 turni nella lega corrente
    excluded_league = set()
    try:
        riep_ws = sh.worksheet("RIEPILOGO")
        riep_rows = riep_ws.get_all_values()
        headers = [h.upper() for h in riep_rows[0]]
        # Cerca la colonna della lega (es. "LEGA 1 (MAX 4)" o simile)
        lega_col = next((i for i, h in enumerate(headers) if "LEGA" in h), None)
        if lega_col is not None:
            for row in riep_rows[1:]:
                if not row or not row[0].strip():
                    continue
                try:
                    count = int(row[lega_col].strip())
                    if count >= LEAGUE_LIMIT:
                        excluded_league.add(norm(row[0]))
                except (ValueError, IndexError):
                    pass
    except Exception as e:
        print(f"Warning lettura RIEPILOGO: {e}")

    return members, excluded_league


# --- 3. DOWNLOAD SCREENSHOTS FROM DRIVE & EXTRACT WITH GEMINI ---
def extract_donations_from_drive():
    q = f"'{DRIVE_FOLDER_ID}' in parents and mimeType contains 'image/' and trashed = false"
    files = drive_service.files().list(q=q, fields="files(id, name, mimeType)").execute().get("files", [])
    if not files:
        raise RuntimeError("Nessuno screenshot trovato nella cartella Drive.")

    print(f"Trovati {len(files)} screenshot su Drive.")
    scores = {}

    prompt = (
        "Estrai tutti i giocatori e i relativi punti donazione settimanali da questo screenshot "
        "di Last War: Survival Game. Rispondi SOLO con un array JSON valido di oggetti "
        'nel formato [{"name": "NomeEsatto", "points": 75400}]. '
        "Mantieni esattamente i caratteri speciali, accenti, simboli e alfabeti (cirillico, cinese, ecc.). "
        "Converti i punti in intero (es. 75,400 -> 75400)."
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
        data = json.loads(resp.text)
        for item in data:
            n = str(item.get("name", "")).strip()
            pts = int(item.get("points", 0))
            if not n:
                continue
            k = norm(n)
            if k not in scores or pts > scores[k]["points"]:
                scores[k] = {"name": n, "points": pts}

    return list(scores.values())


# --- 4. APPLY RULES & BUILD POOLS ---
def build_pools(extracted, members, excluded_league):
    enriched = []
    for item in extracted:
        k = norm(item["name"])
        if k in excluded_league:
            print(f"Escluso per limite lega ({LEAGUE_LIMIT}): {item['name']}")
            continue
        info = members.get(k)
        official_name = info["name"] if info else item["name"]
        rank = info["rank"] if info else "R3"  # fallback se non trovato in ALLEATI
        enriched.append({"name": official_name, "rank": rank, "points": item["points"]})

    enriched.sort(key=lambda x: x["points"], reverse=True)

    # TRENO: solo R3/R4/R5, > 75.000, con riempimento fino a 14 in ordine decrescente
    eligible_train = [p for p in enriched if p["rank"] in ("R3", "R4", "R5")]
    train_pool = [p for p in eligible_train if p["points"] > TRAIN_THRESHOLD]

    if len(train_pool) < MIN_TRAIN_POOL:
        below = [p for p in eligible_train if p["points"] <= TRAIN_THRESHOLD]
        needed = MIN_TRAIN_POOL - len(train_pool)
        train_pool.extend(below[:needed])

    train_names = [p["name"] for p in train_pool]
    train_set = {norm(n) for n in train_names}

    # VIP: 50.000 - 74.999 (escludendo chi è già nel pool TRENO)
    vip_names = [
        p["name"]
        for p in enriched
        if VIP_MIN <= p["points"] < TRAIN_THRESHOLD and norm(p["name"]) not in train_set
    ]

    return train_names, vip_names


# --- 5. WRITE DRAFT TO FIRESTORE ---
def push_draft_to_firestore(train_names, vip_names):
    draws_ref = db.collection("draws")
    existing = list(draws_ref.where("status", "==", "DRAFT").limit(1).stream())

    payload = {
        "status": "DRAFT",
        "trainCandidates": train_names,
        "vipCandidates": vip_names,
        "trainCount": 7,
        "trainReserveCount": 5,
        "vipCount": 7,
        "vipReserveCount": 5,
        "replayHours": 6,
        "stepSeconds": 2,
        "updatedAt": firestore.SERVER_TIMESTAMP,
    }

    if existing:
        existing[0].reference.update(payload)
        print(f"Bozza DRAFT aggiornata ({existing[0].id}).")
    else:
        payload["createdAt"] = firestore.SERVER_TIMESTAMP
        _, ref = draws_ref.add(payload)
        print(f"Nuova bozza DRAFT creata ({ref.id}).")


if __name__ == "__main__":
    members, excluded_league = load_alliance_data()
    extracted = extract_donations_from_drive()
    print(f"DEBUG - Membri da Sheet ({len(members)}):", list(members.keys())[:10])
    print(f"DEBUG - Esclusi lega ({len(excluded_league)}):", excluded_league)
    print(f"DEBUG - Estratti da Gemini ({len(extracted)}):", extracted[:10])
    train_names, vip_names = build_pools(extracted, members, excluded_league)
    print(f"Train candidates ({len(train_names)}): {train_names}")
    print(f"VIP candidates ({len(vip_names)}): {vip_names}")
    push_draft_to_firestore(train_names, vip_names)

import os
import json
import gspread
from google.oauth2.service_account import Credentials
from google.cloud import firestore
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

SHEET_ID = os.environ["SHEET_ID"].strip()
DRIVE_FOLDER_ID = os.environ["DRIVE_FOLDER_ID"].strip()
GCP_SA_KEY = json.loads(os.environ["GCP_SA_KEY"])
FORCE_SYNC = os.environ.get("FORCE_SYNC", "false").lower() == "true"

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/datastore",
]

creds = Credentials.from_service_account_info(GCP_SA_KEY, scopes=SCOPES)
gc = gspread.authorize(creds)
db = firestore.Client(credentials=creds, project=GCP_SA_KEY["project_id"])
drive_service = build("drive", "v3", credentials=creds)


def get_latest_completed_draw():
    docs = db.collection("draws").where("status", "==", "COMPLETED").stream()
    completed = []
    for d in docs:
        data = d.to_dict()
        completed_at = data.get("completedAt")
        if completed_at:
            completed.append((completed_at, d.id, data))

    if not completed:
        raise RuntimeError("Nessuna estrazione COMPLETED trovata su Firestore.")

    completed.sort(key=lambda x: x[0], reverse=True)
    return completed[0][1], completed[0][2]


def find_next_empty_week(rows):
    """Trova la prima settimana (blocco di 7 righe) con colonne E e F vuote."""
    for i in range(1, len(rows)):
        col_a = rows[i][0].strip() if len(rows[i]) > 0 else ""
        if col_a.startswith("Lega "):
            week_slice = rows[i : i + 7]
            if len(week_slice) < 7:
                continue
            is_empty = True
            for r in week_slice:
                col_e = r[4].strip() if len(r) > 4 else ""
                col_f = r[5].strip() if len(r) > 5 else ""
                if col_e or col_f:
                    is_empty = False
                    break
            if is_empty:
                return i + 1, col_a, week_slice
    return None, None, None


def pick_seven(primary, reserves, used_lower, label):
    chosen = []
    skipped = []
    for name in primary + reserves:
        clean = name.strip()
        if not clean:
            continue
        key = clean.lower()
        if key in used_lower:
            skipped.append(clean)
            continue
        chosen.append(clean)
        used_lower.add(key)
        if len(chosen) == 7:
            break

    while len(chosen) < 7:
        chosen.append("")

    if skipped:
        print(f"[{label}] Saltati per conflitto settimanale (sostituiti con riserve): {skipped}")
    return chosen


def cleanup_drive_screenshots():
    """Sposta nel cestino gli screenshot nella cartella Donazioni (o li rimuove dalla cartella se non di proprietà del Service Account)."""
    q = f"'{DRIVE_FOLDER_ID}' in parents and mimeType contains 'image/' and trashed = false"
    files = drive_service.files().list(q=q, fields="files(id, name)").execute().get("files", [])

    if not files:
        print("Nessuno screenshot da pulire su Drive.")
        return

    for f in files:
        fid, fname = f["id"], f["name"]
        try:
            drive_service.files().update(fileId=fid, body={"trashed": True}).execute()
            print(f"Spostato nel cestino: {fname}")
        except HttpError as e:
            # Su Google Drive personale solo il proprietario può cestinare un file:
            # in quel caso lo rimuoviamo dalla cartella Donazioni così non viene riletto.
            if e.resp.status == 403:
                drive_service.files().update(
                    fileId=fid, removeParents=DRIVE_FOLDER_ID
                ).execute()
                print(f"Rimosso dalla cartella Donazioni (non cestinabile da Editor): {fname}")
            else:
                raise


def main():
    doc_id, draw = get_latest_completed_draw()
    print(f"Ultima estrazione COMPLETED trovata: {doc_id}")

    if draw.get("syncedToSheet") and not FORCE_SYNC:
        print("Questa estrazione è già stata sincronizzata sul Foglio Google. Nessuna modifica.")
        return

    sh = gc.open_by_key(SHEET_ID)
    ws = sh.worksheet("CALENDARIO")
    rows = ws.get_all_values()

    start_row, week_label, week_slice = find_next_empty_week(rows)
    if not start_row:
        raise RuntimeError("Nessuna settimana libera trovata in CALENDARIO.")

    print(f"Settimana target trovata: {week_label} (righe {start_row}-{start_row + 6})")

    used_lower = set()
    for r in week_slice:
        for idx in (2, 3):
            if len(r) > idx and r[idx].strip():
                used_lower.add(r[idx].strip().lower())

    train_list = pick_seven(
        draw.get("trainDrivers", []),
        draw.get("trainReserves", []),
        used_lower,
        "TRENO 2",
    )
    vip_list = pick_seven(
        draw.get("vipWinners", []),
        draw.get("vipReserves", []),
        used_lower,
        "VIP 2",
    )

    values = [[t, v] for t, v in zip(train_list, vip_list)]
    cell_range = f"E{start_row}:F{start_row + 6}"
    ws.update(range_name=cell_range, values=values)

    db.collection("draws").document(doc_id).update({"syncedToSheet": True})

    print(f"Aggiornato {cell_range} con successo!")
    for idx, (t, v) in enumerate(values, 1):
        print(f"  Giorno {idx}: TRENO 2 = {t} | VIP 2 = {v}")

    # Pulizia finale degli screenshot su Drive
    cleanup_drive_screenshots()


if __name__ == "__main__":
    main()

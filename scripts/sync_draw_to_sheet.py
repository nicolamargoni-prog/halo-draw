import os
import json
import gspread
from google.oauth2.service_account import Credentials
from google.cloud import firestore

SHEET_ID = os.environ["SHEET_ID"].strip()
GCP_SA_KEY = json.loads(os.environ["GCP_SA_KEY"])
FORCE_SYNC = os.environ.get("FORCE_SYNC", "false").lower() == "true"

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

creds = Credentials.from_service_account_info(GCP_SA_KEY, scopes=SCOPES)
gc = gspread.authorize(creds)
db = firestore.Client(credentials=creds, project=GCP_SA_KEY["project_id"])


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
                # Restituisce numero riga 1-based su Google Sheets e etichetta settimana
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

    # Raccoglie i nomi già presenti in Fascia 1 (colonne C e D) per evitare doppioni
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

    # Prepara blocco 7x2 per colonne E e F
    values = [[t, v] for t, v in zip(train_list, vip_list)]
    cell_range = f"E{start_row}:F{start_row + 6}"
    ws.update(range_name=cell_range, values=values)

    # Segna il documento come sincronizzato su Firestore
    db.collection("draws").document(doc_id).update({"syncedToSheet": True})

    print(f"Aggiornato {cell_range} con successo!")
    for idx, (t, v) in enumerate(values, 1):
        print(f"  Giorno {idx}: TRENO 2 = {t} | VIP 2 = {v}")


if __name__ == "__main__":
    main()

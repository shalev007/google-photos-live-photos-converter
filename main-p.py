import os
import io
import json
import csv
import sys
import time
import webbrowser
import requests
from PIL import Image
from pillow_heif import register_heif_opener

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

register_heif_opener()

# ---------------- Configuration ----------------
SCOPES = [
    # Picker: list picked items from user's library
    "https://www.googleapis.com/auth/photospicker.mediaitems.readonly",
    # Library: upload the converted JPGs + manage app-created albums/items
    "https://www.googleapis.com/auth/photoslibrary.appendonly",
    "https://www.googleapis.com/auth/photoslibrary.readonly.appcreateddata",
]

STATE_FILE = "picker_state.json"

CONVERTED_ALBUM_NAME = "Converted JPGs (by script)"
EXPORT_DIR = "export_jpg"
TO_DELETE_TXT = "to_delete.csv"
FAILED_ITEMS_FILE = "failed_items.json"

PAGE_SIZE = 50
MAX_PAGES = 50  # safety cap


# ---------------- Error Handling ----------------
def simplified_exception_handler(exctype, value, tb):
    while tb.tb_next:
        tb = tb.tb_next
    print(f"\n[!] ERROR in {os.path.basename(tb.tb_frame.f_code.co_filename)} at line {tb.tb_lineno}")
    print(f"    Message: {value}")

sys.excepthook = simplified_exception_handler


# ---------------- Auth / Service ----------------
def get_creds():
    creds = None
    if os.path.exists("token.json"):
        creds = Credentials.from_authorized_user_file("token.json", SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            # If scopes changed, delete token.json and re-auth
            if os.path.exists("token.json"):
                os.remove("token.json")
            flow = InstalledAppFlow.from_client_secrets_file("client_secret.json", SCOPES)
            creds = flow.run_local_server(port=0)

        with open("token.json", "w") as token:
            token.write(creds.to_json())

    return creds


def get_library_service(creds):
    return build("photoslibrary", "v1", static_discovery=False, credentials=creds)


# ---------------- State ----------------
def load_state():
    if not os.path.exists(STATE_FILE):
        return {}
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def load_failed_items():
    if not os.path.exists(FAILED_ITEMS_FILE):
        return []
    with open(FAILED_ITEMS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def append_failed_items(new_failures: list):
    existing = load_failed_items()
    existing.extend(new_failures)
    with open(FAILED_ITEMS_FILE, "w", encoding="utf-8") as f:
        json.dump(existing, f, ensure_ascii=False, indent=2)


# ---------------- Albums (app-created) ----------------
def get_or_create_album(service, title: str) -> str:
    next_page_token = None
    while True:
        res = service.albums().list(pageSize=50, pageToken=next_page_token).execute()
        for album in res.get("albums", []):
            if album.get("title") == title:
                return album["id"]
        next_page_token = res.get("nextPageToken")
        if not next_page_token:
            break

    created = service.albums().create(body={"album": {"title": title}}).execute()
    return created["id"]


# ---------------- Upload converted JPG ----------------
def upload_bytes_to_photos(creds, filename: str, data: bytes) -> str:
    """
    Upload raw bytes to /v1/uploads -> returns uploadToken (string).
    """
    upload_url = "https://photoslibrary.googleapis.com/v1/uploads"
    headers = {
        "Authorization": f"Bearer {creds.token}",
        "Content-type": "application/octet-stream",
        "X-Goog-Upload-Protocol": "raw",
        "X-Goog-Upload-File-Name": filename,
    }
    r = requests.post(upload_url, headers=headers, data=data, timeout=120)
    if not r.ok:
        raise RuntimeError(f"Upload failed: HTTP {r.status_code} - {r.text}")
    return r.text.strip()


def batch_create_media_item(service, upload_token: str, description: str = "") -> str:
    body = {
        "newMediaItems": [
            {
                "description": description,
                "simpleMediaItem": {"uploadToken": upload_token},
            }
        ]
    }
    res = service.mediaItems().batchCreate(body=body).execute()
    results = res.get("newMediaItemResults", [])
    if not results:
        raise RuntimeError(f"batchCreate failed: {res}")
    status = results[0].get("status", {})
    if status.get("code", 0) != 0:
        raise RuntimeError(f"batchCreate status error: {status}")
    return results[0]["mediaItem"]["id"]


def add_to_album(service, album_id: str, media_item_ids):
    # Only works for app-created media items + app-created album
    service.albums().batchAddMediaItems(albumId=album_id, body={"mediaItemIds": media_item_ids}).execute()


# ---------------- Picker API ----------------
def create_picker_session(creds) -> dict:
    """
    POST https://photospicker.googleapis.com/v1/sessions
    Returns PickingSession with pickerUri + name.
    """
    url = "https://photospicker.googleapis.com/v1/sessions"
    headers = {"Authorization": f"Bearer {creds.token}"}
    r = requests.post(url, headers=headers, json={}, timeout=30)
    if not r.ok:
        raise RuntimeError(f"sessions.create failed: HTTP {r.status_code} - {r.text}")
    return r.json()


def list_picked_items(creds, session_name: str):
    """
    GET https://photospicker.googleapis.com/v1/mediaItems?session=<session_name>
    Supports pagination (pageToken).
    """
    url = "https://photospicker.googleapis.com/v1/mediaItems"
    headers = {"Authorization": f"Bearer {creds.token}"}
    page_token = None
    pages = 0

    while True:
        pages += 1
        if pages > MAX_PAGES:
            break

        params = {"sessionId": session_name, "pageSize": PAGE_SIZE}
        if page_token:
            params["pageToken"] = page_token

        r = requests.get(url, headers=headers, params=params, timeout=30)

        # When user hasn't pressed "Done" yet, API may respond with precondition errors.
        if r.status_code in (400, 412):
            # We'll let caller decide if to retry
            raise RuntimeError(f"Picker not ready yet (HTTP {r.status_code}): {r.text}")

        if not r.ok:
            raise RuntimeError(f"mediaItems.list failed: HTTP {r.status_code} - {r.text}")

        data = r.json()
        for item in data.get("mediaItems", []):
            yield item

        page_token = data.get("nextPageToken")
        if not page_token:
            break


def download_from_baseurl(creds, base_url: str, mime_type: str, max_retries: int = 4) -> bytes:
    # refresh token if needed
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())

    # For images use "=d", for videos use "=dv"
    suffix = "=dv" if mime_type.startswith("video/") else "=d"
    url = base_url + suffix
    headers = {"Authorization": f"Bearer {creds.token}"}

    last_error = None
    for attempt in range(max_retries):
        r = requests.get(url, headers=headers, timeout=120)
        if r.status_code == 403:
            raise RuntimeError(f"403 downloading content. Body (first 200): {r.text[:200]}")
        if r.ok:
            return r.content
        # Retry on server errors (5xx) or rate limit (429)
        if r.status_code in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
            wait = (2 ** attempt) + 1  # 2, 3, 5, 9 seconds
            print(f"    HTTP {r.status_code}, retrying in {wait}s (attempt {attempt + 1}/{max_retries})...")
            time.sleep(wait)
            last_error = None
            continue
        last_error = r
        break

    raise RuntimeError(f"Download failed: HTTP {last_error.status_code} for url: {url}")


# ---------------- Steps ----------------
def step_pick():
    creds = get_creds()
    session = create_picker_session(creds)

    state = load_state()
    state["session_name"] = session["id"]
    state["picker_uri"] = session["pickerUri"]
    save_state(state)

    print("\nPicker session created.")
    print("Open this URL, select items, then press 'Done':")
    print(session["pickerUri"])

    # # open browser for convenience
    # try:
    #     webbrowser.open(session["pickerUri"])
    # except Exception:
    #     pass

    print("\nAfter you press Done, run [C] to convert/export.")


def step_convert():
    creds = get_creds()

    state = load_state()
    session_name = state.get("session_name")
    picker_uri = state.get("picker_uri")

    if not session_name or not picker_uri:
        print("No picker session found. Run [P] first.")
        return

    os.makedirs(EXPORT_DIR, exist_ok=True)

    # Try listing picked items (retry a bit if user hasn't pressed Done yet)
    picked = []
    for attempt in range(1, 11):
        try:
            picked = list(list_picked_items(creds, session_name))
            break
        except Exception as e:
            msg = str(e)
            if "Picker not ready yet" in msg and attempt < 10:
                print(f"Picker not ready yet (attempt {attempt}/10). Did you press Done? Retrying in 3s...")
                time.sleep(3)
                continue
            raise

    if not picked:
        print("No items returned from picker. Make sure you selected items and pressed Done.")
        return

    converted_files = []
    picked_info = []
    failed_items = []
    run_ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())

    for i, item in enumerate(picked, start=1):
        # PickedMediaItem structure: has mediaFile with baseUrl + filename + mimeType, etc.
        media_file = item.get("mediaFile", {})
        base_url = media_file.get("baseUrl")
        filename = media_file.get("filename", f"picked_{i}")
        mime_type = media_file.get("mimeType", "")
        item_id = item.get("id", "")

        if not base_url:
            print(f"Skipping item (no baseUrl): {item_id}")
            failed_items.append({
                "filename": filename,
                "item_id": item_id,
                "session_name": session_name,
                "reason": "no_base_url",
                "run": run_ts,
            })
            continue

        print(f"[{i}/{len(picked)}] Downloading: {filename} ({mime_type})")
        try:
            raw = download_from_baseurl(creds, base_url, mime_type)
        except Exception as e:
            print(f"    Skipping (download failed): {e}")
            failed_items.append({
                "filename": filename,
                "item_id": item_id,
                "session_name": session_name,
                "reason": "download_failed",
                "message": str(e)[:500],
                "run": run_ts,
            })
            continue

        # Convert to JPG
        try:
            img = Image.open(io.BytesIO(raw))
            exif_data = img.info.get("exif", b"")
            img = img.convert("RGB")

            out_name = os.path.splitext(filename)[0] + ".jpg"
            out_path = os.path.join(EXPORT_DIR, out_name)

            if exif_data:
                img.save(out_path, "JPEG", exif=exif_data, quality=95)
            else:
                img.save(out_path, "JPEG", quality=95)

            print(f"    Saved JPG: {out_path}")
            converted_files.append(out_name)
            picked_info.append([filename, item_id, session_name])

        except Exception as e:
            print(f"    Error converting {filename}: {e}")
            failed_items.append({
                "filename": filename,
                "item_id": item_id,
                "session_name": session_name,
                "reason": "conversion_failed",
                "message": str(e)[:500],
                "run": run_ts,
            })

    # Save to state
    state["converted_files"] = converted_files
    state["picked_items"] = picked_info
    save_state(state)

    if failed_items:
        append_failed_items(failed_items)
        print(f"\nRecorded {len(failed_items)} failed item(s) in '{FAILED_ITEMS_FILE}' (for retry later).")

    print(f"\nConverted {len(converted_files)} items to JPG in '{EXPORT_DIR}'.")
    print("Run [U] to upload them to Google Photos.")


def step_upload():
    state = load_state()
    picked_items = state.get("picked_items", [])
    converted_files = state.get("converted_files", [])

    if not converted_files:
        print("No converted files found. Run [C] to convert first.")
        return

    creds = get_creds()
    service = get_library_service(creds)

    converted_album_id = get_or_create_album(service, CONVERTED_ALBUM_NAME)

    uploaded_ids = []
    to_delete_lines = []

    for i, (info, out_name) in enumerate(zip(picked_items, converted_files)):
        filename, item_id, sess = info
        out_path = os.path.join(EXPORT_DIR, out_name)

        if not os.path.exists(out_path):
            print(f"    Skipping {out_name}: file not found")
            continue

        print(f"[{i+1}/{len(converted_files)}] Uploading: {out_name}")

        with open(out_path, "rb") as f:
            jpg_bytes = f.read()

        upload_token = upload_bytes_to_photos(creds, out_name, jpg_bytes)
        new_media_id = batch_create_media_item(
            service,
            upload_token,
            description=f"Converted from picked item (original filename: {filename})",
        )
        uploaded_ids.append(new_media_id)

        if len(uploaded_ids) >= 50:
            add_to_album(service, converted_album_id, uploaded_ids)
            print(f"    Added {len(uploaded_ids)} converted items to album '{CONVERTED_ALBUM_NAME}'")
            uploaded_ids = []

        to_delete_lines.append([filename, item_id, sess])

    # flush remaining uploaded IDs
    if uploaded_ids:
        add_to_album(service, converted_album_id, uploaded_ids)
        print(f"Added {len(uploaded_ids)} converted items to album '{CONVERTED_ALBUM_NAME}'")

    # write "mark for delete" list
    if to_delete_lines:
        with open(TO_DELETE_TXT, "a", newline='', encoding="utf-8") as f:
            writer = csv.writer(f)
            # Write header if file is empty
            if f.tell() == 0:
                writer.writerow(["filename", "pickedItemId", "session"])
            for row in to_delete_lines:
                writer.writerow(row)

        print(f"\nMarked for delete (manual): appended {len(to_delete_lines)} lines into {TO_DELETE_TXT}")
        print("Open Google Photos and delete the originals manually (you can use filenames as reference).")

    print(f"\nDone. Uploaded converted JPGs to album '{CONVERTED_ALBUM_NAME}'.")

    # Clear state
    if "converted_files" in state:
        del state["converted_files"]
    if "picked_items" in state:
        del state["picked_items"]
    save_state(state)


def step_show_failed():
    failed = load_failed_items()
    if not failed:
        print(f"\nNo failed items recorded in '{FAILED_ITEMS_FILE}'.")
        return
    print(f"\nFailed items ({len(failed)} total) in '{FAILED_ITEMS_FILE}':")
    by_reason = {}
    for entry in failed:
        r = entry.get("reason", "?")
        by_reason.setdefault(r, []).append(entry.get("filename", "?"))
    for reason, filenames in by_reason.items():
        print(f"  [{reason}] {len(filenames)}: {', '.join(filenames[:5])}{' ...' if len(filenames) > 5 else ''}")
    print("\nTo retry: run [P] and select these photos again, then [C].")


def main_menu():
    while True:
        print("\n[P] PICK | [C] CONVERT | [U] UPLOAD | [F] FAILED | [Q] QUIT")
        choice = input("Action: ").strip().upper()
        if choice == "P":
            step_pick()
        elif choice == "C":
            step_convert()
        elif choice == "U":
            step_upload()
        elif choice == "F":
            step_show_failed()
        elif choice == "Q":
            break


if __name__ == "__main__":
    main_menu()
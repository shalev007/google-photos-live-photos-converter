import os
import io
import sys
import requests
from PIL import Image
import piexif
from pillow_heif import register_heif_opener # Required for HEIC support
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

# Register HEIC opener with Pillow
register_heif_opener()

# --- Configuration ---
# Comprehensive scopes to ensure full access to library, albums, and sharing
SCOPES = [
    'https://www.googleapis.com/auth/photoslibrary',
    'https://www.googleapis.com/auth/photoslibrary.sharing',
    'https://www.googleapis.com/auth/photoslibrary.appendonly',
    'https://www.googleapis.com/auth/photoslibrary.readonly.appcreateddata',
    'https://www.googleapis.com/auth/photoslibrary.edit.appcreateddata'
]
LIVE_ALBUM_NAME = "All Live Photos"
SOURCE_ALBUM_NAME = LIVE_ALBUM_NAME
DELETE_ALBUM_NAME = "To Delete - Original Live Photos"
BATCH_SIZE = 50  # Increased batch size to find more photos

# --- Error Handling ---
def simplified_exception_handler(exctype, value, tb):
    while tb.tb_next: tb = tb.tb_next
    print(f"\n[!] ERROR in {os.path.basename(tb.tb_frame.f_code.co_filename)} at line {tb.tb_lineno}")
    print(f"    Message: {value}")

sys.excepthook = simplified_exception_handler

def get_service():
    creds = None
    if os.path.exists('token.json'):
        creds = Credentials.from_authorized_user_file('token.json', SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if os.path.exists('token.json'): os.remove('token.json')
            flow = InstalledAppFlow.from_client_secrets_file('client_secret.json', SCOPES)
            creds = flow.run_local_server(port=0)
        with open('token.json', 'w') as token:
            token.write(creds.to_json())
    return build('photoslibrary', 'v1', static_discovery=False, credentials=creds), creds

def get_or_create_album(service, title):
    next_page_token = None
    while True:
        results = service.albums().list(pageToken=next_page_token).execute()
        albums = results.get('albums', [])
        for album in albums:
            if album['title'] == title: return album['id']
        next_page_token = results.get('nextPageToken')
        if not next_page_token: break
    return service.albums().create(body={'album': {'title': title}}).execute()['id']

def upload_image_as_static(service, file_path, creds):
    """Uploads the binary file to Google Photos and creates a media item."""
    upload_url = 'https://photoslibrary.googleapis.com/v1/uploads'
    headers = {
        'Authorization': f'Bearer {creds.token}',
        'Content-type': 'application/octet-stream',
        'X-Goog-Upload-Protocol': 'raw',
        'X-Goog-Upload-File-Name': os.path.basename(file_path),
    }
    
    with open(file_path, 'rb') as f:
        img_data = f.read()
    response = requests.post(upload_url, headers=headers, data=img_data)
    upload_token = response.text
    new_item = {'newMediaItems': [{'simpleMediaItem': {'uploadToken': upload_token}}]}
    return service.mediaItems().batchCreate(body=new_item).execute()

def step_1_tag_live_photos():
    """Identifies Live Photos (HEIC or JPG with video metadata)."""
    service, _ = get_service()
    target_id = get_or_create_album(service, LIVE_ALBUM_NAME)
    
    print(f"Scanning for Live Photos (Batch: {BATCH_SIZE})...")
    results = service.mediaItems().list(pageSize=BATCH_SIZE).execute()
    items = results.get('mediaItems', [])
    
    live_ids = []
    for item in items:
        # Checking if it has both photo and video metadata (Live Photo indicator)
        metadata = item.get('mediaMetadata', {})
        if 'photo' in metadata and 'video' in metadata:
            live_ids.append(item['id'])
            print(f"Detected Live Photo: {item['filename']}")

    if live_ids:
        service.albums().batchAddMediaItems(albumId=target_id, body={'mediaItemIds': live_ids}).execute()
        print(f"Success: Tagged {len(live_ids)} items.")
    else:
        print("No Live Photos found. Try a larger BATCH_SIZE.")

def step_2_process_and_convert():
    """Converts HEIC/JPG Live Photos to static JPEGs."""
    service, creds = get_service()
    source_id = get_or_create_album(service, SOURCE_ALBUM_NAME)
    delete_id = get_or_create_album(service, DELETE_ALBUM_NAME)
    
    results = service.mediaItems().search(body={'albumId': source_id, 'pageSize': BATCH_SIZE}).execute()
    items = results.get('mediaItems', [])
    
    if not items:
        print("Album is empty.")
        return

    for item in items:
        try:
            print(f"Processing: {item['filename']}")
            resp = requests.get(item['baseUrl'] + "=d")
            
            # Open image (supports HEIC thanks to pillow_heif)
            img = Image.open(io.BytesIO(resp.content))
            
            # Extract EXIF
            exif_data = img.info.get('exif', b"")
            
            # Force conversion to JPEG and save
            temp_fn = f"static_{os.path.splitext(item['filename'])[0]}.jpg"
            img = img.convert("RGB") # Ensure no transparency/alpha issues
            img.save(temp_fn, "JPEG", exif=exif_data) if exif_data else img.save(temp_fn, "JPEG")
            
            upload_image_as_static(service, temp_fn, creds)
            service.albums().batchAddMediaItems(albumId=delete_id, body={'mediaItemIds': [item['id']]}).execute()
            
            os.remove(temp_fn)
            print(f"Done: {item['filename']} is now a static JPEG.")
            
        except Exception as e:
            print(f"Error on {item['filename']}: {e}")

def main_menu():
    while True:
        print("\n[T] TAG | [C] CONVERT | [Q] QUIT")
        choice = input("Action: ").strip().upper()
        if choice == 'T': step_1_tag_live_photos()
        elif choice == 'C': step_2_process_and_convert()
        elif choice == 'Q': break

if __name__ == "__main__":
    main_menu()
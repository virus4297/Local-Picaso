
## 🚀 Project Overview (Local Picaso / LocalVision)

This repo is a small **image ingestion + face detection** system with:

- **Backend (FastAPI)** that watches a folder, processes new photos, generates thumbnails, detects faces, and serves an API.
- **Frontend (static HTML)** that polls the backend to display thumbnails + detected faces.
- **Data storage** on disk + SQLite DB (no external cloud required).

---

## 📁 Key Folders & Files

### backend – API + Processing Engine
- Dockerfile → builds a container with Python deps + system libs needed for OpenCV / MediaPipe.
- requirements.txt → FastAPI + MediaPipe + SQLModel + OpenCV + Pillow + Watchdog.

#### main.py
- Defines `FastAPI` app, DB models (Photo, Face, Person), and endpoints:
  - `/` → status
  - `/photos` → all photo records
  - `/gallery` → processed photos with thumbnail URLs
  - `/people` → one card per person, plus unassigned faces
  - `GET /people/{id}` → a person's faces and the photos they appear in
  - `PUT /people/{id}` → rename; `POST /people/{id}/merge` → merge into another person
  - `PUT /faces/{id}/person` → move one face to another person, a new person, or unassigned
  - `/faces` → raw face DB records

- Starts a background **scanner thread** on startup watching ` /app/data/photos`.

#### scanner.py
- Watches the photo folder using `watchdog` (polling observer).
- On new images:
  - Adds DB record with `status="pending"`
- On delete: removes DB record + thumbnails + face crops.
- Periodic scan loop ensures:
  - missing thumbnails are reprocessed
  - deleted files are cleaned up
  - errored items get retried up to 3 times, then left as `error`
  - items left `processing` by a crash are re-queued on startup

#### processor.py
- Runs periodically (from scanner loop).
- Processes `Photo` records with `status == "pending"`:
  - Creates a thumbnail (`/app/data/thumbnails/thumb_{id}_{filename}.jpg`)
  - Calls `extract_faces(...)`
  - Marks `status = "processed"` (or `error` on failure)

#### face_engine.py
- Uses **MediaPipe** face detection + **OpenCV** + **DeepFace (FaceNet)** to:
  - detect faces in the original image
  - crop the face region with padding and save to `/app/data/faces/face_{face_id}.jpg`
  - compute a 128-d FaceNet embedding for each crop
  - assign the face to the person whose average embedding is closest (cosine distance < 0.45), or create a new "Unknown" person
  - faces whose embedding fails stay unassigned
- Re-processing a photo replaces its faces instead of duplicating them.
- The detector is loaded once; photos are rotated per their EXIF orientation.
- FaceNet weights are cached in `data/models/` (set by `DEEPFACE_HOME`), so rebuilds don't re-download them.

---

## 🧩 Frontend (index.html)
A simple static dashboard that:

- Polls `/people` to show people (rename them inline)
- Click a person to see their photos, merge them with someone else, or move a wrong face out ("Not them")
- Unassigned faces have an "Assign to…" picker
- Polls `/gallery` to show thumbnails for processed photos (subfolders supported)
- Refreshes every **5 seconds** to reflect newly processed images

---

## 🗂️ Data Layout (runtime)
When running via Docker, you’ll see these folders/outputs:

- `/app/data/photos` → drop `.jpg/.jpeg/.png` here (input images)
- `/app/data/thumbnails` → generated thumbnails (`thumb_{photo.id}_{file}`)
- `/app/data/faces` → face crops (`face_{face.id}.jpg`)
- `/app/data/localvision.db` → SQLite DB with `Photo`, `Face`, `Person`

---

## ▶️ How to Run (Quick Start)

1. Make Sure Docker App is running.

From repo root:

2. ```powershell
docker-compose up --build
```

Then:

- Drop images into `data/photos` (on host; subfolders are fine)
- Open the UI at `http://localhost:8000/ui/index.html`

### Login & remote access
- Set `LOCALVISION_PASSWORD` (and optionally `LOCALVISION_USER`, default `admin`) in a `.env` file next to `docker-compose.yml` to require a login for the API, images and UI.
- The Cloudflare tunnel is **off by default**. After setting a password, start it with `docker compose --profile tunnel up` and use the URL it prints.
- To let a UI hosted elsewhere call the API, list its origin(s) in `LOCALVISION_CORS_ORIGINS` (comma-separated).

> The backend exposes `http://localhost:8000/`, `http://localhost:8000/gallery`, `.../people`, etc.

---

## 🔍 Where to Look First (if you want to modify behavior)

### Want a new API feature?
Edit main.py (endpoints)

### Want different face detection (or add face recognition)?
Edit face_engine.py

### Want more robust processing / GPU / batching?
Edit processor.py & scanner.py

### Want UI improvements?
Edit index.html (simple DOM + fetch logic)

---

If you want, tell me what you’d like to change/extend (e.g., “add person naming and search”, “support video”, 
“show a fullscreen face viewer”, “make it run without Docker”) and I can walk you through the exact files/logic that need updates.

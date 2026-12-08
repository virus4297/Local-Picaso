import base64
import logging
import os
import secrets
import threading
from urllib.parse import quote

from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlmodel import Field, SQLModel, create_engine, Session, select
from sqlalchemy import event, text

logger = logging.getLogger("localvision")

# 1. Paths & Database Configuration (Absolute paths for Docker stability)
DATA_DIR = "/app/data"
PHOTOS_DIR = f"{DATA_DIR}/photos"
THUMBS_DIR = f"{DATA_DIR}/thumbnails"
FACES_DIR = f"{DATA_DIR}/faces"
for _d in (PHOTOS_DIR, THUMBS_DIR, FACES_DIR):
    os.makedirs(_d, exist_ok=True)

DATABASE_URL = f"sqlite:///{DATA_DIR}/localvision.db"
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})

@event.listens_for(engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.close()

# Optional login. When LOCALVISION_PASSWORD is set, every request (API, images
# and UI) needs HTTP Basic auth; the browser shows its own login prompt.
AUTH_USER = os.environ.get("LOCALVISION_USER", "admin")
AUTH_PASSWORD = os.environ.get("LOCALVISION_PASSWORD", "")
# Comma-separated origins allowed to call the API from other sites. The bundled
# UI is served from the same origin, so none are needed by default.
CORS_ORIGINS = [o.strip() for o in os.environ.get("LOCALVISION_CORS_ORIGINS", "").split(",") if o.strip()]

# 2. Database Models
class Person(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = "Unknown"

class Face(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    photo_id: int = Field(foreign_key="photo.id")
    person_id: Optional[int] = Field(default=None, foreign_key="person.id")
    box_x: int
    box_y: int
    box_w: int
    box_h: int
    encoding: str = "[]"

class Photo(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    file_path: str = Field(unique=True)
    filename: str
    status: str = "pending" # pending, processing, processed, error
    attempts: int = 0       # failed processing attempts; retries stop at MAX_ATTEMPTS


def thumb_path(photo: Photo) -> str:
    return os.path.join(THUMBS_DIR, f"thumb_{photo.id}_{photo.filename}")


def migrate_db():
    """Adds columns introduced after the first release to an existing database."""
    with engine.begin() as conn:
        columns = {row[1] for row in conn.execute(text("PRAGMA table_info(photo)"))}
        if "attempts" not in columns:
            conn.execute(text("ALTER TABLE photo ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"))
        # A crash mid-photo leaves it 'processing' forever; queue it again.
        conn.execute(text("UPDATE photo SET status = 'pending' WHERE status = 'processing'"))

# 3. Lifespan (Startup/Shutdown)
@asynccontextmanager
async def lifespan(app: FastAPI):
    print("LocalVision Engine is initializing...")
    SQLModel.metadata.create_all(engine)
    migrate_db()

    if not AUTH_PASSWORD:
        print("WARNING: LOCALVISION_PASSWORD is not set; anyone who can reach this server can see your photos.")

    from app.services.scanner import start_scanner
    print(f"Starting scanner watching: {PHOTOS_DIR}")
    scanner_thread = threading.Thread(target=start_scanner, args=(PHOTOS_DIR,), daemon=True)
    scanner_thread.start()

    yield
    print("LocalVision Engine is shutting down...")

# 4. App Definition
app = FastAPI(title="LocalVision API", lifespan=lifespan)

if CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,
        allow_methods=["*"],
        allow_headers=["*"],
        allow_credentials=True,
    )


@app.middleware("http")
async def require_login(request: Request, call_next):
    if not AUTH_PASSWORD or request.method == "OPTIONS":
        return await call_next(request)

    header = request.headers.get("authorization", "")
    if header.lower().startswith("basic "):
        try:
            user, _, password = base64.b64decode(header[6:]).decode("utf-8").partition(":")
        except Exception:
            user, password = "", ""
        if secrets.compare_digest(user.encode(), AUTH_USER.encode()) and \
           secrets.compare_digest(password.encode(), AUTH_PASSWORD.encode()):
            return await call_next(request)

    return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="LocalVision"'})


# Static File Mounting
app.mount("/content/photos", StaticFiles(directory=PHOTOS_DIR), name="photos")
app.mount("/content/thumbs", StaticFiles(directory=THUMBS_DIR), name="thumbnails")
app.mount("/content/faces", StaticFiles(directory=FACES_DIR), name="faces")
app.mount("/ui", StaticFiles(directory="/app/frontend"), name="frontend")

# 5. API Models
class PersonNameUpdate(BaseModel):
    name: str

# 6. Endpoints
@app.get("/")
def root():
    return {
        "status": "online",
        "message": "LocalVision is running!",
        "ui": "/ui/index.html"
    }

@app.get("/photos")
def get_photos():
    with Session(engine) as session:
        return session.exec(select(Photo)).all()

@app.get("/people")
def get_people_gallery():
    try:
        with Session(engine) as session:
            people = []
            persons = session.exec(select(Person)).all()

            for person in persons:
                face = session.exec(select(Face).where(Face.person_id == person.id).limit(1)).first()
                if not face:
                    continue
                people.append({
                    "person_id": person.id,
                    "name": person.name,
                    "face_id": face.id,
                    "photo_id": face.photo_id,
                    "url": f"/content/faces/face_{face.id}.jpg"
                })

            unassigned_faces = session.exec(select(Face).where(Face.person_id == None)).all()
            for face in unassigned_faces:
                people.append({
                    "person_id": None,
                    "name": "Unknown",
                    "face_id": face.id,
                    "photo_id": face.photo_id,
                    "url": f"/content/faces/face_{face.id}.jpg"
                })

            return people
    except Exception as e:
        print(f"Error in /people endpoint: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.put("/people/{person_id}")
def update_person_name(person_id: int, update: PersonNameUpdate):
    try:
        with Session(engine) as session:
            person = session.get(Person, person_id)
            if not person:
                raise HTTPException(status_code=404, detail="Person not found")

            person.name = update.name.strip()[:100] or "Unknown"
            session.add(person)
            session.commit()
            return {"person_id": person.id, "name": person.name}
    except HTTPException:
        raise
    except Exception as e:
        print(f"Error updating person name: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/gallery")
def get_gallery():
    with Session(engine) as session:
        statement = select(Photo).where(Photo.status == "processed")
        photos = session.exec(statement).all()
        gallery = []
        for p in photos:
            # Photos can live in subfolders, so link by path relative to the photos root.
            rel_path = os.path.relpath(p.file_path, PHOTOS_DIR).replace(os.sep, "/")
            gallery.append({
                "id": p.id,
                "filename": p.filename,
                "full_url": f"/content/photos/{quote(rel_path)}",
                "thumb_url": f"/content/thumbs/{quote(os.path.basename(thumb_path(p)))}"
            })
        return gallery

@app.get("/faces")
def get_faces():
    with Session(engine) as session:
        return session.exec(select(Face)).all()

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

class PersonMerge(BaseModel):
    into_person_id: int

class FaceAssign(BaseModel):
    # Target person; None leaves the face unassigned. new_person=True ignores
    # person_id and moves the face to a brand-new person ("not this person").
    person_id: Optional[int] = None
    new_person: bool = False


def gallery_item(p: Photo) -> dict:
    # Photos can live in subfolders, so link by path relative to the photos root.
    rel_path = os.path.relpath(p.file_path, PHOTOS_DIR).replace(os.sep, "/")
    return {
        "id": p.id,
        "filename": p.filename,
        "full_url": f"/content/photos/{quote(rel_path)}",
        "thumb_url": f"/content/thumbs/{quote(os.path.basename(thumb_path(p)))}"
    }


def face_item(face: Face) -> dict:
    return {
        "face_id": face.id,
        "photo_id": face.photo_id,
        "person_id": face.person_id,
        "url": f"/content/faces/face_{face.id}.jpg"
    }


def _faces_changed():
    # Imported lazily: face_engine imports this module.
    from app.services.face_engine import invalidate_centroids
    invalidate_centroids()


def _delete_if_empty(session: Session, person_id: Optional[int]):
    if person_id is None:
        return
    if session.exec(select(Face).where(Face.person_id == person_id).limit(1)).first() is None:
        person = session.get(Person, person_id)
        if person:
            session.delete(person)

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
        return [gallery_item(p) for p in photos]

@app.get("/people/{person_id}")
def get_person(person_id: int):
    """One person: all their face crops and the photos they appear in."""
    with Session(engine) as session:
        person = session.get(Person, person_id)
        if not person:
            raise HTTPException(status_code=404, detail="Person not found")
        faces = session.exec(select(Face).where(Face.person_id == person_id)).all()
        photo_ids = sorted({f.photo_id for f in faces})
        photos = session.exec(
            select(Photo).where(Photo.id.in_(photo_ids), Photo.status == "processed")
        ).all() if photo_ids else []
        return {
            "person_id": person.id,
            "name": person.name,
            "faces": [face_item(f) for f in faces],
            "photos": [gallery_item(p) for p in photos],
        }

@app.post("/people/{person_id}/merge")
def merge_person(person_id: int, body: PersonMerge):
    """Moves every face of person_id to into_person_id and deletes person_id."""
    if person_id == body.into_person_id:
        raise HTTPException(status_code=400, detail="Cannot merge a person into themselves")
    with Session(engine) as session:
        source = session.get(Person, person_id)
        target = session.get(Person, body.into_person_id)
        if not source or not target:
            raise HTTPException(status_code=404, detail="Person not found")
        faces = session.exec(select(Face).where(Face.person_id == person_id)).all()
        for face in faces:
            face.person_id = target.id
            session.add(face)
        # Keep a name the user gave, if only the merged-away person had one.
        if target.name == "Unknown" and source.name != "Unknown":
            target.name = source.name
            session.add(target)
        session.delete(source)
        session.commit()
        result = {"person_id": target.id, "name": target.name, "moved_faces": len(faces)}
    _faces_changed()
    return result

@app.put("/faces/{face_id}/person")
def assign_face(face_id: int, body: FaceAssign):
    """Moves one face to another person, a new person, or back to unassigned."""
    with Session(engine) as session:
        face = session.get(Face, face_id)
        if not face:
            raise HTTPException(status_code=404, detail="Face not found")
        old_person_id = face.person_id
        if body.new_person:
            person = Person(name="Unknown")
            session.add(person)
            session.flush()
            face.person_id = person.id
        elif body.person_id is not None:
            if not session.get(Person, body.person_id):
                raise HTTPException(status_code=404, detail="Person not found")
            face.person_id = body.person_id
        else:
            face.person_id = None
        session.add(face)
        session.flush()
        if old_person_id != face.person_id:
            _delete_if_empty(session, old_person_id)
        session.commit()
        result = face_item(face)
    _faces_changed()
    return result

@app.get("/faces")
def get_faces():
    with Session(engine) as session:
        return session.exec(select(Face)).all()

import os
import logging
from PIL import Image, ImageOps
from sqlmodel import Session, select
from app.main import engine, Photo, THUMBS_DIR, thumb_path
from app.services.face_engine import extract_faces

SIZE = (300, 300)
MAX_ATTEMPTS = 3

def process_photos():
    """Finds pending photos, makes thumbnails and extracts faces, one photo at a time."""
    logger = logging.getLogger("processor")

    with Session(engine) as session:
        pending_photos = session.exec(select(Photo).where(Photo.status == "pending")).all()

        if not pending_photos:
            return

        logger.info(f"Starting processing for {len(pending_photos)} new items...")
        os.makedirs(THUMBS_DIR, exist_ok=True)

        for photo in pending_photos:
            # --- THE LOCK: Change status to 'processing' immediately ---
            photo.status = "processing"
            session.add(photo)
            session.commit()

            try:
                with Image.open(photo.file_path) as img:
                    # Rotate per EXIF so phone photos aren't sideways.
                    img = ImageOps.exif_transpose(img)
                    if img.mode != "RGB":
                        img = img.convert("RGB")
                    img.thumbnail(SIZE)
                    img.save(thumb_path(photo), "JPEG")

                logger.info(f"Thumbnail: {photo.filename}")

                extract_faces(photo.id, photo.file_path)

                photo.status = "processed"
                photo.attempts = 0
                session.add(photo)
                session.commit()

            except Exception as e:
                session.rollback()
                photo.attempts = (photo.attempts or 0) + 1
                photo.status = "error"
                if photo.attempts >= MAX_ATTEMPTS:
                    logger.error(f"Giving up on {photo.filename} after {photo.attempts} attempts: {e}")
                else:
                    logger.error(f"Error processing {photo.filename} (attempt {photo.attempts}): {e}")
                session.add(photo)
                session.commit()

import json
import logging
import os
from threading import Lock

import cv2
import numpy as np
import mediapipe as mp
from mediapipe.tasks import python
from mediapipe.tasks.python import vision
from deepface import DeepFace
from sqlmodel import Session, select
from app.main import engine, Face, Person, FACES_DIR

logger = logging.getLogger("face_engine")

MODEL_PATH = '/app/app/models/face_detector.task'
RECOGNITION_MODEL_NAME = 'Facenet'
# Cosine distance under which a face joins an existing person.
DISTANCE_THRESHOLD = 0.45

# Running per-person embedding sums: person_id -> (sum of unit vectors, count).
# Built from the DB on first use, then updated as faces are assigned, so matching
# a new face no longer re-reads every stored encoding.
_centroid_cache: dict[int, tuple[np.ndarray, int]] | None = None
_centroid_lock = Lock()

# The MediaPipe detector is loaded once and reused for every photo.
_detector = None
_detector_lock = Lock()


def get_detector():
    global _detector
    with _detector_lock:
        if _detector is None:
            base_options = python.BaseOptions(model_asset_path=MODEL_PATH)
            options = vision.FaceDetectorOptions(base_options=base_options)
            _detector = vision.FaceDetector.create_from_options(options)
        return _detector


def invalidate_centroids():
    """Forget cached centroids; call after deleting faces."""
    global _centroid_cache
    with _centroid_lock:
        _centroid_cache = None


def normalize_embedding(vector: np.ndarray) -> np.ndarray:
    norm = np.linalg.norm(vector)
    if norm == 0:
        return vector
    return vector / norm


def image_to_embedding(image: np.ndarray) -> np.ndarray | None:
    """Returns a unit-length FaceNet embedding for a face crop (BGR), or None on failure."""
    if image is None or image.size == 0:
        return None

    try:
        # The crop is already a face, so skip DeepFace's own detector.
        representation = DeepFace.represent(
            img_path=image,
            model_name=RECOGNITION_MODEL_NAME,
            enforce_detection=False,
            detector_backend='skip',
        )
    except Exception:
        logger.exception("Embedding failed")
        return None

    if not representation:
        return None
    embedding = np.asarray(representation[0].get('embedding', []), dtype=np.float32)
    if embedding.size == 0 or not np.any(embedding):
        return None
    return normalize_embedding(embedding)


def _load_centroids(session: Session) -> dict[int, tuple[np.ndarray, int]]:
    cache: dict[int, tuple[np.ndarray, int]] = {}
    rows = session.exec(select(Face.person_id, Face.encoding).where(Face.person_id != None)).all()
    for person_id, encoding in rows:
        try:
            vec = np.asarray(json.loads(encoding), dtype=np.float32)
        except Exception:
            continue
        if vec.size == 0 or not np.any(vec):
            continue
        vec = normalize_embedding(vec)
        total, count = cache.get(person_id, (np.zeros_like(vec), 0))
        cache[person_id] = (total + vec, count + 1)
    return cache


def find_best_person(session: Session, face_embedding: np.ndarray) -> int:
    """Returns the id of the closest person, creating a new one if nobody is close enough."""
    global _centroid_cache
    with _centroid_lock:
        if _centroid_cache is None:
            _centroid_cache = _load_centroids(session)

        best_person, best_distance = None, 1.0
        for person_id, (total, _count) in _centroid_cache.items():
            if total.shape != face_embedding.shape:
                continue
            distance = 1.0 - float(np.dot(normalize_embedding(total), face_embedding))
            if distance < best_distance:
                best_person, best_distance = person_id, distance

        if best_person is None or best_distance >= DISTANCE_THRESHOLD:
            new_person = Person(name='Unknown')
            session.add(new_person)
            session.commit()
            best_person = new_person.id

        total, count = _centroid_cache.get(best_person, (np.zeros_like(face_embedding), 0))
        _centroid_cache[best_person] = (total + face_embedding, count + 1)
        return best_person


def delete_faces_for_photo(session: Session, photo_id: int):
    """Removes a photo's face rows and crop files (used before re-processing and on delete)."""
    faces = session.exec(select(Face).where(Face.photo_id == photo_id)).all()
    for face in faces:
        crop_path = os.path.join(FACES_DIR, f"face_{face.id}.jpg")
        if os.path.exists(crop_path):
            os.remove(crop_path)
        session.delete(face)
    if faces:
        session.commit()
        invalidate_centroids()


def extract_faces(photo_id: int, file_path: str):
    """Detects faces, generates embeddings, groups by person, and saves crops."""
    # cv2.imread applies the EXIF orientation, so phone photos come out upright.
    # Detection runs on this same array, so boxes always match the crops.
    cv2_img = cv2.imread(file_path)
    if cv2_img is None:
        raise ValueError(f"OpenCV could not read {file_path}")

    rgb = np.ascontiguousarray(cv2.cvtColor(cv2_img, cv2.COLOR_BGR2RGB))
    mp_image = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
    detection_result = get_detector().detect(mp_image)

    with Session(engine) as session:
        # Re-processing a photo must not duplicate its faces.
        delete_faces_for_photo(session, photo_id)

        for detection in detection_result.detections or []:
            bbox = detection.bounding_box
            new_face = Face(
                photo_id=photo_id,
                box_x=int(bbox.origin_x), box_y=int(bbox.origin_y),
                box_w=int(bbox.width), box_h=int(bbox.height),
                encoding='[]'
            )
            session.add(new_face)
            session.commit()

            x, y, w, h = new_face.box_x, new_face.box_y, new_face.box_w, new_face.box_h
            pad_w, pad_h = int(w * 0.2), int(h * 0.2)
            y1, y2 = max(0, y - pad_h), min(cv2_img.shape[0], y + h + pad_h)
            x1, x2 = max(0, x - pad_w), min(cv2_img.shape[1], x + w + pad_w)

            face_crop = cv2_img[y1:y2, x1:x2]
            if face_crop.size == 0:
                session.delete(new_face)
                session.commit()
                continue

            face_filename = f'face_{new_face.id}.jpg'
            cv2.imwrite(os.path.join(FACES_DIR, face_filename), face_crop)

            face_embedding = image_to_embedding(face_crop)
            if face_embedding is not None:
                # Without an embedding the face stays unassigned rather than
                # becoming a new "Unknown" person that nothing can ever match.
                new_face.encoding = json.dumps(face_embedding.tolist())
                new_face.person_id = find_best_person(session, face_embedding)
                session.add(new_face)
                session.commit()

            logger.info(f'Saved face {face_filename} -> person {new_face.person_id}')

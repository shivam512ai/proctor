import os
import sys
import math
import time
import uuid
import base64
from typing import Optional, List, Dict, Tuple, Any
import numpy as np
import cv2

# Set local cache paths before any ML library import
WORKSPACE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_DIR = os.path.join(WORKSPACE_DIR, ".cache")
os.environ["KERAS_HOME"] = os.path.join(CACHE_DIR, "keras")
os.environ["DEEPFACE_HOME"] = os.path.join(CACHE_DIR, "deepface")
os.environ["MPLCONFIGDIR"] = os.path.join(CACHE_DIR, "mpl")
os.environ["YOLO_CONFIG_DIR"] = os.path.join(CACHE_DIR, "yolo")
os.environ["PYTHONIOENCODING"] = "utf-8"
os.environ["TF_ENABLE_ONEDNN_OPTS"] = "0"

from ultralytics import YOLO
import mediapipe as mp
from mediapipe.tasks.python import vision
from mediapipe.tasks import python as mp_python
from deepface import DeepFace

from models import (
    InfractionType,
    Severity,
    InfractionEvent,
    HeadPose,
    DetectedObject,
    FrameAnalysisResult
)

class AntiCheatDetector:
    def __init__(self):
        print("Initializing Anti-Cheat AI Pipeline...")
        # 1. Initialize YOLOv8
        yolo_path = os.path.join(WORKSPACE_DIR, "yolov8n.pt")
        if not os.path.exists(yolo_path):
            yolo_path = "yolov8n.pt"
        self.yolo_model = YOLO(yolo_path)
        print("YOLOv8 initialized.")

        # 2. Initialize MediaPipe FaceLandmarker with robust confidence thresholds
        task_path = os.path.join(CACHE_DIR, "models", "face_landmarker.task")
        if not os.path.exists(task_path):
            raise FileNotFoundError(f"MediaPipe model not found at {task_path}")
            
        base_options = mp_python.BaseOptions(model_asset_path=task_path)
        options = vision.FaceLandmarkerOptions(
            base_options=base_options,
            output_face_blendshapes=True,
            output_facial_transformation_matrixes=True,
            num_faces=4,
            min_face_detection_confidence=0.6,
            min_face_presence_confidence=0.6
        )
        self.face_landmarker = vision.FaceLandmarker.create_from_options(options)
        print("MediaPipe FaceLandmarker initialized.")

        # Prohibited YOLO COCO classes
        # 67: cell phone, 73: book, 63: laptop, 65: remote
        self.prohibited_class_names = {
            "cell phone": (InfractionType.CELL_PHONE, Severity.CRITICAL),
            "book": (InfractionType.PROHIBITED_OBJECT, Severity.WARNING),
            "laptop": (InfractionType.PROHIBITED_OBJECT, Severity.WARNING),
            "remote": (InfractionType.PROHIBITED_OBJECT, Severity.WARNING)
        }

        # Temporal debouncing trackers to avoid single-frame spurious spikes
        self.multi_face_streaks: Dict[str, int] = {}
        self.no_face_streaks: Dict[str, int] = {}

    def decode_image(self, image_data: str) -> np.ndarray:
        """Decode base64 image (handles data:image/...;base64, prefixes)."""
        if "," in image_data:
            image_data = image_data.split(",", 1)[1]
        img_bytes = base64.b64decode(image_data)
        nparr = np.frombuffer(img_bytes, np.uint8)
        img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
        if img is None:
            raise ValueError("Failed to decode image data")
        return img

    def extract_face_embedding(self, img_bgr: np.ndarray) -> Optional[np.ndarray]:
        """Compute DeepFace Facenet embedding for face verification."""
        try:
            results = DeepFace.represent(
                img_bgr,
                model_name="Facenet",
                enforce_detection=False,
                detector_backend="opencv"
            )
            if results and len(results) > 0:
                embedding = np.array(results[0]["embedding"], dtype=np.float32)
                norm = np.linalg.norm(embedding)
                if norm > 0:
                    embedding = embedding / norm
                return embedding
        except Exception as e:
            print(f"Error computing face embedding: {e}")
        return None

    def verify_embeddings(self, emb1: np.ndarray, emb2: np.ndarray) -> tuple[bool, float]:
        """Verify two normalized embeddings using cosine similarity/distance."""
        cosine_sim = float(np.dot(emb1, emb2))
        distance = 1.0 - cosine_sim
        is_match = distance <= 0.42
        return is_match, round(distance, 4)

    def _compute_box_overlap(self, b1: List[float], b2: List[float]) -> float:
        """Compute intersection over smaller area (IoS) to detect overlapping/nested boxes."""
        x1 = max(b1[0], b2[0])
        y1 = max(b1[1], b2[1])
        x2 = min(b1[2], b2[2])
        y2 = min(b1[3], b2[3])

        inter_w = max(0.0, x2 - x1)
        inter_h = max(0.0, y2 - y1)
        inter_area = inter_w * inter_h

        area1 = max(1e-6, (b1[2] - b1[0]) * (b1[3] - b1[1]))
        area2 = max(1e-6, (b2[2] - b2[0]) * (b2[3] - b2[1]))
        min_area = min(area1, area2)

        return inter_area / min_area

    def _extract_face_box_and_validate(self, landmarks) -> Tuple[bool, List[float]]:
        """Validate face dimensions and extract normalized bounding box."""
        xs = [lm.x for lm in landmarks]
        ys = [lm.y for lm in landmarks]
        x1, x2 = max(0.0, min(xs)), min(1.0, max(xs))
        y1, y2 = max(0.0, min(ys)), min(1.0, max(ys))

        width = x2 - x1
        height = y2 - y1
        area = width * height

        # Filter out tiny noise, background artifacts, or shirt prints
        if width < 0.07 or height < 0.07 or area < 0.008:
            return False, [x1, y1, x2, y2]

        # Check eye landmark distance (left eye 33, right eye 263)
        if len(landmarks) > 263:
            eye_dist = abs(landmarks[263].x - landmarks[33].x)
            if eye_dist < 0.035:  # Too small to be a candidate face
                return False, [x1, y1, x2, y2]

        return True, [round(x1, 4), round(y1, 4), round(x2, 4), round(y2, 4)]

    def _extract_head_pose(self, matrix: np.ndarray) -> tuple[float, float, float, str]:
        """Extract yaw, pitch, roll in degrees from a 4x4 transformation matrix."""
        r00, r01, r02 = matrix[0, 0], matrix[0, 1], matrix[0, 2]
        r10, r11, r12 = matrix[1, 0], matrix[1, 1], matrix[1, 2]
        r20, r21, r22 = matrix[2, 0], matrix[2, 1], matrix[2, 2]

        sy = math.sqrt(r00 * r00 + r10 * r10)
        singular = sy < 1e-6

        if not singular:
            pitch = math.atan2(r21, r22)
            yaw = math.atan2(-r20, sy)
            roll = math.atan2(r10, r00)
        else:
            pitch = math.atan2(-r12, r11)
            yaw = math.atan2(-r20, sy)
            roll = 0.0

        yaw_deg = math.degrees(yaw)
        pitch_deg = math.degrees(pitch)
        roll_deg = math.degrees(roll)

        direction = "Forward"
        if yaw_deg > 20.0:
            direction = "Looking Left"
        elif yaw_deg < -20.0:
            direction = "Looking Right"
        elif pitch_deg > 20.0:
            direction = "Looking Down"
        elif pitch_deg < -20.0:
            direction = "Looking Up"

        return round(yaw_deg, 1), round(pitch_deg, 1), round(roll_deg, 1), direction

    def analyze_frame(
        self,
        img_bgr: np.ndarray,
        session_id: str,
        reference_embedding: Optional[np.ndarray] = None,
        run_identity_check: bool = False
    ) -> FrameAnalysisResult:
        now = time.time()
        height, width, _ = img_bgr.shape
        infractions: list[InfractionEvent] = []
        detected_objects: list[DetectedObject] = []

        # -------------------------------------------------------------
        # 1. MediaPipe FaceLandmarker: Precise Face Verification
        # -------------------------------------------------------------
        img_rgb = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB)
        mp_image = mp.Image(image_format=mp.ImageFormat.SRGB, data=img_rgb)
        landmarker_result = self.face_landmarker.detect(mp_image)

        valid_faces = []
        if landmarker_result.face_landmarks:
            for lms in landmarker_result.face_landmarks:
                is_valid, f_box = self._extract_face_box_and_validate(lms)
                if not is_valid:
                    continue

                # Deduplicate overlapping face boxes (e.g. multiple detections for same face)
                is_duplicate = False
                for existing_face in valid_faces:
                    if self._compute_box_overlap(f_box, existing_face["box"]) > 0.35:
                        is_duplicate = True
                        break

                if not is_duplicate:
                    valid_faces.append({"landmarks": lms, "box": f_box})

        num_faces = len(valid_faces)
        head_pose = HeadPose()
        gaze_direction = "Center"
        mouth_open = False
        landmarks_preview = None
        face_boxes = [f["box"] for f in valid_faces]

        if num_faces > 0:
            face_lms = valid_faces[0]["landmarks"]
            # Key landmarks for light frontend preview
            sample_indices = [1, 33, 263, 61, 291, 199, 10, 152, 13, 14]
            landmarks_preview = [
                [round(face_lms[i].x, 4), round(face_lms[i].y, 4)]
                for i in sample_indices if i < len(face_lms)
            ]

            # Head Pose from transformation matrix
            if landmarker_result.facial_transformation_matrixes:
                mat = landmarker_result.facial_transformation_matrixes[0]
                yaw, pitch, roll, direction = self._extract_head_pose(mat)
                head_pose = HeadPose(yaw=yaw, pitch=pitch, roll=roll, direction=direction)

                if direction in ["Looking Left", "Looking Right"]:
                    infractions.append(InfractionEvent(
                        id=str(uuid.uuid4())[:8],
                        timestamp=now,
                        type=InfractionType.LOOKING_AWAY,
                        severity=Severity.WARNING,
                        message=f"Candidate {direction.lower()} (Yaw: {yaw}°)",
                        details={"yaw": yaw, "pitch": pitch, "roll": roll}
                    ))
                elif direction == "Looking Down":
                    infractions.append(InfractionEvent(
                        id=str(uuid.uuid4())[:8],
                        timestamp=now,
                        type=InfractionType.LOOKING_DOWN,
                        severity=Severity.WARNING,
                        message=f"Candidate looking downward towards desk/notes (Pitch: {pitch}°)",
                        details={"yaw": yaw, "pitch": pitch, "roll": roll}
                    ))

            # Blendshapes for Gaze and Mouth movement
            if landmarker_result.face_blendshapes:
                shapes = {b.category_name: b.score for b in landmarker_result.face_blendshapes[0]}
                
                look_left = shapes.get("eyeLookOutLeft", 0) + shapes.get("eyeLookInRight", 0)
                look_right = shapes.get("eyeLookInLeft", 0) + shapes.get("eyeLookOutRight", 0)
                look_down = shapes.get("eyeLookDownLeft", 0) + shapes.get("eyeLookDownRight", 0)
                look_up = shapes.get("eyeLookUpLeft", 0) + shapes.get("eyeLookUpRight", 0)

                if look_left > 0.85:
                    gaze_direction = "Left"
                elif look_right > 0.85:
                    gaze_direction = "Right"
                elif look_down > 0.85:
                    gaze_direction = "Down"
                elif look_up > 0.85:
                    gaze_direction = "Up"

                # Jaw open (Speaking / Whispering)
                jaw_open = shapes.get("jawOpen", 0.0)
                if jaw_open > 0.48:
                    mouth_open = True
                    infractions.append(InfractionEvent(
                        id=str(uuid.uuid4())[:8],
                        timestamp=now,
                        type=InfractionType.SPEAKING,
                        severity=Severity.INFO,
                        message="Speaking or mouth movement detected",
                        details={"jaw_open_score": round(jaw_open, 2)}
                    ))

        # -------------------------------------------------------------
        # 2. YOLO Detection: Prohibited Objects & Secondary Persons
        # -------------------------------------------------------------
        yolo_results = self.yolo_model(img_bgr, verbose=False, conf=0.38)[0]
        raw_person_boxes = []

        for box in yolo_results.boxes:
            cls_id = int(box.cls[0].item())
            cls_name = self.yolo_model.names.get(cls_id, "")
            conf = float(box.conf[0].item())
            xyxy = box.xyxy[0].tolist()

            norm_box = [
                round(xyxy[0] / width, 4),
                round(xyxy[1] / height, 4),
                round(xyxy[2] / width, 4),
                round(xyxy[3] / height, 4)
            ]

            # High confidence threshold for person detection to prevent split detections
            if cls_name == "person" and conf >= 0.52:
                p_w = norm_box[2] - norm_box[0]
                p_h = norm_box[3] - norm_box[1]
                p_area = p_w * p_h
                # Ignore tiny background noise
                if p_area >= 0.04:
                    raw_person_boxes.append((norm_box, conf))

            elif cls_name in self.prohibited_class_names and conf >= 0.42:
                infr_type, severity = self.prohibited_class_names[cls_name]
                detected_objects.append(DetectedObject(name=cls_name, confidence=round(conf, 2), box=norm_box))
                
                infractions.append(InfractionEvent(
                    id=str(uuid.uuid4())[:8],
                    timestamp=now,
                    type=infr_type,
                    severity=severity,
                    message=f"Prohibited item detected: {cls_name.upper()} ({int(conf*100)}% conf)",
                    details={"object": cls_name, "confidence": conf, "box": norm_box}
                ))

        # Non-Maximum Suppression (NMS) for person boxes to eliminate split detections (e.g. torso + head)
        unique_persons = []
        for p_box, p_conf in sorted(raw_person_boxes, key=lambda x: x[1], reverse=True):
            is_dup = False
            for existing_box, _ in unique_persons:
                if self._compute_box_overlap(p_box, existing_box) > 0.35:
                    is_dup = True
                    break
            if not is_dup:
                unique_persons.append((p_box, p_conf))

        person_count = len(unique_persons)

        # -------------------------------------------------------------
        # 3. Decision Fusion & Debouncing
        # -------------------------------------------------------------
        # If MediaPipe confirmed exactly 1 face, the candidate is locked.
        # Don't let YOLO's body/chair detection falsely claim 2 people unless a genuine second person is present.
        if num_faces == 1:
            person_count = 1
        elif num_faces == 0 and person_count > 0:
            # Person present but face turned away
            pass

        # Check for multiple faces with temporal debouncing (must persist >= 3 consecutive frames)
        has_multiple_faces = (num_faces > 1) or (person_count > 1 and num_faces != 1)
        if has_multiple_faces:
            streak = self.multi_face_streaks.get(session_id, 0) + 1
            self.multi_face_streaks[session_id] = streak
            if streak >= 3:
                infractions.append(InfractionEvent(
                    id=str(uuid.uuid4())[:8],
                    timestamp=now,
                    type=InfractionType.MULTIPLE_FACES,
                    severity=Severity.CRITICAL,
                    message=f"Multiple faces detected: {max(num_faces, person_count)} individuals in view"
                ))
        else:
            self.multi_face_streaks[session_id] = 0

        # Check for candidate absence with temporal debouncing (must persist >= 4 frames)
        if num_faces == 0 and person_count == 0:
            no_face_streak = self.no_face_streaks.get(session_id, 0) + 1
            self.no_face_streaks[session_id] = no_face_streak
            if no_face_streak >= 4:
                infractions.append(InfractionEvent(
                    id=str(uuid.uuid4())[:8],
                    timestamp=now,
                    type=InfractionType.NO_FACE,
                    severity=Severity.CRITICAL,
                    message="Candidate absent: No person detected in camera view"
                ))
        else:
            self.no_face_streaks[session_id] = 0

        # -------------------------------------------------------------
        # 4. DeepFace Identity Verification (Continuous / Periodic)
        # -------------------------------------------------------------
        deepface_match = None
        deepface_distance = None

        if run_identity_check and reference_embedding is not None and num_faces > 0:
            current_embedding = self.extract_face_embedding(img_bgr)
            if current_embedding is not None:
                is_match, dist = self.verify_embeddings(reference_embedding, current_embedding)
                deepface_match = is_match
                deepface_distance = dist
                if not is_match:
                    infractions.append(InfractionEvent(
                        id=str(uuid.uuid4())[:8],
                        timestamp=now,
                        type=InfractionType.IDENTITY_MISMATCH,
                        severity=Severity.CRITICAL,
                        message=f"Face mismatch! Test-taker does not match registered candidate (Distance: {dist})",
                        details={"distance": dist, "match": False}
                    ))

        return FrameAnalysisResult(
            timestamp=now,
            face_detected=(num_faces > 0),
            num_faces=num_faces,
            person_count=person_count,
            head_pose=head_pose,
            gaze_direction=gaze_direction,
            mouth_open=mouth_open,
            detected_objects=detected_objects,
            active_infractions=infractions,
            trust_score=100.0,
            deepface_match=deepface_match,
            deepface_distance=deepface_distance,
            landmarks_preview=landmarks_preview,
            face_boxes=face_boxes
        )

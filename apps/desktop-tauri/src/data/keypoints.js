// MediaPipe Pose Landmarker 的 33 点顺序；必须与 cloud-api 的 MEDIAPIPE_33 保持一致。
export const MEDIAPIPE_33 = [
  "nose", "left_eye_inner", "left_eye", "left_eye_outer",
  "right_eye_inner", "right_eye", "right_eye_outer",
  "left_ear", "right_ear", "mouth_left", "mouth_right",
  "left_shoulder", "right_shoulder", "left_elbow", "right_elbow",
  "left_wrist", "right_wrist", "left_pinky", "right_pinky",
  "left_index", "right_index", "left_thumb", "right_thumb",
  "left_hip", "right_hip", "left_knee", "right_knee",
  "left_ankle", "right_ankle", "left_heel", "right_heel",
  "left_foot_index", "right_foot_index",
];

// 模型只用头肩 13 点；髋腿/手臂等非判定点出画时不应阻断整次请求。
const UPPER_BODY_COUNT = 13;

export function toContractKeypoints(landmarks) {
  if (!Array.isArray(landmarks) || landmarks.length !== MEDIAPIPE_33.length) return null;
  return landmarks.map((point, index) => {
    const upper = index < UPPER_BODY_COUNT;
    const x = round(point.x);
    const y = round(point.y);
    return {
      name: MEDIAPIPE_33[index],
      x: upper ? x : clampRange(x, -2, 4),
      y: upper ? y : clampRange(y, -2, 4),
      z: clampRange(round(point.z ?? 0), -4, 4),
      visibility: clamp01(point.visibility ?? 0),
    };
  });
}

function round(value) {
  return Math.round((Number(value) || 0) * 10000) / 10000;
}

function clampRange(value, min, max) {
  return Math.min(max, Math.max(min, value));
}

function clamp01(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return 0;
  return Math.min(1, Math.max(0, Math.round(number * 1000) / 1000));
}

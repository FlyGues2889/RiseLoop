use std::path::PathBuf;

use serde::{Deserialize, Serialize};
use tauri::Manager;

use crate::timer::TimerSnapshot;

const FILE_NAME: &str = "timer.json";

/// 落盘的计时快照：只存“接下来还要用的三件事”，不存窗口位置之类的运行时状态。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct PersistedTimer {
    pub sitting_seconds: u64,
    pub running: bool,
    pub threshold_minutes: u64,
}

impl PersistedTimer {
    pub fn from_snapshot(snapshot: &TimerSnapshot) -> Self {
        Self {
            sitting_seconds: snapshot.sitting_seconds,
            running: snapshot.running,
            threshold_minutes: snapshot.threshold_minutes,
        }
    }
}

fn path_of(app: &tauri::AppHandle) -> Result<PathBuf, String> {
    let dir = app.path().app_data_dir().map_err(|error| error.to_string())?;
    Ok(dir.join(FILE_NAME))
}

/// 读不到或读坏了都当作“没有历史”，让计时从零开始，不因为一个坏文件挡住启动。
pub fn load(app: &tauri::AppHandle) -> Option<PersistedTimer> {
    let text = std::fs::read_to_string(path_of(app).ok()?).ok()?;
    serde_json::from_str(&text).ok()
}

/// 先写临时文件再改名，避免进程在写一半时退出留下半个 JSON。
pub fn save(app: &tauri::AppHandle, snapshot: &TimerSnapshot) {
    let Ok(path) = path_of(app) else { return };
    let Some(dir) = path.parent() else { return };
    if std::fs::create_dir_all(dir).is_err() {
        return;
    }
    let Ok(text) = serde_json::to_string(&PersistedTimer::from_snapshot(snapshot)) else {
        return;
    };
    let temp = path.with_extension("json.tmp");
    if std::fs::write(&temp, text).is_ok() {
        let _ = std::fs::rename(&temp, &path);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn snapshot(sitting_seconds: u64, running: bool, threshold_minutes: u64) -> TimerSnapshot {
        TimerSnapshot {
            running,
            sitting_seconds,
            threshold_seconds: threshold_minutes * 60,
            remaining_seconds: threshold_minutes.saturating_mul(60).saturating_sub(sitting_seconds),
            overdue: sitting_seconds >= threshold_minutes * 60,
            threshold_minutes,
        }
    }

    #[test]
    fn round_trips_through_json() {
        let saved = PersistedTimer::from_snapshot(&snapshot(1234, true, 50));
        let text = serde_json::to_string(&saved).unwrap();
        let restored: PersistedTimer = serde_json::from_str(&text).unwrap();
        assert_eq!(restored, saved);
        assert_eq!(restored.sitting_seconds, 1234);
        assert!(restored.running);
        assert_eq!(restored.threshold_minutes, 50);
    }

    #[test]
    fn broken_file_is_ignored_instead_of_panicking() {
        assert!(serde_json::from_str::<PersistedTimer>("{not json").is_err());
    }
}

mod action;
mod commands;
mod notice;
mod timer;
mod timer_store;

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::Duration;

use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{Emitter, Manager, WindowEvent};
use tauri_plugin_notification::NotificationExt;

use timer::{SittingTimer, TimerSnapshot, DEFAULT_THRESHOLD_MINUTES};

const THRESHOLD_EVENT: &str = "riseloop://threshold";
const TICK_EVENT: &str = "riseloop://tick";
const TRAY_ID: &str = "riseloop-tray";
const PAUSE_LABEL: &str = "暂停计时";
const RESUME_LABEL: &str = "继续计时";

fn pause_label(running: bool) -> &'static str {
    if running {
        PAUSE_LABEL
    } else {
        RESUME_LABEL
    }
}

fn tray_tooltip(running: bool) -> &'static str {
    if running {
        "Rise Loop · 久坐计时进行中"
    } else {
        "Rise Loop · 久坐计时已暂停"
    }
}

/// 托盘菜单是原生控件，前端改不到它：文字与提示由 Rust 侧跟着计时状态同步。
/// 只在状态真正变化时写入，避免每秒重建菜单。
fn sync_tray_menu(
    app: &tauri::AppHandle<tauri::Wry>,
    pause_item: &MenuItem<tauri::Wry>,
    running: bool,
    last_running: &AtomicBool,
) {
    if last_running.swap(running, Ordering::Relaxed) == running {
        return;
    }
    let _ = pause_item.set_text(pause_label(running));
    if let Some(tray) = app.tray_by_id(TRAY_ID) {
        let _ = tray.set_tooltip(Some(tray_tooltip(running)));
    }
}

fn focus_main_window(app: &tauri::AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.show();
        let _ = window.unminimize();
        let _ = window.set_focus();
    }
}

/// 系统通知：只在自制通知窗口不可用时兜底，正常路径走 notice 窗口。
fn notify_break(app: &tauri::AppHandle, snapshot: &TimerSnapshot) {
    let minutes = snapshot.sitting_seconds / 60;
    // 这条路径拿不到当前推荐动作，就不写动作时长：写死分钟数会和动作库对不上
    let _ = app
        .notification()
        .builder()
        .title("久坐提醒")
        .body(format!("已连续久坐 {minutes} 分钟，请起身完成一个最短有效动作。"))
        .show();
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_notification::init())
        .setup(|app| {
            // 上一次退出时的计时状态：在计时就接着计时，别让重启后停在“已暂停 00:00”。
            let timer = Arc::new(match timer_store::load(app.handle()) {
                Some(saved) => {
                    SittingTimer::restore(saved.threshold_minutes, saved.sitting_seconds, saved.running)
                }
                None => SittingTimer::new(DEFAULT_THRESHOLD_MINUTES),
            });
            app.manage(timer.clone());

            // 动作会话：主窗与通知窗共用一份状态，倒计时在 Rust 侧推进，
            // 页面被隐藏时也不会被浏览器节流拖慢。
            let session = Arc::new(action::ActionSession::default());
            app.manage(session.clone());
            let action_handle = app.handle().clone();
            thread::spawn(move || loop {
                thread::sleep(Duration::from_millis(1000));
                if let Some(snapshot) = session.tick() {
                    let _ = action_handle.emit(action::ACTION_EVENT, &snapshot);
                }
            });

            // 自制通知窗口：先建好藏起来，到点直接展示，避免第一次提醒卡顿。
            app.manage(notice::NoticeState::default());
            if let Err(error) = notice::create_window(app.handle()) {
                eprintln!("notice window unavailable, fallback to system toast: {error}");
            }

            // 调试用：RISELOOP_NOTICE_DEMO=1 启动，3 秒后弹一条样例通知，
            // 不必真的坐满 45 分钟也能验收通知窗口。
            #[cfg(debug_assertions)]
            if std::env::var_os("RISELOOP_NOTICE_DEMO").is_some() {
                let demo = app.handle().clone();
                thread::spawn(move || {
                    thread::sleep(Duration::from_secs(3));
                    notice::show(
                        &demo,
                        notice::NoticePayload {
                            title: "久坐提醒".to_string(),
                            body: "已连续久坐 46 分钟，请起身活动。".to_string(),
                            sitting_minutes: 46,
                            action: Some(notice::NoticeAction {
                                id: Some("s1-stand-break".to_string()),
                                name: "起身站立微活动".to_string(),
                                duration_minutes: 2,
                                steps: vec![
                                    "起身离开座位".to_string(),
                                    "原地抬膝 10 次".to_string(),
                                    "颈肩绕环 30 秒".to_string(),
                                ],
                                source: Some("动作依据 · 主动休息".to_string()),
                                caution: Some("起身时动作放慢，避免体位性眩晕".to_string()),
                            }),
                        },
                    );
                    // 再等 6 秒自动展开，验收“原地变形”的动画与布局
                    thread::sleep(Duration::from_secs(6));
                    let _ = demo.emit_to("notice", "riseloop://notice-expand", ());
                });
            }

            // 点击系统通知（tap）时把主窗口唤回前台；插件只在通知仍在屏幕时上报点击。
            let notification_handle = app.handle().clone();
            app.notification().on_action(move |_action| {
                let handle = notification_handle.clone();
                let focus_handle = handle.clone();
                let _ = handle.run_on_main_thread(move || focus_main_window(&focus_handle));
            })?;

            let open_item = MenuItem::with_id(app, "open", "打开 Rise Loop", true, None::<&str>)?;
            let initial_running = timer.snapshot().running;
            let pause_item = MenuItem::with_id(
                app,
                "pause",
                pause_label(initial_running),
                true,
                None::<&str>,
            )?;
            let reset_item = MenuItem::with_id(app, "reset", "重新计时", true, None::<&str>)?;
            let quit_item = MenuItem::with_id(app, "quit", "退出", true, None::<&str>)?;
            let menu = Menu::with_items(app, &[&open_item, &pause_item, &reset_item, &quit_item])?;

            let pause_running = Arc::new(AtomicBool::new(initial_running));
            let menu_pause_item = pause_item.clone();
            let menu_running = pause_running.clone();

            let tray_timer = timer.clone();
            TrayIconBuilder::with_id(TRAY_ID)
                .icon(
                    app.default_window_icon()
                        .cloned()
                        .expect("missing app icon"),
                )
                .tooltip(tray_tooltip(initial_running))
                .menu(&menu)
                .show_menu_on_left_click(false)
                .on_menu_event(move |app, event| match event.id().as_ref() {
                    "open" => focus_main_window(app),
                    // 同一项切换：运行中就暂停，已暂停就继续
                    "pause" => {
                        let snapshot = tray_timer.toggle();
                        timer_store::save(app, &snapshot);
                        sync_tray_menu(app, &menu_pause_item, snapshot.running, &menu_running);
                        let _ = app.emit(TICK_EVENT, &snapshot);
                    }
                    // 重置后立刻开新一轮，不停在“已清零但没开始”
                    "reset" => {
                        let snapshot = tray_timer.restart();
                        timer_store::save(app, &snapshot);
                        sync_tray_menu(app, &menu_pause_item, snapshot.running, &menu_running);
                        let _ = app.emit(TICK_EVENT, &snapshot);
                    }
                    "quit" => {
                        timer_store::save(app, &tray_timer.snapshot());
                        app.exit(0);
                    }
                    _ => {}
                })
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click {
                        button: MouseButton::Left,
                        button_state: MouseButtonState::Up,
                        ..
                    } = event
                    {
                        focus_main_window(tray.app_handle());
                    }
                })
                .build(app)?;

            let handle = app.handle().clone();
            let tick_timer = timer.clone();
            let tick_pause_item = pause_item.clone();
            let tick_running = pause_running.clone();
            thread::spawn(move || {
                // 运行中每 5 秒落一次盘：崩溃最多丢 5 秒，又不会每秒写一次文件。
                let mut saved = tick_timer.snapshot();
                let mut ticks_since_save = 0u32;
                loop {
                    thread::sleep(Duration::from_secs(1));
                    let snapshot = tick_timer.snapshot();
                    // 前端按钮、久坐计时自动暂停也会改状态，这里兜住托盘文字
                    sync_tray_menu(&handle, &tick_pause_item, snapshot.running, &tick_running);
                    let _ = handle.emit(TICK_EVENT, &snapshot);
                    ticks_since_save += 1;
                    if snapshot != saved
                        && (snapshot.running != saved.running || ticks_since_save >= 5)
                    {
                        timer_store::save(&handle, &snapshot);
                        saved = snapshot.clone();
                        ticks_since_save = 0;
                    }
                    if let Some(triggered) = tick_timer.tick() {
                        // 自制通知优先；窗口没建起来时回退系统通知
                        let minutes = triggered.sitting_seconds / 60;
                        let shown = notice::show(
                            &handle,
                            notice::NoticePayload {
                                title: "久坐提醒".to_string(),
                                body: format!("已连续久坐 {minutes} 分钟，请起身活动。"),
                                sitting_minutes: minutes,
                                action: None,
                            },
                        );
                        if !shown {
                            notify_break(&handle, &triggered);
                        }
                        let _ = handle.emit(THRESHOLD_EVENT, &triggered);
                    }
                }
            });

            Ok(())
        })
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                let _ = window.hide();
            }
        })
        .invoke_handler(tauri::generate_handler![
            commands::timer_state,
            commands::timer_start,
            commands::timer_pause,
            commands::timer_reset,
            commands::timer_restart,
            commands::timer_seed_elapsed,
            commands::timer_set_threshold,
            commands::store_session_token,
            commands::load_session_token,
            commands::clear_session_token,
            commands::store_refresh_token,
            commands::load_refresh_token,
            commands::clear_refresh_token,
            commands::camera_log,
            commands::camera_log_path,
            commands::capture_append,
            commands::capture_path,
            commands::clear_capture,
            notice::notice_current,
            notice::notice_resize,
            notice::notice_dismiss,
            notice::notice_set_action,
            notice::notice_start,
            notice::notice_open_main,
            action::action_state,
            action::action_load,
            action::action_play,
            action::action_pause,
            action::action_toggle,
            action::action_next,
            action::action_prev,
            action::action_restart,
            action::action_finish,
        ])
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}

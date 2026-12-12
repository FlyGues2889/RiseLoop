import { createApp } from "vue";
import App from "./App.vue";

import "@m3e/web/all";
import 'material-symbols';

import "./assets/theme.css";
import "./assets/styles.css";
import "./assets/font.css";

import { API_BASE } from "./config/modes.js";
import { initSystemTheme } from "./theme.js";

const mountPoint = document.getElementById("app");

/** 没有云端地址就什么都做不了：把配置方式直接写在窗口里，别让界面停在连不上的状态。 */
function showConfigError(root) {
  const box = document.createElement("div");
  box.className = "boot-error";
  const title = document.createElement("h1");
  title.textContent = "缺少云端地址";
  const what = document.createElement("p");
  what.textContent = "这个版本没有配置 VITE_API_BASE，无法连接云端服务。";
  const how = document.createElement("p");
  how.textContent =
    "开发：在 apps/desktop-tauri/.env.development.local 写入 VITE_API_BASE=http://127.0.0.1:8000；发布：设置公网地址后执行 pnpm build:release。";
  box.append(title, what, how);
  root.append(box);
}

initSystemTheme();

if (API_BASE) {
  createApp(App).mount(mountPoint);
} else {
  showConfigError(mountPoint);
}

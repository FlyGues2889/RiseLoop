// 首屏绘制前定好亮暗色，避免暗色系统下白屏闪一下。
// 独立成文件而不是写在 HTML 里：内联脚本会让 CSP 不得不放开 script-src 'unsafe-inline'。
(() => {
  try {
    const dark = window.matchMedia("(prefers-color-scheme: dark)").matches;
    document.documentElement.classList.toggle("dark-theme", dark);
    document.documentElement.classList.toggle("light-theme", !dark);
    document.documentElement.style.colorScheme = dark ? "dark" : "light";
  } catch {
    /* 老 WebView 不支持 matchMedia 时保持浅色 */
  }
})();

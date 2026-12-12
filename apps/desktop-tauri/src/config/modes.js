// 云端地址必须显式配置：不设默认值，避免“发布包静默指向本机”这类问题装到别的机器才暴露。
const RAW_BASE = (import.meta.env.VITE_API_BASE ?? "").trim();

export const API_BASE = RAW_BASE.replace(/\/+$/, "");

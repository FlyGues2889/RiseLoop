import { spawnSync } from "node:child_process";
import { isIP } from "node:net";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { loadEnv } from "vite";

const appDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

function fail(message) {
  console.error(`\n[build-release] ${message}\n`);
  process.exit(1);
}

function ipv4Number(host) {
  const parts = host.split(".");
  if (parts.length !== 4) return null;
  let value = 0;
  for (const part of parts) {
    const octet = Number(part);
    if (!Number.isInteger(octet) || octet < 0 || octet > 255) return null;
    value = value * 256 + octet;
  }
  return value;
}

// 私网、回环、链路本地、CGNAT、保留与组播段：这些地址换一台机器就连不上，
// 或者只是“看起来像公网”的占位段。
const PRIVATE_V4 = [
  ["0.0.0.0", 8],
  ["10.0.0.0", 8],
  ["100.64.0.0", 10],
  ["127.0.0.0", 8],
  ["169.254.0.0", 16],
  ["172.16.0.0", 12],
  ["192.0.0.0", 24],
  ["192.0.2.0", 24],
  ["192.168.0.0", 16],
  ["198.18.0.0", 15],
  ["198.51.100.0", 24],
  ["203.0.113.0", 24],
  ["224.0.0.0", 4],
  ["240.0.0.0", 4],
].map(([base, bits]) => ({ start: ipv4Number(base), size: 2 ** (32 - bits) }));

function isPrivateV4(host) {
  const value = ipv4Number(host);
  if (value === null) return false;
  return PRIVATE_V4.some(({ start, size }) => value >= start && value < start + size);
}

function isPrivateV6(host) {
  if (host === "::" || host === "::1") return true;
  if (host.startsWith("fe80") || host.startsWith("fc") || host.startsWith("fd")) return true;
  const mapped = /^::ffff:(\d+\.\d+\.\d+\.\d+)$/.exec(host);
  return mapped ? isPrivateV4(mapped[1]) : false;
}

/** 只放行公网地址：回环、私网、未指定地址与单段局域网主机名一律拒绝。 */
function isPublicHost(hostname) {
  const host = hostname.toLowerCase().replace(/\.$/, "");
  const bare = host.startsWith("[") && host.endsWith("]") ? host.slice(1, -1) : host;
  if (host === "localhost" || host.endsWith(".localhost")) return false;
  // 没有点的主机名只能在局域网里解析（localhost. 已在上面挡掉）
  if (!bare.includes(".") && !bare.includes(":")) return false;
  const version = isIP(bare);
  if (version === 4) return !isPrivateV4(bare);
  if (version === 6) return !isPrivateV6(bare);
  return true;
}

const fileEnv = loadEnv("production", appDir, "VITE_");
const base = (process.env.VITE_API_BASE || fileEnv.VITE_API_BASE || "").trim();

if (!base) {
  fail(
    [
      "没有配置云端地址：发布包不允许默认连本机，会被打成一个只能在本机跑的空壳。",
      "",
      "  PowerShell:  $env:VITE_API_BASE=\"http://<ECS 公网 IP>:8000\"; pnpm tauri build",
      "  bash:        VITE_API_BASE=http://<ECS 公网 IP>:8000 pnpm tauri build",
      "",
      "地址也可以写在 apps/desktop-tauri/.env.production 里。",
    ].join("\n")
  );
}

let url;
try {
  url = new URL(base);
} catch {
  fail(`VITE_API_BASE 不是合法地址：${base}`);
}

if (!/^https?:$/.test(url.protocol)) {
  fail(`云端地址必须是 http 或 https：${base}`);
}

if (!isPublicHost(url.hostname) && process.env.ALLOW_LOCAL_API !== "1") {
  fail(
    [
      `云端地址不是公网地址：${base}`,
      "回环、私网（10/172.16–31/192.168）、链路本地与 0.0.0.0 都只在当前机器或局域网内可达，",
      "装到评委机器上一定连不上。",
      "确实要做本机联调包，显式加 ALLOW_LOCAL_API=1 再构建。",
    ].join("\n")
  );
}

console.log(`[build-release] 云端地址：${url.origin}${url.pathname === "/" ? "" : url.pathname}`);

const build = spawnSync("pnpm", ["exec", "vite", "build"], {
  cwd: appDir,
  stdio: "inherit",
  shell: process.platform === "win32",
});
process.exit(build.status ?? 1);

import { spawn } from "node:child_process";
import { mkdtempSync, writeFileSync } from "node:fs";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const appDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const args = process.argv.slice(2);
const subcommand = args[0] ?? "dev";

function freePort() {
  return new Promise((resolve, reject) => {
    const probe = createServer();
    probe.unref();
    probe.on("error", reject);
    probe.listen(0, "127.0.0.1", () => {
      const { port } = probe.address();
      probe.close(() => resolve(port));
    });
  });
}

function run(command, commandArgs) {
  const child = spawn(command, commandArgs, {
    cwd: appDir,
    stdio: "inherit",
    shell: process.platform === "win32",
  });
  child.on("exit", (code, signal) => {
    if (signal) process.kill(process.pid, signal);
    else process.exit(code ?? 1);
  });
}

// 只有 dev 需要改写端口：build 走原样透传，免得把发布流程也绕进来。
if (subcommand !== "dev") {
  run("pnpm", ["exec", "tauri", ...args]);
} else {
  // 固定端口的风险是同机别的进程先占住它，Tauri 就会加载那个页面的脚本并允许它调 invoke。
  // 每次开发随机取一个空闲端口，两边通过合并配置对齐。
  const port = await freePort();
  const override = {
    build: {
      devUrl: `http://localhost:${port}`,
      // 用 pnpm exec 而不是绝对路径：Tauri 透传这条命令时不会替你处理引号与空格
      beforeDevCommand: `pnpm exec vite --port ${port} --strictPort`,
    },
  };
  const configDir = mkdtempSync(path.join(tmpdir(), "riseloop-dev-"));
  const configPath = path.join(configDir, "tauri.dev.json");
  writeFileSync(configPath, JSON.stringify(override), "utf8");
  console.log(`[dev] 开发端口 ${port}；配置 ${configPath}`);
  run("pnpm", ["exec", "tauri", ...args, "--config", `"${configPath}"`]);
}

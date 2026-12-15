/**
 * W0 Web 浏览器实测（桌面 1440×900 + 手机 375×667）。
 *
 * 覆盖 Web 端的核心验收门槛：
 *  登录 → 发送 → 逐段流式 → 停止 → 失败提示与重试 → 刷新历史 →
 *  会话切换 → 设置发布生效 → 手机尺寸可用（无遮挡）。
 *
 * 用法：
 *   node tests/e2e/w0_browser.mjs
 *     → 默认**自起隔离栈**：一次性真库 + 真 API + 真 Vite dev，端口随机高位。
 *   BASE_URL=http://127.0.0.1:<隔离端口> node tests/e2e/w0_browser.mjs
 *     → 复用外部实例（必须显式给出，且不能是共享的 8080）。
 *
 * 输出：逐项 PASS/FAIL 与截图路径；任一项失败则以非 0 退出。
 *
 * 隔离（硬约束，TASK141）：本脚本是唯一「跑真栈、真库，并且**会写库**」的浏览器实测
 * （登录、发消息、建会话、发布配置），所以它必须自证「我写的是自己建的库」：
 *
 * - 默认自起真栈：`CREATE DATABASE ling_w0_e2e_<运行 id>`（UTC 时间戳 + pid + 随机），
 *   结束时**只 DROP 本次亲手建的那一个**；不做「先 DROP 再 CREATE」，也绝不碰
 *   `ling` / `ling_test` / 别人的库（DROP 边界在 `lib/isolation.mjs`）。
 * - 端口一律随机高位（≥20000），**显式避开 8080 与 55432**；Vite 用 `--strictPort`；
 *   收尾 kill 进程组并用 `lsof` 复查端口确实没人监听。
 * - `LING_DATA_DIR` 指临时目录，不读仓库 `.data/`（那里有真实根密钥）。
 * - **8080 拦截**：`BASE_URL` 显式给出且命中 8080 时**硬失败**（exit 2）并打印可照做的
 *   指引，不静默跑。理由：8080 是共享的开发端口，本机若正跑着开发实例，这个脚本的
 *   写操作会**直接写进那个真库**且没有任何提示。用的是与 `dashboard_browser.mjs:78-84`、
 *   `update_browser.mjs:81` 同一套 `failConfig`；**默认值也再不是 8080**。
 * - 环境变量：BASE_URL（可选；给了就复用外部实例）、LING_USER / LING_PASS（默认
 *   `ling` / `ling-dev-password`，与自起栈的引导管理员一致）、SHOTS_DIR（默认临时目录）、
 *   CHROME_PATH、LING_PGPORT（默认 55432）、E2E_DB_NAME、KEEP_SERVERS=1。
 * - **前置依赖**：playwright 装在 `clients/web-console`（devDependency），仓库根没有
 *   `node_modules`。干净检出先跑一次 `pnpm -C clients/web-console install`，否则解析不到
 *   playwright（解析顺序与报错见 `lib/playwright.mjs`）。后端 API 还要求仓库 `.venv`。
 */
import { spawn, spawnSync, execFileSync } from 'node:child_process';
import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import {
  createIsolatedDatabase,
  dropOwnedDatabase,
  makeRunId,
  onTermination,
  resolveShotsDir,
} from './lib/isolation.mjs';
import { loadChromium } from './lib/playwright.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(HERE, '..', '..');
const RUN_ID = makeRunId();
const HOST_ENV_SENTINELS = Object.freeze({
  LING_QQBOT_APP_ID: `w0-host-app-sentinel-${RUN_ID}`,
  LING_QQBOT_CLIENT_SECRET: `w0-host-secret-sentinel-${RUN_ID}`,
});
const HOST_ENV_FOR_CHILD = Object.freeze({ ...process.env, ...HOST_ENV_SENTINELS });
const PG_PORT = Number(process.env.LING_PGPORT || 55432);
const PYTHON = path.join(REPO_ROOT, '.venv', 'bin', 'python');
/** 共享 / 保留端口：既不能当 BASE_URL，也不能当本次自起服务的端口。 */
const FORBIDDEN_PORTS = new Set([8080, PG_PORT]);

/* ------------------------------------------------------------ 配置闸门 */

/** 照抄 `dashboard_browser.mjs:78-84`：配置不对就硬失败，绝不带着错配置往下跑。 */
function failConfig(message) {
  console.error(`配置错误：${message}`);
  console.error('用法：node tests/e2e/w0_browser.mjs                                # 自起隔离栈（默认）');
  console.error('      BASE_URL=http://127.0.0.1:<隔离端口> node tests/e2e/w0_browser.mjs  # 复用外部实例');
  process.exit(2);
}

const RAW_BASE = process.env.BASE_URL;
/** 实际访问的前端地址：复用外部实例时来自 BASE_URL；自起时由 `bootIsolatedStack()` 填。 */
let BASE_URL = null;

if (RAW_BASE) {
  let parsed;
  try {
    parsed = new URL(RAW_BASE);
  } catch {
    failConfig(`BASE_URL 不是合法 URL：${RAW_BASE}`);
  }
  if (!['127.0.0.1', 'localhost', '[::1]', '::1'].includes(parsed.hostname)) {
    failConfig(`BASE_URL 必须指向本机隔离实例，收到 ${parsed.hostname}`);
  }
  const port = parsed.port ? Number(parsed.port) : parsed.protocol === 'https:' ? 443 : 80;
  if (port === 8080) {
    failConfig(
      'BASE_URL 不能是共享的 8080：那上面若有开发实例，本脚本的登录/发消息/建会话' +
        '会直接写进它的真库，且没有任何提示。请去掉 BASE_URL 让脚本自起隔离栈' +
        '（默认做法），或显式指向一个随机高位端口（例如 47901）。',
    );
  }
  if (!Number.isInteger(port) || port <= 0) failConfig(`BASE_URL 端口不合法：${RAW_BASE}`);
  BASE_URL = RAW_BASE;
}

// 先等就绪再开跑。
// 不等的话，服务刚重启时会出"假失败"：登录拿到 200、紧接着的
// PUT /v1/settings/draft 却 401（cookie 尚未生效/进程还在初始化），
// 失败注入发不出去 → 重试按钮永远不出现 → 超时。
// 这种失败看起来像产品缺陷，实际是测试竞态，浪费排查时间。
async function waitReady(timeoutMs = 60000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const r = await fetch(`${BASE_URL}/readyz`);
      if (r.ok) return true;
    } catch {
      /* 还没起来 */
    }
    await new Promise((r) => setTimeout(r, 500));
  }
  return false;
}
// playwright 解析放在 lib/playwright.mjs：`clients/web-console` → 仓库根 node_modules
// → 直连 import，三者都失败时给可照做的修复命令（exit 2），而不是裸的
// ERR_MODULE_NOT_FOUND。原来这里是裸 `import { chromium } from 'playwright'`，
// 干净检出（无仓库根 node_modules）照 README 跑就 exit 1。
const { chromium, origin: PLAYWRIGHT_ORIGIN } = await loadChromium();
const EXECUTABLE = process.env.CHROME_PATH || undefined;
const USER = process.env.LING_USER || 'ling';
const PASS = process.env.LING_PASS || 'ling-dev-password';
// 截图默认写临时目录：不默认往仓库的 shots/ 里写，免得覆盖别人的证据。
const SHOTS_INFO = resolveShotsDir('w0', RUN_ID);
const SHOTS = SHOTS_INFO.dir;
fs.mkdirSync(SHOTS, { recursive: true });
console.log(
  `截图 / 日志目录：${SHOTS}` +
    (SHOTS_INFO.fromEnv ? '（SHOTS_DIR 显式指定）' : '（未设 SHOTS_DIR，默认临时目录，不写仓库）'),
);

/* --------------------------------------------------------- 隔离栈（默认路径） */

/**
 * 为什么本脚本要自起栈，而不是「有 BASE_URL 就行」：
 * 它做的是**写操作**（登录、发消息、建会话、发布配置）。让「写哪儿」取决于一个
 * 环境变量，就等于让一次误配把测试数据写进别人的库。自起栈把「写」的对象变成
 * 本次运行亲手 CREATE 的那个库——这时才谈得上「跑完能自己删干净」。
 *
 * 复用外部实例（显式 BASE_URL）仍然保留：CI 里已有栈、或调试别人的实例时需要它。
 * 那条路径的残余风险写在脚本头部与 README（本次库无法自证，只能靠调用方保证）。
 */
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

async function waitUntil(fn, label, timeout = 20_000, interval = 150) {
  const deadline = Date.now() + timeout;
  let last = null;
  while (Date.now() < deadline) {
    try {
      last = await fn();
      if (last) return last;
    } catch (error) {
      last = error;
    }
    await sleep(interval);
  }
  throw new Error(
    `等待超时：${label}（最后结果：${last instanceof Error ? last.message : String(last)}）`,
  );
}

/** 随机高位端口：**显式**避开 8080 / 55432，而不是「碰巧没抽到」。 */
async function freePort() {
  for (let attempt = 0; attempt < 12; attempt += 1) {
    const port = await new Promise((resolve, reject) => {
      const server = net.createServer();
      server.unref();
      server.on('error', reject);
      server.listen(0, '127.0.0.1', () => {
        const address = server.address();
        server.close(() => resolve(address.port));
      });
    });
    if (port >= 20_000 && !FORBIDDEN_PORTS.has(port)) return port;
  }
  throw new Error('无法找到可用的高位端口（连续 12 次都落在受限区间）');
}

function listeningOn(port) {
  try {
    return execFileSync('lsof', ['-nP', `-iTCP:${port}`, '-sTCP:LISTEN'], { encoding: 'utf8' }).trim();
  } catch (error) {
    if (error.status === 1) return '';
    throw error;
  }
}

function startProcess(label, command, args, options) {
  const fd = fs.openSync(options.logPath, 'a');
  const child = spawn(command, args, {
    cwd: options.cwd,
    env: options.env,
    detached: true,
    stdio: ['ignore', fd, fd],
  });
  fs.closeSync(fd);
  child.__label = label;
  child.on('exit', (code, signal) => {
    // 0 = 正常退出；143 = 被本脚本自己 SIGTERM 收掉。两者都不算失败。
    const normal = code === null || code === 0 || code === 143;
    if (!normal) console.error(`[${label}] 进程退出 code=${code} signal=${signal}，日志：${options.logPath}`);
  });
  return child;
}

async function stopProcess(child, label) {
  if (!child || child.exitCode !== null) return;
  try {
    process.kill(-child.pid, 'SIGTERM');
  } catch {
    try {
      child.kill('SIGTERM');
    } catch {
      /* 已经没了 */
    }
  }
  const exited = await Promise.race([
    new Promise((resolve) => child.once('exit', () => resolve(true))),
    sleep(6_000).then(() => false),
  ]);
  if (!exited) {
    try {
      process.kill(-child.pid, 'SIGKILL');
    } catch {
      /* 已经没了 */
    }
    console.log(`[${label}] 未在 6s 内退出，已 SIGKILL`);
  }
}

async function httpStatus(url) {
  try {
    const response = await fetch(url);
    return response.status;
  } catch {
    return 0;
  }
}

/** 本次运行自建的库名；**只有它**会被 DROP（边界见 lib/isolation.mjs）。 */
let DB_NAME = null;
const servers = [];
let apiBase = null;
let webPort = null;
let apiPort = null;
let tmpRoot = null;
let serviceEnv = null;
/** 复用外部实例时，本脚本不拥有它，收尾时也不能杀它。 */
let ownsStack = false;

function childEnvironment(overrides = {}) {
  const inherited = Object.fromEntries(
    Object.entries(HOST_ENV_FOR_CHILD).filter(([key]) => !key.startsWith('LING_')),
  );
  const env = { ...inherited, ...overrides };
  assert(
    env.LING_QQBOT_APP_ID !== HOST_ENV_SENTINELS.LING_QQBOT_APP_ID &&
      env.LING_QQBOT_CLIENT_SECRET !== HOST_ENV_SENTINELS.LING_QQBOT_CLIENT_SECRET,
    '隔离子进程环境泄漏了宿主 LING_* 配置',
  );
  return env;
}

async function bootIsolatedStack() {
  // 1) 库：先 CREATE，被占用就换名；只删本次自己建的。
  const created = createIsolatedDatabase({
    tag: 'w0',
    pgPort: PG_PORT,
    python: PYTHON,
    repoRoot: REPO_ROOT,
    runId: RUN_ID,
  });
  DB_NAME = created.name;
  // Ownership begins when the database is created, not after every service is ready.
  // A later startup failure must still clean up the processes and database already owned.
  ownsStack = true;

  // 2) API：真 PostgreSQL + 临时数据目录（不读仓库 .data/ 里的真实根密钥）。
  apiPort = await freePort();
  tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'ling-w0-e2e-'));
  const dataDir = path.join(tmpRoot, 'data');
  fs.mkdirSync(dataDir, { recursive: true });
  const apiLog = path.join(SHOTS, 'api.log');
  fs.writeFileSync(apiLog, '');
  serviceEnv = childEnvironment({
    LING_ENV: 'dev',
    LING_HOST: '127.0.0.1',
    LING_PORT: String(apiPort),
    LING_DATABASE_URL: `postgresql+asyncpg://ling@127.0.0.1:${PG_PORT}/${DB_NAME}`,
    LING_BOOTSTRAP_ADMIN: USER,
    LING_BOOTSTRAP_ADMIN_PASSWORD: PASS,
    // 显式给口令 → must_change_password=false，不会撞上「首次登录必须先改密」的闸。
    LING_TEST_MODE: '1',
    LING_DATA_DIR: dataDir,
    LING_COOKIE_NAME: 'w0_e2e_sid',
    LING_ONEBOT_WS_PORT: '',
    LING_QQ_ENABLED: '0',
    LING_QQBOT_ENABLED: '0',
    LING_UPDATE_ENABLED: '0',
    LING_ACCESS_MODE: 'off',
    LING_USER_TIMEZONE: 'Asia/Shanghai',
    // 前端由 Vite dev 提供（它负责 /v1、/healthz、/readyz 代理）。
    LING_WEB_DIST: '',
  });
  const apiChild = startProcess('api', PYTHON, ['-m', 'ling'], {
    cwd: REPO_ROOT,
    env: serviceEnv,
    logPath: apiLog,
  });
  servers.push({ child: apiChild, label: `api:${apiPort}` });
  apiBase = `http://127.0.0.1:${apiPort}`;

  await waitUntil(
    async () => (await httpStatus(`${apiBase}/healthz`)) === 200,
    `API ${apiBase}/healthz 就绪（日志 ${apiLog}）`,
    60_000,
  );
  const ready = await httpStatus(`${apiBase}/readyz`);
  assert(ready === 200, `API 就绪检查失败（HTTP ${ready}）：见 ${apiLog}`);

  // 3) 前端：Vite dev，随机高位端口 + --strictPort（被占用就失败，不偷偷换端口）。
  webPort = await freePort();
  const webLog = path.join(SHOTS, 'vite.log');
  fs.writeFileSync(webLog, '');
  const viteBin = path.join(REPO_ROOT, 'clients', 'web-console', 'node_modules', 'vite', 'bin', 'vite.js');
  const webChild = startProcess(
    'web',
    process.execPath,
    [viteBin, '--port', String(webPort), '--strictPort', '--host', '127.0.0.1'],
    {
      cwd: path.join(REPO_ROOT, 'clients', 'web-console'),
      env: childEnvironment({ LING_API_TARGET: apiBase }),
      logPath: webLog,
    },
  );
  servers.push({ child: webChild, label: `web:${webPort}` });
  BASE_URL = `http://127.0.0.1:${webPort}`;

  await waitUntil(
    async () => (await httpStatus(`${BASE_URL}/`)) === 200,
    `前端 ${BASE_URL} 就绪（日志 ${webLog}）`,
    60_000,
  );

  console.log(
    `隔离栈：库 ${DB_NAME}@127.0.0.1:${PG_PORT} · API ${apiBase} · 前端 ${BASE_URL}` +
      `（跑完 kill 进程组 + 只删这个库）`,
  );
}

async function startIsolatedWorker() {
  assert(ownsStack && serviceEnv, '只有自建隔离栈才能启动 W0 worker');
  const workerLog = path.join(SHOTS, 'worker.log');
  fs.writeFileSync(workerLog, '');
  const child = startProcess('worker', PYTHON, ['-m', 'ling.worker'], {
    cwd: REPO_ROOT,
    env: serviceEnv,
    logPath: workerLog,
  });
  servers.push({ child, label: 'worker' });
  await waitUntil(
    () =>
      child.exitCode === null &&
      child.signalCode === null &&
      fs.readFileSync(workerLog, 'utf8').includes('worker 启动 env='),
    `隔离 worker 启动（日志 ${workerLog}）`,
    60_000,
    250,
  );
  record('日程：独立 worker 在隔离配置下启动', true);
}

/* ---------------------------------------------------------- 收尾（幂等 + 单飞） */

const cleanupState = { done: false, portsClean: true, dbDropped: false, dbError: null };
/** 收尾只跑一次；**后来者等这一次跑完**，而不是拿一个「已经开始但没结束」的结果就走。 */
let cleanupPromise = null;
/** 收到 SIGINT/SIGTERM 时的信号名；决定最终退出码（130 / 143）。 */
let interruptedSignal = null;

/**
 * 收尾顺序：kill 服务进程组 → `lsof` 复查端口 → 只删本次自建的库。
 * 先 kill 再删库：DROP 只对本次 `CREATE DATABASE` 亲手建的名字执行，与进程无关，
 * 但残留连接会让 DROP 需要 `WITH (FORCE)`；先把写库的进程停掉更干净。
 *
 * **必须单飞**（TASK141 实测踩过）：原来的写法是「`done` 标记一置就立刻返回」，
 * 于是 Ctrl-C / SIGTERM 时会出现两个调用者——信号处理器在杀进程、主流程的
 * `finally` 拿到的却是「已 done」的空结果，然后主流程继续往下走并 `process.exit()`，
 * **把还在 await 的收尾直接切断**。留下的现场是：API 进程还活着、自建库还在
 * `pg_database` 里，而脚本已经打印了「退出码 1」。所以这里改成返回同一个 Promise：
 * 谁先到谁真正执行，后来者等它结束。
 */
function cleanupResources() {
  if (cleanupPromise) return cleanupPromise;
  cleanupPromise = (async () => {
    cleanupState.done = true;

    if (!ownsStack) {
      // 复用外部实例：本脚本没有它的所有权，不杀、不删，只把这件事说清楚。
      cleanupState.dbDropped = true;
      return cleanupState;
    }

    if (process.env.KEEP_SERVERS === '1') {
      console.log(
        `KEEP_SERVERS=1：API ${apiBase} / 前端 ${BASE_URL} 保留` +
          (DB_NAME ? `、测试库 ${DB_NAME}（调试完请手动删）` : ''),
      );
      return cleanupState;
    }

    for (const server of servers.reverse()) {
      await stopProcess(server.child, server.label);
    }
    for (const port of [apiPort, webPort]) {
      if (!port) continue;
      const still = listeningOn(port);
      if (still) {
        console.error(`端口 ${port} 仍在监听：\n${still}`);
        cleanupState.portsClean = false;
      } else {
        console.log(`端口 ${port} 已释放`);
      }
    }

    if (DB_NAME) {
      try {
        dropOwnedDatabase({ name: DB_NAME, pgPort: PG_PORT, python: PYTHON, repoRoot: REPO_ROOT });
        cleanupState.dbDropped = true;
      } catch (error) {
        cleanupState.dbError = error?.message || String(error);
        console.error(`\nFAIL  清理本次测试库失败：${cleanupState.dbError}`);
      }
    } else {
      cleanupState.dbDropped = true;
    }
    return cleanupState;
  })();
  return cleanupPromise;
}

onTermination(async (signal) => {
  // 记下信号：主流程的 finally 与这里**共用同一个收尾 Promise**，两边都等它跑完，
  // 并且都用同一个退出码（130 / 143）。否则会出现「收尾其实成功了，但主流程先
  // 打印退出码 1」这种自相矛盾的输出——实测踩过。
  interruptedSignal = signal;
  await cleanupResources();
});

const results = [];
function record(name, ok, detail = '') {
  results.push({ name, ok, detail });
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail ? ' — ' + detail : ''}`);
}

/**
 * 因**环境**原因无法验证的项（例如模型供应商此刻不可用）。
 *
 * 与 PASS 分开记：既不能算通过（那是假绿），也不该算失败（界面没坏）。
 * 汇总里单列出来，谁看都知道"这条没验成，原因是环境"。
 */
function skip(name, why) {
  results.push({ name, ok: null, detail: why });
  console.log(`SKIP  ${name} — ${why}`);
}
async function shot(page, name) {
  const file = path.join(SHOTS, `${name}.png`);
  await page.screenshot({ path: file, fullPage: false });
  return file;
}

async function login(page) {
  await page.goto(BASE_URL, { waitUntil: 'domcontentloaded' });
  // 等**界面就绪**，不用固定延时。
  // 实测：解析 285KB JS + React 挂载约 2.1s，固定等 600ms 会错过登录框，
  // 于是后续 fill 全部落空、`hasComposer` 为 0 → "手机：登录成功" 假失败。
  // 固定延时在不同视口/设备像素比下本来就会漂。
  await page
    .waitForFunction(
      () =>
        !!document.querySelector('input[type="password"]') ||
        !!document.querySelector('textarea'),
      { timeout: 20000 },
    )
    .catch(() => {});
  await page.waitForTimeout(200);
  const pwd = page.locator('input[type="password"]').first();
  if (await pwd.count() && await pwd.isVisible().catch(() => false)) {
    await page.locator('input[name="username"], input').first().fill(USER);
    await pwd.fill(PASS);
    await page.locator('button[type="submit"]').first().click();
    // 等登录完成：密码框消失 或 输入框出现
    await page.waitForFunction(
      () => !document.querySelector('input[type="password"]'),
      { timeout: 15000 },
    ).catch(() => {});
    await page.waitForTimeout(800);
  }

  // 登录后默认落到「总览」（她此刻怎样），而这一组用例测的是聊天链路，
  // 所以显式进聊天页。
  //
  // **用应用内导航（点 ling 标识），不要 page.goto**：goto 会整页重载，
  // SPA 里已加载的会话列表全丢，composer 要等重新拉完才可用——实测
  // 发送按钮 30 秒都点不到。点链接则只切路由。
  // **不能用"有没有 textarea"判断是否在聊天页**：总览页上聊天组件仍挂在
  // DOM 里（实测 3 个 textarea），判断会永远为假，于是停在不带发送按钮的
  // 总览页，后续点击超时。用发送按钮本身作为信号。
  if ((await page.locator('button[aria-label="发送消息"]').count()) === 0) {
    const brand = page.locator('[data-testid="brand-home"]').first();
    if (await brand.count()) await brand.click();
    await page
      .waitForFunction(() => !!document.querySelector('textarea'), { timeout: 20000 })
      .catch(() => {});
    // 等发送按钮真的可点（会话就绪之前它是 disabled）
    await page
      .waitForSelector('button[aria-label="发送消息"]:not([disabled])', { timeout: 20000 })
      .catch(() => {});
    await page.waitForTimeout(400);
  }

  const stillLogin = await page.locator('input[type="password"]').count();
  const hasComposer = await page.locator('textarea').count();
  return stillLogin === 0 && hasComposer > 0;
}

/**
 * 等待服务端空闲（没有进行中的轮次）。
 *
 * fake provider 很快，真实模型可能要几十秒；脚本不能假设固定时长。
 */
async function waitUntilIdle(page, sessionId, { timeout = 180000 } = {}) {
  const started = Date.now();
  while (Date.now() - started < timeout) {
    const active = await page.evaluate(async (sid) => {
      const r = await fetch(`/v1/sessions/${sid}/messages`, { credentials: 'same-origin' });
      if (!r.ok) return null;
      return (await r.json()).active_turn;
    }, sessionId);
    if (!active) return true;
    await page.waitForTimeout(1000);
  }
  return false;
}

/** 取当前会话 id（从 URL 或接口）。 */
async function currentSessionId(page) {
  const fromUrl = await page.evaluate(() => {
    const m = location.pathname.match(/\/s\/([^/?]+)/);
    return m ? m[1] : null;
  });
  if (fromUrl) return fromUrl;
  return page.evaluate(async () => {
    const r = await fetch('/v1/sessions', { credentials: 'same-origin' });
    if (!r.ok) return null;
    const d = await r.json();
    return d.sessions?.[0]?.session_id ?? null;
  });
}

/** 打开会话侧栏（窄屏默认隐藏，需要点菜单按钮）。 */
async function openSidebar(page) {
  const menu = page.locator('button[aria-label="打开会话列表"]').first();
  if (await menu.count() && await menu.isVisible().catch(() => false)) {
    await menu.click();
    await page.waitForTimeout(500);
  }
}

async function composer(page) {
  return page.locator('textarea[aria-label="消息输入框"], textarea').first();
}

async function sendMessage(page, text) {
  const box = await composer(page);
  await box.waitFor({ state: 'visible', timeout: 15000 });
  await box.click();
  await box.fill(text);
  await page.locator('button[aria-label="发送消息"]').first().click();
}

/** 等待流式结束：读取消息区最后一个角色气泡的文本稳定下来。 */
async function waitForReply(page, { timeout = 30000 } = {}) {
  const start = Date.now();
  let last = '';
  let stableCount = 0;
  while (Date.now() - start < timeout) {
    const text = await page.evaluate(() => {
      const nodes = Array.from(document.querySelectorAll('[data-role="actor"], .message.actor, .msg-actor'));
      return nodes.length ? nodes[nodes.length - 1].textContent || '' : '';
    });
    // **空气泡不算"稳定"**。角色气泡在第一个 token 到达前是空的，
    // 原来的写法会把空字符串判成"连续稳定 3 次"直接返回，于是
    // "收到回复"这条用例偶发拿到长度 0（实测出现 1/20 的概率）。
    // 空的时候继续等，把稳定判定的预算留给真正有内容的时候。
    if (!text) {
      last = '';
      stableCount = 0;
      await page.waitForTimeout(250);
      continue;
    }
    if (text === last) {
      stableCount += 1;
      if (stableCount >= 3) return text;
    } else {
      stableCount = 0;
    }
    last = text;
    await page.waitForTimeout(250);
  }
  return last;
}

/**
 * 从**服务端**取最后一条角色消息的正文。
 *
 * 为什么不只看 DOM：流式过程中气泡里会先出现「正在回应…」占位符，
 * `waitForReply` 会把这个占位符当成回复返回——于是用例"通过"，
 * 但通过的是占位符不是回复（实测抓到过长度 14 的假通过）。
 * 轮次结束后以服务端落库的文本为准，断言的才是真的。
 */
async function lastActorText(page, sessionId) {
  return page.evaluate(async (sid) => {
    const r = await fetch(`/v1/sessions/${sid}/messages`, { credentials: 'same-origin' });
    if (!r.ok) return '';
    const data = await r.json();
    const actors = (data.messages || []).filter((m) => m.role === 'actor');
    return actors.length ? actors[actors.length - 1].text || '' : '';
  }, sessionId);
}

/**
 * 按**内容**去服务端找承载这条消息的会话，并等它产生角色回复。
 *
 * 为什么不用 URL 里的 sessionId：移动端发送前停在总览，发送瞬间会新建
 * 会话并跳转；读 URL 的时机稍早就会拿到"空会话"，于是永远读到 0 条消息
 * （实测就这么假失败过）。以服务端数据为准，时序问题就不存在了。
 */
async function waitForReplyByText(page, sentText, { timeout = 60000 } = {}) {
  const start = Date.now();
  while (Date.now() - start < timeout) {
    const found = await page.evaluate(async (needle) => {
      const r = await fetch('/v1/sessions', { credentials: 'same-origin' });
      if (!r.ok) return null;
      const list = (await r.json()).sessions || [];
      for (const s of list.slice(0, 5)) {
        const mr = await fetch(`/v1/sessions/${s.session_id}/messages`, {
          credentials: 'same-origin',
        });
        if (!mr.ok) continue;
        const msgs = (await mr.json()).messages || [];
        if (!msgs.some((m) => m.role === 'user' && (m.text || '').includes(needle))) continue;
        const actors = msgs.filter((m) => m.role === 'actor');
        return {
          sessionId: s.session_id,
          actorCount: actors.length,
          last: actors.length ? actors[actors.length - 1].text || '' : '',
          total: msgs.length,
        };
      }
      return null;
    }, sentText);
    if (found && found.last.length > 0) return found;
    await page.waitForTimeout(1000);
  }
  return null;
}

async function runDesktop(browser) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  const consoleErrors = [];
  // 未登录时前端会探测 /v1/auth/me 并收到 401，这是预期行为，不计为前端异常
  const isExpectedAuthProbe = (text) => /401 \(Unauthorized\)/.test(text);
  page.on('console', (m) => {
    if (m.type() === 'error' && !isExpectedAuthProbe(m.text())) consoleErrors.push(m.text());
  });
  page.on('pageerror', (e) => consoleErrors.push(String(e)));

  const loggedIn = await login(page);
  record('桌面：登录成功', loggedIn);
  await shot(page, 'desktop-01-chat');

  // 测试模式断言只在 fake provider 下有意义：
  // - test_mode=true 时必须显示横幅（不能把假回复当模型能力）
  // - test_mode=false 时必须不显示（真实模型不应被标成测试）
  const mode = await page.evaluate(async () => {
    const r = await fetch('/v1/auth/me', { credentials: 'same-origin' });
    if (!r.ok) return null;
    return (await r.json()).test_mode;
  });
  // 必须按横幅元素判断：历史消息里可能残留 fake 时代的"测试模式"字样
  const bannerVisible = await page.evaluate(() => {
    const el = document.querySelector('.test-banner, [role="status"]');
    if (!el) return false;
    return (el.textContent || '').includes('测试模式');
  });
  if (mode === true) {
    record('桌面：测试模式横幅可见', bannerVisible);
  } else {
    record('桌面：真实模式不显示测试横幅', bannerVisible === false, `test_mode=${mode}`);
  }

  // 1) 发送 + 流式
  await sendMessage(page, '你好，我想试试流式回复');
  await page.waitForTimeout(400);
  const mid = await page.textContent('body');
  const streamingVisible = /生成中|正在输入|停止/.test(mid || '');
  record('桌面：发送后进入生成状态', streamingVisible);
  const reply = await waitForReply(page);
  // 与手机那条同一标准：「她不回」是用户自己设的偏好（休息/忙时不接话），
  // 但要**说清原因**，且不能留空气泡。没回也没原因才是故障。
  const deskSilence = await page.locator('[data-testid="silence-reason"]').count() > 0;
  const deskText = (await page.textContent('body')) || '';
  if (reply.length > 5) {
    record('桌面：收到逐段流式回复', true, `长度 ${reply.length}`);
  } else if (deskSilence) {
    record('桌面：不回时给出了原因', true, (deskText.match(/她没回：[^\n]{0,24}/) || [''])[0]);
    record('桌面：静默不留空气泡', !/（无内容）/.test(deskText));
  } else {
    record('桌面：收到逐段流式回复', false, `长度 ${reply.length}；也没有静默原因`);
  }
  if (mode === true) {
    record('桌面：回复带测试模式标记', /测试模式/.test(reply));
  } else {
    record('桌面：真实模型回复不带 fake 标记', !/测试模式·确定性/.test(reply));
  }
  await shot(page, 'desktop-02-reply');

  // 2) 刷新后历史仍在
  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(1500);
  const afterReload = await page.textContent('body');
  record('桌面：刷新后历史恢复', /你好，我想试试流式回复/.test(afterReload || ''));
  await shot(page, 'desktop-03-reload');

  // 3) 停止生成（先确保上一轮已结束，否则会与停止冲突）
  const sidForStop = await currentSessionId(page);
  if (sidForStop) await waitUntilIdle(page, sidForStop);
  await sendMessage(page, '讲一个很长的故事吧，越长越好');
  await page.waitForTimeout(900);
  const stopBtn = page.locator('button:has-text("停止")').first();
  const canStop = await stopBtn.count() > 0 && await stopBtn.isVisible().catch(() => false);
  record('桌面：生成中可见停止按钮', canStop);
  if (canStop) {
    await stopBtn.click();
    // 轮询到"已停止/已完成"出现，而不是固定等待：
    // 真实模型可能已经跑完（显示已完成），也可能走 5 秒兜底（显示已停止），
    // 固定时长要么太短要么错过观察窗口。
    let settled = '';
    let stillGenerating = true;
    for (let i = 0; i < 16; i += 1) {
      await page.waitForTimeout(600);
      const actorText = await page.evaluate(() => {
        const els = Array.from(document.querySelectorAll('[data-role="actor"]'));
        const last = els[els.length - 1];
        return last ? (last.textContent || '') : '';
      });
      const placeholder =
        (await page.locator('.composer__input').getAttribute('placeholder')) || '';
      stillGenerating = /正在回应|生成中/.test(placeholder);
      if (!stillGenerating && /已完成|已停止|继续这一轮/.test(actorText)) {
        settled = actorText.slice(-40);
        break;
      }
    }
    record(
      '桌面：停止后离开生成状态',
      !stillGenerating && settled !== '',
      stillGenerating ? '仍在生成' : `已收敛：${settled}`,
    );
  }
  await shot(page, 'desktop-04-stopped');

  // 4) 会话切换
  const sidForSwitch = await currentSessionId(page);
  if (sidForSwitch) await waitUntilIdle(page, sidForSwitch);
  await openSidebar(page);
  const newChatBtn = page.locator('[data-testid="new-session"], button:has-text("新建对话")').first();
  const canNew = await newChatBtn.count() > 0;
  if (canNew) {
    await newChatBtn.click();
    await page.waitForTimeout(1500);
    // 只看消息区：侧栏会列出历史会话标题，不能拿整页文本判断
    const fresh = await page.evaluate(() => {
      const area = document.querySelector('.messages, [aria-label="对话"]');
      return area ? area.textContent || '' : '';
    });
    const hasBubbles = await page.evaluate(
      () => document.querySelectorAll('[data-role="user"], [data-role="actor"]').length,
    );
    record('桌面：新建会话后是空白对话', hasBubbles === 0, `剩余气泡 ${hasBubbles}`);
    await shot(page, 'desktop-05-new-session');
  } else {
    record('桌面：新建会话按钮存在', false, '未找到新对话按钮');
  }

  record('桌面：无未捕获的前端异常', consoleErrors.length === 0, consoleErrors.slice(0, 2).join(' | '));
  await context.close();
}

async function runMobile(browser) {
  const context = await browser.newContext({
    viewport: { width: 375, height: 667 },
    isMobile: true,
    hasTouch: true,
    deviceScaleFactor: 2,
  });
  const page = await context.newPage();
  const loggedIn = await login(page);
  record('手机：登录成功', loggedIn);
  await shot(page, 'mobile-01-chat');

  const sidMobile = await currentSessionId(page);
  if (sidMobile) await waitUntilIdle(page, sidMobile);
  const mobileText = '手机上也要能聊天';
  await sendMessage(page, mobileText);
  // 以服务端为准：按消息内容找到承载它的会话，再等角色回复出现。
  // 不依赖 URL 或 DOM 的时序（移动端发送会新建会话并跳转，读早一步就空）。
  const hit = await waitForReplyByText(page, mobileText);
  const sidAfter = hit ? hit.sessionId : null;
  let reply = hit ? hit.last : '';

  // 模型供应商偶发不可用（真实的 429/超时），真实用户会点重试。
  // 这里也重试一次，避免把"环境抖动"记成"界面坏了"——但**只重试一次**，
  // 重试还失败就如实判失败，不能把持续性故障赖过去。
  if (reply.length === 0) {
    const retryBtn = page.locator('button:has-text("重试")').first();
    if (await retryBtn.count()) {
      await retryBtn.click().catch(() => {});
      const again = await waitForReplyByText(page, mobileText);
      reply = again ? again.last : '';
    }
  }

  const diag = sidAfter
    ? await page.evaluate(async (sid) => {
        const r = await fetch(`/v1/sessions/${sid}/messages`, { credentials: 'same-origin' });
        const d = await r.json();
        const msgs = d.messages || [];
        return {
          total: msgs.length,
          last: msgs.length ? `${msgs[msgs.length - 1].role}/${msgs[msgs.length - 1].state}` : 'none',
          active: d.active_turn || null,
        };
      }, sidAfter)
    : { total: 0, last: 'no-session', active: null };
  const pageText = (await page.locator('body').textContent()) || '';
  const providerDown = /供应商不可用|model_unavailable/.test(pageText);
  // 「她不回」是**用户自己设定的偏好**（休息/忙时不接话），不是故障。
  // 但静默必须被解释：界面上要有「她没回：<原因>」那一行。所以这里
  // 不把静默直接算过——那样"消息被静默吞掉"这种真故障也会变绿。
  const silenceExplained = await page.locator('[data-testid="silence-reason"]').count() > 0;
  // 她选择不回时**不许留空气泡**：那会渲染成「（无内容）」，
  // 看起来像生成失败，和"她这次不想说"完全是两回事。
  record('手机：静默不留空气泡', !/（无内容）/.test(pageText));
  if (reply.length > 10) {
    record('手机：发送并收到回复', true, `长度 ${reply.length}`);
  } else if (silenceExplained) {
    record('手机：不回时给出了原因', true, (pageText.match(/她没回：[^\n]{0,24}/) || [''])[0]);
  } else if (providerDown) {
    skip('手机：发送并收到回复', '模型供应商不可用（环境问题，界面已给出可执行提示）');
  } else {
    record(
      '手机：发送并收到回复',
      false,
      `长度 ${reply.length}；服务端消息 ${diag.total} 条，最后一条 ${diag.last}，进行中 ${diag.active || '无'}；也没有静默原因`,
    );
  }
  await shot(page, 'mobile-02-reply');

  await openSidebar(page);
  const newBtnMobile = page.locator('[data-testid="new-session"]').first();
  const mobileCanNew = await newBtnMobile.count() > 0 && await newBtnMobile.isVisible().catch(() => false);
  record('手机：会话列表可打开且能新建', mobileCanNew);
  const scrim = page.locator('button[aria-label="关闭会话列表"]').first();
  if (await scrim.count()) { await scrim.click().catch(() => {}); await page.waitForTimeout(400); }

  // 输入区不被遮挡、可点击
  const box = await composer(page);
  const boxVisible = await box.isVisible().catch(() => false);
  const bbox = boxVisible ? await box.boundingBox() : null;
  const inViewport = bbox ? (bbox.y + bbox.height) <= 667 && bbox.y >= 0 : false;
  record('手机：输入框在视口内且可交互', boxVisible && inViewport,
    bbox ? `y=${Math.round(bbox.y)} h=${Math.round(bbox.height)}` : 'no bbox');

  // 横向不溢出
  const overflowX = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  record('手机：无横向溢出', overflowX <= 1, `overflowX=${overflowX}`);

  await context.close();
}

async function runFailureRetry(browser) {
  // 用一个"坏供应商"验证错误提示与重试：通过 API 发布失败配置，再在 UI 上操作。
  // 结束后必须恢复原配置：这个脚本可能跑在真实模型实例上，不能把它留在测试模式。
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  await login(page);

  const cookies = await context.cookies();
  const cookieHeader = cookies.map((c) => `${c.name}=${c.value}`).join('; ');
  const original = await fetch(`${BASE_URL}/v1/settings/config`, {
    headers: { Cookie: cookieHeader },
  }).then((r) => r.json());
  const restore = async () => {
    if (original && typeof original.revision === 'number') {
      await fetch(`${BASE_URL}/v1/settings/rollback`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Cookie: cookieHeader },
        body: JSON.stringify({ to_revision: original.revision }),
      }).catch(() => {});
    }
    // 校验：回滚目标本身可能是上次失败留下的污染版本
    // （绑到 broken 会让后续所有轮次撞熔断，表现为"整页都坏了"）。
    const now = await fetch(`${BASE_URL}/v1/settings/config`, {
      headers: { Cookie: cookieHeader },
    }).then((r) => r.json()).catch(() => null);
    const stillBroken = JSON.stringify(now || {}).includes('"provider_id":"broken"')
      && !JSON.stringify(now || {}).includes('"provider_id":"fake"');
    if (stillBroken || !now) {
      await fetch(`${BASE_URL}/v1/settings/draft`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', Cookie: cookieHeader },
        body: JSON.stringify({
          providers: [{ provider_id: 'fake', kind: 'fake', enabled: true }],
          profiles: [{ profile: 'dialogue.fast', provider_id: 'fake', model_id: 'deterministic' }],
          test_mode: true,
        }),
      }).catch(() => {});
      await fetch(`${BASE_URL}/v1/settings/publish`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Cookie: cookieHeader },
        body: JSON.stringify({}),
      }).catch(() => {});
    }
  };

  try {
  const draft = await fetch(`${BASE_URL}/v1/settings/draft`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', Cookie: cookieHeader },
    body: JSON.stringify({
      providers: [
        { provider_id: 'fake', kind: 'fake', enabled: true },
        { provider_id: 'broken', kind: 'fake', enabled: true, extra: { mode: 'failing' } },
      ],
      profiles: [{ profile: 'dialogue.fast', provider_id: 'broken', model_id: 'deterministic' }],
      test_mode: true,
    }),
  }).then((r) => r.json());
  await fetch(`${BASE_URL}/v1/settings/publish`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Cookie: cookieHeader },
    body: JSON.stringify({ revision: draft.revision }),
  });

  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(1200);
  await sendMessage(page, '这条应该失败');
  await page.waitForTimeout(3000);
  const body = await page.textContent('body');
  const hasError = /失败|错误|不可用|重试/.test(body || '');
  record('桌面：模型故障有可执行提示', hasError);
  await shot(page, 'desktop-06-failure');

  const retryBtn = page.locator('button:has-text("重试")').first();
  const hasRetry = await retryBtn.count() > 0 && await retryBtn.isVisible().catch(() => false);
  record('桌面：失败后可见重试按钮', hasRetry);

  // 恢复良好配置后重试
  const draft2 = await fetch(`${BASE_URL}/v1/settings/draft`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', Cookie: cookieHeader },
    body: JSON.stringify({
      profiles: [{ profile: 'dialogue.fast', provider_id: 'fake', model_id: 'deterministic' }],
    }),
  }).then((r) => r.json());
  await fetch(`${BASE_URL}/v1/settings/publish`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Cookie: cookieHeader },
    body: JSON.stringify({ revision: draft2.revision }),
  });

  if (hasRetry) {
    // 熔断器在连续失败后会冷却 20 秒（这是有意的保护：不反复打挂掉的供应商）。
    // 恢复配置后必须等冷却结束，否则重试会立刻被判"已熔断"。
    await page.waitForTimeout(21000);
    await retryBtn.click();
    const reply = await waitForReply(page, { timeout: 60000 });
    record('桌面：重试后收到正常回复', reply.length > 10, `长度 ${reply.length}`);
    await shot(page, 'desktop-07-retried');
  }
  } finally {
    // 必须在 finally 里：中途任何断言失败或异常都不能把实例留在熔断状态，
    // 否则后续跑批会集体假失败（实测踩过）。
    await restore();
    await context.close();
  }
}


/**
 * 总览页：登录后的首屏。
 *
 * 这一页之前完全没有 E2E 覆盖——登录辅助会直接跳到聊天，总览坏了也测不出来。
 * 它现在是默认落地页，必须锁住三个最容易坏的属性：
 * 页面能开、六块都在、**空态和故障态长得不一样**。
 */
async function runDashboard(browser) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  const consoleErrors = [];
  page.on('pageerror', (e) => consoleErrors.push(String(e)));

  const sections = {};
  page.on('response', async (response) => {
    if (new URL(response.url()).pathname !== '/v1/dashboard' || !response.ok()) return;
    const payload = await response.json().catch(() => null);
    if (payload?.sections) Object.assign(sections, payload.sections);
  });

  // **不能用 login() 辅助**：它为了让后续用例能操作聊天，会在登录后点
  // 标识跳进聊天页——落地页当场就看不到了。这里自己做一次干净登录。
  await page.goto(BASE_URL, { waitUntil: 'domcontentloaded' });
  await page
    .waitForFunction(() => !!document.querySelector('input[type="password"]'), { timeout: 20000 })
    .catch(() => {});
  await page.locator('input[name="username"], input').first().fill(USER);
  await page.locator('input[type="password"]').first().fill(PASS);
  await page.locator('button[type="submit"]').first().click();
  await page
    .waitForFunction(() => !document.querySelector('input[type="password"]'), { timeout: 15000 })
    .catch(() => {});
  await page.waitForTimeout(1200);
  record('总览：登录成功', (await page.locator('input[type="password"]').count()) === 0);

  // 登录后应当**落在总览**，而不是直接把聊天框推到人脸上。
  //
  // 断言必须发生在**任何兜底导航之前**。之前写成"不是总览就点进去，
  // 然后断言 URL 是总览"——那个断言永远为真，等于没测（负例验过：把登录
  // 落地页改回聊天，它照样 PASS）。
  const landedUrl = page.url();
  record('总览：这里是默认落地页', /\/dashboard/.test(landedUrl), landedUrl);

  // 兜底只为继续测其它项，不掩盖上面的失败
  if (!/\/dashboard/.test(page.url())) {
    const navBtn = page.locator('[data-testid="nav-dashboard"]').first();
    if (await navBtn.count()) await navBtn.click();
  }
  await page.waitForTimeout(1500);

  const body = (await page.textContent('body')) || '';
  const titles = [
    '此刻',
    '情绪',
    '可用性',
    '主动联系',
    '今天的安排',
    '最近记住的事',
    '近期生活',
    '关系',
    '渠道与模型',
  ];
  const missing = titles.filter((x) => !body.includes(x));
  record('总览：九块卡片都在', missing.length === 0, missing.join(','));

  const registered = page.getByTestId('dash-单独登记');
  const outline = page.getByTestId('dash-今天的安排');
  const agenda = sections.agenda;
  const plans = agenda?.data?.plans ?? [];
  const commitments = agenda?.data?.commitments ?? [];
  const appointments = agenda?.data?.appointments ?? [];
  const hasEntries = appointments.length || plans.length || commitments.length || agenda?.data?.goals?.length;
  record(
    '总览：日程始终可见，单独登记按实际内容显示，承诺不混入日程',
    Boolean(agenda) && await outline.isVisible() &&
      await registered.isVisible() === Boolean(hasEntries || agenda.status === 'unavailable') &&
      await registered.getByRole('list', { name: '已约定' }).isVisible() === Boolean(appointments.length) &&
      await registered.getByRole('list', { name: '承诺' }).isVisible() === Boolean(commitments.length) &&
      await registered.getByRole('list', { name: '单独登记的计划' }).isVisible() === Boolean(plans.length) &&
      await outline.getByRole('list', { name: '承诺' }).count() === 0,
  );

  // 同分钟的采集时间统一在页头标注。
  record('总览：标注了数据更新时间', /更新于\s*\d{1,2}:\d{2}/.test(body));

  // 空态必须是"确实没有"，不能和"读不到"混成一句
  const reported = [
    ['phone', '手机', '暂无查看记录'],
    ['affect', '情绪', '暂时没有状态记录'],
    ['intent_teaser', '未来意向', '未来 7 天暂无新打算'],
  ];
  for (const [key, label, emptyText] of reported) {
    const status = sections[key]?.status;
    const card = await page.getByTestId(`dash-${label}`).innerText();
    record(
      `总览：${label}空态与读取失败匹配实际响应`,
      Boolean(status) && card.includes('暂时读不到这块数据') === (status === 'unavailable') &&
        (status !== 'empty' || card.includes(emptyText)),
      status,
    );
  }

  // 常见故障：整页变成错误页
  record('总览：没有整页错误', !/读取失败|无法加载/i.test(body));

  // 顶栏 logo 能回到聊天（`brand-home`；`nav-chat` 只属于左导航「对话」项）
  const brand = page.locator('[data-testid="brand-home"]').first();
  if (await brand.count()) await brand.click();
  await page.waitForSelector('button[aria-label="发送消息"]:not([disabled])', { timeout: 15000 }).catch(() => {});
  record('总览：点标识能进聊天', (await page.locator('button[aria-label="发送消息"]').count()) > 0);

  record('总览：无未捕获的前端异常', consoleErrors.length === 0, consoleErrors[0] || '');
  await shot(page, 'dashboard-01-overview');
  await context.close();
}

async function runAccountPage(browser) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  await login(page);

  const rail = page.getByTestId('sidenav');
  await rail.getByTestId('nav-system').click();
  const settingsBtn = rail.getByTestId('nav-settings');
  await settingsBtn.click();
  await page.waitForTimeout(1000);

  const entry = page.locator('[data-testid="open-account"]').first();
  record('账号：设置中心里有入口', (await entry.count()) > 0);
  if ((await entry.count()) === 0) {
    await context.close();
    return;
  }
  await entry.click();
  await page.waitForTimeout(900);
  const body = (await page.textContent('body')) || '';
  record('账号：页面打开', /登录名|密码/.test(body));
  record('账号：说明改的是登录凭据', body.includes('不改她的人设'));

  // 没填当前密码时保存按钮必须是禁用的——这是"改名要验证是你"的前端一侧
  const saveName = page.locator('button[type="submit"]:has-text("保存登录名")').first();
  record('账号：未确认当前密码时不能提交', (await saveName.count()) > 0 && (await saveName.isDisabled()));

  await shot(page, 'account-01-page');
  await context.close();
}

function seedRelationshipAcceptanceData() {
  assert(ownsStack && DB_NAME, '关系验收数据只允许写入本脚本创建的隔离库');
  const seedPath = path.join(HERE, 'seed_relationship_acceptance.py');
  const result = spawnSync(PYTHON, [seedPath, '127.0.0.1', String(PG_PORT), DB_NAME], {
    cwd: REPO_ROOT,
    encoding: 'utf8',
    env: childEnvironment({ PYTHONPATH: path.join(REPO_ROOT, 'src') }),
  });
  if (result.status !== 0) {
    throw new Error(
      `关系验收数据注入失败（exit=${result.status}）：${result.stderr || result.stdout}`,
    );
  }
  console.log(result.stdout.trim());
}

async function runRelationshipAcceptance(browser) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  const loggedIn = await login(page);
  if (!loggedIn) {
    record('关系：隔离 PostgreSQL 中真实分页与合并/拆分', false, 'owner login failed');
    await context.close();
    return;
  }

  await page.locator('[data-testid="nav-relationships"]').click();
  await page.locator('[data-testid="subject-card"]').first().waitFor({ timeout: 15000 });
  const initial = await page.evaluate(async () => {
    const response = await fetch('/v1/accounts/subjects?limit=50&offset=0', {
      credentials: 'same-origin',
    });
    return { status: response.status, body: await response.json() };
  });
  const firstPageCount = await page.locator('[data-testid="subject-card"]').count();
  const total = initial.body?.total;
  record(
    '关系：真实浏览器/API/PostgreSQL 首屏仅加载 50 条',
    initial.status === 200 && firstPageCount === 50 && Number(total) >= 120,
    `status=${initial.status} rows=${firstPageCount} total=${total}`,
  );

  let loaded = firstPageCount;
  while (loaded < Number(total) && loaded < 500) {
    const button = page.getByTestId('load-more');
    if ((await button.count()) === 0) break;
    await button.click();
    const expected = Math.min(loaded + 50, Number(total));
    await page.waitForFunction(
      (count) => document.querySelectorAll('[data-testid="subject-card"]').length === count,
      expected,
      { timeout: 15000 },
    );
    loaded = expected;
  }
  const reachedEnd = (await page.getByTestId('no-more').count()) === 1;
  record(
    '关系：真实分页翻到底且总数一致',
    loaded === Number(total) && reachedEnd,
    `loaded=${loaded} total=${total}`,
  );

  const search = page.getByTestId('subjects-search');
  await search.fill('Acceptance merge');
  await search.press('Enter');
  await page.waitForFunction(
    () => document.querySelectorAll('[data-testid="subject-card"]').length === 2,
    undefined,
    { timeout: 15000 },
  );
  const source = page
    .locator('[data-testid="subject-card"]')
    .filter({ hasText: 'Acceptance merge source' });
  await source.getByTestId('merge-open').click();
  await page.getByTestId('merge-target').selectOption('e2e-merge-target');
  await page.getByTestId('merge-button').click();
  await page.getByTestId('identity-message').waitFor({ timeout: 15000 });
  const mergeMessage = await page.getByTestId('identity-message').innerText();
  const mergePersisted = mergeMessage.includes('数据没有搬动');

  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.locator('[data-testid="subject-card"]').first().waitFor({ timeout: 15000 });
  await page.getByTestId('subjects-search').fill('Acceptance merge source');
  await page.getByTestId('subjects-search').press('Enter');
  await page.waitForFunction(
    () => document.querySelectorAll('[data-testid="subject-card"]').length === 1,
    undefined,
    { timeout: 15000 },
  );
  const mergedSource = page.locator('[data-testid="subject-card"]').first();
  const persistedBadge = (await mergedSource.getByTestId('merged-badge').count()) === 1;
  await mergedSource.getByTestId('unmerge-button').click();
  await page.getByTestId('identity-message').waitFor({ timeout: 15000 });
  const unmergeMessage = await page.getByTestId('identity-message').innerText();
  const unmerged = unmergeMessage.includes('已拆开');
  record(
    '关系：真实 API 合并写入 PostgreSQL、刷新可见并能拆分',
    mergePersisted && persistedBadge && unmerged,
    `merge=${mergePersisted} reload=${persistedBadge} unmerge=${unmerged}`,
  );

  await page.getByTestId('subjects-search').fill('');
  await page.getByTestId('subjects-search').press('Enter');
  await page.waitForFunction(
    () => document.querySelectorAll('[data-testid="subject-card"]').length === 50,
    undefined,
    { timeout: 15000 },
  );
  await page.setViewportSize({ width: 375, height: 667 });
  const widths = await page.evaluate(() => ({
    viewport: window.innerWidth,
    document: document.documentElement.scrollWidth,
  }));
  record(
    '关系：真实数据列表在 375px 手机视口不横向溢出',
    widths.document <= widths.viewport,
    `document=${widths.document} viewport=${widths.viewport}`,
  );
  await shot(page, 'relationships-01-mobile');
  await context.close();
}

async function runMemberPermissionAcceptance(browser) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  await page.goto(BASE_URL, { waitUntil: 'domcontentloaded' });
  await page.locator('input[type="password"]').waitFor({ timeout: 15000 });
  await page.locator('input[name="username"], input').first().fill('acceptance-member');
  await page.locator('input[type="password"]').first().fill('e2e-member-test-password');
  await page.locator('button[type="submit"]').first().click();
  await page.waitForFunction(
    () => !document.querySelector('input[type="password"]'),
    undefined,
    { timeout: 15000 },
  );
  const result = await page.evaluate(async () => {
    const details = await fetch(
      '/v1/accounts/subjects/e2e-merge-target/details?section=interactions',
      { credentials: 'same-origin' },
    );
    const detailsBody = await details.json();
    const memories = await fetch(
      '/v1/accounts/subjects/e2e-merge-target/details?section=memories',
      { credentials: 'same-origin' },
    );
    const memoriesBody = await memories.json();
    const timeline = await fetch('/v1/life/timeline', { credentials: 'same-origin' });
    const timelineBody = await timeline.json();
    const outline = await fetch('/v1/life/outline-jobs', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        plan_day: timelineBody.plan_day,
        force: false,
        request_id: 'member-forbidden-e2e',
      }),
    });
    return {
      detailsStatus: details.status,
      access: detailsBody.access,
      items: detailsBody.items,
      memoriesStatus: memories.status,
      memoryAccess: memoriesBody.access,
      memories: memoriesBody.items,
      timelineStatus: timeline.status,
      outlineStatus: outline.status,
      outlineBody: await outline.json(),
    };
  });
  record(
    '关系：非主人查看他人互动只返回 restricted 空列表',
    result.detailsStatus === 200 && result.access === 'restricted' && result.items.length === 0,
    `status=${result.detailsStatus} access=${result.access} items=${result.items.length}`,
  );
  record(
    '关系：非主人读取他人私有记忆时不泄露哨兵正文',
    result.memoriesStatus === 200 &&
      result.memoryAccess === 'public' &&
      result.memories.length === 0 &&
      !JSON.stringify(result.memories).includes('Private acceptance sentinel'),
    `status=${result.memoriesStatus} access=${result.memoryAccess} items=${result.memories.length}`,
  );
  record(
    '日程：非主人不能触发手动生成',
    result.timelineStatus === 200 && result.outlineStatus === 403,
    `timeline=${result.timelineStatus} outline=${result.outlineStatus}`,
  );
  await context.close();
}

async function runConnectorRuntimeAcceptance(browser) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  const loggedIn = await login(page);
  if (!loggedIn) {
    record('连接器：真实 API 的密钥保存/清除与回滚', false, 'owner login failed');
    await context.close();
    return;
  }

  const result = await page.evaluate(
    async ({ occupiedPort, hostSentinels, runId }) => {
      async function request(path, { method = 'GET', body = null, generation = null } = {}) {
        const headers = {};
        if (body !== null) headers['Content-Type'] = 'application/json';
        if (generation !== null) headers['If-Match'] = String(generation);
        const response = await fetch(path, {
          method,
          credentials: 'same-origin',
          headers,
          ...(body === null ? {} : { body: JSON.stringify(body) }),
        });
        let payload = null;
        try {
          payload = await response.json();
        } catch {
          /* The result records status only; response text may contain credentials. */
        }
        return { status: response.status, body: payload };
      }

      const scope = (payload, name) => payload.connectors.find((item) => item.id === name);
      const field = (payload, name, key) => scope(payload, name).fields.find((item) => item.key === key);
      const hasAnySecret = (payload, secrets) => {
        const serialized = JSON.stringify(payload ?? {});
        return secrets.some((secret) => serialized.includes(secret));
      };
      const initial = await request('/v1/settings/connectors');
      if (initial.status !== 200 || !initial.body) {
        return {
          isolatedHostCredentials: false,
          qqSaveMasked: false,
          qqBlankAndClear: false,
          onebotRollback: false,
          initialStatus: initial.status,
          qqStatus: 0,
          rollbackStatus: 0,
          rollbackState: 'unavailable',
          generationBefore: -1,
          generationAfter: -1,
        };
      }

      const initialApp = field(initial.body, 'qqbot', 'LING_QQBOT_APP_ID');
      const initialClientSecret = field(initial.body, 'qqbot', 'LING_QQBOT_CLIENT_SECRET');
      const isolatedHostCredentials =
        initialApp.source === 'default' &&
        initialClientSecret.source === 'default' &&
        !initialApp.configured &&
        !initialClientSecret.configured &&
        !hasAnySecret(initial.body, Object.values(hostSentinels));

      const qqValues = {
        LING_QQBOT_APP_ID: `w0-fake-app-${runId}`,
        LING_QQBOT_CLIENT_SECRET: `w0-fake-client-secret-${runId}`,
        LING_QQBOT_BOT_SECRET: `w0-fake-bot-secret-${runId}`,
      };
      const initialQq = scope(initial.body, 'qqbot');
      const saved = await request('/v1/settings/connectors/qqbot', {
        method: 'PUT',
        generation: initialQq.generation,
        body: { set: qqValues },
      });
      const savedView = await request('/v1/settings/connectors');
      const savedSecrets = Object.values(qqValues);
      const savedApp = savedView.body && field(savedView.body, 'qqbot', 'LING_QQBOT_APP_ID');
      const savedClientSecret = savedView.body && field(savedView.body, 'qqbot', 'LING_QQBOT_CLIENT_SECRET');
      const qqSaveMasked =
        saved.status === 202 &&
        saved.body?.state === 'active' &&
        savedView.status === 200 &&
        savedApp?.source === 'db' &&
        savedApp.configured &&
        savedApp.value === null &&
        savedApp.preview &&
        savedClientSecret?.source === 'db' &&
        savedClientSecret.configured &&
        savedClientSecret.value === null &&
        savedClientSecret.preview &&
        !hasAnySecret(saved.body, savedSecrets) &&
        !hasAnySecret(savedView.body, savedSecrets);

      const savedQq = savedView.body ? scope(savedView.body, 'qqbot') : { generation: -1 };
      const blank = await request('/v1/settings/connectors/qqbot', {
        method: 'PUT',
        generation: savedQq.generation,
        body: { set: { LING_QQBOT_CLIENT_SECRET: '' } },
      });
      const afterBlank = await request('/v1/settings/connectors');
      const afterBlankSecret =
        afterBlank.body && field(afterBlank.body, 'qqbot', 'LING_QQBOT_CLIENT_SECRET');
      const blankIsNoop =
        blank.status === 200 &&
        blank.body?.state === 'unchanged' &&
        blank.body?.generation === savedQq.generation &&
        afterBlank.status === 200 &&
        afterBlankSecret?.source === 'db' &&
        afterBlankSecret.configured &&
        !hasAnySecret(blank.body, savedSecrets) &&
        !hasAnySecret(afterBlank.body, savedSecrets);

      const clear = await request('/v1/settings/connectors/qqbot', {
        method: 'PUT',
        generation: savedQq.generation,
        body: { clear: Object.keys(qqValues) },
      });
      const afterClear = await request('/v1/settings/connectors');
      const clearedFields = afterClear.body
        ? Object.keys(qqValues).map((key) => field(afterClear.body, 'qqbot', key))
        : [];
      const qqCleared =
        clear.status === 202 &&
        clear.body?.state === 'active' &&
        afterClear.status === 200 &&
        clearedFields.length === Object.keys(qqValues).length &&
        clearedFields.every(
          (item) => item.source === 'default' && !item.configured && item.value === null && item.preview === null,
        ) &&
        !hasAnySecret(clear.body, savedSecrets) &&
        !hasAnySecret(afterClear.body, savedSecrets);

      const initialOnebot = scope(initial.body, 'onebot');
      const previousSelfId = '100200300';
      const previous = await request('/v1/settings/connectors/onebot', {
        method: 'PUT',
        generation: initialOnebot.generation,
        body: { set: { LING_ONEBOT_SELF_ID: previousSelfId } },
      });
      const beforeRollback = await request('/v1/settings/connectors');
      const beforeOnebot = beforeRollback.body && scope(beforeRollback.body, 'onebot');
      const rollbackToken = `w0-fake-onebot-token-${runId}`;
      const rollback = await request('/v1/settings/connectors/onebot', {
        method: 'PUT',
        generation: beforeOnebot?.generation ?? -1,
        body: {
          set: {
            LING_ONEBOT_WS_HOST: '127.0.0.1',
            LING_ONEBOT_WS_PORT: String(occupiedPort),
            LING_ONEBOT_WS_TOKEN: rollbackToken,
          },
        },
      });
      const operation = rollback.body?.operation_id
        ? await request(`/v1/settings/connectors/operations/${encodeURIComponent(rollback.body.operation_id)}`)
        : { status: 0, body: null };
      const afterRollback = await request('/v1/settings/connectors');
      const afterOnebot = afterRollback.body && scope(afterRollback.body, 'onebot');
      const preservedField = afterRollback.body && field(afterRollback.body, 'onebot', 'LING_ONEBOT_SELF_ID');
      const restoredPort = afterRollback.body && field(afterRollback.body, 'onebot', 'LING_ONEBOT_WS_PORT');
      const restoredToken = afterRollback.body && field(afterRollback.body, 'onebot', 'LING_ONEBOT_WS_TOKEN');
      const health = await request('/healthz');
      const rollbackSecrets = [...savedSecrets, rollbackToken];
      const onebotRollback =
        previous.status === 202 &&
        previous.body?.state === 'active' &&
        beforeRollback.status === 200 &&
        rollback.status === 202 &&
        rollback.body?.state === 'rolled_back' &&
        rollback.body?.generation === beforeOnebot?.generation &&
        operation.status === 200 &&
        operation.body?.state === 'rolled_back' &&
        afterRollback.status === 200 &&
        afterOnebot?.generation === beforeOnebot?.generation &&
        preservedField?.value === previousSelfId &&
        restoredPort?.value !== String(occupiedPort) &&
        !restoredToken?.configured &&
        health.status === 200 &&
        !hasAnySecret(rollback.body, rollbackSecrets) &&
        !hasAnySecret(operation.body, rollbackSecrets) &&
        !hasAnySecret(afterRollback.body, rollbackSecrets);

      return {
        isolatedHostCredentials,
        qqSaveMasked,
        qqBlankAndClear: blankIsNoop && qqCleared,
        onebotRollback,
        initialStatus: initial.status,
        qqStatus: saved.status,
        blankStatus: blank.status,
        clearStatus: clear.status,
        rollbackStatus: rollback.status,
        rollbackState: String(rollback.body?.state ?? 'missing'),
        operationState: String(operation.body?.state ?? 'missing'),
        generationBefore: Number(beforeOnebot?.generation ?? -1),
        generationAfter: Number(afterOnebot?.generation ?? -1),
      };
    },
    { occupiedPort: apiPort, hostSentinels: HOST_ENV_SENTINELS, runId: RUN_ID },
  );

  record(
    '连接器：合成宿主 QQBot 凭据没有进入隔离 API',
    result.isolatedHostCredentials,
    `initial=${result.initialStatus}`,
  );
  record(
    'QQBot：保存假凭据后只返回脱敏字段',
    result.qqSaveMasked,
    `http=${result.qqStatus}`,
  );
  record(
    'QQBot：空密钥不改值，显式清除回到默认值',
    result.qqBlankAndClear,
    `blank=${result.blankStatus} clear=${result.clearStatus}`,
  );
  record(
    'OneBot：监听端口冲突后 rolled_back 且旧配置/代际保留',
    result.onebotRollback,
    `http=${result.rollbackStatus} state=${result.rollbackState}/${result.operationState} ` +
      `generation=${result.generationBefore}->${result.generationAfter}`,
  );
  await context.close();
}

async function runLifeTimelineAcceptance(browser) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  const loggedIn = await login(page);
  if (!loggedIn) {
    record('日程：真实 API 时间轴在浏览器中可读', false, 'owner login failed');
    await context.close();
    return;
  }
  await page.getByTestId('sidenav').getByTestId('nav-world').click();
  await page.waitForURL('**/world');
  await page.locator('[data-testid="life-timeline"]').waitFor({ timeout: 20000 });
  const timeline = await page.evaluate(async () => {
    const response = await fetch('/v1/life/timeline', { credentials: 'same-origin' });
    return { status: response.status, body: await response.json() };
  });
  const visibleState = (await page.locator('[data-testid="tl-state"]').count()) === 1;
  record(
    '日程：真实浏览器/API/PostgreSQL 显示当前时间轴状态',
    timeline.status === 200 && Boolean(timeline.body.plan_day) && visibleState,
    `status=${timeline.status} plan_day=${timeline.body.plan_day} state=${timeline.body.state}`,
  );
  const generate = page.locator('[data-testid="tl-generate-button"]');
  if (await generate.count() !== 1) {
    record('日程：真实时间轴提供手动生成入口', false, 'generation button missing');
    await context.close();
    return;
  }
  let response;
  try {
    const submit = page.waitForResponse((candidate) => {
      const request = candidate.request();
      return request.method() === 'POST' && new URL(candidate.url()).pathname === '/v1/life/outline-jobs';
    });
    await generate.click();
    response = await submit;
  } catch (error) {
    record(
      '日程：真实提交入队后显示进行中状态',
      false,
      error instanceof Error ? error.message : String(error),
    );
    await context.close();
    return;
  }
  const body = await response.json();
  const status = page.locator('[data-testid="tl-generate-status"]');
  await page.waitForFunction(
    () => {
      const el = document.querySelector('[data-testid="tl-generate-status"]');
      return Boolean(el && el.getAttribute('data-tone') === 'info' && /排队|正在/.test(el.textContent ?? ''));
    },
    undefined,
    { timeout: 10000 },
  );
  const message = await status.innerText();
  record(
    '日程：真实提交入队后显示进行中状态，不误报完成',
    response.status() === 202 &&
      typeof body.job_id === 'string' &&
      ['queued', 'running'].includes(body.state) &&
      !/已经排好了|生成成功/.test(message),
    `http=${response.status()} state=${body.state} note=${message}`,
  );

  if (response.status() !== 202 || typeof body.job_id !== 'string') {
    record('日程：真实 worker 将手动作业推进到终态', false, '没有可轮询的 job_id');
    await context.close();
    return;
  }

  await startIsolatedWorker();

  const terminalStates = new Set(['ready', 'degraded', 'failed', 'blocked']);
  let job;
  try {
    job = await waitUntil(
      async () => {
        const current = await page.evaluate(async (jobId) => {
          const result = await fetch(`/v1/life/outline-jobs/${encodeURIComponent(jobId)}`, {
            credentials: 'same-origin',
          });
          return { status: result.status, body: await result.json() };
        }, body.job_id);
        if (current.status !== 200) throw new Error(`作业状态 HTTP ${current.status}`);
        return terminalStates.has(current.body.state) ? current.body : false;
      },
      '日程作业由隔离 worker 推进到终态',
      180_000,
      500,
    );
  } catch (error) {
    record(
      '日程：真实 worker 将手动作业推进到终态',
      false,
      error instanceof Error ? error.message : String(error),
    );
    throw error;
  }
  record(
    '日程：真实 worker 将手动作业推进到终态',
    terminalStates.has(job.state),
    `state=${job.state} plan_state=${job.plan_state} revision=${job.revision}`,
  );

  let uiFinished = false;
  await page
    .waitForFunction(
      () => {
        const element = document.querySelector('[data-testid="tl-generate-status"]');
        return Boolean(element && !/排队|正在/.test(element.textContent ?? ''));
      },
      undefined,
      { timeout: 20_000 },
    )
    .then(() => {
      uiFinished = true;
    })
    .catch(() => {});
  const finalMessage = await page.locator('[data-testid="tl-generate-status"]').innerText().catch(() => '');
  record(
    '日程：浏览器轮询显示终态人话且不显示原因码',
    uiFinished && (!job.reason_code || !finalMessage.includes(job.reason_code)),
    `state=${job.state} note=${finalMessage}`,
  );

  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.locator('[data-testid="life-timeline"]').waitFor({ timeout: 20000 });
  const persisted = await page.evaluate(async (jobId) => {
    const [timelineResponse, jobResponse] = await Promise.all([
      fetch('/v1/life/timeline', { credentials: 'same-origin' }),
      fetch(`/v1/life/outline-jobs/${encodeURIComponent(jobId)}`, { credentials: 'same-origin' }),
    ]);
    return {
      timelineStatus: timelineResponse.status,
      timeline: await timelineResponse.json(),
      jobStatus: jobResponse.status,
      job: await jobResponse.json(),
    };
  }, body.job_id);
  const noPlanExpected = job.state === 'failed' || job.state === 'blocked';
  const timelineMatchesJob = noPlanExpected
    ? persisted.timeline.revision === job.revision
    : persisted.timeline.revision === job.revision &&
      persisted.timeline.plan_state === job.plan_state &&
      job.revision > 0;
  record(
    '日程：刷新后从 PostgreSQL 读回终态与计划修订',
    persisted.timelineStatus === 200 &&
      persisted.jobStatus === 200 &&
      persisted.job.state === job.state &&
      persisted.job.revision === job.revision &&
      timelineMatchesJob,
    `state=${persisted.job.state} plan_state=${persisted.timeline.plan_state} ` +
      `revision=${persisted.timeline.revision}`,
  );
  await context.close();
}

async function runSettingsPage(browser) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  await login(page);
  const rail = page.getByTestId('sidenav');
  await rail.getByTestId('nav-system').click();
  const settingsBtn = rail.getByTestId('nav-settings');
  if (await settingsBtn.count()) {
    await settingsBtn.click();
    await page.waitForTimeout(1200);
    const body = await page.textContent('body');
    record('桌面：设置页可打开且显示职责绑定',
      /dialogue\.fast|职责|模型/.test(body || ''));
    const leaks = /s(?:k-)[A-Za-z0-9]{8,}/.test(body || '');
    record('桌面：设置页不回显密钥原文', !leaks);
    await shot(page, 'desktop-08-settings');
  } else {
    record('桌面：设置入口存在', false);
  }
  await context.close();
}

/* ---------------------------------------------------------------- main */

let exitCode = 0;
let browser = null;
try {
  childEnvironment();
  if (BASE_URL) {
    // 复用外部实例：本脚本不拥有它，也不会删它的库。这条路径的残余风险是
    // 「写的到底是哪个库」只能由调用方保证——所以 BASE_URL 必须显式给、必须
    // 不是 8080，且脚本会把它打印出来（见文件头部的 8080 闸门）。
    console.log(`复用外部实例：BASE_URL=${BASE_URL}（不自起栈、不自建库）`);
  } else {
    await bootIsolatedStack();
  }

  if (!(await waitReady())) {
    throw new Error(`服务未就绪：${BASE_URL}/readyz`);
  }
  browser = await chromium.launch({ executablePath: EXECUTABLE });
  console.log(`Playwright：${PLAYWRIGHT_ORIGIN}`);
  console.log(`浏览器：${browser.version()}${EXECUTABLE ? `（CHROME_PATH=${EXECUTABLE}）` : '（内置缓存）'}`);
  if (ownsStack) seedRelationshipAcceptanceData();
  else skip('关系/权限/日程真实 API 专项', '复用外部实例时不注入测试数据');
  await runDesktop(browser);
  await runMobile(browser);
  await runFailureRetry(browser);
  await runSettingsPage(browser);
  await runAccountPage(browser);
  await runDashboard(browser);
  if (ownsStack) {
    await runRelationshipAcceptance(browser);
    await runMemberPermissionAcceptance(browser);
    await runConnectorRuntimeAcceptance(browser);
    await runLifeTimelineAcceptance(browser);
  }
} catch (error) {
  console.error(`\nFAIL  ${error instanceof Error ? error.message : String(error)}`);
  exitCode = 1;
} finally {
  if (browser) await browser.close().catch(() => {});
  // 正常结束、断言失败、Ctrl-C/SIGTERM 都走这里：kill 进程组 → lsof 复查端口
  // → 只删本次自建的库。若信号处理器已经先到，这里等的是**同一个** Promise，
  // 不会把它的收尾切断（见 cleanupResources 的注释）。
  const state = await cleanupResources();
  if (!state.portsClean) exitCode = 1;
  if (state.dbError) exitCode = 1;
  if (!state.dbDropped && process.env.KEEP_SERVERS !== '1' && DB_NAME) exitCode = 1;
  // 被信号打断时用约定的退出码（130/143），而不是笼统的 1：
  // 调用方（CI、批跑脚本）靠它区分「断言失败」与「被 Ctrl-C / SIGTERM 打断」。
  // 打断时一定有半截断言没跑完（浏览器已关），所以这里让信号码优先，
  // 并在汇总里如实说明「收尾已跑完、断言未跑完」。
  if (interruptedSignal) exitCode = interruptedSignal === 'SIGINT' ? 130 : 143;
}

const failed = results.filter((r) => r.ok === false);
const skipped = results.filter((r) => r.ok === null);
const passed = results.filter((r) => r.ok === true);
console.log('\n==== 汇总 ====');
console.log(`通过 ${passed.length}/${results.length}${skipped.length ? `（另有 ${skipped.length} 项因环境跳过）` : ''}`);
if (skipped.length) {
  console.log('跳过（环境原因，未验证）：');
  for (const s of skipped) console.log(` - ${s.name}：${s.detail}`);
}
if (failed.length) {
  console.log('失败项：');
  for (const f of failed) console.log(` - ${f.name} ${f.detail}`);
  exitCode = 1;
}
if (exitCode === 0) console.log(skipped.length ? '其余全部通过' : '全部通过');
else if (interruptedSignal) console.log(`被 ${interruptedSignal} 打断（收尾已跑完），退出码 ${exitCode}`);
else console.log(`退出码 ${exitCode}`);
console.log(
  `截图 / 日志目录：${SHOTS}` +
    (SHOTS_INFO.fromEnv ? '（SHOTS_DIR 显式指定，会写到那里）' : '（默认临时目录；设 SHOTS_DIR 可改）'),
);
process.exit(exitCode);

// ego-browser nodejs 常驻本地回环 JSON-RPC Bridge
// 仅监听 127.0.0.1 随机端口，并通过单次启动随机 Token 鉴权。
// 严格遵守前台影刀 RPA 共存红线：不调用 keyboard.paste()，不触碰系统剪贴板或物理键鼠。

const http = await import("node:http");
const crypto = await import("node:crypto");
const fs = await import("node:fs");

const TOKEN = crypto.randomBytes(24).toString("hex");
const READY_FILE = globalThis.__EGO_BRIDGE_READY_FILE || null;
const managedSpaces = new Map();
let spaceInitChain = Promise.resolve();

function runSerializedSpaceInit(fn) {
  const next = spaceInitChain.then(fn, fn);
  spaceInitChain = next.catch(() => {});
  return next;
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function getManagedSpace(spaceName) {
  const space = managedSpaces.get(spaceName);
  if (!space) {
    throw new Error(`TaskSpace not initialized in bridge: ${spaceName}`);
  }
  return space;
}

function getPage(spaceName, pageLabel = "p1") {
  const space = getManagedSpace(spaceName);
  return space.page(pageLabel);
}

let resolveShutdown = null;
const shutdownPromise = new Promise((resolve) => {
  resolveShutdown = resolve;
});

async function finishAllManagedSpaces(keep = []) {
  const names = [...managedSpaces.keys()];
  const results = [];
  for (const name of names) {
    const space = managedSpaces.get(name);
    managedSpaces.delete(name);
    try {
      await space.finish({ keep });
      results.push({ name, finished: true });
    } catch (err) {
      results.push({ name, finished: false, error: String(err?.message || err) });
    }
  }
  return results;
}

const handlers = {
  async health() {
    return {
      ok: true,
      pid: process.pid,
      nodeVersion: process.version,
      managedSpaces: [...managedSpaces.keys()],
    };
  },

  async profiles() {
    return await profiles();
  },

  async listTaskSpaces() {
    return await listTaskSpaces();
  },

  async ensureSpace({ name, profileId, minimize = false } = {}) {
    if (!name) {
      throw new Error("ensureSpace requires 'name'");
    }
    return await runSerializedSpaceInit(async () => {
      if (managedSpaces.has(name)) {
        const existing = managedSpaces.get(name);
        return {
          name,
          spaceId: existing.spaceId,
          ownership: existing.ownership,
          tabs: await existing.tabs(),
          reused: true,
        };
      }

      const allSpaces = await listTaskSpaces();
      const entry = allSpaces.find((s) => s.name === name);
      let task;
      if (!entry) {
        task = profileId
          ? await createTaskSpace(name, { profileId })
          : await createTaskSpace(name);
        // 新建 Profile 窗口后给 CDP Page session 留出极短附着时间，防止竞态
        await sleep(250);
      } else if (entry.ownership === "user") {
        task = await claimTaskSpace(name);
      } else if (entry.ownership === "agentDelegatedToUser") {
        task = await takeOverTaskSpace(name);
      } else {
        task = await useTaskSpace(name);
      }

      managedSpaces.set(name, task);
      const tabs = await task.tabs();

      let minimized = false;
      if (minimize && tabs.length > 0 && tabs[0].targetId) {
        try {
          const { windowId } = await task.cdp("Browser.getWindowForTarget", {
            targetId: tabs[0].targetId,
          });
          await task.cdp("Browser.setWindowBounds", {
            windowId,
            bounds: { windowState: "minimized" },
          });
          minimized = true;
        } catch {
          minimized = false;
        }
      }

      return {
        name,
        spaceId: task.spaceId,
        ownership: task.ownership,
        tabs,
        reused: false,
        minimized,
      };
    });
  },

  async minimizeWindow({ space, page = "p1" } = {}) {
    const task = getManagedSpace(space);
    const tabs = await task.tabs();
    const target = tabs.find((t) => t.label === page) || tabs[0];
    if (!target || !target.targetId) {
      return { minimized: false, reason: "no_target" };
    }
    const { windowId } = await task.cdp("Browser.getWindowForTarget", {
      targetId: target.targetId,
    });
    await task.cdp("Browser.setWindowBounds", {
      windowId,
      bounds: { windowState: "minimized" },
    });
    return { minimized: true, windowId };
  },

  async denyPermissions({
    space,
    page = "p1",
    origin = "https://mms.pinduoduo.com",
    permissions = [
      "loopback-network",
      "local-network",
      "local-network-access",
      "notifications",
      "geolocation",
    ],
  } = {}) {
    const p = getPage(space, page);
    const { targetInfo } = await p.cdp("Target.getTargetInfo");
    const applied = [];
    for (const name of permissions) {
      try {
        await p.cdp("Browser.setPermission", {
          permission: { name },
          setting: "denied",
          origin,
          browserContextId: targetInfo.browserContextId,
        });
        applied.push({ name, ok: true });
      } catch (err) {
        applied.push({ name, ok: false, error: String(err?.message || err) });
      }
    }
    return applied;
  },

  async finishSpace({ name, keep = [] } = {}) {
    const space = managedSpaces.get(name);
    if (!space) {
      return { name, finished: false, reason: "not_managed" };
    }
    managedSpaces.delete(name);
    await space.finish({ keep });
    return { name, finished: true };
  },

  async finishAll({ keep = [] } = {}) {
    return await finishAllManagedSpaces(keep);
  },

  async handOff({ space } = {}) {
    const task = getManagedSpace(space);
    await task.handOff();
    return { space, handedOff: true };
  },

  async tabs({ space } = {}) {
    const task = getManagedSpace(space);
    return await task.tabs();
  },

  async newPage({ space } = {}) {
    const task = getManagedSpace(space);
    const page = await task.newPage();
    return { label: page.label, targetId: page.targetId };
  },

  async closePage({ space, page = "p1" } = {}) {
    await getPage(space, page).close();
    return { closed: true };
  },

  async goto({ space, page = "p1", url, options } = {}) {
    const p = getPage(space, page);
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        return options ? await p.goto(url, options) : await p.goto(url);
      } catch (err) {
        const msg = String(err?.message || err);
        if (attempt === 0 && msg.includes("Page.navigate")) {
          await sleep(400);
          continue;
        }
        throw err;
      }
    }
  },

  async reload({ space, page = "p1", options } = {}) {
    const p = getPage(space, page);
    return options ? await p.reload(options) : await p.reload();
  },

  async url({ space, page = "p1" } = {}) {
    return await getPage(space, page).url();
  },

  async title({ space, page = "p1" } = {}) {
    return await getPage(space, page).title();
  },

  async snapshot({ space, page = "p1", options } = {}) {
    const p = getPage(space, page);
    return options ? await p.snapshot(options) : await p.snapshot();
  },

  async screenshot({ space, page = "p1", path, options } = {}) {
    const p = getPage(space, page);
    const merged = { ...(options || {}) };
    if (path) {
      merged.path = path;
    }
    return await p.screenshot(merged);
  },

  async click({ space, page = "p1", selector, options } = {}) {
    const p = getPage(space, page);
    return options ? await p.click(selector, options) : await p.click(selector);
  },

  async hover({ space, page = "p1", selector, options } = {}) {
    const p = getPage(space, page);
    return options ? await p.hover(selector, options) : await p.hover(selector);
  },

  async clickAndWaitPopup({ space, page = "p1", selector, timeout = 15000 } = {}) {
    const p = getPage(space, page);
    const popupPromise = p.waitForEvent("popup", { timeout });
    const receipt = await p.click(selector);
    const popupPage = await popupPromise;
    await popupPage.waitForLoadState("load", { timeout });
    return {
      label: popupPage.label,
      targetId: popupPage.targetId,
      url: await popupPage.url(),
      title: await popupPage.title(),
      receipt,
    };
  },

  async fill({ space, page = "p1", selector, value, options } = {}) {
    const p = getPage(space, page);
    return options ? await p.fill(selector, value, options) : await p.fill(selector, value);
  },

  async insertText({ space, page = "p1", text } = {}) {
    // 明确使用 insertText 而非 paste，绝不触碰 Windows 系统剪贴板
    await getPage(space, page).keyboard.insertText(text);
    return { ok: true };
  },

  async press({ space, page = "p1", selector, key, options } = {}) {
    const p = getPage(space, page);
    if (selector) {
      return options
        ? await p.press(selector, key, options)
        : await p.press(selector, key);
    }
    await p.keyboard.press(key);
    return { ok: true };
  },

  async waitForSelector({ space, page = "p1", selector, options } = {}) {
    const p = getPage(space, page);
    return options
      ? await p.waitForSelector(selector, options)
      : await p.waitForSelector(selector);
  },

  async waitForURL({ space, page = "p1", url, options } = {}) {
    const p = getPage(space, page);
    return options ? await p.waitForURL(url, options) : await p.waitForURL(url);
  },

  async waitForLoadState({ space, page = "p1", state, options } = {}) {
    const p = getPage(space, page);
    if (state && options) return await p.waitForLoadState(state, options);
    if (state) return await p.waitForLoadState(state);
    return await p.waitForLoadState();
  },

  async evaluate({ space, page = "p1", expression, arg } = {}) {
    const p = getPage(space, page);
    if (arg !== undefined) {
      return await p.evaluate(expression, arg);
    }
    return await p.evaluate(expression);
  },

  async fetch({ space, page = "p1", url, options } = {}) {
    const p = getPage(space, page);
    return options ? await p.fetch(url, options) : await p.fetch(url);
  },

  async cdp({ space, page = "p1", method, params, options } = {}) {
    const p = getPage(space, page);
    if (options !== undefined) return await p.cdp(method, params || {}, options);
    if (params !== undefined) return await p.cdp(method, params);
    return await p.cdp(method);
  },

  async dragSlider({
    space,
    page = "p1",
    startX,
    startY,
    trackPoints = [],
    holdBeforeMs = 80,
    holdAfterMs = 120,
    label = "drag captcha slider",
  } = {}) {
    const p = getPage(space, page);
    await p.mouse.move(startX, startY, { steps: 3, label });
    await sleep(holdBeforeMs);
    await p.mouse.down({ button: "left" });

    for (const pt of trackPoints) {
      await p.mouse.move(pt.x, pt.y, { steps: 1 });
      if (pt.delay_ms > 0) {
        await sleep(pt.delay_ms);
      }
    }

    await sleep(holdAfterMs);
    await p.mouse.up({ button: "left" });
    return { ok: true, points: trackPoints.length };
  },

  async shutdown({ keep = [] } = {}) {
    const cleaned = await finishAllManagedSpaces(keep);
    setTimeout(() => {
      server.close(() => resolveShutdown());
    }, 30);
    return { shuttingDown: true, cleaned };
  },
};

function readBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    req.on("data", (chunk) => chunks.push(chunk));
    req.on("end", () => resolve(Buffer.concat(chunks).toString("utf-8")));
    req.on("error", reject);
  });
}

function writeJson(res, statusCode, payload) {
  const data = JSON.stringify(payload);
  res.writeHead(statusCode, {
    "content-type": "application/json; charset=utf-8",
    "content-length": Buffer.byteLength(data),
  });
  res.end(data);
}

const server = http.createServer(async (req, res) => {
  try {
    if (req.method !== "POST" || req.url !== "/rpc") {
      writeJson(res, 404, { ok: false, error: "Not Found" });
      return;
    }

    const token = req.headers["x-bridge-token"];
    if (token !== TOKEN) {
      writeJson(res, 401, { ok: false, error: "Unauthorized" });
      return;
    }

    const raw = await readBody(req);
    const { method, params } = JSON.parse(raw || "{}");
    const fn = handlers[method];
    if (!fn) {
      writeJson(res, 400, { ok: false, error: `Unknown RPC method: ${method}` });
      return;
    }

    const result = await fn(params || {});
    writeJson(res, 200, { ok: true, result });
  } catch (err) {
    writeJson(res, 500, {
      ok: false,
      error: String(err?.message || err),
      code: err?.code || null,
      stack: err?.stack || null,
    });
  }
});

const handleSignal = async () => {
  try {
    await finishAllManagedSpaces([]);
  } catch {
    // 忽略退出清理阶段的二次异常
  }
  server.close(() => resolveShutdown());
};

process.on("SIGINT", handleSignal);
process.on("SIGTERM", handleSignal);

await new Promise((resolve, reject) => {
  server.once("error", reject);
  server.listen(0, "127.0.0.1", () => {
    const addr = server.address();
    const readyPayload = JSON.stringify({
      port: addr.port,
      token: TOKEN,
      pid: process.pid,
    });
    if (READY_FILE) {
      const tmpFile = `${READY_FILE}.tmp`;
      fs.writeFileSync(tmpFile, readyPayload, "utf-8");
      fs.renameSync(tmpFile, READY_FILE);
    } else {
      console.log(`EGO_BRIDGE_READY ${readyPayload}`);
    }
    resolve();
  });
});

await shutdownPromise;

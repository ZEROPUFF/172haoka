import { DurableObject } from "cloudflare:workers";

const PORT = 8080;
const IDLE_MS = 10 * 60 * 1000; // 闲置 10 分钟后休眠，省钱；下次请求自动唤醒

export class AskContainer extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.starting = undefined;
    this.monitoring = undefined;
  }

  async fetch(request) {
    await this.ensureRunning();
    const url = new URL(request.url);
    url.protocol = "http:";
    url.host = "container";
    const forwarded = new Request(url, request);
    forwarded.headers.delete("host");
    return this.ctx.container.getTcpPort(PORT).fetch(forwarded);
  }

  async ensureRunning() {
    if (!this.ctx.container.running) {
      this.ctx.container.start({
        image: this.ctx.container.images.base,
        instance: "basic", // 1/4 vCPU / 1GiB / 4GB，够跑全表 TF-IDF + 13MB 向量
        enableInternet: true, // 要调 DeepSeek 和硅基流动
        env: {
          R2_ACCOUNT_ID: this.env.R2_ACCOUNT_ID,
          R2_BUCKET: this.env.R2_BUCKET,
          R2_OBJECT_KEY: this.env.R2_OBJECT_KEY || "haoka.db",
          R2_ACCESS_KEY_ID: this.env.R2_ACCESS_KEY_ID,
          R2_SECRET_ACCESS_KEY: this.env.R2_SECRET_ACCESS_KEY,
          LLM_BASE_URL: this.env.LLM_BASE_URL,
          LLM_MODEL: this.env.LLM_MODEL,
          LLM_API_KEY: this.env.LLM_API_KEY,
          EMBED_BASE_URL: this.env.EMBED_BASE_URL,
          EMBED_MODEL: this.env.EMBED_MODEL,
          EMBED_API_KEY: this.env.EMBED_API_KEY,
        },
      });
      this.observeExit();
    }
    this.starting ??= this.waitReady().finally(() => { this.starting = undefined; });
    await this.starting;
    await this.ctx.container.setInactivityTimeout(IDLE_MS);
  }

  async waitReady() {
    const port = this.ctx.container.getTcpPort(PORT);
    for (let i = 0; i < 120; i++) {
      try {
        const r = await port.fetch("http://container/health", {
          signal: AbortSignal.timeout(1000),
        });
        await r.body?.cancel();
        if (r.ok) return;
      } catch { /* 端口还没起来，继续探 */ }
      await scheduler.wait(250);
    }
    throw new Error("容器启动超时（含下载快照，请查 R2 凭证）");
  }

  observeExit() {
    if (this.monitoring) return;
    this.monitoring = this.ctx.container.monitor()
      .catch((e) => console.error("container exited:", e))
      .finally(() => { this.monitoring = undefined; });
    this.ctx.waitUntil(this.monitoring);
  }

  async stop() {
    if (this.ctx.container.running) {
      await this.ctx.container.monitor().catch(() => {});
      this.ctx.container.stop();
    }
  }
}

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type",
};

function json(obj, status = 200) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", ...CORS },
  });
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: CORS });
    }

    // 本机发布脚本推完 R2 后调这里：停掉容器，下次请求重启时拉取新快照
    if (url.pathname === "/admin/reload") {
      if (request.method !== "POST") return json({ error: "POST required" }, 405);
      if (request.headers.get("X-Admin-Token") !== env.WORKER_ADMIN_TOKEN) {
        return json({ error: "unauthorized" }, 401);
      }
      const doId = env.ASK_CONTAINER.idFromName("singleton");
      const stub = env.ASK_CONTAINER.get(doId);
      await stub.stop();
      return json({ ok: true, message: "容器已停止，下次请求将重启并拉取最新快照" });
    }

    if (url.pathname.startsWith("/api/")) {
      const doId = env.ASK_CONTAINER.idFromName("singleton");
      return env.ASK_CONTAINER.get(doId).fetch(request);
    }

    if (url.pathname === "/health") {
      return json({ ok: true, service: "172haoka-ask" });
    }

    // 静态页：/ 和 /assets/*
    const assetPath = url.pathname === "/" ? "/index.html" : url.pathname;
    const asset = await env.ASSETS.fetch(
      new Request("https://assets.local" + assetPath, request));
    if (asset.status === 404 && assetPath !== "/index.html") {
      return env.ASSETS.fetch("https://assets.local/index.html");
    }
    return asset;
  },
};

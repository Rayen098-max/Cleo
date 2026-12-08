#!/usr/bin/env node
/**
 * Local Node.js WhatsApp bridge for Cleo (sharpsell-dialer).
 * Supports both:
 *   - @whiskeysockets/baileys (fast WebSocket delivery acks, no browser)
 *   - whatsapp-web.js (Puppeteer WhatsApp Web + real chat screenshots)
 *
 * Protocol: newline-delimited JSON on stdin/stdout.
 * Commands:
 *   { "id": 1, "cmd": "status" }
 *   { "id": 2, "cmd": "send", "phone": "+919876543210", "text": "..." }
 *   { "id": 3, "cmd": "screenshot", "phone": "+919876543210", "out_path": "..." }
 *   { "id": 4, "cmd": "proof", "phone": "+919876543210", "message_id": "...", "out_path": "..." }
 *   { "id": 5, "cmd": "quit" }
 */

const fs = require("fs");
const path = require("path");
const readline = require("readline");
const qrcode = require("qrcode-terminal");

function findBrowserExe() {
  const candidates = [
    process.env.PUPPETEER_EXECUTABLE_PATH,
    "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
    "C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe",
    "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
    "C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe",
  ].filter(Boolean);
  for (const p of candidates) {
    if (fs.existsSync(p)) return p;
  }
  return undefined;
}

function toDigits(phone) {
  const d = String(phone || "").replace(/\D/g, "");
  return d.length === 10 ? "91" + d : d;
}

function mapBaileysAck(status) {
  // Baileys WAMessageStatus: 2=SERVER_ACK(sent), 3=DELIVERY_ACK(delivered), 4=READ(read)
  if (status >= 4) return "read";
  if (status === 3) return "delivered";
  if (status === 2) return "sent";
  return "pending";
}

function mapWwebjsAck(ack) {
  if (ack >= 3) return "read";
  if (ack === 2) return "delivered";
  if (ack === 1) return "sent";
  return "pending";
}

class BaileysEngine {
  constructor(authDir) {
    this.authDir = authDir;
    this.sock = null;
    this.ready = false;
    this.loggedOut = false;
    this.warning = "";
    this.acks = new Map();
  }

  async start() {
    const {
      default: makeWASocket,
      useMultiFileAuthState,
      DisconnectReason,
      fetchLatestBaileysVersion,
    } = require("@whiskeysockets/baileys");

    const { state, saveCreds } = await useMultiFileAuthState(this.authDir);
    let version;
    try {
      const v = await fetchLatestBaileysVersion();
      version = v.version;
    } catch {
      version = undefined;
    }

    const connect = () => {
      this.sock = makeWASocket({
        version,
        auth: state,
        printQRInTerminal: false,
      });

      this.sock.ev.on("creds.update", saveCreds);

      this.sock.ev.on("connection.update", (update) => {
        const { connection, lastDisconnect, qr } = update;
        if (qr) {
          console.error("[Baileys] Scan QR code to log in:");
          qrcode.generate(qr, { small: true }, (out) => console.error(out));
        }
        if (connection === "open") {
          this.ready = true;
          this.loggedOut = false;
        } else if (connection === "close") {
          this.ready = false;
          const code = lastDisconnect?.error?.output?.statusCode;
          if (code === DisconnectReason.loggedOut) {
            this.loggedOut = true;
            this.warning = "WhatsApp session logged out";
          } else {
            setTimeout(connect, 2000);
          }
        }
      });

      this.sock.ev.on("messages.update", (updates) => {
        for (const u of updates) {
          const id = u.key?.id;
          const st = u.update?.status;
          if (id && typeof st === "number") {
            this.acks.set(id, mapBaileysAck(st));
          }
        }
      });
    };

    connect();
  }

  async waitReady(timeoutMs = 30000) {
    const start = Date.now();
    while (!this.ready && !this.loggedOut && Date.now() - start < timeoutMs) {
      await new Promise((r) => setTimeout(r, 250));
    }
    return this.ready;
  }

  async send(phone, text) {
    if (this.loggedOut) return { ok: false, error: "logged_out", warning: this.warning };
    if (!this.ready) await this.waitReady(15000);
    if (!this.ready) return { ok: false, error: "not_connected" };

    const digits = toDigits(phone);
    const jid = `${digits}@s.whatsapp.net`;
    const [check] = await this.sock.onWhatsApp(jid);
    if (!check || !check.exists) {
      return { ok: false, error: "not_on_whatsapp" };
    }
    const sent = await this.sock.sendMessage(check.jid, { text });
    const msgId = sent?.key?.id || "";
    if (msgId && !this.acks.has(msgId)) {
      this.acks.set(msgId, "sent");
    }
    // Wait briefly for server/delivery ack
    await new Promise((r) => setTimeout(r, 1500));
    return {
      ok: true,
      engine: "baileys",
      message_id: msgId,
      tick_state: this.acks.get(msgId) || "sent",
    };
  }

  getAck(messageId) {
    return this.acks.get(messageId) || "unknown";
  }
}

class WwebjsEngine {
  constructor(authDir) {
    this.authDir = authDir;
    this.client = null;
    this.ready = false;
    this.loggedOut = false;
    this.warning = "";
    this.acks = new Map();
  }

  async start() {
    const { Client, LocalAuth } = require("whatsapp-web.js");
    const exe = findBrowserExe();
    this.client = new Client({
      authStrategy: new LocalAuth({ dataPath: this.authDir }),
      puppeteer: {
        headless: true,
        executablePath: exe,
        args: ["--no-sandbox", "--disable-setuid-sandbox"],
      },
    });

    this.client.on("qr", (qr) => {
      console.error("[wwebjs] Scan QR code to log in:");
      qrcode.generate(qr, { small: true }, (out) => console.error(out));
    });

    this.client.on("ready", () => {
      this.ready = true;
      this.loggedOut = false;
    });

    this.client.on("disconnected", (reason) => {
      this.ready = false;
      this.loggedOut = true;
      this.warning = String(reason || "disconnected");
    });

    this.client.on("message_ack", (msg, ack) => {
      if (msg?.id?._serialized) {
        this.acks.set(msg.id._serialized, mapWwebjsAck(ack));
      }
    });

    await this.client.initialize();
  }

  async waitReady(timeoutMs = 45000) {
    const start = Date.now();
    while (!this.ready && !this.loggedOut && Date.now() - start < timeoutMs) {
      await new Promise((r) => setTimeout(r, 300));
    }
    return this.ready;
  }

  async send(phone, text) {
    if (this.loggedOut) return { ok: false, error: "logged_out", warning: this.warning };
    if (!this.ready) await this.waitReady(20000);
    if (!this.ready) return { ok: false, error: "not_connected" };

    const digits = toDigits(phone);
    const numId = await this.client.getNumberId(digits);
    if (!numId) {
      return { ok: false, error: "not_on_whatsapp" };
    }
    const msg = await this.client.sendMessage(numId._serialized, text);
    const msgId = msg?.id?._serialized || "";
    await new Promise((r) => setTimeout(r, 1500));
    return {
      ok: true,
      engine: "wwebjs",
      message_id: msgId,
      tick_state: this.acks.get(msgId) || mapWwebjsAck(msg?.ack ?? 1),
    };
  }

  async screenshot(phone, outPath) {
    if (!this.ready) await this.waitReady(15000);
    if (!this.ready || !this.client?.pupPage) {
      return { ok: false, error: "browser_not_ready" };
    }
    const digits = toDigits(phone);
    const numId = await this.client.getNumberId(digits);
    if (numId && this.client.interface?.openChatWindow) {
      await this.client.interface.openChatWindow(numId._serialized);
      await new Promise((r) => setTimeout(r, 1000));
    }
    fs.mkdirSync(path.dirname(outPath), { recursive: true });
    await this.client.pupPage.screenshot({ path: outPath });
    return { ok: true, screenshot_path: outPath };
  }
}

async function main() {
  const args = process.argv.slice(2);
  const engineArgIdx = args.indexOf("--engine");
  const mode = engineArgIdx >= 0 ? args[engineArgIdx + 1] : "baileys";

  const baileys = mode === "baileys" || mode === "auto"
    ? new BaileysEngine(path.join(__dirname, "baileys_auth"))
    : null;
  const wwebjs = mode === "wwebjs" || mode === "auto"
    ? new WwebjsEngine(path.join(__dirname, ".wwebjs_auth"))
    : null;

  if (baileys) {
    baileys.start().catch((e) => console.error("[Baileys init error]", e));
  }
  if (wwebjs && mode === "wwebjs") {
    wwebjs.start().catch((e) => console.error("[wwebjs init error]", e));
  }

  const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
  for await (const line of rl) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    let req;
    try {
      req = JSON.parse(trimmed);
    } catch (err) {
      process.stdout.write(JSON.stringify({ ok: false, error: "invalid_json" }) + "\n");
      continue;
    }

    const id = req.id;
    const cmd = req.cmd;
    let res = { id, ok: false, error: "unknown_cmd" };

    try {
      if (cmd === "quit") {
        process.stdout.write(JSON.stringify({ id, ok: true }) + "\n");
        process.exit(0);
      } else if (cmd === "status") {
        res = {
          id,
          ok: true,
          mode,
          baileys_ready: Boolean(baileys?.ready),
          baileys_logged_out: Boolean(baileys?.loggedOut),
          wwebjs_ready: Boolean(wwebjs?.ready),
          wwebjs_logged_out: Boolean(wwebjs?.loggedOut),
        };
      } else if (cmd === "send") {
        if (baileys) {
          res = { id, ...(await baileys.send(req.phone, req.text)) };
        } else if (wwebjs) {
          res = { id, ...(await wwebjs.send(req.phone, req.text)) };
        }
      } else if (cmd === "screenshot") {
        if (wwebjs) {
          if (!wwebjs.ready && !wwebjs.client) {
            await wwebjs.start();
          }
          res = { id, ...(await wwebjs.screenshot(req.phone, req.out_path)) };
        } else {
          res = { id, ok: false, error: "wwebjs_disabled" };
        }
      } else if (cmd === "proof") {
        const tick = baileys && req.message_id ? baileys.getAck(req.message_id) : "unknown";
        res = { id, ok: true, tick_state: tick };
        if (req.out_path && wwebjs) {
          if (!wwebjs.ready && !wwebjs.client) {
            await wwebjs.start();
          }
          const ss = await wwebjs.screenshot(req.phone, req.out_path);
          res = { ...res, ...ss };
        }
      }
    } catch (err) {
      res = { id, ok: false, error: String(err?.message || err) };
    }

    process.stdout.write(JSON.stringify(res) + "\n");
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});

#!/usr/bin/env node
/**
 * Local Node.js WhatsApp bridge for Cleo (sharpsell-dialer).
 *
 * Primary engine: @whiskeysockets/baileys (WebSocket, no browser, fast acks).
 * Optional engine: whatsapp-web.js (Puppeteer) for browser screenshots ONLY -
 * it is never started in "auto" mode, so a Baileys send can never trigger a
 * second QR prompt.
 *
 * Protocol: newline-delimited JSON on stdin/stdout, every reply carries the
 * request `id` so the Python side can match replies and drop stale ones.
 *   { "id": 1, "cmd": "status" }
 *   { "id": 2, "cmd": "send", "phone": "+919876543210", "text": "..." }
 *   { "id": 3, "cmd": "proof", "phone": "...", "message_id": "...", "out_path": "..." }
 *   { "id": 4, "cmd": "quit" }
 *
 * A screenshot is optional proof: it is capped at 25s and can never turn a
 * delivered Baileys message into a failure.
 */

const fs = require("fs");
const path = require("path");
const readline = require("readline");
const qrcode = require("qrcode-terminal");

const PROOF_TIMEOUT_MS = 25000;
const READY_TIMEOUT_MS = 60000;
// Baileys DisconnectReason.restartRequired - sent once right after pairing.
const RESTART_REQUIRED = 515;

function log(tag, ...args) {
  console.error(`[${tag}]`, ...args);
}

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
  // Baileys WAMessageStatus: 2=SERVER_ACK(sent), 3=DELIVERY_ACK(delivered), 4=READ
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

async function withTimeout(promise, ms, fallback) {
  let timer;
  try {
    return await Promise.race([
      promise,
      new Promise((resolve) => {
        timer = setTimeout(() => resolve(fallback), ms);
      }),
    ]);
  } finally {
    if (timer) clearTimeout(timer);
  }
}

class BaileysEngine {
  constructor(authDir) {
    this.authDir = authDir;
    this.sock = null;
    this.mod = null;
    this.state = null;
    this.saveCreds = null;
    this.version = undefined;
    this.ready = false;
    this.loggedOut = false;
    this.warning = "";
    this.qrShown = false;
    this.acks = new Map();
  }

  async start() {
    this.mod = require("@whiskeysockets/baileys");
    const { useMultiFileAuthState, fetchLatestBaileysVersion } = this.mod;
    const { state, saveCreds } = await useMultiFileAuthState(this.authDir);
    this.state = state;
    this.saveCreds = saveCreds;
    try {
      const v = await fetchLatestBaileysVersion();
      this.version = v.version;
    } catch (err) {
      log("Baileys", "version lookup failed, using library default:", err.message);
    }
    this.connect();
  }

  closeSocket() {
    if (!this.sock) return;
    try {
      this.sock.ev.removeAllListeners("connection.update");
      this.sock.ev.removeAllListeners("messages.update");
      this.sock.ev.removeAllListeners("creds.update");
    } catch (err) {
      /* ignore */
    }
    try {
      this.sock.end(undefined);
    } catch (err) {
      /* ignore */
    }
    this.sock = null;
    this.ready = false;
  }

  connect() {
    this.closeSocket(); // never overlap two sockets on the same auth state
    const makeWASocket = this.mod.default || this.mod.makeWASocket;
    const sock = makeWASocket({
      version: this.version,
      auth: this.state,
      printQRInTerminal: false,
      syncFullHistory: false,
    });
    this.sock = sock;

    sock.ev.on("creds.update", this.saveCreds);
    sock.ev.on("connection.update", (update) => this.onConnectionUpdate(update));
    sock.ev.on("messages.update", (updates) => {
      for (const u of updates) {
        const id = u.key?.id;
        const st = u.update?.status;
        if (id && typeof st === "number") {
          this.acks.set(id, mapBaileysAck(st));
        }
      }
    });
  }

  onConnectionUpdate(update) {
    const { connection, lastDisconnect, qr } = update;
    if (qr) {
      this.qrShown = true;
      log("Baileys", "Scan this QR code with WhatsApp > Linked devices:");
      qrcode.generate(qr, { small: true }, (out) => console.error(out));
    }
    if (connection === "open") {
      this.ready = true;
      this.loggedOut = false;
      this.warning = "";
      log("Baileys", "connected; ready to send");
      return;
    }
    if (connection !== "close") return;

    this.ready = false;
    const code = lastDisconnect?.error?.output?.statusCode;
    const reason = lastDisconnect?.error?.message || "connection closed";

    if (code === RESTART_REQUIRED) {
      // Normal right after pairing: reconnect with the SAME saved auth state.
      // Never print another QR here.
      log("Baileys", "restart required (515) after pairing; reconnecting with saved auth");
      setTimeout(() => this.connect(), 1000);
      return;
    }
    const DisconnectReason = this.mod?.DisconnectReason || {};
    if (code === DisconnectReason.loggedOut) {
      this.loggedOut = true;
      this.warning = "WhatsApp session logged out - delete wa_bridge/baileys_auth and scan again";
      log("Baileys", this.warning);
      return;
    }
    log("Baileys", `connection closed (code ${code}): ${reason}; reconnecting`);
    setTimeout(() => this.connect(), 3000);
  }

  async waitReady(timeoutMs = READY_TIMEOUT_MS) {
    const start = Date.now();
    while (!this.ready && !this.loggedOut && Date.now() - start < timeoutMs) {
      await new Promise((r) => setTimeout(r, 250));
    }
    return this.ready;
  }

  async send(phone, text) {
    if (this.loggedOut) return { ok: false, error: "logged_out", warning: this.warning };
    if (!this.ready) await this.waitReady(READY_TIMEOUT_MS);
    if (!this.ready) {
      return { ok: false, error: this.qrShown
        ? "not_connected: still waiting for the QR scan"
        : "not_connected: Baileys socket is not open" };
    }

    try {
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
      // Give the server ack a moment; a missing ack is not a send failure.
      await new Promise((r) => setTimeout(r, 1500));
      return {
        ok: true,
        engine: "baileys",
        message_id: msgId,
        tick_state: this.acks.get(msgId) || "sent",
      };
    } catch (err) {
      const text = err?.message || String(err);
      log("Baileys", `send failed for ${toDigits(phone)}:`, text);
      return { ok: false, error: text };
    }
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
      log("wwebjs", "Scan this QR code with WhatsApp > Linked devices:");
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
      log("wwebjs", "disconnected:", this.warning);
    });

    this.client.on("message_ack", (msg, ack) => {
      if (msg?.id?._serialized) {
        this.acks.set(msg.id._serialized, mapWwebjsAck(ack));
      }
    });

    await this.client.initialize();
  }

  async waitReady(timeoutMs = READY_TIMEOUT_MS) {
    const start = Date.now();
    while (!this.ready && !this.loggedOut && Date.now() - start < timeoutMs) {
      await new Promise((r) => setTimeout(r, 300));
    }
    return this.ready;
  }

  async send(phone, text) {
    if (this.loggedOut) return { ok: false, error: "logged_out", warning: this.warning };
    if (!this.ready) await this.waitReady(READY_TIMEOUT_MS);
    if (!this.ready) return { ok: false, error: "not_connected" };

    try {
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
    } catch (err) {
      const text = err?.message || String(err);
      log("wwebjs", "send failed:", text);
      return { ok: false, error: text };
    }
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
  // Puppeteer is deliberately NOT started in "auto" mode: it would ask for a
  // second QR while a Baileys send is in flight.
  const wwebjs = mode === "wwebjs"
    ? new WwebjsEngine(path.join(__dirname, ".wwebjs_auth"))
    : null;

  if (baileys) {
    baileys.start().catch((e) => log("Baileys init error", e.message || e));
  }
  if (wwebjs) {
    wwebjs.start().catch((e) => log("wwebjs init error", e.message || e));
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
          baileys_qr_shown: Boolean(baileys?.qrShown),
          wwebjs_ready: Boolean(wwebjs?.ready),
          wwebjs_logged_out: Boolean(wwebjs?.loggedOut),
        };
      } else if (cmd === "send") {
        if (baileys) {
          res = { id, ...(await baileys.send(req.phone, req.text)) };
        } else if (wwebjs) {
          res = { id, ...(await wwebjs.send(req.phone, req.text)) };
        }
      } else if (cmd === "proof") {
        const tick = baileys && req.message_id ? baileys.getAck(req.message_id) : "unknown";
        res = { id, ok: true, tick_state: tick, proof: "none" };
        if (req.out_path && wwebjs) {
          const shot = await withTimeout(
            wwebjs.screenshot(req.phone, req.out_path),
            PROOF_TIMEOUT_MS,
            { ok: false, error: "screenshot_timeout" }
          );
          if (shot.ok) {
            res = { ...res, proof: shot.screenshot_path, screenshot_path: shot.screenshot_path };
          } else {
            // Never fatal: a missing screenshot is not a failed message.
            log("Messenger", `screenshot skipped (non-fatal): ${shot.error}`);
          }
        }
      }
    } catch (err) {
      const text = err?.message || String(err);
      log("Messenger", `command ${cmd} failed:`, text);
      res = { id, ok: false, error: text };
    }

    process.stdout.write(JSON.stringify(res) + "\n");
  }
}

main().catch((err) => {
  log("Messenger", "bridge crashed:", err?.message || err);
  process.exit(1);
});

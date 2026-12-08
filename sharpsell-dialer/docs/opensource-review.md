# Open-source review: Baileys and whatsapp-web.js (Fix 9)

Checked against the code already vendored in `wa_bridge/node_modules` (installed
locally, not copied into the repo):

- `@whiskeysockets/baileys/lib/Types/index.js`: `restartRequired = 515`.
- `@whiskeysockets/baileys` connection handling: after a QR scan WhatsApp forces
  a socket close and expects the client to open a **new** socket with the saved
  credentials (restart required). A logout (401 `loggedOut`) is the only case
  that needs a fresh QR.
- Official docs (baileys.wiki: Connecting, Session management, FAQ) confirm:
  "Once scanned, WhatsApp forcibly disconnects the socket so Baileys can
  reconnect with full credentials", and `useMultiFileAuthState` + `saveCreds`
  is what lets later runs skip the QR.
- `whatsapp-web.js` ack numbers: 1 = sent, 2 = delivered, 3 = read
  (`message_ack` event); used unchanged in `mapWwebjsAck`.

## Reused / adopted (behaviour, not copied code)

1. `DisconnectReason.restartRequired` (515) handling in `wa_bridge/bridge.js`:
   reconnect once with the same saved auth state and never print a new QR.
2. `saveCreds` on every `creds.update`, plus keeping one auth dir, so a second
   run sends without scanning (Fix 2).
3. Ack mapping (2/3/4 → sent/delivered/read) for Baileys and 1/2/3 for
   whatsapp-web.js, so a delivered/sent tick counts as success without any
   screenshot (Fix 2 and Fix 6).
4. Stop reconnecting on `loggedOut` only; reconnect with backoff otherwise
   (Fix 7: a logout halts sending for the day instead of hammering WhatsApp).

## Deliberately not adopted

- Puppeteer/whatsapp-web.js as the default sending engine: it opens a browser,
  asks for its own QR and blocks the send. It is now opt-in (`--engine wwebjs`)
  and screenshots are optional and non-fatal.
- Nothing from FreePBX/SIP/softphones: they need a paid line and still cannot
  call mobile numbers for free. Calling stays on WhatsApp Desktop.

Both projects keep their own licences (Baileys: MIT, whatsapp-web.js: Apache-2.0);
no source was copied into this repo.

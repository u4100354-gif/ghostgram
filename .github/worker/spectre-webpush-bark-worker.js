/**
 * Spectre Web Push -> Bark (Apple APNs) Cloudflare Worker
 * =======================================================
 * Free tier: 100,000 pushes/day. Zero KV/DB needed. Zero Telegram login on server.
 *
 * Setup (3 minutes):
 * 1. Install "Bark" from the iOS App Store and copy your push URL, e.g.:
 *      https://api.day.app/YOUR_BARK_DEVICE_KEY
 * 2. Create a new Worker at https://dash.cloudflare.com -> Workers & Pages -> Create Worker,
 *    paste this entire file, and Deploy.
 * 3. In Worker Settings -> Variables and Secrets, add 2 encrypted secrets:
 *      BARK_URL      = https://api.day.app/YOUR_BARK_DEVICE_KEY
 *      SECRET_TOKEN  = <any long random string you invent, e.g. 32+ chars>
 * 4. In Spectre -> Settings -> Spectre -> Notifications & Battery:
 *      Paste:  https://<your-worker>.workers.dev/push?token=<YOUR_SECRET_TOKEN>
 *      Tap "Connect Web Push", then "Send Test Push to Bark".
 *
 * Security model:
 * - Your Telegram session NEVER logs in on this Worker.
 * - Telegram servers encrypt each push with this Worker's P-256 public key (RFC 8291 aes128gcm
 *   or draft-04 aesgcm). The Worker decrypts it in memory and sends it directly to your Bark URL
 *   with a deep-link `ghostgram://open-chat?...` that opens the exact chat in Spectre.
 */

// MARK: - Deterministic P-256 Key Derivation (Zero KV / Zero Manual Keygen)

const P256_P = 0xffffffff00000001000000000000000000000000ffffffffffffffffffffffffn;
const P256_N = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551n;
const P256_GX = 0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296n;
const P256_GY = 0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5n;

function modP(a) {
  const r = a % P256_P;
  return r >= 0n ? r : r + P256_P;
}

function modInvP(a) {
  // Fermat's little theorem: a^(p-2) mod p
  let base = modP(a);
  let exp = P256_P - 2n;
  let result = 1n;
  while (exp > 0n) {
    if (exp & 1n) result = (result * base) % P256_P;
    base = (base * base) % P256_P;
    exp >>= 1n;
  }
  return result;
}

function ecDouble(p) {
  if (!p) return null;
  const [x1, y1] = p;
  if (y1 === 0n) return null;
  const s = modP((3n * x1 * x1 - 3n) * modInvP(2n * y1));
  const x3 = modP(s * s - 2n * x1);
  const y3 = modP(s * (x1 - x3) - y1);
  return [x3, y3];
}

function ecAdd(p, q) {
  if (!p) return q;
  if (!q) return p;
  const [x1, y1] = p;
  const [x2, y2] = q;
  if (x1 === x2) {
    if (modP(y1 + y2) === 0n) return null;
    return ecDouble(p);
  }
  const s = modP((y2 - y1) * modInvP(x2 - x1));
  const x3 = modP(s * s - x1 - x2);
  const y3 = modP(s * (x1 - x3) - y1);
  return [x3, y3];
}

function ecMulBase(k) {
  let result = null;
  let addend = [P256_GX, P256_GY];
  let scalar = k;
  while (scalar > 0n) {
    if (scalar & 1n) result = ecAdd(result, addend);
    addend = ecDouble(addend);
    scalar >>= 1n;
  }
  return result;
}

function bytesToBigInt(bytes) {
  let n = 0n;
  for (const b of bytes) n = (n << 8n) | BigInt(b);
  return n;
}

function bigIntToBytes32(n) {
  const out = new Uint8Array(32);
  let v = n;
  for (let i = 31; i >= 0; i--) {
    out[i] = Number(v & 0xffn);
    v >>= 8n;
  }
  return out;
}

function b64uEncode(bytes) {
  let bin = "";
  for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}

function b64uDecode(str) {
  const norm = str.replace(/-/g, "+").replace(/_/g, "/");
  const pad = norm.length % 4 ? "=".repeat(4 - (norm.length % 4)) : "";
  const bin = atob(norm + pad);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

function concatBytes(...arrays) {
  let total = 0;
  for (const a of arrays) total += a.length;
  const out = new Uint8Array(total);
  let offset = 0;
  for (const a of arrays) {
    out.set(a, offset);
    offset += a.length;
  }
  return out;
}

async function sha256(str) {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(str)));
}

let cachedKeys = null;
let cachedTokenHash = null;

async function deriveKeys(secretToken) {
  if (cachedKeys && cachedTokenHash === secretToken) return cachedKeys;
  const dRaw = await sha256(`${secretToken}:spectre-ecdh-p256-v1`);
  const dScalar = (bytesToBigInt(dRaw) % (P256_N - 1n)) + 1n;
  const [qx, qy] = ecMulBase(dScalar);

  const dBytes = bigIntToBytes32(dScalar);
  const xBytes = bigIntToBytes32(qx);
  const yBytes = bigIntToBytes32(qy);
  const pubRaw = concatBytes(new Uint8Array([0x04]), xBytes, yBytes);
  const authBytes = (await sha256(`${secretToken}:spectre-auth-v1`)).slice(0, 16);

  const privateKey = await crypto.subtle.importKey(
    "jwk",
    {
      kty: "EC",
      crv: "P-256",
      d: b64uEncode(dBytes),
      x: b64uEncode(xBytes),
      y: b64uEncode(yBytes),
      ext: true,
    },
    { name: "ECDH", namedCurve: "P-256" },
    false,
    ["deriveBits"]
  );

  cachedKeys = {
    privateKey,
    pubRaw,
    p256dh: b64uEncode(pubRaw),
    authBytes,
    auth: b64uEncode(authBytes),
  };
  cachedTokenHash = secretToken;
  return cachedKeys;
}

// MARK: - Web Push Decryption (RFC 8291 aes128gcm + Draft-04 aesgcm)

async function hmacSha256(keyBytes, data) {
  const key = await crypto.subtle.importKey(
    "raw",
    keyBytes,
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );
  return new Uint8Array(await crypto.subtle.sign("HMAC", key, data));
}

async function hkdfExpand(prk, info, length) {
  const t = await hmacSha256(prk, concatBytes(info, new Uint8Array([1])));
  return t.slice(0, length);
}

async function ecdhSharedSecret(privateKey, peerPublicRaw) {
  const peerKey = await crypto.subtle.importKey(
    "raw",
    peerPublicRaw,
    { name: "ECDH", namedCurve: "P-256" },
    false,
    []
  );
  const bits = await crypto.subtle.deriveBits({ name: "ECDH", public: peerKey }, privateKey, 256);
  return new Uint8Array(bits);
}

async function decryptAes128Gcm(body, keys) {
  // RFC 8291 / RFC 8188 header: salt(16) || rs(4) || idlen(1) || keyid(idlen) || ciphertext
  if (body.length < 21) throw new Error("aes128gcm payload too short");
  const salt = body.slice(0, 16);
  const idLen = body[20];
  const headerLen = 21 + idLen;
  if (body.length <= headerLen + 16) throw new Error("aes128gcm ciphertext too short");

  const senderPubRaw = body.slice(21, headerLen);
  const ciphertext = body.slice(headerLen);

  const sharedSecret = await ecdhSharedSecret(keys.privateKey, senderPubRaw);
  const prkKey = await hmacSha256(keys.authBytes, sharedSecret);
  const keyInfo = concatBytes(
    new TextEncoder().encode("WebPush: info\0"),
    keys.pubRaw,
    senderPubRaw
  );
  const ikm = await hkdfExpand(prkKey, keyInfo, 32);

  const prk = await hmacSha256(salt, ikm);
  const cek = await hkdfExpand(prk, new TextEncoder().encode("Content-Encoding: aes128gcm\0"), 16);
  const nonce = await hkdfExpand(prk, new TextEncoder().encode("Content-Encoding: nonce\0"), 12);

  const aesKey = await crypto.subtle.importKey("raw", cek, { name: "AES-GCM" }, false, ["decrypt"]);
  const plain = new Uint8Array(await crypto.subtle.decrypt({ name: "AES-GCM", iv: nonce }, aesKey, ciphertext));

  // RFC 8188 delimiter: strip trailing 0x00 bytes, then the 0x02 final-record delimiter
  let end = plain.length;
  while (end > 0 && plain[end - 1] === 0) end--;
  if (end > 0 && (plain[end - 1] === 2 || plain[end - 1] === 1)) end--;
  return plain.slice(0, end);
}

function parseHeaderParam(headerValue, paramName) {
  if (!headerValue) return null;
  const re = new RegExp(`(?:^|[;,\\s])${paramName}=([^;,\\s]+)`);
  const match = headerValue.match(re);
  return match ? match[1].replace(/^"|"$/g, "") : null;
}

function uint16BE(n) {
  return new Uint8Array([(n >> 8) & 0xff, n & 0xff]);
}

async function decryptAesGcmDraft(body, headers, keys) {
  // Draft-04 aesgcm: Encryption: salt=... ; Crypto-Key: dh=...
  const saltB64 = parseHeaderParam(headers.get("Encryption"), "salt");
  const dhB64 = parseHeaderParam(headers.get("Crypto-Key"), "dh");
  if (!saltB64 || !dhB64) throw new Error("Missing Encryption/Crypto-Key headers for aesgcm");

  const salt = b64uDecode(saltB64);
  const senderPubRaw = b64uDecode(dhB64);
  const sharedSecret = await ecdhSharedSecret(keys.privateKey, senderPubRaw);

  const prkKey = await hmacSha256(keys.authBytes, sharedSecret);
  const ikm = await hkdfExpand(prkKey, new TextEncoder().encode("Content-Encoding: auth\0"), 32);

  const context = concatBytes(
    new TextEncoder().encode("P-256\0"),
    uint16BE(keys.pubRaw.length),
    keys.pubRaw,
    uint16BE(senderPubRaw.length),
    senderPubRaw
  );
  const prk = await hmacSha256(salt, ikm);
  const cek = await hkdfExpand(prk, concatBytes(new TextEncoder().encode("Content-Encoding: aesgcm\0"), context), 16);
  const nonce = await hkdfExpand(prk, concatBytes(new TextEncoder().encode("Content-Encoding: nonce\0"), context), 12);

  const aesKey = await crypto.subtle.importKey("raw", cek, { name: "AES-GCM" }, false, ["decrypt"]);
  const plain = new Uint8Array(await crypto.subtle.decrypt({ name: "AES-GCM", iv: nonce }, aesKey, body));

  // Draft-04 padding: first 2 bytes BE length of leading zero padding
  if (plain.length < 2) return plain;
  const padLen = (plain[0] << 8) | plain[1];
  return plain.slice(2 + padLen);
}

// MARK: - Telegram Payload Parsing & Bark Forwarding

function buildSpectreOpenUrl(custom) {
  const params = new URLSearchParams();
  if (custom.from_id) params.set("from_id", String(custom.from_id));
  else if (custom.chat_id) params.set("chat_id", String(custom.chat_id));
  else if (custom.channel_id) params.set("channel_id", String(custom.channel_id));
  else if (custom.encryption_id) params.set("encryption_id", String(custom.encryption_id));

  if (custom.msg_id) params.set("msg_id", String(custom.msg_id));
  if (custom.thread_id) params.set("thread_id", String(custom.thread_id));
  const qs = params.toString();
  return qs ? `ghostgram://open-chat?${qs}` : "ghostgram://";
}

function formatTelegramPayload(payload) {
  const root = payload.data && typeof payload.data === "object" ? payload.data : payload;
  const custom = root.custom && typeof root.custom === "object" ? root.custom : {};
  const locKey = String(root.loc_key || "");
  const args = Array.isArray(root.loc_args) ? root.loc_args : [];

  // Ignore silent read-sync / badge-only / muted pings with no alert content
  if (locKey === "READ_HISTORY" || locKey === "PING" || root.mute === "1" || root.mute === 1) {
    return null;
  }

  let title = root.title ? String(root.title) : "";
  let body = root.description ? String(root.description) : "";

  if (!title && args.length > 0) {
    title = String(args[0]);
  }
  if (!body) {
    if (args.length >= 2) {
      body = args.slice(1).join(": ");
    } else if (locKey.includes("PHOTO")) {
      body = "📷 Фото";
    } else if (locKey.includes("VIDEO_NOTE") || locKey.includes("ROUND")) {
      body = "🎥 Видеосообщение";
    } else if (locKey.includes("VIDEO")) {
      body = "🎥 Видео";
    } else if (locKey.includes("VOICE") || locKey.includes("AUDIO")) {
      body = "🎤 Голосовое сообщение";
    } else if (locKey.includes("STICKER")) {
      body = "🎨 Стикер";
    } else if (locKey.includes("DOC")) {
      body = "📎 Файл";
    } else if (locKey.includes("CALL")) {
      body = "📞 Входящий звонок";
    } else if (locKey.includes("REACT")) {
      body = "✨ Новая реакция";
    } else {
      body = "Новое сообщение";
    }
  }

  if (!title) title = "Spectre";
  const groupPeer = custom.channel_id || custom.chat_id || custom.from_id || "general";

  return {
    title,
    body,
    group: `spectre-${groupPeer}`,
    url: buildSpectreOpenUrl(custom),
    badge: typeof root.badge === "number" ? root.badge : undefined,
  };
}

async function sendToBark(barkUrl, notification) {
  const endpoint = barkUrl.replace(/\/+$/, "");
  const body = {
    title: notification.title,
    body: notification.body,
    group: notification.group,
    url: notification.url,
    sound: "default",
    isArchive: 1,
  };
  if (typeof notification.badge === "number") {
    body.badge = notification.badge;
  }
  const resp = await fetch(endpoint, {
    method: "POST",
    headers: { "Content-Type": "application/json; charset=utf-8" },
    body: JSON.stringify(body),
  });
  return resp.ok;
}

// MARK: - Worker Entrypoint

export default {
  async fetch(request, env) {
    const reqUrl = new URL(request.url);
    const secret = (env.SECRET_TOKEN || "").trim();
    const barkUrl = (env.BARK_URL || "").trim();

    if (!secret || !barkUrl) {
      return new Response(
        JSON.stringify({ error: "Set BARK_URL and SECRET_TOKEN secrets in Cloudflare Worker settings." }),
        { status: 500, headers: { "Content-Type": "application/json" } }
      );
    }

    const token = reqUrl.searchParams.get("token") || "";
    if (token !== secret) {
      return new Response("Forbidden", { status: 403 });
    }

    const keys = await deriveKeys(secret);

    // 1) GET: return Web Push subscription JSON for Spectre's "Connect Web Push" button
    if (request.method === "GET") {
      const endpointUrl = new URL(request.url);
      endpointUrl.searchParams.delete("test");
      return new Response(
        JSON.stringify({
          endpoint: endpointUrl.toString(),
          keys: {
            p256dh: keys.p256dh,
            auth: keys.auth,
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    }

    if (request.method !== "POST") {
      return new Response("Method Not Allowed", { status: 405 });
    }

    // 2) POST ?test=1: send a test notification through Bark
    if (reqUrl.searchParams.get("test") === "1") {
      const ok = await sendToBark(barkUrl, {
        title: "Spectre Web Push",
        body: "Пуши работают (0% фона)! Нажмите, чтобы открыть Spectre.",
        group: "spectre-test",
        url: "ghostgram://open-chat?from_id=777000",
      });
      return new Response(ok ? "OK" : "Bark Error", { status: ok ? 200 : 502 });
    }

    // 3) POST from Telegram servers: decrypt RFC 8291 / draft-04 Web Push & forward to Bark
    try {
      const rawBody = new Uint8Array(await request.arrayBuffer());
      const encoding = (request.headers.get("Content-Encoding") || "").toLowerCase();
      let plainBytes;

      if (encoding.includes("aes128gcm")) {
        plainBytes = await decryptAes128Gcm(rawBody, keys);
      } else if (encoding.includes("aesgcm")) {
        plainBytes = await decryptAesGcmDraft(rawBody, request.headers, keys);
      } else {
        plainBytes = rawBody;
      }

      const jsonText = new TextDecoder().decode(plainBytes);
      const parsed = JSON.parse(jsonText);
      const formatted = formatTelegramPayload(parsed);

      if (formatted) {
        await sendToBark(barkUrl, formatted);
      }
      return new Response("OK", { status: 201 });
    } catch (err) {
      // Return 200/201 or 204 so Telegram does not drop the push subscription on transient parse hiccups
      console.error("Spectre WebPush error:", err);
      return new Response("Accepted", { status: 202 });
    }
  },
};

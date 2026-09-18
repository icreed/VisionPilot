import {
  createCipheriv,
  createDecipheriv,
  createHash,
  randomBytes,
  timingSafeEqual,
} from 'node:crypto';

/**
 * Camera credentials at rest.
 *
 * An RTSP URL usually carries inline credentials (rtsp://admin:pw@host/stream).
 * Those are keys to a live view inside someone's premises, so they are encrypted
 * with AES-256-GCM and never leave the service layer. The API returns only
 * `redactedUrl`.
 */

const ALGORITHM = 'aes-256-gcm';
const IV_BYTES = 12; // 96-bit nonce, the GCM standard
const KEY_BYTES = 32;

function loadKey(keyHex?: string): Buffer {
  const hex = keyHex ?? process.env.CREDENTIAL_ENCRYPTION_KEY;
  if (!hex) {
    throw new Error(
      'CREDENTIAL_ENCRYPTION_KEY is not set. Generate one with: openssl rand -hex 32',
    );
  }
  const key = Buffer.from(hex, 'hex');
  if (key.length !== KEY_BYTES) {
    throw new Error(
      `CREDENTIAL_ENCRYPTION_KEY must be ${KEY_BYTES} bytes (64 hex chars); got ${key.length}`,
    );
  }
  return key;
}

/** Returns `base64(iv):base64(authTag):base64(ciphertext)`. */
export function encryptSecret(plaintext: string, keyHex?: string): string {
  const key = loadKey(keyHex);
  const iv = randomBytes(IV_BYTES);
  const cipher = createCipheriv(ALGORITHM, key, iv);
  const ciphertext = Buffer.concat([
    cipher.update(plaintext, 'utf8'),
    cipher.final(),
  ]);
  const tag = cipher.getAuthTag();
  return [
    iv.toString('base64'),
    tag.toString('base64'),
    ciphertext.toString('base64'),
  ].join(':');
}

export function decryptSecret(payload: string, keyHex?: string): string {
  const key = loadKey(keyHex);
  const parts = payload.split(':');
  if (parts.length !== 3) {
    throw new Error('Malformed encrypted payload (expected iv:tag:ciphertext)');
  }
  const [ivB64, tagB64, dataB64] = parts as [string, string, string];
  const decipher = createDecipheriv(
    ALGORITHM,
    key,
    Buffer.from(ivB64, 'base64'),
  );
  // Throws on tampering — GCM authenticates the ciphertext.
  decipher.setAuthTag(Buffer.from(tagB64, 'base64'));
  return Buffer.concat([
    decipher.update(Buffer.from(dataB64, 'base64')),
    decipher.final(),
  ]).toString('utf8');
}

/**
 * Strip userinfo from a stream URL for display.
 * `rtsp://admin:hunter2@10.0.0.5:554/h264` -> `rtsp://10.0.0.5:554/h264`
 *
 * Falls back to a regex for URLs that `new URL()` rejects (some NVRs emit
 * non-standard RTSP paths), and returns a generic placeholder if even that fails
 * so we can never accidentally surface a password.
 */
export function redactStreamUrl(url: string): string {
  try {
    const parsed = new URL(url);
    parsed.username = '';
    parsed.password = '';
    return parsed.toString();
  } catch {
    const stripped = url.replace(/:\/\/[^@/]*@/, '://');
    return stripped === url && /@/.test(url) ? '<hidden stream url>' : stripped;
  }
}

/** SHA-256 hex. Used for API keys and refresh tokens (never for passwords). */
export function sha256Hex(value: string): string {
  return createHash('sha256').update(value).digest('hex');
}

/** Constant-time compare of two hex digests. */
export function safeCompareHex(a: string, b: string): boolean {
  const ab = Buffer.from(a, 'hex');
  const bb = Buffer.from(b, 'hex');
  if (ab.length !== bb.length || ab.length === 0) return false;
  return timingSafeEqual(ab, bb);
}

/** Opaque API key for connectors: `vp_<prefix>_<secret>`. */
export function generateApiKey(): {
  token: string;
  prefix: string;
  hash: string;
} {
  const prefix = randomBytes(4).toString('hex');
  const secret = randomBytes(24).toString('base64url');
  const token = `vp_${prefix}_${secret}`;
  return { token, prefix, hash: sha256Hex(token) };
}

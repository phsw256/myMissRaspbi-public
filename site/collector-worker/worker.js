/**
 * Cloudflare Worker collector for myMissRaspbi public blind ballot.
 *
 * Endpoints:
 *   POST /api/submit  (public, CORS-enabled, schema-validated, writes to KV)
 *   GET  /api/pull    (admin-only, requires `Authorization: Bearer <ADMIN_PULL_TOKEN>`)
 *   GET  /api/health  (public liveness check)
 *
 * Bindings (configured in wrangler.toml & Cloudflare dashboard/secrets):
 *   - env.BALLOT_KV         : KV Namespace storing submissions (`sub:<ts>:<submission_id>`)
 *   - env.ADMIN_PULL_TOKEN  : Secret bearer token used ONLY by the PC pull script
 *   - env.ALLOWED_ORIGIN    : Optional exact Origin (e.g. "https://<user>.github.io"), defaults to "*"
 */

const MAX_BODY_BYTES = 131072; // 128 KiB
const MAX_VOTES_PER_SUBMISSION = 200;
const VALID_CHOICES = new Set(["left", "right", "both", "neither", null]);
const ID_RE = /^[A-Za-z0-9_:-]{3,80}$/;
const SHA256_RE = /^[0-9a-f]{64}$/;

function corsHeaders(env, request) {
  const rawAllowed = (env.ALLOWED_ORIGIN || "*").trim();
  const origin = (request.headers.get("Origin") || "").trim();
  let acao = "*";
  if (rawAllowed !== "*") {
    const allowedList = rawAllowed
      .split(",")
      .map((item) => item.trim())
      .filter(Boolean);
    if (allowedList.includes(origin)) {
      acao = origin;
    } else {
      acao = allowedList[0] || "*";
    }
  }
  return {
    "Access-Control-Allow-Origin": acao,
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Authorization",
    "Access-Control-Max-Age": "86400",
    Vary: "Origin",
  };
}

function jsonResp(status, data, env, request) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      ...corsHeaders(env, request),
    },
  });
}

function validateSubmission(body) {
  if (!body || typeof body !== "object" || Array.isArray(body)) {
    return "Payload must be a JSON object.";
  }
  if (body.schema_version !== "public-ballot-submission-v1") {
    return "Unsupported schema_version.";
  }
  if (typeof body.submission_id !== "string" || !ID_RE.test(body.submission_id)) {
    return "Invalid submission_id.";
  }
  if (typeof body.participant_id !== "string" || !ID_RE.test(body.participant_id)) {
    return "Invalid participant_id.";
  }
  if (body.nickname !== undefined && (typeof body.nickname !== "string" || body.nickname.length > 32)) {
    return "Invalid nickname (max 32 chars).";
  }
  if (!Array.isArray(body.votes) || body.votes.length < 1 || body.votes.length > MAX_VOTES_PER_SUBMISSION) {
    return `votes must contain 1..${MAX_VOTES_PER_SUBMISSION} entries.`;
  }

  const seenPairs = new Set();
  for (const v of body.votes) {
    if (!v || typeof v !== "object") return "Each vote must be an object.";
    if (typeof v.pair_id !== "string" || !ID_RE.test(v.pair_id)) return "Invalid pair_id.";
    if (seenPairs.has(v.pair_id)) return `Duplicate pair_id: ${v.pair_id}`;
    seenPairs.add(v.pair_id);
    if (typeof v.content_sha256 !== "string" || !SHA256_RE.test(v.content_sha256)) {
      return `Invalid content_sha256 for ${v.pair_id}`;
    }
    const fit = v.fit === undefined ? null : v.fit;
    const pref = v.preference === undefined ? null : v.preference;
    if (!VALID_CHOICES.has(fit) || !VALID_CHOICES.has(pref)) {
      return `Invalid choice value for ${v.pair_id}`;
    }
    if (!fit && !pref) {
      return `Vote ${v.pair_id} must include fit or preference.`;
    }
    if (v.note !== undefined && (typeof v.note !== "string" || v.note.length > 500)) {
      return `Note too long for ${v.pair_id} (max 500 chars).`;
    }
    if (!v.presentation || typeof v.presentation !== "object" || typeof v.presentation.flipped !== "boolean") {
      return `Missing presentation.flipped for ${v.pair_id}`;
    }
  }
  return null;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: corsHeaders(env, request) });
    }

    if (url.pathname === "/api/health" && request.method === "GET") {
      return jsonResp(200, { ok: true, service: "mymissraspbi-public-ballot-collector" }, env, request);
    }

    if (url.pathname === "/api/submit" && request.method === "POST") {
      const contentLength = Number(request.headers.get("Content-Length") || "0");
      if (contentLength > MAX_BODY_BYTES) {
        return jsonResp(413, { error: "Payload too large." }, env, request);
      }
      const raw = await request.text();
      if (new TextEncoder().encode(raw).byteLength > MAX_BODY_BYTES) {
        return jsonResp(413, { error: "Payload too large." }, env, request);
      }
      let payload;
      try {
        payload = JSON.parse(raw);
      } catch (_) {
        return jsonResp(400, { error: "Invalid JSON." }, env, request);
      }

      const err = validateSubmission(payload);
      if (err) {
        return jsonResp(400, { error: err }, env, request);
      }

      const receivedAt = new Date().toISOString();
      const record = {
        received_at: receivedAt,
        submission_id: payload.submission_id,
        payload,
      };
      // Keyed by anonymous participant_id so per-question auto-sync overwrites cleanly
      // with the visitor's latest complete ballot snapshot instead of bloating KV.
      const key = `sub:${payload.participant_id}`;
      await env.BALLOT_KV.put(key, JSON.stringify(record));

      return jsonResp(
        201,
        {
          ok: true,
          submission_id: payload.submission_id,
          vote_count: payload.votes.length,
          received_at: receivedAt,
        },
        env,
        request
      );
    }

    if (url.pathname === "/api/pull" && request.method === "GET") {
      const token = (env.ADMIN_PULL_TOKEN || "").trim();
      const auth = request.headers.get("Authorization") || "";
      if (!token || auth !== `Bearer ${token}`) {
        return jsonResp(401, { error: "Unauthorized." }, env, request);
      }

      const limit = Math.max(1, Math.min(100, Number(url.searchParams.get("limit") || "50")));
      const cursor = url.searchParams.get("cursor") || undefined;
      const listed = await env.BALLOT_KV.list({ prefix: "sub:", limit, cursor });

      const items = [];
      for (const entry of listed.keys) {
        const val = await env.BALLOT_KV.get(entry.name);
        if (val) {
          try {
            items.push(JSON.parse(val));
          } catch (_) {
            // skip malformed entry
          }
        }
      }

      return jsonResp(
        200,
        {
          items,
          list_complete: listed.list_complete,
          cursor: listed.list_complete ? null : listed.cursor,
        },
        env,
        request
      );
    }

    return jsonResp(404, { error: "Not found." }, env, request);
  },
};

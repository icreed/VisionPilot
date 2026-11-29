// k6 variant of the sessions scenario (HTTP only). Same pass criteria as criteria.json.
//   k6 run -e BASE_URL=https://staging.example.com -e USERS_FILE=users.json tools/loadtest/sessions.k6.js
// users.json: [{"email": "...", "password": "..."}, ...] for load test accounts only.
import http from "k6/http";
import { check, sleep } from "k6";
import { SharedArray } from "k6/data";

const users = new SharedArray("users", () => JSON.parse(open(__ENV.USERS_FILE || "users.json")));

export const options = {
  scenarios: {
    sessions: {
      executor: "ramping-vus",
      stages: [
        { duration: "10m", target: 30000 },
        { duration: "20m", target: 30000 },
        { duration: "2m", target: 0 },
      ],
    },
  },
  // Keep in step with tools/loadtest/criteria.json (sessions).
  thresholds: {
    "http_req_duration{name:list_events}": ["p(95)<300"],
    http_req_failed: ["rate<0.001"],
  },
};

export default function () {
  const user = users[(__VU - 1) % users.length];
  const login = http.post(
    `${__ENV.BASE_URL}/api/auth/login`,
    JSON.stringify({ email: user.email, password: user.password }),
    { headers: { "Content-Type": "application/json" }, tags: { name: "login" } },
  );
  if (!check(login, { "login ok": (r) => r.status === 200 })) return;
  const headers = { Authorization: `Bearer ${login.json("accessToken")}` };
  let cursor = null;
  for (let i = 0; i < 20; i++) {
    const url = `${__ENV.BASE_URL}/api/events?limit=25${cursor ? `&cursor=${cursor}` : ""}`;
    const res = http.get(url, { headers, tags: { name: "list_events" } });
    check(res, { "events ok": (r) => r.status === 200 });
    cursor = res.json("nextCursor");
    if (!cursor) break;
    sleep(2);
  }
}

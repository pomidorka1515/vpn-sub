# Public API Documentation  
  
## Introduction  
Authentication: a cookie named 'auth_token'.  
Cookie is httponly, samesite=lax, secure=True  
  
## Root URI (subject to change)  
`{domain}/{uri}/webapi` where `domain` is your domain and `uri` is the configured subscription root (for example, `sub`).  
  
## Response format  
Except for the successful `GET /updates` SSE stream, responses follow this pattern:  
```jsonc  
// HTTP x  
{  
    "success": true, // boolean  
    "msg": null, // str on error/success (varies), null on success  
    "obj": null, // any object or null  
    "_": "..." // optional random string from funny_strings  
}  
```  
The `_` field is present in success and error responses when `funny_strings` is configured and non-empty; otherwise it is omitted.  
It does really not serve a purpose.  

Missing authorization:  
```jsonc  
// HTTP 401  
{  
    "success": false,  
    "msg": "Invalid auth token.",  
    "obj": null  
}  
```  
Rate limiting:  
Every `Rate limit` field in routes are in requests / min.  
These limits apply per route and client IP in a fixed one-minute window. A limit-exceeded response includes `Retry-After` with the number of seconds until the next window, rounded up. The subscription endpoint has separate buckets per `token` query parameter and per client IP; their defaults are 60 and 6000 requests per minute respectively, and both are configurable. Missing tokens share one token bucket.

Responses from ordinary rate-limited routes include advisory `X-RateLimit-Limit`, `X-RateLimit-Remaining`, and `X-RateLimit-Reset` headers: the configured request count, the estimated remaining requests after this request, and seconds until the local window resets (rounded up). `X-RateLimit-Scope` is `route`, `subscription:ip`, or `subscription:token`. For subscriptions, the headers describe the checked bucket with the lowest remaining fraction, or the bucket that denied the request. These are process-local estimates, not guarantees: Redis reconciliation or concurrent requests may cause earlier rejection. If the snapshot is unavailable, the headers are omitted. They do not change enforcement or replace `Retry-After`. The separate admin authentication lockout is not represented by these headers.
Rate-limit store failures do not produce a store-generated HTTP 429; the process-local limiter remains active and the request proceeds when its local bucket allows it.  
Response:  
```jsonc  
// HTTP 429  
{  
    "success": false,  
    "msg": "Too many requests.",  
    "obj": null  
}  
```  
Error:  
```jsonc  
// HTTP 500  
{  
    "success": false,  
    "msg": "Internal server error",  
    "obj": null  
}  
```  
  
Errors use the same response shape and semantic HTTP status codes. Validation failures return HTTP 400, missing resources return HTTP 404, conflicts return HTTP 409, and panel failures return HTTP 502. Unexpected failures always return the fixed message above.  
  
## Endpoints  
  
---  
  
### POST /register  
Description: Register a new account with an invite code.  
The registration form first checks the code with `POST /validate-code`. Until a valid code is confirmed, username validation and registration submission are disabled. Input checks are debounced by 400 ms, not continuously polled. Editing the code immediately invalidates the previous confirmation.  
Preflight checks do not reserve or consume a use. Registration checks the code again and consumes it transactionally; a code can become unavailable between preflight and registration.  
Rate limit: 5  
Authentication: none (must NOT have an auth_token cookie set)  
Body:  
```jsonc  
{  
    "username": "", // str, only A-Z a-z 0-9 _ - allowed  
    "password": "", // str  
    "code": "", // str, invite code  
    "name": "" // str, display name  
}  
```  
Response (success):  
```jsonc  
// HTTP 201  
{  
    "success": true,  
    "msg": "Created",  
    "obj": {  
        "username": "", // internal username (web_xxxxx)  
        "fingerprint": "", // assigned TLS fingerprint
        "limit": 0, "wl_limit": 0, "time": 0
    }  
}  
```  
Response (error):  
```jsonc  
// HTTP 404  
{"success": false, "msg": "Invalid code", "obj": null}  
// HTTP 409  
{"success": false, "msg": "Username exists", "obj": null}  
// HTTP 400  
{"success": false, "msg": "Missing 'username' key in JSON.", "obj": null}  
```  
  
---  
  
### POST /login  
Description: Log in using username and password. Sets a separate auth_token cookie (30 days).  
Rate limit: 10  
Authentication: none  
Body:  
```jsonc  
{  
    "username": "", // str  
    "password": "" // str  
}  
```  
Response (success):  
```jsonc  
// HTTP 200, sets cookie 'auth_token'  
{  
    "success": true,  
    "msg": "Successful login",  
    "obj": {  
        "username": "" // the username you logged in with  
    }  
}  
```  
Response (error):  
```jsonc  
// HTTP 401  
{"success": false, "msg": "Invalid credentials.", "obj": null}  
// HTTP 400  
{"success": false, "msg": "Missing 'username' key in JSON.", "obj": null}  
```  
  
---  
  
### POST /bonus  
Description: Apply a bonus code to your account.  
A stored limit of 0 is no allowance, not unlimited. Added GB is always summed onto the current monthly and whitelist limits, including when they are 0.  
Expiry 0 stays unlimited and is not changed by a day grant. A lapsed finite expiry restarts from now, then the granted days are added. A still-active expiry is extended from its current timestamp. A code with 0 days does not change expiry, so it does not revive a lapsed subscription.  
The account is not re-enabled in this request. The bandwidth watcher turns time, quota, and whitelist back on on its next poll once expiry and the matching limit allow it.  
Rate limit: 15  
Authentication: cookie  
Body:  
```jsonc  
{  
    "code": "" // str, bonus code  
}  
```  
Response (success):  
```jsonc  
// HTTP 200  
{  
    "success": true,  
    "msg": null,  
    "obj": {  
        "perma": false, // bool, whether code is permanent (reusable)  
        "days": 0, // int, days on the code (0 leaves expiry unchanged)  
        "gb": 0, // int, GB added to monthly limit (0-limit users gain this quota)  
        "wl_gb": 0, // int, GB added to whitelist limit  
        "uses": 0, // int, uses left (-1 if perma)  
        "time": 0, // int, expiry unix timestamp after apply (0 = unlimited)  
        "limit": 0, // int, monthly GB limit after apply  
        "wl_limit": 0 // int, whitelist GB limit after apply  
    }  
}  
```  
Response (error):  
```jsonc  
// HTTP 404  
{"success": false, "msg": "Unknown code", "obj": null}  
{"success": false, "msg": "Unknown user", "obj": null}  
// HTTP 400  
{"success": false, "msg": "Missing 'code' key in JSON.", "obj": null}  
```  
  
---  
  
### GET /stats  
Description: Get full info about yourself.  
Rate limit: 20  
Authentication: cookie  
Body: none  
Response (success):  
```jsonc  
// HTTP 200  
{  
    "success": true,  
    "msg": null,  
    "obj": {  
        "displayname": "", // str  
        "fingerprint": "", // str, TLS fingerprint  
        "enabled": true, // bool, account active  
        "wl_enabled": true, // bool, active on whitelist locations  
        "show_whitelist": true, // bool, show all whitelist presentation for this account
        "time": 0, // int, expiry unix timestamp (0 = unlimited)  
        "online": false, // bool  
        "bandwidth": {  
            "total": {  
                "upload": 0, // int, bytes (all-time, live from panels)  
                "download": 0 // int, bytes  
            },  
            "wl_total": {  
                "upload": 0, // int, bytes (whitelist, live from panels)  
                "download": 0 // int, bytes  
            },  
            "monthly": 0, // int, bytes used this month  
            "wl_monthly": 0, // int, bytes used this month (whitelist)  
            "limit": 0, // int, GB monthly limit (0 = unlimited)  
            "wl_limit": 0 // int, GB whitelist monthly limit (0 = unlimited)  
        }  
    }  
}  
```  
Response (error):  
```jsonc  
// HTTP 404  
{"success": false, "msg": "Unknown username", "obj": null}  
```  
`show_whitelist` is presentation-only; the existing whitelist data fields remain in the API.
It is true when the current config has a dedicated whitelist panel with configured
inbounds and whitelist connection profiles, or the account has nonzero whitelist
monthly usage, live counters, or retained history (regardless of the selected chart
range). A quota or enabled status alone is not traffic. The decision is recomputed
at runtime, including in live update batches, rather than fixed at startup.
  
---  
  
### GET /updates  
Description: Live updates for the user-facing dashboard.  
Rate limit: 20 connection requests per minute, per client IP; frames do not consume additional requests.  
Authentication: `auth_token` cookie  
Body: none  
Response (success): HTTP 200, `Content-Type: text/event-stream`, `Cache-Control: no-store`, `X-Accel-Buffering: no`. Reverse proxies must allow streaming without buffering.  
  
The first successful sample sends the current account state. Each subsequent changed sample sends one complete JSON object as `data: {...}\n\n`; unchanged samples send nothing. The object uses the `/stats` `obj` schema directly, without the `success`/`msg`/`obj` envelope:  
  
```text
data: {"displayname":"Alice","fingerprint":"chrome","enabled":true,"wl_enabled":true,"time":0,"online":false,"bandwidth":{"total":{"upload":1000,"download":2000,"total":3000},"wl_total":{"upload":100,"download":200,"total":300},"monthly":3000,"wl_monthly":300,"limit":10,"wl_limit":5}}

```
  
The stream does not include device credentials.
Authentication and rate-limit failures before streaming use the normal JSON error responses and HTTP status codes.  
  
---  
  
### Devices and security

All routes require the `auth_token` cookie. Rate limits are requests per minute.
`device` is the ID from `GET /devices` and must belong to the authenticated user.

| Route | Request | Success `obj` | Limit |
| --- | --- | --- | --- |
| `GET /devices` | none | `{limit, devices: [{id, label, state, created_at, updated_at, client, platform, last_fetch_at}]}` | 30 |
| `POST /devices/create` | `{label}` | HTTP 201 `{id}` | 5 |
| `POST /devices/rename` | `{device, label}` | `null` | 10 |
| `POST /devices/reset` | `{device}` | `null` | 3 |
| `POST /devices/delete` | `{device}` | `null` | 3 |
| `GET /devices/link?device=ID` | none | `{link}` | 20 |
| `GET /devices/qr?device=ID&lang=en&happ=1` | optional `lang` (`en` or `ru`) and `happ` | PNG | 20 |
| `GET /security` | none | security status below | 30 |

Device names are 1–128 characters, not blank, and cannot contain control characters.
The limit is per account; `0` means unlimited. Reset rotates only the selected
device and keeps the login session. Deleting the last device or creating above
the limit returns 409. Established connections can persist after reset or deletion.
Links and QR responses use `Cache-Control: no-store`. Client and platform are
untrusted fetch metadata; `null` means unknown. Timestamps are Unix seconds.

Security status: `{banned, ban_started_at, ban_expires_at, strikes,
last_violation_at, reason, offending_device_id, reconciliation_pending,
detection_status, detection_checked_at, detection_heuristic,
detection_live_verified, conflict_pending, conflict_device_id}`.

`detection_status` is `unknown`, `disabled`, `degraded`, or `heuristic`.
`detection_checked_at` is the Unix time of the last source-read attempt (nullable),
not the time the browser last fetched status. `detection_heuristic` is always
true and `detection_live_verified` always false: successful API reads cannot
establish live scanner health or simultaneous connections. Missing, invalid or
stale sources reset pending windows. `conflict_pending` and its nullable slot ID
describe a current valid warning window, not a ban. Detection health and
`reconciliation_pending` are independent of `banned`. See the
[operator policy](../README.md#device-slots-and-source-only-anti-sharing).
Nullable fields are `null` when unavailable. A pending panel operation may return
502 or 503; retry/recovery must complete before the device becomes usable.
If a mutation commits but its audit write fails, HTTP 202 returns
`obj.committed: true` and `obj.audit_pending: true`; do not retry that mutation.

The old `/reset` and `/qr` endpoints and credential fields in `/stats` and
`/updates` are removed. List devices, then select an ID explicitly.

For example, after authentication, `GET /devices` returns IDs in
`obj.devices`. To replace a formerly account-wide reset, send
`POST /devices/reset` with `{"device":"DEVICE_ID"}`; then explicitly fetch
`GET /devices/link?device=DEVICE_ID` to obtain the new URL, or
`GET /devices/qr?device=DEVICE_ID` for its QR code. These paths are relative to
the public API root above. Never infer a device ID from list order, store the
link in a shared log, or retry a response marked `committed`. Registration and
ordinary stats/list responses do not reveal a subscription credential. Existing
deployed URLs remain valid through migration until their slot is reset/deleted
or account restrictions apply. Web-password reset is independent of slot reset.
  
---  
  
### POST /settings  
Description: Update your settings. All fields are optional, only provided fields are updated.  
Rate limit: 15  
Authentication: cookie  
Body:  
```jsonc  
{  
    "name": "", // OPTIONAL str, display name  
    "fingerprint": "", // OPTIONAL str, TLS fingerprint  
    "username": "", // OPTIONAL str  
    "password": "", // OPTIONAL str  
    "current_password": "" // OPTIONAL str, required when changing username or password  
}  
```  
Response (success):  
```jsonc  
// HTTP 200  
{"success": true, "msg": null, "obj": null}  
```  
Response (error):  
```jsonc  
// HTTP 400  
{"success": false, "msg": "Unknown fingerprint", "obj": null}  
{"success": false, "msg": "current_password required to change credentials", "obj": null}  
// HTTP 409  
{"success": false, "msg": "Ext username exists", "obj": null}  
```  
  
---  
  
### POST /logout  
Description: Log out, invalidate your auth_token, and delete auth cookies.  
Rate limit: 20  
Authentication: cookie  
Body: none  
Response (success):  
```jsonc  
// HTTP 200  
{  
    "success": true,  
    "msg": "Logged out",  
    "obj": null  
}  
```  
  
---  
  
### GET /fingerprints  
Description: List of available TLS fingerprints.  
Rate limit: none  
Authentication: cookie  
Body: none  
Response (success):  
```jsonc  
// HTTP 200  
{  
    "success": true,  
    "msg": null,  
    "obj": [] // ["chrome", "safari", "ios", "edge", "firefox", "qq", "360"]  
}  
```  
  
---  
  
### POST /delete  
Description: Delete your account. Irreversible.  
Rate limit: 3  
Authentication: cookie  
Body: none  
Response (success):  
```jsonc  
// HTTP 200  
{  
    "success": true,  
    "msg": "Deleted account",  
    "obj": null  
}  
```  
Response (error):  
```jsonc  
// HTTP 404  
{"success": false, "msg": "Unknown username", "obj": null}  
// HTTP 502  
{"success": false, "msg": "Panel rejected user deletion", "obj": null}  
```  
  
---  
  
### POST /validate-code  
Description: Check whether an invite code can currently be used for registration, without reserving or consuming it.  
Rate limit: 20  
Authentication: none  
Body:  
```jsonc  
{  
    "code": "invite" // required str, 1–64 characters for a valid code  
}  
```  
Response (success):  
```jsonc  
// HTTP 200  
{"success": true, "msg": null, "obj": {"valid": true}}  
```  
`valid` is true only for a registration code with remaining uses, or a permanent registration code. Unknown, exhausted, bonus, empty, and overlong code values return HTTP 200 with `valid: false`. An omitted `code` field or a non-string value returns HTTP 400. No code metadata is exposed.  
Each eligible request performs a fresh indexed SQLite lookup; results are not cached. Empty and overlong values are rejected without a lookup.  
  
---  
  
### GET /validate  
Description: Validate a username for illegal characters and availability, gated by a usable registration code.  
Rate limit: 80  
Authentication: valid registration code (an auth_token cookie is not a substitute)  
Args:  
    username: Required username to validate.  
    code: Required registration code, 1–64 characters.  
The code is checked before any username lookup and is not reserved or consumed. Bonus, exhausted, unknown, empty, overlong, or omitted codes return HTTP 403. Availability is checked against SQLite on every request, without caching.  
Response (success):  
```jsonc  
// HTTP 200  
{  
    "success": true,  
    "msg": null,  
    "obj": {  
        "MAX_LENGTH": 32, // int, maximum username length  
        "valid": true, // bool, true if no illegal chars and non-empty  
        "taken": true, // bool, username already registered  
        "sanitized": "" // str, allowed characters only, truncated to MAX_LENGTH  
    }  
}  
```  
Response (error):  
```jsonc  
// HTTP 403  
{"success": false, "msg": "Invalid code", "obj": null}  
// HTTP 400, after a valid code is supplied  
{"success": false, "msg": "'username' field is missing", "obj": null}  
```  
  
---  
  
### GET /settings/validate  
Description: Validate a username for an authenticated account's settings. Used by the dashboard when changing the login username.  
Rate limit: 80  
Authentication: cookie (must be a live session)  
Args:  
    username: Required username to validate.  
No registration code is needed. Success responses and missing-username errors have the same shape as `GET /validate`; a missing, invalid, or expired session returns HTTP 401.  
  
---  
  
### GET /profiles  
Description: Get all currently available profiles and their descriptions.  
Rate limit: 60  
Authentication: cookie  
Params:  
    lang: language. either 'en' or 'ru'  
Response (success):  
```jsonc  
// HTTP 200  
{  
    "success": true,  
    "msg": null,  
    "obj": {  
        "[ Profile Name ]": "Some long description...",  
        "[ Another Profile ]": "Another description"  
    }  
}  
```  
  
---  
  
### GET /history  
Description: Get daily bandwidth history for yourself.  
Rate limit: 30  
Authentication: cookie  
Params:  
    days: (optional) int, number of days to return (default: 30, max: 90).  
Response (success):  
```jsonc  
// HTTP 200  
{  
    "success": true,  
    "msg": null,  
    "show_whitelist": true, // same account-wide presentation rule as /stats
    "obj": [  
        {  
            "ts": 1714000000,   // int, unix timestamp (UTC midnight of the day)  
            "up": 500000000,    // int, upload bytes used this day  
            "down": 1200000000, // int, download bytes used this day  
            "wl_up": 0,         // int, whitelist upload bytes  
            "wl_down": 0        // int, whitelist download bytes  
        },  
        {  
        	// Same object, a day earlier...  
        }  
    ]  
}  
```  
Data is newest-first. Entries older than the retention window (90 days) are not returned.  

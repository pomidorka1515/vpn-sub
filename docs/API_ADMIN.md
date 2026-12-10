# Admin API Documentation  
  
## Introduction  
Authentication: `Authorization` header with the independent root machine token (`api_token`), a scoped API key, or a revocable browser token from `/admin/token`. Both raw tokens and `Bearer <token>` are accepted. Cookies alone never authorize admin API calls. These explicit, non-simple request headers protect browser API calls against CSRF; do not enable cross-origin credential sharing.  
Scoped authorization is additive: existing config credentials remain non-deletable `*` roots. See [PERMISSIONS.md](PERMISSIONS.md) for the complete catalog, route mapping, account/key management endpoints, read prerequisites, delegation limits, and the explicitly root-only Telegram/Discord boundary. Missing permission returns HTTP 403 with `obj.required_permission`; existing 401/429/503 authentication behavior is unchanged.  
`api_token` must contain at least 20 characters; use a randomly generated token. Existing shorter tokens must be replaced before loading or saving configuration.  
Missing or incorrect tokens count toward a shared per-client-IP limit across all admin API routes: 10 failures within 5 minutes trigger a 15-minute lockout. Failures return `401`; the triggering attempt and subsequent attempts (including valid tokens) return `429` with `Retry-After` seconds. Blocked requests do not extend the lockout. Successful authentication clears pending failures. Redis stores the counters and lockouts; authentication returns `503` if that store is unavailable. Client IPs use the configured trusted-proxy handling.  
Rate-limited admin browser routes return `429` with `Retry-After` seconds when the local limit is exceeded. They also provide the advisory local `X-RateLimit-*` headers described in [API.md](API.md#response-format); these do not apply to the separate admin authentication lockout above. A rate-limit store failure uses the process-local fallback and does not itself produce a `429`.
On failure, returns HTTP 401.  
  
## Root URI  
`{domain}/{uri}/{api_uri}` where `domain` is your domain.  
Example: `http://127.0.0.1/sub/adminapi/api/something`  
the `/api/` part is present in case something else is added to the admin API.  
## Response format  
Every response follows this pattern:  
```jsonc  
// HTTP x  
{  
    "success": true, // boolean  
    "msg": null, // str on error/success (varies), null or str on success  
    "obj": null, // any object or null  
    "_": "..." // optional random string from funny_strings  
}  
```  
The `_` field is present in success and error responses when `funny_strings` is configured and non-empty; otherwise it is omitted.  
It does not really serve a purpose and is omitted from all examples.  
Missing/invalid authorization:  
```jsonc  
// HTTP 401  
{  
    "success": false,  
    "msg": "Unauthorized",  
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
  
Errors preserve the response format above and use semantic HTTP status codes. Validation failures return HTTP 400, missing resources return HTTP 404, conflicts return HTTP 409, and panel failures return HTTP 502.  
  
## Endpoints  
  
---  
  
### GET /api/user/list  
Description: List all usernames.  
Authentication: header  
Body: none  
Response (success):  
```jsonc  
// HTTP 200  
{  
    "success": true,  
    "msg": null,  
    "obj": ["username1", "username2"] // list of internal usernames  
}  
```  
  
---  
  
### GET /api/user/info  
Description: Get full info about a user.  
Authentication: header  
Args:  
    user: Internal username.  
    beautify: (optional) bool-like (`1`, `true`, `yes`, `on`, `y`) to return formatted values in MB.  
Response (success):  
```jsonc  
// HTTP 200  
{  
    "success": true,  
    "msg": null,  
    "obj": { } // user info object (same shape as /webapi/stats obj)  
}  
```  
  
---  
  
### POST /api/user/add  
Description: Add a new user.  
Authentication: header  
Body:  
```jsonc  
{  
    "user": "",           // str, internal username (required, non-empty)  
    "displayname": "",    // str (required, non-empty)  
    "ext_username": "",   // OPTIONAL str or null, web UI login username  
    "ext_password": "",   // OPTIONAL str or null, web UI login password  
    "token": "",          // OPTIONAL str or null, subscription token (auto-generated if omitted)  
    "userid": "",         // OPTIONAL str or null, UUID (auto-generated if omitted)  
    "fingerprint": "",    // OPTIONAL str or null, TLS fingerprint  
    "limit": 0,           // OPTIONAL int >= 0, monthly GB limit (0 = unlimited)  
    "wl_limit": 5,        // OPTIONAL int >= 0, whitelist monthly GB limit (default: 5)  
    "time": 0             // OPTIONAL int >= 0, expiry unix timestamp (0 = unlimited)  
}  
```  
All fields are strictly type-checked. Wrong types return HTTP 400 with a descriptive message.  
Response (success):  
```jsonc  
// HTTP 201  
{  
	"success": true,  
	"msg": "Created",  
	"obj": null  
}  
```  
Response (error):  
```jsonc  
// HTTP 400  
{  
	"success": false,  
	"msg": "Ext Username too long", // or another validation error  
	"obj": null  
}  
// HTTP 409  
{  
	"success": false,  
	"msg": "Username or external username exists",  
	"obj": null  
}  
// HTTP 502  
{  
	"success": false,  
	"msg": "Panel rejected user update",  
	"obj": null  
}  
```  
  
---  
  
### POST /api/user/delete  
Description: Permanently delete a user from panels and SQLite. The retired `perma` field is rejected.  
Authentication: header  
Body:  
```jsonc  
{  
    "user": ""      // str, internal username  
}  
```  
Response (success):  
```jsonc  
// HTTP 200  
{  
	"success": true,  
	"msg": "Deleted",  
	"obj": null  
}  
```  
Response (error):  
```jsonc  
// HTTP 404  
{  
	"success": false,  
	"msg": "Unknown username",  
	"obj": null  
}  
// HTTP 502  
{  
	"success": false,  
	"msg": "Panel rejected user deletion",  
	"obj": null  
}  
```  
  
---  
  
### POST /api/user/refresh  
Description: Re-sync all users to all panels. **This can take a lot of time.**  
GET and HEAD return HTTP 405 without starting a refresh.  
Authentication: header  
Body: none  
Response (success):  
```jsonc  
// HTTP 200  
{  
	"success": true,  
	"msg": "Refreshed all users.", // or "Refresh completed with panel failures"  
	"obj": null, // or {"failed": ["user"], "succeeded": 1, "total": 2}  
}  
```  
  
Response (error):  
```jsonc  
// HTTP 502, when every user failed because a panel was unavailable  
{  
	"success": false,  
	"msg": "Panel refresh failed for all users",  
	"obj": {"failed": ["user"], "total": 1}  
}  
```  
  
```jsonc  
// HTTP 500, when a non-panel error aborts the remaining users  
{  
	"success": false,  
	"msg": "Refresh aborted",  
	"obj": {"failed": ["user"], "aborted": "user2", "succeeded": 1, "total": 3}  
}  
```  
  
---  
  
### GET /api/operations/status  
  
Description: Return operational recovery metadata, including rollback markers and partial snapshot failures.  
Authentication: header  
Body: none  
Response (success):  
```jsonc  
// HTTP 200  
{  
	"success": true,  
	"msg": null,  
	"obj": {  
		"daily_snapshot_failure": null, // or {"ts": 0, "failed": 0, "eligible": 0}  
		"rollback_failures": {"uuid": {}, "registration": {}}  
	}  
}  
```  
  
### POST /api/operations/rollback/resolve  
  
Description: Clear a rollback marker after manual repair.  
Authentication: header  
Body:  
```json  
{"kind": "uuid|registration", "user": "<username>"}  
```  
Response (success):  
```jsonc  
// HTTP 200  
{"success": true, "msg": "Resolved", "obj": null}  
```  
  
---  
### GET /api/user/onlines  
Description: Get currently online users.  
Authentication: header  
Args:  
    keyed: (optional) bool-like (`1`, `true`, `yes`, `on`, `y`) to return a dict keyed by username: ExternalUsernameOrNull instead of a list.  
Response (success):  
```jsonc  
// HTTP 200  
{  
    "success": true,  
    "msg": null,  
    "obj": {  
        "users": [], // list, or dict if keyed=1  
        "panel_health": {"node-1": "ok"} // ok, invalid, or unavailable  
    }  
}  
```  
  
---  
  
### Devices and security

Security status includes the public detection-health and conflict-window fields
documented in [API.md](API.md#devices-and-security). The optional top-level
`anti_sharing` configuration object is writable through the existing main
configuration permissions. Its durations are seconds; omitted fields use defaults.
Validation enforces ranges, `conflict_seconds > 120` and `conflict_seconds >= 2 * poll_seconds`,
`initial_ban_seconds <= max_ban_seconds <= strike_reset_seconds`.
Changes take effect without restart and reset conflict windows, not active bans.
See [operator settings and limitations](../README.md#device-slots-and-source-only-anti-sharing).

All routes require admin authorization and `user.read` plus the listed permission.
`user` is the internal username; `device` is an ID from the device list. Rate
limits are requests per minute. See [public device contracts](API.md#devices-and-security)
for response fields, limits and error semantics.

| Route | Request | Permission | Success `obj` | Limit |
| --- | --- | --- | --- | --- |
| `GET /api/user/devices?user=NAME` | none | `user.devices.read` | `{limit, devices}` | 30 |
| `POST /api/user/devices/create` | `{user, label}` | `user.devices.create` | HTTP 201 `{id}` | 5 |
| `POST /api/user/devices/rename` | `{user, device, label}` | `user.devices.rename` | `null` | 10 |
| `POST /api/user/devices/reset` | `{user, device}` | `user.devices.reset` | `null` | 3 |
| `POST /api/user/devices/delete` | `{user, device}` | `user.devices.delete` | `null` | 3 |
| `GET /api/user/devices/link?user=NAME&device=ID` | none | `user.devices.link` | `{link}` | 20 |
| `GET /api/user/devices/qr?user=NAME&device=ID` | optional `lang`, `happ` | `user.devices.link` | PNG | 20 |
| `POST /api/user/devices/limit` | `{user, limit}` | `user.devices.limit` | `null` | 10 |
| `GET /api/user/security?user=NAME` | none | `user.security.read` | security status | 30 |
| `POST /api/user/security/lift` | `{user}` | `user.security.lift` | `{reconciliation_pending}` | 5 |
| `POST /api/user/security/clear-strikes` | `{user}` | `user.security.clear_strikes` | `null` | 5 |

Limit is an integer from 0 to 9223372036854775807; 0 means unlimited. Lowering
it does not remove devices. Lifting a ban does not clear strikes; clearing strikes
does not lift a ban. Lift returns 202 when panel reconciliation remains pending.
Links and QR responses use `Cache-Control: no-store`.

The old `/api/user/reset` route and credentials in `/api/user/info` are removed.
Select a device explicitly to reset or reveal its link.
For example, call `GET /api/user/devices?user=alice`, choose an ID from
`obj.devices`, then send `POST /api/user/devices/reset` with
`{"user":"alice","device":"DEVICE_ID"}`. Reveal the replacement only when
needed with `GET /api/user/devices/link?user=alice&device=DEVICE_ID`; list and
link are independently permissioned. Do not infer a primary slot from list
order or log the returned URL. Existing `user.reset` grants do not authorize
device reset. See [permissions](PERMISSIONS.md) before updating scoped clients.
  
---  
  
### POST /api/user/update  
Description: Atomically update selected fields for a user identified by their **internal** username, with or without an external account. Omitted fields are left unchanged, including when renaming and changing every other supported field in one request. The internal username and panel identity do not change.  
Authentication: header  
Body:  
```jsonc  
{  
    "username": "",        // str, internal username (required)  
    "new_username": "",    // OPTIONAL str, rename existing external username (max 32 characters)  
    "displayname": "",     // OPTIONAL str, max 16 characters  
    "fingerprint": "",     // OPTIONAL str, must be in cfg fingerprints  
    "limit": 0,            // OPTIONAL int >= 0, monthly GB limit (0 = unlimited)  
    "used": 0,             // OPTIONAL int >= 0, absolute monthly usage in bytes  
    "wl_limit": 0,         // OPTIONAL int >= 0, whitelist monthly GB limit (0 = unlimited)  
    "wl_used": 0,          // OPTIONAL int >= 0, absolute whitelist monthly usage in bytes  
    "time": 0              // OPTIONAL int >= 0, expiry unix timestamp (0 = unlimited)  
}  
```  
Response (success):  
```jsonc  
// HTTP 200  
{"success": true, "msg": "Updated", "obj": {"updated": ["username", "displayname", "fingerprint", "time", "limit", "used", "wl_limit", "wl_used"]}}  
```  
`updated` lists supplied editable fields in the order shown above; `new_username` is reported as `username`. Supplying the current value still lists the field; no optional fields yields `updated: []`. Strings cannot be null. Names use the same sanitization as user creation; empty names after sanitization are rejected. Limits use decimal GB (1 GB = 1,000,000,000 bytes); usage uses bytes, not GB. Numeric values follow the existing integer semantics (integer strings and integral floats accepted, booleans and fractional values rejected). Limits are bounded by `(2**63 - 1) // 10**9`, usage and time by `2**63 - 1`. Send large timestamps as decimal strings when using JavaScript to avoid loss of integer precision. User info includes `time_exact`, the exact decimal string representation of `time`. The web calendar supports years through 9999; timestamps outside its range are preserved unless edited.  
`new_username` only renames an existing external username; it does not create an external account. If the user has no external username, supplying `new_username` fails the entire update with HTTP 404 (`Unknown external username`). Other supported fields can be updated without an external account.  
All-time bandwidth and historical snapshots are never changed. Passwords, tokens, UUIDs and all other unsupported fields are rejected; use `/api/user/devices/reset` to rotate a device. Changes are recorded as audit action `user_edit`, with the internal username in both `username` and `user`, and supplied values. Quota enforcement continues through the existing background watcher.
Errors: HTTP 400 for missing/invalid fields or unsupported keys; HTTP 404 for an unknown internal username or an attempt to rename a nonexistent external username; HTTP 409 for a duplicate external username or a user awaiting recovery. Validation, missing-user and uniqueness failures leave all fields unchanged. HTTP 401 for missing/invalid admin authorization. If the update commits but audit writing fails, HTTP 202 returns `obj: {"committed": true, "audit_pending": true, "updated": [...]}`; do not retry the mutation.  
  
---  
  
### GET /api/user/history  
Description: Daily bandwidth history for a user, same snapshots as `/webapi/history`.  
Authentication: header  
Args:  
    user: Internal username.  
    days: optional int, clamped to 1-90 (default 30).  
Response (success):  
```jsonc  
// HTTP 200  
{"success": true, "msg": null, "obj": [{"ts": 0, "up": 0, "down": 0, "wl_up": 0, "wl_down": 0}]}  
```  
  
---  
  
### GET /api/fingerprints  
Description: Allowed TLS fingerprints from config.  
Authentication: header  
Body: none  
Response (success):  
```jsonc  
// HTTP 200  
{"success": true, "msg": null, "obj": ["chrome", "firefox"]}  
```  
  
---  
  
### GET /api/health  
Description: Lightweight liveness check. Pings the database and reports process stats. Does not contact panels.  
Authentication: header  
Body: none  
Response (success):  
```jsonc  
// HTTP 200  
{  
	"success": true,  
	"msg": null,  
	"obj": {  
		"db": true,  
		"uptime": 432000.0, // float, process uptime in seconds  
		"memory": {"ram": 0.0, "swap": 0.0}, // float, MB  
		"threads": 12, // int  
		"degraded": false, // bool, true if a snapshot or rollback marker is set  
		"daily_snapshot_failure": null, // or {"ts": 0, "failed": 0, "eligible": 0}  
		"rollback_failures": {"uuid": {}, "registration": {}}  
	}  
}  
```  
Response (error):  
```jsonc  
// HTTP 503, database ping failed. obj has the same shape with "db": false  
{  
	"success": false,  
	"msg": "Database unavailable",  
	"obj": {"db": false}  
}  
```  
  
---  
  
## Admin UI  

Pages are mounted on the service URI, not under the admin API prefix. The login form (no Register tab) accepts the config-backed root account or a scoped account. Each account has one independent active session; a successful login replaces only that account's session and sets an HttpOnly `admin_ui` cookie on `/{uri}/admin`. The browser receives only a session-bound bearer token, kept in memory, never the machine token or a token in `localStorage`. Logout, replacement login, expiry, account changes and process restart invalidate its browser authority. The first tab manages accounts and keys; unauthorized tabs remain visible but disabled with tooltips.  

Machine credentials are intentionally independent: logout and changes to `api_admin_ui_auth` do not revoke `api_token`. If a machine token was previously disclosed (including to browsers by older releases), replace `api_token` and restart the service to revoke it. Saving a replacement alone leaves the boot-captured machine token active until restart. Browser config reads omit `api_token`; the UI field is write-only, and leaving it blank preserves the stored value.  

### GET /{uri}/admin  
Description: Admin HTML UI.  
Authentication: `admin_ui` cookie  
Body: none  
Response (success): HTML document (`admin.html`).  
Response (error): HTTP 302 to `/{uri}/admin/login`.  

### GET /{uri}/admin/login  
Description: Admin login form. Same fields as the user login form, without a Register tab.  
Authentication: none  
Body: none  
Response (success): HTML document (`admin-auth.html`).  

### POST /{uri}/admin/session  
Description: Sign in with the root or scoped admin account's username and password. Replaces only that account's session, signing out its previous browser. Rate-limited.  
Authentication: none  
Body: `{"username": "...", "password": "..."}`  
Response (success): HTTP 200 and `Set-Cookie: admin_ui=...; HttpOnly; Secure; SameSite=Lax; Path=/{uri}/admin`.  
Response (error): HTTP 401 `{"success": false, "msg": "Invalid credentials.", "obj": null}`. A missing, empty, or non-string username or password is also 401, not 500. A body that is not a JSON object is HTTP 400.  

### POST /{uri}/admin/logout  
Description: Clear the stored admin UI session and expire the cookie.  
Authentication: valid `admin_ui` cookie plus `X-Admin-CSRF` containing its browser token from `/admin/token`. Rate-limited. Invalid cookies return 401; missing or incorrect CSRF tokens return 403 without clearing the session.  
Body: none  
Response (success): HTTP 200 and `Set-Cookie: admin_ui=; Max-Age=0; Path=/{uri}/admin`.  

### GET /{uri}/admin/token  
Description: Bootstrap the admin UI. Returns a revocable, session-bound browser bearer token (not `api_token`) and the already-computed API root so the page does not guess paths. Token and `api_root` stay in memory only. API authorization checks the stored session and current UI credentials on every call.  
Authentication: `admin_ui` cookie  
Body: none  
Response (success):  
```jsonc  
// HTTP 200  
{  
	"success": true,  
	"msg": null,  
	"obj": {  
		"token": "ui.<session-bound-credential>",  
		"api_root": "/sub/privapi", // or "/sub" when api_uri is empty  
		"panels_configured": true,
		"permissions": ["*"],
		"catalog": [{"permission": "user.read", "requires": null}] // complete catalog, abbreviated here
	}  
}  
```  
Response (error): HTTP 401. The UI redirects to `/{uri}/admin/login`.  
  
---    
  
### GET /api/panel/status  
Description: Get status of one or all panels.  
Authentication: header  
Args:  
    name: (optional) Panel name. If omitted, returns status for all panels (long, blocking).  
Response (success):  
```jsonc  
// HTTP 200  
{  
    "success": true,  
    "msg": null,  
    "obj": {  
        "PanelName": {  
            "success": true,  
            "msg": "",  
            "obj": {  
                "cpu": 0,  
                "mem": {"current": 0, "total": 0}  
                // remaining 3x-ui server metrics  
            }  
        }  
        // or {"status": "unknown"} when that panel did not answer  
    }  
    // or one 3x-ui envelope if ?name= was provided  
}  
```  
Response (error):  
```jsonc  
// HTTP 404  
{  
	"success": false,  
	"msg": "panel not found",  
	"obj": null  
}  
```  
  
---  
  
### GET /api/code/list  
Description: List all bonus/invite code names. Returns names only, with no metadata.  
Authentication: header  
Body: none  
Response (success):  
```jsonc  
// HTTP 200  
{  
    "success": true,  
    "msg": null,  
    "obj": ["code1", "code2"] // list of code-name strings  
}  
```  
  
---  
  
### GET /api/code/info  
Description: Get info about a specific code.  
Authentication: header  
Args:  
    code: The code string.  
Response (success):  
```jsonc  
// HTTP 200  
{  
    "success": true,  
    "msg": null,  
    "obj": {  
        "action": "",   // str, code action type  
        "perma": false, // bool, reusable  
        "uses": 0,      // int, safe to ignore if perma == true  
                        // NOTE: this is usually omitted or -1 when perma == true  
        "days": 0,      // int  
        "gb": 0,        // int  
        "wl_gb": 0      // int  
    }  
}  
```  
Response (error):  
```jsonc  
// HTTP 404  
{  
	"success": false,  
	"msg": "Unknown code",  
	"obj": null  
}  
```  
  
---  
  
### POST /api/code/add  
Description: Create a new bonus/invite code.  
Authentication: header  
Body:  
```jsonc  
{  
    "code": "",      // str, code string (required)  
    "action": "",    // str, only 'register' or 'bonus', code action (required)  
    "perma": false,  // OPTIONAL bool-like (true, 'yes', '1', 'on', 'y'), reusable (default: false)  
    "days": 0,       // OPTIONAL int, days to add (0 leaves an existing expiry unchanged)  
    "gb": 0,         // OPTIONAL int, GB added onto the monthly limit, including a 0 limit  
    "wl_gb": 0,      // OPTIONAL int, GB added onto the whitelist limit, including a 0 limit  
    "uses": 0        // OPTIONAL int, amount of uses. ignored if perma == true, defaults to 1 use  
}  
```  
For `action: "bonus"`, a stored user limit of 0 is no allowance. Added GB is summed onto it. Expiry 0 stays unlimited. A lapsed finite expiry restarts from now before the granted days are added. A code with 0 days does not revive a lapsed expiry. Re-enable is deferred to the bandwidth watcher.  
Response (success):  
```jsonc  
// HTTP 201  
{  
	"success": true,  
	"msg": "Created",  
	"obj": null  
}  
```  
Response (error):  
```jsonc  
// HTTP 400  
{  
	"success": false,  
	"msg": "code must be a non-empty string", // or another validation error  
	"obj": null  
}  
// HTTP 409  
{  
	"success": false,  
	"msg": "code '<code>' already exists",  
	"obj": null  
}  
```  
  
---  
  
### POST /api/code/delete  
Description: Delete a code.  
Authentication: header  
Body:  
```jsonc  
{  
    "code": "" // str, code name  
}  
```  
Response (success):  
```jsonc  
// HTTP 200  
{  
	"success": true,  
	"msg": "Deleted",  
	"obj": null  
}  
```  
Response (error):  
```jsonc  
// HTTP 404  
{  
	"success": false,  
	"msg": "Unknown code",  
	"obj": null  
}  
```  
  
---  
  
### GET /api/logs/audit  
  
Description: Return the most recent audit records from the server activity log.  
Authentication: header  
Params:  
	n: number of most recent records to retrieve (optional, integer, default 50).  
       Use 0 to return all records (not recommended for very large logs).  
  
Response (success):  
```jsonc  
// HTTP 200  
{  
	"success": true,  
	"msg": null,  
	"obj": [  
		{  
			"ts": 1778089999.296969,       // float, precise timestamp  
			"date": "06.05.2026 15:44:30", // str, string in "%d.%m.%Y %H:%M:%S" format, UTC as always  
			"action": "user_add",          // str, action name
			"info": {}                     // dict, information about an action. empty if none (not null)  
		}  
		// ...  
	]  
}  
```  
Response (error):  
```jsonc  
// HTTP 400  
{  
    "success": false,  
    "msg": "'n' arg must be a positive integer, or 0 for the whole file",  
    "obj": null  
}  
```  
  
---  
  
### POST /api/state/snapshots  
Description: Get state snapshots (system + panels).  
Authorization: header  
Body:  
```jsonc  
{  
    "cutoff": 0, // int, clamp the data to a certain amount  
                 // must be > 0  
}  
```  
Response (success):  
```jsonc  
{  
  "success": true,  
  "msg": null,  
  "obj": [  
  // object list  
  {  
  
  // sorry for broken indentation  
  
  "ts": 1717200000, // int, unix timestamp at start of day (midnight UTC)  
  "host": {  
    "cpu": 23.5,           // float, current CPU usage percentage  
    "process_count": 187,  // int, total number of running processes  
    "uptime": 864000.0,    // float, system uptime in seconds (~10 days)  
    "cpu_info": {  
      "cores": 4,                       // int, number of CPU cores  
      "name": "Intel Xeon E5-2680 v4",  // str, CPU model name  
      "mhz_max": 3400.0                 // float, maximum CPU frequency in MHz  
    },  
    "loadavg": {  
      "load_1m": 0.42,  // float, load average over 1 minute  
      "load_5m": 0.38,  // float, load average over 5 minutes  
      "load_15m": 0.31  // float, load average over 15 minutes  
    },  
    "network": {  
      "sent": 1073741824,  // int, total bytes sent since boot  
      "recv": 2147483648   // int, total bytes received since boot  
    },  
    "memory": {  
      "ram": {  
        "total": 8589934592,     // int, total RAM in bytes  
        "available": 4294967296, // int, available RAM in bytes  
        "used": 4294967296       // int, used RAM in bytes  
      },  
      "swap": {  
        "total": 4294967296, // int, total swap space in bytes  
        "free": 3221225472,  // int, free swap space in bytes  
        "used": 1073741824   // int, used swap space in bytes  
      }  
    },  
    "ip": {  
      "ipv4": ["192.168.1.100", "10.0.0.5"], // array[str], IPv4 addresses  
      "ipv6": ["fe80::1", "2001:db8::1"]     // array[str], IPv6 addresses  
    },  
    "connections": {  
      "tcp": 142, // int, number of active TCP connections  
      "udp": 18   // int, number of active UDP connections  
    },  
    "app_memory": {  
      "ram": 524288000.0, // float, RSS of this process and its children, in bytes (500 MB)  
      "swap": 0.0         // float, swapped-out memory of this process and its children, in bytes  
    },  
    "app_uptime": 432000.0,  // float, application uptime in seconds (~5 days)  
    "app_thread_amount": 12, // int, total number of application threads  
    "app_threads": [  
      {  
        "tid": 1024,            // int, OS thread id  
        "name": "MainThread",   // str, kernel thread name  
        "state": "sleeping",    // str | null, psutil status  
        "cpu": 12.4,            // float | null, user + system CPU seconds  
        "ctx_switches": 4021,   // int | null, voluntary + involuntary  
        "stack": 65536          // int | null, stack reservation in bytes  
      }  
      // ...  
    ],  
    "app_gc_stats": {  
      "gc_counts": [42, 8, 1],                        // array[int], GC collection counts per generation (gen0, gen1, gen2)  
      "gc_thresholds": [700000, 10000000, 100000000], // array[int], GC thresholds per generation in bytes  
      "gc_stats": [  
        {  
          "collections": 42,  // int, number of collections for gen0  
          "collected": 1337,  // int, objects collected in gen0  
          "uncollectable": 0  // int, uncollectable objects in gen0  
        }  
        // ...  
      ]  
    }  
  },  
  "panels": {  
    "server-node-1": {  
      "cpu": 15.7,           // float, panel server CPU usage percentage  
      "cpuCores": 4,         // int, number of CPU cores on panel server  
      "logicalPro": 8,       // int, number of logical processors  
      "cpuSpeedMhz": 3100.5, // float, current CPU speed in MHz  
      "mem": {  
        "current": 536870912, // int, current memory usage in bytes (512 MB)  
        "total": 2147483648   // int, total memory in bytes (2 GB)  
      },  
      "swap": {  
        "current": 0,       // int, current swap usage in bytes  
        "total": 1073741824 // int, total swap space in bytes (1 GB)  
      },  
      "disk": {  
        "current": 53687091200, // int, Current disk usage in bytes (50 GB)  
        "total": 107374182400   // int, Total disk space in bytes (100 GB)  
      },  
      "xray": {  
        "state": "running", // str, xray service state (running/stopped/error)  
        "errorMsg": "",     // str, error message if state is error (empty if ok)  
        "version": "v1.8.4" // str, xray core version  
      },  
      "uptime": 172800,            // int, panel server uptime in seconds (~2 days)  
      "loads": [0.25, 0.30, 0.28], // array[float], Load averages (1m, 5m, 15m)  
      "tcpCount": 87,              // int, number of TCP connections  
      "udpCount": 12,              // int, number of UDP connections  
      "netIO": {  
        "up": 1048576,  // int, upload bytes in current period  
        "down": 2097152 // int, download bytes in current period  
      },  
      "netTraffic": {  
        "sent": 107374182400,  // int, total bytes sent (100 GB)  
        "recv": 536870912000   // int, total bytes received (500 GB)  
      },  
      "publicIP": {  
        "ipv4": "203.0.113.50",  // str, public IPv4 address  
        "ipv6": "2001:db8::100"  // str, public IPv6 address  
      },  
      "appStats": {  
        "threads": 24,    // int, number of application threads  
        "mem": 268435456, // int, application memory usage in bytes (256 MB)  
        "uptime": 432000  // int, application uptime in seconds (~5 days)  
      }  
    }  
    // ...  
  }  
}]  
  
}  
```  
Response (error):  
```jsonc  
{  
    "success": false,  
    "msg": "cutoff param must be higher than 0",  
    "obj": null  
}  
```  
  
---  
  
### GET /api/state/all  
Description: Latest system + per-panel info, combines 2 endpoints.  
Authorization: header  
Response (success):  
```jsonc  
{  
    "success": true,  
    "msg": null,  
    "obj": {  
        "host": {  
            // SysUtil.full_info() object, as a dict  
        },  
        "panels": {  
            "node-1": {  
                // state object, as a dict  
            }  
            // ...  
        }  
    }  
}  
```  
  
---  
  
### GET /api/state/system  
Description: Get system info from SysUtil.  
Authorization: header  
Response (success):  
```jsonc  
{  
    "success": true,  
    "msg": null,  
    "obj": {  
        // SysUtil.full_info() as a dict  
    }  
}  
```  
  
---  
  
### GET /api/state/polling  
Description: SSE stream of limited dynamic host and panel state (`Content-Type: text/event-stream`). Use `/api/state/system` or `/api/state/all` for static identity (`cpu_info`, `ip`, GC, `cpuCores`, `xray`, `publicIP`).  
Authentication: header  
Body: none  
All viewers share one sampler, with a one-second pause between samples. Sampling runs only while viewers are connected. Slow viewers receive the latest sample rather than an accumulated backlog. Each event is `data: <JSON>\n\n`, with the payload shown below; the connection begins with `retry: 2000\n\n` and sends comment heartbeats during sampling delays. Sampling failures emit `success: false` and recover on the next sample.  
Use streaming `fetch()` to send the `Authorization` header; native `EventSource` cannot set it. Reconnect after disconnection and abort the request when leaving live mode. The response disables Quart's timeout and sends `Cache-Control: no-cache` and `X-Accel-Buffering: no`. Reverse proxies must honor disabled buffering and allow an idle timeout longer than the 15-second heartbeat interval.  
CPU does not sleep. Host `cpu` is the percentage since the previous sample on this process; the first call has no baseline and returns `0.0`. Panel `cpu` is that panel host's percentage, not this process.  
Host `uptime` / `app_uptime` and panel `uptime` / `app_stats.uptime` are included because they change every poll. Host network is bytes since boot (`sent` out, `recv` in). Panel `netIO` is the instantaneous rate (bytes/s); panel `netTraffic` is totals (`sent` out, `recv` in).  
A panel that does not answer is `null`. One down panel does not fail the poll.  
Event payload (success):  
```jsonc  
// HTTP 200  
{  
    "success": true,  
    "msg": null,  
    "obj": {  
        "host": {  
            "cpu": 1.5,              // float, % since the previous sample (0.0 on the first call)  
            "process_count": 4,      // int  
            "uptime": 1000.5,        // float, seconds since boot  
            "loadavg": {  
                "load_1m": 0.1,  
                "load_5m": 0.2,  
                "load_15m": 0.3  
            },  
            "network": {"sent": 1, "recv": 2}, // int, bytes since boot (sent = out, recv = in)  
            "memory": {  
                "ram": {"total": 3, "available": 2, "used": 1}, // int, bytes  
                "swap": {"total": 0, "free": 0, "used": 0}  
            },  
            "connections": {"tcp": 5, "udp": 6},  
            "app_memory": {"ram": 7.0, "swap": 0.0}, // float, bytes  
            "app_uptime": 200.25,    // float, seconds since this process started  
            "app_thread_amount": 1,  
            "app_threads": [  
                {  
                    "tid": 1024,  
                    "name": "MainThread",  
                    "state": "sleeping",    // str | null  
                    "cpu": 12.4,            // float | null, user + system CPU seconds  
                    "ctx_switches": 4021,   // int | null  
                    "stack": 65536          // int | null, stack reservation in bytes  
                }  
            ]  
        },  
        "panels": {  
            "edge": {  
                "app_stats": {"threads": 2, "mem": 3, "uptime": 4}, // uptime: panel app seconds  
                "cpu": 12.5,                 // int | float, panel host %  
                "disk": {"current": 3, "total": 4},  
                "loads": [0.1, 0.2, 0.3],    // array[float], 1m, 5m, 15m  
                "mem": {"current": 10, "total": 20},  
                "netIO": {"up": 1, "down": 2},       // int, bytes/s  
                "netTraffic": {"sent": 9, "recv": 10}, // int, total bytes (sent = out, recv = in)  
                "swap": {"current": 1, "total": 2},  
                "tcpCount": 7,  
                "udpCount": 8,  
                "uptime": 99                 // int, panel host seconds  
            },  
            "down": null // panel did not answer  
        }  
    }  
}  
```  
  
---  
  
### POST /api/leaderboard  
Description: Get leaderboard data for a specified bandwidth type.  
Authorization: header  
Body:  
```jsonc  
{  
    "type": "total",       // str, type of bandwidth to use  
                           // allowed values: "total" (all-time), "monthly", "wl_monthly"  
    "cutoff": 0,           // OPTIONAL int, clamp the leaderboard to a certain amount,  
                           // if <= 0 or omitted, returns a leaderboard with all users  
    "displaynames": false, // OPTIONAL bool, if True, uses displaynames as dict keys  
                           // instead of internal usernames  
    "flip": false,         // OPTIONAL bool, if True, sorted in ascending order  
                           // instead of descending  
}  
```  
Response (success):  
```jsonc  
{  
    "success": true,  
    "msg": null,  
    "obj": [  
        // starts from 1  
        {"place": 1, "username": "user", "amount": 745343740637},  
        {"place": 2, "username": "name123", "amount": 338228869611}  
    ]  
}  
```  
  
---  
  
### GET /api/config/get  
Permission: any corresponding `config.read.main`, `config.read.inbounds`, or `config.read.panels` leaf. Scoped reads return only permitted sections; inbound reads also include the node catalog. Root credential/integration keys are visible only with literal `*`; the root browser still never receives `api_token`. The ETag always represents the complete config. See [permissions](PERMISSIONS.md).  
Description: Return the on-disk config object, including `$schema` and secrets. Machine-authenticated callers receive the complete object; browser-authenticated callers receive it without `api_token`. The ETag still describes the complete revision and must be treated as opaque by browsers. Do not log the body.  
Authentication: header  
Body: none  
`obj` is the config itself, not a wrapper. The content revision is the `ETag` response header, a quoted SHA-256 hex of the canonical config, not a field of `obj`. The same algorithm is used by `POST /api/config/set`. `base` accepts the quoted header or the bare hex. A whitespace-only edit is not a new revision.  
These routes are not rate-limited. Redis remains required at startup; if it later becomes unavailable, ordinary rate-limit checks use their process-local fallback. `redis.url` is one of the fields this editor writes.  
Response (success):  
```jsonc  
// HTTP 200  
// ETag: "<sha-256 hex of the canonical config>"  
{  
    "success": true,  
    "msg": null,  
    "obj": { } // config.json object, compact, key order preserved  
}  
```  
  
---  
  
### POST /api/config/set  
Description: Apply a top-level patch under the config lock, then validate the full document before any write. There is no restart endpoint.  
Authentication: header  
Body:  
```jsonc  
{  
    "base": "",    // str, ETag from GET /api/config/get, quoted or bare (required)  
    "values": { }  // object, top-level keys to replace (required)  
}  
```  
Patch rules:  
- An omitted key is unchanged.  
- A key in `values` replaces that top-level value wholesale. There is no deep merge. Editing one inbound sends the whole `profiles` object.  
- `null` deletes an optional key (`api_uri`, `fallback_domain`, `funny_strings`, `bot`, `publicbot`). `null` on a required key is HTTP 400.  
- `$schema` is not patchable. A different value is HTTP 400. The on-disk value stays.  
- Unknown top-level keys are HTTP 400.  
- `base` is checked inside the edit lock after the file is reloaded. A mismatch is HTTP 409 and no write. There is no force flag.  
- Failed validation leaves the file untouched. Disk stays indent 4.  
- A patch that does not change the document does not write, back up, or audit.  
Semantic checks, beyond the schema: every `profiles.*.node` must be a key of `nodes`. The document must also be one this process can boot: non-empty `3xui`, non-empty `api_token`, and non-empty `api_admin_ui_auth` entries. `bot` and `publicbot` may be omitted. A present object with an empty `token` is valid and does not start that bot. The schema is not tightened for that.  
A successful write is audited as `config_update`. `info.keys` is the changed key names, never the values.  
If the config commits but the audit append fails, the response is HTTP 202 with `success: true`, `obj.committed: true`, and `obj.audit_pending: true`. `obj.base` and `obj.restart` still describe this exact committed edit, even if another edit has since committed. Do not retry the patch to repair its audit; see [pending audit repair](AUDIT.md#pending-audit-repair).  
`restart` lists the keys from the table below whose value actually changed. Empty means nothing to restart. The process is not restarted. Restart is an operator action (`systemctl restart`, graceful-timeout 30).  
  
| Key | Why a restart is required |  
| --- | --- |  
| `uri` | Flask routes are registered once. Link builders read `uri` live, so new links 404 until restart. |  
| `api_uri` | Baked into the admin API prefix. `/admin/token` returns that cached root. |  
| `api_token` | Copied at bootstrap. Saving a new token does not lock out this process; the next restart will. |  
| `3xui` | Panel sessions copy address, port, token, and the rest at startup. |  
| `redis` | The rate-limit client is configured once. |  
| `bot` | Token is inside TeleBot. `admin_uids` is a detached copy of `whitelist`. Adding, removing, or emptying the key takes effect on next boot: no object, or an empty token, does not start the admin bot. |  
| `publicbot` | Token captured at init. Adding, removing, or emptying the key takes effect on next boot: no object, or an empty token, does not start the public bot. |  
| `panel_alert_cooldown` | Stored on the bandwidth watcher at init. |  
| `salt` | Copied to the legacy salt. Argon2id passwords ignore it. After restart, leftover SHA256 hashes stop matching. |  
  
Live on the next request, no restart: `profiles`, `nodes`, `json_template`, `domain`, `fallback_domain`, `ping_check_url`, `provider_id`, `sub_name`, `bypass_packages`, `funny_strings`, `fingerprints`, and `api_admin_ui_auth`. Changing UI credentials revokes the stored UI session and its browser token, including the session making the edit; sign in again. Machine authentication is unaffected.  
Response (success):  
```jsonc  
// HTTP 200  
{  
    "success": true,  
    "msg": "Updated",          // or "Unchanged"  
    "obj": {  
        "base": "",            // str, new ETag  
        "restart": ["3xui"]    // array[str], changed restart keys, or []  
    }  
}  
```  
Response (error):  
```jsonc  
// HTTP 400  
{  
    "success": false,  
    "msg": "Unknown key: nope", // or a schema path, or another patch error  
    "obj": null  
}  
// HTTP 409  
{  
    "success": false,  
    "msg": "Config changed since it was loaded",  
    "obj": {  
        "base": "" // str, current ETag; re-GET  
    }  
}  
```  
  
---  
  
### GET /api/teapot  
Authentication: header; requires `health.read.teapot`.  
Description: Verify the server cannot brew coffee because it is a teapot.  
Authorization: None  
Response (success):  
```jsonc  
// HTTP 418  
{  
	"teapot": true // Or false if its feeling fancy  
}  
```  
  
---  

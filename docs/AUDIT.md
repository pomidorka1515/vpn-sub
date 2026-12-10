# Audit logs documentation  
  
## Introduction  
Audit config location is usually `../audit.jsonl` unless edited.  
Administrator account/key management records metadata only, never passwords,
key secrets, or browser/session credentials.  
Subscription hits are not logged. Existing historical hit records are retained.
HTTP access logs omit client addresses, request paths, query strings and user
agents. Status, method, protocol and byte count remain available. Verbose panel
request logs redact dynamic paths as well.
Panel rejection and parsing errors omit upstream messages and exception chains
that might contain credentials or raw addresses.
The base format is:  
```jsonc  
{  
    "ts": 1778089999.296969,       // float, precise timestamp  
    "date": "06.05.2026 15:44:30", // str, string in "%d.%m.%Y %H:%M:%S" format, UTC as always  
    "action": "user_add",          // str, action name, see below
    "info": {}                     // dict, information about an action. empty if none (not null)  
}  
```  
  
## Pending audit repair

For committed mutations, HTTP 202 with `committed: true` and `audit_pending: true` means the mutation succeeded but its audit append failed. This is not a durable pending-audit queue and there is no automatic replay or repair endpoint. Do not repeat the mutation to recreate its audit entry.

For config edits, retain the request's changed key names and the response's committed revision (`base`) and restart list in an operator incident record, without retaining secret values. Restore the audit destination, inspect the JSONL log for a possibly written entry, and manually reconcile the missing `config_update` record using the documented format and verified change details. Record any uncertainty about the original timestamp or outcome separately; the current config may already include later edits. Restart requirements still apply despite the audit failure.

## Action list  
- `user_refresh`  
- `user_delete`  
- `user_reset`  
- `user_update`  
- `user_update_params`  
- `user_add`  
- `user_update_uuid`  
- `user_consume_code`  
- `code_add`  
- `code_delete`  
- `config_update`  
- `admin_auth_create`, `admin_auth_update`, `admin_auth_delete`  
- `device_mutation`, `device_rename`, `device_limit_update`
- `security_ban_lift`, `security_strikes_clear`, `security_detection_summary`, `security_transition`
  
## Action info  

### Device and security actions

`device_mutation` contains `username`, `device_id`, and `kind`; `device_rename`
contains `username` and `device_id`; `device_limit_update` contains `username`
and `limit`. Device names, panel identities, tokens, UUIDs and links are not
included. A recovered device operation is audited when it completes. As with
other committed mutations, an audit append failure is reported separately and
is not automatically replayed.

`security_ban_lift` and `security_strikes_clear` contain only `username` and
represent separate administrative actions. A lift is recorded only when an
active ban was changed. Credential-free security events are written in the
same SQLite transaction as these state changes. They contain an account ID,
opaque event and incident IDs, fixed event kind and timestamp, not IPs,
credentials, user agents or free-form messages. Account deletion cascades to
its events. Events are pruned on startup and hourly, with a one-hour safety
margin before 90 days; a stopped process or failed database cleanup cannot
perform deletion until it runs successfully again. Database backups and panel
logs have independent retention and are not erased by this job. JSONL audit
and its backups follow their existing independent retention policy.

`security_detection_summary` contains only `from`, `to`, `valid_polls`,
`degraded_polls`, `conflicts`, `bans`, and `delivery_failures`. The fixed-size
in-memory counters saturate and are flushed at most once per five minutes;
failed appends retain counts for a later retry. They may be lost on restart,
and an uncertain append can be duplicated. No per-poll audit entry is written.
`security_transition` contains only a fixed `kind` and a validated opaque
`incident_id`. Producers insert `record_security_event` in their immediate state
transaction, then call `transition_committed` only when insertion returned true.
Repeated event kinds for the same account/incident are deduplicated using the
event primary key. Audit append failure preserves the committed state/event and
returns the existing committed-audit error; it does not replay the transition.
The deduplication window ends when event retention removes the record. Use a new
incident ID for a new episode. `security_notice` provides fixed alert bodies
with an incident reference, accepting no raw observation or exception text.

`Subscription.security_observations` is the shared volatile retention boundary:
at most 1,024 snapshots with 32 canonical addresses each. Invalid/oversized
snapshots invalidate their prior value; capacity rejection is unknown coverage,
never proof of an empty observation. Reads and writes expire old snapshots;
hourly maintenance removes idle snapshots after 23 hours, leaving a one-hour
margin before 24 hours. Shutdown clears the store; restart starts empty. It is
not persisted or included in object representations. Consumers must apply their
own shorter freshness rules; a retention limit is not evidence of fresh activity.
This does not control 3x-ui's own storage. A stopped/suspended process cannot run
cleanup until resumed. The current detector instead handles raw addresses as
bounded transient poll inputs; it does not persist them in this observation
store. Detection health remains heuristic and independent of notification
delivery and panel reconciliation; see the [operator policy](../README.md#device-slots-and-source-only-anti-sharing).

---
  
### `admin_auth_create`, `admin_auth_update`, `admin_auth_delete`  
`info` is `{id, kind, actor}`: target identity ID, `accounts` or `tokens`, and the
acting scoped identity ID (or `root` for config-backed roots). Root account/key
targets use `id: 'root'` within their respective kind. These operations use the
same committed-but-audit-pending HTTP 202 contract; retain a returned one-time
key securely and do not retry the committed operation. See [PERMISSIONS.md](PERMISSIONS.md).
  
---  
  
### `user_refresh`  
Description: A user was refreshed on all panels. This isnt logged when a user is created, see `user_add`.  
```jsonc  
{  
    "username": "" // str, internal username  
}  
```  
  
---  
  
### `user_add`  
Description: A new user was created.  
```jsonc  
{  
    "username": "",    // str, new internal username  
    "ext_username": "" // OPTIONAL str, new external username  
}  
```  
  
---  
  
### `user_delete`  
Description: A user was deleted.  
```jsonc  
{  
    "username": "" // str, internal username  
}  
```  
  
---  
  
### `user_update`  
Description: A user's status was updated.  
```jsonc  
{  
    "username": "",   // str, internal username  
    "enable": false,  // OPTIONAL bool, new status on regular panels  
    "wl_enable": true // OPTIONAL bool, new status on whitelist panels  
}  
```  
  
---  
  
### `user_update_params`  
Description: User's params were updated.  
```jsonc  
{  
    "username": "",     // str, internal username  
    "displayname": "",  // OPTIONAL str, new display name  
    "fingerprint": "",  // OPTIONAL str, new fingerprint  
    "limit": 0,         // OPTIONAL int, new limit in GB for regular panels  
    "wl_limit": 0,      // OPTIONAL int, new limit in GB for whitelist panels  
    "time": 1779009009, // OPTIONAL int, new expiry time, timestamp  
    "ext_username": ""  // OPTIONAL str, new external username  
}  
```  
  
---  
  
### `user_update_uuid`  
Legacy historical action. Account-wide UUID updates are no longer supported;
historical audit files may contain UUIDs and are not automatically rewritten.
  
---  
  
### `user_consume_code`  
Description: A user consumed a bonus code.  
```jsonc  
{  
    "days": 0,      // int, days on the code (0 leaves expiry unchanged)  
    "gb": 0,        // int, GB added onto the monthly limit, including a 0 limit  
    "wl_gb": 0,     // int, GB added onto the whitelist limit, including a 0 limit  
    "perma": false, // bool, whether the code used was permanent  
    "uses": 1,      // int, uses left after consume  
                    // NOTE: -1 when perma == true  
    "time": 0,      // int, expiry unix timestamp after apply (0 stays unlimited;  
                    // a lapsed finite expiry restarts from now, then days are added)  
    "limit": 0,     // int, GB, monthly limit after apply (0 was no allowance, not unlimited)  
    "wl_limit": 0   // int, GB, whitelist limit after apply  
}  
```  
  
---  
  
### `code_add`  
Description: A code was added.  
```jsonc  
{  
    "code": "",    // str, code name  
    "action": "",  // str, code type, 'register' or 'bonus'  
    "perma": true, // bool, permanent code or no  
    "uses": 1,     // int, amount of uses  
                   // NOTE: usually -1 (or omitted) when perma == true  
    "days": 0,     // int, amount of days  
    "gb": 0,       // int, GB  
    "wl_gb": 0     // int, GB  
}  
```  
  
---  
  
### `code_delete`  
Description: A code was deleted.  
```jsonc  
{  
    "code": "" // str, code name  
}  
```  
  
---  
  
### `config_update`  
Description: The admin config editor wrote a top-level patch. Values are not logged.  
```jsonc  
{  
    "keys": ["sub_name"] // array[str], top-level keys whose value changed  
}  
```  
  
---  

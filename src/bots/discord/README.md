# Discord
  
Discord is bundled into `vpn-sub` and runs on the application's event loop.  
Public slash commands and `/admin` use one Discord application/token.  
  
Add to `data/config.json`:  
```json
"discord": {
    "token": "your Discord bot token",
    "whitelist": [123456789012345678]
}
```
  
Omit the section or leave `token` empty to disable Discord. `whitelist` contains  
Discord user IDs allowed to use `/admin`; an empty list allows no administrators.  
Restart after changing the token or whitelist.  
Discord `/admin` is explicitly `*`-only: whitelisted Discord IDs are trusted root
operators. Scoped HTTP administrator accounts and API keys do not authorize bot
commands; non-HTTP granular permissions are intentionally unsupported. Public
user commands authorize the linked account. See [permissions](../../../docs/PERMISSIONS.md).
The admin config editor's Integrations section can add, edit, or remove this  
optional object. `data/config.json` is the only deployment config; no separate  
Discord config is loaded.  
  
Commands call the application's shared `Subscription` services directly, using  
typed service results and config snapshots. Account workflows are shared with  
WebAPI; bulk refresh shares its bounded concurrency and partial-failure handling.  
Domain errors are handled at the Discord interaction boundary. Redis rate limits  
use the runtime-owned limiter with explicit Discord user IDs. QR images and charts  
use the shared rendering pool; subscription stats are fetched fresh each time.  
  
In `/admin`, editing a user's expiry replaces the existing expiry with the entered  
number of days from the current time, not an extension of the previous expiry.  
This applies equally to future, expired, and unlimited accounts; a future expiry  
can therefore become earlier, and an unlimited account can become time-limited.  
Enter `0` to replace the expiry with unlimited. Successful timed edits display the  
resulting expiration date in UTC.  
The separate date option sets an exact UTC date and time (`YYYY-MM-DD HH:MM`),  
or `0` for unlimited. The web-login option renames an existing web account;  
it does not create one for users without a web account.  
  
Sessions and language preferences are stored in SQLite. Existing  
`data/discord-sessions.json` is imported once when Discord first starts; the  
original is retained. Login and logout keep the WebAPI's shared auth-token
semantics. Device resets preserve the web and Discord sessions.
Persisted tokens resolve directly through `user_svc.auth_token_to_user`. No session  
schema migration is needed. Discord startup is independent of API route registration.  

## Devices and security

`/sub` and `/reset` now open an explicit device selection menu, rather than
revealing or resetting account-wide credentials. Users can create, rename,
reset and delete their own slots. A link, QR code and Happ import URI are only
revealed by the selected device's link action. Reset and deletion require a
separate confirmation. Reset rotates that slot's token and UUID; other slots
and login sessions are unchanged. Established proxy connections may persist.

`/admin` → **Устройства и безопасность** asks for a username and opens the same
device controls, plus device-limit editing and distinct confirmed ban-lift and
strike-clear actions. User information no longer includes subscription secrets.
All device messages are ephemeral, including those opened in a guild. Buttons
expire after five minutes, are single-use and bind the actor and selected
account identity; public buttons also bind the current login generation. Open
a new menu after expiry, account rename or restart. Old account-reset buttons
cannot perform an account-wide reset.

The service enforces ownership, slot limits and the final-slot rule. Ban state,
expiry and strike count appear in the device menu. Slot names are not physical
identity, client/platform metadata is spoofable, and subscription fetches do not
prove proxy activity. Sharing-policy Telegram alerts are separate from Discord
availability and never block security state transitions.
  
## Upgrade from the separate bot
  
1. Stop and disable the old Discord systemd unit.  
2. Copy `discord.json`'s `public.token` to `config.json`'s `discord.token`, and  
   `private.whitelist` to `discord.whitelist`. `private.api_token` is unnecessary.  
3. Keep `discord-sessions.json` in `DIR_DATA` for the first start.  
4. Start the main service. Remove the old config/binary after checking commands.  
  
Discord language strings live in the `discord` section of `lang.jsonc`.  
The `publicbot` section's English/Russian `device_*` strings are shared as
defaults; matching keys under `discord.public` override them.
`PATH_LANG` overrides the shared language file, including Discord strings. If you  
previously used `PATH_DISCORD_LANG`, merge its contents into that section.  
Implementation: `src/bots/discord/`. See [public API](../../../docs/API.md) and  
[admin API](../../../docs/API_ADMIN.md) for command behavior.  

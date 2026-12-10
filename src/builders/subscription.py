"""HTTP subscription responses. Intentionally separate from Subscription and WebApi."""

from __future__ import annotations

import base64
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

from quart import Response

from errors import NotFoundError
from loggers import Logger
from util import err

from .browser import _browser_strings

if TYPE_CHECKING:
    from config import AppConfig
    from core import Subscription
    from custom_types import UserRecord

__all__ = ["get_subscription", "invalidate_tokens"]


_SUBSCRIPTION_CACHE_TTL = 5.0
_SUBSCRIPTION_CACHE_SIZE = 256
_FETCH_INTERVAL = 60.0
_FETCH_CACHE_SIZE = 1024
_log = Logger("subscription")


@dataclass(frozen=True, slots=True)
class _CachedResponse:
    body: bytes
    status: int
    headers: dict[str, str]
    expires_at: float
    authority: tuple[object, ...]
    config: object


_subscription_cache: WeakKeyDictionary[
    object, OrderedDict[tuple[str, str, str], _CachedResponse]
] = WeakKeyDictionary()
_fetch_times: WeakKeyDictionary[object, OrderedDict[tuple[str, int], float]] = WeakKeyDictionary()


def _client_metadata(ua: str) -> tuple[str | None, str | None]:
    # Store fixed labels only: user agents are untrusted and may contain secrets.
    text = ua[:1024].lower()
    client = next(
        (
            name
            for marker, name in (
                ("happ/", "Happ"),
                ("v2rayng", "v2rayNG"),
                ("v2rayn", "v2rayN"),
                ("hiddify", "Hiddify"),
                ("streisand", "Streisand"),
                ("sing-box", "sing-box"),
            )
            if marker in text
        ),
        None,
    )
    platform = next(
        (
            name
            for marker, name in (
                ("android", "Android"),
                ("iphone", "iOS"),
                ("ipad", "iOS"),
                ("ios", "iOS"),
                ("windows", "Windows"),
                ("macintosh", "macOS"),
                ("mac os", "macOS"),
                ("linux", "Linux"),
            )
            if marker in text
        ),
        None,
    )
    return client, platform


async def _record_fetch(obj: Subscription, token: str, user: UserRecord, ua: str) -> bool:
    device_id = user.get("device_id")
    generation = user.get("device_generation")
    if device_id is None or generation is None:
        return False
    key = (device_id, generation)
    times = _fetch_times.setdefault(obj, OrderedDict())
    now = time.monotonic()
    if now - times.get(key, float("-inf")) < _FETCH_INTERVAL:
        return False
    times[key] = now
    times.move_to_end(key)
    while len(times) > _FETCH_CACHE_SIZE:
        times.popitem(last=False)
    client, platform = _client_metadata(ua)
    try:
        await obj.user_svc.record_subscription_fetch(
            token, device_id, generation, client, platform, int(time.time())
        )
    except Exception:
        # Keep the throttle after failure too, avoiding a write/log storm.
        _log.error("subscription fetch metadata update failed")
    return True


def invalidate_tokens(obj: Subscription, tokens: set[str]) -> None:
    cache = _subscription_cache.get(obj)
    if cache is not None:
        for key in list(cache):
            if key[0] in tokens:
                del cache[key]


def _authority(user: UserRecord) -> tuple[object, ...]:
    # Keep only subscription-relevant state, never web sessions or password hashes.
    return tuple(
        user.get(field)
        for field in (
            "account_id",
            "username",
            "device_id",
            "device_generation",
            "uuid",
            "fingerprint",
            "displayname",
            "panel_email",
            "enabled",
            "enabled_time",
            "enabled_wl",
            "admin_disabled",
            "admin_disabled_wl",
            "expires_at",
            "bw_limit_gb",
            "bw_used",
            "wl_limit_gb",
            "wl_used",
            "active_ban_id",
            "strikes",
        )
    )


def _private_response(response: Response, status: int) -> tuple[Response, int]:
    # Token-bearing URLs serve personalized, user-agent-dependent representations.
    response.headers["Cache-Control"] = "private, no-store"
    return response, status


def _cached_response(
    obj: Subscription,
    key: tuple[str, str, str],
    authority: UserRecord,
) -> tuple[Response, int] | None:
    cache = _subscription_cache.get(obj)
    if cache is None:
        return None

    cached = cache.get(key)
    if cached is None:
        return None
    if (
        cached.expires_at <= time.monotonic() or cached.authority != _authority(authority)
        or cached.config is not obj.res.cfg.snapshot()
    ):
        del cache[key]
        return None
    cache.move_to_end(key)
    return Response(cached.body, status=cached.status, headers=cached.headers), cached.status


async def _store_response(
    obj: Subscription,
    key: tuple[str, str, str],
    response: Response,
    status: int,
    authority: UserRecord,
    config: AppConfig,
) -> tuple[Response, int]:
    cache = _subscription_cache.setdefault(obj, OrderedDict())
    body = await response.get_data()
    if isinstance(body, str):
        body = body.encode()
    # Body generation and buffering can yield while reset/delete revokes the
    # slot. Authorize again after the last await, including cached responses.
    current = await obj.user_svc.user_by_token(key[0])
    if current is None or _authority(current) != _authority(authority):
        return _private_response(*err("Subscription changed; fetch again.", 401))
    cache[key] = _CachedResponse(
        body=body,
        status=status,
        headers=dict(response.headers),
        expires_at=time.monotonic() + _SUBSCRIPTION_CACHE_TTL,
        authority=_authority(authority),
        config=config,
    )
    cache.move_to_end(key)
    while len(cache) > _SUBSCRIPTION_CACHE_SIZE:
        cache.popitem(last=False)
    return response, status


async def _browser_response(
    obj: Subscription,
    lang: str,
    *,
    token_required: bool = False,
    dashboard: bool = False,
    auth_token: str = "",
) -> tuple[Response, int]:
    # Keep the package-level hooks used by subscription response callers.
    import builders

    cfg = obj.res.cfg.snapshot()
    prefix = "/" + "/".join(p for p in cfg["uri"].split("/") if p)
    if not dashboard and len(auth_token) == 100:
        dashboard = bool(await obj.user_svc.auth_token_to_user(auth_token))
    html = await builders.render_template(
        "browser.html",
        **_browser_strings(obj, lang, token_required=token_required, dashboard=dashboard),
        prefix=prefix,
        dashboard=dashboard,
        lang=lang if lang in {"en", "ru"} else "en",
    )
    html = await obj.res.offloads.files.run(builders.embed_font_faces, html, prefix)
    return _private_response(Response(html, mimetype="text/html"), 403)


async def get_subscription(
    obj: Subscription,
    /,
    *,
    token: str,
    lang: str,
    ua: str,
    force_json: str,
    auth_token: str = "",
) -> tuple[Response, int]:
    # ===================================
    # intentionally separate from `Subscription`/`WebApi`:
    # this doesnt fit in either class (`WebApi` is an optional component, subscription generation is not)
    # P.S. this still heavily relies on the `Subscription` instance, use `obj` instead of `self`
    # ===================================
    # late import: this module is loaded while `builders` is still initializing,
    # and the names below are the ones callers patch on the package
    import builders

    browser = builders.isbrowser(ua=ua)
    is_happ = ua.startswith("Happ/")
    response_format = (
        "happ-json"
        if is_happ
        else "json"
        if force_json == "1"
        else "links-dummy"
        if "v2rayn" in ua.lower()
        else "links"
    )
    cache_key = (token, response_format, lang)

    if not token:
        if browser:
            return await _browser_response(obj, lang, token_required=True, auth_token=auth_token)
        return _private_response(*err("Invalid token.", 401))
    user = await obj.user_svc.user_by_token(token)
    username = user["username"] if user else None

    if user is None or not username:
        if browser:
            return await _browser_response(obj, lang, token_required=True, auth_token=auth_token)
        return _private_response(*err("Invalid token.", 401))
    if browser:
        return await _browser_response(obj, lang, dashboard=True)
    # Browser landing pages are not subscription fetches. A metadata write can
    # yield to revocation, so reauthorize before using a cached response.
    if await _record_fetch(obj, token, user, ua):
        current = await obj.user_svc.user_by_token(token)
        if current is None or _authority(current) != _authority(user):
            return _private_response(*err("Subscription changed; fetch again.", 401))
    cached = _cached_response(obj, cache_key, user)
    if cached is not None:
        return cached
    if lang not in {"ru", "en"}:
        return _private_response(*err("Language can be either 'ru' or 'en'", 400))

    bandwidths = await obj.bandwidth_svc.subscription_bandwidth(
        user.get("panel_email", username), user["uuid"]
    )

    cfg = obj.res.cfg.snapshot()
    lang_cfg = obj.res.lang_cfg.snapshot()
    displayname = str(user["displayname"])
    need_dummy_link = "v2rayn" in ua.lower()  # catches both v2rayn and v2rayng
    uri: str = cfg["uri"].strip("/")

    banned = user.get("active_ban_id") is not None
    notice = ""
    if banned or user.get("strikes", 0) > 0:
        if lang == "ru":
            notice = (
                "Доступ заблокирован. Подробности в панели или боте."
                if banned else
                "У вас есть предупреждение. Подробности в панели или боте."
            )
        else:
            notice = (
                "Your access is banned. Open the panel or bot for details."
                if banned else
                "Your account has a warning. Open the panel or bot for details."
            )

    status = bool(user["enabled"]) and not banned
    statusTime = bool(user["enabled_time"])
    statusWl = bool(user["enabled_wl"]) and not banned
    times = int(user["expires_at"])
    sub_name: str = cfg["sub_name"]
    try:
        show_whitelist = await obj.bandwidth_svc.show_whitelist(username, used=user["wl_used"])
    except NotFoundError:
        return _private_response(*err("Subscription changed; fetch again.", 401))
    statusWl = statusWl and show_whitelist

    desc = f"base64:{
        base64.b64encode(
            (builders.build_description(
                lang_cfg=lang_cfg,
                name=displayname,
                lang=lang,
                bandwidths=bandwidths,
                status=status,
                statusTime=statusTime,
                ts=times,
                bw_limit=int(user['bw_limit_gb']),
                bw_used=int(user['bw_used']),
                wl_limit=int(user['wl_limit_gb']),
                wl_used=int(user['wl_used']),
                show_whitelist=show_whitelist,
            ) + (f"\n{notice}" if notice else "")).encode('utf-8')
        ).decode('utf-8')
    }"

    SCALE = (1 << 30) / 1e9

    total = int(user["bw_limit_gb"]) << 30  # convert to GiB directly
    if status and not total:
        upload, download = (int(b) * SCALE for b in bandwidths[:2])
    else:
        # monthly quota is intentionally not separated into upload/download, the split wouldn't be visible either way
        upload = download = (int(user["bw_used"]) * SCALE if status else total) / 2

    userinfo = f"upload={upload:.0f};download={download:.0f};total={total:.0f};expire={times}"

    headers: dict[str, str] = {
        "Profile-Title": sub_name,
        "Subscription-Userinfo": userinfo,
        "profile-update-interval": "1",
        "X-If-Youre-Reading-This": "Your-Subscription-Has-Been-Revoked",
        "announce": desc,
        "Content-Type": "text/plain",
    }

    provider_id = cfg["provider_id"]

    if provider_id and is_happ:
        fallback_domain: str | None = cfg.get("fallback_domain", None)
        provider_id_headers: dict[str, str] = {
            "providerid": provider_id,
            "per-app-proxy-mode": "bypass",
            "per-app-proxy-list": ",".join(cfg["bypass_packages"]),
            "no-limit-xhttp-enabled": "1",
            "check-url-via-proxy": cfg.get("ping_check_url", "https://google.com/generate_204"),
            "ping-type": "proxy",
            "sniffing-enable": "1",  # Routing works better
            "ping-result": "time",
            "dont-use-filter": "1",
            "manual-block-user-agent": "1",
            "subscriptions-sort-type": "without",
            "proxy-ping-timeout": "5",  # NOTE: iOS only for some reason
        }
        if fallback_domain is not None:
            provider_id_headers["fallback-url"] = (
                f"{fallback_domain.strip('/')}/{uri.strip('/')}?token={token}&lang={lang}{'&force_json=' + force_json if force_json else ''}"
            )

        headers.update(provider_id_headers)

    user_uuid = str(user["uuid"])

    if is_happ or force_json == "1":
        headers["Content-Type"] = "application/json"
        response, response_status = _private_response(
            Response(
                response=builders.build_json(
                    cfg=cfg,
                    user_uuid=user_uuid,
                    lang=lang,
                    fingerprint=str(user["fingerprint"]),
                    status=status,
                    statusWl=statusWl,
                ),
                mimetype="application/json; charset=utf-8",
                headers=headers,
            ),
            200,
        )
        return await _store_response(obj, cache_key, response, response_status, user, cfg)

    response, response_status = _private_response(
        Response(
            builders.build_link_array(
                cfg=cfg,
                status=status,
                statusWl=statusWl,
                lang=lang,
                bandwidths=bandwidths,
                user_uuid=user_uuid,
                is_happ=is_happ,
                need_dummy_link=need_dummy_link,
                fingerprint=str(user["fingerprint"]),
                lang_cfg=lang_cfg,
                notice=notice,
            ),
            mimetype="text/plain",
            headers=headers,
        ),
        200,
    )
    return await _store_response(obj, cache_key, response, response_status, user, cfg)

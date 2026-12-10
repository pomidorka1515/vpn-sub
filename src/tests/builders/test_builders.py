from __future__ import annotations

import base64
import json
import sqlite3
import threading
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from quart import Quart

from api.subscription import register_subscription_route
from app_runtime.offload import OffloadServices
from app_runtime.rate_limit import AsyncRateLimiter
from builders import build_description, build_json, build_link_array, get_subscription
from config.documents import ProfileOutbound, ProfileTemplate
from config.snapshot import thaw
from core import Subscription
from core.services.audit import AuditService
from custom_types import BandwidthInfo
from db import Database
from tests.db.test_device_migration import make_legacy
from tests.support.config import config_mock, language_config, subscription_config
from tests.support.panels import FakePanel, make_inbound, make_panel_client
from tests.support.subscriptions import close_subscription, make_subscription

if TYPE_CHECKING:
    from config import AppConfig, LangConfig, ProfileConfig
    from config.documents import ProfileStream
    from tests.support.contracts import AppOverrides, UserRecordOverrides

__all__: list[str] = []

DESC = {
    "en": {
        "bw_label": "usage ",
        "main": "{username} up {up} down {down}{slot_time}{slot_bw}{slot_wl_bw}",
        "main_exceeded": "{username} exceeded {used}/{limit}",
        "date": " until {date} ({days}d)",
        "date_expired": " expired {date} ({days}d ago)",
        "bw": " bw {used}/{limit}",
        "wl_bw": " wl {used}/{limit}",
        "wl_bw_exceeded": " wl exceeded {used}/{limit}",
    },
}
TEMPLATE_DIR = Path(__file__).resolve().parents[3] / "frontend/src/templates"


def _bandwidth() -> BandwidthInfo:
    return BandwidthInfo(upload=1_500_000_000, download=500_000_000, total=2_000_000_000)


def _lang(description: dict[str, dict[str, str]] = DESC) -> LangConfig:
    doc = language_config()
    doc["description"] = description
    return doc


def test_hidden_whitelist_omits_even_an_exhausted_quota() -> None:
    description = build_description(
        _lang(), "Alice", "en", _bandwidth(), status=True, statusTime=True,
        ts=0, bw_limit=5, bw_used=1, wl_limit=1, wl_used=2_000_000_000,
        show_whitelist=False,
    )
    assert " wl " not in description
    assert "bw " in description
    assert "{" not in description


def test_description_fills_active_and_disabled_slots() -> None:
    active = build_description(
        _lang(),
        "Alice",
        "en",
        _bandwidth(),
        status=True,
        statusTime=True,
        ts=1_700_000_000,
        bw_limit=5,
        bw_used=1_000_000_000,
        wl_limit=1,
        wl_used=2_000_000_000,
    )
    assert active.startswith("Alice")
    assert "1.50 GB" in active
    assert "until 14.11.23" in active
    assert "bw 1.00 GB/5GB" in active
    assert "wl exceeded" in active

    far_future = build_description(
        _lang(),
        "Alice",
        "en",
        _bandwidth(),
        status=True,
        statusTime=True,
        ts=2**63 - 1,
        bw_limit=0,
        bw_used=0,
        wl_limit=0,
        wl_used=0,
    )
    assert str(2**63 - 1) in far_future

    unlimited = build_description(
        _lang(),
        "Alice",
        "en",
        _bandwidth(),
        status=True,
        statusTime=True,
        ts=0,
        bw_limit=0,
        bw_used=0,
        wl_limit=0,
        wl_used=0,
    )
    assert unlimited == "Alice up 1.50 GB down 500.00 MB"

    disabled = build_description(
        _lang(),
        "Alice",
        "en",
        _bandwidth(),
        status=False,
        statusTime=True,
        ts=1_700_000_000,
        bw_limit=0,
        bw_used=0,
        wl_limit=0,
        wl_used=0,
    )
    assert disabled == "Alice up 1.50 GB down 500.00 MB"

    expired = build_description(
        _lang(),
        "Alice",
        "en",
        _bandwidth(),
        status=False,
        statusTime=False,
        ts=1_700_000_000,
        bw_limit=2,
        bw_used=3_000_000_000,
        wl_limit=0,
        wl_used=0,
    )
    assert "exceeded" in expired
    assert "expired" not in expired

    assert (
        build_description(
            _lang({"en": {**DESC["en"], "main": "{username} {missing}"}}),
            "Alice",
            "en",
            _bandwidth(),
            status=True,
            statusTime=True,
            ts=0,
            bw_limit=0,
            bw_used=0,
            wl_limit=0,
            wl_used=0,
        )
        == "Alice {missing}"
    )


@pytest.mark.parametrize(
    ("used", "expected_whitelist"),
    [
        (999_999_999, " wl 1000.00 MB/1GB"),
        (1_000_000_000, " wl exceeded 1.00 GB/1GB"),
        (1_000_000_001, " wl exceeded 1.00 GB/1GB"),
    ],
    ids=["just-below-quota", "at-quota", "just-above-quota"],
)
def test_description_whitelist_quota_boundary(used: int, expected_whitelist: str) -> None:
    description = build_description(
        _lang(),
        "Alice",
        "en",
        _bandwidth(),
        status=True,
        statusTime=True,
        ts=0,
        bw_limit=0,
        bw_used=0,
        wl_limit=1,
        wl_used=used,
    )

    assert description == f"Alice up 1.50 GB down 500.00 MB{expected_whitelist}"


@pytest.mark.parametrize("time_enabled", [True, False], ids=["disabled", "expired"])
@pytest.mark.parametrize(
    ("limit", "used", "exhausted"),
    [
        (0, 3_000_000_000, False),
        (2, 0, False),
        (2, 1_000_000_000, False),
        (2, 1_999_999_999, False),
        (2, 2_000_000_000, True),
        (2, 2_000_000_001, True),
    ],
    ids=["unlimited", "unused", "below-quota", "just-below-quota", "at-quota", "above-quota"],
)
def test_disabled_description_reports_only_exhausted_quota(
    monkeypatch: pytest.MonkeyPatch,
    time_enabled: bool,
    limit: int,
    used: int,
    exhausted: bool,
) -> None:
    monkeypatch.setattr("builders.description.time", SimpleNamespace(time=lambda: 1_700_086_400))
    language = _lang(
        {
            "en": {
                **DESC["en"],
                "main_exceeded": "{username} exceeded {used}/{limit} up {up} down {down}{slot_time}",
            },
        },
    )
    description = build_description(
        language,
        "Alice",
        "en",
        _bandwidth(),
        status=False,
        statusTime=time_enabled,
        ts=1_700_000_000,
        bw_limit=limit,
        bw_used=used,
        wl_limit=1,
        wl_used=500_000_000,
    )

    if exhausted:
        assert description.startswith("Alice exceeded 2.00 GB/2GB")
    else:
        assert description.startswith("Alice up")
        assert "exceeded" not in description
    assert "up 1.50 GB down 500.00 MB" in description
    if time_enabled:
        assert "expired" not in description
    else:
        assert description.endswith(" expired 14.11.23 22:13 (UTC) (1d ago)")
    assert "{" not in description
    assert "}" not in description


def _link_config() -> AppConfig:
    config = subscription_config()
    config.update(
        {
            "profiles": {
                "fast": {
                    "name": ["Fast", "Быстрый"],
                    "whitelist": False,
                    "masterLink": "vless://UUID@DOMAIN:443?fp=FINGERPRINT&extra=EXTRA#NAME",
                    "flag": "⚡",
                    "node": "edge",
                    "xhttpExtra": {"path": "/x"},
                    "json": {"settings": {"vnext": []}, "streamSettings": {}},
                    "description": ["", ""],
                    "shortProfileDescription": ["", ""],
                },
                "wl": {
                    "name": ["WL", "ВЛ"],
                    "whitelist": True,
                    "masterLink": "vless://UUID@DOMAIN:443?fp=FINGERPRINT#NAME",
                    "flag": "🛡",
                    "node": "wl-node",
                    "xhttpExtra": {},
                    "json": {"settings": {"vnext": []}, "streamSettings": {}},
                    "description": ["", ""],
                    "shortProfileDescription": ["", ""],
                },
            },
            "nodes": {"edge": "edge.example", "wl-node": "wl.example"},
        },
    )
    return config


@pytest.mark.parametrize("shared", [False, True], ids=["mutable", "snapshot"])
def test_link_array_filters_profiles_and_encodes_extra(shared: bool) -> None:
    config = _link_config()
    language = _lang({"ru": DESC["en"], "en": DESC["en"]})
    if shared:
        config = config_mock(config).snapshot()
        language = config_mock(language).snapshot()
    encoded = build_link_array(
        config,
        status=True,
        statusWl=False,
        lang="ru",
        is_happ=True,
        user_uuid="user-uuid",
        bandwidths=_bandwidth(),
        need_dummy_link=True,
        fingerprint="chrome",
        lang_cfg=language,
    )
    lines = base64.b64decode(encoded).decode("utf-8").splitlines()
    assert lines[0].startswith("vless://0@localhost:1")
    assert "user-uuid@edge.example" in lines[1]
    assert "fp=chrome" in lines[1]
    assert "%7B%22path%22%3A%22/x%22%7D" in lines[1]
    assert urllib.parse.unquote(lines[1].split("#", 1)[1]) == "⚡Быстрый"
    assert len(lines) == 2

    disabled = build_link_array(
        _link_config(),
        status=False,
        statusWl=True,
        lang="en",
        is_happ=False,
        user_uuid="user-uuid",
        bandwidths=_bandwidth(),
        need_dummy_link=False,
        fingerprint="chrome",
        lang_cfg=_lang(),
    )
    assert base64.b64decode(disabled) == b""

    config = _link_config()
    config["profiles"]["fast"]["xhttpExtra"] = {}
    encoded = build_link_array(
        config,
        status=True,
        statusWl=True,
        lang="en",
        is_happ=False,
        user_uuid="uuid",
        bandwidths=_bandwidth(),
        need_dummy_link=False,
        fingerprint="edge",
        lang_cfg=_lang(),
    )
    text = base64.b64decode(encoded).decode("utf-8")
    assert "extra=" not in text
    assert "WL" in text
    assert "🛡" not in text


@pytest.mark.parametrize("is_happ", [False, True], ids=["plain", "happ-flag"])
@pytest.mark.parametrize("lang", ["en", "ru"])
@pytest.mark.parametrize(
    ("name", "escaped"),
    [
        ("Two words\t", "Two%20words%09"),
        ("First\r\nSecond", "First%0D%0ASecond"),
        ("100%20", "100%2520"),
        ("Быстрый", "%D0%91%D1%8B%D1%81%D1%82%D1%80%D1%8B%D0%B9"),
        ("path/name?#", "path%2Fname%3F%23"),
    ],
    ids=["whitespace", "newlines", "percent", "non-ascii", "reserved"],
)
def test_link_array_encodes_profile_fragment(
    name: str,
    escaped: str,
    lang: str,
    is_happ: bool,
) -> None:
    config = _link_config()
    profile = config["profiles"]["fast"]
    profile["name"] = [name, "unused"] if lang == "en" else ["unused", name]
    profile["flag"] = "🇩🇪 \n%/"
    encoded = build_link_array(
        config,
        status=True,
        statusWl=False,
        lang=lang,
        is_happ=is_happ,
        user_uuid="user-uuid",
        bandwidths=_bandwidth(),
        need_dummy_link=False,
        fingerprint="chrome",
        lang_cfg=_lang(),
    )

    lines = base64.b64decode(encoded).decode("utf-8").splitlines()
    assert len(lines) == 1
    fragment = urllib.parse.urlsplit(lines[0]).fragment
    escaped_flag = urllib.parse.quote(profile["flag"] + ("" if is_happ else " "), safe="")
    assert fragment == escaped_flag + escaped
    assert urllib.parse.unquote(fragment) == profile["flag"] + ("" if is_happ else " ") + name


def _json_template() -> ProfileTemplate:
    return {
        "remarks": "",
        "meta": {},
        "outbounds": [
            {
                "settings": {"vnext": [{"address": "", "users": [{"id": ""}]}]},
                "streamSettings": {},
            },
        ],
    }


def _profile(stream: ProfileStream) -> ProfileOutbound:
    profile = _json_template()["outbounds"][0]
    profile["streamSettings"] = stream
    return profile


@pytest.mark.parametrize("shared", [False, True], ids=["mutable", "snapshot"])
def test_json_profiles_fill_transport_hosts(shared: bool) -> None:
    cfg = subscription_config()
    profiles: dict[str, ProfileConfig] = {
        "tls": {
            "description": ["", ""],
            "whitelist": False,
            "xhttpExtra": {},
            "masterLink": "",
            "name": ["TLS", "ТЛС"],
            "flag": "",
            "node": "edge",
            "shortProfileDescription": ["tls en", "tls ru"],
            "json": _profile(
                {
                    "tlsSettings": {"serverName": "", "fingerprint": ""},
                    "xhttpSettings": {"host": ""},
                    "grpcSettings": {"authority": ""},
                    "realitySettings": {"fingerprint": ""},
                },
            ),
        },
        "ws": {
            "description": ["", ""],
            "whitelist": False,
            "xhttpExtra": {},
            "masterLink": "",
            "name": ["WS", "ВС"],
            "flag": "",
            "node": "edge",
            "shortProfileDescription": ["ws en", "ws ru"],
            "json": _profile({"wsSettings": {}, "httpupgradeSettings": {"host": ""}}),
        },
    }
    cfg.update(
        {
            "json_template": _json_template(),
            "profiles": profiles,
            "nodes": {"edge": "edge.example"},
        },
    )
    original = json.dumps(cfg)
    if shared:
        cfg = config_mock(cfg).snapshot()
    built = json.loads(build_json(cfg, "user-uuid", "en", "chrome", status=True, statusWl=True))
    tls = built[0]["outbounds"]
    assert isinstance(tls, list)
    stream = cast(ProfileOutbound, tls[0])["streamSettings"]
    assert "tlsSettings" in stream
    assert "xhttpSettings" in stream
    assert "realitySettings" in stream
    assert stream["tlsSettings"]["serverName"] == "edge.example"
    assert stream["tlsSettings"]["fingerprint"] == "chrome"
    assert "host" not in stream["xhttpSettings"] or stream["xhttpSettings"]["host"] == ""
    assert stream["realitySettings"]["fingerprint"] == "chrome"
    ws = cast(ProfileTemplate, built[1])["outbounds"][0]["streamSettings"]
    assert "wsSettings" in ws
    assert "headers" in ws["wsSettings"]
    assert "httpupgradeSettings" in ws
    assert "host" in ws["httpupgradeSettings"]
    assert ws["wsSettings"]["headers"]["Host"] == "edge.example"
    assert ws["httpupgradeSettings"]["host"] == "edge.example"
    assert built[0]["meta"] == {"serverDescription": "tls en"}
    second = json.loads(build_json(cfg, "other-uuid", "ru", "firefox", status=True, statusWl=True))
    assert json.loads(json.dumps(second)) == second
    first_outbound = cast(ProfileTemplate, built[0])["outbounds"][0]
    second_outbound = cast(ProfileTemplate, second[0])["outbounds"][0]
    assert first_outbound["settings"]["vnext"][0]["users"][0]["id"] == "user-uuid"
    assert second_outbound["settings"]["vnext"][0]["users"][0]["id"] == "other-uuid"
    first_stream = first_outbound["streamSettings"]
    second_stream = second_outbound["streamSettings"]
    assert "tlsSettings" in first_stream
    assert "tlsSettings" in second_stream
    assert first_stream["tlsSettings"]["fingerprint"] == "chrome"
    assert second_stream["tlsSettings"]["fingerprint"] == "firefox"
    assert json.dumps(thaw(cfg)) == original


@pytest.mark.parametrize("shared", [False, True], ids=["mutable", "snapshot"])
def test_json_template_escapes_values_and_preserves_extras(shared: bool) -> None:
    cfg = _link_config()
    cfg["json_template"] = _json_template()
    cfg["json_template"]["dns"] = {"extra": {"text": '"\\\n UUID FINGERPRINT DOMAIN 雪'}}
    cfg["nodes"]["edge"] = 'host"\\\n雪'
    for item in cfg["profiles"].values():
        item["json"] = _profile({})
    profile = next(iter(cfg["profiles"].values()))
    profile["node"] = "edge"
    profile["name"] = ['Name "雪', "Имя"]
    profile["shortProfileDescription"] = ['Extra "\\\n', "описание"]
    profile["json"] = _profile(
        {
            "tlsSettings": {"serverName": "", "fingerprint": ""},
            "xhttpSettings": {},
            "grpcSettings": {"authority": ""},
            "wsSettings": {"headers": {"Custom": '"extra"'}},
            "httpupgradeSettings": {},
        }
    )
    if shared:
        cfg = config_mock(cfg).snapshot()
    user_uuid = 'id "\\\n FINGERPRINT 雪'
    fingerprint = 'fp "\\\n UUID 雪'
    result = cast(list[ProfileTemplate], json.loads(build_json(cfg, user_uuid, "en", fingerprint)))
    first = result[0]
    assert first["remarks"] == profile["flag"] + 'Name "雪'
    assert first.get("meta") == {"serverDescription": 'Extra "\\\n'}
    assert first.get("dns") == {"extra": {"text": '"\\\n UUID FINGERPRINT DOMAIN 雪'}}
    outbound = first["outbounds"][0]
    assert outbound["settings"]["vnext"][0] == {
        "address": 'host"\\\n雪',
        "users": [{"id": user_uuid}],
    }
    stream = outbound["streamSettings"]
    assert stream.get("tlsSettings") == {"serverName": 'host"\\\n雪', "fingerprint": fingerprint}
    assert stream.get("xhttpSettings") == {"host": 'host"\\\n雪'}
    assert stream.get("grpcSettings") == {"authority": 'host"\\\n雪'}
    assert stream.get("wsSettings") == {
        "headers": {"Custom": '"extra"', "Host": 'host"\\\n雪'},
        "host": 'host"\\\n雪',
    }
    assert stream.get("httpupgradeSettings") == {"host": 'host"\\\n雪'}
    again = cast(list[ProfileTemplate], json.loads(build_json(cfg, "second", "ru", "other")))
    assert again[0]["remarks"] == profile["flag"] + "Имя"
    assert again[0]["outbounds"][0]["settings"]["vnext"][0]["users"][0]["id"] == "second"


def test_json_templates_rebuild_for_mutable_config() -> None:
    cfg = _link_config()
    cfg["json_template"] = _json_template()
    for profile in cfg["profiles"].values():
        profile["json"] = _profile({})
    before = cast(list[ProfileTemplate], json.loads(build_json(cfg, "id", "en", "fp")))
    cfg["profiles"][next(iter(cfg["profiles"]))]["name"][0] = "Changed"
    after = cast(list[ProfileTemplate], json.loads(build_json(cfg, "id", "en", "fp")))
    assert before[0]["remarks"] != after[0]["remarks"]
    assert after[0]["remarks"].endswith("Changed")


def _subscription(
    *,
    user: UserRecordOverrides | None = None,
    cfg: AppOverrides | None = None,
    username: str = "alice",
) -> MagicMock:
    user_data: UserRecordOverrides = {
        "username": username,
        "displayname": "Alice",
        "enabled": 1,
        "enabled_time": 1,
        "enabled_wl": 1,
        "expires_at": 0,
        "bw_limit_gb": 0,
        "bw_used": 0,
        "wl_limit_gb": 0,
        "wl_used": 0,
        "uuid": "user-uuid",
        "fingerprint": "chrome",
    }
    user_data.update(user or {})
    config = subscription_config()
    config.update(
        {
            "uri": "/sub/",
            "sub_name": "VPN",
            "provider_id": "",
            "bypass_packages": ["com.example"],
            "ping_check_url": "https://example.test/204",
            "profiles": {},
        },
    )
    config.update(cfg or {})
    subscription = MagicMock(
        spec=Subscription,
        user_svc=AsyncMock(),
        audit_svc=MagicMock(spec=AuditService),
        bandwidth_svc=AsyncMock(),
        res=SimpleNamespace(
            cfg=MagicMock(),
            lang_cfg=MagicMock(),
            offloads=OffloadServices(),
        ),
    )
    subscription.user_svc.user_by_token.return_value = user_data
    subscription.bandwidth_svc.subscription_bandwidth.return_value = _bandwidth()
    subscription.res.cfg = config_mock(config)
    language = _lang()
    language["web"] = {"shared": {"en": {"forbidden_title": "No browser"}}}
    subscription.res.lang_cfg = config_mock(language)
    return subscription


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ua", "force_json"),
    [("Happ/1.0", ""), ("v2ray", "1")],
    ids=["happ", "force-json"],
)
@pytest.mark.parametrize(
    ("enabled", "enabled_wl", "expected_names"),
    [
        (0, 1, []),
        (0, 0, []),
        (1, 0, ["Fast"]),
        (1, 1, ["Fast", "WL"]),
    ],
    ids=["main-disabled", "both-disabled", "whitelist-disabled", "both-enabled"],
)
async def test_subscription_json_respects_profile_eligibility(
    ua: str,
    force_json: str,
    enabled: int,
    enabled_wl: int,
    expected_names: list[str],
) -> None:
    cfg = _link_config()
    cfg["json_template"] = _json_template()
    for profile in cfg["profiles"].values():
        profile["json"] = _profile({"tlsSettings": {"serverName": "", "fingerprint": ""}})
        profile["flag"] = ""
    subscription = _subscription(
        user={"enabled": enabled, "enabled_wl": enabled_wl},
        cfg={
            "profiles": cfg["profiles"],
            "nodes": cfg["nodes"],
            "json_template": cfg["json_template"],
        },
    )

    response, status = await get_subscription(
        subscription,
        token="tok",
        lang="en",
        ua=ua,
        force_json=force_json,
    )
    assert status == 200
    # Authorize before cache use and again after asynchronous generation.
    assert subscription.user_svc.user_by_token.await_args_list == [call("tok"), call("tok")]
    subscription.user_svc.user.assert_not_awaited()
    subscription.bandwidth_svc.subscription_bandwidth.assert_awaited_once_with("alice", "user-uuid")
    assert not subscription.audit_svc.mock_calls
    subscription.bandwidth_svc.bandwidth.assert_not_called()
    assert response.mimetype == "application/json"
    assert response.headers["Cache-Control"] == "private, no-store"
    profiles = cast(list[ProfileTemplate], json.loads(await response.get_data(as_text=True)))
    assert [profile["remarks"] for profile in profiles] == expected_names
    for built_profile in profiles:
        outbound = built_profile["outbounds"][0]
        assert outbound["settings"]["vnext"][0]["users"][0]["id"] == "user-uuid"
        assert outbound["settings"]["vnext"][0]["address"] in {"edge.example", "wl.example"}

    link_response, link_status = await get_subscription(
        subscription,
        token="tok",
        lang="en",
        ua="v2ray",
        force_json="",
    )
    assert link_status == 200
    subscription.res.cfg.view.assert_not_called()
    subscription.res.lang_cfg.view.assert_not_called()
    assert link_response.headers["Cache-Control"] == "private, no-store"
    links = base64.b64decode(await link_response.get_data()).decode("utf-8").splitlines()
    assert [urllib.parse.unquote(link.rsplit("#", 1)[1]).strip() for link in links] == expected_names


@pytest.mark.asyncio
async def test_subscription_config_changes_bypass_cached_whitelist_description() -> None:
    subscription = _subscription(user={"wl_limit_gb": 5})
    subscription.bandwidth_svc.show_whitelist.return_value = False
    first, status = await get_subscription(
        subscription, token="tok", lang="en", ua="v2ray", force_json="",
    )
    assert status == 200
    desc = base64.b64decode(first.headers["announce"].removeprefix("base64:")).decode()
    assert " wl " not in desc
    await get_subscription(subscription, token="tok", lang="en", ua="v2ray", force_json="")
    assert subscription.bandwidth_svc.show_whitelist.await_count == 1
    subscription.res.cfg.snapshot.return_value = config_mock(subscription_config()).snapshot()
    subscription.bandwidth_svc.show_whitelist.return_value = True
    updated, status = await get_subscription(
        subscription, token="tok", lang="en", ua="v2ray", force_json="",
    )
    assert status == 200
    desc = base64.b64decode(updated.headers["announce"].removeprefix("base64:")).decode()
    assert " wl " in desc
    assert subscription.bandwidth_svc.show_whitelist.await_count == 2


@pytest.mark.asyncio
async def test_subscription_rejects_bad_input_and_browser_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subscription = _subscription()
    app = Quart(__name__)
    async with app.app_context():
        response, status = await get_subscription(
            subscription,
            token="",
            lang="en",
            ua="v2ray",
            force_json="",
        )
        assert status == 401
        assert response.headers["Cache-Control"] == "private, no-store"

        subscription.user_svc.user_by_token.return_value = None
        response, status = await get_subscription(
            subscription,
            token="bad",
            lang="en",
            ua="v2ray",
            force_json="",
        )
        assert status == 401
        assert response.headers["Cache-Control"] == "private, no-store"
        assert not subscription.audit_svc.mock_calls

        subscription = _subscription()
        response, status = await get_subscription(
            subscription,
            token="tok",
            lang="de",
            ua="v2ray",
            force_json="",
        )
        assert status == 400
        assert response.headers["Cache-Control"] == "private, no-store"

        def is_browser(ua: str) -> bool:
            del ua
            return True

        async def render(name: str, **kwargs: object) -> str:
            return f"{name}:{kwargs['forbidden_title']}"

        event_loop_thread = threading.get_ident()

        def embed(html: str, prefix: str) -> str:
            assert threading.get_ident() != event_loop_thread
            return f"{prefix}|{html}"

        monkeypatch.setattr("builders.isbrowser", is_browser)
        monkeypatch.setattr(
            "builders.render_template",
            render,
        )
        monkeypatch.setattr("builders.embed_font_faces", embed)
        response, status = await get_subscription(
            subscription,
            token="tok",
            lang="en",
            ua="Mozilla",
            force_json="",
        )
        assert status == 403
        assert response.mimetype == "text/html"
        assert response.headers["Cache-Control"] == "private, no-store"
        assert await response.get_data(as_text=True) == "/sub|browser.html:No browser"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token", "cookie", "valid_session", "lang", "destination", "label"),
    [
        ("valid", "", False, "", "/panel", "Back to dashboard"),
        ("", "a" * 100, True, "en", "/panel", "Back to dashboard"),
        ("invalid", "a" * 100, True, "en", "/panel", "Back to dashboard"),
        ("", "", False, "en", "/auth", "Back to login"),
        ("invalid", "", False, "en", "/auth", "Back to login"),
        ("invalid", "a" * 100, False, "en", "/auth", "Back to login"),
        ("", "short", True, "en", "/auth", "Back to login"),
        ("", "", False, "ru", "/auth", "Вернуться ко входу"),
    ],
)
async def test_browser_subscription_navigation(
    token: str,
    cookie: str,
    valid_session: bool,
    lang: str,
    destination: str,
    label: str,
) -> None:
    subscription = _subscription(cfg={"uri": "/nested/sub/"})
    if token != "valid":
        subscription.user_svc.user_by_token.return_value = None
    subscription.user_svc.auth_token_to_user.return_value = "alice" if valid_session else None
    language = _lang()
    language["web"] = {
        "shared": {"en": {}, "ru": {"back_to_login": "Вернуться ко входу"}},
    }
    subscription.res.lang_cfg = config_mock(language)
    app = Quart(
        __name__,
        template_folder=str(TEMPLATE_DIR),
    )
    limiter = MagicMock(spec=AsyncRateLimiter)
    limiter.retry_after = AsyncMock(return_value=0)
    register_subscription_route(app, subscription, limiter)
    client = app.test_client()
    if cookie:
        client.set_cookie("localhost", "auth_token", cookie)
    response = await client.get(
        "/nested/sub",
        query_string={"token": token, "lang": lang},
        headers={"User-Agent": "Mozilla/5.0 Firefox/131.0"},
    )
    html = await response.get_data(as_text=True)
    assert response.status_code == 403
    assert response.headers["Cache-Control"] == "private, no-store"
    assert f'href="/nested/sub{destination}"' in html
    assert f"<span>{label}</span>" in html
    assert 'aria-hidden="true"><path d="m12 5-7 7 7 7M5 12h14"' in html
    assert f'<html lang="{lang or "en"}">' in html


@pytest.mark.asyncio
async def test_subscription_returns_links_or_happ_json(monkeypatch: pytest.MonkeyPatch) -> None:
    def not_browser(ua: str) -> bool:
        del ua
        return False

    def description(**kwargs: object) -> str:
        del kwargs
        return "desc"

    def links(**kwargs: object) -> str:
        del kwargs
        return "links"

    def happ_json(**kwargs: object) -> str:
        return json.dumps([{"remarks": kwargs["lang"]}])

    monkeypatch.setattr("builders.isbrowser", not_browser)
    monkeypatch.setattr("builders.build_description", description)
    monkeypatch.setattr("builders.build_link_array", links)
    monkeypatch.setattr("builders.build_json", happ_json)

    subscription = _subscription(
        user={"bw_limit_gb": 2, "bw_used": 1_000_000_000, "enabled": 0, "expires_at": 2**63 - 1}
    )
    response, status = await get_subscription(
        subscription,
        token="tok",
        lang="en",
        ua="v2rayN",
        force_json="",
    )
    assert status == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    assert await response.get_data(as_text=True) == "links"
    assert response.headers["Profile-Title"] == "VPN"
    assert "total=" in response.headers["Subscription-Userinfo"]
    assert f"expire={2**63 - 1}" in response.headers["Subscription-Userinfo"]

    subscription = _subscription(
        cfg={
            "provider_id": "provider",
            "fallback_domain": "https://fallback.test/",
            "uri": "sub",
            "sub_name": "VPN",
            "bypass_packages": ["a", "b"],
        },
    )
    response, status = await get_subscription(
        subscription,
        token="tok",
        lang="ru",
        ua="Happ/1.0",
        force_json="1",
    )
    assert status == 200
    assert response.mimetype == "application/json"
    assert response.headers["Cache-Control"] == "private, no-store"
    assert json.loads(await response.get_data(as_text=True)) == [{"remarks": "ru"}]
    assert response.headers["providerid"] == "provider"
    assert "force_json=1" in response.headers["fallback-url"]
    assert response.headers["per-app-proxy-list"] == "a,b"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ua", "force_json", "lang"),
    [
        ("client", "", "en"),
        ("v2rayN Windows", "", "ru"),
        ("Happ/1 Android", "", "en"),
        ("client", "1", "ru"),
    ],
)
async def test_migrated_url_emits_original_uuid_in_real_formats(
    db_path: Path,
    ua: str,
    force_json: str,
    lang: str,
) -> None:
    make_legacy(db_path)
    token = "legacy-token-" + "x" * 32
    uuid = "7d494a34-6400-4bdf-b248-b6ce435f6635"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE users SET token = ?, uuid = ?, enabled = 1, enabled_time = 1, enabled_wl = 1",
            (token, uuid),
        )
        conn.execute("UPDATE usage_baselines SET uuid = ?", (uuid,))
    db = Database(path=db_path, start_backup=False)
    await db.start()
    cfg = _link_config()
    cfg["json_template"] = _json_template()
    for profile in cfg["profiles"].values():
        profile["json"] = _profile({"tlsSettings": {"serverName": "", "fingerprint": ""}})
    sub = await make_subscription(
        db,
        lang_cfg=config_mock(_lang({"en": DESC["en"], "ru": DESC["en"]})),
        profiles=cfg["profiles"],
        nodes=cfg["nodes"],
        json_template=cfg["json_template"],
    )
    try:
        async with Quart(__name__).app_context():
            response, status = await get_subscription(
                sub, token=token, lang=lang, ua=ua, force_json=force_json
            )
            assert status == 200
            data = await response.get_data(as_text=True)
            if ua.startswith("Happ/") or force_json == "1":
                profiles = json.loads(data)
                assert len(profiles) == 2
                assert all(
                    profile["outbounds"][0]["settings"]["vnext"][0]["users"][0]["id"] == uuid
                    for profile in profiles
                )
            else:
                links = base64.b64decode(data).decode().splitlines()
                actual = [link for link in links if "@localhost:1" not in link]
                assert len(actual) == 2
                assert all(f"{uuid}@" in link for link in actual)
                assert any("wl.example" in link for link in actual)
    finally:
        await close_subscription(sub)
        await db.close()


@pytest.mark.asyncio
async def test_migrated_subscription_reset_reconciles_panels_and_invalidates_cached_url(
    db_path: Path,
) -> None:
    make_legacy(db_path)
    token = "legacy-token-" + "x" * 32
    uuid = "7d494a34-6400-4bdf-b248-b6ce435f6635"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE users SET token = ?, uuid = ?, enabled = 1, enabled_time = 1, "
            "enabled_wl = 1, admin_disabled = 0, expires_at = 0",
            (token, uuid),
        )
        conn.execute("UPDATE usage_baselines SET uuid = ?", (uuid,))
    db = Database(path=db_path, start_backup=False)
    await db.start()
    cfg = _link_config()
    main = FakePanel(
        name="main",
        inbounds=[make_inbound(1)],
        clients=[make_panel_client("alice", [1], uuid=uuid)],
    )
    whitelist = FakePanel(
        name="whitelist",
        inbounds=[make_inbound(2)],
        clients=[make_panel_client("alice", [2], uuid=uuid)],
    )
    sub = await make_subscription(
        db,
        panels=[main],
        whitelist_panel=whitelist,
        lang_cfg=config_mock(_lang()),
        profiles=cfg["profiles"],
        nodes=cfg["nodes"],
    )
    try:
        limit, devices = await sub.device_svc.list_devices("alice")
        assert limit == 1
        device_id = str(devices[0]["id"])
        await db.set_auth_token("alice", "web-session")
        async with Quart(__name__).app_context():
            response, status = await get_subscription(
                sub, token=token, lang="en", ua="client", force_json=""
            )
            assert status == 200
            assert uuid in base64.b64decode(await response.get_data(as_text=True)).decode()
            await sub.device_svc.reset_device("alice", device_id)
            response, status = await get_subscription(
                sub, token=token, lang="en", ua="client", force_json=""
            )
            assert status == 401
            assert uuid not in await response.get_data(as_text=True)
            async with db.connection() as conn:
                row = await conn.row("SELECT token, uuid FROM devices WHERE id = ?", (device_id,))
            assert row is not None
            new_token, new_uuid = str(row[0]), str(row[1])
            assert new_token != token
            assert new_uuid != uuid
            response, status = await get_subscription(
                sub, token=new_token, lang="en", ua="client", force_json=""
            )
            assert status == 200
            decoded = base64.b64decode(await response.get_data(as_text=True)).decode()
            assert new_uuid in decoded
            assert uuid not in decoded
        assert all(panel.clients[0].uuid == new_uuid for panel in (main, whitelist))
        user = await db.get_user("alice")
        assert user is not None
        assert user["auth_token"] == "web-session"
    finally:
        await close_subscription(sub)
        await db.close()

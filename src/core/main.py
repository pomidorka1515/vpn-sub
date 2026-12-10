from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from argon2 import PasswordHasher

from loggers import Logger
from obfuscator import no_rename

from .common import SharedCoreResources
from .services.account import AccountService
from .services.bandwidth import BandwidthService
from .services.code import BusinessCodeService, CodeService
from .services.device import DeviceService
from .services.leaderboard import LeaderboardService
from .services.panel import PanelService
from .services.password import PasswordService
from .services.refresh import RefreshService
from .services.security import SecurityService
from .services.security_audit import SecurityAudit
from .services.security_observations import SecurityObservations
from .services.telegram import TelegramService
from .services.updates import UpdateService
from .services.user import BusinessUserService, CommonUserService

if TYPE_CHECKING:
    from app_runtime.offload import OffloadServices
    from config import AppConfig, LangConfig
    from db.database import Database
    from session.client import XUiSession

    from .common import Snapshot
    from .coordination import MutationCoordinator
    from .services.audit import AuditService

__all__: list[str] = ["Subscription"]


@no_rename
class Subscription:
    """Framework-free core; injected resources remain runtime-owned.

    Startup recovery is explicit and must precede public admission. Close
    drains mutations and cache/fanout tasks before the runtime closes I/O.
    """

    def __init__(
        self,
        *,
        cfg: Snapshot[AppConfig],
        lang_cfg: Snapshot[LangConfig],
        db: Database,
        panels: list[XUiSession],
        whitelist_panel: XUiSession | None,
        offloads: OffloadServices,
        coordinator: MutationCoordinator,
        audit_svc: AuditService,
        password_hasher: PasswordHasher | None = None,
        verbose: bool = False,
    ) -> None:
        self.panels = list(panels)
        if whitelist_panel is not None and whitelist_panel not in self.panels:
            self.panels.append(whitelist_panel)
        self.res = SharedCoreResources(
            log=Logger(type(self).__name__),
            cfg=cfg,
            lang_cfg=lang_cfg,
            db=db,
            panels=self.panels,
            whitelist_panel=whitelist_panel,
            offloads=offloads,
            coordinator=coordinator,
            password_hasher=password_hasher or PasswordHasher(),
            legacy_salt=cfg.view()["salt"],
            verbose=verbose,
        )
        self.audit_svc = audit_svc
        self.security_audit = SecurityAudit(db, audit_svc)
        self.security_observations = SecurityObservations()
        self.panel_svc = PanelService(self.res)
        self.device_svc = DeviceService(self.res, audit_svc=self.audit_svc, panel_svc=self.panel_svc)
        self.device_svc.invalidate_tokens = self._invalidate_tokens
        self.security_svc = SecurityService(self.res, self.device_svc, self.security_audit)
        self.device_svc.detection_status = self.security_svc.status
        self.update_svc = UpdateService(self.res, panel_svc=self.panel_svc)
        self.password_svc = PasswordService(self.res)
        self.user_svc = CommonUserService(self.res)
        self.bandwidth_svc = BandwidthService(
            self.res,
            panel_svc=self.panel_svc,
            user_svc=self.user_svc,
        )
        self.business_svc = BusinessUserService(
            self.res,
            user_svc=self.user_svc,
            panel_svc=self.panel_svc,
            password_svc=self.password_svc,
            audit_svc=self.audit_svc,
            bandwidth_svc=self.bandwidth_svc,
            device_svc=self.device_svc,
        )
        self.code_svc = CodeService(
            self.res,
            audit_svc=self.audit_svc,
            user_svc=self.business_svc,
        )
        self.business_code_svc = BusinessCodeService(
            self.res,
            audit_svc=self.audit_svc,
            password_svc=self.password_svc,
            user_svc=self.business_svc,
        )
        self.telegram_svc = TelegramService(
            self.res,
            user_svc=self.business_svc,
            code_svc=self.code_svc,
        )
        self.leaderboard_svc = LeaderboardService(
            self.res,
            user_svc=self.user_svc,
            bandwidth_svc=self.bandwidth_svc,
        )
        self._close_task: asyncio.Task[None] | None = None
        self._start_lock = asyncio.Lock()
        self._started = False
        self.account_svc = AccountService(
            self.res,
            password_svc=self.password_svc,
            user_svc=self.user_svc,
            business_svc=self.business_svc,
        )
        self.refresh_svc = RefreshService(
            self.res,
            user_svc=self.user_svc,
            business_svc=self.business_svc,
        )

    async def start(self) -> None:
        async with self._start_lock:
            if self._started:
                return
            await self.security_audit.prune()
            await self.device_svc.recover_pending()
            await self.business_code_svc.recover_rollback_failures()
            await self.business_svc.recover_pending()
            await self.security_svc.recover()
            self._started = True

    def _invalidate_tokens(self, tokens: set[str]) -> None:
        from builders.subscription import invalidate_tokens

        invalidate_tokens(self, tokens)

    async def close(self) -> None:
        if self._close_task is None:
            self.res.coordinator.registry.stop_admission()
            self._close_task = asyncio.create_task(self._close(), name="core:close")
        await asyncio.shield(self._close_task)

    async def _close(self) -> None:
        try:
            await self.update_svc.close()
            await self.res.coordinator.registry.drain()
            await self.panel_svc.close()
        finally:
            self.security_observations.clear()
            self.security_svc.clear()

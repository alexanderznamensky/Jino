from __future__ import annotations

import asyncio
import time
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .api import JinoCredentials, JinoDomainsClient, NightscoutEasyClient, parse_nightscout_accounts
from .const import (
    CONF_JINO_LOGIN, CONF_JINO_PASSWORD, CONF_NIGHTSCOUT_ACCOUNTS,
    CONF_SCAN_INTERVAL_MINUTES, DEFAULT_SCAN_INTERVAL_MINUTES, DOMAIN,
)


class ServiceBillingCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.entry = entry
        self._service_failures: set[str] = set()
        interval = entry.options.get(CONF_SCAN_INTERVAL_MINUTES, DEFAULT_SCAN_INTERVAL_MINUTES)
        super().__init__(
            hass=hass, logger=hass.data[DOMAIN]["logger"],
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(minutes=int(interval)), config_entry=entry,
        )

    def _fetch_jino(self) -> dict[str, Any]:
        client = JinoDomainsClient(JinoCredentials(
            self.entry.data[CONF_JINO_LOGIN], self.entry.data[CONF_JINO_PASSWORD]
        ))
        try:
            client.authenticate()
            return client.get_all()
        finally:
            client._session.close()

    @staticmethod
    def _fetch_nightscout(account) -> dict[str, Any]:
        client = NightscoutEasyClient(account)
        try:
            client.authenticate()
            return client.get_info()
        finally:
            client._session.close()

    @callback
    def _report_result(self, service: str, result: Any) -> bool:
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, BaseException):
            if service not in self._service_failures:
                # Never log exception text: it can contain credentials or tokens.
                self.logger.warning("Billing update failed for %s (%s)", service, type(result).__name__)
                self._service_failures.add(service)
            return False
        if service in self._service_failures:
            self.logger.info("Billing update recovered for %s", service)
            self._service_failures.discard(service)
        return True

    async def _async_update_data(self) -> dict[str, Any]:
        started = time.monotonic()
        raw = self.entry.options.get(
            CONF_NIGHTSCOUT_ACCOUNTS,
            self.entry.data.get(CONF_NIGHTSCOUT_ACCOUNTS, []),
        )
        try:
            accounts = parse_nightscout_accounts(raw)
        except Exception as err:
            self._report_result("Nightscout configuration", err)
            accounts = []
        else:
            self._report_result("Nightscout configuration", None)

        results = await asyncio.gather(
            self.hass.async_add_executor_job(self._fetch_jino),
            *(self.hass.async_add_executor_job(self._fetch_nightscout, account)
              for account in accounts),
            return_exceptions=True,
        )
        jino_ok = self._report_result("Jino", results[0])
        nightscout_data = []
        nightscout_available = []
        for index, result in enumerate(results[1:]):
            ok = self._report_result(f"Nightscout #{index + 1}", result)
            nightscout_available.append(ok)
            # Keep account indices stable even when an earlier account fails.
            nightscout_data.append(result if ok else {})

        # A partial (or complete) service outage must not prevent setup or polling.
        # Individual entities expose availability; the refresh button stays usable.
        return {
            "execution_seconds": round(time.monotonic() - started, 2),
            "jino": results[0] if jino_ok else {},
            "jino_available": jino_ok,
            "nightscout_easy": nightscout_data,
            "nightscout_available": nightscout_available,
        }

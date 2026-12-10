"""HTTP client for communicating with the local uso-strategy daemon."""
from __future__ import annotations

import subprocess
from typing import Any

import httpx

from ..config import DaemonConfig


class DaemonClientError(RuntimeError):
    pass


class DaemonClient:
    def __init__(self, cfg: DaemonConfig | None = None):
        self.cfg = cfg or DaemonConfig.load_or_create()
        self._http = httpx.Client(timeout=30.0, trust_env=False)

    def close(self) -> None:
        self._http.close()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.cfg.token}"}

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
        timeout: float | None = None,
    ) -> Any:
        try:
            kwargs: dict[str, Any] = {
                "params": params,
                "json": json_body,
                "headers": self._headers(),
            }
            if timeout is not None:
                kwargs["timeout"] = timeout
            r = self._http.request(
                method,
                self.cfg.base_url + path,
                **kwargs,
            )
        except httpx.HTTPError as exc:
            raise DaemonClientError(f"无法连接后台服务（{self.cfg.base_url}）：{exc}") from None
        try:
            body = r.json()
        except ValueError:
            raise DaemonClientError(f"后台返回非法响应（HTTP {r.status_code}）。") from None
        if r.status_code != 200 or not body.get("ok"):
            raise DaemonClientError(str(body.get("error") or f"HTTP {r.status_code}"))
        return body.get("data", body)

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/health")

    def state(self) -> dict[str, Any]:
        return self._request("GET", "/state")

    def settings(self) -> dict[str, Any]:
        return self._request("GET", "/settings")

    def save_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("PUT", "/settings", json_body=payload)

    def history(self, mode: str, *, strategy: str = "all") -> dict[str, Any]:
        return self._request("GET", "/history", params={"mode": mode, "strategy": strategy})

    def recent_events(self, limit: int = 120) -> list[dict[str, Any]]:
        return self._request("GET", "/events/recent", params={"limit": limit})

    def evaluate_now(self, *, strategy: str = "s1") -> dict[str, Any]:
        return self._request("POST", "/actions/evaluate-now", json_body={"strategy": strategy})

    def preview(self) -> dict[str, Any]:
        return self._request("POST", "/actions/preview")

    def enter_now(self, plan_hash: str | None = None, *, strategy: str = "s1") -> dict[str, Any]:
        body: dict[str, Any] = {"strategy": strategy}
        if plan_hash:
            body["plan_hash"] = plan_hash
        return self._request("POST", "/actions/enter-now", json_body=body, timeout=240.0)

    def close_now(self, cycle_id: int | None = None, *, strategy: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if cycle_id is not None:
            body["cycle_id"] = cycle_id
        if strategy:
            body["strategy"] = strategy
        return self._request("POST", "/actions/close-now", json_body=body, timeout=240.0)

    def pause(self) -> dict[str, Any]:
        return self._request("POST", "/actions/pause")

    def resume(self) -> dict[str, Any]:
        return self._request("POST", "/actions/resume")

    def run_backtest(
        self,
        settings_override: dict[str, Any],
        *,
        strategy: str = "s1",
        iv_hv_multiplier: float = 1.10,
        hold_spread_to_expiry: bool = True,
    ) -> dict[str, Any]:
        return self._request("POST", "/actions/backtest", json_body={
            "strategy": strategy,
            "settings": settings_override,
            "iv_hv_multiplier": iv_hv_multiplier,
            "hold_spread_to_expiry": hold_spread_to_expiry,
        })


def start_systemd_daemon() -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "start", "uso-strategy-daemon.service"],
            capture_output=True, text=True, timeout=10,
        )
        if proc.returncode == 0:
            return True, "已请求启动后台服务。"
        return False, proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
    except Exception as exc:
        return False, str(exc)

"""SMTP connection, without sending anything."""

from collections.abc import Callable

from app.config import settings
from app.core.events.email import get_smtp_tls_mode, open_smtp, smtp_client
from app.schemas.common import ServiceStatus
from app.services.health.contracts.health_check import HealthCheck


class EmailCheck(HealthCheck):
    name = "email"

    async def check(self, elapsed_ms: Callable[[], float]) -> ServiceStatus:
        if not (settings.smtp_host or settings.smtp_ip):
            return ServiceStatus(status="degraded", message="SMTP not configured")

        tls_mode = get_smtp_tls_mode()
        if settings.smtp_ip and tls_mode == "implicit":
            raise ValueError("SMTP_IP is incompatible with implicit TLS certificate SNI")
        smtp = smtp_client(tls_mode, timeout=2)
        await open_smtp(smtp, tls_mode)
        await smtp.quit()
        return ServiceStatus(
            status="healthy",
            latency_ms=elapsed_ms(),
            metadata={
                "host": settings.smtp_host,
                "ip": settings.smtp_ip,
                "port": settings.smtp_port,
                "user": settings.smtp_user,
            },
        )

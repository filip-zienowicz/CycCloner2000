"""Optional GlitchTip/Sentry reporting. Manual events use a bounded worker.

HTTP transport has its own queue; no flush or network wait runs on asyncio.
"""
import copy
import logging
import os
import queue
import re
import socket
import threading
from urllib.parse import urlsplit, urlunsplit

import sentry_sdk
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration

LOG = logging.getLogger("cyc.reporting")
PRIVATE_KEYS = {"authorization", "cookie", "cookies", "set-cookie", "password",
                "cyc_password", "cyc_secret", "body", "request_body", "ip_address",
                "remote_addr", "client_ip", "x-forwarded-for", "x-real-ip", "forwarded",
                "vars", "locals"}


def scrubber(*secrets):
    secrets = tuple(value for value in secrets if value)

    def before_send(event, hint):
        event = copy.deepcopy(event)
        request = event.get("request", {})
        ips = [event.get("extra", {}).pop("_cyc_client_ip", None),
               event.get("user", {}).get("ip_address"),
               request.get("env", {}).get("REMOTE_ADDR")]
        event.pop("user", None)
        for key in ("data", "body", "cookies", "query_string", "env"):
            request.pop(key, None)
        if isinstance(request.get("url"), str):
            parts = urlsplit(request["url"])
            request["url"] = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))

        def clean(value):
            if isinstance(value, dict):
                return {k: clean(v) for k, v in value.items() if k.lower() not in PRIVATE_KEYS}
            if isinstance(value, (tuple, list)):
                # Headers can also arrive as pairs, rather than a mapping.
                return [clean(v) for v in value if not (
                    isinstance(v, (list, tuple)) and len(v) == 2 and
                    str(v[0]).lower() in PRIVATE_KEYS)]
            if isinstance(value, str):
                for secret in (*secrets, *ips):
                    if secret:
                        value = value.replace(secret, "[Filtered]")
                value = re.sub(r"(?i)\b(password|cyc_password|authorization|cookie)\s*[:=]\s*[^\r\n]+",
                               r"\1=[Filtered]", value)
            return value

        return clean(event)
    return before_send


def normalize_error(line):
    line = re.sub(r"(?:/dev/)?\b(?:sd[a-z]+\d*|nvme\d+n\d+(?:p\d+)?|mmcblk\d+(?:p\d+)?)\b",
                  "<disk>", line)
    return re.sub(r"\d+(?:\.\d+)?", "#", line).strip()


class Reporter:
    def __init__(self, cfg, *, transport=None):
        self.client = None
        self.closed = False
        self.pending = queue.Queue(maxsize=256)
        self.host = os.getenv("CYC_STATION") or socket.gethostname()
        if not os.getenv("SENTRY_DSN"):
            return
        try:
            sentry_sdk.init(
                dsn=os.environ["SENTRY_DSN"],
                environment=os.getenv("SENTRY_ENVIRONMENT", "production"),
                release=os.getenv("CYC_VERSION", "dev"), server_name=self.host,
                send_default_pii=False, include_local_variables=False,
                traces_sample_rate=0, max_request_body_size="never",
                max_value_length=65536,
                default_integrations=False, auto_enabling_integrations=False,
                integrations=[StarletteIntegration(), FastApiIntegration()],
                before_send=scrubber(cfg.password, cfg.secret),
                transport=transport, shutdown_timeout=0,
            )
            self.client = sentry_sdk.get_client()
            threading.Thread(target=self._worker, name="cyc-reporting", daemon=True).start()
        except Exception:
            # A malformed DSN must not prevent a cloning station from starting.
            LOG.warning("Nie udało się włączyć raportowania błędów")

    def _worker(self):
        while True:
            event = self.pending.get()
            try:
                if event is None:
                    self.client.close(timeout=2)
                    return
                with sentry_sdk.isolation_scope() as scope:
                    scope.clear()
                    scope.set_client(self.client)
                    for key, value in event["tags"].items():
                        scope.set_tag(key, value)
                    scope.fingerprint = event["fingerprint"]
                    for key, value in event["extra"].items():
                        scope.set_extra(key, value)
                    sentry_sdk.capture_message(event["message"], level=event["level"])
            except Exception:
                LOG.warning("Nie udało się przekazać raportu błędu")
            finally:
                self.pending.task_done()

    def enqueue(self, event):
        if self.client and not self.closed:
            try:
                self.pending.put_nowait(event)
            except queue.Full:
                LOG.warning("Kolejka raportów błędów jest pełna")

    def close(self):
        if self.client and not self.closed:
            try:
                self.pending.put_nowait(None)
                self.closed = True
            except queue.Full:
                pass  # Daemon worker may be abandoned at process shutdown.

    def bind_client_ip(self, address):
        if self.client and not self.closed:
            # Only for before_send redaction, including exception messages and
            # source context; never retained in an outgoing event.
            sentry_sdk.get_isolation_scope().set_extra("_cyc_client_ip", address)

    def job(self, job):
        if job["status"] != "error" or job.get("operator_cancelled") or job.get("report_scheduled"):
            return
        job["report_scheduled"] = True
        disk = {key: job["disk"].get(key) for key in ("name", "path", "serial", "wwn", "model", "size")}
        error = job.get("first_error") or (job.get("error") or "Unknown error").splitlines()[0]
        self.enqueue(dict(
            message=f"{job['kind']}: {error}",
            level="warning" if job.get("warning") else "error",
            tags=dict(kind=job["kind"], image=job["image"], disk_serial=disk["serial"],
                      stage=job["stage"], host=self.host),
            fingerprint=[job["kind"], job["stage"], normalize_error(error)],
            extra=dict(kind=job["kind"], image=job["image"], disk=disk, stage=job["stage"],
                       partition=job.get("partition", 0), partitions=job.get("partitions", 0),
                       exit_code=job.get("exit_code"), error=job["error"],
                       log_tail="\n".join(line[:2048] for line in
                                          job.get("report_tail", job.get("tail", []))[-30:])),
        ))

    def inventory(self, error):
        self.enqueue(dict(message="Utrata wykrywania dysków przez co najmniej 30 s", level="warning",
                          tags=dict(kind="inventory", stage="wykrywanie dysków", host=self.host),
                          fingerprint=["inventory", "visibility"], extra=dict(error=error)))

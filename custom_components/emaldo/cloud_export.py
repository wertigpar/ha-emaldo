"""Export the cloud-issued identity of a battery, so it outlives the vendor cloud.

Only Emaldo's cloud hands out the E2E identity (end ids, group ids, end and
chat secrets) and the account user id. If the cloud goes away, a local
takeover (for example wertigpar/emaldo-local) needs that material and there is
no way to recreate it. The export writes what the integration already holds to
one JSON file under the Home Assistant config directory:

* ``e2e_credentials`` — the cached credentials the integration uses. They come
  from ``get_e2e_credentials``, so the export never logs in again and never
  rotates the chat secret out from under the live session.
* ``identity`` — the same values under the field names of emaldo-local's
  ``identity.json`` where a value exists. The battery's own ``end_secret`` and
  ``reg_token`` are only seen in the module's own login and stay empty.
* ``device`` and ``firmware`` — the device record and the firmware versions the
  cloud reports (without the download URL, which expires within minutes).

Pure module (no Home Assistant imports) so it can be tested standalone.
"""

from __future__ import annotations

import json
import os
from typing import Any

EXPORT_FORMAT = "emaldo-cloud-identity/1"
EXPORT_DIR = "emaldo_cloud_identity"
NOTICE = (
    "Secret: these values let anyone with network access talk to this battery "
    "as your account. Keep the file private, do not share or commit it."
)


def build_identity(creds: dict[str, Any], device: dict[str, Any], home_id: str) -> dict[str, Any]:
    """Map the integration's credentials to emaldo-local's identity.json fields."""
    return {
        "device_id": device.get("id", ""),
        "home_id": home_id,
        "model": device.get("model", ""),
        "name": device.get("name", ""),
        "country_code": device.get("country_code", ""),
        "delivery_area": device.get("delivery_area", ""),
        # The battery's end and group as the cloud names them to the app.
        "end_id": creds.get("recipient_end_id", ""),
        "group_id": creds.get("recipient_group_id", ""),
        # Only seen in the module's own login, never handed to the app.
        "end_secret": "",
        "reg_token": "",
        "app_end": creds.get("sender_end_id", ""),
        "app_group_id": creds.get("sender_group_id", ""),
        "app_end_secret": creds.get("sender_end_secret", ""),
        "home_end": creds.get("home_end_id", ""),
        "home_group_id": creds.get("home_group_id", ""),
        "home_end_secret": creds.get("home_end_secret", ""),
        "home_chat_secret": creds.get("home_chat_secret", ""),
        "user_id": creds.get("user_id", ""),
        "vendor_chat_secret": creds.get("chat_secret", ""),
        "vendor_relay_host": creds.get("host", ""),
    }


def build_export(
    creds: dict[str, Any],
    device: dict[str, Any],
    home_id: str,
    versions: list[dict[str, Any]] | None,
    *,
    exported_at: str,
    integration_version: str,
) -> dict[str, Any]:
    """The whole export document."""
    firmware = [
        {k: v for k, v in v_.items() if k != "url"}
        for v_ in (versions or [])
        if isinstance(v_, dict)
    ]
    return {
        "format": EXPORT_FORMAT,
        "notice": NOTICE,
        "exported_at": exported_at,
        "integration_version": integration_version,
        "identity": build_identity(creds, device, home_id),
        "e2e_credentials": dict(creds),
        "device": dict(device),
        "firmware": firmware,
    }


def write_export(directory: str, device_id: str, document: dict[str, Any]) -> str:
    """Write the document to ``<directory>/<device_id>.json`` (dir 0700, file 0600), atomically."""
    os.makedirs(directory, mode=0o700, exist_ok=True)
    os.chmod(directory, 0o700)
    safe_id = "".join(ch for ch in device_id if ch.isalnum() or ch in "-_") or "device"
    path = os.path.join(directory, f"{safe_id}.json")
    tmp = f"{path}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2, ensure_ascii=False)
    os.replace(tmp, path)
    os.chmod(path, 0o600)
    return path

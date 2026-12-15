"""flowmory package — Flowmory central hub."""

from __future__ import annotations

__version__ = "0.1.0"

# Shared CLI defaults. Reading them must not initialize the gateway or collection.
DEFAULT_GATEWAY_HOST = "127.0.0.1"
DEFAULT_GATEWAY_PORT = 8766
LAUNCHD_LABEL_PREFIX = "org.flowmory."
DEFAULT_LAUNCHD_LABEL = LAUNCHD_LABEL_PREFIX + "harvest"

# Shared limits for HTTP transport and automatic backups, independent of legacy restore.
MAX_BACKUP_BYTES = 16 * 1024 * 1024
MAX_EXPANDED_BACKUP_BYTES = 128 * 1024 * 1024
MAX_BACKUP_FILES = 19999  # Offline recovery permits 20,000 entries including the manifest.

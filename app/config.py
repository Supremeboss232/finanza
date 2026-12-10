"""App-local config shim re-exporting root config.settings."""
from config import settings
__all__ = ["settings"]

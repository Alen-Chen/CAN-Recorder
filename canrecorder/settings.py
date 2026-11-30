"""User settings in %APPDATA%\\CANRecorder\\settings.json.

Nothing here may raise: a read-only profile or hand-edited garbage must never
stop the app from starting, so every failure degrades to defaults. Tests point
CANRECORDER_CONFIG_DIR at a temp directory.
"""
from __future__ import annotations

import json
import os

from canrecorder.i18n import AUTO

APP_DIR_NAME = 'CANRecorder'
SETTINGS_NAME = 'settings.json'
ENV_DIR_OVERRIDE = 'CANRECORDER_CONFIG_DIR'

DEFAULTS = {
    'language': AUTO,
    'output_dir': '',                    # '' -> Documents\\CANRecorderLogs
    'max_file_mb': 100,
    'display_limit': 20000,
    'close_to_tray': True,
    'start_minimized': False,
    'bitrate': '500K',
}


def config_dir() -> str:
    override = (os.environ.get(ENV_DIR_OVERRIDE) or '').strip()
    if override:
        return override
    for name in ('APPDATA', 'LOCALAPPDATA'):
        base = (os.environ.get(name) or '').strip()
        if base:
            return os.path.join(base, APP_DIR_NAME)
    return os.path.join(os.path.expanduser('~'), '.canrecorder')


def settings_path() -> str:
    return os.path.join(config_dir(), SETTINGS_NAME)


def load_settings() -> dict:
    try:
        with open(settings_path(), 'r', encoding='utf-8') as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_settings(data: dict) -> bool:
    """Atomic write (temp + replace) so a crash never leaves truncated JSON."""
    path = settings_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write('\n')
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def get(key: str):
    """Stored value, or the built-in default for unknown/bad content."""
    data = load_settings()
    value = data.get(key)
    if key in DEFAULTS and type(value) is not type(DEFAULTS[key]):
        return DEFAULTS[key]
    return value if value is not None else DEFAULTS.get(key)


def set_value(key: str, value) -> bool:
    data = load_settings()
    data[key] = value
    return save_settings(data)


def default_output_dir() -> str:
    saved = (get('output_dir') or '').strip()
    if saved:
        return saved
    docs = os.path.join(os.path.expanduser('~'), 'Documents', 'CANRecorderLogs')
    return docs if os.path.isdir(os.path.dirname(docs)) else \
        os.path.join(os.path.expanduser('~'), 'CANRecorderLogs')

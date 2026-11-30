"""Display language layer: the English source string IS the message id.

Catalogs are plain Python dicts under canrecorder/locales/ - no .po/.mo build
step, trivially importable by PyInstaller (as hidden imports), unit-testable.
A missing key falls back to the English source, so the UI can never go blank.
Switching language is process-wide and takes effect through each widget's
retranslate() - no window rebuild, so a live recording survives the change.
"""
from __future__ import annotations

import ctypes
import importlib

AUTO = 'auto'
EN = 'en'
ZH_CN = 'zh_CN'
ZH_TW = 'zh_TW'
LANGUAGES = (EN, ZH_CN, ZH_TW)
LANGUAGE_NAMES = {EN: 'English', ZH_CN: '简体中文', ZH_TW: '繁體中文'}

_LANG_CHINESE = 0x0004
_TRADITIONAL = (0x01, 0x03, 0x05)     # TW / HK / MO sublangs
_SIMPLIFIED = (0x02, 0x04)            # CN / SG sublangs

_language = EN
_catalogs: dict[str, dict[str, str]] = {}


def _catalog(code: str) -> dict[str, str]:
    if code not in _catalogs:
        entries: dict[str, str] = {}
        if code != EN:
            try:
                module = importlib.import_module(f'canrecorder.locales.{code}')
                raw = getattr(module, 'CATALOG', {})
                if isinstance(raw, dict):
                    entries = {str(k): str(v) for k, v in raw.items()}
            except ImportError:
                entries = {}
        _catalogs[code] = entries
    return _catalogs[code]


def catalog_size(code: str) -> int:
    return len(_catalog(code))


def language_name(code: str) -> str:
    return LANGUAGE_NAMES.get(code, code)


def normalize_language(value: object) -> str:
    """'zh-TW', 'zh_Hant', 'EN_us', 'auto', '' -> canonical code or ''."""
    text = str(value or '').strip().replace('-', '_').lower()
    if not text or text == AUTO:
        return AUTO
    if text.startswith('zh'):
        if any(t in text for t in ('hant', 'tw', 'hk', 'mo')):
            return ZH_TW
        if any(t in text for t in ('hans', 'cn', 'sg', 'my')):
            return ZH_CN
        return AUTO
    if text.startswith('en'):
        return EN
    return ''


def detect_system_language(langid: int | None = None) -> str:
    """Map a Windows LANGID to one of LANGUAGES (ask the OS by default)."""
    if langid is None:
        try:
            langid = int(ctypes.windll.kernel32.GetUserDefaultUILanguage())
        except (AttributeError, OSError, ValueError):
            langid = 0
    if not langid or (langid & 0x003F) != _LANG_CHINESE:
        return EN
    sub = (langid >> 10) & 0x003F
    if sub in _TRADITIONAL:
        return ZH_TW
    if sub in _SIMPLIFIED:
        return ZH_CN
    return EN


def resolve_language(value: object) -> str:
    code = normalize_language(value)
    if code == AUTO:
        code = detect_system_language()
    return code if code in LANGUAGES else EN


def set_language(value: object) -> str:
    """Activate a language ('auto' follows the OS). Returns the code in force."""
    global _language
    _language = resolve_language(value)
    return _language


def current_language() -> str:
    return _language


def tr(msgid: str, **params) -> str:
    """Translate, then substitute {placeholders}; never raises, never empty."""
    text = msgid if _language == EN else _catalog(_language).get(msgid, msgid)
    if not params:
        return text
    try:
        return text.format(**params)
    except (KeyError, IndexError, ValueError):
        try:
            return msgid.format(**params)
        except (KeyError, IndexError, ValueError):
            return text


__all__ = ['AUTO', 'EN', 'ZH_CN', 'ZH_TW', 'LANGUAGES', 'LANGUAGE_NAMES',
           'catalog_size', 'current_language', 'detect_system_language',
           'language_name', 'normalize_language', 'resolve_language',
           'set_language', 'tr']

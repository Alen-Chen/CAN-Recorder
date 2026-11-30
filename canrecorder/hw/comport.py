"""COM-port discovery by USB VID, Windows-first.

Preferred source is the Windows registry (HKLM\\SYSTEM\\CurrentControlSet\\Enum\\USB
-> Device Parameters\\PortName), which needs no third-party package; pyserial is
used only to enrich descriptions when it happens to be installed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

USB_ENUM_KEY = r'SYSTEM\CurrentControlSet\Enum\USB'
_VID_PID_RE = re.compile(r'vid_([0-9a-f]{4})&pid_([0-9a-f]{4})', re.I)


@dataclass
class ComPort:
    port: str          # 'COM7'
    vid: int = 0
    pid: int = 0
    description: str = ''


def _registry_ports() -> list[ComPort]:
    import winreg
    out: list[ComPort] = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, USB_ENUM_KEY) as usb:
            for i in range(winreg.QueryInfoKey(usb)[0]):
                try:
                    name = winreg.EnumKey(usb, i)
                except OSError:
                    continue
                m = _VID_PID_RE.search(name)
                if m is None:
                    continue
                vid, pid = int(m.group(1), 16), int(m.group(2), 16)
                try:
                    with winreg.OpenKey(usb, name) as dev:
                        for j in range(winreg.QueryInfoKey(dev)[0]):
                            out += _instances(dev, winreg.EnumKey(dev, j),
                                              vid, pid, name)
                except OSError:
                    continue
    except OSError:
        return []
    return out


def _instances(dev, instance: str, vid: int, pid: int,
               name: str) -> list[ComPort]:
    """One USB device instance: keep it only if it published a COM port."""
    import winreg
    try:
        with winreg.OpenKey(dev, instance) as inst:
            try:
                with winreg.OpenKey(inst, 'Device Parameters') as params:
                    port, _ = winreg.QueryValueEx(params, 'PortName')
            except OSError:
                return []
    except OSError:
        return []
    port = str(port).strip()
    if not port.upper().startswith('COM'):
        return []
    return [ComPort(port=port, vid=vid, pid=pid, description=name)]


def _pyserial_ports() -> dict[str, ComPort]:
    """Optional enrichment: friendly names when pyserial is installed."""
    try:
        from serial.tools import list_ports
    except ImportError:
        return {}
    out = {}
    try:
        for info in list_ports.comports():
            out[info.device.upper()] = ComPort(
                port=info.device, vid=info.vid or 0, pid=info.pid or 0,
                description=info.description or '')
    except OSError:
        return {}
    return out


def list_com_ports() -> list[ComPort]:
    """All bound COM ports, registry first, pyserial descriptions on top."""
    ports = _registry_ports()
    friendly = _pyserial_ports()
    seen = {p.port.upper() for p in ports}
    for p in ports:
        extra = friendly.get(p.port.upper())
        if extra and extra.description:
            p.description = extra.description
    for key, p in friendly.items():
        if key not in seen:
            ports.append(p)
    ports.sort(key=lambda p: _com_number(p.port))
    return ports


def _com_number(port: str) -> int:
    digits = ''.join(c for c in port.upper() if c.isdigit())
    return int(digits) if digits else 0


def ports_by_vid(vid: int) -> list[ComPort]:
    return [p for p in list_com_ports() if p.vid == vid]

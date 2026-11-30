"""Adapter detection across the three families.

Never guesses when several families are attached: the list is returned as-is
and the UI makes the operator choose.
"""
from __future__ import annotations

from dataclasses import dataclass

from canrecorder.hw import comport
from canrecorder.hw.slcan import CANABLE_VID
from canrecorder.hw.zqwl import PID_MODELS, ZQWL_VID

CANALYST = 'canalyst'
ZQWL = 'zqwl'
CANABLE = 'canable'
FAMILIES = (CANALYST, ZQWL, CANABLE)
FAMILY_NAMES = {CANALYST: 'CANalyst-II / ControlCAN', ZQWL: 'ZQWL',
                CANABLE: 'CANable 2.0'}


@dataclass
class AdapterInfo:
    family: str
    name: str
    channels: int
    fd_capable: bool
    port: str = ''            # COM port for the serial families
    dev_index: int = 0        # ControlCAN device index


def detect_adapters() -> list[AdapterInfo]:
    """Every adapter we can find, in family order."""
    out: list[AdapterInfo] = []
    from canrecorder.hw import controlcan
    for i in range(controlcan.find_canalyst_devices()):
        out.append(AdapterInfo(CANALYST, 'CANalyst-II (USBCAN-2)',
                               controlcan.CHANNELS, False, dev_index=i))
    for p in comport.ports_by_vid(ZQWL_VID):
        model, ch, fd = PID_MODELS.get(p.pid, ('ZQWL USB-CAN', 2, False))
        out.append(AdapterInfo(ZQWL, model, ch, fd, port=p.port))
    for p in comport.ports_by_vid(CANABLE_VID):
        out.append(AdapterInfo(CANABLE, 'CANable 2.0 (slcan)', 1, True,
                               port=p.port))
    return out


def find_by_key(adapters: list[AdapterInfo], family: str, port: str = '',
                dev_index: int = 0) -> AdapterInfo | None:
    for a in adapters:
        if a.family != family:
            continue
        if family == CANALYST and a.dev_index == dev_index:
            return a
        if family != CANALYST and a.port == port:
            return a
    return None

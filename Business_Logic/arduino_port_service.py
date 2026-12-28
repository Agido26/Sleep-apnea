"""
Serial port discovery: lists every connected port and recognises Arduino boards.
It never opens a port, so it cannot disturb a running session.
"""
from dataclasses import dataclass

import serial.tools.list_ports


@dataclass(frozen=True)
class PortInfo:
    device: str         # e.g. "COM4"
    description: str    # text reported by the operating system
    is_arduino: bool    # official board or a common clone chip

    @property
    def label(self) -> str:
        tag = "  ✔ Arduino" if self.is_arduino else ""
        return f"{self.device} — {self.description}{tag}"


class ArduinoPortService:
    OFFICIAL_VIDS = {0x2341, 0x2A03}                    # Arduino
    CLONE_VIDS = {0x1A86, 0x10C4, 0x0403}               # CH340, CP210x, FTDI

    def list_ports(self) -> list:
        """All connected ports: official Arduino first, then clones, then others."""
        ranked = []
        for port in serial.tools.list_ports.comports():
            description = port.description or "Unknown device"
            if port.vid in self.OFFICIAL_VIDS or "arduino" in description.lower():
                rank = 0
            elif port.vid in self.CLONE_VIDS:
                rank = 1
            else:
                rank = 2
            ranked.append((rank, port.device, PortInfo(port.device, description, rank < 2)))
        return [info for _, _, info in sorted(ranked, key=lambda r: r[:2])]

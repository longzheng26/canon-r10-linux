"""File-IO SCSI tunnel transport for Canon imageFORMULA R10.

The Canon imageFORMULA R10 enumerates as a USB Mass Storage device (1083:167f)
exposing a FAT volume labeled ONTOUCHLITE containing two special virtual files:
  - transfer.dat (2 MiB): SCSI CDB command + Data-Out channel and status register
  - INDATA.dat   (2 MiB): SCSI Data-In channel

This transport implements the exact CCanoFileScanner protocol from R10Lite.ds
without requiring root privileges or detaching usb-storage.
"""

from __future__ import annotations

import atexit
import logging
import os
import signal
import struct
import time
from pathlib import Path
from typing import Iterable, Optional, Tuple

from .sense import SenseInfo, TransportError, parse_sense

log = logging.getLogger(__name__)

# Exact 6 opcodes that send a Data-Out packet at transfer.dat offset 0x1c
DATA_OUT_OPCODES = frozenset({0x15, 0x1B, 0x24, 0x2A, 0xD6, 0xE1})

INDATA_FILE_SIZE = 0x200000  # 2 MiB
TRANSFER_HEADER_BACKUP_SIZE = 0x200  # 512 bytes
MAX_READ_CHUNK = 0x100000  # 1 MiB per READ command


def _read_proc_mounts() -> list[str]:
    """Return candidate mount points from /proc/mounts, prioritizing vfat/ONTOUCHLITE."""
    preferred: list[str] = []
    others: list[str] = []
    try:
        with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                # Unescape octal escapes like \040 (space)
                mnt = parts[1].encode("utf-8").decode("unicode_escape")
                fstype = parts[2].lower()
                if "ontouch" in mnt.lower():
                    preferred.append(mnt)
                elif fstype in ("vfat", "msdos", "fat", "exfat"):
                    others.append(mnt)
    except OSError:
        pass
    return preferred + others


def find_r10_mount(explicit_path: Optional[str | Path] = None) -> Path:
    """Locate the mounted Canon R10 ONTOUCHLITE volume.

    Checks an explicit path first, then /proc/mounts, then common desktop
    automount directories (/run/media/*, /media/*, /mnt/*).
    """
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(Path(explicit_path))
    else:
        for m in _read_proc_mounts():
            candidates.append(Path(m))
        for base in ("/run/media", "/media", "/mnt"):
            base_p = Path(base)
            if not base_p.is_dir():
                continue
            try:
                for child in base_p.iterdir():
                    if child.is_dir():
                        if "ontouch" in child.name.lower():
                            candidates.append(child)
                        # /run/media/<user>/ONTOUCHLITE
                        try:
                            for sub in child.iterdir():
                                if sub.is_dir() and "ontouch" in sub.name.lower():
                                    candidates.append(sub)
                        except OSError:
                            pass
            except OSError:
                pass

    seen: set[str] = set()
    for path in candidates:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        tfile = path / "transfer.dat"
        ifile = path / "INDATA.dat"
        if tfile.is_file() and ifile.is_file():
            try:
                with open(tfile, "rb") as f:
                    hdr = f.read(0x40)
                if b"CANON" in hdr and b"R10" in hdr:
                    return path
                # If a previous crashed run left transfer.dat dirty, still match
                # if TOUCHDRL.ini references Scanner=R10
                ini = path / "TOUCHDRL.ini"
                if ini.is_file() and b"R10" in ini.read_bytes():
                    return path
            except OSError:
                continue

    raise TransportError(
        "Canon imageFORMULA R10 volume (ONTOUCHLITE with transfer.dat & INDATA.dat) not found.\n"
        "Make sure the R10 is plugged in, powered on (feed tray open), and its ONTOUCHLITE "
        "USB volume is mounted (or pass --mount /path/to/ONTOUCHLITE)."
    )


def _drop_page_cache(fd: int) -> None:
    """Advise the Linux kernel to drop cached pages so pread() fetches live scanner data."""
    if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass


def _pread_exact(fd: int, length: int, offset: int) -> bytes:
    buf = bytearray()
    while len(buf) < length:
        chunk = os.pread(fd, length - len(buf), offset + len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def _pwrite_exact(fd: int, data: bytes, offset: int) -> None:
    mv = memoryview(data)
    written = 0
    while written < len(data):
        n = os.pwrite(fd, mv[written:], offset + written)
        if n <= 0:
            raise TransportError(f"Short write at offset {offset + written}")
        written += n


class R10FileTransport:
    """Low-level SCSI-over-File-IO transport for Canon R10.

    Safely saves the first 512 bytes of transfer.dat upon open() and restores
    them upon close(), via context manager, atexit, and SIGINT/SIGTERM hooks.
    """

    def __init__(
        self,
        mount_path: Optional[str | Path] = None,
        timeout: float = 30.0,
        poll_interval: float = 0.015,
        init_indata: bool = True,
    ):
        self.mount_path = Path(mount_path) if mount_path else None
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.init_indata = init_indata

        self._tfd: Optional[int] = None
        self._ifd: Optional[int] = None
        self._saved_header: Optional[bytes] = None
        self._is_open = False
        self._prev_sigint = None
        self._prev_sigterm = None

    @property
    def is_open(self) -> bool:
        return self._is_open

    def open(self) -> None:
        if self._is_open:
            return
        if self.mount_path is None:
            self.mount_path = find_r10_mount()
        tpath = self.mount_path / "transfer.dat"
        ipath = self.mount_path / "INDATA.dat"
        if not tpath.is_file() or not ipath.is_file():
            raise TransportError(f"Missing transfer.dat or INDATA.dat in {self.mount_path}")

        flags = os.O_RDWR | getattr(os, "O_SYNC", 0)
        try:
            self._tfd = os.open(str(tpath), flags)
            self._ifd = os.open(str(ipath), flags)
        except OSError as exc:
            self._close_fds()
            raise TransportError(
                f"Cannot open {tpath} / {ipath} for read/write: {exc}\n"
                "Ensure the ONTOUCHLITE volume is mounted read-write and owned by your user."
            ) from exc

        try:
            _drop_page_cache(self._tfd)
            self._saved_header = _pread_exact(self._tfd, TRANSFER_HEADER_BACKUP_SIZE, 0)
            if len(self._saved_header) < TRANSFER_HEADER_BACKUP_SIZE:
                raise TransportError(
                    f"transfer.dat header too short ({len(self._saved_header)} bytes)"
                )

            if self.init_indata:
                # CCanoFileScanner::Open clears INDATA.dat (2 MiB of zeros) on open
                # so the FAT cluster chain is allocated and ready for firmware DMA.
                zero_chunk = b"\x00" * 0x40000  # 256 KiB chunks
                for off in range(0, INDATA_FILE_SIZE, len(zero_chunk)):
                    _pwrite_exact(self._ifd, zero_chunk, off)
                os.fsync(self._ifd)

            self._is_open = True
            self._install_cleanup_hooks()
        except Exception:
            self.close()
            raise

    def _install_cleanup_hooks(self) -> None:
        atexit.register(self._safe_restore_and_close)
        # Only register signal handlers if running on the main thread
        try:
            self._prev_sigint = signal.getsignal(signal.SIGINT)
            self._prev_sigterm = signal.getsignal(signal.SIGTERM)

            def _handle_sig(signum, frame):
                self._safe_restore_and_close()
                prev = self._prev_sigint if signum == signal.SIGINT else self._prev_sigterm
                if callable(prev):
                    prev(signum, frame)
                elif signum == signal.SIGINT:
                    raise KeyboardInterrupt()
                else:
                    raise SystemExit(128 + signum)

            signal.signal(signal.SIGINT, _handle_sig)
            signal.signal(signal.SIGTERM, _handle_sig)
        except ValueError:
            # Not in main thread (e.g., GUI worker thread)
            pass

    def _safe_restore_and_close(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _close_fds(self) -> None:
        if self._tfd is not None:
            try:
                os.close(self._tfd)
            except OSError:
                pass
            self._tfd = None
        if self._ifd is not None:
            try:
                os.close(self._ifd)
            except OSError:
                pass
            self._ifd = None

    def close(self) -> None:
        if self._tfd is not None and self._saved_header is not None:
            try:
                _pwrite_exact(self._tfd, self._saved_header, 0)
                os.fsync(self._tfd)
                log.debug("Restored 512-byte transfer.dat header")
            except OSError as exc:
                log.warning("Failed to restore transfer.dat header: %s", exc)
            finally:
                self._saved_header = None
        self._close_fds()
        self._is_open = False
        try:
            atexit.unregister(self._safe_restore_and_close)
        except Exception:
            pass

    def __enter__(self) -> "R10FileTransport":
        self.open()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def _require_open(self) -> Tuple[int, int]:
        if not self._is_open or self._tfd is None or self._ifd is None:
            raise TransportError("Transport is not open")
        return self._tfd, self._ifd

    def execute_raw(
        self,
        cdb: bytes,
        data_out: Optional[bytes] = None,
        data_in_len: int = 0,
        timeout: Optional[float] = None,
    ) -> Tuple[int, bytes]:
        """Send a raw SCSI CDB over transfer.dat / INDATA.dat and return (status, data_in).

        Args:
            cdb: 6..12 byte SCSI Command Descriptor Block.
            data_out: Optional Data-Out payload (required for opcodes in DATA_OUT_OPCODES).
            data_in_len: Number of bytes to read from INDATA.dat on completion.
            timeout: Command response timeout in seconds.

        Returns:
            (status_u32_be, data_in_bytes)
        """
        tfd, ifd = self._require_open()
        if not cdb or len(cdb) > 12:
            raise ValueError(f"Invalid CDB length: {len(cdb)}")

        opcode = cdb[0]
        cdb12 = cdb.ljust(12, b"\x00")
        cmd_pkt = struct.pack(">IHHI", 0x14, 0x0001, 0x9000, 0) + cdb12

        log.debug(
            "SCSI TX op=0x%02x cdb=%s out=%d in=%d",
            opcode,
            cdb.hex(),
            len(data_out) if data_out else 0,
            data_in_len,
        )

        # 1. Write 24-byte command packet at offset 0x00
        _pwrite_exact(tfd, cmd_pkt, 0x00)
        os.fsync(tfd)

        # 2. If Data-Out command, write Data-Out packet at offset 0x1c
        if opcode in DATA_OUT_OPCODES or data_out is not None:
            payload = data_out or b""
            # CCanoDR always packs header + payload into a zeroed buffer
            data_pkt = struct.pack(">IHHI", len(payload) + 8, 0x0002, 0xB000, 0) + payload
            _pwrite_exact(tfd, data_pkt, 0x1C)
            os.fsync(tfd)

        # 3. Trigger firmware execution by writing 0xFFFFFFFF at offset 0x18
        _pwrite_exact(tfd, b"\xff\xff\xff\xff", 0x18)
        os.fsync(tfd)

        # 4. Poll offset 0x18 until firmware writes the 4-byte response status
        deadline = time.monotonic() + (timeout if timeout is not None else self.timeout)
        status_bytes = b"\xff\xff\xff\xff"
        sleep_s = self.poll_interval
        while True:
            _drop_page_cache(tfd)
            status_bytes = _pread_exact(tfd, 4, 0x18)
            if status_bytes != b"\xff\xff\xff\xff":
                break
            if time.monotonic() >= deadline:
                raise TransportError(
                    f"Timeout waiting for R10 response to opcode 0x{opcode:02x} ({cdb.hex()})"
                )
            time.sleep(sleep_s)
            # Adaptive backoff up to 50ms for long operations (paper feed, calibration)
            if sleep_s < 0.05:
                sleep_s = min(0.05, sleep_s * 1.25)

        status = struct.unpack(">I", status_bytes)[0]
        log.debug("SCSI RX op=0x%02x status=0x%08x", opcode, status)

        # 5. Read Data-In from INDATA.dat if requested
        data_in = b""
        if data_in_len > 0:
            _drop_page_cache(ifd)
            data_in = _pread_exact(ifd, data_in_len, 0)

        return status, data_in

    def request_sense(self) -> SenseInfo:
        """Issue SCSI REQUEST SENSE (0x03) and parse the 14-byte sense data."""
        cdb = bytes([0x03, 0x00, 0x00, 0x00, 0x0E, 0x00])
        _, raw = self.execute_raw(cdb, data_in_len=14)
        sense = parse_sense(raw)
        log.debug("REQUEST SENSE -> %s", sense)
        return sense

    def execute(
        self,
        cdb: bytes,
        data_out: Optional[bytes] = None,
        data_in_len: int = 0,
        timeout: Optional[float] = None,
    ) -> Tuple[int, bytes, Optional[SenseInfo]]:
        """Execute a SCSI command and automatically fetch REQUEST SENSE on non-zero status."""
        status, data_in = self.execute_raw(
            cdb, data_out=data_out, data_in_len=data_in_len, timeout=timeout
        )
        sense: Optional[SenseInfo] = None
        if status != 0:
            sense = self.request_sense()
        return status, data_in, sense

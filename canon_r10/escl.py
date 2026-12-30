"""Local eSCL (AirScan) HTTP bridge (`r10-escl`) for Canon imageFORMULA R10.

Exposes the Canon R10 as a standard eSCL scanner on localhost (default port 8080)
and optionally advertises it over mDNS (`_uscan._tcp`) via `avahi-publish-service`,
allowing standard Linux SANE frontends (GNOME Document Scanner / `simple-scan`,
`gscan2pdf`, `xsane`, `scanimage`) to use the R10 natively via `sane-airscan`!
"""

from __future__ import annotations

import argparse
import io
import logging
import shutil
import subprocess
import threading
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Optional

from .scanner import CanonR10Scanner, ScanConfig
from .sense import CanonR10Error, NoPaperError

log = logging.getLogger(__name__)

SCAN_NS = "http://schemas.hp.com/imaging/escl/2011/05/03"
PWG_NS = "http://www.pwg.org/schemas/2010/12/sm"


@dataclass
class EsclJob:
    job_id: str
    config: ScanConfig
    mime_type: str = "image/jpeg"
    images: List[bytes] = field(default_factory=list)
    cursor: int = 0
    state: str = "Pending"  # Pending, Processing, Completed, Aborted, Canceled
    error: Optional[str] = None


class EsclScannerService:
    """Thread-safe controller backing the eSCL HTTP endpoints."""

    def __init__(self, mount_path: Optional[str] = None):
        self.mount_path = mount_path
        self.lock = threading.Lock()
        self.jobs: Dict[str, EsclJob] = {}
        self.device_uuid = str(uuid.uuid5(uuid.NAMESPACE_DNS, "canon-imageformula-r10.local"))

    def capabilities_xml(self) -> bytes:
        # eSCL coordinates are in 1/300 inch units: 8.5 in = 2550, 14.0 in = 4200
        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<scan:ScannerCapabilities xmlns:scan="{SCAN_NS}" xmlns:pwg="{PWG_NS}">
  <pwg:Version>2.63</pwg:Version>
  <pwg:MakeAndModel>Canon imageFORMULA R10</pwg:MakeAndModel>
  <pwg:SerialNumber>CANON-R10-LINUX</pwg:SerialNumber>
  <scan:UUID>{self.device_uuid}</scan:UUID>
  <scan:Adf>
    <scan:AdfSimplexInputCaps>
      <scan:MinWidth>300</scan:MinWidth>
      <scan:MaxWidth>2550</scan:MaxWidth>
      <scan:MinHeight>300</scan:MinHeight>
      <scan:MaxHeight>4200</scan:MaxHeight>
      <scan:MaxScanRegions>1</scan:MaxScanRegions>
      <scan:SettingProfiles>
        <scan:SettingProfile>
          <scan:ColorModes>
            <scan:ColorMode>RGB24</scan:ColorMode>
            <scan:ColorMode>Grayscale8</scan:ColorMode>
            <scan:ColorMode>BlackAndWhite1</scan:ColorMode>
          </scan:ColorModes>
          <scan:DocumentFormats>
            <pwg:DocumentFormat>image/jpeg</pwg:DocumentFormat>
            <pwg:DocumentFormat>image/png</pwg:DocumentFormat>
          </scan:DocumentFormats>
          <scan:SupportedResolutions>
            <scan:DiscreteResolutions>
              <scan:DiscreteResolution><scan:XResolution>150</scan:XResolution><scan:YResolution>150</scan:YResolution></scan:DiscreteResolution>
              <scan:DiscreteResolution><scan:XResolution>200</scan:XResolution><scan:YResolution>200</scan:YResolution></scan:DiscreteResolution>
              <scan:DiscreteResolution><scan:XResolution>300</scan:XResolution><scan:YResolution>300</scan:YResolution></scan:DiscreteResolution>
              <scan:DiscreteResolution><scan:XResolution>400</scan:XResolution><scan:YResolution>400</scan:YResolution></scan:DiscreteResolution>
              <scan:DiscreteResolution><scan:XResolution>600</scan:XResolution><scan:YResolution>600</scan:YResolution></scan:DiscreteResolution>
            </scan:DiscreteResolutions>
          </scan:SupportedResolutions>
        </scan:SettingProfile>
      </scan:SettingProfiles>
    </scan:AdfSimplexInputCaps>
    <scan:AdfDuplexInputCaps>
      <scan:MinWidth>300</scan:MinWidth>
      <scan:MaxWidth>2550</scan:MaxWidth>
      <scan:MinHeight>300</scan:MinHeight>
      <scan:MaxHeight>4200</scan:MaxHeight>
      <scan:MaxScanRegions>1</scan:MaxScanRegions>
      <scan:SettingProfiles>
        <scan:SettingProfile>
          <scan:ColorModes>
            <scan:ColorMode>RGB24</scan:ColorMode>
            <scan:ColorMode>Grayscale8</scan:ColorMode>
            <scan:ColorMode>BlackAndWhite1</scan:ColorMode>
          </scan:ColorModes>
          <scan:DocumentFormats>
            <pwg:DocumentFormat>image/jpeg</pwg:DocumentFormat>
            <pwg:DocumentFormat>image/png</pwg:DocumentFormat>
          </scan:DocumentFormats>
          <scan:SupportedResolutions>
            <scan:DiscreteResolutions>
              <scan:DiscreteResolution><scan:XResolution>150</scan:XResolution><scan:YResolution>150</scan:YResolution></scan:DiscreteResolution>
              <scan:DiscreteResolution><scan:XResolution>200</scan:XResolution><scan:YResolution>200</scan:YResolution></scan:DiscreteResolution>
              <scan:DiscreteResolution><scan:XResolution>300</scan:XResolution><scan:YResolution>300</scan:YResolution></scan:DiscreteResolution>
              <scan:DiscreteResolution><scan:XResolution>400</scan:XResolution><scan:YResolution>400</scan:YResolution></scan:DiscreteResolution>
              <scan:DiscreteResolution><scan:XResolution>600</scan:XResolution><scan:YResolution>600</scan:YResolution></scan:DiscreteResolution>
            </scan:DiscreteResolutions>
          </scan:SupportedResolutions>
        </scan:SettingProfile>
      </scan:SettingProfiles>
    </scan:AdfDuplexInputCaps>
    <scan:FeederCapacity>20</scan:FeederCapacity>
    <scan:AdfOptions>
      <scan:AdfOption>Duplex</scan:AdfOption>
    </scan:AdfOptions>
  </scan:Adf>
</scan:ScannerCapabilities>
"""
        return xml.encode("utf-8")

    def status_xml(self) -> bytes:
        adf_state = "ScannerAdfEmpty"
        scanner_state = "Idle"
        with self.lock:
            try:
                with CanonR10Scanner(mount_path=self.mount_path) as sc:
                    doc = sc.status()
                    if doc.has_paper:
                        adf_state = "ScannerAdfLoaded"
            except Exception as exc:
                log.debug("eSCL status probe notice: %s", exc)
                scanner_state = "Stopped"

        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<scan:ScannerStatus xmlns:scan="{SCAN_NS}" xmlns:pwg="{PWG_NS}">
  <pwg:Version>2.63</pwg:Version>
  <pwg:State>{scanner_state}</pwg:State>
  <scan:AdfState>{adf_state}</scan:AdfState>
</scan:ScannerStatus>
"""
        return xml.encode("utf-8")

    def parse_scan_settings(self, xml_body: bytes) -> tuple[ScanConfig, str]:
        dpi = 300
        mode = "color"
        duplex = False
        mime = "image/jpeg"

        try:
            root = ET.fromstring(xml_body)
            for elem in root.iter():
                tag = elem.tag.split("}")[-1]
                text = (elem.text or "").strip()
                if tag == "XResolution" and text.isdigit():
                    dpi = int(text)
                elif tag == "ColorMode":
                    if "Gray" in text:
                        mode = "gray"
                    elif "BlackAndWhite" in text or "Binary" in text:
                        mode = "bw"
                    else:
                        mode = "color"
                elif tag == "Duplex":
                    duplex = text.lower() == "true"
                elif tag == "DocumentFormat" and text in ("image/jpeg", "image/png"):
                    mime = text
        except ET.ParseError as exc:
            log.warning("Could not parse eSCL ScanSettings XML (%s); using defaults", exc)

        dpi = min(600, max(150, dpi))
        return ScanConfig(dpi=dpi, mode=mode, duplex=duplex, auto_crop=True), mime

    def create_job(self, xml_body: bytes) -> EsclJob:
        cfg, mime = self.parse_scan_settings(xml_body)
        job_id = str(uuid.uuid4())
        job = EsclJob(job_id=job_id, config=cfg, mime_type=mime, state="Processing")
        self.jobs[job_id] = job

        with self.lock:
            try:
                with CanonR10Scanner(mount_path=self.mount_path) as sc:
                    pages = sc.scan_batch(cfg)
                for p in pages:
                    buf = io.BytesIO()
                    if mime == "image/png":
                        p.image.save(buf, format="PNG", dpi=(cfg.dpi, cfg.dpi))
                    else:
                        im = p.image.convert("RGB") if p.image.mode not in ("RGB", "L") else p.image
                        im.save(buf, format="JPEG", quality=92, dpi=(cfg.dpi, cfg.dpi))
                    job.images.append(buf.getvalue())
                job.state = "Completed"
            except NoPaperError:
                job.state = "Completed"
            except CanonR10Error as exc:
                job.state = "Aborted"
                job.error = str(exc)
                raise
        return job


def make_handler(service: EsclScannerService):
    class EsclHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            log.info("eSCL %s - %s", self.address_string(), fmt % args)

        def _send(self, code: int, content_type: str, body: bytes, extra_headers=None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0].rstrip("/")
            if path == "/eSCL/ScannerCapabilities":
                self._send(200, "text/xml; charset=utf-8", service.capabilities_xml())
                return
            if path == "/eSCL/ScannerStatus":
                self._send(200, "text/xml; charset=utf-8", service.status_xml())
                return
            if path.startswith("/eSCL/ScanJobs/") and path.endswith("/NextDocument"):
                parts = path.split("/")
                job_id = parts[3] if len(parts) >= 5 else ""
                job = service.jobs.get(job_id)
                if job is None:
                    self._send(404, "text/plain", b"Job not found")
                    return
                if job.cursor < len(job.images):
                    img_bytes = job.images[job.cursor]
                    job.cursor += 1
                    self._send(200, job.mime_type, img_bytes)
                    return
                self._send(404, "text/plain", b"No more documents")
                return
            self._send(404, "text/plain", b"Not Found")

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0].rstrip("/")
            if path == "/eSCL/ScanJobs":
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length > 0 else b""
                try:
                    job = service.create_job(body)
                except CanonR10Error as exc:
                    self._send(503, "text/plain", str(exc).encode("utf-8"))
                    return
                loc = f"http://{self.headers.get('Host', '127.0.0.1:8080')}/eSCL/ScanJobs/{job.job_id}"
                self._send(201, "text/plain", b"", extra_headers={"Location": loc})
                return
            self._send(404, "text/plain", b"Not Found")

        def do_DELETE(self) -> None:
            path = self.path.split("?", 1)[0].rstrip("/")
            if path.startswith("/eSCL/ScanJobs/"):
                job_id = path.split("/")[-1]
                service.jobs.pop(job_id, None)
                self._send(200, "text/plain", b"Deleted")
                return
            self._send(404, "text/plain", b"Not Found")

    return EsclHandler


def _start_avahi_publisher(port: int, device_uuid: str) -> Optional[subprocess.Popen]:
    if not shutil.which("avahi-publish-service"):
        return None
    cmd = [
        "avahi-publish-service",
        "Canon imageFORMULA R10",
        "_uscan._tcp",
        str(port),
        "txtvers=1",
        "vers=2.63",
        "rs=eSCL",
        "ty=Canon imageFORMULA R10",
        "pdl=image/jpeg,image/png",
        "cs=color,grayscale,binary",
        "is=adf",
        "duplex=T",
        f"uuid={device_uuid}",
    ]
    try:
        return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return None


def main() -> int:
    p = argparse.ArgumentParser(
        prog="r10-escl",
        description="Local eSCL (AirScan) bridge for Canon imageFORMULA R10 (works with sane-airscan / GNOME Document Scanner).",
    )
    p.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    p.add_argument("--port", type=int, default=8080, help="Bind port (default: 8080).")
    p.add_argument("--mount", default=None, help="Explicit ONTOUCHLITE mount path.")
    p.add_argument(
        "--no-mdns",
        action="store_true",
        help="Disable Avahi mDNS advertisement (you can still configure /etc/sane.d/airscan.conf manually).",
    )
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    service = EsclScannerService(mount_path=args.mount)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(service))

    avahi_proc = None
    if not args.no_mdns:
        avahi_proc = _start_avahi_publisher(args.port, service.device_uuid)
        if avahi_proc:
            print(f"Advertising 'Canon imageFORMULA R10' via Avahi mDNS (_uscan._tcp) on port {args.port}")
        else:
            print("Note: avahi-publish-service not found; add this to /etc/sane.d/airscan.conf:")
            print(f'  "Canon R10" = http://{args.host}:{args.port}/eSCL')

    print(f"Canon R10 eSCL bridge listening at http://{args.host}:{args.port}/eSCL (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down eSCL bridge...")
    finally:
        server.server_close()
        if avahi_proc is not None:
            avahi_proc.terminate()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

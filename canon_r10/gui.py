"""Native Linux Tkinter desktop GUI (`r10gui`) for Canon imageFORMULA R10."""

from __future__ import annotations

import logging
import queue
import sys
import threading
from pathlib import Path
from typing import List, Optional

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError as exc:
    print(
        "Error: Python's Tkinter GUI library is not installed.\n"
        "Install it for your Linux distribution:\n"
        "  Ubuntu/Debian/Mint : sudo apt install python3-tk\n"
        "  Fedora             : sudo dnf install python3-tkinter\n"
        "  Arch Linux         : sudo pacman -S tk\n"
        "Or use the command-line scanner (`r10scan`) which does not require Tkinter.",
        file=sys.stderr,
    )
    raise SystemExit(1) from exc

from PIL import Image, ImageTk

from . import __version__
from .processing import save_pages
from .scanner import CanonR10Scanner, SUPPORTED_DPIS, ScanConfig, ScannedPage
from .sense import CanonR10Error, NoPaperError

log = logging.getLogger(__name__)


class CanonR10App(tk.Tk):
    """Lightweight, responsive desktop scanner app for the Canon imageFORMULA R10."""

    def __init__(self, mount_path: Optional[str] = None):
        super().__init__()
        self.title(f"Canon imageFORMULA R10 Scanner v{__version__}")
        self.geometry("1120x740")
        self.minsize(880, 580)

        self.mount_path = mount_path
        self.scanner: Optional[CanonR10Scanner] = None
        self._scanner_lock = threading.Lock()
        self._scanning = False
        self._cancel_requested = False

        self.pages: List[ScannedPage] = []
        self.selected_index: Optional[int] = None
        self._preview_tk: Optional[ImageTk.PhotoImage] = None
        self._thumb_refs: List[ImageTk.PhotoImage] = []
        self._ui_queue: "queue.Queue[tuple]" = queue.Queue()

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll_queue)
        self.after(200, self._connect_async)

    def _build_ui(self) -> None:
        style = ttk.Style(self)
        for theme in ("clam", "alt", "default"):
            if theme in style.theme_names():
                style.theme_use(theme)
                break

        # Top status bar
        top = ttk.Frame(self, padding=(10, 8))
        top.pack(fill=tk.X)

        self.status_var = tk.StringVar(value="Searching for Canon imageFORMULA R10...")
        self.paper_var = tk.StringVar(value="Feeder: --")

        ttk.Label(top, textvariable=self.status_var, font=("", 10, "bold")).pack(side=tk.LEFT)
        ttk.Button(top, text="Refresh", command=self._connect_async, width=10).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Label(top, textvariable=self.paper_var).pack(side=tk.RIGHT, padx=12)

        ttk.Separator(self, orient=tk.HORIZONTAL).pack(fill=tk.X)

        # Main 3-pane layout: Controls | Page list | Live Preview
        main = ttk.Frame(self, padding=10)
        main.pack(fill=tk.BOTH, expand=True)

        # Left control panel
        ctrl = ttk.LabelFrame(main, text="Scan Settings", padding=10)
        ctrl.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10))

        self.dpi_var = tk.IntVar(value=300)
        self.mode_var = tk.StringVar(value="color")
        self.duplex_var = tk.BooleanVar(value=False)
        self.autocrop_var = tk.BooleanVar(value=True)
        self.deskew_var = tk.BooleanVar(value=False)
        self.skip_blank_var = tk.BooleanVar(value=False)
        self.brightness_var = tk.DoubleVar(value=0.0)
        self.contrast_var = tk.DoubleVar(value=0.0)

        ttk.Label(ctrl, text="Resolution (DPI):").grid(row=0, column=0, sticky=tk.W, pady=(0, 4))
        ttk.Combobox(
            ctrl,
            textvariable=self.dpi_var,
            values=list(SUPPORTED_DPIS),
            state="readonly",
            width=14,
        ).grid(row=1, column=0, sticky=tk.EW, pady=(0, 10))

        ttk.Label(ctrl, text="Color Mode:").grid(row=2, column=0, sticky=tk.W, pady=(0, 4))
        mode_frame = ttk.Frame(ctrl)
        mode_frame.grid(row=3, column=0, sticky=tk.EW, pady=(0, 10))
        for label, val in (("Color", "color"), ("Gray", "gray"), ("B&W", "bw")):
            ttk.Radiobutton(mode_frame, text=label, value=val, variable=self.mode_var).pack(
                side=tk.LEFT, padx=(0, 6)
            )

        ttk.Checkbutton(ctrl, text="Duplex (Both Sides)", variable=self.duplex_var).grid(
            row=4, column=0, sticky=tk.W, pady=2
        )
        ttk.Checkbutton(ctrl, text="Auto-Crop Margins", variable=self.autocrop_var).grid(
            row=5, column=0, sticky=tk.W, pady=2
        )
        ttk.Checkbutton(ctrl, text="Auto-Deskew", variable=self.deskew_var).grid(
            row=6, column=0, sticky=tk.W, pady=2
        )
        ttk.Checkbutton(ctrl, text="Skip Blank Pages", variable=self.skip_blank_var).grid(
            row=7, column=0, sticky=tk.W, pady=(2, 10)
        )

        ttk.Label(ctrl, text="Brightness:").grid(row=8, column=0, sticky=tk.W)
        ttk.Scale(ctrl, from_=-50, to=50, variable=self.brightness_var, orient=tk.HORIZONTAL).grid(
            row=9, column=0, sticky=tk.EW, pady=(0, 8)
        )

        ttk.Label(ctrl, text="Contrast:").grid(row=10, column=0, sticky=tk.W)
        ttk.Scale(ctrl, from_=-50, to=50, variable=self.contrast_var, orient=tk.HORIZONTAL).grid(
            row=11, column=0, sticky=tk.EW, pady=(0, 14)
        )

        self.scan_btn = ttk.Button(ctrl, text="Scan Pages", command=self._start_scan)
        self.scan_btn.grid(row=12, column=0, sticky=tk.EW, pady=4, ipady=6)

        self.cancel_btn = ttk.Button(
            ctrl, text="Stop / Cancel", command=self._cancel_scan, state=tk.DISABLED
        )
        self.cancel_btn.grid(row=13, column=0, sticky=tk.EW, pady=2)

        ttk.Separator(ctrl, orient=tk.HORIZONTAL).grid(row=14, column=0, sticky=tk.EW, pady=12)

        self.save_pdf_btn = ttk.Button(
            ctrl, text="Save as PDF...", command=lambda: self._save_dialog("pdf"), state=tk.DISABLED
        )
        self.save_pdf_btn.grid(row=15, column=0, sticky=tk.EW, pady=3, ipady=4)

        self.save_img_btn = ttk.Button(
            ctrl, text="Save Images (PNG/JPG)...", command=lambda: self._save_dialog("img"), state=tk.DISABLED
        )
        self.save_img_btn.grid(row=16, column=0, sticky=tk.EW, pady=3)

        self.progress = ttk.Progressbar(ctrl, mode="indeterminate")
        self.progress.grid(row=17, column=0, sticky=tk.EW, pady=(14, 0))

        # Middle page list
        list_frame = ttk.LabelFrame(main, text="Scanned Pages", padding=8)
        list_frame.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10))

        self.page_listbox = tk.Listbox(list_frame, width=22, activestyle="dotbox")
        self.page_listbox.pack(fill=tk.BOTH, expand=True)
        self.page_listbox.bind("<<ListboxSelect>>", self._on_page_select)

        page_btns = ttk.Frame(list_frame, padding=(0, 6, 0, 0))
        page_btns.pack(fill=tk.X)
        ttk.Button(page_btns, text="Rot L", width=5, command=lambda: self._rotate_selected(90)).pack(
            side=tk.LEFT, padx=1
        )
        ttk.Button(page_btns, text="Rot R", width=5, command=lambda: self._rotate_selected(-90)).pack(
            side=tk.LEFT, padx=1
        )
        ttk.Button(page_btns, text="Up", width=4, command=lambda: self._move_selected(-1)).pack(
            side=tk.LEFT, padx=1
        )
        ttk.Button(page_btns, text="Dn", width=4, command=lambda: self._move_selected(1)).pack(
            side=tk.LEFT, padx=1
        )

        page_btns2 = ttk.Frame(list_frame, padding=(0, 4, 0, 0))
        page_btns2.pack(fill=tk.X)
        ttk.Button(page_btns2, text="Delete", command=self._delete_selected).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 2)
        )
        ttk.Button(page_btns2, text="Clear All", command=self._clear_pages).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(2, 0)
        )

        # Right preview canvas
        preview_frame = ttk.LabelFrame(main, text="Preview", padding=8)
        preview_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.preview_canvas = tk.Canvas(preview_frame, bg="#2b2b2b", highlightthickness=0)
        self.preview_canvas.pack(fill=tk.BOTH, expand=True)
        self.preview_canvas.bind("<Configure>", lambda _e: self._render_preview())

        self.preview_info_var = tk.StringVar(value="Insert paper into the R10 and click 'Scan Pages'.")
        ttk.Label(preview_frame, textvariable=self.preview_info_var).pack(anchor=tk.W, pady=(6, 0))

    # --- Background scanner connection & polling ---

    def _connect_async(self) -> None:
        if self._scanning:
            return
        self.status_var.set("Connecting to Canon imageFORMULA R10...")
        threading.Thread(target=self._connect_worker, daemon=True).start()

    def _connect_worker(self) -> None:
        with self._scanner_lock:
            try:
                if self.scanner is not None:
                    try:
                        doc = self.scanner.status()
                        self._ui_queue.put(("connected", self.scanner.inquiry_info, self.scanner.transport.mount_path, doc))
                        return
                    except Exception:
                        try:
                            self.scanner.close()
                        except Exception:
                            pass
                        self.scanner = None

                sc = CanonR10Scanner(mount_path=self.mount_path)
                sc.open()
                doc = sc.status()
                self.scanner = sc
                self._ui_queue.put(("connected", sc.inquiry_info, sc.transport.mount_path, doc))
            except Exception as exc:
                self._ui_queue.put(("conn_error", str(exc)))

    def _start_scan(self) -> None:
        if self._scanning:
            return
        self._scanning = True
        self._cancel_requested = False
        self.scan_btn.config(state=tk.DISABLED)
        self.cancel_btn.config(state=tk.NORMAL)
        self.progress.start(12)
        self.status_var.set("Calibrating & scanning...")

        cfg = ScanConfig(
            dpi=int(self.dpi_var.get()),
            mode=self.mode_var.get(),
            duplex=bool(self.duplex_var.get()),
            auto_crop=bool(self.autocrop_var.get()),
            deskew=bool(self.deskew_var.get()),
            skip_blank=bool(self.skip_blank_var.get()),
            brightness=float(self.brightness_var.get()),
            contrast=float(self.contrast_var.get()),
        )
        threading.Thread(target=self._scan_worker, args=(cfg,), daemon=True).start()

    def _cancel_scan(self) -> None:
        self._cancel_requested = True
        self.status_var.set("Stopping after current sheet...")

    def _scan_worker(self, cfg: ScanConfig) -> None:
        with self._scanner_lock:
            try:
                if self.scanner is None:
                    sc = CanonR10Scanner(mount_path=self.mount_path)
                    sc.open()
                    self.scanner = sc

                def on_page(page: ScannedPage) -> None:
                    self._ui_queue.put(("page", page))

                self.scanner.scan_batch(
                    cfg,
                    on_page=on_page,
                    cancel_check=lambda: self._cancel_requested,
                )
                doc = self.scanner.status()
                self._ui_queue.put(("scan_done", doc))
            except NoPaperError:
                self._ui_queue.put(("scan_error", "No paper detected in the feeder. Insert a sheet and try again."))
            except CanonR10Error as exc:
                self._ui_queue.put(("scan_error", str(exc)))
            except Exception as exc:
                log.exception("Unexpected scan error")
                self._ui_queue.put(("scan_error", f"Unexpected error: {exc}"))

    def _poll_queue(self) -> None:
        try:
            while True:
                msg = self._ui_queue.get_nowait()
                kind = msg[0]
                if kind == "connected":
                    _, inq, mnt, doc = msg
                    name = f"{inq.vendor} {inq.product} (fw {inq.revision})" if inq else "Canon R10"
                    self.status_var.set(f"Connected: {name} @ {mnt}")
                    self._update_paper_label(doc)
                elif kind == "conn_error":
                    self.status_var.set(f"Disconnected: {msg[1].splitlines()[0]}")
                    self.paper_var.set("Feeder: --")
                elif kind == "page":
                    page: ScannedPage = msg[1]
                    self.pages.append(page)
                    self._refresh_page_list(select_idx=len(self.pages) - 1)
                    self.status_var.set(f"Scanned {len(self.pages)} page(s)...")
                elif kind == "scan_done":
                    doc = msg[1]
                    self._finish_scan_ui()
                    self._update_paper_label(doc)
                    self.status_var.set(f"Ready ({len(self.pages)} page(s) in document)")
                elif kind == "scan_error":
                    self._finish_scan_ui()
                    self.status_var.set("Scan stopped.")
                    messagebox.showwarning("Canon R10 Scanner", msg[1], parent=self)
        except queue.Empty:
            pass
        self.after(100, self._poll_queue)

    def _finish_scan_ui(self) -> None:
        self._scanning = False
        self.progress.stop()
        self.scan_btn.config(state=tk.NORMAL)
        self.cancel_btn.config(state=tk.DISABLED)
        state = tk.NORMAL if self.pages else tk.DISABLED
        self.save_pdf_btn.config(state=state)
        self.save_img_btn.config(state=state)

    def _update_paper_label(self, doc) -> None:
        if doc.is_card_slot:
            self.paper_var.set("Feeder: Card Ready")
        elif doc.has_paper:
            self.paper_var.set("Feeder: Paper Ready")
        else:
            self.paper_var.set("Feeder: Empty")

    # --- Page management & preview ---

    def _refresh_page_list(self, select_idx: Optional[int] = None) -> None:
        self.page_listbox.delete(0, tk.END)
        for i, p in enumerate(self.pages, start=1):
            self.page_listbox.insert(
                tk.END, f"Page {i} ({p.side}, {p.width_px}x{p.height_px})"
            )
        state = tk.NORMAL if self.pages else tk.DISABLED
        self.save_pdf_btn.config(state=state)
        self.save_img_btn.config(state=state)

        if self.pages:
            idx = select_idx if select_idx is not None else min(self.selected_index or 0, len(self.pages) - 1)
            idx = max(0, min(idx, len(self.pages) - 1))
            self.selected_index = idx
            self.page_listbox.selection_set(idx)
            self.page_listbox.see(idx)
        else:
            self.selected_index = None
        self._render_preview()

    def _on_page_select(self, _event) -> None:
        sel = self.page_listbox.curselection()
        if sel:
            self.selected_index = int(sel[0])
            self._render_preview()

    def _render_preview(self) -> None:
        self.preview_canvas.delete("all")
        if self.selected_index is None or not (0 <= self.selected_index < len(self.pages)):
            self._preview_tk = None
            self.preview_info_var.set("Insert paper into the R10 and click 'Scan Pages'.")
            return

        page = self.pages[self.selected_index]
        cw = max(100, self.preview_canvas.winfo_width() - 20)
        ch = max(100, self.preview_canvas.winfo_height() - 20)
        im = page.image
        scale = min(cw / max(1, im.width), ch / max(1, im.height))
        new_w = max(1, int(im.width * scale))
        new_h = max(1, int(im.height * scale))
        preview_im = im.resize((new_w, new_h), Image.Resampling.BILINEAR)
        self._preview_tk = ImageTk.PhotoImage(preview_im)
        self.preview_canvas.create_image(
            self.preview_canvas.winfo_width() // 2,
            self.preview_canvas.winfo_height() // 2,
            image=self._preview_tk,
            anchor=tk.CENTER,
        )
        self.preview_info_var.set(
            f"Page {self.selected_index + 1}/{len(self.pages)} — "
            f"{page.side.title()} | {im.width}x{im.height} px @ {page.dpi} DPI | Mode: {page.mode}"
        )

    def _rotate_selected(self, angle: int) -> None:
        if self.selected_index is None or not (0 <= self.selected_index < len(self.pages)):
            return
        p = self.pages[self.selected_index]
        rotated = p.image.rotate(angle, expand=True)
        self.pages[self.selected_index] = ScannedPage(
            sheet_index=p.sheet_index, side=p.side, dpi=p.dpi, mode=p.mode, image=rotated
        )
        self._refresh_page_list(select_idx=self.selected_index)

    def _move_selected(self, delta: int) -> None:
        if self.selected_index is None:
            return
        new_idx = self.selected_index + delta
        if 0 <= new_idx < len(self.pages):
            self.pages[self.selected_index], self.pages[new_idx] = (
                self.pages[new_idx],
                self.pages[self.selected_index],
            )
            self._refresh_page_list(select_idx=new_idx)

    def _delete_selected(self) -> None:
        if self.selected_index is None or not (0 <= self.selected_index < len(self.pages)):
            return
        self.pages.pop(self.selected_index)
        self._refresh_page_list(select_idx=self.selected_index)

    def _clear_pages(self) -> None:
        if self.pages and messagebox.askyesno("Clear Pages", "Remove all scanned pages?", parent=self):
            self.pages.clear()
            self._refresh_page_list()

    def _save_dialog(self, kind: str) -> None:
        if not self.pages:
            return
        if kind == "pdf":
            path = filedialog.asksaveasfilename(
                title="Save Multi-Page PDF",
                defaultextension=".pdf",
                filetypes=[("PDF Document", "*.pdf")],
            )
        else:
            path = filedialog.asksaveasfilename(
                title="Save Scanned Images",
                defaultextension=".png",
                filetypes=[
                    ("PNG Image", "*.png"),
                    ("JPEG Image", "*.jpg *.jpeg"),
                    ("TIFF Image", "*.tiff *.tif"),
                ],
            )
        if not path:
            return
        try:
            dpi = self.pages[0].dpi
            written = save_pages([p.image for p in self.pages], path, dpi=dpi)
            messagebox.showinfo(
                "Saved",
                f"Saved {len(self.pages)} page(s) to:\n" + "\n".join(str(p) for p in written[:5]),
                parent=self,
            )
        except Exception as exc:
            messagebox.showerror("Save Failed", str(exc), parent=self)

    def _on_close(self) -> None:
        if self.scanner is not None:
            try:
                self.scanner.close()
            except Exception:
                pass
        self.destroy()


def main() -> int:
    import argparse

    p = argparse.ArgumentParser(prog="r10gui", description="Native Linux GUI for Canon R10.")
    p.add_argument("--mount", default=None, help="Explicit ONTOUCHLITE mount path.")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING)

    app = CanonR10App(mount_path=args.mount)
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

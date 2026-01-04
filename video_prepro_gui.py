import os
import sys
import json
import shutil
import subprocess
import threading
import queue
import tempfile
import time
from dataclasses import dataclass, asdict
from datetime import datetime, date
from pathlib import Path
from typing import Optional, List, Dict, Tuple

import tkinter as tk
from tkinter import ttk, filedialog, messagebox


APP_TITLE = "Video Pre-Production Picker"
THUMB_SIZE = 160  # pixels (square)
SUPPORTED_EXT = {".mp4"}

EXPORT_MD_NAME = "video_list.md"
EXPORT_RAW_NAME = "video_list.txt"
EXPORT_TAGS_JSON = "video_tags.json"


def which(exe_name: str) -> Optional[str]:
    # Cross-platform "which"
    paths = os.environ.get("PATH", "").split(os.pathsep)
    exts = [""]
    if os.name == "nt":
        pathext = os.environ.get("PATHEXT", ".EXE;.BAT;.CMD").split(";")
        exts = pathext
    for p in paths:
        p = p.strip('"')
        for ext in exts:
            cand = os.path.join(p, exe_name + ext)
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
    return None


def safe_mkdir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)


def parse_ymd(s: str) -> Optional[date]:
    s = s.strip()
    if not s:
        return None
    try:
        # Expect YYYY-MM-DD
        dt = datetime.strptime(s, "%Y-%m-%d").date()
        return dt
    except ValueError:
        return None


def dt_to_local_ymd(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def seconds_to_hms(secs: float) -> str:
    if secs < 0:
        return "?"
    total = int(round(secs))
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    if h > 0:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:d}:{s:02d}"


def run_cmd(cmd: List[str]) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return proc.returncode, proc.stdout, proc.stderr
    except Exception as e:
        return 999, "", str(e)


def get_duration_seconds(ffprobe_path: str, file_path: Path) -> float:
    # Uses ffprobe to return duration in seconds.
    cmd = [
        ffprobe_path,
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(file_path),
    ]
    code, out, _ = run_cmd(cmd)
    if code != 0:
        return -1.0
    out = out.strip()
    try:
        return float(out)
    except ValueError:
        return -1.0


def get_creation_time_from_metadata(ffprobe_path: str, file_path: Path) -> Optional[date]:
    """
    Best-effort: try to read format tags creation_time (common in some MP4s).
    Returns local date if found.
    """
    cmd = [
        ffprobe_path,
        "-v", "error",
        "-show_entries", "format_tags=creation_time",
        "-of", "json",
        str(file_path),
    ]
    code, out, _ = run_cmd(cmd)
    if code != 0 or not out.strip():
        return None
    try:
        data = json.loads(out)
        tags = (data.get("format") or {}).get("tags") or {}
        ct = tags.get("creation_time")
        if not ct:
            return None
        # creation_time often like "2023-10-21T14:03:12.000000Z"
        # Parse conservatively
        ct = ct.replace("Z", "")
        # Try multiple formats
        for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
            try:
                dt = datetime.strptime(ct, fmt)
                return dt.date()
            except ValueError:
                pass
        return None
    except Exception:
        return None


def make_thumbnail(ffmpeg_path: str, src: Path, out_png: Path) -> bool:
    """
    Extract a thumbnail frame at 1s (or earliest possible) and scale to THUMB_SIZE square.
    Writes PNG that Tkinter PhotoImage can load, without Pillow.
    """
    # Use -y overwrite, -ss before input for speed, scale while preserving aspect, pad to square.
    vf = (
        f"scale='if(gt(a,1),{THUMB_SIZE},-2)':'if(gt(a,1),-2,{THUMB_SIZE})',"
        f"pad={THUMB_SIZE}:{THUMB_SIZE}:(ow-iw)/2:(oh-ih)/2"
    )
    cmd = [
        ffmpeg_path,
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-ss", "1",
        "-i", str(src),
        "-frames:v", "1",
        "-vf", vf,
        str(out_png),
    ]
    code, _, _ = run_cmd(cmd)
    return code == 0 and out_png.exists()


@dataclass
class VideoItem:
    path: str
    mtime: float
    duration_sec: float
    tag: str = ""
    thumb_png: str = ""  # cached thumbnail path


class ScrollableFrame(ttk.Frame):
    def __init__(self, parent: tk.Widget):
        super().__init__(parent)
        self.canvas = tk.Canvas(self, highlightthickness=0)
        self.vsb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.vsb.set)

        self.inner = ttk.Frame(self.canvas)
        self.inner_id = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")

        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.vsb.grid(row=0, column=1, sticky="ns")
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)

        self.inner.bind("<Configure>", self._on_inner_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)

        # Mousewheel support
        self.canvas.bind_all("<MouseWheel>", self._on_mousewheel)         # Windows
        self.canvas.bind_all("<Button-4>", self._on_mousewheel_linux)     # Linux up
        self.canvas.bind_all("<Button-5>", self._on_mousewheel_linux)     # Linux down

    def _on_inner_configure(self, _evt: tk.Event) -> None:
        bbox = self.canvas.bbox("all")
        if bbox:
            self.canvas.configure(scrollregion=bbox)

    def _on_canvas_configure(self, evt: tk.Event) -> None:
        # Make inner frame width follow canvas width
        self.canvas.itemconfigure(self.inner_id, width=evt.width)

    def _on_mousewheel(self, evt: tk.Event) -> None:
        # Windows: evt.delta is 120 increments
        if self.winfo_toplevel().focus_displayof() is None:
            return
        self.canvas.yview_scroll(int(-1 * (evt.delta / 120)), "units")

    def _on_mousewheel_linux(self, evt: tk.Event) -> None:
        if evt.num == 4:
            self.canvas.yview_scroll(-3, "units")
        elif evt.num == 5:
            self.canvas.yview_scroll(3, "units")


class App(ttk.Frame):
    def __init__(self, root: tk.Tk):
        super().__init__(root)
        self.root = root

        self.ffmpeg = which("ffmpeg") or ""
        self.ffprobe = which("ffprobe") or ""

        self.cache_dir = Path(tempfile.gettempdir()) / "video_prepro_cache"
        safe_mkdir(self.cache_dir)

        self.items: List[VideoItem] = []
        self.photo_cache: Dict[str, tk.PhotoImage] = {}
        self.widget_rows: List[ttk.Frame] = []

        self.worker_q: "queue.Queue[Tuple[str, object]]" = queue.Queue()
        self.stop_event = threading.Event()

        self.source_dir_var = tk.StringVar()
        self.dest_dir_var = tk.StringVar()

        self.start_date_var = tk.StringVar(value=(date.today().replace(day=1)).strftime("%Y-%m-%d"))
        self.end_date_var = tk.StringVar(value=date.today().strftime("%Y-%m-%d"))

        self.use_metadata_date_var = tk.BooleanVar(value=False)
        self.copy_only_tagged_var = tk.BooleanVar(value=False)

        self.status_var = tk.StringVar(value="Ready.")

        self._build_style()
        self._build_ui()

        self.after(100, self._poll_worker_queue)

        if not self.ffmpeg or not self.ffprobe:
            self._warn_ffmpeg_missing()

    def _build_style(self) -> None:
        style = ttk.Style()
        # Use a decent built-in theme
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure("Header.TLabel", font=("Segoe UI", 12, "bold"))
        style.configure("Subtle.TLabel", foreground="#6a6a6a")
        style.configure("Card.TFrame", relief="solid", borderwidth=1)
        style.configure("Tag.TEntry", padding=6)
        style.configure("Action.TButton", padding=6)
        style.configure("Danger.TButton", padding=6)

    def _build_ui(self) -> None:
        self.root.title(APP_TITLE)
        self.root.minsize(980, 680)

        self.grid(row=0, column=0, sticky="nsew")
        self.root.grid_rowconfigure(0, weight=1)
        self.root.grid_columnconfigure(0, weight=1)

        top = ttk.Frame(self)
        top.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 8))
        top.grid_columnconfigure(1, weight=1)
        top.grid_columnconfigure(4, weight=1)

        ttk.Label(top, text="Source Folder", style="Subtle.TLabel").grid(row=0, column=0, sticky="w")
        src_entry = ttk.Entry(top, textvariable=self.source_dir_var)
        src_entry.grid(row=1, column=0, columnspan=2, sticky="ew", padx=(0, 8))
        ttk.Button(top, text="Browse", style="Action.TButton", command=self._pick_source).grid(row=1, column=2, sticky="ew")

        ttk.Label(top, text="Destination Folder", style="Subtle.TLabel").grid(row=0, column=3, sticky="w", padx=(12, 0))
        dst_entry = ttk.Entry(top, textvariable=self.dest_dir_var)
        dst_entry.grid(row=1, column=3, columnspan=2, sticky="ew", padx=(12, 8))
        ttk.Button(top, text="Browse", style="Action.TButton", command=self._pick_dest).grid(row=1, column=5, sticky="ew")

        # Filters row
        filters = ttk.Frame(self)
        filters.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 10))
        filters.grid_columnconfigure(9, weight=1)

        ttk.Label(filters, text="Start (YYYY-MM-DD)", style="Subtle.TLabel").grid(row=0, column=0, sticky="w")
        start_entry = ttk.Entry(filters, textvariable=self.start_date_var, width=14)
        start_entry.grid(row=1, column=0, sticky="w", padx=(0, 10))

        ttk.Label(filters, text="End (YYYY-MM-DD)", style="Subtle.TLabel").grid(row=0, column=1, sticky="w")
        end_entry = ttk.Entry(filters, textvariable=self.end_date_var, width=14)
        end_entry.grid(row=1, column=1, sticky="w", padx=(0, 10))

        ttk.Button(filters, text="This Week", style="Action.TButton", command=self._set_this_week).grid(row=1, column=2, padx=(0, 8))
        ttk.Button(filters, text="This Month", style="Action.TButton", command=self._set_this_month).grid(row=1, column=3, padx=(0, 8))
        ttk.Button(filters, text="Today", style="Action.TButton", command=self._set_today).grid(row=1, column=4, padx=(0, 8))

        ttk.Checkbutton(filters, text="Try video metadata date (creation_time)",
                        variable=self.use_metadata_date_var).grid(row=1, column=5, padx=(16, 0), sticky="w")
        ttk.Checkbutton(filters, text="Copy only tagged videos",
                        variable=self.copy_only_tagged_var).grid(row=1, column=6, padx=(16, 0), sticky="w")

        ttk.Button(filters, text="Scan MP4s", style="Action.TButton", command=self._scan_clicked).grid(row=1, column=7, padx=(16, 8))
        ttk.Button(filters, text="Stop", style="Danger.TButton", command=self._stop_work).grid(row=1, column=8)

        # Main area
        mid = ttk.Frame(self)
        mid.grid(row=2, column=0, sticky="nsew", padx=12, pady=(0, 8))
        self.grid_rowconfigure(2, weight=1)
        self.grid_columnconfigure(0, weight=1)
        mid.grid_rowconfigure(0, weight=1)
        mid.grid_columnconfigure(0, weight=1)

        self.scroll = ScrollableFrame(mid)
        self.scroll.grid(row=0, column=0, sticky="nsew")

        # Bottom actions
        bottom = ttk.Frame(self)
        bottom.grid(row=3, column=0, sticky="ew", padx=12, pady=(0, 12))
        bottom.grid_columnconfigure(2, weight=1)

        ttk.Button(bottom, text="Copy Raw Paths", style="Action.TButton", command=self._copy_raw).grid(row=0, column=0, padx=(0, 8))
        ttk.Button(bottom, text="Copy Markdown", style="Action.TButton", command=self._copy_md).grid(row=0, column=1, padx=(0, 8))
        ttk.Button(bottom, text="Export + Copy Videos", style="Action.TButton", command=self._export_and_copy).grid(row=0, column=3, padx=(8, 0))

        ttk.Label(bottom, textvariable=self.status_var, style="Subtle.TLabel").grid(row=1, column=0, columnspan=4, sticky="w", pady=(8, 0))

    def _warn_ffmpeg_missing(self) -> None:
        msg = (
            "ffmpeg/ffprobe not found on PATH.\n\n"
            "Thumbnails and duration reading require ffmpeg + ffprobe.\n"
            "You can still scan filenames/dates, but thumbnails/durations may fail.\n\n"
            "Fix: install ffmpeg and ensure 'ffmpeg' and 'ffprobe' are available in PATH."
        )
        messagebox.showwarning("Missing ffmpeg/ffprobe", msg)

    def _pick_source(self) -> None:
        p = filedialog.askdirectory(title="Select Source Folder")
        if p:
            self.source_dir_var.set(p)

    def _pick_dest(self) -> None:
        p = filedialog.askdirectory(title="Select Destination Folder")
        if p:
            self.dest_dir_var.set(p)

    def _set_today(self) -> None:
        d = date.today().strftime("%Y-%m-%d")
        self.start_date_var.set(d)
        self.end_date_var.set(d)

    def _set_this_week(self) -> None:
        # Simple: start = Monday of this week
        today = date.today()
        start = today.fromordinal(today.toordinal() - (today.weekday()))
        self.start_date_var.set(start.strftime("%Y-%m-%d"))
        self.end_date_var.set(today.strftime("%Y-%m-%d"))

    def _set_this_month(self) -> None:
        today = date.today()
        start = today.replace(day=1)
        self.start_date_var.set(start.strftime("%Y-%m-%d"))
        self.end_date_var.set(today.strftime("%Y-%m-%d"))

    def _stop_work(self) -> None:
        self.stop_event.set()
        self.status_var.set("Stopping...")

    def _scan_clicked(self) -> None:
        src = self.source_dir_var.get().strip()
        if not src:
            messagebox.showerror("Missing Source Folder", "Pick a source folder first.")
            return
        if not os.path.isdir(src):
            messagebox.showerror("Invalid Source Folder", "Source folder does not exist.")
            return

        sd = parse_ymd(self.start_date_var.get())
        ed = parse_ymd(self.end_date_var.get())
        if sd is None or ed is None:
            messagebox.showerror("Bad Date", "Dates must be in YYYY-MM-DD format.")
            return
        if sd > ed:
            messagebox.showerror("Bad Date Range", "Start date must be <= end date.")
            return

        self.stop_event.clear()
        self._clear_results()
        self.status_var.set("Scanning...")
        t = threading.Thread(target=self._worker_scan, args=(Path(src), sd, ed, self.use_metadata_date_var.get()), daemon=True)
        t.start()

    def _clear_results(self) -> None:
        self.items = []
        self.photo_cache = {}
        for w in self.widget_rows:
            w.destroy()
        self.widget_rows = []

    def _worker_scan(self, src_dir: Path, start_d: date, end_d: date, use_meta_date: bool) -> None:
        ffmpeg_path = self.ffmpeg
        ffprobe_path = self.ffprobe

        # Load existing tags if any in source folder (optional convenience)
        tag_map = self._load_tag_map(src_dir)

        # Collect candidates
        all_files: List[Path] = []
        for root, _dirs, files in os.walk(src_dir):
            if self.stop_event.is_set():
                self.worker_q.put(("status", "Stopped."))
                return
            for fn in files:
                ext = Path(fn).suffix.lower()
                if ext in SUPPORTED_EXT:
                    all_files.append(Path(root) / fn)

        # Filter by date range
        results: List[VideoItem] = []
        total = len(all_files)
        for idx, fp in enumerate(all_files, start=1):
            if self.stop_event.is_set():
                self.worker_q.put(("status", "Stopped."))
                return

            # Determine date for filtering
            mtime = fp.stat().st_mtime
            chosen_date = datetime.fromtimestamp(mtime).date()

            if use_meta_date and ffprobe_path:
                md = get_creation_time_from_metadata(ffprobe_path, fp)
                if md is not None:
                    chosen_date = md

            if start_d <= chosen_date <= end_d:
                dur = get_duration_seconds(ffprobe_path, fp) if ffprobe_path else -1.0

                # Thumbnail caching name based on path hash-ish
                thumb_name = f"thumb_{abs(hash(str(fp))) % (10**12)}.png"
                thumb_path = self.cache_dir / thumb_name
                if ffmpeg_path:
                    if not thumb_path.exists():
                        make_thumbnail(ffmpeg_path, fp, thumb_path)

                tag = tag_map.get(str(fp), "")
                item = VideoItem(
                    path=str(fp),
                    mtime=mtime,
                    duration_sec=dur,
                    tag=tag,
                    thumb_png=str(thumb_path) if thumb_path.exists() else ""
                )
                results.append(item)

            if idx % 10 == 0 or idx == total:
                self.worker_q.put(("status", f"Scanning {idx}/{total}... matched {len(results)}"))

        # Sort by date then name
        results.sort(key=lambda x: (x.mtime, x.path.lower()))
        self.worker_q.put(("results", results))
        self.worker_q.put(("status", f"Found {len(results)} video(s)."))

    def _poll_worker_queue(self) -> None:
        try:
            while True:
                msg_type, payload = self.worker_q.get_nowait()
                if msg_type == "status":
                    self.status_var.set(str(payload))
                elif msg_type == "results":
                    self.items = list(payload)  # type: ignore
                    self._render_items()
        except queue.Empty:
            pass
        self.after(100, self._poll_worker_queue)

    def _render_items(self) -> None:
        # Header row
        header = ttk.Frame(self.scroll.inner)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        header.grid_columnconfigure(2, weight=1)
        ttk.Label(header, text="Results", style="Header.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(header, text=f"{len(self.items)} item(s)", style="Subtle.TLabel").grid(row=0, column=1, sticky="w", padx=(8, 0))

        self.widget_rows.append(header)

        # Each item row
        for i, item in enumerate(self.items, start=1):
            row = ttk.Frame(self.scroll.inner, style="Card.TFrame", padding=8)
            row.grid(row=i, column=0, sticky="ew", pady=6)
            row.grid_columnconfigure(1, weight=1)

            # Thumbnail
            thumb_lbl = ttk.Label(row)
            thumb_lbl.grid(row=0, column=0, rowspan=3, sticky="nw", padx=(0, 10))

            photo = self._load_photo(item.thumb_png)
            if photo is not None:
                thumb_lbl.configure(image=photo)
                thumb_lbl.image = photo  # keep reference
            else:
                thumb_lbl.configure(text="(no thumb)", style="Subtle.TLabel", width=18, anchor="center")

            # Path + info
            p = Path(item.path)
            ttk.Label(row, text=p.name, font=("Segoe UI", 10, "bold")).grid(row=0, column=1, sticky="w")
            ttk.Label(row, text=str(p.parent), style="Subtle.TLabel").grid(row=1, column=1, sticky="w")

            dstr = dt_to_local_ymd(item.mtime)
            dur = seconds_to_hms(item.duration_sec) if item.duration_sec >= 0 else "?"
            info = f"Date: {dstr}    Duration: {dur}"
            ttk.Label(row, text=info).grid(row=2, column=1, sticky="w")

            # Tag editor
            tag_frame = ttk.Frame(row)
            tag_frame.grid(row=0, column=2, rowspan=3, sticky="ne", padx=(10, 0))
            ttk.Label(tag_frame, text="Tag (optional)", style="Subtle.TLabel").grid(row=0, column=0, sticky="w")
            tag_var = tk.StringVar(value=item.tag)
            ent = ttk.Entry(tag_frame, textvariable=tag_var, width=26, style="Tag.TEntry")
            ent.grid(row=1, column=0, sticky="ew")

            def on_tag_change(_evt: tk.Event, idx: int = i - 1, v: tk.StringVar = tag_var) -> None:
                # Update in-memory item tag
                if 0 <= idx < len(self.items):
                    self.items[idx].tag = v.get().strip()

            ent.bind("<KeyRelease>", on_tag_change)

            # Small action buttons
            btns = ttk.Frame(tag_frame)
            btns.grid(row=2, column=0, sticky="e", pady=(8, 0))
            ttk.Button(btns, text="Copy Path", command=lambda s=item.path: self._set_clipboard(s)).grid(row=0, column=0, padx=(0, 6))
            ttk.Button(btns, text="Open Folder", command=lambda s=item.path: self._open_in_file_manager(s)).grid(row=0, column=1)

            self.widget_rows.append(row)

    def _load_photo(self, png_path: str) -> Optional[tk.PhotoImage]:
        if not png_path:
            return None
        if png_path in self.photo_cache:
            return self.photo_cache[png_path]
        try:
            img = tk.PhotoImage(file=png_path)
            self.photo_cache[png_path] = img
            return img
        except Exception:
            return None

    def _set_clipboard(self, text: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update()  # keep clipboard after close
        self.status_var.set("Copied to clipboard.")

    def _open_in_file_manager(self, file_path: str) -> None:
        p = Path(file_path)
        if not p.exists():
            return
        folder = str(p.parent)
        try:
            if sys.platform.startswith("win"):
                os.startfile(folder)  # type: ignore
            elif sys.platform == "darwin":
                subprocess.Popen(["open", folder])
            else:
                subprocess.Popen(["xdg-open", folder])
        except Exception:
            pass

    def _build_md_text(self) -> str:
        lines: List[str] = []
        lines.append(f"# Video List")
        lines.append("")
        lines.append(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        lines.append("")
        lines.append("")

        for it in self.items:
            name = Path(it.path).name
            tag = it.tag.strip()
            if tag:
                lines.append(f"- {name}  |  tag: `{tag}`")
            else:
                lines.append(f"- {name}")
        lines.append("")
        return "\n".join(lines)

    def _build_raw_text(self) -> str:
        return "\n".join([it.path for it in self.items]) + ("\n" if self.items else "")

    def _copy_md(self) -> None:
        if not self.items:
            messagebox.showinfo("Nothing to Copy", "No results yet. Scan first.")
            return
        self._set_clipboard(self._build_md_text())

    def _copy_raw(self) -> None:
        if not self.items:
            messagebox.showinfo("Nothing to Copy", "No results yet. Scan first.")
            return
        self._set_clipboard(self._build_raw_text())

    def _export_and_copy(self) -> None:
        if not self.items:
            messagebox.showinfo("Nothing to Export", "No results yet. Scan first.")
            return

        dest = self.dest_dir_var.get().strip()
        if not dest:
            messagebox.showerror("Missing Destination", "Pick a destination folder first.")
            return
        dest_dir = Path(dest)
        safe_mkdir(dest_dir)

        # Choose which to copy
        to_copy = self.items
        if self.copy_only_tagged_var.get():
            to_copy = [it for it in self.items if it.tag.strip()]

        # Export text files
        md_text = self._build_md_text()
        raw_text = self._build_raw_text()

        (dest_dir / EXPORT_MD_NAME).write_text(md_text, encoding="utf-8")
        (dest_dir / EXPORT_RAW_NAME).write_text(raw_text, encoding="utf-8")

        # Export tags json (for later reload)
        tag_map = {it.path: it.tag.strip() for it in self.items if it.tag.strip()}
        (dest_dir / EXPORT_TAGS_JSON).write_text(json.dumps(tag_map, indent=2), encoding="utf-8")

        # Also save tags next to the source folder for convenience (optional)
        src_dir = Path(self.source_dir_var.get().strip())
        if src_dir.exists():
            self._save_tag_map(src_dir, {it.path: it.tag.strip() for it in self.items})

        # Copy files
        self.status_var.set(f"Copying {len(to_copy)} video(s)...")
        self.root.update_idletasks()

        copied = 0
        for it in to_copy:
            try:
                src = Path(it.path)
                if not src.exists():
                    continue
                dst = dest_dir / src.name
                # Avoid overwriting with same name by appending a counter
                if dst.exists():
                    stem = dst.stem
                    ext = dst.suffix
                    k = 2
                    while True:
                        cand = dest_dir / f"{stem}__{k}{ext}"
                        if not cand.exists():
                            dst = cand
                            break
                        k += 1
                shutil.copy2(src, dst)
                copied += 1
            except Exception:
                continue

        self.status_var.set(
            f"Exported {EXPORT_MD_NAME}, {EXPORT_RAW_NAME}, {EXPORT_TAGS_JSON}. Copied {copied} video(s) to destination."
        )
        messagebox.showinfo("Done", f"Export complete.\n\nCopied {copied} video(s).\nWrote:\n- {EXPORT_MD_NAME}\n- {EXPORT_RAW_NAME}\n- {EXPORT_TAGS_JSON}")

    def _tag_store_path(self, src_dir: Path) -> Path:
        # Store tags in source folder, hidden-ish filename
        return src_dir / ".video_tags.json"

    def _load_tag_map(self, src_dir: Path) -> Dict[str, str]:
        p = self._tag_store_path(src_dir)
        if not p.exists():
            return {}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                # Ensure strings
                out: Dict[str, str] = {}
                for k, v in data.items():
                    if isinstance(k, str) and isinstance(v, str):
                        out[k] = v
                return out
            return {}
        except Exception:
            return {}

    def _save_tag_map(self, src_dir: Path, tag_map: Dict[str, str]) -> None:
        # Save all tags (including blank) so tags persist across scans
        p = self._tag_store_path(src_dir)
        try:
            p.write_text(json.dumps(tag_map, indent=2), encoding="utf-8")
        except Exception:
            pass


def main() -> None:
    root = tk.Tk()
    # Make ttk widgets look a bit more modern on Windows
    if os.name == "nt":
        try:
            root.tk.call("tk", "scaling", 1.2)
        except Exception:
            pass

    app = App(root)
    root.mainloop()


if __name__ == "__main__":
    main()

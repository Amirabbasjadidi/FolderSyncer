import contextlib
import json
import logging
import logging.handlers
import os
import queue
import shutil
import stat
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import schedule

APP_NAME = "FolderSyncer"
appdata_dir = os.path.join(os.getenv('APPDATA') or os.path.expanduser('~'), 'SyncApp')
os.makedirs(appdata_dir, exist_ok=True)
settings_file = os.path.join(appdata_dir, 'settings.json')
log_file = os.path.join(appdata_dir, 'sync.log')

log = logging.getLogger(APP_NAME)

# ---------------------------------------------------------------- sync engine

CHUNK = 4 * 1024 * 1024
MTIME_TOLERANCE = 2.0  # FAT/exFAT store mtimes at 2 s resolution
TMP_SUFFIX = '.fstmp'


class SyncError(Exception):
    pass


class _Cancelled(Exception):
    pass


def _scan(root):
    """Return ({relpath: (size, mtime)}, {reldirs}, [errors]) without following dir symlinks."""
    files, dirs, errors = {}, set(), []
    stack = ['']
    while stack:
        rel = stack.pop()
        try:
            with os.scandir(os.path.join(root, rel)) as it:
                for e in it:
                    r = os.path.join(rel, e.name)
                    try:
                        if e.is_dir(follow_symlinks=False):
                            dirs.add(r)
                            stack.append(r)
                        elif e.is_file():
                            st = e.stat()
                            files[r] = (st.st_size, st.st_mtime)
                    except OSError as ex:
                        errors.append(f"{r}: {ex.strerror or ex}")
        except OSError as ex:
            errors.append(f"{rel or '.'}: {ex.strerror or ex}")
    return files, dirs, errors


def _unchanged(src_meta, dst_meta):
    return (dst_meta is not None and src_meta[0] == dst_meta[0]
            and abs(src_meta[1] - dst_meta[1]) <= MTIME_TOLERANCE)


def _make_writable(path):
    with contextlib.suppress(OSError):
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)


_tls = threading.local()


def _copy_python(s, d, add, cancel):
    if getattr(_tls, 'size', 0) != CHUNK:  # one buffer per worker thread; allocating per file is slow
        _tls.buf = bytearray(CHUNK)
        _tls.size = CHUNK
    buf = _tls.buf
    view = memoryview(buf)
    with open(s, 'rb') as fi, open(d, 'wb') as fo:
        while n := fi.readinto(buf):
            if cancel.is_set():
                raise _Cancelled
            fo.write(view[:n])
            add(n)
    shutil.copystat(s, d)


if sys.platform == 'win32':
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _PROGRESS = ctypes.WINFUNCTYPE(wintypes.DWORD, ctypes.c_longlong, ctypes.c_longlong, ctypes.c_longlong,
                                   ctypes.c_longlong, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
                                   wintypes.HANDLE, wintypes.LPVOID)
    _kernel32.CopyFileExW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, _PROGRESS, wintypes.LPVOID,
                                      wintypes.LPVOID, wintypes.DWORD]
    _kernel32.CopyFileExW.restype = wintypes.BOOL
    ERROR_REQUEST_ABORTED = 1235

    def _long(p):
        if p.startswith('\\\\?\\'):
            return p
        return '\\\\?\\UNC\\' + p[2:] if p.startswith('\\\\') else '\\\\?\\' + p

    def _copy_native(s, d, add, cancel):
        """Kernel-side copy (CopyFileExW): faster than a Python loop, server-side on network shares,
        keeps timestamps/attributes, and reports progress per chunk."""
        last = 0

        def cb(total, done, *_):
            nonlocal last
            add(done - last)
            last = done
            return 1 if cancel.is_set() else 0  # PROGRESS_CANCEL / PROGRESS_CONTINUE

        if not _kernel32.CopyFileExW(_long(s), _long(d), _PROGRESS(cb), None, None, 0):
            err = ctypes.get_last_error()
            if err == ERROR_REQUEST_ABORTED or cancel.is_set():
                raise _Cancelled
            raise ctypes.WinError(err)
else:
    _copy_native = _copy_python


def _copy_file(s, d, add, cancel):
    """Overwrites go through a temp file so an interrupted copy never clobbers the old version."""
    target = d + TMP_SUFFIX if os.path.lexists(d) else d
    try:
        _copy_native(s, target, add, cancel)
        if target != d:
            try:
                os.replace(target, d)
            except PermissionError:
                _make_writable(d)  # read-only target files block replace on Windows
                os.replace(target, d)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(target)
        raise


def sync_folder(src, dst, mirror=False, on_progress=None, cancel=None, workers=8):
    """One-way sync src -> dst. Copies only new/changed files; with mirror, deletes extras in dst.

    on_progress(done_bytes, total_bytes) is called from worker threads.
    Returns a dict: copied, skipped, deleted, bytes, errors, cancelled.
    """
    src, dst = os.path.abspath(src), os.path.abspath(dst)
    if not os.path.isdir(src):
        raise SyncError(f"Source folder not found: {src}")
    s, d = os.path.normcase(src), os.path.normcase(dst)
    if s == d or d.startswith(s.rstrip(os.sep) + os.sep) or s.startswith(d.rstrip(os.sep) + os.sep):
        raise SyncError("Source and destination must be different and must not be inside each other.")
    cancel = cancel or threading.Event()
    on_progress = on_progress or (lambda done, total: None)
    res = {'copied': 0, 'skipped': 0, 'deleted': 0, 'bytes': 0, 'errors': [], 'cancelled': False}

    os.makedirs(dst, exist_ok=True)
    src_files, src_dirs, src_errors = _scan(src)
    dst_files, dst_dirs, _ = _scan(dst)
    res['errors'] += src_errors

    todo = [(r, m[0]) for r, m in src_files.items() if not _unchanged(m, dst_files.get(r))]
    res['skipped'] = len(src_files) - len(todo)
    total = sum(size for _, size in todo)
    on_progress(0, total)

    for r in sorted(src_dirs - dst_dirs):
        try:
            os.makedirs(os.path.join(dst, r), exist_ok=True)
        except OSError as ex:
            res['errors'].append(f"{r}: {ex.strerror or ex}")

    lock = threading.Lock()
    done = 0

    def add(n):
        nonlocal done
        with lock:
            done += n
            v = done
        on_progress(v, total)

    def work(item):
        rel, size = item
        written = 0

        def counted(n):
            nonlocal written
            written += n
            add(n)
        try:
            _copy_file(os.path.join(src, rel), os.path.join(dst, rel), counted, cancel)
            return None
        except _Cancelled:
            return _Cancelled
        except OSError as ex:
            add(size - written)  # keep the bar honest: a failed file still counts as handled
            return f"{rel}: {ex.strerror or ex}"

    # Many small files are latency-bound, so parallel copies help a lot; big ones go first.
    todo.sort(key=lambda t: -t[1])
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(todo)))) as ex:
        for rel_size, outcome in zip(todo, ex.map(work, todo)):
            if outcome is None:
                res['copied'] += 1
                res['bytes'] += rel_size[1]
            elif outcome is not _Cancelled:
                res['errors'].append(outcome)

    if cancel.is_set():
        res['cancelled'] = True
        return res

    # Never mirror-delete after a partial source scan: missing entries would look deleted.
    if mirror and not src_errors:
        for r in sorted(set(dst_files) - set(src_files)):
            p = os.path.join(dst, r)
            try:
                _make_writable(p)
                os.remove(p)
                res['deleted'] += 1
            except OSError as ex:
                res['errors'].append(f"{r}: {ex.strerror or ex}")
        for r in sorted(dst_dirs - src_dirs, key=len, reverse=True):
            with contextlib.suppress(OSError):
                os.rmdir(os.path.join(dst, r))
    return res


# ---------------------------------------------------------------- helpers

def fmt_size(n):
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or unit == 'TB':
            return f"{n:.0f} {unit}" if unit == 'B' else f"{n:.1f} {unit}"
        n /= 1024


def normalize_time(text):
    """'9:5' -> '09:05'; '' -> ''; raises ValueError on bad input."""
    text = text.strip()
    return time.strftime('%H:%M', time.strptime(text, '%H:%M')) if text else ''


def middle_ellipsis(text, limit=70):
    return text if len(text) <= limit else text[:limit // 2 - 1] + '…' + text[-(limit // 2 - 1):]


def load_settings():
    data = {}
    if os.path.exists(settings_file):
        try:
            with open(settings_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, ValueError):
            log.exception("Could not read settings, starting fresh")
    if isinstance(data, list):  # old format: plain list of rows
        data = {'jobs': [{'src': r.get('folder1', ''), 'dst': r.get('folder2', ''), 'time': r.get('time', ''),
                          'notify': r.get('notifications_enabled', True)} for r in data]}
    jobs = []
    for j in data.get('jobs', []):
        try:
            t = normalize_time(j.get('time', ''))
        except ValueError:
            t = ''
        jobs.append({'id': j.get('id') or uuid.uuid4().hex, 'src': j.get('src', ''), 'dst': j.get('dst', ''),
                     'time': t, 'mirror': bool(j.get('mirror', False)), 'notify': bool(j.get('notify', True)),
                     'last_run': j.get('last_run'), 'last_status': j.get('last_status', '')})
    return {'jobs': jobs, 'notifications': bool(data.get('notifications', True))}


def save_settings(settings):
    tmp = settings_file + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(settings, f, indent=2, ensure_ascii=False)
    os.replace(tmp, settings_file)


# Start-with-Windows via the per-user Run key (no admin rights needed).
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _launch_command():
    if getattr(sys, 'frozen', False):
        return f'"{sys.executable}" --minimized'
    exe = sys.executable.replace('python.exe', 'pythonw.exe')
    return f'"{exe}" "{os.path.abspath(__file__)}" --minimized'


def autostart_enabled():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP_NAME)
        return True
    except OSError:
        return False


def set_autostart(enabled):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if enabled:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, _launch_command())
        else:
            with contextlib.suppress(FileNotFoundError):
                winreg.DeleteValue(k, APP_NAME)


# ---------------------------------------------------------------- UI

# Design tokens (ui-ux-pro-max: "Dark Mode (OLED)" — slate surfaces, green run accent)
C = {
    'bg': '#0F172A', 'card': '#1B2336', 'muted': '#272F42', 'border': '#334155', 'border_hi': '#475569',
    'fg': '#F8FAFC', 'fg_muted': '#94A3B8', 'accent': '#22C55E', 'accent_hi': '#16A34A', 'on_accent': '#0F172A',
    'danger': '#EF4444', 'warn': '#F59E0B', 'info': '#38BDF8',
}
FONT = 'Segoe UI'
F_BODY = (FONT, 10)
F_SMALL = (FONT, 9)
F_TITLE = (FONT, 11, 'bold')
F_H1 = (FONT, 17, 'bold')


def setup_styles(root):
    st = ttk.Style(root)
    st.theme_use('clam')
    root.configure(bg=C['bg'])
    st.configure('.', background=C['bg'], foreground=C['fg'], font=F_BODY, bordercolor=C['border'],
                 focuscolor=C['info'], lightcolor=C['border'], darkcolor=C['border'], troughcolor=C['muted'])
    for name, bg, fg, hover in (('TButton', C['muted'], C['fg'], C['border_hi']),
                                ('Accent.TButton', C['accent'], C['on_accent'], C['accent_hi']),
                                ('Danger.TButton', C['muted'], '#F87171', C['border_hi'])):
        st.configure(name, background=bg, foreground=fg, padding=(14, 7), borderwidth=1, relief='flat', width=-6,
                     bordercolor=C['border'], lightcolor=bg, darkcolor=bg, font=(FONT, 10, 'bold' if 'Accent' in name else 'normal'))
        st.map(name, background=[('disabled', C['muted']), ('pressed', hover), ('active', hover)],
               foreground=[('disabled', C['fg_muted'])],
               lightcolor=[('active', hover)], darkcolor=[('active', hover)],
               bordercolor=[('focus', C['info'])])
    st.configure('TEntry', fieldbackground=C['muted'], foreground=C['fg'], insertcolor=C['fg'], padding=7,
                 bordercolor=C['border'], lightcolor=C['muted'], darkcolor=C['muted'])
    st.map('TEntry', bordercolor=[('focus', C['info'])], lightcolor=[('focus', C['info'])])
    for bg_name, bg in (('TCheckbutton', C['bg']), ('Card.TCheckbutton', C['card'])):
        st.configure(bg_name, background=bg, foreground=C['fg'], indicatorbackground=C['muted'],
                     indicatorforeground=C['accent'], padding=4)
        st.map(bg_name, background=[('active', bg)], indicatorbackground=[('selected', C['muted'])])
    st.configure('Sync.Horizontal.TProgressbar', troughcolor=C['muted'], background=C['accent'],
                 bordercolor=C['card'], lightcolor=C['accent'], darkcolor=C['accent'], thickness=8)
    st.configure('Vertical.TScrollbar', background=C['border'], troughcolor=C['bg'], arrowcolor=C['fg_muted'],
                 bordercolor=C['bg'], lightcolor=C['border'], darkcolor=C['border'], gripcount=0)
    st.map('Vertical.TScrollbar', background=[('active', C['border_hi'])])


def app_icon():
    from PIL import Image, ImageDraw
    img = Image.new('RGBA', (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((2, 2, 62, 62), 14, fill=C['accent'])
    d.arc((14, 14, 50, 50), 200, 340, fill=C['on_accent'], width=6)
    d.arc((14, 14, 50, 50), 20, 160, fill=C['on_accent'], width=6)
    d.polygon([(46, 14), (54, 28), (40, 28)], fill=C['on_accent'])
    d.polygon([(18, 50), (10, 36), (24, 36)], fill=C['on_accent'])
    return img


def label(parent, text='', fg='fg', font=F_BODY, bg=None, **kw):
    kw.setdefault('anchor', 'w')
    return tk.Label(parent, text=text, fg=C[fg], bg=bg or parent['bg'], font=font, justify='left', **kw)


class JobDialog(tk.Toplevel):
    """Add/edit a job. self.result is the job dict on save, else None."""

    def __init__(self, master, job=None):
        super().__init__(master, bg=C['bg'])
        self.title("Edit sync job" if job else "New sync job")
        self.resizable(False, False)
        self.transient(master)
        self.result = None
        job = job or {}
        self.src = tk.StringVar(value=job.get('src', ''))
        self.dst = tk.StringVar(value=job.get('dst', ''))
        self.time = tk.StringVar(value=job.get('time', ''))
        self.mirror = tk.BooleanVar(value=job.get('mirror', False))
        self.notify = tk.BooleanVar(value=job.get('notify', True))
        self.job = job

        body = tk.Frame(self, bg=C['bg'], padx=24, pady=20)
        body.pack(fill='both')
        body.columnconfigure(0, weight=1)
        label(body, "Edit sync job" if job else "New sync job", font=(FONT, 14, 'bold')).grid(row=0, column=0, columnspan=2, sticky='w')
        label(body, "Files are copied one way, from source to destination.", 'fg_muted', F_SMALL).grid(row=1, column=0, columnspan=2, sticky='w', pady=(0, 14))

        r = 2
        for text, var in (("Source folder", self.src), ("Destination folder", self.dst)):
            label(body, text).grid(row=r, column=0, sticky='w', pady=(6, 2))
            e = ttk.Entry(body, textvariable=var, width=56)
            e.grid(row=r + 1, column=0, sticky='ew')
            ttk.Button(body, text="Browse…", cursor='hand2', command=lambda v=var: self.browse(v)).grid(row=r + 1, column=1, padx=(8, 0))
            if r == 2:
                e.focus_set()
            r += 2

        label(body, "Daily sync time (HH:MM, 24-hour)").grid(row=r, column=0, sticky='w', pady=(10, 2))
        ttk.Entry(body, textvariable=self.time, width=10).grid(row=r + 1, column=0, sticky='w')
        label(body, "Leave empty for manual sync only.", 'fg_muted', F_SMALL).grid(row=r + 2, column=0, sticky='w')
        r += 3
        ttk.Checkbutton(body, text="Mirror — also delete files in destination that are not in source",
                        variable=self.mirror, cursor='hand2').grid(row=r, column=0, columnspan=2, sticky='w', pady=(12, 0))
        ttk.Checkbutton(body, text="Notify me when this job finishes", variable=self.notify,
                        cursor='hand2').grid(row=r + 1, column=0, columnspan=2, sticky='w')
        self.error = label(body, '', 'danger', F_SMALL)
        self.error.grid(row=r + 2, column=0, columnspan=2, sticky='w', pady=(8, 0))

        btns = tk.Frame(body, bg=C['bg'])
        btns.grid(row=r + 3, column=0, columnspan=2, sticky='e', pady=(14, 0))
        ttk.Button(btns, text="Cancel", cursor='hand2', command=self.destroy).pack(side='left', padx=(0, 8))
        ttk.Button(btns, text="Save", style='Accent.TButton', cursor='hand2', command=self.save).pack(side='left')
        self.bind('<Return>', lambda e: self.save())
        self.bind('<Escape>', lambda e: self.destroy())
        self.update_idletasks()
        x = master.winfo_rootx() + (master.winfo_width() - self.winfo_width()) // 2
        y = master.winfo_rooty() + 60
        self.geometry(f"+{max(x, 0)}+{max(y, 0)}")
        self.grab_set()

    def browse(self, var):
        folder = filedialog.askdirectory(parent=self, initialdir=var.get() or None)
        if folder:
            var.set(os.path.normpath(folder))

    def save(self):
        src, dst = self.src.get().strip(), self.dst.get().strip()
        if not src or not dst:
            return self.error.config(text="Choose both a source and a destination folder.")
        if not os.path.isdir(src):
            return self.error.config(text="Source folder does not exist.")
        a, b = os.path.normcase(os.path.abspath(src)), os.path.normcase(os.path.abspath(dst))
        if a == b or b.startswith(a.rstrip(os.sep) + os.sep) or a.startswith(b.rstrip(os.sep) + os.sep):
            return self.error.config(text="Source and destination must not be the same or inside each other.")
        try:
            t = normalize_time(self.time.get())
        except ValueError:
            return self.error.config(text="Time must look like 09:30 (24-hour).")
        if self.mirror.get() and not self.job.get('mirror') and not messagebox.askyesno(
                "Mirror mode", "Mirror mode deletes files in the destination that don't exist in the source.\n\nContinue?",
                icon='warning', parent=self):
            return
        self.result = dict(self.job, src=os.path.normpath(src), dst=os.path.normpath(dst), time=t,
                           mirror=self.mirror.get(), notify=self.notify.get())
        self.result.setdefault('id', uuid.uuid4().hex)
        self.destroy()


class SyncApp:
    def __init__(self, root, start_hidden=False, tray=True):
        self.root = root
        self.root.title(APP_NAME)
        self.root.geometry("820x600")
        self.root.minsize(680, 420)
        setup_styles(root)
        with contextlib.suppress(Exception):  # window/taskbar icon instead of the Tk feather
            from PIL import ImageTk
            self._icon = ImageTk.PhotoImage(app_icon())
            root.iconphoto(True, self._icon)

        self.settings = load_settings()
        self.jobs = self.settings['jobs']
        self.runs = {}    # job id -> {'thread', 'cancel', 'done', 'total', 'started', 'speed'}
        self.cards = {}   # job id -> widgets
        self.events = queue.Queue()  # everything from other threads goes through here
        self.tray_icon = None
        self.notify_var = tk.BooleanVar(value=self.settings['notifications'])
        self.autostart_var = tk.BooleanVar(value=autostart_enabled() if sys.platform == 'win32' else False)

        self.build_ui()
        self.render_jobs()
        self.reschedule()
        if tray:
            self.create_tray_icon()
        self.root.protocol("WM_DELETE_WINDOW", self.hide_window if tray else self.exit_app)
        if start_hidden and tray:
            self.root.withdraw()
        self.root.after(200, self.poll)
        self.root.after(1000, self.tick)

    # ---- layout
    def build_ui(self):
        header = tk.Frame(self.root, bg=C['bg'], padx=24, pady=18)
        header.pack(fill='x')
        titles = tk.Frame(header, bg=C['bg'])
        titles.pack(side='left')
        label(titles, APP_NAME, font=F_H1).pack(anchor='w')
        self.subtitle = label(titles, '', 'fg_muted', F_BODY)
        self.subtitle.pack(anchor='w')
        ttk.Button(header, text="＋  New job", style='Accent.TButton', cursor='hand2', command=self.add_job).pack(side='right')
        self.sync_all_btn = ttk.Button(header, text="Sync all", cursor='hand2', command=self.sync_all)
        self.sync_all_btn.pack(side='right', padx=(0, 8))

        footer = tk.Frame(self.root, bg=C['bg'], padx=24, pady=10)
        footer.pack(side='bottom', fill='x')
        tk.Frame(self.root, bg=C['border'], height=1).pack(side='bottom', fill='x')
        ttk.Checkbutton(footer, text="Notifications", variable=self.notify_var, cursor='hand2',
                        command=self.persist).pack(side='left')
        if sys.platform == 'win32':
            ttk.Checkbutton(footer, text="Start with Windows", variable=self.autostart_var, cursor='hand2',
                            command=self.toggle_autostart).pack(side='left', padx=(16, 0))
        ttk.Button(footer, text="Open log", cursor='hand2', command=self.open_log).pack(side='right')

        wrap = tk.Frame(self.root, bg=C['bg'])
        wrap.pack(fill='both', expand=True, padx=(24, 8))
        self.canvas = tk.Canvas(wrap, bg=C['bg'], highlightthickness=0)
        sb = ttk.Scrollbar(wrap, orient='vertical', command=self.canvas.yview)

        def set_sb(lo, hi):
            sb.set(lo, hi)
            if float(lo) <= 0 and float(hi) >= 1:
                sb.pack_forget()
            elif not sb.winfo_ismapped():
                sb.pack(side='right', fill='y', before=self.canvas)
        self.canvas.configure(yscrollcommand=set_sb)
        self.canvas.pack(side='left', fill='both', expand=True)
        self.list_frame = tk.Frame(self.canvas, bg=C['bg'])
        win = self.canvas.create_window(0, 0, window=self.list_frame, anchor='nw')
        self.list_frame.bind('<Configure>', lambda e: self.canvas.configure(scrollregion=self.canvas.bbox('all')))
        self.canvas.bind('<Configure>', lambda e: self.canvas.itemconfigure(win, width=e.width - 16))
        self.root.bind_all('<MouseWheel>', self._on_wheel)

    def _on_wheel(self, e):
        if self.canvas.winfo_exists() and self.list_frame.winfo_height() > self.canvas.winfo_height():
            self.canvas.yview_scroll(int(-e.delta / 120), 'units')

    def render_jobs(self):
        for w in self.list_frame.winfo_children():
            w.destroy()
        self.cards = {}
        if not self.jobs:
            empty = tk.Frame(self.list_frame, bg=C['card'], padx=24, pady=40, highlightthickness=1,
                             highlightbackground=C['border'])
            empty.pack(fill='x', pady=(4, 0))
            label(empty, "No sync jobs yet", font=(FONT, 13, 'bold'), anchor='center').pack(fill='x')
            label(empty, "Create a job to keep a destination folder up to date with a source folder.",
                  'fg_muted', anchor='center').pack(fill='x', pady=(4, 14))
            ttk.Button(empty, text="＋  Create your first job", style='Accent.TButton', cursor='hand2',
                       command=self.add_job).pack()
        for job in self.jobs:
            self.build_card(job)
        self.update_header()

    def build_card(self, job):
        jid = job['id']
        card = tk.Frame(self.list_frame, bg=C['card'], padx=18, pady=14, highlightthickness=1,
                        highlightbackground=C['border'])
        card.pack(fill='x', pady=(0, 12))
        card.columnconfigure(0, weight=1)

        name = f"{os.path.basename(job['src']) or job['src']}  →  {os.path.basename(job['dst']) or job['dst']}"
        label(card, name, font=F_TITLE).grid(row=0, column=0, sticky='w')
        label(card, f"{middle_ellipsis(job['src'], 60)}   →   {middle_ellipsis(job['dst'], 60)}", 'fg_muted',
              F_SMALL).grid(row=1, column=0, columnspan=2, sticky='w', pady=(6, 0))
        meta = [f"Daily at {job['time']}" if job['time'] else "Manual only"]
        if job['mirror']:
            meta.append("Mirror")
        if not job['notify']:
            meta.append("Notifications off")
        info = tk.Frame(card, bg=C['card'])
        info.grid(row=2, column=0, columnspan=2, sticky='ew', pady=(3, 0))
        label(info, '   ·   '.join(meta), 'info', F_SMALL).pack(side='left')
        status = label(info, '', 'fg_muted', F_SMALL)
        status.pack(side='left', padx=(18, 0))

        actions = tk.Frame(card, bg=C['card'])
        actions.grid(row=0, column=1, sticky='ne', padx=(12, 0))
        run_btn = ttk.Button(actions, text="Sync now", style='Accent.TButton', cursor='hand2',
                             command=lambda: self.toggle_run(jid))
        run_btn.pack(side='left')
        ttk.Button(actions, text="Edit", cursor='hand2',
                   command=lambda: self.edit_job(jid)).pack(side='left', padx=(6, 0))
        ttk.Button(actions, text="Delete", style='Danger.TButton', cursor='hand2',
                   command=lambda: self.delete_job(jid)).pack(side='left', padx=(6, 0))

        prog = tk.Frame(card, bg=C['card'])
        bar = ttk.Progressbar(prog, style='Sync.Horizontal.TProgressbar', mode='determinate', maximum=1000)
        bar.pack(fill='x', pady=(10, 4))
        detail = label(prog, '', 'fg_muted', F_SMALL)
        detail.pack(anchor='w')
        self.cards[jid] = {'status': status, 'run_btn': run_btn, 'prog': prog, 'bar': bar, 'detail': detail}
        self.refresh_card(jid)

    def refresh_card(self, jid):
        w, job, run = self.cards.get(jid), self.job(jid), self.runs.get(jid)
        if not w or not job:
            return
        if run:
            w['run_btn'].config(text="Cancel", style='TButton')
            w['prog'].grid(row=3, column=0, columnspan=2, sticky='ew')
            if run['total'] is None:
                w['bar'].config(mode='indeterminate')
                w['bar'].start(12)
                w['status'].config(text="●  Scanning…", fg=C['info'])
                w['detail'].config(text="Comparing source and destination")
            else:
                if str(w['bar']['mode']) != 'determinate':
                    w['bar'].stop()
                    w['bar'].config(mode='determinate')
                pct = run['done'] / run['total'] if run['total'] else 1
                w['bar']['value'] = min(pct, 1) * 1000
                w['status'].config(text=f"●  Syncing {pct:.0%}", fg=C['accent'])
                speed = f"  ·  {fmt_size(run['speed'])}/s" if run['speed'] else ''
                w['detail'].config(text=f"{fmt_size(run['done'])} of {fmt_size(run['total'])}{speed}")
        else:
            w['bar'].stop()
            w['prog'].grid_forget()
            w['run_btn'].config(text="Sync now", style='Accent.TButton')
            st = job.get('last_status') or ''
            color = 'danger' if st.startswith('Failed') else 'warn' if ('error' in st or 'Cancel' in st) else 'fg_muted'
            when = ''
            if job.get('last_run'):
                with contextlib.suppress(ValueError):
                    when = datetime.fromisoformat(job['last_run']).strftime('%b %d, %H:%M') + '  ·  '
            w['status'].config(text=(when + st) if st else "Never synced", fg=C[color])

    def update_header(self):
        n = len(self.jobs)
        parts = [f"{n} job{'s' * (n != 1)}"]
        active = len(self.runs)
        if active:
            parts.append(f"{active} running")
        nxt = schedule.next_run()
        if nxt:
            parts.append(f"next sync {nxt.strftime('%a %H:%M')}")
        self.subtitle.config(text='   ·   '.join(parts))
        self.sync_all_btn.state(['!disabled'] if self.jobs else ['disabled'])

    # ---- job CRUD
    def job(self, jid):
        return next((j for j in self.jobs if j['id'] == jid), None)

    def add_job(self):
        self.show_window()
        dlg = JobDialog(self.root)
        self.root.wait_window(dlg)
        if dlg.result:
            dlg.result.update(last_run=None, last_status='')
            self.jobs.append(dlg.result)
            self.jobs_changed()

    def edit_job(self, jid):
        job = self.job(jid)
        if not job:
            return
        dlg = JobDialog(self.root, job)
        self.root.wait_window(dlg)
        if dlg.result:
            job.update(dlg.result)
            self.jobs_changed()

    def delete_job(self, jid):
        if jid in self.runs:
            return messagebox.showinfo(APP_NAME, "Cancel the running sync before deleting this job.", parent=self.root)
        if messagebox.askyesno("Delete job", "Delete this sync job?\nYour files are not touched.", parent=self.root):
            self.jobs[:] = [j for j in self.jobs if j['id'] != jid]
            self.jobs_changed()

    def jobs_changed(self):
        self.persist()
        self.reschedule()
        self.render_jobs()

    def persist(self):
        self.settings['notifications'] = self.notify_var.get()
        try:
            save_settings(self.settings)
        except OSError as ex:
            log.exception("Saving settings failed")
            messagebox.showerror(APP_NAME, f"Could not save settings:\n{ex}", parent=self.root)

    # ---- scheduling (runs on the Tk thread via tick, so no cross-thread widget access)
    def reschedule(self):
        schedule.clear()
        for job in self.jobs:
            if job['time']:
                schedule.every().day.at(job['time']).do(self.start_sync, job['id'], False)

    def tick(self):
        schedule.run_pending()
        self.update_header()
        self.root.after(1000, self.tick)

    # ---- running syncs
    def toggle_run(self, jid):
        if jid in self.runs:
            self.runs[jid]['cancel'].set()
            self.cards[jid]['detail'].config(text="Cancelling…")
        else:
            self.start_sync(jid, True)

    def sync_all(self):
        for job in self.jobs:
            if job['id'] not in self.runs:
                self.start_sync(job['id'], True)

    def start_sync(self, jid, manual=False):
        job = self.job(jid)
        if not job or jid in self.runs:
            return
        run = {'cancel': threading.Event(), 'done': 0, 'total': None, 'started': time.monotonic(),
               'speed': 0, '_last': (time.monotonic(), 0), 'manual': manual}

        def progress(done, total):  # worker threads: plain assignments only
            run['done'], run['total'] = done, total

        def worker():
            try:
                res = sync_folder(job['src'], job['dst'], job['mirror'], progress, run['cancel'])
            except Exception as ex:
                log.exception("Sync failed: %s -> %s", job['src'], job['dst'])
                res = ex
            self.events.put(('finished', jid, res))

        run['thread'] = threading.Thread(target=worker, daemon=True)
        self.runs[jid] = run
        log.info("Sync started: %s -> %s", job['src'], job['dst'])
        run['thread'].start()
        self.refresh_card(jid)
        self.update_header()

    def on_finished(self, jid, res):
        run = self.runs.pop(jid, None)
        job = self.job(jid)
        if not job:
            return
        secs = time.monotonic() - run['started'] if run else 0
        if isinstance(res, Exception):
            status = f"Failed: {res}"
        elif res['cancelled']:
            status = f"Cancelled · {res['copied']} copied"
        else:
            status = f"Up to date · {res['copied']} copied ({fmt_size(res['bytes'])})"
            if res['deleted']:
                status += f", {res['deleted']} deleted"
            status += f" in {secs:.0f}s"
            if res['errors']:
                status += f" · {len(res['errors'])} error{'s' * (len(res['errors']) > 1)}"
        if not isinstance(res, Exception):
            for err in res['errors']:
                log.warning("  %s", err)
        log.info("Sync finished: %s -> %s: %s", job['src'], job['dst'], status)
        job['last_run'] = datetime.now().isoformat(timespec='seconds')
        job['last_status'] = status
        self.persist()
        self.refresh_card(jid)
        self.update_header()
        failed = isinstance(res, Exception) or bool(res['errors'])
        if self.notify_var.get() and (job['notify'] or failed):
            self.notify(f"{os.path.basename(job['dst']) or job['dst']}: {status}")

    def poll(self):
        """Drain cross-thread events and refresh progress of running jobs."""
        try:
            while True:
                ev = self.events.get_nowait()
                if ev[0] == 'finished':
                    self.on_finished(ev[1], ev[2])
                elif ev[0] == 'show':
                    self.show_window()
                elif ev[0] == 'sync_all':
                    self.sync_all()
                elif ev[0] == 'exit' and self.exit_app():
                    return
        except queue.Empty:
            pass
        now = time.monotonic()
        for jid, run in self.runs.items():
            t0, d0 = run['_last']
            if now - t0 >= 1:
                inst = (run['done'] - d0) / (now - t0)
                run['speed'] = inst if not run['speed'] else run['speed'] * 0.6 + inst * 0.4
                run['_last'] = (now, run['done'])
            self.refresh_card(jid)
        self.root.after(150, self.poll)

    # ---- tray, window, misc
    def notify(self, message):
        if self.tray_icon is not None:
            with contextlib.suppress(Exception):
                self.tray_icon.notify(message, APP_NAME)
                return
        if self.root.state() != 'withdrawn':
            messagebox.showinfo(APP_NAME, message, parent=self.root)

    def create_tray_icon(self):
        try:
            import pystray
        except ImportError:
            return
        img = app_icon()
        menu = pystray.Menu(
            pystray.MenuItem('Open', lambda: self.events.put(('show',)), default=True),
            pystray.MenuItem('Sync all now', lambda: self.events.put(('sync_all',))),
            pystray.MenuItem('Exit', lambda: self.events.put(('exit',))))
        self.tray_icon = pystray.Icon(APP_NAME, img, APP_NAME, menu)
        self.tray_icon.run_detached()

    def hide_window(self):
        self.root.withdraw()
        if not self.settings.get('tray_hint_shown'):
            self.settings['tray_hint_shown'] = True
            self.persist()
            self.notify("Still running in the system tray. Right-click the icon to exit.")

    def show_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def toggle_autostart(self):
        try:
            set_autostart(self.autostart_var.get())
        except OSError as ex:
            self.autostart_var.set(not self.autostart_var.get())
            messagebox.showerror(APP_NAME, f"Could not change startup setting:\n{ex}", parent=self.root)

    def open_log(self):
        if not os.path.exists(log_file):
            open(log_file, 'a').close()
        with contextlib.suppress(Exception):
            os.startfile(log_file)

    def exit_app(self):
        if self.runs:
            self.show_window()
            if not messagebox.askyesno(APP_NAME, "A sync is running. Cancel it and exit?", parent=self.root):
                return False
            for run in self.runs.values():
                run['cancel'].set()
            for run in list(self.runs.values()):
                run['thread'].join(timeout=10)  # let partial temp files be cleaned up
        if self.tray_icon is not None:
            self.tray_icon.stop()
        self.root.destroy()
        return True


def setup_logging():
    h = logging.handlers.RotatingFileHandler(log_file, maxBytes=1_000_000, backupCount=2, encoding='utf-8')
    h.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    log.addHandler(h)
    log.setLevel(logging.INFO)


if __name__ == "__main__":
    setup_logging()
    if sys.platform == 'win32':
        with contextlib.suppress(Exception):  # crisp text on high-DPI screens
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
    root = tk.Tk()
    app = SyncApp(root, start_hidden='--minimized' in sys.argv)
    root.mainloop()

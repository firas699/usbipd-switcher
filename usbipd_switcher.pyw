#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
USBIPD Switcher 1.1.1
=====================
Schaltet physisch verbundene USB-/COM-Geräte per Klick zwischen Windows und
Linux (WSL2) um. Die App ist ein schlanker Wrapper um ``usbipd-win``.

Start:

    usbipd_switcher.pyw                           # GUI (auch per Doppelklick, ohne Konsole)
    python usbipd_switcher.pyw --list             # Geräte anzeigen
    python usbipd_switcher.pyw --to-linux 2e8a:f00f
    python usbipd_switcher.pyw --to-windows 1-11  # BusID oder VID:PID

Voraussetzungen:
    * Windows 10/11, WSL2, usbipd-win >= 4.0  (winget install usbipd)
    * Python >= 3.9, keine Fremdpakete (nur Standardbibliothek / tkinter)

    
Das einmalige "bind" (Freigabe) braucht Administratorrechte. Die App fragt
dafür gezielt per UAC nach - sie muss NICHT dauerhaft als Admin laufen.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import traceback
from dataclasses import dataclass, replace
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Callable, Optional

__version__ = "1.1.1"
APP_NAME = "USBIPD Switcher"
CONFIG_PATH = Path.home() / ".usbipd_switcher.json"
DEFAULT_EXE = r"C:\Program Files\usbipd-win\usbipd.exe"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Zeile der Ausgabe von `usbipd list`, z. B.:
# 1-11   2e8a:f00f  USB-Seriell-Gerät (COM7), Pico        Not shared
ROW_RE = re.compile(
    r"^(?P<busid>\d+-\d+(?:\.\d+)*)\s+"
    r"(?P<vidpid>[0-9a-fA-F]{4}:[0-9a-fA-F]{4})\s+"
    r"(?P<desc>.*?)\s{2,}"
    r"(?P<state>Not shared|Shared(?: \(forced\))?|Attached.*?)\s*$"
)
COM_RE = re.compile(r"\bCOM\d+\b")
COM_IN_DESC_RE = re.compile(r"\s*\(COM\d+\)")
# USB\VID_2E8A&PID_F00F\...  bzw. FTDIBUS\VID_0403+PID_6001+...  (FTDI nutzt "+")
PNP_VIDPID_RE = re.compile(r"VID_([0-9A-Fa-f]{4})[&+]PID_([0-9A-Fa-f]{4})")
SERIAL_HINTS = ("serial", "seriell", "uart", "cdc", "ftdi", "ch340", "cp210", "prolific", "dfu")

Log = Callable[[str], None]


# --------------------------------------------------------------------------- #
# Modell
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class UsbDevice:
    busid: str
    vidpid: str
    description: str
    state: str
    com: str = ""  # echter Windows-COM-Port (leer, wenn in Linux oder kein Port)

    @property
    def attached(self) -> bool:
        return self.state.startswith("Attached")

    @property
    def shared(self) -> bool:
        return self.state.startswith(("Shared", "Attached"))

    @property
    def location(self) -> str:
        return "Linux (WSL)" if self.attached else "Windows"

    @property
    def clean_description(self) -> str:
        """Beschreibung ohne (evtl. veraltete) COM-Nummer."""
        return COM_IN_DESC_RE.sub("", self.description)

    @property
    def looks_serial(self) -> bool:
        d = self.description.lower()
        return bool(COM_RE.search(self.description)) or any(k in d for k in SERIAL_HINTS)

    @property
    def is_serial_like(self) -> bool:
        return self.looks_serial or bool(self.com) or self.attached


class UsbipdError(RuntimeError):
    """Fehler beim Aufruf von usbipd / WSL."""


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined]
    except Exception:
        return False


def _poll(fn: Callable[[], object], timeout: float = 8.0, interval: float = 1.0):
    """Ruft fn() wiederholt auf, bis ein 'truthy' Ergebnis kommt oder die Zeit abläuft."""
    end = time.monotonic() + timeout
    while True:
        value = fn()
        if value or time.monotonic() >= end:
            return value
        time.sleep(interval)


# --------------------------------------------------------------------------- #
# Backend
# --------------------------------------------------------------------------- #
class Usbipd:
    """Kapselt alle Aufrufe von usbipd-win (GUI-unabhängig, auch per CLI nutzbar)."""

    def __init__(self) -> None:
        exe = shutil.which("usbipd") or (DEFAULT_EXE if Path(DEFAULT_EXE).exists() else None)
        if not exe:
            raise UsbipdError(
                "usbipd-win wurde nicht gefunden.\nInstallation: winget install usbipd"
            )
        self.exe = exe
        self._keepalive: Optional[subprocess.Popen] = None

    # -- Low-Level ---------------------------------------------------------- #
    def _run(self, *args: str, timeout: int = 30) -> str:
        proc = subprocess.run(
            [self.exe, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=NO_WINDOW,
        )
        if proc.returncode != 0:
            msg = (proc.stderr or proc.stdout).strip()
            raise UsbipdError(msg or f"usbipd {' '.join(args)} fehlgeschlagen (Code {proc.returncode})")
        return proc.stdout

    def _run_elevated(self, *args: str) -> None:
        """Startet usbipd mit UAC-Abfrage (nur für `bind` nötig)."""
        arg_list = ",".join(f"'{a}'" for a in args)
        ps = (
            f"$p = Start-Process -FilePath '{self.exe}' -ArgumentList {arg_list} "
            "-Verb RunAs -WindowStyle Hidden -Wait -PassThru; exit $p.ExitCode"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            errors="replace",
            creationflags=NO_WINDOW,
        )
        if proc.returncode != 0:
            raise UsbipdError(
                "Admin-Aktion fehlgeschlagen oder UAC abgelehnt. "
                + (proc.stderr or proc.stdout).strip()
            )

    # -- Port-Erkennung ------------------------------------------------------ #
    @staticmethod
    def windows_com_ports() -> Optional[dict[str, list[str]]]:
        """Aktuell vorhandene COM-Ports je VID:PID, direkt von Windows (PnP).

        Gibt None zurück, wenn die Abfrage fehlschlägt (Aufrufer nutzt dann einen Fallback).
        """
        ps = (
            "Get-PnpDevice -Class Ports -PresentOnly -ErrorAction SilentlyContinue "
            "| Select-Object InstanceId,FriendlyName | ConvertTo-Json -Compress"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                creationflags=NO_WINDOW,
            )
            if proc.returncode != 0:
                return None
            out = proc.stdout.strip()
            if not out:
                return {}
            data = json.loads(out)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        if isinstance(data, dict):  # genau ein Treffer -> kein Array
            data = [data]
        result: dict[str, list[str]] = {}
        for entry in data:
            vp = PNP_VIDPID_RE.search(entry.get("InstanceId") or "")
            com = COM_RE.search(entry.get("FriendlyName") or "")
            if vp and com:
                key = f"{vp.group(1)}:{vp.group(2)}".lower()
                result.setdefault(key, []).append(com.group())
        return {k: sorted(set(v), key=lambda p: int(p[3:])) for k, v in result.items()}

    @staticmethod
    def linux_serial_ports() -> set[str]:
        """Serielle Geräteknoten in der laufenden WSL-Instanz."""
        try:
            proc = subprocess.run(
                ["wsl.exe", "--exec", "sh", "-c", "ls -1 /dev/ttyACM* /dev/ttyUSB* 2>/dev/null"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                creationflags=NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError):
            return set()
        lines = proc.stdout.replace("\x00", "").splitlines()
        return {ln.strip() for ln in lines if ln.strip().startswith("/dev/")}

    # -- Abfragen ----------------------------------------------------------- #
    def list_devices(self) -> list[UsbDevice]:
        """Nur physisch verbundene Geräte (Abschnitt 'Connected'), inkl. echtem COM-Port."""
        devices: list[UsbDevice] = []
        for line in self._run("list").splitlines():
            m = ROW_RE.match(line.strip())
            if m:
                devices.append(
                    UsbDevice(m["busid"], m["vidpid"].lower(), m["desc"].strip(), m["state"])
                )
        com_map = self.windows_com_ports()
        result: list[UsbDevice] = []
        for d in devices:
            if d.attached:
                com = ""  # in Linux existiert kein Windows-Port
            elif com_map is None:  # Fallback: Name aus usbipd (kann veraltet sein)
                com = ", ".join(COM_RE.findall(d.description))
            else:
                com = ", ".join(com_map.get(d.vidpid, []))
            result.append(replace(d, com=com))
        return result

    # -- Aktionen ----------------------------------------------------------- #
    def bind(self, busid: str) -> None:
        if is_admin():
            self._run("bind", "--busid", busid)
        else:
            self._run_elevated("bind", "--busid", busid)

    def ensure_wsl_running(self) -> None:
        """`usbipd attach --wsl` braucht eine laufende WSL-Instanz."""
        if self._keepalive and self._keepalive.poll() is None:
            return
        try:
            self._keepalive = subprocess.Popen(
                ["wsl.exe", "--exec", "sleep", "infinity"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=NO_WINDOW,
            )
        except OSError as exc:
            raise UsbipdError(f"WSL (wsl.exe) konnte nicht gestartet werden: {exc}") from exc
        # Auf eine tatsächlich startbereite Instanz warten (Kaltstart dauert oft > 1 s);
        # `wsl --exec true` blockiert, bis die Distribution läuft.
        try:
            subprocess.run(
                ["wsl.exe", "--exec", "true"],
                capture_output=True,
                timeout=30,
                creationflags=NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    def stop_keepalive(self) -> None:
        if self._keepalive and self._keepalive.poll() is None:
            self._keepalive.terminate()

    @staticmethod
    def kill_attach_clients() -> None:
        """Beendet hängende usbipd-Clients (Session != 0), die sonst re-attachen."""
        subprocess.run(
            [
                "powershell", "-NoProfile", "-Command",
                "Get-Process usbipd -ErrorAction SilentlyContinue "
                "| Where-Object SessionId -ne 0 | Stop-Process -Force",
            ],
            capture_output=True,
            creationflags=NO_WINDOW,
        )

    def to_linux(self, dev: UsbDevice, log: Log, keepalive: bool = True) -> None:
        if dev.attached:
            log(f"{dev.busid}: bereits in Linux.")
            return
        if not dev.shared:
            log(f"{dev.busid}: Freigabe (bind) - ggf. UAC-Abfrage ...")
            self.bind(dev.busid)
        if keepalive:
            self.ensure_wsl_running()
        before = self.linux_serial_ports() if dev.looks_serial else set()
        log(f"{dev.busid}: attach --wsl ...")
        self._run("attach", "--wsl", "--busid", dev.busid)
        suffix = ""
        if dev.looks_serial:
            new = _poll(lambda: self.linux_serial_ports() - before, timeout=8)
            suffix = f"  [{', '.join(sorted(new))}]" if new else "  [noch kein /dev/tty* sichtbar]"
        log(f"✔ {dev.busid} ({dev.vidpid}) -> Linux (WSL){suffix}")

    def to_windows(self, dev: UsbDevice, log: Log, kill_clients: bool = True) -> None:
        if not dev.attached:
            log(f"{dev.busid}: bereits in Windows.")
            return
        if kill_clients:
            self.kill_attach_clients()
        log(f"{dev.busid}: detach ...")
        self._run("detach", "--busid", dev.busid)
        suffix = ""
        if dev.looks_serial:
            ports = _poll(lambda: (self.windows_com_ports() or {}).get(dev.vidpid), timeout=10)
            suffix = f"  [{', '.join(ports)}]" if ports else "  [noch kein COM-Port sichtbar]"
        log(f"✔ {dev.busid} ({dev.vidpid}) -> Windows{suffix}")


# --------------------------------------------------------------------------- #
# Konfiguration
# --------------------------------------------------------------------------- #
def load_config() -> dict:
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# GUI
# --------------------------------------------------------------------------- #
class App(tk.Tk):
    COLUMNS = (
        ("loc", "Aktuell in", 100),
        ("busid", "BusID", 70),
        ("vidpid", "VID:PID", 90),
        ("com", "COM (Windows)", 110),
        ("desc", "Gerät", 430),
        ("state", "usbipd-Status", 110),
    )

    def __init__(self, backend: Usbipd) -> None:
        super().__init__()
        self.backend = backend
        self.cfg = load_config()
        self.devices: list[UsbDevice] = []
        self.events: queue.Queue = queue.Queue()
        self.busy = False
        self._refreshing = False
        self._rendered = False
        self._last_error = ""

        self.title(f"{APP_NAME} {__version__}")
        self.geometry("1020x640")
        self.minsize(820, 500)

        self.filter_var = tk.StringVar()
        self.serial_only = tk.BooleanVar(value=self.cfg.get("serial_only", True))
        self.auto_refresh = tk.BooleanVar(value=self.cfg.get("auto_refresh", True))
        self.keepalive = tk.BooleanVar(value=self.cfg.get("keepalive", True))
        self.kill_clients = tk.BooleanVar(value=self.cfg.get("kill_clients", True))
        for v in (self.filter_var, self.serial_only):
            v.trace_add("write", lambda *_: self._render())

        self._build()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._append_log("Tipp: Doppelklick auf eine Zeile kopiert den Port in die Zwischenablage.")
        self.after(100, self._pump)
        self.after(3000, self._auto_tick)
        self.refresh()

    # -- Aufbau ------------------------------------------------------------- #
    def _build(self) -> None:
        scale = self.winfo_fpixels("1i") / 96.0
        style = ttk.Style(self)
        style.configure("Treeview", rowheight=int(26 * scale))
        style.configure("Big.TButton", padding=(14, 8), font=("Segoe UI", 10, "bold"))

        root = ttk.Frame(self, padding=12)
        root.pack(fill="both", expand=True)

        head = ttk.Frame(root)
        head.pack(fill="x")
        ttk.Label(head, text="USB-Geräte: Windows ⇄ Linux (WSL)", font=("Segoe UI", 14, "bold")).pack(side="left")
        admin = "Administrator" if is_admin() else "Standardrechte (UAC nur bei Erstfreigabe)"
        ttk.Label(head, text=admin, foreground="#666").pack(side="right")

        bar = ttk.Frame(root)
        bar.pack(fill="x", pady=(10, 6))
        ttk.Button(bar, text="⟳ Aktualisieren", command=self.refresh).pack(side="left")
        ttk.Checkbutton(bar, text="Auto (3 s)", variable=self.auto_refresh).pack(side="left", padx=10)
        ttk.Checkbutton(bar, text="Nur serielle/COM-Geräte", variable=self.serial_only).pack(side="left")
        ttk.Entry(bar, textvariable=self.filter_var, width=24).pack(side="right")
        ttk.Label(bar, text="Filter:").pack(side="right", padx=(0, 6))

        frame = ttk.Frame(root)
        frame.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(
            frame, columns=[c[0] for c in self.COLUMNS], show="headings", selectmode="extended"
        )
        for key, title, width in self.COLUMNS:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor="w", stretch=(key == "desc"))
        sb = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.tag_configure("linux", background="#e3f0ff")
        self.tree.bind("<Double-1>", self._copy_port)

        act = ttk.Frame(root)
        act.pack(fill="x", pady=10)
        self.btn_linux = ttk.Button(act, text="➜  Zu Linux (WSL)", style="Big.TButton",
                                    command=lambda: self._move("linux"))
        self.btn_win = ttk.Button(act, text="➜  Zu Windows", style="Big.TButton",
                                  command=lambda: self._move("windows"))
        self.btn_linux.pack(side="left")
        self.btn_win.pack(side="left", padx=10)
        opts = ttk.Frame(act)
        opts.pack(side="right")
        ttk.Checkbutton(opts, text="WSL im Hintergrund wachhalten", variable=self.keepalive).pack(anchor="w")
        ttk.Checkbutton(opts, text="Hängende Auto-Attach-Prozesse beenden", variable=self.kill_clients).pack(anchor="w")

        self.log_box = tk.Text(root, height=8, state="disabled", font=("Consolas", 9), background="#f7f7f7")
        self.log_box.pack(fill="x")
        self.status = ttk.Label(root, text="", foreground="#666")
        self.status.pack(anchor="w", pady=(4, 0))

    # -- Hilfsfunktionen ---------------------------------------------------- #
    def log(self, msg: str) -> None:
        """Thread-sicher: darf aus Worker-Threads aufgerufen werden."""
        self.events.put(("log", msg))

    def _append_log(self, msg: str) -> None:
        self.log_box.configure(state="normal")
        self.log_box.insert("end", f"[{time.strftime('%H:%M:%S')}] {msg}\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _selected(self) -> list[UsbDevice]:
        ids = set(self.tree.selection())
        return [d for d in self.devices if d.busid in ids]

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        state = "disabled" if busy else "normal"
        self.btn_linux.configure(state=state)
        self.btn_win.configure(state=state)

    def _copy_port(self, _event=None) -> None:
        sel = self._selected()
        if not sel or not sel[0].com:
            return
        port = sel[0].com.split(",")[0].strip()
        self.clipboard_clear()
        self.clipboard_append(port)
        self._append_log(f"{port} in die Zwischenablage kopiert.")

    # -- Daten -------------------------------------------------------------- #
    def refresh(self) -> None:
        if self._refreshing:
            return
        self._refreshing = True

        def job() -> None:
            try:
                self.events.put(("devices", self.backend.list_devices()))
                self._last_error = ""
            except Exception as exc:  # noqa: BLE001
                msg = f"✖ Aktualisieren fehlgeschlagen: {exc}"
                if msg != self._last_error:  # keine Wiederholungen im Auto-Refresh
                    self._last_error = msg
                    self.events.put(("log", msg))
            finally:
                self._refreshing = False

        threading.Thread(target=job, daemon=True).start()

    def _auto_tick(self) -> None:
        if self.auto_refresh.get() and not self.busy:
            self.refresh()
        self.after(3000, self._auto_tick)

    def _render(self) -> None:
        self._rendered = True
        keep = set(self.tree.selection())
        needle = self.filter_var.get().strip().lower()
        favs = set(self.cfg.get("favorites", []))
        rows = []
        for d in self.devices:
            if self.serial_only.get() and not d.is_serial_like:
                continue
            hay = f"{d.busid} {d.vidpid} {d.description} {d.com}".lower()
            if needle and needle not in hay:
                continue
            rows.append(d)
        rows.sort(key=lambda d: (d.vidpid not in favs, d.busid))

        self.tree.delete(*self.tree.get_children())
        for d in rows:
            star = "★ " if d.vidpid in favs else ""
            self.tree.insert(
                "", "end", iid=d.busid, tags=("linux",) if d.attached else (),
                values=(d.location, d.busid, d.vidpid, d.com or "–",
                        star + d.clean_description, d.state),
            )
        for iid in keep:
            if self.tree.exists(iid):
                self.tree.selection_add(iid)
        n_lin = sum(d.attached for d in self.devices)
        self.status.configure(
            text=f"{len(self.devices)} Gerät(e) verbunden · {n_lin} in Linux · {len(self.devices) - n_lin} in Windows"
        )

    # -- Umschalten --------------------------------------------------------- #
    def _move(self, target: str) -> None:
        sel = self._selected()
        if not sel:
            messagebox.showinfo(APP_NAME, "Bitte zuerst ein oder mehrere Geräte in der Liste auswählen.")
            return
        if self.busy:
            return
        self._set_busy(True)
        keepalive, kill = self.keepalive.get(), self.kill_clients.get()

        def job() -> None:
            for dev in sel:
                try:
                    if target == "linux":
                        self.backend.to_linux(dev, self.log, keepalive)
                    else:
                        self.backend.to_windows(dev, self.log, kill)
                except Exception as exc:  # noqa: BLE001
                    self.log(f"✖ {dev.busid}: {exc}")
            self.events.put(("done", [d.vidpid for d in sel]))

        threading.Thread(target=job, daemon=True).start()

    # -- Event-Pumpe (Thread -> GUI) ---------------------------------------- #
    def _pump(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    self._append_log(payload)
                elif kind == "devices":
                    # Nur bei Änderung neu zeichnen: sonst springt die Liste alle 3 s nach oben
                    if payload != self.devices or not self._rendered:
                        self.devices = payload
                        self._render()
                elif kind == "done":
                    favs = self.cfg.setdefault("favorites", [])
                    for vp in payload:
                        if vp not in favs:
                            favs.append(vp)
                    self._set_busy(False)
                    self._render()  # Favoriten-Sortierung sofort übernehmen
                    self.refresh()
                    self.after(2500, self.refresh)  # Re-Enumeration abwarten
                    self.after(6000, self.refresh)
        except queue.Empty:
            pass
        except Exception as exc:  # noqa: BLE001 - die Schleife darf nie sterben
            self._append_log(f"✖ Interner Fehler: {exc}")
        finally:
            self.after(100, self._pump)

    def _on_close(self) -> None:
        self.cfg.update(
            serial_only=self.serial_only.get(),
            auto_refresh=self.auto_refresh.get(),
            keepalive=self.keepalive.get(),
            kill_clients=self.kill_clients.get(),
        )
        save_config(self.cfg)
        self.backend.stop_keepalive()
        self.destroy()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _resolve(devices: list[UsbDevice], key: str) -> list[UsbDevice]:
    key = key.lower()
    return [d for d in devices if key in (d.busid, d.vidpid)]


def run_cli(args: argparse.Namespace, backend: Usbipd) -> int:
    try:
        devices = backend.list_devices()
    except (UsbipdError, OSError, subprocess.SubprocessError) as exc:
        print(f"✖ Geräteliste fehlgeschlagen: {exc}", file=sys.stderr)
        return 1
    if args.list:
        for d in devices:
            print(f"{d.busid:<7} {d.vidpid}  {d.location:<12} {d.com or '-':<8} {d.clean_description}")
        return 0
    rc = 0
    jobs = [(k, True) for k in args.to_linux] + [(k, False) for k in args.to_windows]
    for key, to_linux in jobs:
        matches = _resolve(devices, key)
        if not matches:
            print(f"✖ Kein verbundenes Gerät für '{key}' gefunden.", file=sys.stderr)
            rc = 1
            continue
        for d in matches:
            try:
                (backend.to_linux if to_linux else backend.to_windows)(d, print)
            except (UsbipdError, OSError, subprocess.SubprocessError) as exc:
                print(f"✖ {d.busid}: {exc}", file=sys.stderr)
                rc = 1
    return rc


# --------------------------------------------------------------------------- #
# Fehlerprotokoll (eine .pyw hat keine Konsole - ohne Log wären Fehler unsichtbar)
# --------------------------------------------------------------------------- #
log = logging.getLogger("usbipd_switcher")


def setup_logging() -> Path:
    """Logdatei unter %LOCALAPPDATA%\\USBIPD Switcher\\usbipd_switcher.log einrichten und
    unbehandelte Fehler (Hauptprogramm, Threads, Tk-Callbacks) dorthin umleiten."""
    import tempfile

    ordner = Path(tempfile.gettempdir())
    for basis in (os.environ.get("LOCALAPPDATA"), str(Path.home())):
        if basis:
            try:
                (Path(basis) / APP_NAME).mkdir(parents=True, exist_ok=True)
                ordner = Path(basis) / APP_NAME
                break
            except OSError:
                continue
    datei = ordner / "usbipd_switcher.log"
    try:
        handler: logging.Handler = RotatingFileHandler(
            datei, maxBytes=500_000, backupCount=2, encoding="utf-8")
    except OSError:
        handler = logging.NullHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-7s  %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)

    def text(typ, wert, tb) -> str:
        return "".join(traceback.format_exception(typ, wert, tb))

    alter_hook = sys.excepthook

    def haupt(typ, wert, tb):
        log.critical("Unbehandelter Fehler:\n%s", text(typ, wert, tb))
        alter_hook(typ, wert, tb)  # im Terminal weiterhin sichtbar

    sys.excepthook = haupt
    threading.excepthook = lambda a: log.critical(
        "Unbehandelter Fehler im Thread:\n%s", text(a.exc_type, a.exc_value, a.exc_traceback))
    tk.Tk.report_callback_exception = lambda _s, t, v, tb: log.error(
        "Fehler in der Oberfläche:\n%s", text(t, v, tb))
    return datei


def main(argv: Optional[list[str]] = None) -> int:
    logdatei = setup_logging()
    log.info("Start %s %s (Python %s, %s, Datei %s)", APP_NAME, __version__,
             sys.version.split()[0], sys.executable, Path(__file__).resolve())
    parser = argparse.ArgumentParser(description=f"{APP_NAME} - USB-Geräte zwischen Windows und WSL umschalten")
    parser.add_argument("--list", action="store_true", help="verbundene Geräte auflisten")
    parser.add_argument("--to-linux", action="append", default=[], metavar="BUSID|VID:PID")
    parser.add_argument("--to-windows", action="append", default=[], metavar="BUSID|VID:PID")
    args = parser.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):  # ✔/✖ dürfen unter cp1252 (Git-Bash, Umleitung) nicht crashen
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass

    if sys.platform != "win32":
        print("Dieses Programm läuft nur unter Windows (es steuert usbipd-win).", file=sys.stderr)
        return 2
    cli = bool(args.list or args.to_linux or args.to_windows)
    try:
        backend = Usbipd()
    except UsbipdError as exc:
        log.error("usbipd nicht verfügbar: %s", exc)
        if cli:
            print(exc, file=sys.stderr)
        else:
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror(APP_NAME, f"{exc}\n\nProtokoll:\n{logdatei}")
        return 2

    if cli:
        return run_cli(args, backend)
    try:  # scharfe Darstellung auf HiDPI-Displays
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # type: ignore[attr-defined]
    except Exception:
        pass
    try:
        App(backend).mainloop()
    except Exception as exc:  # noqa: BLE001 - letzte Rettung, sonst stirbt die App stumm
        log.exception("Unerwarteter Fehler")
        try:
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror(APP_NAME, f"Unerwarteter Fehler:\n{exc}\n\nProtokoll:\n{logdatei}")
        except Exception:  # noqa: BLE001
            pass
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
#!/usr/bin/env python3
import subprocess
import threading
import logging
import argparse
from typing import Optional, TypedDict
from Xlib import display
from Xlib.ext import xfixes


class MimeSpec(TypedDict):
    label: str
    wayland: str
    x11: str


PREFERRED_MIME: list[MimeSpec] = [
    {
        "label": "image/png",
        "wayland": "image/png",
        "x11": "image/png",
    },
    {
        "label": "text/uri-list",
        "wayland": "text/uri-list",
        "x11": "text/uri-list",
    },
    {
        "label": "text/plain",
        "wayland": "text/plain;charset=utf-8",
        "x11": "UTF8_STRING",
    },
]


# Global state to avoid echoing back changes
last_clipboard_data: Optional[bytes] = None
last_mime_spec: Optional[str] = None


def format_data_by_mime(data: bytes, spec: MimeSpec) -> str:
    if spec["label"] == "image/png":
        return f"{spec['label']}, {len(data)} bytes"
    return f"{spec['label']}, {data.decode(errors='ignore')}"


logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)


# ----------------------------
# X11 Clipboard
# ----------------------------
d = display.Display()
root = d.screen().root
ver = xfixes.query_version(d)
logger.info("XFixes version: %s.%s", ver.major_version, ver.minor_version)
selection_atom = d.intern_atom("CLIPBOARD")
d.xfixes_select_selection_input(
    root, selection_atom, xfixes.XFixesSetSelectionOwnerNotifyMask
)


def read_x11_clipboard(target: str = "UTF8_STRING") -> Optional[bytes]:
    try:
        result = subprocess.run(
            ["xclip", "-selection", "clipboard", "-out", "-target", target],
            capture_output=True,
        )
        if result.returncode != 0:
            logger.error("xclip returned non-zero exit code: %d", result.returncode)
            return None
        return result.stdout
    except Exception as e:
        logger.exception("Failed to read X11 clipboard: %s", e)
        return None


def write_x11_clipboard(data: bytes, target: str = "UTF8_STRING") -> None:
    subprocess.run(
        ["xclip", "-selection", "clipboard", "-in", "-target", target], input=data
    )


def get_x11_targets() -> list[str]:
    try:
        result = subprocess.run(
            ["xclip", "-selection", "clipboard", "-out", "-target", "TARGETS"],
            capture_output=True,
        )
        if result.returncode != 0:
            logger.error("xclip returned non-zero exit code: %d", result.returncode)
            return []
        return result.stdout.decode().split()
    except Exception as e:
        logger.exception("Failed to get X11 targets: %s", e)
        return []


# ----------------------------
# Wayland Clipboard
# ----------------------------
def read_wayland_clipboard(type: Optional[str] = None) -> Optional[bytes]:
    try:
        cmd = ["wl-paste", "--no-newline"]
        if type:
            cmd += ["--type", type]
        result = subprocess.run(cmd, capture_output=True)
        if result.returncode != 0:
            logger.error("wl-paste returned non-zero exit code: %d", result.returncode)
            return None
        return result.stdout
    except Exception as e:
        logger.exception("Failed to read Wayland clipboard: %s", e)
        return None


def write_wayland_clipboard(data: bytes, type: Optional[str] = None) -> None:
    cmd = ["wl-copy"]
    if type:
        cmd += ["--type", type]
    subprocess.run(cmd, input=data)


def get_wayland_types() -> list[str]:
    try:
        result = subprocess.run(["wl-paste", "--list-types"], capture_output=True)
        if result.returncode != 0:
            logger.error("wl-paste returned non-zero exit code: %d", result.returncode)
            return []
        return result.stdout.decode().split()
    except Exception as e:
        logger.exception("Failed to get Wayland types: %s", e)
        return []


def pick_wayland_payload() -> tuple[Optional[bytes], Optional[MimeSpec]]:
    types = get_wayland_types()
    logger.debug("[Wayland] Available types: %s", types)
    for spec in PREFERRED_MIME:
        if spec["wayland"] in types:
            data = read_wayland_clipboard(spec["wayland"])
            return data, spec
    logger.warning("[Wayland] Unsupported types: %s", types)
    return None, None


def pick_x11_payload() -> tuple[Optional[bytes], Optional[MimeSpec]]:
    targets = get_x11_targets()
    logger.debug("[X11] Available targets: %s", targets)
    for spec in PREFERRED_MIME:
        if spec["x11"] in targets:
            data = read_x11_clipboard(spec["x11"])
            return data, spec
    logger.warning("[X11] Unsupported targets: %s", targets)
    return None, None


# ----------------------------
# Event Loop
# ----------------------------
def wayland_event_loop() -> None:
    global last_clipboard_data, last_mime_spec
    proc = subprocess.Popen(
        [
            "wl-paste",
            "--no-newline",
            "--watch",
            "echo",
            "Wayland Clipboard changed",
        ],
        stdout=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    for line in iter(proc.stdout.readline, ""):
        logger.debug("[Wayland] Detected paste event")
        data, spec = pick_wayland_payload()
        if not data:
            continue
        if data == last_clipboard_data and spec == last_mime_spec:
            continue
        logger.debug("[Wayland] New data: %s", format_data_by_mime(data, spec))
        logger.info("[Wayland -> X11] Syncing clipboard")
        write_x11_clipboard(data, target=spec["x11"])
        last_clipboard_data = data
        last_mime_spec = spec
    # Check if error occurred
    proc.wait()
    if proc.returncode != 0:
        logger.error("wl-paste watch process exited with code: %d", proc.returncode)


def x11_event_loop() -> None:
    global last_clipboard_data, last_mime_spec
    while True:
        e = d.next_event()
        # logger.debug("X11 Event: %s", e)
        if e.__class__.__name__ == "SetSelectionOwnerNotify":
            logger.debug("[X11] SetSelectionOwnerNotify event detected")
            new_data, spec = pick_x11_payload()
            if not new_data:
                continue
            if new_data == last_clipboard_data and spec == last_mime_spec:
                continue
            logger.debug("[X11] New data: %s", format_data_by_mime(new_data, spec))
            logger.info("[X11 -> Wayland] Syncing clipboard")
            write_wayland_clipboard(new_data, type=spec["wayland"])
            last_clipboard_data = new_data
            last_mime_spec = spec


def main() -> None:
    parser = argparse.ArgumentParser(description="XWayClipSync clipboard synchronizer")
    parser.add_argument(
        "-l",
        "--log-level",
        help="Logging level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
    )
    args = parser.parse_args()

    level = logging.getLevelNamesMapping()[args.log_level]
    logger.setLevel(level)
    logger.info("Log level: %s", args.log_level.upper())

    t = threading.Thread(target=wayland_event_loop, daemon=True)
    t.start()

    x11_event_loop()


if __name__ == "__main__":
    main()

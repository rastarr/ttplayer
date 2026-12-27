#!/usr/bin/env python3
"""TT Player: listen to a TikTok channel's videos, oldest to newest, audio only.

yt-dlp lists the channel and downloads the next few videos; one mpv process
(controlled over its JSON IPC socket) plays their sound.
"""

import ctypes
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from PySide6.QtCore import QLockFile, QPointF, QProcess, Qt, QTimer, QUrl
from PySide6.QtGui import (
    QColor, QIcon, QKeySequence, QPainter, QPalette, QPixmap, QPolygonF, QShortcut,
)
from PySide6.QtNetwork import QLocalSocket, QNetworkAccessManager, QNetworkRequest
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QHBoxLayout, QLabel, QListWidget, QMessageBox,
    QMenu, QPushButton, QSlider, QStyle, QSystemTrayIcon, QVBoxLayout, QWidget,
)


def xdg(var, default):
    return Path(os.environ.get(var) or Path.home() / default) / "ttplayer"


CONFIG = xdg("XDG_CONFIG_HOME", ".config")
DATA = xdg("XDG_DATA_HOME", ".local/share")
CACHE = xdg("XDG_CACHE_HOME", ".cache")
RUNTIME = Path(os.environ.get("XDG_RUNTIME_DIR") or CACHE)

PREFETCH = 2        # tracks downloaded ahead of the current one
MAX_FAILURES = 5    # consecutive failures before playback stops
LIST_PASSES = 3     # attempts at a channel list that comes back short
COMPLETE = 0.95     # some posts in TikTok's own count are never listed
# TikTok's files vary widely in level and many are very quiet.
LOUDNESS = "lavfi=[loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000]"
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
# TikTok's "audio" format is often only the background music, so take the sound
# from the video file. "ba" covers posts that only offer audio.
FORMAT = ("b[format_id!=audio][format_id!=download][acodec!=none]"
          "/b[format_id!=audio][acodec!=none]/ba/b")


def read_json(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value))
    tmp.replace(path)


def parse_channel(text):
    """Accept name, @name or a profile/video URL. Return the name or None."""
    text = text.strip()
    match = re.search(r"tiktok\.com/@([\w.]+)", text)
    name = match.group(1) if match else text.lstrip("@")
    return name.lower() if re.fullmatch(r"[\w.]+", name) else None


def sort_key(video):
    # TikTok ids carry the creation time in their upper 32 bits.
    number = int(video["id"])
    return (video.get("timestamp") or number >> 32, number)


def clock(seconds):
    seconds = int(seconds or 0)
    return f"{seconds // 60}:{seconds % 60:02d}"


def die_with_parent():
    ctypes.CDLL(None).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG


def app_icon():
    """A play triangle, drawn here so it does not depend on an icon theme."""
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor("#3b6ea8"))
    painter.drawEllipse(2, 2, 60, 60)
    painter.setBrush(QColor("#ffffff"))
    painter.drawPolygon(QPolygonF([QPointF(24, 17), QPointF(24, 47), QPointF(49, 32)]))
    painter.end()
    return QIcon(pixmap)


class SeekSlider(QSlider):
    """A click anywhere jumps there, instead of Qt's small page step."""

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.setValue(QStyle.sliderValueFromPosition(
                self.minimum(), self.maximum(),
                int(event.position().x()), self.width()))
        super().mousePressEvent(event)


class Player(QWidget):
    def __init__(self):
        super().__init__()
        self.state = read_json(CONFIG / "state.json", {})
        self.state.setdefault("positions", {})

        self.channel = None
        self.videos = []          # oldest first
        self.current = None       # video id
        self.resume_at = 0
        self.loaded = None        # video id mpv is playing
        self.entry_id = None      # mpv playlist entry of that video
        self.paused = False
        self.stopped = True       # not trying to play anything
        self.failures = 0
        self.played_any = False   # something finished since the last restart
        self.streak_start = None  # first video of the current run of failures
        self.failed = {}          # video id -> error text
        self.listing = None       # QProcess
        self.listed = {}
        self.list_buffer = b""
        self.download = None      # (video id, QProcess)
        self.devices = []
        self.expected = None      # TikTok's own video count for the channel
        self.passes = 0
        self.known_at_load = set()
        self.network = QNetworkAccessManager(self)

        self.tray = None
        self.build_ui()
        self.apply_theme()
        QApplication.styleHints().colorSchemeChanged.connect(
            lambda _: self.apply_theme())
        self.build_tray()
        self.start_mpv()

        self.saver = QTimer(self, interval=5000, timeout=self.save_state)
        self.saver.start()
        if self.state.get("channel"):
            self.channel_box.setCurrentText("@" + self.state["channel"])
            QTimer.singleShot(0, self.load_channel)

    # ---- UI ------------------------------------------------------------

    def build_ui(self):
        self.setWindowTitle("TT Player")
        self.resize(560, 620)

        self.channel_box = QComboBox(editable=True)
        self.channel_box.addItems(["@" + c for c in self.state.get("history", [])])
        self.channel_box.setCurrentText("")
        self.channel_box.lineEdit().setPlaceholderText("Channel: @name or profile URL")
        self.channel_box.lineEdit().returnPressed.connect(self.load_channel)
        self.channel_box.textActivated.connect(lambda _: self.load_channel())
        load = QPushButton("Load", clicked=self.load_channel)

        self.status = QLabel("Enter a channel to begin.", wordWrap=True)
        self.list = QListWidget(uniformItemSizes=True)
        self.list.itemDoubleClicked.connect(self.pick)

        self.title = QLabel(" ", wordWrap=True)
        self.title.setTextFormat(Qt.PlainText)
        # A font, not a style sheet: style sheets keep the old theme's colours.
        font = self.title.font()
        font.setBold(True)
        self.title.setFont(font)
        self.title.setMinimumHeight(40)

        self.seek = SeekSlider(Qt.Horizontal)
        self.seek.sliderReleased.connect(
            lambda: self.mpv("seek", self.seek.value(), "absolute"))
        self.time = QLabel("0:00 / 0:00")

        oldest = QPushButton("Start from oldest", clicked=self.start_oldest)
        previous = QPushButton("Previous", clicked=lambda: self.step(-1))
        self.play_button = QPushButton("Play", clicked=self.toggle)
        following = QPushButton("Next", clicked=lambda: self.step(1))

        self.device_box = QComboBox()
        self.device_box.activated.connect(self.choose_device)
        self.volume = QSlider(Qt.Horizontal, maximum=100)
        self.volume.setValue(self.state.get("volume", 80))
        self.volume.valueChanged.connect(self.set_volume)

        def row(*widgets, stretch=None):
            box = QHBoxLayout()
            for widget in widgets:
                box.addWidget(widget, 1 if widget is stretch else 0)
            return box

        self.loudness = QCheckBox("Boost quiet videos")
        self.loudness.setChecked(self.state.get("loudness", True))
        self.loudness.toggled.connect(self.set_loudness)

        self.repeat = QCheckBox("Repeat when finished")
        self.repeat.setChecked(self.state.get("repeat", True))
        self.repeat.toggled.connect(self.set_repeat)

        self.theme_box = QComboBox()
        for label, value in (("System", "system"), ("Dark", "dark"), ("Light", "light")):
            self.theme_box.addItem(label, value)
        self.theme_box.setCurrentIndex(
            max(self.theme_box.findData(self.state.get("theme", "dark")), 0))
        self.theme_box.activated.connect(self.choose_theme)

        layout = QVBoxLayout(self)
        layout.addLayout(row(self.channel_box, load, stretch=self.channel_box))
        layout.addWidget(self.status)
        layout.addWidget(self.list, 1)
        layout.addWidget(self.title)
        layout.addLayout(row(self.seek, self.time, stretch=self.seek))
        layout.addLayout(row(oldest, previous, self.play_button, following))
        self.hide_button = QPushButton("Hide to tray", clicked=self.hide_to_tray)
        layout.addLayout(row(self.repeat, QLabel("Theme"), self.theme_box,
                             self.hide_button, stretch=self.repeat))
        layout.addLayout(row(QLabel("Output"), self.device_box, stretch=self.device_box))
        layout.addLayout(row(QLabel("Volume"), self.volume, self.loudness,
                             stretch=self.volume))

        QShortcut(QKeySequence(Qt.Key_Space), self, activated=self.toggle)
        QShortcut(QKeySequence("Ctrl+H"), self, activated=self.hide_to_tray)
        QShortcut(QKeySequence("Ctrl+Right"), self, activated=lambda: self.step(1))
        QShortcut(QKeySequence("Ctrl+Left"), self, activated=lambda: self.step(-1))

    def build_tray(self):
        self.setWindowIcon(app_icon())
        # Without a tray a hidden window could not be brought back.
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.hide_button.hide()
            return
        self.tray = QSystemTrayIcon(app_icon(), self)
        menu = QMenu(self)
        menu.addAction("Show or hide", self.toggle_window)
        menu.addAction("Play or pause", self.toggle)
        menu.addAction("Next", lambda: self.step(1))
        menu.addAction("Previous", lambda: self.step(-1))
        menu.addSeparator()
        menu.addAction("Quit", self.close)
        self.tray.setContextMenu(menu)
        self.tray.setToolTip("TT Player")
        self.tray.activated.connect(self.tray_clicked)
        self.tray.show()

    def tray_clicked(self, reason):
        if reason == QSystemTrayIcon.Trigger:
            self.toggle_window()
        elif reason == QSystemTrayIcon.MiddleClick:
            self.toggle()

    def hide_to_tray(self):
        if self.tray:
            self.hide()

    def toggle_window(self):
        if self.isVisible() and self.isActiveWindow():
            self.hide()
            return
        # Mapping it afresh puts it on the workspace you are looking at.
        self.hide()
        self.show()
        self.activateWindow()

    def apply_theme(self):
        theme = self.theme_box.currentData()
        dark = system_prefers_dark() if theme == "system" else theme == "dark"
        QApplication.setPalette(dark_palette() if dark else light_palette())

    def choose_theme(self):
        self.state["theme"] = self.theme_box.currentData()
        self.apply_theme()
        self.save_state()

    def refill_list(self):
        self.list.clear()
        for number, video in enumerate(self.videos, 1):
            date = time.strftime("%Y-%m-%d", time.localtime(sort_key(video)[0]))
            title = " ".join((video.get("title") or "(no title)").split())
            self.list.addItem(f"{number}.  {date}  {title}")
        self.show_current()

    def show_current(self):
        index = self.index()
        if index is None:
            self.title.setText(" ")
            return
        self.list.setCurrentRow(index)
        self.list.scrollToItem(self.list.item(index), QListWidget.PositionAtCenter)
        video = self.videos[index]
        title = " ".join((video.get("title") or "(no title)").split())
        self.title.setText(f"{index + 1} of {len(self.videos)}: {title}")
        if self.tray:
            self.tray.setToolTip(f"TT Player: {title[:100]}")

    # ---- channel listing -------------------------------------------------

    def load_channel(self):
        name = parse_channel(self.channel_box.currentText())
        if not name:
            self.status.setText("That does not look like a TikTok channel name.")
            return
        if name == self.channel and self.listing:
            return

        self.save_state()
        self.stop_listing()
        self.stop_download()
        self.halt()
        self.channel, self.failed, self.failures = name, {}, 0
        self.played_any = False

        cached = read_json(DATA / f"{name}.json", [])
        self.videos = sorted(cached, key=sort_key)
        saved = self.state["positions"].get(name, {})
        self.current, self.resume_at = saved.get("id"), saved.get("time", 0)
        self.refill_list()
        if self.videos:
            self.resume()

        self.refresh()

    def refresh(self):
        """Fetch the channel's list again without interrupting playback."""
        self.expected, self.passes = None, 0
        self.known_at_load = {v["id"] for v in self.videos}
        self.listed = {}
        self.status.setText(f"@{self.channel}: checking for videos...")
        self.fetch_count(self.channel)
        self.start_listing()

    def fetch_count(self, name):
        """Ask the profile page how many videos there are, if it will say."""
        request = QNetworkRequest(QUrl(f"https://www.tiktok.com/@{name}"))
        request.setHeader(QNetworkRequest.UserAgentHeader, USER_AGENT)
        request.setTransferTimeout(20_000)
        reply = self.network.get(request)

        def done():
            match = re.search(rb'"videoCount":"?(\d+)', bytes(reply.readAll()))
            if match and name == self.channel:
                self.expected = int(match.group(1))
            reply.deleteLater()

        reply.finished.connect(done)

    def start_listing(self):
        self.passes += 1
        self.list_buffer = b""
        proc = self.listing = QProcess(self)
        proc.readyReadStandardOutput.connect(self.read_listing)
        proc.finished.connect(lambda code, _: self.listing_done(proc, code))
        proc.errorOccurred.connect(lambda error: self.process_error(proc, error))
        proc.start("yt-dlp", ["--flat-playlist", "--lazy-playlist", "-j",
                              f"https://www.tiktok.com/@{self.channel}"])

    def read_listing(self):
        if not self.listing:
            return
        self.list_buffer += bytes(self.listing.readAllStandardOutput())
        *lines, self.list_buffer = self.list_buffer.split(b"\n")
        for line in lines:
            try:
                entry = json.loads(line)
                video = {k: entry.get(k) for k in ("id", "url", "title", "timestamp", "duration")}
                int(video["id"])
            except (ValueError, TypeError, KeyError):
                continue
            self.listed[video["id"]] = video
        if self.listed:
            wait = "" if self.videos else " Playback starts when the oldest is found."
            self.status.setText(
                f"@{self.channel}: {len(self.listed)} videos found so far.{wait}")

    def listing_done(self, proc, code):
        if proc is not self.listing:
            return
        self.read_listing()
        error = bytes(proc.readAllStandardError()).decode(errors="replace")
        self.listing = None
        if not self.listed:
            lines = [l for l in error.splitlines() if l.startswith("ERROR")]
            reason = lines[-1] if lines else "no videos were returned."
            if "secondary user ID" in reason:
                reason = ("TikTok will not list this channel without a login. It may "
                          "be private, age or audience restricted, or misspelled.")
            prefix = "Using the saved list. " if self.videos else ""
            self.status.setText(f"{prefix}@{self.channel}: {reason}")
            return

        # Merge, so a cut-off listing never drops videos we already know.
        merged = {v["id"]: v for v in self.videos}
        merged.update(self.listed)
        # TikTok sometimes ends a list early without reporting any error.
        short = bool(self.expected) and len(merged) < self.expected * COMPLETE
        if (short or code != 0) and self.passes < LIST_PASSES:
            of = f" of {self.expected}" if self.expected else ""
            self.status.setText(
                f"@{self.channel}: only {len(merged)}{of} videos so far, trying again...")
            self.start_listing()
            return
        had_videos = bool(self.videos)
        self.videos = sorted(merged.values(), key=sort_key)
        write_json(DATA / f"{self.channel}.json", self.videos)

        history = [c for c in self.state.get("history", []) if c != self.channel]
        self.state["history"] = [self.channel] + history[:19]
        self.channel_box.clear()
        self.channel_box.addItems(["@" + c for c in self.state["history"]])
        self.refill_list()

        note = ""
        if short or code != 0:
            of = f" of {self.expected}" if self.expected else ""
            note = f"{of} (the list is incomplete, press Load to retry)"
        oldest_known = min((sort_key(v) for v in self.videos
                            if v["id"] in self.known_at_load), default=None)
        older = sum(1 for v in self.videos if oldest_known and sort_key(v) < oldest_known)
        found = f" Found {older} older ones: press Start from oldest." if older else ""
        self.status.setText(
            f"@{self.channel}: {len(self.videos)} videos{note}.{found}")
        if not had_videos:
            self.resume()
        else:
            self.pump()

    def stop_listing(self):
        proc, self.listing = self.listing, None
        if proc:
            proc.kill()
            proc.waitForFinished(2000)

    def process_error(self, proc, error):
        if error == QProcess.FailedToStart:
            self.status.setText("Could not start yt-dlp. Is it installed?")

    # ---- playback --------------------------------------------------------

    def index(self):
        return next((i for i, v in enumerate(self.videos)
                     if v["id"] == self.current), None)

    def resume(self):
        index = self.index()
        if index is None:
            self.play(0)
        else:
            self.play(index, self.resume_at)

    def play(self, index, start=0):
        if not 0 <= index < len(self.videos):
            return
        self.halt()
        self.current = self.videos[index]["id"]
        self.resume_at = start
        self.stopped = False
        self.failed.pop(self.current, None)  # give it another try
        self.mpv("set_property", "pause", False)
        self.show_current()
        self.update_play_button()
        self.pump()

    def update_play_button(self):
        playing = not (self.paused or self.stopped)
        self.play_button.setText("Pause" if playing else "Play")

    def halt(self):
        """Stop sound without moving to another track."""
        self.loaded = self.entry_id = None
        self.stopped = True
        self.mpv("stop")
        self.seek.setValue(0)
        self.time.setText("0:00 / 0:00")
        self.update_play_button()

    def pick(self, item):
        self.failures = 0
        self.play(self.list.row(item))

    def step(self, delta):
        index = self.index()
        if index is not None:
            self.failures = 0
            self.play(index + delta)

    def start_oldest(self):
        self.failures = 0
        self.play(0)

    def toggle(self):
        if self.stopped:
            if self.videos:
                self.failures = 0
                self.resume()
        else:
            self.mpv("cycle", "pause")

    def advance(self):
        index = self.index()
        if index is None:
            return
        if index + 1 < len(self.videos):
            self.play(index + 1)
        elif self.repeat.isChecked() and self.played_any:
            # Requiring that something played stops an endless loop of skips.
            self.played_any = False
            if not self.listing:
                self.refresh()  # pick up new uploads for this round
            self.play(0)
        else:
            self.halt()
            self.resume_at = 0
            self.status.setText(
                f"@{self.channel}: you are caught up. Press Load to check for new videos.")

    def track_failed(self, reason):
        index = self.index()
        # Posts listed without a duration (photo posts and the like) have
        # nothing to play. Skipping them says nothing about TikTok being broken.
        if index is not None and not self.videos[index].get("duration"):
            self.status.setText("Skipped a post that has no playable sound.")
            self.advance()
            return
        if not self.failures:
            self.streak_start = self.current
        self.failures += 1
        if self.failures >= MAX_FAILURES:
            self.halt()
            # Go back, so that nothing is lost to an outage.
            self.current, self.resume_at = self.streak_start, 0
            self.show_current()
            self.save_state()
            self.status.setText(
                f"Stopped after {MAX_FAILURES} failures in a row. {reason} "
                "Press Play to retry. If it keeps happening, update yt-dlp.")
            return
        self.status.setText(f"Skipped a video that would not play. {reason}")
        self.advance()

    # ---- downloading -----------------------------------------------------

    def file_for(self, video_id):
        for path in CACHE.glob(f"{video_id}.*"):
            if path.suffix not in (".part", ".ytdl"):
                return path
        return None

    def pump(self):
        """Play the current track once it is on disk and fetch the next ones."""
        index = self.index()
        if index is None or self.stopped:
            return
        if self.current in self.failed:
            self.track_failed(self.failed[self.current])
            return

        window = [v["id"] for v in self.videos[index:index + 1 + PREFETCH]]
        previous = [v["id"] for v in self.videos[max(0, index - 1):index]]
        keep = set(window + previous)
        if self.download and self.download[0] not in window:
            self.stop_download()
        busy = self.download[0] if self.download else None
        for path in CACHE.glob("*"):
            video_id = path.name.split(".")[0]
            if video_id.isdigit() and video_id not in keep and video_id != busy:
                path.unlink(missing_ok=True)

        path = self.file_for(self.current)
        if path and self.loaded != self.current and self.download_free(self.current):
            self.load_file(path)
        elif not path:
            self.title.setToolTip("Downloading...")

        if self.download:
            # Never let a prefetch hold up the track the listener is waiting for.
            if self.file_for(self.current) or self.download[0] == self.current:
                return
            self.stop_download()
        for video_id in window:
            if video_id not in self.failed and not self.file_for(video_id):
                self.start_download(video_id)
                break

    def download_free(self, video_id):
        return not self.download or self.download[0] != video_id

    def start_download(self, video_id):
        video = next(v for v in self.videos if v["id"] == video_id)
        url = video.get("url") or f"https://www.tiktok.com/@{self.channel}/video/{video_id}"
        CACHE.mkdir(parents=True, exist_ok=True)
        proc = QProcess(self)
        self.download = (video_id, proc)
        proc.finished.connect(lambda code, _: self.download_done(proc, video_id, code))
        proc.errorOccurred.connect(lambda error: self.process_error(proc, error))
        proc.start("yt-dlp", [
            "--no-playlist", "-q", "--no-warnings", "--socket-timeout", "20",
            "-f", FORMAT, "-S", "+size,+br",
            "-o", str(CACHE / "%(id)s.%(ext)s"), url])
        QTimer.singleShot(180_000, proc, proc.kill)

    def download_done(self, proc, video_id, code):
        if not self.download or self.download[1] is not proc:
            return
        self.download = None
        if code != 0 or not self.file_for(video_id):
            text = bytes(proc.readAllStandardError()).decode(errors="replace")
            errors = [l for l in text.splitlines() if l.startswith("ERROR")]
            self.failed[video_id] = errors[-1][:200] if errors else "Download failed."
        self.pump()

    def stop_download(self):
        download, self.download = self.download, None
        if download:
            download[1].kill()
            download[1].waitForFinished(2000)

    # ---- mpv -------------------------------------------------------------

    def start_mpv(self):
        RUNTIME.mkdir(parents=True, exist_ok=True)
        path = RUNTIME / f"ttplayer-mpv-{os.getpid()}.sock"
        path.unlink(missing_ok=True)
        self.socket_path = path
        self.process = subprocess.Popen(
            ["mpv", "--no-config", "--idle=yes", "--no-video", "--no-terminal",
             "--audio-display=no", "--audio-client-name=TT Player",
             f"--volume={self.volume.value()}", f"--input-ipc-server={path}",
             f"--af={LOUDNESS if self.loudness.isChecked() else ''}"],
            preexec_fn=die_with_parent)

        self.buffer = b""
        self.socket = QLocalSocket(self)
        self.socket.readyRead.connect(self.read_mpv)
        for _ in range(100):
            self.socket.connectToServer(str(path))
            if self.socket.waitForConnected(100):
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("could not connect to mpv")
        for number, name in enumerate(
                ["audio-device-list", "pause", "time-pos", "duration"], 1):
            self.mpv("observe_property", number, name)

    def mpv(self, *command, request_id=0):
        if self.socket.state() == QLocalSocket.ConnectedState:
            message = {"command": list(command), "request_id": request_id}
            self.socket.write(json.dumps(message).encode() + b"\n")
            self.socket.flush()

    def load_file(self, path):
        self.loaded = self.current
        self.entry_id = None
        self.load_request = getattr(self, "load_request", 0) + 1
        self.mpv("loadfile", str(path), "replace", -1,
                 {"start": str(int(self.resume_at))}, request_id=self.load_request)
        self.title.setToolTip("")

    def read_mpv(self):
        self.buffer += bytes(self.socket.readAll())
        *lines, self.buffer = self.buffer.split(b"\n")
        for line in lines:
            try:
                self.handle_mpv(json.loads(line))
            except ValueError:
                continue

    def handle_mpv(self, message):
        event = message.get("event")
        if event is None:
            if self.loaded and message.get("request_id") == getattr(self, "load_request", None):
                data = message.get("data") or {}
                self.entry_id = data.get("playlist_entry_id")
        elif event == "property-change":
            self.property_changed(message.get("name"), message.get("data"))
        elif event == "end-file" and self.loaded:
            # "stop" is what replacing a file reports, so it must not advance.
            if message.get("playlist_entry_id") != self.entry_id:
                return
            reason = message.get("reason")
            if reason == "eof":
                self.failures = 0
                self.played_any = True
                self.loaded = None
                self.advance()
            elif reason == "error":
                path = self.file_for(self.current)
                if path:
                    path.unlink(missing_ok=True)
                self.loaded = None
                self.track_failed("The downloaded file could not be played.")

    def property_changed(self, name, value):
        if name == "audio-device-list" and value:
            self.update_devices(value)
        elif name == "pause":
            self.paused = bool(value)
        elif name == "time-pos" and value is not None and self.loaded:
            self.resume_at = value
            if not self.seek.isSliderDown():
                self.seek.setValue(int(value))
            self.time.setText(f"{clock(value)} / {clock(self.seek.maximum())}")
        elif name == "duration" and value:
            self.seek.setMaximum(int(value))
        self.update_play_button()

    # ---- audio output ----------------------------------------------------

    def update_devices(self, devices):
        chosen = [d for d in devices if d["name"].startswith("pipewire/")]
        if not chosen:
            chosen = [d for d in devices if d["name"].startswith("pulse/")]
        self.devices = [{"name": "auto", "description": "System default"}] + chosen
        self.device_box.clear()
        for device in self.devices:
            self.device_box.addItem(device["description"], device["name"])
        # Keep the saved choice even while it is unplugged, so it comes back.
        wanted = self.state.get("device", "auto")
        index = self.device_box.findData(wanted)
        self.device_box.setCurrentIndex(max(index, 0))
        self.mpv("set_property", "audio-device", wanted if index >= 0 else "auto")

    def choose_device(self, index):
        self.state["device"] = self.device_box.itemData(index)
        self.mpv("set_property", "audio-device", self.state["device"])
        self.save_state()

    def set_volume(self, value):
        self.state["volume"] = value
        self.mpv("set_property", "volume", value)

    def set_loudness(self, on):
        self.state["loudness"] = on
        self.mpv("set_property", "af", LOUDNESS if on else "")

    def set_repeat(self, on):
        self.state["repeat"] = on
        self.save_state()

    # ---- state -----------------------------------------------------------

    def save_state(self):
        if self.channel and self.current:
            self.state["channel"] = self.channel
            self.state["positions"][self.channel] = {
                "id": self.current, "time": self.resume_at}
        write_json(CONFIG / "state.json", self.state)

    def closeEvent(self, event):
        self.saver.stop()
        self.save_state()
        self.stop_listing()
        self.stop_download()
        self.loaded = None
        self.socket.readyRead.disconnect(self.read_mpv)
        self.process.terminate()
        try:
            self.process.wait(2)
        except subprocess.TimeoutExpired:
            self.process.kill()
        self.socket_path.unlink(missing_ok=True)
        if self.tray:
            self.tray.hide()
        event.accept()
        # Closing while hidden would otherwise leave the program running.
        QApplication.quit()


def make_palette(window, base, text, button, placeholder):
    palette = QPalette()
    for role, color in {
        QPalette.Window: window, QPalette.WindowText: text,
        QPalette.Base: base, QPalette.Text: text,
        QPalette.Button: button, QPalette.ButtonText: text,
        QPalette.Highlight: "#3b6ea8", QPalette.HighlightedText: "#ffffff",
        QPalette.PlaceholderText: placeholder, QPalette.ToolTipBase: button,
        QPalette.ToolTipText: text,
    }.items():
        palette.setColor(role, QColor(color))
    return palette


def dark_palette():
    return make_palette("#202124", "#17181a", "#e8eaed", "#303134", "#8a8d91")


def light_palette():
    return make_palette("#f1f3f4", "#ffffff", "#202124", "#e3e5e8", "#6b6e72")


def system_prefers_dark():
    """What the desktop asks for. Light when nothing says either way."""
    scheme = QApplication.styleHints().colorScheme()
    if scheme != Qt.ColorScheme.Unknown:
        return scheme == Qt.ColorScheme.Dark
    # Bare window managers give Qt no answer, so try the GNOME-style setting.
    try:
        value = subprocess.run(
            ["dconf", "read", "/org/gnome/desktop/interface/color-scheme"],
            capture_output=True, text=True, timeout=2).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "prefer-dark" in value


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("ttplayer")
    app.setDesktopFileName("ttplayer")
    app.setStyle("Fusion")

    missing = [tool for tool in ("mpv", "yt-dlp") if not shutil.which(tool)]
    if missing:
        QMessageBox.critical(None, "TT Player", "Please install: " + ", ".join(missing))
        return 1
    CACHE.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(CACHE / "lock"))
    lock.setStaleLockTime(0)  # held for as long as the app runs
    if not lock.tryLock(100):
        QMessageBox.information(None, "TT Player", "TT Player is already running.")
        return 1

    window = Player()
    window.show()
    # Let Ctrl+C and "kill" close the window cleanly.
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, lambda *_: window.close())
    ticker = QTimer(interval=300, timeout=lambda: None)
    ticker.start()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())

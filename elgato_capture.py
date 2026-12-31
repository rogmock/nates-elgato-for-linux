#!/usr/bin/env python3
"""Record from an Elgato Video Capture (analog to USB 2.0) on Linux.

The kernel's em28xx driver already runs the card; this is the application on
top: preview, input and TV standard selection, and recording to H.264/AAC MP4.
"""

import argparse
import fcntl
import glob
import os
import shutil
import struct
import sys
import time

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

Gst.init(None)

ELGATO_VENDOR = "0fd9"
# 0033: first Video Capture (em28xx driver). 0037: "V2" (cx231xx driver).
ELGATO_PRODUCTS = {"0033", "0037"}
OUTPUT_DIR = os.path.expanduser("~/Videos/Elgato")
SIZES = {"4:3": (640, 480), "16:9": (640, 360)}
INPUTS = ["Composite", "S-Video"]  # the card's own list replaces this

# V4L2 standard bitmasks (linux/videodev2.h)
STANDARDS = {"NTSC": 0x1000, "PAL": 0xFF, "PAL-60": 0x800, "SECAM": 0xFF0000}
STD_525_60 = 0xF900
STD_625_50 = 0xFF06FF
STD_ALL = 0xFFFFFF


def _ioc(direction, number, size):
    return (direction << 30) | (size << 16) | (ord("V") << 8) | number


VIDIOC_S_STD = _ioc(1, 24, 8)
VIDIOC_S_INPUT = _ioc(3, 39, 4)
VIDIOC_QUERYSTD = _ioc(2, 63, 8)
VIDIOC_ENUMINPUT = _ioc(3, 26, 80)


# ---------------------------------------------------------------- hardware

def _read(path):
    try:
        with open(path) as handle:
            return handle.read().strip()
    except OSError:
        return ""


def _usb_device(sysfs_node):
    """Walk up from a class device to the USB device that owns it."""
    path = os.path.realpath(os.path.join(sysfs_node, "device"))
    while path != "/":
        if os.path.exists(os.path.join(path, "idVendor")):
            return path
        path = os.path.dirname(path)
    return None


def _is_elgato(usb):
    return (usb is not None
            and _read(os.path.join(usb, "idVendor")) == ELGATO_VENDOR
            and _read(os.path.join(usb, "idProduct")) in ELGATO_PRODUCTS)


def find_card():
    """Return {'video': '/dev/videoN', 'audio': 'plughw:N,0' or None}, or None."""
    for node in sorted(glob.glob("/sys/class/video4linux/video*")):
        usb = _usb_device(node)
        if not _is_elgato(usb) or _read(os.path.join(node, "index")) not in ("", "0"):
            continue
        audio = None
        for card in glob.glob("/sys/class/sound/card*"):
            if _usb_device(card) == usb:
                audio = "plughw:%s,0" % card.rsplit("card", 1)[1]
        return {"video": "/dev/" + os.path.basename(node), "audio": audio}
    return None


def list_inputs(video_device):
    """Input names as the driver reports them; the position is the input number."""
    names = []
    fd = os.open(video_device, os.O_RDWR)
    try:
        while True:
            buf = bytearray(80)  # struct v4l2_input
            struct.pack_into("I", buf, 0, len(names))
            try:
                fcntl.ioctl(fd, VIDIOC_ENUMINPUT, buf)
            except OSError:
                return names
            names.append(bytes(buf[4:36]).split(b"\0")[0].decode(errors="replace"))
    finally:
        os.close(fd)


def input_number(names, wanted):
    for number, name in enumerate(names):
        if name.lower().startswith(wanted.lower()):
            return number
    raise RuntimeError("The card has no %s input. It offers: %s"
                       % (wanted, ", ".join(names) or "none"))


def pick_standard(detected):
    """Turn a QUERYSTD answer into one of STANDARDS, or None for no signal."""
    if not detected:
        return None
    if detected & STD_525_60 and not detected & STD_625_50:
        return "NTSC" if detected & STANDARDS["NTSC"] else "PAL-60"
    if detected & STD_625_50 and not detected & STD_525_60:
        return "PAL" if detected & STANDARDS["PAL"] else "SECAM"
    return None


def configure(video_device, input_name, standard):
    """Select input and TV standard. Returns (standard used, warning or None)."""
    number = input_number(list_inputs(video_device), input_name)
    fd = os.open(video_device, os.O_RDWR)
    try:
        fcntl.ioctl(fd, VIDIOC_S_INPUT, struct.pack("i", number))
        warning = None
        if standard == "Auto":
            time.sleep(0.3)  # let the decoder lock after an input switch
            try:
                buf = bytearray(struct.pack("Q", STD_ALL))
                fcntl.ioctl(fd, VIDIOC_QUERYSTD, buf)
                standard = pick_standard(struct.unpack("Q", buf)[0])
            except OSError:
                standard = None
            if standard is None:
                standard = "NTSC"
                warning = ("Could not detect the video standard (is the tape "
                           "playing?). Using NTSC; choose another if wrong.")
        fcntl.ioctl(fd, VIDIOC_S_STD, struct.pack("Q", STANDARDS[standard]))
        return standard, warning
    finally:
        os.close(fd)


# ---------------------------------------------------------------- pipeline

def _first_element(*names):
    for name in names:
        if Gst.ElementFactory.find(name):
            return name
    raise RuntimeError("Missing GStreamer element, need one of: " + ", ".join(names))


def build_pipeline(card, aspect="4:3", record_to=None, preview=True):
    """card=None means a generated test picture and tone."""
    width, height = SIZES[aspect]
    if card:
        video_src = "v4l2src name=vsrc do-timestamp=true"
        audio_src = "alsasrc name=asrc" if card["audio"] else None
    else:
        video_src = ("videotestsrc is-live=true ! video/x-raw,format=YUY2,"
                     "width=720,height=480,framerate=30000/1001,"
                     "interlace-mode=interleaved")
        audio_src = "audiotestsrc is-live=true volume=0.2"

    big_queue = "queue max-size-buffers=0 max-size-bytes=0 max-size-time=5000000000"
    live_queue = "queue leaky=downstream max-size-buffers=4"

    parts = [
        "%s ! videoconvert ! deinterlace fields=top ! videoscale add-borders=false"
        " ! video/x-raw,width=%d,height=%d,pixel-aspect-ratio=1/1 ! tee name=vt"
        % (video_src, width, height)
    ]
    if preview:
        parts.append("vt. ! %s ! videoconvert ! gtksink name=preview sync=false"
                     % live_queue)
    if record_to:
        parts.append("matroskamux name=mux ! filesink name=out")
        parts.append(
            "vt. ! %s ! videoconvert ! video/x-raw,format=I420"
            " ! x264enc bitrate=1400 speed-preset=faster key-int-max=60 bframes=0"
            " ! video/x-h264,profile=main ! h264parse ! %s ! mux."
            % (big_queue, big_queue))
    if audio_src:
        parts.append(
            "%s ! audioconvert ! audioresample"
            " ! audio/x-raw,rate=48000,channels=2"
            " ! level name=level interval=100000000 ! tee name=at" % audio_src)
        if preview:
            parts.append("at. ! %s ! volume name=monitor mute=true"
                         " ! pulsesink sync=false" % live_queue)
        if record_to:
            aac = _first_element("voaacenc", "avenc_aac")
            parts.append("at. ! %s ! audioconvert ! %s bitrate=128000 ! aacparse"
                         " ! %s ! mux." % (big_queue, aac, big_queue))
        if not preview and not record_to:
            parts.append("at. ! fakesink")

    pipeline = Gst.parse_launch("  ".join(parts))
    if card:
        pipeline.get_by_name("vsrc").set_property("device", card["video"])
        if card["audio"]:
            pipeline.get_by_name("asrc").set_property("device", card["audio"])
    if record_to:
        pipeline.get_by_name("out").set_property("location", record_to)
    return pipeline


def new_recording_path():
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    stem = os.path.join(OUTPUT_DIR, time.strftime("capture-%Y-%m-%d_%H-%M-%S"))
    path, n = stem, 2
    while os.path.exists(path + ".mkv") or os.path.exists(path + ".mp4"):
        path, n = "%s-%d" % (stem, n), n + 1
    return path + ".mkv"


def remux_to_mp4(mkv, has_audio, pump=None):
    """Repackage without re-encoding. Returns the MP4 path; removes the MKV.

    Recording goes to MKV first because an MP4 cut off by a crash or power
    loss cannot be played, while an MKV can.
    """
    mp4 = os.path.splitext(mkv)[0] + ".mp4"
    description = ("filesrc name=in ! matroskademux name=d "
                   "mp4mux name=mux ! filesink name=out "
                   "d.video_0 ! queue ! h264parse ! mux.")
    if has_audio:
        description += " d.audio_0 ! queue ! aacparse ! mux."
    pipeline = Gst.parse_launch(description)
    pipeline.get_by_name("in").set_property("location", mkv)
    pipeline.get_by_name("out").set_property("location", mp4)
    pipeline.set_state(Gst.State.PLAYING)
    message = None
    while message is None:  # hours of tape take a while to repackage
        message = pipeline.get_bus().timed_pop_filtered(
            Gst.SECOND // 20, Gst.MessageType.EOS | Gst.MessageType.ERROR)
        if pump:
            pump()
    pipeline.set_state(Gst.State.NULL)
    if message.type != Gst.MessageType.EOS:
        if os.path.exists(mp4):
            os.remove(mp4)
        raise RuntimeError("Could not make the MP4. The recording is safe in " + mkv)
    os.remove(mkv)
    return mp4


# ---------------------------------------------------------------- terminal

def check():
    card = find_card()
    if not card:
        print("No Elgato Video Capture found.")
        print("Plug it in, then run `lsusb | grep 0fd9`. Supported IDs: "
              + ", ".join("0fd9:" + p for p in sorted(ELGATO_PRODUCTS)))
        return 1
    ok = os.access(card["video"], os.R_OK | os.W_OK)
    print("Video:", card["video"], "" if ok else "(NO PERMISSION: add yourself "
          "to the 'video' group may fix it)")
    print("Audio:", card["audio"] or "NOT FOUND")
    return 0 if ok and card["audio"] else 1


def record_headless(args):
    card = None
    if not args.test:
        card = find_card()
        if not card:
            return check()
        standard, warning = configure(card["video"], args.input, args.standard)
        print(warning or "Standard: " + standard)
    path = new_recording_path()
    pipeline = build_pipeline(card, args.aspect, record_to=path, preview=False)
    pipeline.set_state(Gst.State.PLAYING)
    bus = pipeline.get_bus()
    wanted = Gst.MessageType.EOS | Gst.MessageType.ERROR
    print("Recording for %g seconds..." % args.record)
    try:
        message = bus.timed_pop_filtered(int(args.record * Gst.SECOND), wanted)
    except KeyboardInterrupt:
        message = None
    if message is None:
        pipeline.send_event(Gst.Event.new_eos())
        message = bus.timed_pop_filtered(15 * Gst.SECOND, wanted)
    pipeline.set_state(Gst.State.NULL)
    failed = message is None or message.type == Gst.MessageType.ERROR
    if failed:
        print("Capture error:", message.parse_error()[0].message if message
              else "timed out while finishing", file=sys.stderr)
    has_audio = card is None or bool(card["audio"])
    try:
        print("Saved", remux_to_mp4(path, has_audio))
    except (RuntimeError, GLib.Error, OSError) as error:
        print(error, file=sys.stderr)
        return 1
    return 1 if failed else 0


# ---------------------------------------------------------------- window

def run_window(test):
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk

    class Window(Gtk.Window):
        def __init__(self):
            super().__init__(title="Nate's Elgato for Linux")
            self.set_default_size(760, 640)
            self.pipeline = None
            self.card = None
            self.recording = None      # path of the MKV being written
            self.stopping = False
            self.started = 0
            self.failed_card = None    # don't retry a broken device in a loop

            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                          margin=10)
            self.add(box)

            row = Gtk.Box(spacing=8)
            box.pack_start(row, False, False, 0)
            self.input = self.combo(row, "Input", INPUTS)
            self.standard = self.combo(row, "Standard", ["Auto"] + list(STANDARDS))
            self.aspect = self.combo(row, "Shape", list(SIZES))
            self.listen = Gtk.CheckButton(label="Listen")
            self.listen.connect("toggled", self.on_listen)
            row.pack_end(self.listen, False, False, 0)

            self.screen = Gtk.Box()
            self.screen.set_size_request(640, 480)
            box.pack_start(self.screen, True, True, 0)

            self.meter = Gtk.LevelBar()
            box.pack_start(self.meter, False, False, 0)

            row = Gtk.Box(spacing=8)
            box.pack_start(row, False, False, 0)
            self.button = Gtk.Button(label="Record")
            self.button.connect("clicked", self.on_button)
            row.pack_start(self.button, False, False, 0)
            row.pack_start(Gtk.Label(label="Stop after (minutes, 0 = never)"),
                           False, False, 0)
            self.minutes = Gtk.SpinButton.new_with_range(0, 600, 5)
            row.pack_start(self.minutes, False, False, 0)
            folder = Gtk.Button(label="Open recordings")
            folder.connect("clicked", self.on_folder)
            row.pack_end(folder, False, False, 0)

            self.status = Gtk.Label(xalign=0, wrap=True, selectable=True)
            box.pack_start(self.status, False, False, 0)

            self.input_handler = self.input.connect(
                "changed", lambda *_: self.preview())
            for widget in (self.standard, self.aspect):
                widget.connect("changed", lambda *_: self.preview())
            self.connect("delete-event", self.on_close)
            GLib.timeout_add(500, self.tick)
            self.preview()

        def combo(self, row, label, values):
            row.pack_start(Gtk.Label(label=label), False, False, 0)
            widget = Gtk.ComboBoxText()
            for value in values:
                widget.append_text(value)
            widget.set_active(0)
            row.pack_start(widget, False, False, 0)
            return widget

        def fill_inputs(self, names):
            shown = [row[0] for row in self.input.get_model()]
            if not names or names == shown:
                return
            chosen = self.input.get_active_text() or ""
            self.input.handler_block(self.input_handler)
            self.input.remove_all()
            for name in names:
                self.input.append_text(name)
            self.input.set_active(next(
                (i for i, n in enumerate(names)
                 if n.rstrip("0123456789") == chosen.rstrip("0123456789")), 0))
            self.input.handler_unblock(self.input_handler)

        def say(self, text):
            self.status.set_text(text)

        def teardown(self):
            if self.pipeline:
                self.pipeline.get_bus().remove_signal_watch()
                self.pipeline.set_state(Gst.State.NULL)
                self.pipeline = None
            for child in self.screen.get_children():
                self.screen.remove(child)
            self.meter.set_value(0)

        def start(self, record_to=None):
            self.teardown()
            self.card = None if test else find_card()
            if not test and not self.card:
                self.say("Plug in the Elgato Video Capture.")
                return False
            try:
                if self.card:
                    self.fill_inputs(list_inputs(self.card["video"]))
                note = "Test picture (no card used)." if test else "Ready."
                if self.card:
                    standard, warning = configure(
                        self.card["video"], self.input.get_active_text(),
                        self.standard.get_active_text())
                    note = warning or "Ready. Standard: " + standard
                    if not self.card["audio"]:
                        note += "  No sound device found: video only."
                self.pipeline = build_pipeline(
                    self.card, self.aspect.get_active_text(), record_to=record_to)
                widget = self.pipeline.get_by_name("preview").props.widget
                self.screen.pack_start(widget, True, True, 0)
                widget.show()
                bus = self.pipeline.get_bus()
                bus.add_signal_watch()
                bus.connect("message", self.on_message)
                self.on_listen()
                if self.pipeline.set_state(Gst.State.PLAYING) == \
                        Gst.StateChangeReturn.FAILURE:
                    error = bus.pop_filtered(Gst.MessageType.ERROR)
                    raise RuntimeError(error.parse_error()[0].message if error
                                       else "the device would not start")
            except (OSError, RuntimeError, GLib.Error) as error:
                self.teardown()
                self.failed_card = self.card
                self.say("Could not start: %s" % error)
                return False
            self.say(note)
            return True

        def preview(self):
            if not self.recording:
                self.failed_card = None
                self.start()

        def on_button(self, *_):
            if self.recording:
                self.stop_recording()
                return
            path = new_recording_path()
            if not self.start(record_to=path):
                if os.path.exists(path):
                    os.remove(path)
                return
            self.recording, self.started = path, time.monotonic()
            self.button.set_label("Stop")
            for widget in (self.input, self.standard, self.aspect):
                widget.set_sensitive(False)

        def stop_recording(self):
            if self.stopping:
                return
            self.stopping = True
            self.button.set_sensitive(False)
            self.say("Finishing the file...")
            self.pipeline.send_event(Gst.Event.new_eos())
            GLib.timeout_add_seconds(15, self.give_up, self.pipeline)

        def give_up(self, pipeline):
            if self.stopping and pipeline is self.pipeline:
                self.finish("The capture did not stop cleanly.")
            return False

        def finish(self, problem=None):
            path, self.recording = self.recording, None
            has_audio = self.card is None or bool(self.card["audio"])
            self.teardown()
            self.say("Making the MP4...")

            def pump():
                while Gtk.events_pending():
                    Gtk.main_iteration()

            try:
                result = "Saved " + remux_to_mp4(path, has_audio, pump)
            except (RuntimeError, GLib.Error, OSError) as error:
                result = str(error)
            self.stopping = False
            self.button.set_label("Record")
            self.button.set_sensitive(True)
            for widget in (self.input, self.standard, self.aspect):
                widget.set_sensitive(True)
            if problem:
                self.failed_card = self.card
                self.say("%s  %s" % (problem, result))
            else:
                self.start()
                self.say(result)

        def on_message(self, _bus, message):
            if message.type == Gst.MessageType.EOS and self.recording:
                self.finish()
            elif message.type == Gst.MessageType.ERROR:
                text = message.parse_error()[0].message
                if self.recording:
                    self.finish("Capture error: " + text)
                else:
                    self.failed_card = self.card
                    self.teardown()
                    self.say("Capture error: " + text)
            elif message.type == Gst.MessageType.ELEMENT:
                data = message.get_structure()
                if data and data.get_name() == "level":
                    loudest = max(data.get_value("rms"))
                    self.meter.set_value(min(1.0, max(0.0, (loudest + 60) / 60)))

        def on_listen(self, *_):
            monitor = self.pipeline and self.pipeline.get_by_name("monitor")
            if monitor:
                monitor.set_property("mute", not self.listen.get_active())

        def tick(self):
            if self.recording and not self.stopping:
                seconds = int(time.monotonic() - self.started)
                free = shutil.disk_usage(OUTPUT_DIR).free
                size = os.path.getsize(self.recording) \
                    if os.path.exists(self.recording) else 0
                self.say("Recording  %d:%02d:%02d   %.0f MB" % (
                    seconds // 3600, seconds // 60 % 60, seconds % 60, size / 1e6))
                limit = self.minutes.get_value_as_int() * 60
                # keep room to write the MP4 copy beside the MKV
                if (limit and seconds >= limit) or free < size + 500e6:
                    self.stop_recording()
            elif not (self.recording or self.stopping or test or self.pipeline):
                card = find_card()
                if card and card != self.failed_card:
                    self.start()
                elif not card:
                    self.failed_card = None
            return True

        def on_folder(self, *_):
            os.makedirs(OUTPUT_DIR, exist_ok=True)
            Gtk.show_uri_on_window(self, GLib.filename_to_uri(OUTPUT_DIR), 0)

        def on_close(self, *_):
            if self.recording or self.stopping:
                self.say("Stop the recording and let it finish before closing.")
                return True
            self.teardown()
            Gtk.main_quit()
            return False

    window = Window()
    window.show_all()
    Gtk.main()
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true",
                        help="report whether the card is found, then exit")
    parser.add_argument("--record", type=float, metavar="SECONDS",
                        help="record without a window, then exit")
    parser.add_argument("--test", action="store_true",
                        help="use a generated picture and tone instead of the card")
    parser.add_argument("--input", choices=list(INPUTS), default="Composite")
    parser.add_argument("--standard", choices=["Auto"] + list(STANDARDS),
                        default="Auto")
    parser.add_argument("--aspect", choices=list(SIZES), default="4:3")
    args = parser.parse_args()
    if args.check:
        return check()
    if args.record:
        return record_headless(args)
    return run_window(args.test)


if __name__ == "__main__":
    sys.exit(main())

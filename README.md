# Nate's Elgato for Linux

Records from an Elgato Video Capture card (the analog-to-USB stick for VHS,
camcorders and old consoles) to MP4.

**Status: tested only with a generated test picture and tone, never with a real
card.** Everything below about the card itself comes from the Linux drivers and
has not been seen working here.

## Using it

1. Plug the card into USB and connect your source (composite or S-Video, plus
   the red and white audio leads).
2. Open **Nate's Elgato for Linux** on the Desktop. Start the tape or camera.
3. Pick the input, press **Record**, press **Stop**.

Recordings go to `~/Videos/Elgato`.

| Control | What it does |
|---|---|
| Input | Composite (yellow plug) or S-Video |
| Standard | TV system of the source. See "Video standards" below |
| Shape | 4:3 gives 640×480, 16:9 gives 640×360 |
| Listen | Plays the source's sound through your speakers |
| Stop after | Ends the recording by itself, for unattended tapes |

The bar under the picture is the sound level. If it stays empty while the tape
is playing, check the audio leads.

## How it works

```
                  Linux kernel                       this app (GStreamer)
tape ─► card ─► em28xx / cx231xx ─► /dev/videoN ─► deinterlace ─► scale ─┬─► preview window
                       │                                                 └─► H.264 ─┐
                       └──────────► ALSA sound card ─► 48 kHz stereo ─┬─► speakers  ├─► .mkv ─► .mp4
                                                                      └─► AAC ──────┘
```

**The driver is already in Linux.** The kernel recognises the card and presents
it as two ordinary devices: a camera (`/dev/videoN`) and a sound input. No
Elgato software or extra driver is involved.

| Model | USB ID | Kernel driver |
|---|---|---|
| Elgato Video Capture | `0fd9:0033` | `em28xx` |
| Elgato Video Capture V2 | `0fd9:0037` | `cx231xx` |

**Finding it.** The app looks through `/sys` for a video device whose USB ID is
in that table, then takes the sound card that belongs to the same USB device.
The device numbers can change between plug-ins and it doesn't matter.

**Setting it up.** Before capturing, the app asks the driver for its list of
inputs, selects yours, and sets the TV standard.

**Picture.** The card delivers interlaced frames, 720×480 (60 Hz) or 720×576
(50 Hz). The app deinterlaces by keeping one field of each frame, so the frame
rate stays 29.97 or 25, then scales to the output size. Keeping one field loses
some vertical detail.

**Encoding.** The computer does the compressing, not the card:

- Video: H.264 (x264, main profile) at 1.4 Mbit/s
- Sound: AAC, 48 kHz, 128 kbit/s

These match Elgato's published figures. That is about 690 MB per hour.

**Two-step saving.** While recording, the file is an `.mkv`. An MP4 keeps its
index until the end, so one cut off by a crash or power cut won't open. An
unfinished MKV still does. When you press Stop, the app copies the video and
sound into an `.mp4` without re-encoding and deletes the `.mkv`. For a long
tape this takes a little while, and needs room for both files. Recording stops
by itself before the disk gets too full for that.

If you find a leftover `.mkv` after a crash, it is your recording. It plays in
VLC as it is.

## Video standards

North America and Japan use NTSC, most of Europe and Australia PAL, France and
parts of Eastern Europe SECAM.

"Auto" asks the card what it sees. Expect it to tell 60 Hz from 50 Hz at best:
**SECAM and PAL-60 will probably need choosing by hand**. Wrong colours or black
and white usually means the wrong choice. If it can't detect anything it uses
NTSC and says so. Start the tape first; if you started it late, change the
Standard box and change it back.

Elgato's own software detects all of these. This app does not promise to.

## Terminal

```bash
python3 ~/elgato-capture/elgato_capture.py --check
```

Also: `--record 60` records a minute without a window, `--test` uses a fake
picture and tone so you can try it with no card, and `--input`, `--standard`
and `--aspect` set the choices for `--record`.

## If it doesn't work

| Problem | Try |
|---|---|
| "Plug in the Elgato" though it is plugged in | Run `lsusb` and note the Elgato line. A model not in the table above isn't handled |
| "Could not start" just after plugging in | Wait a few seconds and change any dropdown to retry |
| Device busy | Close OBS or anything else using the card |
| Permission error | `sudo usermod -aG video $USER`, then log in again |
| Blank or blue picture | Check the Input box and that the source is playing |

## Requirements

Python 3 with GObject, GTK 3 and GStreamer (`v4l2src`, `gtksink`, `x264enc`,
`voaacenc` or `avenc_aac`). All were already present on the Linux Mint 22.3
computer it was written on. Everything is in `elgato_capture.py`.

## Arch and NixOS

**Neither has been tried.** Copy `elgato_capture.py` to the other computer and
run it from a terminal. The "Nate's Elgato for Linux" Desktop shortcut and the
`~/elgato-capture` paths above belong to the original computer.

### Arch

```bash
sudo pacman -S --needed python python-gobject gtk3 gstreamer gst-plugins-base gst-plugins-good gst-plugins-bad gst-plugins-ugly gst-libav gst-plugin-gtk pipewire-pulse
```

```bash
python elgato_capture.py
```

### NixOS

Installing the packages system-wide usually isn't enough for Python to find
them. Save this as `shell.nix` next to the app:

```nix
{ pkgs ? import <nixpkgs> {} }:
pkgs.mkShell {
  nativeBuildInputs = [ pkgs.gobject-introspection ];
  buildInputs = (with pkgs.gst_all_1; [
    gstreamer
    gst-plugins-base
    (gst-plugins-good.override { gtkSupport = true; })  # for the preview window
    gst-plugins-bad
    gst-plugins-ugly
    gst-libav
  ]) ++ [
    pkgs.gtk3
    (pkgs.python3.withPackages (p: [ p.pygobject3 ]))
  ];
}
```

Then, in that folder:

```bash
nix-shell --run "python3 elgato_capture.py"
```

The first run may take a while, because the preview option can make Nix build a
package from source. "Listen" needs PulseAudio or PipeWire's PulseAudio
support.

### Checking either one

The card's driver should be in the kernel. This prints a module path for each:

```bash
modinfo -n em28xx cx231xx
```

To check the libraries without the card, add `--test` to the run command. You
should see colour bars and be able to record them.

## License

MIT. See [LICENSE](LICENSE).

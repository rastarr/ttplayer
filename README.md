# TT Player

Listen to a TikTok channel's videos, oldest to newest, sound only.

![TT Player](screenshot.png)

## Run

Needs Linux (x86_64), PipeWire or PulseAudio, and [Nix](https://nixos.org/download/)
with flakes enabled.

    nix run github:rastarr/ttplayer

To put it in your launcher:

    nix profile add github:rastarr/ttplayer

Update later with `nix profile upgrade ttplayer`.

Without Nix: install Python 3, PySide6, mpv and yt-dlp, then run
`python3 ttplayer.py` (untested).

## Use

- Type `@name` or paste a profile URL, then press Load.
- The first load of a channel waits for the full video list (about a minute for
  1500 videos), because the oldest comes last. Later loads start at once.
- Posts with no playable sound (such as some photo posts) are skipped.
- After 5 videos in a row fail, it stops and stays at the first of them.
- It remembers where you were in each channel. "Start from oldest" resets.
- "Boost quiet videos" raises and evens out the volume. It is on by default.
- TikTok sometimes returns only part of a channel. The player checks the
  channel's video count and retries. Press Load to try again.
- "Repeat when finished" (on by default) starts again from the oldest after
  the newest.
- "Hide to tray" (or Ctrl+H) hides the window and keeps playing. Click the
  tray icon to bring it back on the current workspace; middle-click pauses;
  right-click for a menu. Closing the window quits.
- "Theme" is System, Dark (default) or Light. System follows your desktop's
  setting, and is light if none is set.
- Double-click any video to jump to it.
- Space: play/pause. Ctrl+Left / Ctrl+Right: previous / next.
- "Output" lists your PipeWire devices. If the chosen one is unplugged, sound
  goes to the system default until it returns.

## If it stops working

TikTok changes often. Update yt-dlp: a `yt-dlp` on your PATH is used in
preference to the bundled one.

## Limits

Channels that TikTok only shows to logged-in users (private or audience
restricted) cannot be loaded.

## Files

- `~/.config/ttplayer/state.json`: last channel, positions, output, volume
- `~/.local/share/ttplayer/`: saved video lists
- `~/.cache/ttplayer/`: the few downloaded videos around the current one

## License

MIT. Not affiliated with TikTok.

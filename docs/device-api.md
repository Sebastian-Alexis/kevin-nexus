# KEVIN device API

The contract between a KEVIN device and whatever drives it. The hardware device (Raspberry Pi: HDMI capture in,
USB HID out) and the virtual device (`python -m kevin.sim`, an X display) both serve exactly this over HTTP, so the
agent loop cannot tell them apart.

## GET /health

```json
{"ok": true, "hid": true, "usb": "configured", "video": true, "signal": true,
 "resolution": [1280, 720], "fps": 14, "boot_id": "…", "sim": false}
```

`usb` is `"configured"` when the target has enumerated the keyboard/mouse, otherwise `"not attached"`.
`signal` is false when the target sends no video. The virtual device reports `"sim": true`.

## GET /screenshot

`image/jpeg`, the latest full frame at `resolution`.

## POST /actions

Body `{"actions": [ ... ]}`. Actions run in order in one round trip.
Success: `200 {"ok": true, "count": N, "ms": elapsed}`.
Failure: `400 {"error": "...", "failed_index": i}`; actions before `i` have run, the rest have not.

Coordinates: every `x`/`y` (and `to_x`/`to_y`) is either a float in `0..1` (fraction of the screen), or a pixel
position when the action also carries `width` and `height` (the size of the image the coordinates were read from).

| type | fields | effect |
| --- | --- | --- |
| `move` | `x`, `y` | move the pointer |
| `click` | optional `x`, `y`; `button` (`left`\|`right`\|`middle`, default `left`); `count` (default 1); `modifiers` (list such as `["cmd"]`, held across the click) | click, at the current position when `x`/`y` are absent |
| `drag` | `x`, `y`, `to_x`, `to_y`; `button`; `hold_ms` (default 120); `steps` (default 24) | move to start, press, hold, move in paced steps, dwell 100 ms, release |
| `mouse_down` / `mouse_up` | `button` | press / release without moving |
| `glide` | `x`, `y`, `to_x`, `to_y`, `steps` | paced move with whatever is held |
| `scroll` | optional `x`, `y`; `ticks` (positive = up, negative = down) | scroll wheel |
| `type` | `text` | type the characters |
| `key` | `combo`, e.g. `enter`, `esc`, `tab`, `backspace`, `delete`, `space`, `up`, `f5`, `ctrl+c`, `cmd+space`, `alt+f4`, `ctrl+shift+t` | press a key or chord. Modifiers: `ctrl`, `shift`, `alt`, `cmd` (also `super`, `win`, `meta`) |
| `release` | | let go of every key and button |
| `wait` | `ms` | sleep |

An unknown `type` is a 400 with `failed_index`.

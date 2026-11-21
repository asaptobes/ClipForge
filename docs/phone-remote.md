# Phone remote

Clip from your phone while your PC does the work: download, trim, reframe (9:16 and
friends), caption and export. The finished MP4 comes back to the phone. Everything runs on
your PC; there is no cloud and no third-party hosting. It is off by default.

## Set up with Tailscale (recommended)

1. Install Tailscale on the PC and on the phone and sign in to the same account.
2. In ClipForge open Settings, Phone remote. Tick **Enable the phone remote** and
   **Allow other devices on my network / Tailscale**, then Save. (The first time, Windows
   Firewall asks to allow ClipForge on private networks: allow it.)
3. The "Open on phone" list now shows a **Tailscale** link (a `100.x.x.x` address). Copy it
   to the phone (Tailscale file share, a note-to-self message...) and open it once. The link
   contains a private access token; the phone stores it and the page removes it from the
   address bar.
4. Optional: install to the home screen (iPhone: Share, Add to Home Screen. Android: menu,
   Install app). Installing from the already opened page keeps you signed in.

Same Wi-Fi only? Use the **Home network** link instead; it works the same way.

You can also start the app with `ClipForge.exe --remote` (remote on for that session,
window minimised, links printed to the console).

## Keep it running

* Tick **Start ClipForge with Windows (phone remote)**: a per-user entry (HKCU Run key, no
  admin rights) starts `ClipForge --remote` at login. Untick it to remove the entry.
* While the remote is running, closing the window hides ClipForge to the tray icon. Use the
  tray menu "Quit ClipForge" to really exit.
* **Set Windows sleep to Never while plugged in** (Settings, System, Power), otherwise the
  PC goes to sleep and the phone cannot reach it.

## Using it

Paste a link (YouTube, Reddit, TikTok, Instagram, Twitch, Kick), optionally tick "Only this
section" and enter start and end (`1:23` or seconds), choose a preset or canvas, fit mode,
captions and quality, then Start. Jobs run one at a time. When a job is done use Download
or Share. Finished clips are saved on the PC in `Videos\ClipForge Remote` (changeable) and
never overwrite each other. Captions need a speech model: download one once in ClipForge
under Captions.

## Security notes

* Off by default. When on, it listens on `127.0.0.1` only, unless you tick "Allow other
  devices", which listens on all network interfaces.
* Every request needs the long random access token. "Regenerate access token" invalidates
  all existing links and phones; save to apply.
* **Do not port-forward this port to the internet** and do not expose it through a public
  tunnel. It is built for a private network or Tailscale and speaks plain HTTP; Tailscale
  encrypts the traffic between your devices.
* Only links accepted by ClipForge's own downloader are fetched; no cookies, logins or
  DRM bypass. Only the clips in the output folder can be downloaded.
* The server checks the Host and Origin headers, sends no CORS headers, caps request size
  and blocks a device after repeated wrong tokens. Logs never contain the token.
* Anyone holding the link controls the remote (starts downloads and exports on your PC).
  Treat it like a password.

## Troubleshooting

* "Port is already in use": choose another port in Settings.
* Phone cannot connect: check the Tailscale app is connected on both devices, that the
  "Allow other devices" box is ticked and Windows Firewall allows ClipForge.
* "Locked" page: open the full link from Settings again (the token changed).
* The Share button needs a browser with the Web Share API for files; Download always works.

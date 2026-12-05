# Drive Stream

A password-protected web page that streams downloads straight to Google Drive
without storing them on the server, so files larger than the server's disk work.

| Source | How it's handled |
|---|---|
| Torrents (magnet or `.torrent`) | Streamed through TorrServer; every piece is checked against the torrent's SHA-1 hashes and re-fetched if bad |
| Direct links | Streamed over HTTP, resuming with Range requests if the connection drops |
| File hosters (~100 sites) | The link is resolved to a direct download, then streamed |
| Mega files and folders | Decrypted on the fly; the file's MAC is checked before the upload is finished |
| Google Drive links | Copied server-side by Google (no data passes through the server) |
| Any rclone remote | `remote:path` copied with rclone |
| Video sites (yt-dlp) | Downloaded to temporary disk, merged with ffmpeg, uploaded, then deleted |

Every upload goes through `rclone rcat`, and the MD5 that Google Drive reports
is compared with the MD5 of what was sent. A failed or cancelled upload leaves
nothing behind on Drive.

```
source → TorrServer / HTTP / Mega → verify → rclone rcat → Google Drive
                     app.py web page (127.0.0.1:8192, password)
```

## Requirements

- Linux server with Python 3.10+, `rclone`, `ffmpeg`
- [TorrServer](https://github.com/YouROK/TorrServer) for torrents
- An rclone remote for your Google Drive (`rclone config`)

## Install

```bash
git clone https://github.com/aashath0317/mirror-leech.git ~/drivestream
cd ~/drivestream
python3 -m venv venv
venv/bin/pip install -r requirements.txt

# TorrServer: put the binary for your platform at ~/torrserver/TorrServer
mkdir -p ~/torrserver/data && chmod +x ~/torrserver/TorrServer

# services (start at boot even when you're logged out)
mkdir -p ~/.config/systemd/user
cp deploy/*.service ~/.config/systemd/user/
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now torrserver

venv/bin/python app.py set-password
systemctl --user enable --now drivestream
```

Then set the Drive remote and default folder in `state/config.json`
(for example `{"remote": "gdrive:", "default_dest": "Torrents"}`)
and restart: `systemctl --user restart drivestream`.

If TorrServer's data folder isn't `~/torrserver/data`, set
`TORRSERVER_DB=/path/to/config.db` in the drivestream service.

## Files

| Path | What it is |
|---|---|
| `engine.py` | Torrent metadata, verified streaming, rclone upload |
| `sources.py` | Direct links, hosters, yt-dlp, Google Drive, Mega, rclone |
| `resolvers/` | Hoster link resolvers |
| `app.py` | Web server, login, job queue (one transfer at a time) |
| `static/` | The page (HTML, CSS, JS) |
| `deploy/` | systemd user services |
| `nginx-drivestream.conf` | Optional public HTTPS under `/drive/` |
| `state/` | Created at runtime: config, password hash, jobs, logs, cookies (never commit) |

## Opening the page

The app only listens on `127.0.0.1:8192`.

**SSH tunnel (nothing public):** on your computer run
`ssh -L 8192:127.0.0.1:8192 <user>@<your-server-ip>`, then open http://127.0.0.1:8192

**Public HTTPS:** add the blocks in `nginx-drivestream.conf` to an existing HTTPS
site, run `sudo nginx -t && sudo systemctl reload nginx`, and open
`https://<your-domain>/drive/`.

## Everyday commands

```bash
venv/bin/python app.py set-password             # set or change the password
systemctl --user restart drivestream            # apply a new password
systemctl --user status drivestream torrserver  # are they running?
journalctl --user -u drivestream -f             # live log
venv/bin/pip install -U yt-dlp                  # when a video site stops working
```

## Limits

- Google allows about 750 GB of uploads per account per day.
- A transfer that breaks restarts that file from the beginning (Retry button).
- Torrent pieces are fetched in order, so weak swarms are slow; nothing is seeded back.
- YouTube and some other sites block datacenter IPs unless you upload a cookies.txt on the page.

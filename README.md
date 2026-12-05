# Drive Stream

Streams torrents straight to Google Drive without storing them on this server,
so files larger than the disk work. Pieces are checked against the torrent's
SHA-1 hashes on the way through (bad pieces are fetched again), and each
finished file's MD5 is compared with what Google Drive reports.

```
torrent → TorrServer (127.0.0.1:8191, 1 GB RAM cache) → engine.py (verify) → rclone rcat → Drive
                                       app.py web page (127.0.0.1:8192, password)
```

## Files

| Path | What it is |
|---|---|
| `engine.py` | Metadata parsing, verified streaming, rclone upload |
| `app.py` | Web server, login, job queue (one transfer at a time) |
| `static/` | The page (HTML, CSS, JS) |
| `state/config.json` | Password hash, Drive remote (`gdrive:`), default folder |
| `state/jobs.json` | Transfer history |
| `state/logs/<job>.log` | Per-transfer log (repairs, rclone output) |
| `nginx-drivestream.conf` | Optional public HTTPS site |
| `~/torrserver/` | TorrServer program and its data |

## Everyday commands

```bash
python3 ~/drivestream/app.py set-password       # set or change the password
systemctl --user restart drivestream            # apply a new password
systemctl --user status drivestream torrserver  # are they running?
journalctl --user -u drivestream -f             # live web server log
```

Both services start at boot (user lingering is on).

## Opening the page

**SSH tunnel (works now, nothing public):** on your computer run
`ssh -L 8192:127.0.0.1:8192 ubuntu@139.99.41.68`, then open http://127.0.0.1:8192

**Public HTTPS (optional):** add a DNS A record `dl.fydblock.com → 139.99.41.68`, then:

```bash
sudo cp ~/drivestream/nginx-drivestream.conf /etc/nginx/sites-available/drivestream
sudo ln -s /etc/nginx/sites-available/drivestream /etc/nginx/sites-enabled/drivestream
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d dl.fydblock.com --redirect
```

## Limits

- Google allows about 750 GB of uploads per account per day.
- A transfer that breaks restarts that file from the beginning (Retry button).
- Nothing is seeded back to the swarm.
- Needs a reasonably healthy swarm: pieces are fetched in order, not rarest-first.

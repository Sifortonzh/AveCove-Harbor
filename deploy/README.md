# Linux service deployment

[中文](README-zh.md) · [Project](../README.md)

Use Python 3.12 and the tested `requirements.lock`. Keep releases under
`/opt/avecove-harbor/releases/<commit>`, a `current` symlink, and a separate
virtual environment at `/opt/avecove-harbor/venv`.

Create a dedicated `harbor` system user with no login shell and no sudo.
Install the unit as `/etc/systemd/system/avecove-harbor.service`.
Keep `/etc/avecove-harbor.env` root-owned, mode `0600`; systemd loads it
without granting the application access to the file. Supply a unique Bot
Token, `OWNER_IDS=[123456789]`, `FORWARD_TO=[123456789]`, and your provider
configuration. Set `DEEPSEEK_MODEL=deepseek-flash` when that model is available
in your account. Never run two pollers with the same token.

The service stores data in `/var/lib/avecove-harbor`, starts at boot when
enabled, restarts after a crash, and has a 384 MiB memory ceiling. It opens
no inbound port. The optional web dashboard is a separate service and is
not enabled here.

## Operations

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now avecove-harbor
sudo systemctl status avecove-harbor
sudo journalctl -u avecove-harbor --since '10 minutes ago'
```

Before updating, stop only this service and back up its data and protected
environment file to a root-only location. Install dependencies from the lock,
switch `current` to the reviewed commit, then start and verify `/ping` and a
two-way conversation. Roll back by restoring the previous release,
dependency lock and, if necessary, data backup.

## Recovery safeguards

- Ordinary users' replies and supported attachments reach the private inbox.
- Owner replies support text, photos, documents, video, audio, voice, stickers,
  animations and video notes via Telegram copy operations. Albums are relayed
  as individual messages; edits and quoted reply synchronization are not implemented.
- Reply routes are scoped by owner chat and retained across process restarts
  (latest 10,000 routes). Older routes need a new incoming message.
- Public traffic defaults to 6 messages per user per minute and 30 total;
  excess traffic is silently dropped. Owners bypass ingress quotas.
- AI SDK requests default to at most 120 attempts per rolling hour per
  process, including retries and all providers. This is not a currency budget;
  restarting the process resets it. Cache hits do not consume attempts.
- `AI_MAX_REQUESTS_PER_HOUR`, `PUBLIC_MESSAGES_PER_MINUTE` and
  `PUBLIC_TOTAL_PER_MINUTE` adjust these limits. AI failures or quota exhaustion
  preserve ordinary private-message forwarding with fallback classification.
- Task storage respects `DATA_DIR`; saved reminders are restored after startup
  and use the application's event loop for delivery.
- Weekly/monthly/yearly automatic reports are not implemented by this release.

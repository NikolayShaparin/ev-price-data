# Start the workflows from your own server

GitHub drops many scheduled workflow runs. `trigger_workflows.py` starts them on time through GitHub's API. All times are UTC.

| Workflow | When | Not started if |
|---|---|---|
| `status-fr.yml` | Every 10 minutes, at minute 7, 17, 27, 37, 47 and 57 | A run is active |
| `daily.yml` | 03:17, checked again at 09:17 and 15:17 | A run is active, or today's data is published |
| `amenities.yml` | Checked daily at 01:47, started about once a week | A run is active, or the newest successful run is at most 6.5 days old |

"Today's data" means that `created` in the published `index.json` is later than 21:17 before the last 03:17. A run of `daily.yml` that ended after its first publication counts as well, so it is not started again that day.

`amenities.yml` is weekly: a failed or missed week is tried again the next day.

The `schedule` entries in the workflows still exist as a backup. They can cause an additional, late run.

## Setup

For a Synology NAS, create the token as in step 1 and then follow [Synology NAS](#synology-nas).

You need a server with Docker and the files `trigger_workflows.py` and `compose.yaml` in one folder.

1. **Create a token** on GitHub: Settings → Developer settings → Fine-grained tokens. Select only the repository `ev-price-data` and the permission **Actions: read and write**. Choose an expiry date and write it in your calendar.
2. **Save it** in that folder, in the file `github_token`. Use Bash. This does not put the token into the shell history:

   ```sh
   (umask 077; read -rsp "Token: " t; printf '%s' "$t" > github_token)
   chmod 400 github_token
   ```

3. The container runs as user and group 1000 and must be able to read the file. If `id -u` shows another number, write yours into a file `.env`:

   ```sh
   printf 'TRIGGER_UID=%s\nTRIGGER_GID=%s\n' "$(id -u)" "$(id -g)" > .env
   ```

   If you use `root`, keep the default and run `chown 1000:1000 github_token`.

4. **Test** without starting anything, then start one run:

   ```sh
   docker compose run --rm trigger python /app/trigger_workflows.py --once status-fr --dry-run
   docker compose run --rm trigger python /app/trigger_workflows.py --once status-fr
   ```

   A dry run checks that GitHub accepts the token, but not that it may start workflows. The second command does.

5. **Run it** and read the logs:

   ```sh
   docker compose up -d
   docker compose logs -f
   ```

## Synology NAS

For DSM 7.2 or later, written for a DS1520+. These steps replace steps 2 to 5 of the setup above. The script only connects to the internet from inside, so no port forwarding, reverse proxy or domain is needed.

1. **Install Container Manager** from the Package Center. It contains Docker and creates the shared folder `docker`.
2. **Switch on SSH** for the setup: Control Panel → Terminal & SNMP → Enable SSH service. Do not open its port in your router. Connect from your computer with an account of the group `administrators`:

   ```sh
   ssh YOUR_USER@NAS_ADDRESS
   ```

3. **Get the files**. If your shared folder is on another volume, change `volume1`:

   ```sh
   mkdir -p /volume1/docker/ev-trigger && cd /volume1/docker/ev-trigger
   for f in trigger_workflows.py compose.yaml; do
     curl -fsSLO "https://raw.githubusercontent.com/NikolayShaparin/ev-price-data/main/trigger/$f"
   done
   ```

4. **Save the token and your user number**. Accounts on a Synology do not have the number 1000, so the file `.env` is always needed here. Do this without `sudo`, or the numbers are wrong:

   ```sh
   (umask 077; read -rsp "Token: " t; printf '%s' "$t" > github_token)
   chmod 400 github_token
   printf 'TRIGGER_UID=%s\nTRIGGER_GID=%s\n' "$(id -u)" "$(id -g)" > .env
   ```

5. **Test, then run it**. On DSM, `docker` needs `sudo`, which asks for the password of your account. If `docker` is not found, use `/usr/local/bin/docker`:

   ```sh
   sudo docker compose run --rm trigger python /app/trigger_workflows.py --once status-fr --dry-run
   sudo docker compose run --rm trigger python /app/trigger_workflows.py --once status-fr
   sudo docker compose up -d
   sudo docker compose logs
   ```

   The log must show a line `next check at` for each of the three workflows.
6. **Switch SSH off again** if you do not need it otherwise. The container goes on running. You find it, with its log, in Container Manager under Container.

Settings of the NAS that matter:

- **Power schedule** (Control Panel → Hardware & Power): the NAS must be on at the times in the table above. A check that is missed is not made up for; the next one does the work.
- **Time**: the script uses UTC, whatever time zone the NAS has. The clock must be right, so keep the synchronisation with a time server on (Control Panel → Regional Options → Time).
- **Restart**: the container starts again after a restart of the NAS, but not if you stopped it by hand before.
- **Hibernation**: the script works every 10 minutes, which can keep the disks from sleeping.

To update the script, or to renew the token, connect with SSH again and go to the folder with `cd /volume1/docker/ev-trigger`. For an update, repeat the download of step 3. For a new token, delete the old file with `rm -f github_token` and repeat the first two lines of step 4. Then, in both cases:

```sh
sudo docker compose up -d --force-recreate
```

The way with cron below is not meant for the NAS, because it needs Python 3.13 or later on the system itself.

## Update the script

A server that already runs needs the new `trigger_workflows.py` and then a restart. On a Synology NAS, follow the end of [Synology NAS](#synology-nas) instead.

```sh
docker compose up -d --force-recreate
```

With cron, replace the script, and replace its lines in the crontab with [those below](#without-docker-cron).

## Renew the token

Create a new token as above, then in Bash:

```sh
rm -f github_token
(umask 077; read -rsp "Token: " t; printf '%s' "$t" > github_token)
chmod 400 github_token
docker compose up -d --force-recreate
```

An expired token shows in the logs as `refused with status 401`.

## Without Docker: cron

`--once` checks one workflow and exits: 0 = started or nothing to do, 1 = failed, 2 = wrong configuration, 3 = GitHub refused the request. The times must be UTC (`CRON_TZ=UTC`, if your cron supports it, or a server in UTC).

```cron
CRON_TZ=UTC
7,17,27,37,47,57 * * * *   GITHUB_TOKEN_FILE=/path/github_token python3 /path/trigger_workflows.py --once status-fr
17 3,9,15 * * *   GITHUB_TOKEN_FILE=/path/github_token python3 /path/trigger_workflows.py --once daily
47 1 * * *   GITHUB_TOKEN_FILE=/path/github_token python3 /path/trigger_workflows.py --once amenities
```

This needs Python 3.13 or later. Another repository can be set with `GITHUB_REPOSITORY=owner/name`.

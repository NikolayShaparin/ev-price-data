# Start the workflows from your own server

GitHub drops many scheduled workflow runs. `trigger_workflows.py` starts them on time through GitHub's API. All times are UTC.

| Workflow | When | Not started if |
|---|---|---|
| `status-fr.yml` | Minute 7 and 37 of every hour | A run is active |
| `daily.yml` | 03:17, checked again at 09:17 and 15:17 | A run is active, or today's data is published |
| `amenities.yml` | Checked daily at 01:47, started about once a week | A run is active, or the newest successful run is at most 6.5 days old |

"Today's data" means that `created` in the published `index.json` is later than 21:17 before the last 03:17. A run of `daily.yml` that ended after its first publication counts as well, so it is not started again that day.

`amenities.yml` is weekly: a failed or missed week is tried again the next day.

The `schedule` entries in the workflows still exist as a backup. They can cause an additional, late run.

## Setup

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

## Update the script

A server that already runs needs the new `trigger_workflows.py` and then a restart:

```sh
docker compose up -d --force-recreate
```

With cron, replace the script and add the new line from below.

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
7,37 * * * *   GITHUB_TOKEN_FILE=/path/github_token python3 /path/trigger_workflows.py --once status-fr
17 3,9,15 * * *   GITHUB_TOKEN_FILE=/path/github_token python3 /path/trigger_workflows.py --once daily
47 1 * * *   GITHUB_TOKEN_FILE=/path/github_token python3 /path/trigger_workflows.py --once amenities
```

This needs Python 3.13 or later. Another repository can be set with `GITHUB_REPOSITORY=owner/name`.

# Isolated SHADOW Runbook

This runbook creates only the `agent-poly-shadow` Compose project. It must never be executed from
the old service directory and never uses `docker compose down`, `restart`, or `prune` against an
existing project.

1. Run `uv run python scripts/bootstrap_shadow.py --build-sha <release-sha>` on the trusted local
   machine. For an unattended validation window, set `--policy-valid-hours` explicitly (maximum
   168 hours). Keep `offline_rotation_private_key.pem` local; upload only the other generated
   secret files.
2. Build `linux/amd64` images locally and tag them as
   `agent-poly-backend:<release-sha>` and `agent-poly-frontend:<release-sha>`.
3. Before any remote write, record all existing container IDs, restart counts, health states,
   resource usage, load, available memory, free disk and listening ports. Abort unless production
   is green, available memory is at least 1.5 GiB, load1 is at most 1.5, free disk is at least
   10 GiB, and ports 8820/3820 are free.
4. Upload images and the release to `/opt/agent-poly/releases/<release-sha>`. Do not read or copy
   any existing service environment, volume, database or credential.
   On a Linux host using file-backed Compose secrets, make Postgres initialization secrets
   readable only by the image's Postgres UID (`999`) and application secrets readable only by
   the Agent-Poly UID (`10001`); keep mode `0400`.
5. Validate Compose with `docker compose -p agent-poly-shadow --env-file deploy/.env.shadow -f
   deploy/compose.shadow.yml config --quiet`, then start only this project.
6. After each new service, compare the recorded production IDs, restart counts, health and stats.
   If any production degradation appears, stop only the `agent-poly-shadow` project and report the
   evidence. Never alter swap or restart Docker.
7. Access API/frontend only over an SSH tunnel to remote loopback ports 8820 and 3820.

Remote SHADOW acceptance is functional and isolation evidence only. It is not a profitability,
LIVE readiness, or production deployment claim.

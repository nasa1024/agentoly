# ADR 0002: Isolated SHADOW Deployment

Status: accepted

The first deployment is a separate Compose project named `agent-poly-shadow`. It uses a new
database, network, volumes, images, paths, loopback ports, and secrets. It never mounts the old
repository, Docker socket, production environment, production database, wallet, or CLOB signing
credentials.

The SHADOW adapter exposes no submit, cancel, or heartbeat capability. Enabling LIVE requires a
future, separately approved review and is not implied by local tests or remote SHADOW acceptance.


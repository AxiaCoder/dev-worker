# Running the worker on a server

The worker runs on a Debian server under its own account, `dev-worker`, so that a run that takes in something malicious can harm nothing but its own instance. A systemd timer per instance wakes it every 10 minutes, in a service that sees the disk read-only but its own files, reaches the Internet and, of the local network, only the metrics' collector. Its containers run on a rootless Docker daemon of its own, filtered the same way.

| What | Where | Owner |
|---|---|---|
| The code and its virtual environment | `/opt/dev-worker` | the administrator, read-only to `dev-worker` |
| The `twg` CLI | `/opt/twg/bin` | the administrator, read-only to `dev-worker` |
| The account's home, its Docker images, the instances and their state | `/srv/dev-worker` | `dev-worker` |
| The tokens, the chat webhook | `/etc/dev-worker` | root, mode 600 |
| The units | `deploy/systemd/`, linked into systemd | |
| The address of the metrics' collector | drop-ins in `/etc/systemd/system` | root |

Every command below is run by an administrator account with sudo, called the administrator here, on a Debian 13 with `git`, `curl` and `python3` (3.13).

## Installation

### 1. The account

```sh
sudo useradd --system --user-group --create-home --home-dir /srv/dev-worker --shell /usr/sbin/nologin dev-worker
sudo chmod 700 /srv/dev-worker
sudo -u dev-worker mkdir /srv/dev-worker/instances
```

The account has no password, no login shell and belongs to no other group: it has no sudo, and it is not in the `docker` group, which would let it drive the system's Docker daemon, run as root.

### 2. The tools

[uv](https://docs.astral.sh/uv/), for the administrator:

```sh
curl -LsSf https://astral.sh/uv/install.sh | sh
. "$HOME/.local/bin/env"
```

`gh` 2.57.0 or later: Debian 13 ships 2.46.0, which lacks `gh auth status --active`. Install it from GitHub's own apt repository:

```sh
sudo mkdir -p -m 755 /etc/apt/keyrings
curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg | sudo tee /etc/apt/keyrings/githubcli-archive-keyring.gpg >/dev/null
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" | sudo tee /etc/apt/sources.list.d/github-cli.list >/dev/null
sudo apt-get update && sudo apt-get install gh
```

[Docker Engine](https://docs.docker.com/engine/install/debian/), with its rootless extras, and what a rootless daemon needs:

```sh
sudo apt-get install docker-ce-rootless-extras uidmap slirp4netns
```

The [`twg` CLI](https://developer.atlassian.com/cloud/twg-cli/getting-started/installation/), through which the worker reads and writes Jira, at a pinned version, outside any home: the service hides `/home`.

```sh
sudo install -d -o "$USER" -g "$USER" -m 755 /opt/twg /opt/twg/bin
curl -fsSL https://teamwork-graph.atlassian.com/cli/install -o /tmp/twg-install.sh
bash /tmp/twg-install.sh --install-dir /opt/twg/bin --version 1.3.5 --skip-login --skip-skills -y
rm /tmp/twg-install.sh
```

### 3. The code

```sh
sudo install -d -o "$USER" -g "$USER" -m 755 /opt/dev-worker
git clone https://github.com/AxiaCoder/dev-worker.git /opt/dev-worker
cd /opt/dev-worker
uv sync --frozen --no-dev --compile-bytecode --python /usr/bin/python3.13 --no-python-downloads
```

The environment is built on the system's Python: the service hides `/home`, where uv keeps the Pythons it downloads.

### 4. The rootless Docker daemon

The account gets a range of subordinate ids, here the 65,536 after the last range already given (`/etc/subuid` and `/etc/subgid` show them):

```sh
sudo usermod --add-subuids <first>-<first + 65535> --add-subgids <first>-<first + 65535> dev-worker
```

Then the daemon's unit, started at boot:

```sh
sudo systemctl link /opt/dev-worker/deploy/systemd/dev-worker-docker.service
sudo systemctl enable --now dev-worker-docker.service
```

It is a system unit run as `dev-worker`, not the user unit `dockerd-rootless-setuptool.sh install` would write: a user manager does not apply `IPAddressDeny=`, so the network filter would be ignored there, without a warning. Its socket is `/run/dev-worker-docker/docker.sock`; the wake reaches it through `DOCKER_HOST`.

### 5. The tokens

```sh
sudo install -d -o root -g root -m 755 /etc/dev-worker
sudo install -o root -g root -m 600 /dev/null /etc/dev-worker/dev-worker.env
sudoedit /etc/dev-worker/dev-worker.env
```

One line `NAME=value` for each variable an instance names under `token_env`, `agent_token_env` and `worker_token_env` (see [Adding an instance](../README.md#adding-an-instance)). systemd reads the file and gives the values to the wake in its environment; `dev-worker` cannot read it.

### 6. The chat webhook

Create an incoming webhook of a chat that takes a Slack-style JSON payload (`{"text": ...}`), then:

```sh
sudo install -o root -g root -m 600 /dev/null /etc/dev-worker/chat-webhook.curl
sudoedit /etc/dev-worker/chat-webhook.curl
```

```
url = "<the webhook URL>"
```

The file is a curl config. `dev-worker-failed@.service` reads it as a credential, under a throwaway user: `dev-worker` can neither read it nor see it in a command line.

### 7. The metrics' collector

Both filtered units deny the local network. When the metrics' collector lives there, its address is allowed back by a drop-in on each:

```sh
for unit in dev-worker-docker.service dev-worker-wake@.service; do
  sudo mkdir -p /etc/systemd/system/$unit.d
  printf '[Service]\nIPAddressAllow=<the collector address>\n' | sudo tee /etc/systemd/system/$unit.d/allow.conf >/dev/null
done
sudo systemctl daemon-reload
sudo systemctl restart dev-worker-docker.service
```

The metrics are sent only when `/etc/dev-worker/dev-worker.env` names the collector, and Claude Code sends its own only with the two lines after it as well:

```sh
OTEL_EXPORTER_OTLP_METRICS_ENDPOINT=<the collector's OTLP metrics URL>
OTEL_METRICS_EXPORTER=otlp
OTEL_EXPORTER_OTLP_METRICS_PROTOCOL=http/protobuf
```

Every `OTEL_*` value of that file reaches the containers, where the agent can read it: when a header carries a token, give the collector one that can only write metrics (see [Metrics](../README.md#metrics)).

### 8. An instance

An instance is named with lowercase letters, digits and hyphens. Its file goes in `/srv/dev-worker/instances/<instance>.yaml`, its state directory is created beside it at its first wake.

```sh
sudoedit -u dev-worker /srv/dev-worker/instances/<instance>.yaml
```

### 9. The wake units

```sh
sudo systemctl link /opt/dev-worker/deploy/systemd/dev-worker-wake@.service /opt/dev-worker/deploy/systemd/dev-worker-wake@.timer /opt/dev-worker/deploy/systemd/dev-worker-failed@.service
sudo systemctl enable --now dev-worker-wake@<instance>.timer
```

A first wake, without waiting for the timer:

```sh
sudo systemctl start dev-worker-wake@<instance>.service
```

Adding an instance later is step 8 and step 9's last two lines, once every variable the instance names under `token_env`, `agent_token_env` and `worker_token_env` is in step 5's file: a wake that finds one unset fails. The file is read again at each wake, so nothing needs restarting. The instances share the Docker daemon's memory and tasks bounds, and their wakes can run at the same time: a heavy build of one can get a container of another killed, so raise the bounds as instances are added.

## What the units confine

| | The wake | The Docker daemon and its containers |
|---|---|---|
| Account | `dev-worker` | `dev-worker`, containers mapped to its subordinate ids |
| Disk | read-only, but `/srv/dev-worker`; `/home` hidden | read-only, but `/srv/dev-worker`; `/home` hidden |
| Other daemons | `/run` emptied but the account's Docker socket | — |
| Network | the Internet; denied: loopback, `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10`, link-local, `fc00::/7` and the other reserved ranges | the same, but loopback, which inside a container is the container's own; the host's loopback is closed to containers by slirp4netns |
| Names | Cloudflare's resolvers, mounted over `/etc/resolv.conf` | the same |
| Resources | 2 GB of memory, 256 tasks | 4 GB of memory and 2048 tasks for the daemon and all its containers together, no swap; a drop-in raises them for a heavier build |

One exception is left: the router's own public address, which the Internet reaches too. Seen from inside the local network, some routers answer on it with their own services.

## Reading a wake

```sh
sudo journalctl -u dev-worker-wake@<instance>
systemctl list-timers 'dev-worker-wake@*'
```

A failed wake, exit code 1, posts to the chat, naming the instance and the first command above. A ticket ending `blocked` is not a failure.

## Update

Never automatic: by hand, as the administrator, with no wake running.

```sh
sudo systemctl stop 'dev-worker-wake@*.timer'
systemctl list-units 'dev-worker-wake@*.service' --state=activating
```

Once the list is empty:

```sh
cd /opt/dev-worker
git pull --ff-only
uv sync --frozen --no-dev --compile-bytecode --python /usr/bin/python3.13 --no-python-downloads
sudo systemctl daemon-reload
sudo systemctl start dev-worker-wake@<instance>.timer
```

`daemon-reload` takes in the units the pull may have changed; when the pull adds a unit, its `systemctl link` line is run again before it, and when it changes `dev-worker-docker.service`, the daemon is restarted. The last line is run once per instance.

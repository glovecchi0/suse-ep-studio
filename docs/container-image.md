# Container image

The Studio packaged as a container image, the base for running it on Kubernetes. It is **one more
way to start the same Studio**: the CLI, the web demo and the web UI with GitHub login on your
machine keep working as before, with or without the image.

## What is inside

| Piece | Why |
|---|---|
| SUSE BCI Python 3.14 on SLES 16.1 (`registry.suse.com/bci/python:3.14`) | base: the most recent SUSE base, free to use and redistribute |
| the Studio (`studio`) | the application, from this repository |
| `terraform` (pinned version, SHA-256 checked) | runs harvester-cloud |
| `git` | downloads harvester-cloud from `main` |
| `aws` CLI v2 (pinned version, SHA-256 checked) | the credentials check before every apply/destroy |
| `curl`, `sha512sum`, `awk` | called by harvester-cloud's own scripts during the apply (they download the Harvester disk image) |

It runs as an unprivileged user (uid 10001). All data lives in **`/data`** (database, master key,
encrypted archives, caches): mount a volume there, or everything is lost with the container.

By default it starts `studio web` on all interfaces, port 8080. The Studio allows that **only with the
GitHub login configured**: without the `EP_STUDIO_GITHUB_*` variables it refuses to start, so the demo
can never end up exposed by mistake. The demo stays a thing of your own machine (`studio web`).

The versions of `terraform` and `aws` are at the top of the [Dockerfile](../Dockerfile), each with the
checksum of its download: to upgrade, change both.

## Where it is published

In the GitHub Container Registry of this repository, `ghcr.io/<owner>/suse-ep-studio`, for
`linux/amd64` and `linux/arm64`, by the **Image** pipeline
([`.github/workflows/image.yaml`](../.github/workflows/image.yaml)). It never runs by itself: a new
image exists only when you start it.

1. On GitHub, the repository → **Actions** → **Image** (left) → **Run workflow**.
2. Branch: `main` (the only one it publishes). **Version**: empty, or e.g. `0.2.0`.
3. **Run workflow**. It takes about 10-15 minutes.

| Version field | Image tags |
|---|---|
| empty | `latest` |
| `0.2.0` | `latest` and `0.2.0` |

`latest` is always the last image published. A version is useful as a fixed point to go back to.

Before publishing, the pipeline checks that the tools inside the image work and that it refuses to
start without GitHub login: if a check fails, nothing is published. It uses GitHub's own token: no
secret to create.

**Once, after the first publication:** GitHub creates the package as *private*. To make it public (no
credentials needed to pull it): your profile → **Packages** → `suse-ep-studio` → **Package settings** →
**Change visibility** → **Public**.

## Try it on your machine

Needs a container engine with the `docker` command (e.g. Rancher Desktop with the *dockerd (moby)*
engine). From the repository:

```bash
docker build -t suse-ep-studio .
```

The first build takes a few minutes (it downloads Terraform and the AWS CLI).

### Web UI with GitHub login

Same OAuth App and same three variables as [github-login.md](github-login.md), set in the shell as
explained there. `-e NAME` without a value passes the variable from your shell, so the secret is never
written in the command:

```bash
docker run --rm -p 127.0.0.1:8080:8080 -v studio-data:/data -e EP_STUDIO_GITHUB_ORG -e EP_STUDIO_GITHUB_CLIENT_ID -e EP_STUDIO_GITHUB_CLIENT_SECRET suse-ep-studio
```

Open `http://127.0.0.1:8080` and log in as usual. Notes:

- `-p 127.0.0.1:8080:8080` publishes the port **only on your machine**, and keeps the address that
  the OAuth App's callback expects.
- The Studio prints a warning about listening without HTTPS: expected here, it is behind your
  machine's localhost. On Kubernetes the HTTPS comes from the ingress.
- `studio-data` is a Docker volume: the container's own data, separate from `~/.ep-studio`. Labs and
  credentials of your local Studio are not visible there, and vice versa.

### CLI inside the image

Any `studio` command works by putting it after the image name, on the same volume:

```bash
docker run --rm -v studio-data:/data suse-ep-studio list
```

### Clean up

```bash
docker volume rm studio-data
```

Only when no lab created there is still running on AWS: the volume holds the only copy of their
Terraform state (see [storage-lifecycle.md](storage-lifecycle.md)).

### If something does not work locally

| What you see | Likely cause |
|---|---|
| `curl: (60) ... certificate is not yet valid` during the build | the clock of Rancher Desktop's VM is behind (it happens after the Mac sleeps). Restart Rancher Desktop, or align it: `rdctl shell sudo date -u -s "@$(date +%s)"` |
| `127.0.0.1:8080` does not answer, while `docker exec <container> curl -s http://127.0.0.1:8080/login` does | Rancher Desktop is not forwarding ports to your Mac (even for other images): restart it (*File* → *Quit*, then open it again) |
| `error: refusing to listen on 0.0.0.0` | the three `EP_STUDIO_GITHUB_*` variables are not set in the shell where you ran `docker run`: the image never runs the demo |

## Good to know for Kubernetes

The full install is in [kubernetes.md](kubernetes.md).

- `/data` needs a persistent volume. During an apply harvester-cloud downloads the Harvester disk
  image (about 500 MB) into the lab's folder, then deletes it: count about 1 GB free per lab being
  created at the same time.
- The firewall of a lab allows SSH and kubectl only from the public IP of whoever runs Terraform (on
  the cluster, the cluster's outgoing IP) plus the **Allowed IPs** chosen in Create (see
  [Lab firewall](../README.md#lab-firewall-allowed-ips)).

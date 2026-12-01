# SUSE EP Studio container image: the Studio plus the tools it runs (terraform, git, aws) and the ones
# harvester-cloud's local-exec provisioners call (curl, sha512sum, awk).
#
# Build:  docker build -t suse-ep-studio .
# Published to ghcr.io by the Image pipeline, started by hand (.github/workflows/image.yaml).
# Usage: docs/container-image.md.
#
# Versions are pinned with their SHA-256: to upgrade, change the version and the two checksums
# (terraform: the SHA256SUMS file of the release; aws: `shasum -a 256` of the downloaded zip).

ARG PYTHON_IMAGE=registry.suse.com/bci/python:3.14

# --- build stage: download and verify the tools, install the Studio in a virtualenv ---------------
FROM ${PYTHON_IMAGE} AS build

ARG TARGETARCH
ARG TERRAFORM_VERSION=1.17.1
ARG TERRAFORM_SHA256_AMD64=4638628058e71a55212b1c563712eac03b902128f40740f3dc8174df12135061
ARG TERRAFORM_SHA256_ARM64=988e950a1c23058093b0e66ab2d5fb53fc18345ecfbd5871acf51dbac9325edd
ARG AWSCLI_VERSION=2.42.7
ARG AWSCLI_SHA256_AMD64=cee18910517b04198a454cc23c52c17181974f90f22a04b02b7d01d7935227ec
ARG AWSCLI_SHA256_ARM64=6258377c4517a9c8faee3df3402f3b7573288576be32676cebf84faa6720dc73

RUN zypper --non-interactive install --no-recommends curl unzip && zypper clean --all

WORKDIR /tmp/download
RUN set -eu; \
    case "${TARGETARCH:-amd64}" in \
      amd64) tf_arch=amd64; tf_sum="$TERRAFORM_SHA256_AMD64"; aws_arch=x86_64;  aws_sum="$AWSCLI_SHA256_AMD64" ;; \
      arm64) tf_arch=arm64; tf_sum="$TERRAFORM_SHA256_ARM64"; aws_arch=aarch64; aws_sum="$AWSCLI_SHA256_ARM64" ;; \
      *) echo "unsupported architecture: $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o terraform.zip "https://releases.hashicorp.com/terraform/${TERRAFORM_VERSION}/terraform_${TERRAFORM_VERSION}_linux_${tf_arch}.zip"; \
    echo "$tf_sum  terraform.zip" | sha256sum -c -; \
    mkdir -p /opt/bin; unzip -q terraform.zip terraform -d /opt/bin; \
    curl -fsSL -o awscli.zip "https://awscli.amazonaws.com/awscli-exe-linux-${aws_arch}-${AWSCLI_VERSION}.zip"; \
    echo "$aws_sum  awscli.zip" | sha256sum -c -; \
    unzip -q awscli.zip; ./aws/install --install-dir /opt/aws-cli --bin-dir /opt/bin; \
    cd /; rm -rf /tmp/download

WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN python3 -m venv /opt/studio && /opt/studio/bin/pip install --no-cache-dir --quiet .

# --- final image ---------------------------------------------------------------------------------
FROM ${PYTHON_IMAGE}

RUN zypper --non-interactive install --no-recommends git-core curl gawk tar gzip shadow \
    && zypper clean --all \
    && useradd --system --uid 10001 --user-group --home-dir /data --create-home --shell /bin/false studio

COPY --from=build /opt/studio /opt/studio
COPY --from=build /opt/aws-cli /opt/aws-cli
COPY --from=build /opt/bin/ /usr/local/bin/
COPY LICENSE /usr/share/licenses/suse-ep-studio/LICENSE

# All Studio data (database, master key, encrypted archives, caches) lives in /data: mount a volume
# there, or everything is lost with the container.
ENV PATH=/opt/studio/bin:$PATH \
    EP_STUDIO_HOME=/data \
    HOME=/data \
    PYTHONUNBUFFERED=1

USER 10001:10001
WORKDIR /data
EXPOSE 8080

# Listens on all interfaces, which the Studio allows only with the GitHub login configured
# (EP_STUDIO_GITHUB_*): without it, it refuses to start, so the demo can never run here by mistake.
ENTRYPOINT ["studio"]
CMD ["web", "--host", "0.0.0.0", "--port", "8080"]

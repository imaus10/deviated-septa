#!/usr/bin/env bash
set -euo pipefail
umask 022

SHA=""
TARBALL=""
GTFS_ZIP=""
FRESHNESS=""
DEPLOY_PUBLIC_KEY=""
ENV_FILE_SRC=""
PREPARE_HOST=0
ENABLE=0
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SYSTEMD_SRC="$SCRIPT_DIR/systemd"
BIN_SRC="$SCRIPT_DIR/bin"
SSH_SRC="$SCRIPT_DIR/ssh"
SUDOERS_SRC="$SCRIPT_DIR/sudoers"
LOGROTATE_SRC="$SCRIPT_DIR/logrotate"

usage() {
  cat <<'EOF'
Usage: bootstrap.sh --prepare-host [--deploy-public-key PATH]
                    [--gtfs-zip PATH] [--freshness PATH]
       bootstrap.sh --sha SHA [--tarball PATH] [--gtfs-zip PATH]
                    [--freshness PATH] [--deploy-public-key PATH]
                    [--env-file PATH] [--enable]

Provision a fresh Ubuntu 24.04 x86_64 host for the Deviated SEPTA poller/archiver.

Options:
  --prepare-host            Host prep only: no release, env, or timer activation
  --sha SHA                 Git SHA used for /opt/septa/releases/<sha>
  --tarball PATH            Release tarball to extract if the release is absent
  --gtfs-zip PATH           Optional latest.zip to copy into /var/lib/septa/data
  --freshness PATH          Optional freshness.txt to copy into /var/lib/septa/data
  --deploy-public-key PATH  Public key for the restricted deploy user
  --env-file PATH           Install file as /etc/septa/septa.env (mode 0600)
  --enable                  Enable and start the poller and archiver timers
  -h, --help                Show this help

The script expects its sibling systemd/, bin/, sudoers/, logrotate/, and ssh/ directories.
SSH hardening preserves root key-only access and adds the restricted deploy key.
It does not copy static.db or restore state. --prepare-host leaves the env to CI
and installs the timers without enabling them.
EOF
}

die() {
  echo "error: $*" >&2
  exit 1
}

warn() {
  echo "warning: $*" >&2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --sha)
      [[ $# -ge 2 ]] || die "--sha requires a value"
      SHA="$2"
      shift 2
      ;;
    --tarball)
      [[ $# -ge 2 ]] || die "--tarball requires a value"
      TARBALL="$2"
      shift 2
      ;;
    --gtfs-zip)
      [[ $# -ge 2 ]] || die "--gtfs-zip requires a value"
      GTFS_ZIP="$2"
      shift 2
      ;;
    --freshness)
      [[ $# -ge 2 ]] || die "--freshness requires a value"
      FRESHNESS="$2"
      shift 2
      ;;
    --deploy-public-key)
      [[ $# -ge 2 ]] || die "--deploy-public-key requires a value"
      DEPLOY_PUBLIC_KEY="$2"
      shift 2
      ;;
    --env-file)
      [[ $# -ge 2 ]] || die "--env-file requires a value"
      ENV_FILE_SRC="$2"
      shift 2
      ;;
    --prepare-host)
      PREPARE_HOST=1
      shift
      ;;
    --enable)
      ENABLE=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "unknown argument: $1"
      ;;
  esac
done

if [[ "$PREPARE_HOST" -eq 1 && "$ENABLE" -eq 1 ]]; then
  die "--prepare-host cannot be combined with --enable"
fi
if [[ "$PREPARE_HOST" -eq 0 ]]; then
  [[ -n "$SHA" ]] || die "--sha is required unless --prepare-host is passed"
fi
if [[ -n "$SHA" ]]; then
  [[ "$SHA" =~ ^[0-9a-f]{7,40}$ ]] || die "--sha must be a 7-40 character lowercase hex SHA"
fi
[[ $EUID -eq 0 ]] || die "run as root"
[[ -f /etc/os-release ]] || die "missing /etc/os-release"
. /etc/os-release
[[ "${ID:-}" == "ubuntu" ]] || die "expected Ubuntu, found ${ID:-unknown}"
[[ "${VERSION_ID:-}" == "24.04" ]] || die "expected Ubuntu 24.04, found ${VERSION_ID:-unknown}"
[[ "$(uname -m)" == "x86_64" ]] || die "expected x86_64, found $(uname -m)"
if [[ -n "$(swapon --show --noheadings 2>/dev/null)" ]]; then
  die "swap is active; disable it before running bootstrap.sh"
fi

RELEASES_DIR=/opt/septa/releases
RELEASE_DIR=""
if [[ -n "$SHA" ]]; then
  RELEASE_DIR="$RELEASES_DIR/$SHA"
fi
CURRENT_LINK=/opt/septa/current
CODE_DIR=""
if [[ -n "$RELEASE_DIR" ]]; then
  CODE_DIR="$RELEASE_DIR/ingestion"
fi
DATA_DIR=/var/lib/septa/data
STATE_DIR=/var/lib/septa/state
ENV_FILE=/etc/septa/septa.env
LOG_DIR=/var/log/septa
SERVICE_DIR=/etc/systemd/system

if [[ -n "$TARBALL" ]]; then
  [[ -f "$TARBALL" ]] || die "tarball not found: $TARBALL"
fi
if [[ "$PREPARE_HOST" -eq 0 ]]; then
  if [[ -z "$RELEASE_DIR" ]]; then
    die "--sha is required unless --prepare-host is passed"
  fi
  if [[ -z "$TARBALL" && ! -f "$CODE_DIR/pyproject.toml" ]]; then
    die "release $SHA is not present; pass --tarball"
  fi
fi
[[ -z "$GTFS_ZIP" || -f "$GTFS_ZIP" ]] || die "GTFS zip not found: $GTFS_ZIP"
[[ -z "$FRESHNESS" || -f "$FRESHNESS" ]] || die "freshness file not found: $FRESHNESS"
if [[ -n "$DEPLOY_PUBLIC_KEY" ]]; then
  [[ -f "$DEPLOY_PUBLIC_KEY" ]] || die "deploy public key not found: $DEPLOY_PUBLIC_KEY"
fi
if [[ -n "$ENV_FILE_SRC" ]]; then
  [[ -f "$ENV_FILE_SRC" ]] || die "env file not found: $ENV_FILE_SRC"
fi

SYSTEMD_UNITS=(
  septa-poller.service
  septa-poller.timer
  septa-archiver.service
  septa-archiver.timer
  septa-notify@.service
)
for unit in "${SYSTEMD_UNITS[@]}"; do
  [[ -f "$SYSTEMD_SRC/$unit" ]] || die "missing systemd unit: $SYSTEMD_SRC/$unit"
done

STATIC_FILES=(
  "$BIN_SRC/septa-deploy"
  "$BIN_SRC/septa-deploy-wrapper"
  "$BIN_SRC/septa-configure-env"
  "$BIN_SRC/septa-activate"
  "$SUDOERS_SRC/septa-deploy"
  "$SSH_SRC/99-septa-hardening.conf"
  "$LOGROTATE_SRC/septa"
)
for file in "${STATIC_FILES[@]}"; do
  [[ -f "$file" ]] || die "missing bootstrap file: $file"
done

echo "Installing system packages..."
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  git curl ca-certificates sqlite3 time build-essential sudo unzip

if ! command -v aws >/dev/null 2>&1; then
  echo "Installing AWS CLI v2..."
  aws_tmp="$(mktemp -d)"
  trap 'rm -rf -- "$aws_tmp"' EXIT
  curl -fsSL https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip \
    -o "$aws_tmp/awscliv2.zip"
  unzip -q "$aws_tmp/awscliv2.zip" -d "$aws_tmp"
  "$aws_tmp/aws/install" --update
fi
command -v aws >/dev/null 2>&1 || die "AWS CLI installation failed"

if ! command -v uv >/dev/null 2>&1; then
  echo "Installing uv..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
export PATH="/root/.local/bin:$PATH"
command -v uv >/dev/null 2>&1 || die "uv installation failed"
uv python install 3.12

install -d -m 0755 "$RELEASES_DIR" "$DATA_DIR" "$STATE_DIR" "$LOG_DIR" /etc/septa

if [[ "$PREPARE_HOST" -eq 0 ]]; then
  if [[ -n "$TARBALL" && ! -f "$CODE_DIR/pyproject.toml" ]]; then
    echo "Extracting $TARBALL..."
    install -d -m 0755 "$RELEASE_DIR"
    tar -xf "$TARBALL" -C "$RELEASE_DIR"
  fi
  [[ -f "$CODE_DIR/pyproject.toml" ]] || die "release $SHA missing ingestion/pyproject.toml"
  [[ -f "$CODE_DIR/uv.lock" ]] || die "release $SHA missing ingestion/uv.lock"

  if [[ -e "$CURRENT_LINK" && ! -L "$CURRENT_LINK" ]]; then
    die "$CURRENT_LINK exists and is not a symlink"
  fi
  ln -sfn "$RELEASE_DIR" "$CURRENT_LINK"

  echo "Syncing Python dependencies..."
  (cd "$CODE_DIR" && uv sync --frozen)
  [[ -x "$CODE_DIR/.venv/bin/python" ]] || die "venv python missing after uv sync"
fi

if [[ -n "$ENV_FILE_SRC" ]]; then
  if [[ "$ENV_FILE_SRC" -ef "$ENV_FILE" ]]; then
    chmod 0600 "$ENV_FILE"
  else
    install -m 0600 "$ENV_FILE_SRC" "$ENV_FILE"
  fi
elif [[ -e "$ENV_FILE" ]]; then
  chmod 0600 "$ENV_FILE"
elif [[ "$PREPARE_HOST" -eq 0 ]]; then
  install -m 0600 /dev/null "$ENV_FILE"
  warn "created empty $ENV_FILE; fill S3_* vars before restore/start"
fi
if [[ -e "$ENV_FILE" ]] && ! grep -q '^S3_BUCKET=' "$ENV_FILE"; then
  warn "$ENV_FILE does not define S3_BUCKET"
fi

if [[ -n "$GTFS_ZIP" ]]; then
  install -m 0644 "$GTFS_ZIP" "$DATA_DIR/latest.zip"
fi
if [[ -n "$FRESHNESS" ]]; then
  install -m 0644 "$FRESHNESS" "$DATA_DIR/freshness.txt"
fi

install -m 0644 \
  "$SYSTEMD_SRC/septa-poller.service" \
  "$SYSTEMD_SRC/septa-poller.timer" \
  "$SYSTEMD_SRC/septa-archiver.service" \
  "$SYSTEMD_SRC/septa-archiver.timer" \
  "$SYSTEMD_SRC/septa-notify@.service" \
  "$SERVICE_DIR/"
install -m 0644 "$LOGROTATE_SRC/septa" /etc/logrotate.d/septa
systemctl daemon-reload

DEPLOY_USER=deploy
DEPLOY_HOME=/home/deploy
if ! id -u "$DEPLOY_USER" >/dev/null 2>&1; then
  useradd --create-home --home-dir "$DEPLOY_HOME" --shell /bin/bash \
    --user-group "$DEPLOY_USER"
  passwd -l "$DEPLOY_USER" >/dev/null
else
  usermod --shell /bin/bash "$DEPLOY_USER"
fi

install -m 0755 "$BIN_SRC/septa-deploy" /usr/local/sbin/septa-deploy
install -m 0755 "$BIN_SRC/septa-deploy-wrapper" /usr/local/sbin/septa-deploy-wrapper
install -m 0755 "$BIN_SRC/septa-configure-env" /usr/local/sbin/septa-configure-env
install -m 0755 "$BIN_SRC/septa-activate" /usr/local/sbin/septa-activate
install -d -m 0755 /etc/sudoers.d
install -m 0440 "$SUDOERS_SRC/septa-deploy" /etc/sudoers.d/septa-deploy
visudo -cf /etc/sudoers.d/septa-deploy >/dev/null

if [[ -n "$DEPLOY_PUBLIC_KEY" ]]; then
  ssh-keygen -l -f "$DEPLOY_PUBLIC_KEY" >/dev/null
  install -d -m 0700 -o "$DEPLOY_USER" -g "$DEPLOY_USER" "$DEPLOY_HOME/.ssh"
  install -m 0600 -o "$DEPLOY_USER" -g "$DEPLOY_USER" /dev/null "$DEPLOY_HOME/.ssh/authorized_keys"
  key="$(head -n 1 "$DEPLOY_PUBLIC_KEY")"
  printf 'command="/usr/local/sbin/septa-deploy-wrapper",no-pty,no-port-forwarding,no-agent-forwarding,no-user-rc %s\n' "$key" > "$DEPLOY_HOME/.ssh/authorized_keys"
  chown "$DEPLOY_USER:$DEPLOY_USER" "$DEPLOY_HOME/.ssh/authorized_keys"
  chmod 0600 "$DEPLOY_HOME/.ssh/authorized_keys"

  install -d -m 0755 /etc/ssh/sshd_config.d
  install -m 0644 "$SSH_SRC/99-septa-hardening.conf" /etc/ssh/sshd_config.d/99-septa-hardening.conf
  sshd -t
  systemctl reload ssh
else
  warn "no --deploy-public-key; skipping authorized_keys and SSH hardening"
fi

if [[ "$ENABLE" -eq 1 ]]; then
  [[ -r "$ENV_FILE" ]] || die "--enable requires $ENV_FILE"
  grep -q '^S3_BUCKET=' "$ENV_FILE" || die "--enable requires S3_BUCKET in $ENV_FILE"
  grep -q '^S3_ACCESS_KEY_ID=' "$ENV_FILE" || die "--enable requires S3_ACCESS_KEY_ID in $ENV_FILE"
  grep -q '^S3_SECRET_ACCESS_KEY=' "$ENV_FILE" || die "--enable requires S3_SECRET_ACCESS_KEY in $ENV_FILE"
  if grep -q '^S3_BUCKET=.*-prod$' "$ENV_FILE"; then
    grep -q '^SNS_TOPIC_ARN=' "$ENV_FILE" || die "--enable requires SNS_TOPIC_ARN for prod in $ENV_FILE"
  fi
  systemctl enable --now septa-poller.timer septa-archiver.timer
  echo "Timers enabled. State must be populated before this is representative."
else
  echo "Timers installed but not enabled."
fi

if [[ "$PREPARE_HOST" -eq 1 ]]; then
  cat <<EOF

Host preparation complete.
Release: not installed (CI deploys the first release)
Current: $CURRENT_LINK (not installed)
Env:     $ENV_FILE (CI writes this with \`configure-env\`)
Data:    $DATA_DIR

Next:
  1. From CI, pipe the S3 env to \`configure-env\`, then run \`deploy <sha>\`.
  2. For manual fallback, install the release/env, then run \`configure-env\`.
  3. Timers are installed but not enabled; run \`activate\` after cutover state
     and one manual poll + archiver pass are verified.
  4. Root SSH stays key-only; the deploy key runs \`deploy <sha>\`,
     \`configure-env\`, and \`activate\`.
EOF
else
  cat <<EOF

Bootstrap complete.
Release: $RELEASE_DIR
Current: $CURRENT_LINK
Env:     $ENV_FILE (mode 0600)
Data:    $DATA_DIR

Next:
  1. Ensure $ENV_FILE has the intended S3_* credentials and S3_BUCKET, or
     replace it via \`configure-env\`.
  2. Manual commands must load the env and use the state/data paths:
       set -a; . $ENV_FILE; set +a
       export SEPTA_DATA_DIR=$DATA_DIR SEPTA_STATE_DIR=$STATE_DIR
       cd $CURRENT_LINK/ingestion
       .venv/bin/python -m poller
  3. Pilot/dev only: run restore_state against dev credentials.
  4. Production cutover: stop the Pi, copy its snapshot, and do NOT run
     restore_state. Verify the snapshot, run one manual poll and one
     \`.venv/bin/python -m archiver\`, then run \`activate\`.
  5. Root SSH stays key-only; the deploy key runs \`deploy <sha>\`,
     \`configure-env\`, and \`activate\`.
EOF
fi

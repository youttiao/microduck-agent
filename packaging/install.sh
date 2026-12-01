#!/bin/sh
# Install the MicroDuck policy agent on a robot.
#
#     curl -fsSL https://microduck.20231114.xyz/agent/install.sh | sh
#
# What this does:
#   * checks that python3 and robotctl are there;
#   * downloads the agent, checks it against a published SHA256, and unpacks it
#     into /opt/microduck-agent;
#   * installs a systemd unit and starts it.
#
# What this does NOT do — and will not, under any flag:
#   * it does not touch /etc/robot/robotd.toml. That file is the daemon's base
#     layer; a bad value in it makes the daemon exit and systemd crash-loop it.
#   * it does not arm anything, and it does not open a port. The agent dials
#     out to the website; nothing on the robot listens.
#
# About /var/lib/robot/robotd.toml, the OWNER layer:
#   The agent may write two keys to it — policy.allow_community and
#   policy.ground_pick_period — and only when a policy needs them. The
#   install itself writes nothing there. If you would rather it never did,
#   configure it with `--no-allow-config-writes` and the agent will print the
#   step for you to do by hand instead.
#
# Flags:
#   --dry-run        print every step, change nothing
#   --server URL     where to get the agent (default: the site below)
#   --prefix DIR     where to install it (default: /opt/microduck-agent)
#   --no-start       install it but do not start the service
#   --uninstall      remove it again
#
# POSIX shell only. No bashisms.

set -eu

SITE="${SITE:-https://microduck.20231114.xyz}"
PREFIX="${PREFIX:-/opt/microduck-agent}"
VERSION="${VERSION:-1.0.0}"
UNIT_NAME="microduck-agent"
ROBOT_GROUP="robot"
STATE_DIR="/var/lib/microduck-agent"
CONFIG_DIR="/etc/microduck-agent"
DRY_RUN=0
DO_START=1
UNINSTALL=0

log()  { printf '%s\n' "$*"; }
step() { printf '\n  → %s\n' "$*"; }
run()  {
	if [ "$DRY_RUN" -eq 1 ]; then
		printf '    (dry run) %s\n' "$*"
	else
		"$@"
	fi
}
die() { printf '\nerror: %s\n' "$*" >&2; exit 1; }

need_root() {
	if [ "$(id -u)" -ne 0 ]; then
		if [ "$DRY_RUN" -eq 1 ]; then
			log "    (dry run) this would need to run as root"
			return 0
		fi
		die "this has to run as root: it installs a systemd unit."
	fi
}

while [ $# -gt 0 ]; do
	case "$1" in
		--dry-run)   DRY_RUN=1 ;;
		--no-start)  DO_START=0 ;;
		--uninstall) UNINSTALL=1 ;;
		--server)    SITE="$2"; shift ;;
		--prefix)    PREFIX="$2"; shift ;;
		--version)   VERSION="$2"; shift ;;
		-h|--help)   sed -n '2,32p' "$0"; exit 0 ;;
		*)           die "unknown flag: $1" ;;
	esac
	shift
done

# ── uninstall ────────────────────────────────────────────────────────────────

if [ "$UNINSTALL" -eq 1 ]; then
	need_root
	log "Removing the MicroDuck policy agent."
	step "stopping the service"
	run systemctl disable --now "$UNIT_NAME.service" || true
	step "removing the systemd unit"
	run rm -f "/etc/systemd/system/$UNIT_NAME.service"
	run systemctl daemon-reload
	step "removing the program and the state"
	run rm -rf "$PREFIX"
	run rm -rf "$STATE_DIR"
	log ""
	log "Left alone on purpose: $CONFIG_DIR (your token), and every robotd.toml."
	log "Delete $CONFIG_DIR by hand if you want the token gone too."
	exit 0
fi

# ── checks ───────────────────────────────────────────────────────────────────

log "MicroDuck policy agent $VERSION"

need_root
step "checking what this robot has"
if ! command -v python3 >/dev/null 2>&1; then
	if [ "$DRY_RUN" -eq 1 ]; then
		log "    (dry run) would need python3 — not found on this machine"
	else
		die "no python3 on this robot. The agent needs it (3.8 or newer); nothing else is required."
	fi
else
	PY_VERSION="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
	log "    python3 $PY_VERSION"
fi

if ! command -v robotctl >/dev/null 2>&1 && [ ! -x /opt/robot/daemon/current/bin/robotctl ]; then
	if [ "$DRY_RUN" -eq 1 ]; then
		log "    (dry run) would need robotctl — not found on this machine"
	else
		die "no robotctl on this robot. Is the daemon release installed?"
	fi
else
	log "    robotctl: $(command -v robotctl || echo /opt/robot/daemon/current/bin/robotctl)"
fi

if ! getent group "$ROBOT_GROUP" >/dev/null 2>&1; then
	if [ "$DRY_RUN" -eq 1 ]; then
		log "    (dry run) would need the '$ROBOT_GROUP' group — not found on this machine"
	else
		die "no '$ROBOT_GROUP' group on this robot. The agent needs it to open the daemon's socket."
	fi
else
	log "    group $ROBOT_GROUP: yes"
fi

# ── download and verify ──────────────────────────────────────────────────────

TARBALL="microduck-agent-$VERSION.tar.gz"
BASE="$SITE/agent"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

step "downloading $TARBALL"
if [ "$DRY_RUN" -eq 1 ]; then
	log "    (dry run) would fetch $BASE/$TARBALL"
	log "    (dry run) would fetch $BASE/$TARBALL.sha256 and check the two against"
	log "               each other, and refuse to install anything that does not match"
else
	if ! curl -fsSL "$BASE/$TARBALL" -o "$TMP/$TARBALL"; then
		die "could not download $BASE/$TARBALL"
	fi
	if ! curl -fsSL "$BASE/$TARBALL.sha256" -o "$TMP/$TARBALL.sha256"; then
		die "could not download the checksum for $TARBALL"
	fi
	log "    $(wc -c < "$TMP/$TARBALL") bytes"

	step "checking the checksum"
	if command -v sha256sum >/dev/null 2>&1; then
		(cd "$TMP" && sha256sum -c "$TARBALL.sha256") || die "the download does not match its checksum."
	elif command -v shasum >/dev/null 2>&1; then
		EXPECTED="$(awk '{print $1}' "$TMP/$TARBALL.sha256")"
		ACTUAL="$(shasum -a 256 "$TMP/$TARBALL" | awk '{print $1}')"
		[ "$EXPECTED" = "$ACTUAL" ] || die "the download does not match its checksum."
	else
		die "no sha256sum or shasum on this robot, so the download cannot be checked. Refusing to install it unverified."
	fi
	log "    ok"
fi

# ── install ──────────────────────────────────────────────────────────────────

step "unpacking into $PREFIX"
run mkdir -p "$PREFIX"
run tar -xzf "$TMP/$TARBALL" -C "$PREFIX"

step "creating the state and config directories"
# The service runs as root with the `robot` group, which is upstream's own
# profile for a daemon that has to talk to the other daemons: `robotd`,
# `configd` and `updaterd` all run as `User=root` `Group=robot`. The agent
# cannot be an unprivileged user, because fetching a policy from the Hub is a
# mutating call that only uid 0 may make.
run mkdir -p "$STATE_DIR" "$CONFIG_DIR"
run chown root:"$ROBOT_GROUP" "$STATE_DIR"
run chmod 750 "$STATE_DIR"
run chown root:"$ROBOT_GROUP" "$CONFIG_DIR"
run chmod 750 "$CONFIG_DIR"

step "installing the systemd unit"
run cp "$PREFIX/packaging/$UNIT_NAME.service" "/etc/systemd/system/$UNIT_NAME.service"
run systemctl daemon-reload
run systemctl enable "$UNIT_NAME.service"

if [ "$DO_START" -eq 1 ]; then
	step "starting the service"
	run systemctl restart "$UNIT_NAME.service"
fi

# ── what happens next ────────────────────────────────────────────────────────

cat <<'DONE'

  The agent is installed. It has nothing to talk to yet — it needs the token
  the website gave you.

  1. On the website, open your duck and copy its token.

  2. On THIS robot:

       sudo microduck-agent configure \
         --server-url https://microduck.20231114.xyz \
         --token <the-token> \
         --robot-id <the-id> \
         --robot-name "<a name>"

  3. Check everything is in place:

       sudo microduck-agent doctor

  The doctor will tell you if the robot still refuses community policies. It
  may well: the daemon trusts only the `pollen-robotics` org by default, and
  every policy we publish is somebody else's repo.

  The agent can turn that on itself — it writes one key, policy.allow_community,
  into the robot's OWNER layer (/var/lib/robot/robotd.toml) and checks that
  the daemon took it. If you would rather do it by hand, either pass
  `--no-allow-config-writes` to `configure`, or:

       sudo microduck-agent config --key policy.allow_community --value true

  Either way, `robotctl configure` also works — it is a terminal UI, so it
  needs a terminal.

  Nothing on this robot is listening on a new port. The agent dials out to the
  website; the website cannot reach in.
DONE

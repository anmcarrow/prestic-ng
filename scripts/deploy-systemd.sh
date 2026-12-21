#!/usr/bin/env bash
set -euo pipefail

readonly PREFIX=/opt/prestic
readonly CONFIG_DIR=/etc/prestic
readonly CONFIG_FILE=/etc/prestic/config.ini
readonly STATE_DIR=/var/lib/prestic
readonly UNIT_FILE=/etc/systemd/system/prestic.service
readonly MARKER=/opt/prestic/.managed-by-prestic-deploy-systemd
readonly SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

usage() {
    cat <<'EOF'
Usage:
  deploy-systemd.sh install --version VERSION --config FILE [options]
  deploy-systemd.sh upgrade --version VERSION [options]
  deploy-systemd.sh status [--dry-run]
  deploy-systemd.sh remove [--yes | --dry-run]

Options:
  --wheel PATH    Install a local wheel whose package version matches --version
  --python PATH   Python 3.12+ executable (default: python3.12)
  --user NAME     Dedicated service account (default: prestic)
  --yes           Apply changes without prompting
  --dry-run       Print planned actions without changing the system
  -h, --help      Show this help

Install requires an existing configuration file. Existing configuration and
state are never overwritten or removed. Python and Restic must be installed
separately; this script does not change system packages.
EOF
}

fail() {
    printf 'Error: %s\n' "$*" >&2
    exit 1
}

ACTION=${1:-}
[[ -n "$ACTION" ]] || { usage >&2; exit 2; }
shift
case "$ACTION" in
    install|upgrade|status|remove) ;;
    -h|--help) usage; exit 0 ;;
    *) fail "unknown action: $ACTION" ;;
esac

PACKAGE_VERSION=
CONFIG_SOURCE=
WHEEL=
PYTHON=python3.12
SERVICE_USER=prestic
USER_SET=0
YES=0
DRY_RUN=0
UNIT_INSTALLED=0
while (($#)); do
    case "$1" in
        --version)
            (($# >= 2)) || fail "--version requires a value"
            PACKAGE_VERSION=$2
            shift 2
            ;;
        --config)
            (($# >= 2)) || fail "--config requires a path"
            CONFIG_SOURCE=$2
            shift 2
            ;;
        --wheel)
            (($# >= 2)) || fail "--wheel requires a path"
            WHEEL=$2
            shift 2
            ;;
        --python)
            (($# >= 2)) || fail "--python requires a path or command"
            PYTHON=$2
            shift 2
            ;;
        --user)
            (($# >= 2)) || fail "--user requires a name"
            SERVICE_USER=$2
            USER_SET=1
            shift 2
            ;;
        --yes) YES=1; shift ;;
        --dry-run) DRY_RUN=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) fail "unknown option: $1" ;;
    esac
done

[[ "$SERVICE_USER" =~ ^[a-z_][a-z0-9_-]*\$?$ ]] || fail "invalid service user name"
if [[ "$ACTION" == install || "$ACTION" == upgrade ]]; then
    [[ "$PACKAGE_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+([a-zA-Z0-9.+-]*)?$ ]] ||
        fail "provide a fixed version such as 0.1.2"
else
    [[ -z "$PACKAGE_VERSION" && -z "$CONFIG_SOURCE" && -z "$WHEEL" ]] ||
        fail "--version, --config, and --wheel are only valid for install or upgrade"
fi
if [[ "$ACTION" == install ]]; then
    [[ -n "$CONFIG_SOURCE" ]] || fail "install requires --config FILE"
elif [[ -n "$CONFIG_SOURCE" ]]; then
    fail "--config is only valid for install"
fi
if [[ -n "$WHEEL" ]]; then
    [[ "$ACTION" == install || "$ACTION" == upgrade ]] ||
        fail "--wheel is only valid for install or upgrade"
    [[ "$WHEEL" == *.whl ]] || fail "--wheel must point to a .whl file"
    [[ -f "$WHEEL" && -r "$WHEEL" ]] || fail "wheel is not readable: $WHEEL"
fi

confirm() {
    ((DRY_RUN)) && return
    ((YES)) && return
    [[ -t 0 ]] || fail "use --yes to confirm changes without an interactive terminal"
    printf 'Proceed with %s? [y/N] ' "$ACTION" >&2
    read -r answer
    [[ "$answer" == y || "$answer" == Y || "$answer" == yes || "$answer" == YES ]] ||
        fail "cancelled"
}

print_plan() {
    printf 'Action: %s\n' "$ACTION"
    case "$ACTION" in
        install)
            if [[ -n "$WHEEL" ]]; then
                printf 'Install prestic-ng %s from %s using %s\n' "$PACKAGE_VERSION" "$WHEEL" "$PYTHON"
            else
                printf 'Install prestic-ng %s using %s\n' "$PACKAGE_VERSION" "$PYTHON"
            fi
            printf 'Copy configuration to %s (only if it does not exist)\n' "$CONFIG_FILE"
            printf 'Create service account %s and state directory %s if needed\n' "$SERVICE_USER" "$STATE_DIR"
            printf 'Install and enable %s\n' "$UNIT_FILE"
            ;;
        upgrade)
            if [[ -n "$WHEEL" ]]; then
                printf 'Install prestic-ng %s from %s using %s and switch the current release\n' "$PACKAGE_VERSION" "$WHEEL" "$PYTHON"
            else
                printf 'Install prestic-ng %s using %s and switch the current release\n' "$PACKAGE_VERSION" "$PYTHON"
            fi
            printf 'Validate %s and restart %s; restore the prior release if restart fails\n' "$CONFIG_FILE" "$UNIT_FILE"
            ;;
        status) printf 'Show %s and the active release\n' "$UNIT_FILE" ;;
        remove)
            printf 'Stop and remove %s and installer-managed code under %s\n' "$UNIT_FILE" "$PREFIX"
            printf 'Keep %s, %s, and the service account\n' "$CONFIG_DIR" "$STATE_DIR"
            ;;
    esac
}

if ((DRY_RUN)); then
    print_plan
    exit 0
fi

[[ $EUID -eq 0 ]] || fail "run this action as root (for example, with sudo)"
command -v systemctl >/dev/null || fail "systemctl is required"
[[ -d /run/systemd/system ]] || fail "systemd is not running"
[[ -r /etc/os-release ]] || fail "cannot identify the operating system"
# shellcheck disable=SC1091
. /etc/os-release
case "${ID:-}" in
    debian)
        [[ "${VERSION_ID:-}" == 12 || "${VERSION_ID:-}" == 13 ]] ||
            fail "supported Debian releases are 12 and 13"
        ;;
    ubuntu)
        [[ "${VERSION_ID:-}" == 22.04 || "${VERSION_ID:-}" == 24.04 ]] ||
            fail "supported Ubuntu releases are 22.04 and 24.04"
        ;;
    centos)
        [[ "${PLATFORM_ID:-}" == platform:el9 || "${PLATFORM_ID:-}" == platform:el10 ]] ||
            fail "supported CentOS releases are Stream 9 and Stream 10"
        grep -qi 'CentOS Stream' /etc/centos-release ||
            fail "only CentOS Stream is supported"
        ;;
    amzn)
        [[ "${VERSION_ID:-}" == 2023 ]] || fail "only Amazon Linux 2023 is supported"
        ;;
    *) fail "supported systems are Debian 12/13, Ubuntu 22.04/24.04, CentOS Stream 9/10, and Amazon Linux 2023" ;;
esac

if [[ "$ACTION" == status ]]; then
    systemctl status prestic.service --no-pager
    if [[ -L "$PREFIX/current" ]]; then
        printf 'Active release: %s\n' "$(readlink "$PREFIX/current")"
    fi
    exit 0
fi

confirm

case "$ACTION" in
    install|upgrade)
        if [[ "$ACTION" == install ]]; then
            [[ ! -e "$MARKER" ]] || fail "PRestic is already installed; use upgrade"
            [[ ! -e "$PREFIX" && ! -L "$PREFIX" ]] ||
                fail "$PREFIX already exists and is not managed by this installer"
            [[ ! -e "$UNIT_FILE" && ! -L "$UNIT_FILE" ]] ||
                fail "$UNIT_FILE already exists; refusing to overwrite it"
            if [[ -e "$CONFIG_FILE" || -L "$CONFIG_FILE" ]]; then
                [[ "$CONFIG_SOURCE" == "$CONFIG_FILE" && -f "$CONFIG_FILE" && ! -L "$CONFIG_FILE" ]] ||
                    fail "$CONFIG_FILE already exists; pass it as --config to preserve and use it"
                CONFIG_TO_VALIDATE=$CONFIG_FILE
            else
                [[ -f "$CONFIG_SOURCE" && -r "$CONFIG_SOURCE" ]] ||
                    fail "configuration file is not readable: $CONFIG_SOURCE"
                CONFIG_TO_VALIDATE=$CONFIG_SOURCE
            fi
        else
            [[ -f "$MARKER" ]] || fail "no installer-managed installation found at $PREFIX"
            [[ -f "$CONFIG_FILE" ]] || fail "configuration file is missing: $CONFIG_FILE"
            [[ -L "$PREFIX/current" ]] || fail "current release link is missing"
            [[ -f "$PREFIX/.service-user" ]] || fail "installation metadata is missing"
            INSTALLED_USER=$(cat "$PREFIX/.service-user")
            if ((USER_SET)) && [[ "$SERVICE_USER" != "$INSTALLED_USER" ]]; then
                fail "service user is $INSTALLED_USER; changing it requires a separate migration"
            fi
            SERVICE_USER=$INSTALLED_USER
        fi

        PYTHON_PATH=$(command -v -- "$PYTHON") || fail "Python executable not found: $PYTHON"
        "$PYTHON_PATH" -c 'import sys; raise SystemExit(sys.version_info < (3, 12))' ||
            fail "Python 3.12 or newer is required"
        command -v systemd-analyze >/dev/null || fail "systemd-analyze is required"
        getent passwd "$SERVICE_USER" >/dev/null || CREATE_USER=1
        CREATE_USER=${CREATE_USER:-0}
        if [[ "$CREATE_USER" == 0 ]]; then
            getent group "$SERVICE_USER" >/dev/null ||
                fail "service group $SERVICE_USER is missing"
            id -nG "$SERVICE_USER" | tr ' ' '\n' | grep -Fxq "$SERVICE_USER" ||
                fail "service account $SERVICE_USER is not a member of its same-named group"
            runuser -u "$SERVICE_USER" -- env \
                PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
                sh -c 'command -v restic >/dev/null' ||
                fail "Restic must be available on $SERVICE_USER's PATH"
        fi

        RELEASES="$PREFIX/releases"
        RELEASE="$RELEASES/$PACKAGE_VERSION"
        [[ ! -e "$RELEASE" ]] || fail "release already exists: $RELEASE"
        install -d -o root -g root -m 0755 "$RELEASES"
        mkdir -m 0755 "$RELEASE"
        CREATED_RELEASE=1
        cleanup_release() {
            [[ "${CREATED_RELEASE:-0}" == 0 ]] && return
            if [[ "$ACTION" == install ]]; then
                if [[ "$UNIT_INSTALLED" == 1 ]]; then
                    if systemctl is-enabled --quiet prestic.service 2>/dev/null; then
                        systemctl disable --now prestic.service ||
                            printf 'Warning: could not disable partial service installation\n' >&2
                    fi
                    rm -f -- "$UNIT_FILE"
                    systemctl daemon-reload ||
                        printf 'Warning: systemd daemon-reload failed during installation cleanup\n' >&2
                fi
                rm -f -- "$PREFIX/current" "$PREFIX/current.new"
                rm -f -- "$PREFIX/.service-user" "$MARKER"
                if [[ -n "${UNIT_TMP_DIR:-}" ]]; then
                    rm -f -- "$UNIT_TMP_DIR/prestic.service"
                    if ! rmdir "$UNIT_TMP_DIR" 2>/dev/null; then
                        printf 'Preserving non-empty temporary directory %s\n' "$UNIT_TMP_DIR" >&2
                    fi
                fi
            fi
            rm -rf -- "$RELEASE"
            if [[ "$ACTION" == install ]]; then
                if ! rmdir "$RELEASES" 2>/dev/null; then
                    printf 'Preserving non-empty directory %s\n' "$RELEASES" >&2
                fi
                if ! rmdir "$PREFIX" 2>/dev/null; then
                    printf 'Preserving non-empty directory %s\n' "$PREFIX" >&2
                fi
            fi
        }
        trap cleanup_release EXIT

        "$PYTHON_PATH" -m venv "$RELEASE/venv"
        if [[ -n "$WHEEL" ]]; then
            "$RELEASE/venv/bin/python" -m pip install "$WHEEL"
        else
            "$RELEASE/venv/bin/python" -m pip install "prestic-ng==$PACKAGE_VERSION"
        fi
        INSTALLED_VERSION=$("$RELEASE/venv/bin/python" -c \
            'from importlib.metadata import version; print(version("prestic-ng"))')
        [[ "$INSTALLED_VERSION" == "$PACKAGE_VERSION" ]] ||
            fail "installed version did not match $PACKAGE_VERSION"

        if [[ "$ACTION" == install ]]; then
            "$RELEASE/venv/bin/prestic" --check-config --config "$CONFIG_TO_VALIDATE" --data-dir "$STATE_DIR"
            if [[ "$CREATE_USER" == 1 ]]; then
                command -v useradd >/dev/null || fail "useradd is required to create the service account"
                useradd --system --user-group --home-dir "$STATE_DIR" \
                    --shell /usr/sbin/nologin "$SERVICE_USER"
                runuser -u "$SERVICE_USER" -- env \
                    PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
                    sh -c 'command -v restic >/dev/null' ||
                    fail "Restic must be available on $SERVICE_USER's PATH"
            fi
            if [[ ! -e "$CONFIG_DIR" ]]; then
                install -d -o root -g "$SERVICE_USER" -m 0750 "$CONFIG_DIR"
            else
                [[ -d "$CONFIG_DIR" && ! -L "$CONFIG_DIR" ]] ||
                    fail "$CONFIG_DIR exists but is not a real directory"
            fi
            if [[ "$CONFIG_SOURCE" != "$CONFIG_FILE" ]]; then
                [[ ! -e "$CONFIG_FILE" && ! -L "$CONFIG_FILE" ]] ||
                    fail "$CONFIG_FILE appeared during install; refusing to overwrite it"
                install -o root -g "$SERVICE_USER" -m 0640 "$CONFIG_SOURCE" "$CONFIG_FILE"
            fi
            if [[ ! -e "$STATE_DIR" ]]; then
                install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0700 "$STATE_DIR"
            else
                [[ -d "$STATE_DIR" && ! -L "$STATE_DIR" ]] ||
                    fail "$STATE_DIR exists but is not a real directory"
            fi
            command -v runuser >/dev/null || fail "runuser is required to verify service account access"
            runuser -u "$SERVICE_USER" -- test -r "$CONFIG_FILE" -a -x "$CONFIG_DIR" ||
                fail "service account $SERVICE_USER cannot read its configuration"
            runuser -u "$SERVICE_USER" -- test -r "$STATE_DIR" &&
                runuser -u "$SERVICE_USER" -- test -w "$STATE_DIR" &&
                runuser -u "$SERVICE_USER" -- test -x "$STATE_DIR" ||
                fail "service account $SERVICE_USER cannot access $STATE_DIR"
            printf '%s\n' "$SERVICE_USER" > "$PREFIX/.service-user"
            chmod 0600 "$PREFIX/.service-user"
        else
            "$RELEASE/venv/bin/prestic" --check-config --config "$CONFIG_FILE" --data-dir "$STATE_DIR"
        fi

        if [[ "$ACTION" == upgrade ]]; then
            OLD_RELEASE=$(readlink "$PREFIX/current")
            systemctl stop prestic.service
        fi

        chown -R root:root "$RELEASE"
        chmod -R go-w "$RELEASE"
        if [[ "$ACTION" == install ]]; then
            touch "$MARKER"
            chmod 0644 "$MARKER"
        fi
        ln -s "$RELEASE" "$PREFIX/current.new"
        mv -Tf "$PREFIX/current.new" "$PREFIX/current"

        if [[ "$ACTION" == install ]]; then
            UNIT_TMP_DIR=$(mktemp -d /run/prestic-unit.XXXXXX)
            UNIT_TMP="$UNIT_TMP_DIR/prestic.service"
            sed "s/@SERVICE_USER@/$SERVICE_USER/g" \
                "$SCRIPT_DIR/../packaging/systemd/prestic.service" > "$UNIT_TMP"
            systemd-analyze verify "$UNIT_TMP"
            install -o root -g root -m 0644 "$UNIT_TMP" "$UNIT_FILE"
            UNIT_INSTALLED=1
            rm -f -- "$UNIT_TMP"
            rmdir "$UNIT_TMP_DIR"
            UNIT_TMP_DIR=
            systemctl daemon-reload
            systemctl enable --now prestic.service
        elif ! systemctl restart prestic.service; then
            printf 'Upgrade failed; restoring release %s\n' "$OLD_RELEASE" >&2
            ln -s "$OLD_RELEASE" "$PREFIX/current.rollback"
            mv -Tf "$PREFIX/current.rollback" "$PREFIX/current"
            systemctl restart prestic.service ||
                fail "upgrade and rollback restart both failed; inspect journalctl -u prestic"
            fail "upgrade failed; previous release restored"
        fi
        CREATED_RELEASE=0
        trap - EXIT
        printf 'PRestic %s is installed; inspect with: systemctl status prestic\n' "$PACKAGE_VERSION"
        ;;
    remove)
        [[ -f "$MARKER" ]] || fail "no installer-managed installation found at $PREFIX"
        systemctl disable --now prestic.service
        rm -f -- "$UNIT_FILE"
        systemctl daemon-reload
        rm -f -- "$PREFIX/current" "$PREFIX/.service-user" "$MARKER"
        if [[ -d "$PREFIX/releases" ]]; then
            rm -rf -- "$PREFIX/releases"
        fi
        if ! rmdir "$PREFIX"; then
            printf 'Preserving non-empty directory %s\n' "$PREFIX"
        fi
        printf 'Service and code removed. Configuration, state, and account were kept.\n'
        ;;
esac

#!/bin/sh
set -eu

usage() {
    cat <<'EOF'
Usage:
  sh deploy-freebsd.sh install --version VERSION --config FILE [--wheel FILE] [--python PATH] [--yes | --dry-run]
  sh deploy-freebsd.sh status [--dry-run]
  sh deploy-freebsd.sh remove [--yes | --dry-run]

Python 3.12+, Restic, and Pillow's build dependencies must already be installed.
Removal preserves configuration, state, logs, the service account and backups.
EOF
}

fail() { printf 'Error: %s\n' "$*" >&2; exit 1; }
action=${1:-}
[ "$#" -gt 0 ] || { usage >&2; exit 2; }
shift
case "$action" in
    install|status|remove) ;;
    -h|--help) usage; exit 0 ;;
    *) fail "unknown action: $action" ;;
esac
version= config= wheel= python=python3.12 yes=0 dry_run=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        --version|--config|--wheel|--python)
            [ "$#" -ge 2 ] || fail "$1 requires a value"
            case "$1" in
                --version) version=$2 ;;
                --config) config=$2 ;;
                --wheel) wheel=$2 ;;
                --python) python=$2 ;;
            esac
            shift 2 ;;
        --yes) yes=1; shift ;;
        --dry-run) dry_run=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) fail "unknown option: $1" ;;
    esac
done

if [ "$action" = install ]; then
    printf '%s\n' "$version" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+[a-zA-Z0-9.+-]*$' ||
        fail "provide a fixed version such as 0.1.2"
    [ -n "$config" ] || fail "install requires --config FILE"
    if [ -n "$wheel" ]; then
        case "$wheel" in *.whl) ;; *) fail "--wheel must point to a .whl file" ;; esac
        [ -f "$wheel" ] && [ -r "$wheel" ] || fail "wheel is not readable: $wheel"
    fi
else
    [ -z "$version$config$wheel" ] || fail "install options are not valid for $action"
fi

if [ "$dry_run" -eq 1 ]; then
    case "$action" in
        install)
            printf 'Install prestic-ng %s using %s%s\n' "$version" "$python" "${wheel:+ from $wheel}"
            printf 'Copy configuration to /usr/local/etc/prestic/config.ini only if absent\n'
            printf 'Create service account and /var/db/prestic; install and enable rc.d service\n' ;;
        status) printf 'Show FreeBSD prestic service status\n' ;;
        remove) printf 'Remove service and managed code; keep /usr/local/etc/prestic, /var/db/prestic, logs, account and backups\n' ;;
    esac
    exit 0
fi

[ "$(uname -s)" = FreeBSD ] || fail "FreeBSD is required"
[ "$(id -u)" -eq 0 ] || fail "run as root"
if [ "$action" = status ]; then
    service prestic status
    exit $?
fi
if [ "$yes" -ne 1 ]; then
    [ -t 0 ] || fail "use --yes to confirm changes without a terminal"
    printf 'Proceed with %s? [y/N] ' "$action" >&2
    read -r answer
    case "$answer" in y|Y|yes|YES) ;; *) fail "cancelled" ;; esac
fi

if [ "$action" = remove ]; then
    [ -f /usr/local/libexec/prestic/.managed-by-prestic-freebsd ] ||
        fail "no installer-managed installation found"
    if service prestic onestatus >/dev/null 2>&1; then
        service prestic onestop
    fi
    sysrc prestic_enable=NO
    rm -f /usr/local/etc/rc.d/prestic
    rm -rf /usr/local/libexec/prestic
    printf 'Service removed; configuration, state, logs, account and backups were kept.\n'
    exit 0
fi

[ ! -e /usr/local/libexec/prestic ] && [ ! -L /usr/local/libexec/prestic ] ||
    fail "/usr/local/libexec/prestic already exists"
[ ! -e /usr/local/etc/rc.d/prestic ] && [ ! -L /usr/local/etc/rc.d/prestic ] ||
    fail "rc.d service already exists"
[ -f "$config" ] && [ -r "$config" ] || fail "configuration is not readable"
if [ -e /usr/local/etc/prestic/config.ini ] || [ -L /usr/local/etc/prestic/config.ini ]; then
    [ "$config" = /usr/local/etc/prestic/config.ini ] &&
        [ -f "$config" ] && [ ! -L "$config" ] ||
        fail "configuration exists; pass its path explicitly to preserve it"
fi
for dir in /usr/local/etc/prestic /var/db/prestic; do
    [ ! -L "$dir" ] || fail "$dir must not be a symlink"
    [ ! -e "$dir" ] || [ -d "$dir" ] || fail "$dir is not a directory"
done
python_path=$(command -v "$python") || fail "Python executable not found"
"$python_path" -c 'import sys; raise SystemExit(sys.version_info < (3, 12))' ||
    fail "Python 3.12 or newer is required"
command -v restic >/dev/null || fail "Restic must be installed"
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

mkdir -p /usr/local/libexec/prestic
cleanup() {
    if [ ! -f /usr/local/libexec/prestic/.managed-by-prestic-freebsd ]; then
        rm -rf /usr/local/libexec/prestic
    fi
}
trap cleanup EXIT
if ! pw usershow prestic >/dev/null 2>&1; then
    pw useradd prestic -d /var/db/prestic -s /usr/sbin/nologin
fi
group=$(id -gn prestic)
if [ ! -d /usr/local/etc/prestic ]; then
    install -d -o root -g "$group" -m 0750 /usr/local/etc/prestic
fi
if [ "$config" != /usr/local/etc/prestic/config.ini ]; then
    [ ! -e /usr/local/etc/prestic/config.ini ] && [ ! -L /usr/local/etc/prestic/config.ini ] ||
        fail "configuration appeared during install; refusing to overwrite it"
    install -o root -g "$group" -m 0640 "$config" /usr/local/etc/prestic/config.ini
fi
if [ ! -d /var/db/prestic ]; then
    install -d -o prestic -g "$group" -m 0700 /var/db/prestic
fi
"$python_path" -m venv /usr/local/libexec/prestic/venv
if [ -n "$wheel" ]; then
    /usr/local/libexec/prestic/venv/bin/python -m pip install "$wheel"
else
    /usr/local/libexec/prestic/venv/bin/python -m pip install "prestic-ng==$version"
fi
installed=$(/usr/local/libexec/prestic/venv/bin/python -c 'from importlib.metadata import version; print(version("prestic-ng"))')
[ "$installed" = "$version" ] || fail "installed version did not match $version"
/usr/bin/su -m prestic -c '/usr/local/libexec/prestic/venv/bin/prestic --check-config --config /usr/local/etc/prestic/config.ini --data-dir /var/db/prestic'
/usr/bin/su -m prestic -c 'test -r /usr/local/etc/prestic/config.ini && test -w /var/db/prestic && test -x /var/db/prestic && command -v restic >/dev/null' ||
    fail "service account cannot access its configuration, state, or Restic"
install -o root -g wheel -m 0555 "$script_dir/../packaging/freebsd/prestic" /usr/local/etc/rc.d/prestic
touch /usr/local/libexec/prestic/.managed-by-prestic-freebsd
trap - EXIT
sysrc prestic_enable=YES
service prestic start
printf 'PRestic %s installed. Inspect with: service prestic status\n' "$version"

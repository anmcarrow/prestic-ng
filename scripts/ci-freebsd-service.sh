#!/bin/sh
set -eu

work=$(mktemp -d)
trap 'sh scripts/deploy-freebsd.sh remove --yes >/dev/null 2>&1 || :' EXIT
printf '[test]\nrepository = /tmp/prestic-ci-repository\ncommand = snapshots\n' > "$work/config.ini"
"$1" -m pip wheel --no-deps --wheel-dir "$work" .
wheel=$(find "$work" -name 'prestic_ng-*.whl' -type f -print)
[ -n "$wheel" ]
version=$("$1" -c 'from importlib.metadata import version; print(version("prestic-ng"))')
sh scripts/deploy-freebsd.sh install --version "$version" --config "$work/config.ini" --wheel "$wheel" --yes
service prestic status
service prestic restart
service prestic status
service prestic stop
sh scripts/deploy-freebsd.sh remove --yes
[ -f /usr/local/etc/prestic/config.ini ] && [ -d /var/db/prestic ]
trap - EXIT

#!/bin/sh
# Root-only, tightly allowlisted operations used by deploy/push.py.
set -eu

if [ "$(id -u)" -ne 0 ]; then
    echo "bbb-deploy-control must run as root" >&2
    exit 1
fi

stage_incoming_nofollow() {
    /usr/bin/python3 - "$1" "$2" "@BBB_DEPLOY_USER@" "${3:-1}" "${4:-}" <<'PY'
import grp
import os
import pwd
import re
import secrets
import stat
import sys

MAX_BYTES = 1024 * 1024
TOKEN_PATTERNS = {
    "API_AUTH_TOKEN": re.compile(r"[A-Za-z0-9_-]{32,}"),
    "BBB_CARTO_BASEMAP_KEY": re.compile(r"[A-Za-z0-9._~-]{16,512}"),
}


def main():
    if len(sys.argv) != 6:
        print(
            "usage: stage_incoming_nofollow <src> <dest> <user> <require_0600> <env_var>",
            file=sys.stderr,
        )
        return 1

    source_path, dest_path, deploy_user, require_0600, env_var = sys.argv[1:6]
    if require_0600 not in ("0", "1"):
        print("invalid require_0600 flag", file=sys.stderr)
        return 1
    if env_var and env_var not in TOKEN_PATTERNS:
        print("unsupported env validation key", file=sys.stderr)
        return 1

    try:
        expected_uid = pwd.getpwnam(deploy_user).pw_uid
    except KeyError:
        print("unknown deploy user", file=sys.stderr)
        return 1

    read_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    try:
        in_fd = os.open(source_path, read_flags)
    except OSError as exc:
        print(f"refusing incoming file: {exc}", file=sys.stderr)
        return 1

    try:
        st = os.fstat(in_fd)
        if not stat.S_ISREG(st.st_mode):
            print("incoming file is not a regular file", file=sys.stderr)
            return 1
        if st.st_uid != expected_uid:
            print("incoming file has unexpected owner", file=sys.stderr)
            return 1
        if require_0600 == "1" and stat.S_IMODE(st.st_mode) != 0o600:
            print("incoming file must have mode 0600", file=sys.stderr)
            return 1
        if st.st_size > MAX_BYTES:
            print("incoming file exceeds size limit", file=sys.stderr)
            return 1

        chunks = []
        total = 0
        while True:
            chunk = os.read(in_fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_BYTES:
                print("incoming file exceeds size limit", file=sys.stderr)
                return 1
            chunks.append(chunk)
        data = b"".join(chunks)
    finally:
        os.close(in_fd)

    if env_var:
        if b"\x00" in data:
            print(f"candidate {env_var} file contains NUL bytes", file=sys.stderr)
            return 65
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            print(f"candidate {env_var} file is not valid UTF-8", file=sys.stderr)
            return 65
        prefix = f"{env_var}="
        matches = [line for line in text.split("\n") if line.startswith(prefix)]
        if len(matches) != 1:
            print(f"candidate {env_var} assignment missing or duplicated", file=sys.stderr)
            return 65
        value = matches[0][len(prefix):]
        if not TOKEN_PATTERNS[env_var].fullmatch(value):
            print(f"candidate {env_var} has an invalid format", file=sys.stderr)
            return 65

    dest_dir = os.path.dirname(dest_path) or "."
    dest_name = os.path.basename(dest_path)
    out_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    temp_path = os.path.join(
        dest_dir, f".{dest_name}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
    )
    try:
        out_fd = os.open(temp_path, out_flags, 0o600)
    except OSError as exc:
        print(f"failed to create staged file: {exc}", file=sys.stderr)
        return 1

    replaced = False
    try:
        try:
            view = memoryview(data)
            while view:
                written = os.write(out_fd, view)
                if written <= 0:
                    raise OSError("short write while staging file")
                view = view[written:]
            if os.geteuid() == 0:
                deploy_gid = grp.getgrnam(deploy_user).gr_gid
                os.fchown(out_fd, 0, deploy_gid)
            os.fchmod(out_fd, 0o640)
            os.fsync(out_fd)
        finally:
            os.close(out_fd)
        os.replace(temp_path, dest_path)
        replaced = True
    except (OSError, KeyError) as exc:
        print(f"failed to stage file atomically: {exc}", file=sys.stderr)
        return 1
    finally:
        if not replaced:
            try:
                os.unlink(temp_path)
            except OSError:
                pass

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
PY
}

action=${1:-}
component=${2:-}
case "$action:$component" in
    restart:collector) exec /usr/bin/systemctl restart bbb-collector.service ;;
    restart:site) exec /usr/bin/systemctl restart bbb-site.service ;;
    restart:bot) exec /usr/bin/systemctl restart bbb-bot.service ;;
    restart:tunnel) exec /usr/bin/systemctl restart bbb-tunnel.service ;;
    fleet-shadow:) exec /usr/bin/systemctl start bbb-fleet-shadow.service ;;
    fleet-promote:) exec /usr/bin/systemctl start bbb-fleet-stage.service ;;
    fleet-auto-run:) exec /usr/bin/systemctl start bbb-fleet-refresh.service ;;
    locality-shadow:) exec /usr/bin/systemctl start bbb-locality-shadow.service ;;
    locality-promote:) exec /usr/bin/systemctl start bbb-locality-stage.service ;;
    locality-auto-run:) exec /usr/bin/systemctl start bbb-locality-refresh.service ;;
    blurb-generate:) exec /usr/bin/systemctl start bbb-blurb-generate.service ;;
    blurb-promote:) exec /usr/bin/systemctl start bbb-blurb-promote.service ;;
    blurb-auto-enable:)
        target=/etc/bristolbusbot/blurb-generation-enabled
        candidate=/etc/bristolbusbot/.blurb-generation-enabled.new
        /usr/local/sbin/bbb-configure-blurb-generation \
            --owner @BBB_DEPLOY_USER@ >/dev/null
        test -f /etc/bristolbusbot/blurb.env
        test ! -L /etc/bristolbusbot/blurb.env
        test -d /etc/bristolbusbot
        test ! -L /etc/bristolbusbot
        if [ -e "$target" ] || [ -L "$target" ]; then
            test -f "$target"
            test ! -L "$target"
            test "$(stat -c %U "$target")" = root
            test "$(stat -c %G "$target")" = root
            test "$(stat -c %a "$target")" = 644
        else
            test ! -e "$candidate"
            test ! -L "$candidate"
            install -o root -g root -m 0644 /dev/null "$candidate"
            printf '%s\n' "enabled=$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$candidate"
            mv -f "$candidate" "$target"
        fi
        if ! /usr/bin/systemctl enable --now bbb-blurb-generate.timer; then
            rm -f "$target"
            exit 1
        fi
        exit 0
        ;;
    blurb-auto-disable:)
        target=/etc/bristolbusbot/blurb-generation-enabled
        /usr/bin/systemctl disable --now bbb-blurb-generate.timer
        if [ ! -e "$target" ] && [ ! -L "$target" ]; then
            exit 0
        fi
        test -f "$target"
        test ! -L "$target"
        test "$(stat -c %U "$target")" = root
        test "$(stat -c %G "$target")" = root
        test "$(stat -c %a "$target")" = 644
        rm -f "$target"
        exit 0
        ;;
    locality-auto-enable:)
        target=/etc/bristolbusbot/locality-refresh-enabled
        candidate=/etc/bristolbusbot/.locality-refresh-enabled.new
        test -d /etc/bristolbusbot
        test ! -L /etc/bristolbusbot
        if [ -e "$target" ] || [ -L "$target" ]; then
            test -f "$target"
            test ! -L "$target"
            test "$(stat -c %U "$target")" = root
            test "$(stat -c %G "$target")" = root
            test "$(stat -c %a "$target")" = 644
            exit 0
        fi
        test ! -e "$candidate"
        test ! -L "$candidate"
        install -o root -g root -m 0644 /dev/null "$candidate"
        printf '%s\n' "enabled=$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$candidate"
        mv -f "$candidate" "$target"
        exit 0
        ;;
    locality-auto-disable:)
        target=/etc/bristolbusbot/locality-refresh-enabled
        if [ ! -e "$target" ] && [ ! -L "$target" ]; then
            exit 0
        fi
        test -f "$target"
        test ! -L "$target"
        test "$(stat -c %U "$target")" = root
        test "$(stat -c %G "$target")" = root
        test "$(stat -c %a "$target")" = 644
        rm -f "$target"
        exit 0
        ;;
    fleet-auto-enable:)
        target=/etc/bristolbusbot/fleet-refresh-enabled
        candidate=/etc/bristolbusbot/.fleet-refresh-enabled.new
        test -d /etc/bristolbusbot
        test ! -L /etc/bristolbusbot
        if [ -e "$target" ] || [ -L "$target" ]; then
            test -f "$target"
            test ! -L "$target"
            test "$(stat -c %U "$target")" = root
            test "$(stat -c %G "$target")" = root
            test "$(stat -c %a "$target")" = 644
        else
            test ! -e "$candidate"
            test ! -L "$candidate"
            install -o root -g root -m 0644 /dev/null "$candidate"
            printf '%s\n' "enabled=$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$candidate"
            mv -f "$candidate" "$target"
        fi
        if ! /usr/bin/systemctl enable --now bbb-fleet-refresh.timer; then
            rm -f "$target"
            exit 1
        fi
        exit 0
        ;;
    fleet-auto-disable:)
        target=/etc/bristolbusbot/fleet-refresh-enabled
        /usr/bin/systemctl disable --now bbb-fleet-refresh.timer
        if [ ! -e "$target" ] && [ ! -L "$target" ]; then
            exit 0
        fi
        test -f "$target"
        test ! -L "$target"
        test "$(stat -c %U "$target")" = root
        test "$(stat -c %G "$target")" = root
        test "$(stat -c %a "$target")" = 644
        rm -f "$target"
        exit 0
        ;;
    bot-token-promote:)
        source=@BBB_DEPLOY_BASE@/incoming/bot.env.token-new
        target=/etc/bristolbusbot/bot.env
        candidate=/etc/bristolbusbot/bot.env.token-new
        previous=/etc/bristolbusbot/bot.env.token-previous
        test -f "$target"
        test ! -L "$target"
        test ! -e "$previous"
        test ! -L "$previous"

        rm -f "$candidate"
        stage_incoming_nofollow "$source" "$candidate" 1 API_AUTH_TOKEN
        if ! /usr/local/libexec/bbb-validate-config bot --file "$candidate" >/dev/null; then
            rm -f "$candidate" "$source"
            exit 65
        fi

        changed=0
        rollback_token() {
            result=$?
            trap - EXIT INT TERM
            if [ "$changed" -eq 1 ] && [ -f "$previous" ]; then
                install -o root -g @BBB_DEPLOY_USER@ -m 0640 "$previous" "$target.new"
                mv -f "$target.new" "$target"
                /usr/bin/systemctl restart bbb-bot.service >/dev/null 2>&1 || true
            fi
            rm -f "$candidate" "$source" "$previous"
            exit "$result"
        }
        trap rollback_token EXIT INT TERM

        cp -p "$target" "$previous"
        changed=1
        mv -f "$candidate" "$target"
        rm -f "$source"
        /usr/bin/systemctl restart bbb-bot.service

        healthy=0
        tries=0
        while [ "$tries" -lt 30 ]; do
            if /usr/bin/python3 -c 'import json,urllib.request; d=json.load(urllib.request.urlopen("http://127.0.0.1:3010/api/health", timeout=5)); assert d.get("success") is True and d.get("runtime") == "systemd" and d.get("service_name") == "bbb-bot.service"' >/dev/null 2>&1; then
                healthy=1
                break
            fi
            tries=$((tries + 1))
            sleep 2
        done
        test "$healthy" -eq 1

        changed=0
        rm -f "$previous"
        trap - EXIT INT TERM
        exit 0
        ;;
    carto-key-promote:)
        source=@BBB_DEPLOY_BASE@/incoming/site.env.carto-new
        target=/etc/bristolbusbot/site.env
        candidate=/etc/bristolbusbot/site.env.carto-new
        previous=/etc/bristolbusbot/site.env.carto-previous
        test -f "$target"
        test ! -L "$target"
        test ! -e "$previous"
        test ! -L "$previous"

        rm -f "$candidate"
        stage_incoming_nofollow "$source" "$candidate" 1 BBB_CARTO_BASEMAP_KEY
        if ! /usr/local/libexec/bbb-validate-config site \
                --file "$candidate" >/dev/null; then
            rm -f "$candidate" "$source"
            exit 65
        fi

        changed=0
        rollback_carto_key() {
            result=$?
            trap - EXIT INT TERM
            if [ "$changed" -eq 1 ] && [ -f "$previous" ]; then
                install -o root -g @BBB_DEPLOY_USER@ -m 0640 \
                    "$previous" "$target.new"
                mv -f "$target.new" "$target"
                /usr/bin/systemctl restart bbb-site.service >/dev/null 2>&1 || true
            fi
            rm -f "$candidate" "$source" "$previous"
            exit "$result"
        }
        trap rollback_carto_key EXIT INT TERM

        cp -p "$target" "$previous"
        changed=1
        mv -f "$candidate" "$target"
        rm -f "$source"
        /usr/bin/systemctl restart bbb-site.service

        healthy=0
        tries=0
        while [ "$tries" -lt 30 ]; do
            if /usr/bin/python3 -c 'import json,urllib.request; d=json.load(urllib.request.urlopen("http://127.0.0.1:5002/healthz", timeout=5)); assert d.get("status") in ("ok", "warn")' >/dev/null 2>&1; then
                healthy=1
                break
            fi
            tries=$((tries + 1))
            sleep 2
        done
        test "$healthy" -eq 1

        changed=0
        rm -f "$previous"
        trap - EXIT INT TERM
        exit 0
        ;;
    social-live-enable:)
        target=/etc/bristolbusbot/social-live-enabled
        candidate=/etc/bristolbusbot/.social-live-enabled.new
        /usr/local/libexec/bbb-validate-config social >/dev/null
        if [ -e "$target" ] || [ -L "$target" ]; then
            test -f "$target"
            test ! -L "$target"
            test "$(stat -c %U "$target")" = root
            test "$(stat -c %G "$target")" = root
            test "$(stat -c %a "$target")" = 644
            exit 0
        fi
        test ! -e "$candidate"
        test ! -L "$candidate"
        install -o root -g root -m 0644 /dev/null "$candidate"
        printf '%s\n' "enabled=$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$candidate"
        mv -f "$candidate" "$target"
        exit 0
        ;;
    social-live-disable:)
        target=/etc/bristolbusbot/social-live-enabled
        if [ ! -e "$target" ] && [ ! -L "$target" ]; then
            exit 0
        fi
        test -f "$target"
        test ! -L "$target"
        test "$(stat -c %U "$target")" = root
        test "$(stat -c %G "$target")" = root
        test "$(stat -c %a "$target")" = 644
        rm -f "$target"
        exit 0
        ;;
    timetable-promote:)
        exec /usr/local/sbin/bbb-timetable-control promote
        ;;
    timetable-rollback:)
        exec /usr/local/sbin/bbb-timetable-control rollback
        ;;
    timetable-auto-enable:)
        target=/etc/bristolbusbot/timetable-promotion-enabled
        candidate=/etc/bristolbusbot/.timetable-promotion-enabled.new
        test -d /etc/bristolbusbot
        test ! -L /etc/bristolbusbot
        if [ -e "$target" ] || [ -L "$target" ]; then
            test -f "$target"
            test ! -L "$target"
            test "$(stat -c %U "$target")" = root
            test "$(stat -c %G "$target")" = root
            test "$(stat -c %a "$target")" = 644
            exit 0
        fi
        test ! -e "$candidate"
        test ! -L "$candidate"
        install -o root -g root -m 0644 /dev/null "$candidate"
        printf '%s\n' "enabled=$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$candidate"
        mv -f "$candidate" "$target"
        exit 0
        ;;
    timetable-auto-disable:)
        target=/etc/bristolbusbot/timetable-promotion-enabled
        if [ ! -e "$target" ] && [ ! -L "$target" ]; then
            exit 0
        fi
        test -f "$target"
        test ! -L "$target"
        test "$(stat -c %U "$target")" = root
        test "$(stat -c %G "$target")" = root
        test "$(stat -c %a "$target")" = 644
        rm -f "$target"
        exit 0
        ;;
    tunnel-promote:)
        source=@BBB_DEPLOY_BASE@/incoming/tunnel-config.yml
        target=/etc/bristolbusbot/cloudflared/config.yml
        previous=/etc/bristolbusbot/cloudflared/config.yml.previous
        test -f "$target"
        test ! -L "$target"
        test ! -L "$previous"
        rm -f "$target.new"
        stage_incoming_nofollow "$source" "$target.new" 0
        if ! /usr/local/bin/cloudflared tunnel ingress validate --config "$target.new"; then
            rm -f "$target.new"
            exit 1
        fi
        if ! cp -p "$target" "$previous"; then
            rm -f "$target.new"
            exit 1
        fi
        mv -f "$target.new" "$target"
        rm -f "$source"
        exec /usr/bin/systemctl restart bbb-tunnel.service
        ;;
    tunnel-rollback:)
        target=/etc/bristolbusbot/cloudflared/config.yml
        previous=/etc/bristolbusbot/cloudflared/config.yml.previous
        test -f "$previous"
        install -o root -g @BBB_DEPLOY_USER@ -m 0640 "$previous" "$target.new"
        mv -f "$target.new" "$target"
        exec /usr/bin/systemctl restart bbb-tunnel.service
        ;;
    *)
        echo "refusing unsupported deploy-control action" >&2
        exit 64
        ;;
esac

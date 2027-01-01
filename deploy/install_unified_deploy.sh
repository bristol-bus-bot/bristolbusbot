#!/bin/sh
# One-time, idempotent bootstrap for the release/symlink deployment layout.
set -eu
# Planning #143: the install is heavy work. Run it under the shared heavy-I/O
# lock, at idle disk and lowest CPU priority, so it never starves the
# collector and never overlaps the backup, rollup or timetable jobs. (The
# lock's directory exists on any Pi this layout has been installed on; a
# first install runs at low priority without it.)
if [ -z "${BBB_INSTALL_LOW_PRIORITY:-}" ]; then
    BBB_INSTALL_LOW_PRIORITY=1
    export BBB_INSTALL_LOW_PRIORITY
    if [ -d /run/lock/bristolbusbot ]; then
        exec /usr/bin/flock -w 1800 -E 75 /run/lock/bristolbusbot/heavy-io.lock \
            /usr/bin/ionice -c 3 /usr/bin/nice -n 19 /bin/sh "$0" "$@"
    fi
    exec /usr/bin/ionice -c 3 /usr/bin/nice -n 19 /bin/sh "$0" "$@"
fi

if [ "$(id -u)" -ne 0 ]; then
    echo "run this installer through sudo" >&2
    exit 1
fi

stage=${1:-}
test -n "$stage"
test -d "$stage/systemd"
test -f "$stage/deploy_control.sh"
# The scheduled service always needs this runner. Validate before bootstrap.
test -f "$stage/run_backup.sh" && test -s "$stage/run_backup.sh" || {
    echo "missing or empty backup runner" >&2
    exit 1
}
/bin/sh -n "$stage/run_backup.sh"

deploy_user=@BBB_DEPLOY_USER@
remote_home=@BBB_REMOTE_HOME@
base=@BBB_DEPLOY_BASE@
current=$base/current
releases=$base/releases
incoming=$base/incoming
backup=/var/backups/bristolbusbot-unified-deploy-$(date -u +%Y%m%dT%H%M%SZ)
marker=/etc/bristolbusbot/unified-deploy-layout
social_config=/etc/bristolbusbot/social.env
social_legacy_db=/var/lib/bristolbusbot/social.db
social_state_dir=/var/lib/bristolbusbot/social
social_db=$social_state_dir/social.db
enrichment_dir=/var/lib/bristolbusbot/enrichment
research_export_dir=/var/lib/bristolbusbot/private-exports
social_db_migrated=0
social_timer_enabled=0
changed=0

mkdir -p "$current" "$releases" "$incoming" "$backup/units" \
    "$backup/new-units" "$backup/files"
chown -R "$deploy_user:$deploy_user" "$base"
chmod 0750 "$base" "$current" "$releases" "$incoming"

bootstrap_link() {
    name=$1
    legacy=$2
    link=$current/$name
    test -d "$legacy"
    if [ ! -e "$link" ] && [ ! -L "$link" ]; then
        ln -s "$legacy" "$link"
    fi
    test -L "$link"
    test -d "$link"
}

bootstrap_link collector "$remote_home/bbb-collector"
bootstrap_link site "$remote_home/bbb-site"
bootstrap_link bot "$remote_home/bbb-bot"
bootstrap_link pipeline "$remote_home/bus-audit"

resolve_migration_source() {
    link=$1
    component=$2
    legacy=$3
    resolved=$(/usr/bin/readlink -f "$link")
    test -n "$resolved"
    test -d "$resolved"
    case "$resolved" in
        "$releases/$component/"*|"$legacy") ;;
        *)
            echo "unsafe migration source target: $link -> $resolved" >&2
            exit 1
            ;;
    esac
    printf '%s\n' "$resolved"
}

bot_migration_source=$(resolve_migration_source \
    "$current/bot" bot "$remote_home/bbb-bot")
site_migration_source=$(resolve_migration_source \
    "$current/site" site "$remote_home/bbb-site")

for component in collector bot pipeline tunnel; do
    /usr/bin/python3 "$stage/validate_production_config.py" "$component"
done
/usr/bin/python3 "$stage/validate_production_config.py" site \
    --allow-missing-carto-key

/usr/bin/python3 "$stage/verify_release.py" --help >/dev/null
/usr/bin/python3 "$stage/timetable_control.py" validate >/dev/null
/usr/bin/python3 "$stage/editorial_context.py" \
    --file "$stage/editorial-context.json" >/dev/null
/usr/bin/python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$stage/timetable_allowances.json"
/usr/bin/python3 -m py_compile "$stage/timetable_delivery.py" "$stage/timetable_promote.py" \
    "$stage/timetable_service_profile.py" \
    "$stage/timetable_manifest.py" "$stage/timetable_editions.py" \
    "$stage/run_recorded_job.py" "$stage/audit_operators.py" "$stage/aggregate_health.py" "$stage/sample_resources.py" \
    "$stage/data_health.py" "$stage/collector_anomaly_report.py" \
    "$stage/evidence_pack.py" "$stage/collector_research_export.py" \
    "$stage/audit_origin_backfill.py" "$stage/audit_final_backfill.py" \
    "$stage/configure_timetable_delivery.py" "$stage/configure_social_curation.py" \
    "$stage/configure_blurb_generation.py" "$stage/blurb_automation.py" \
    "$stage/enrichment_layout.py" "$stage/data_promotion.py" \
    "$stage/enrichment_contracts.py" "$stage/enrichment_promote.py" \
    "$stage/update_fleet_data.py" "$stage/fleet_candidate_stage.py" \
    "$stage/geocode_stops.py" "$stage/locality_candidate_stage.py" \
    "$stage/editorial_context.py" \
    "$stage/editorial_fetch.py" "$stage/editorial_promote.py"
/usr/bin/systemd-analyze verify "$stage/systemd"/*.service "$stage/systemd"/*.timer

for unit in "$stage/systemd"/*.service "$stage/systemd"/*.timer; do
    name=$(basename "$unit")
    if [ -f "/etc/systemd/system/$name" ]; then
        cp -p "/etc/systemd/system/$name" "$backup/units/$name"
    else
        : > "$backup/new-units/$name"
    fi
done

backup_file() {
    destination=$1
    name=$(basename "$destination")
    if [ -f "$destination" ]; then
        cp -p "$destination" "$backup/files/$name"
        printf '%s %s\n' "$name" "$destination" >> "$backup/file-map"
    else
        printf '%s\n' "$destination" >> "$backup/new-files"
    fi
}

for destination in \
    /usr/local/sbin/bbb-deploy-control \
    /usr/local/sbin/bbb-backup \
    /usr/local/sbin/bbb-timetable-control \
    /usr/local/libexec/bbb-validate-config \
    /usr/local/libexec/bbb-verify-release \
    /usr/local/libexec/bbb-verify-collector-state \
    /usr/local/libexec/bbb-audit-rollup \
    /usr/local/libexec/bbb-run-recorded-job \
    /usr/local/libexec/audit_operators.py \
    /usr/local/libexec/bbb-aggregate-health \
    /usr/local/libexec/bbb-sample-resources \
    /usr/local/libexec/bbb-data-health \
    /usr/local/libexec/bbb-collector-anomaly \
    /usr/local/bin/bbb-evidence-pack \
    /usr/local/bin/bbb-collector-research-export \
    /usr/local/libexec/bbb-audit-origin-backfill \
    /usr/local/libexec/bbb-audit-final-backfill \
    /etc/udev/rules.d/60-bristolbusbot-io-scheduler.rules \
    /usr/local/libexec/bbb-enrichment-layout \
    /usr/local/bin/bbb-blurb-review \
    /usr/local/sbin/bbb-configure-blurb-generation \
    /usr/local/libexec/bristolbusbot-enrichment/data_promotion.py \
    /usr/local/libexec/bristolbusbot-enrichment/enrichment_contracts.py \
    /usr/local/libexec/bristolbusbot-enrichment/enrichment_promote.py \
    /usr/local/libexec/bristolbusbot-enrichment/update_fleet_data.py \
    /usr/local/libexec/bristolbusbot-enrichment/fleet_candidate_stage.py \
    /usr/local/libexec/bristolbusbot-enrichment/geocode_stops.py \
    /usr/local/libexec/bristolbusbot-enrichment/locality_candidate_stage.py \
    /usr/local/libexec/bristolbusbot-enrichment/data_health.py \
    /usr/local/libexec/bristolbusbot-enrichment/blurb_automation.py \
    /usr/local/sbin/bbb-configure-timetable-delivery \
    /usr/local/sbin/bbb-configure-social-curation \
    /usr/local/libexec/bristolbusbot-timetable/timetable_delivery.py \
    /usr/local/libexec/bristolbusbot-timetable/timetable_promote.py \
    /usr/local/libexec/bristolbusbot-timetable/timetable_service_profile.py \
    /usr/local/libexec/bristolbusbot-timetable/timetable_allowances.json \
    /usr/local/libexec/bristolbusbot-timetable/timetable_manifest.py \
    /usr/local/libexec/bristolbusbot-timetable/timetable_editions.py \
    /usr/local/libexec/bristolbusbot-timetable/timetable_control.py \
    /usr/local/libexec/bristolbusbot-editorial/editorial_context.py \
    /usr/local/libexec/bristolbusbot-editorial/editorial_fetch.py \
    /usr/local/libexec/bristolbusbot-editorial/editorial_promote.py \
    /etc/sudoers.d/bristolbusbot-deploy \
    /etc/tmpfiles.d/bristolbusbot.conf \
    /etc/bristolbusbot/backup.json \
    /etc/bristolbusbot/locality-refresh-enabled \
    /etc/bristolbusbot/blurb.env \
    /etc/bristolbusbot/blurb-generation-enabled \
    "$enrichment_dir/fbribuses.json" \
    "$enrichment_dir/stop_localities.json" \
    "$enrichment_dir/stop_enrichment.json" \
    "$enrichment_dir/local_flavour.json" \
    "$enrichment_dir/route_details.json" \
    "$enrichment_dir/bus-descriptions.json" \
    "$enrichment_dir/waiting-descriptions.json" \
    "$enrichment_dir/depot-descriptions.json" \
    "$enrichment_dir/model-context.json" \
    "$social_config" \
    "$remote_home/bus-audit/publish_to_github.sh"
do
    backup_file "$destination"
done
backup_file /usr/local/libexec/bbb-backup-run

rollback() {
    code=$?
    trap - EXIT INT TERM
    if [ "$changed" -eq 1 ]; then
        /usr/bin/systemctl stop bbb-social-curation.timer \
            bbb-social-curation.service >/dev/null 2>&1 || true
        if [ "$social_db_migrated" -eq 1 ]; then
            for suffix in '' -wal -shm; do
                if [ -e "$social_db$suffix" ] && \
                   [ ! -e "$social_legacy_db$suffix" ]; then
                    mv "$social_db$suffix" "$social_legacy_db$suffix" || true
                fi
            done
        fi
        for unit in "$backup/new-units/"*; do
            test -e "$unit" || continue
            name=$(basename "$unit")
            /usr/bin/systemctl disable --now "$name" >/dev/null 2>&1 || true
            rm -f "/etc/systemd/system/$name"
        done
        cp -p "$backup/units/"* /etc/systemd/system/ 2>/dev/null || true
        if [ -f "$backup/file-map" ]; then
            while read -r name destination; do
                cp -p "$backup/files/$name" "$destination" || true
            done < "$backup/file-map"
        fi
        if [ -f "$backup/new-files" ]; then
            while read -r destination; do
                rm -f "$destination"
            done < "$backup/new-files"
        fi
        /usr/bin/systemctl daemon-reload || true
        /usr/bin/systemctl restart bbb-collector.service bbb-site.service bbb-bot.service bbb-tunnel.service || true
        if [ "$social_timer_enabled" -eq 1 ]; then
            /usr/bin/systemctl start bbb-social-curation.timer || true
        fi
    fi
    echo "unified deploy installation failed; previous units were restored" >&2
    exit "$code"
}
trap rollback EXIT INT TERM

wait_collector() {
    tries=0
    while [ "$tries" -lt 18 ]; do
        if /usr/local/libexec/bbb-verify-collector-state --max-poll-age 180 --skip-audit-check >/dev/null 2>&1; then
            return 0
        fi
        tries=$((tries + 1))
        sleep 5
    done
    return 1
}

wait_site() {
    tries=0
    while [ "$tries" -lt 30 ]; do
        if /usr/bin/python3 -c 'import json,urllib.request; d=json.load(urllib.request.urlopen("http://127.0.0.1:5002/healthz", timeout=10)); assert d.get("status") in ("ok", "warn")' >/dev/null 2>&1; then
            return 0
        fi
        tries=$((tries + 1))
        sleep 2
    done
    return 1
}

wait_bot() {
    tries=0
    while [ "$tries" -lt 30 ]; do
        if /usr/local/libexec/bbb-enrichment-layout validate --quiet >/dev/null 2>&1 && \
           /usr/bin/python3 -c 'import json,urllib.request; d=json.load(urllib.request.urlopen("http://127.0.0.1:3010/api/health", timeout=10)); h=d["details"]["healthData"]; e=h["application"]["editorialContext"]; n=h["application"]["enrichmentData"]; assert d.get("success") is True and d.get("runtime") == "systemd" and e.get("loaded") is True and h["database"]["timetable"]["connected"] is True and h["database"]["appData"]["connected"] is True and n["fleet"]["loaded"] is True and n["fleet"]["records"] == h["application"]["state"]["busDetailsLoaded"] and n["localities"]["loaded"] is True and n["localities"]["records"] > 0' >/dev/null 2>&1; then
            return 0
        fi
        tries=$((tries + 1))
        sleep 2
    done
    return 1
}

wait_public_site() {
    tries=0
    while [ "$tries" -lt 15 ]; do
        if /usr/bin/curl -fsS --max-time 10 https://bristolbuses.live/healthz >/dev/null 2>&1; then
            return 0
        fi
        tries=$((tries + 1))
        sleep 2
    done
    return 1
}

changed=1
if /usr/bin/systemctl is-enabled --quiet bbb-social-curation.timer; then
    social_timer_enabled=1
fi
/usr/bin/systemctl stop bbb-social-curation.timer \
    bbb-social-curation.service >/dev/null 2>&1 || true
install -o "$deploy_user" -g "$deploy_user" -m 0750 -d "$social_state_dir"
if [ -L "$research_export_dir" ] || \
   { [ -e "$research_export_dir" ] && [ ! -d "$research_export_dir" ]; }; then
    echo "unsafe private research export directory" >&2
    exit 1
fi
install -o "$deploy_user" -g "$deploy_user" -m 0700 -d "$research_export_dir"
if [ -e "$social_legacy_db" ] || [ -L "$social_legacy_db" ]; then
    if [ -e "$social_db" ] || [ -L "$social_db" ]; then
        echo "both legacy and durable social databases exist" >&2
        exit 1
    fi
    if [ -L "$social_legacy_db" ] || [ ! -f "$social_legacy_db" ]; then
        echo "legacy social database is not a regular file" >&2
        exit 1
    fi
    for suffix in -wal -shm; do
        if [ -L "$social_legacy_db$suffix" ]; then
            echo "legacy social database sidecar is a symlink" >&2
            exit 1
        fi
        if [ -e "$social_legacy_db$suffix" ]; then
            test -f "$social_legacy_db$suffix"
        fi
    done
    mv "$social_legacy_db" "$social_db"
    social_db_migrated=1
    for suffix in -wal -shm; do
        if [ -e "$social_legacy_db$suffix" ]; then
            mv "$social_legacy_db$suffix" "$social_db$suffix"
        fi
    done
    chown "$deploy_user:$deploy_user" "$social_db"
    for suffix in -wal -shm; do
        if [ -e "$social_db$suffix" ]; then
            chown "$deploy_user:$deploy_user" "$social_db$suffix"
        fi
    done
    chmod 0600 "$social_db"
fi
if [ -e "$social_config" ] || [ -L "$social_config" ]; then
    /usr/bin/python3 - "$social_config" <<'PY'
import os
import stat
import sys
from pathlib import Path

path = Path(sys.argv[1])
info = path.lstat()
if not stat.S_ISREG(info.st_mode):
    raise SystemExit("social configuration is not a regular file")
old = "BBB_SOCIAL_DB=/var/lib/bristolbusbot/social.db\n"
new = "BBB_SOCIAL_DB=/var/lib/bristolbusbot/social/social.db\n"
text = path.read_text(encoding="utf-8")
old_count = text.count(old)
new_count = text.count(new)
if (old_count, new_count) == (1, 0):
    candidate = path.with_name(".social.env.migration")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(candidate, flags, stat.S_IMODE(info.st_mode))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text.replace(old, new))
            handle.flush()
            os.fsync(handle.fileno())
        os.chown(candidate, info.st_uid, info.st_gid)
        os.chmod(candidate, stat.S_IMODE(info.st_mode))
        os.replace(candidate, path)
    finally:
        candidate.unlink(missing_ok=True)
elif (old_count, new_count) != (0, 1):
    raise SystemExit("social configuration has an unexpected database path")
PY
    /usr/bin/python3 "$stage/validate_production_config.py" social
fi
install -o root -g root -m 0755 "$stage/deploy_control.sh" /usr/local/sbin/bbb-deploy-control
install -o root -g root -m 0755 "$stage/backup.py" /usr/local/sbin/bbb-backup
install -o root -g root -m 0755 "$stage/run_backup.sh" /usr/local/libexec/bbb-backup-run
install -o root -g root -m 0755 "$stage/timetable_control.py" /usr/local/sbin/bbb-timetable-control
install -o root -g root -m 0755 "$stage/validate_production_config.py" /usr/local/libexec/bbb-validate-config
install -o root -g root -m 0755 "$stage/verify_release.py" /usr/local/libexec/bbb-verify-release
install -o root -g root -m 0755 "$stage/verify_collector_state.py" /usr/local/libexec/bbb-verify-collector-state
install -o root -g root -m 0755 "$stage/run_audit_rollup.sh" /usr/local/libexec/bbb-audit-rollup
install -o root -g root -m 0755 "$stage/run_recorded_job.py" /usr/local/libexec/bbb-run-recorded-job
install -o root -g root -m 0644 "$stage/audit_operators.py" /usr/local/libexec/audit_operators.py
install -o root -g root -m 0755 "$stage/aggregate_health.py" /usr/local/libexec/bbb-aggregate-health
install -o root -g root -m 0755 "$stage/sample_resources.py" /usr/local/libexec/bbb-sample-resources
install -o root -g root -m 0755 "$stage/data_health.py" /usr/local/libexec/bbb-data-health
install -o root -g root -m 0755 "$stage/collector_anomaly_report.py" /usr/local/libexec/bbb-collector-anomaly
install -o root -g root -m 0755 "$stage/evidence_pack.py" /usr/local/bin/bbb-evidence-pack
install -o root -g root -m 0755 "$stage/collector_research_export.py" /usr/local/bin/bbb-collector-research-export
install -o root -g root -m 0755 "$stage/audit_origin_backfill.py" /usr/local/libexec/bbb-audit-origin-backfill
install -o root -g root -m 0755 "$stage/audit_final_backfill.py" /usr/local/libexec/bbb-audit-final-backfill
install -o root -g root -m 0755 "$stage/enrichment_layout.py" /usr/local/libexec/bbb-enrichment-layout
install -o root -g root -m 0755 "$stage/blurb_review.sh" /usr/local/bin/bbb-blurb-review
install -o root -g root -m 0755 "$stage/configure_blurb_generation.py" /usr/local/sbin/bbb-configure-blurb-generation
install -o root -g root -m 0755 -d /usr/local/libexec/bristolbusbot-enrichment
install -o root -g root -m 0644 "$stage/data_promotion.py" /usr/local/libexec/bristolbusbot-enrichment/data_promotion.py
install -o root -g root -m 0644 "$stage/enrichment_contracts.py" /usr/local/libexec/bristolbusbot-enrichment/enrichment_contracts.py
install -o root -g root -m 0755 "$stage/enrichment_promote.py" /usr/local/libexec/bristolbusbot-enrichment/enrichment_promote.py
install -o root -g root -m 0755 "$stage/update_fleet_data.py" /usr/local/libexec/bristolbusbot-enrichment/update_fleet_data.py
install -o root -g root -m 0755 "$stage/fleet_candidate_stage.py" /usr/local/libexec/bristolbusbot-enrichment/fleet_candidate_stage.py
install -o root -g root -m 0755 "$stage/geocode_stops.py" /usr/local/libexec/bristolbusbot-enrichment/geocode_stops.py
install -o root -g root -m 0755 "$stage/locality_candidate_stage.py" /usr/local/libexec/bristolbusbot-enrichment/locality_candidate_stage.py
install -o root -g root -m 0644 "$stage/data_health.py" /usr/local/libexec/bristolbusbot-enrichment/data_health.py
install -o root -g root -m 0755 "$stage/blurb_automation.py" /usr/local/libexec/bristolbusbot-enrichment/blurb_automation.py
install -o root -g root -m 0755 "$stage/configure_timetable_delivery.py" /usr/local/sbin/bbb-configure-timetable-delivery
install -o root -g root -m 0755 "$stage/configure_social_curation.py" /usr/local/sbin/bbb-configure-social-curation
install -o root -g root -m 0755 -d /usr/local/libexec/bristolbusbot-timetable
install -o root -g root -m 0755 "$stage/timetable_delivery.py" /usr/local/libexec/bristolbusbot-timetable/timetable_delivery.py
install -o root -g root -m 0755 "$stage/timetable_promote.py" /usr/local/libexec/bristolbusbot-timetable/timetable_promote.py
install -o root -g root -m 0644 "$stage/timetable_service_profile.py" /usr/local/libexec/bristolbusbot-timetable/timetable_service_profile.py
install -o root -g root -m 0644 "$stage/timetable_allowances.json" /usr/local/libexec/bristolbusbot-timetable/timetable_allowances.json
install -o root -g root -m 0644 "$stage/timetable_manifest.py" /usr/local/libexec/bristolbusbot-timetable/timetable_manifest.py
install -o root -g root -m 0644 "$stage/timetable_editions.py" /usr/local/libexec/bristolbusbot-timetable/timetable_editions.py
install -o root -g root -m 0644 "$stage/timetable_control.py" /usr/local/libexec/bristolbusbot-timetable/timetable_control.py
install -o root -g root -m 0755 -d /usr/local/libexec/bristolbusbot-editorial
install -o root -g root -m 0644 "$stage/editorial_context.py" /usr/local/libexec/bristolbusbot-editorial/editorial_context.py
install -o root -g root -m 0755 "$stage/editorial_fetch.py" /usr/local/libexec/bristolbusbot-editorial/editorial_fetch.py
install -o root -g root -m 0755 "$stage/editorial_promote.py" /usr/local/libexec/bristolbusbot-editorial/editorial_promote.py

install -o root -g root -m 0440 "$stage/sudoers/bristolbusbot-deploy" /etc/sudoers.d/bristolbusbot-deploy.new
/usr/sbin/visudo -cf /etc/sudoers.d/bristolbusbot-deploy.new
mv -f /etc/sudoers.d/bristolbusbot-deploy.new /etc/sudoers.d/bristolbusbot-deploy

install -o "$deploy_user" -g "$deploy_user" -m 0755 "$stage/publish_to_github.sh" "$remote_home/bus-audit/publish_to_github.sh"
# The collector reads its unit file, its drop-ins and its environment file at
# start; nothing else in this layout. Restart it only if one of those changed
# (planning #143). The fingerprint is a hash; the files are never printed.
collector_fingerprint() {
    for file in /etc/systemd/system/bbb-collector.service \
                /etc/systemd/system/bbb-collector.service.d/* \
                /etc/bristolbusbot/collector.env; do
        if [ -f "$file" ]; then
            printf '%s\n' "$file"
            /usr/bin/sha256sum < "$file"
        fi
    done | /usr/bin/sha256sum
}
collector_unit_before=$(collector_fingerprint)
# Never let git pack the published-audit repository by itself on the Pi. An
# unbounded repack of it ran the Pi out of memory on 17 Nov 2026 and the Pi
# restarted. git's default (gc.auto 6700) would eventually trigger the same
# thing from a publish commit, so automatic gc is switched off explicitly.
if [ -d "$remote_home/bus-audit-repo/.git" ]; then
    /usr/sbin/runuser -u "$deploy_user" -- git -C "$remote_home/bus-audit-repo" config gc.auto 0
fi
for unit in "$stage/systemd"/*.service "$stage/systemd"/*.timer; do
    install -o root -g root -m 0644 "$unit" "/etc/systemd/system/$(basename "$unit")"
done
install -o root -g root -m 0644 "$stage/tmpfiles/bristolbusbot.conf" /etc/tmpfiles.d/bristolbusbot.conf
# bbb-heavy (#139) was removed: no manual heavy work runs on the Pi
# (AGENTS.md, "The Pi is production. Nothing else."). Remove any old copy.
rm -f /usr/local/bin/bbb-heavy
# Planning #139: BFQ so the collector's disk weight and idle IO priority
# take effect. Applied now and on every boot or new disk.
install -o root -g root -m 0644 "$stage/udev/60-bristolbusbot-io-scheduler.rules" /etc/udev/rules.d/60-bristolbusbot-io-scheduler.rules
/usr/bin/udevadm control --reload
for scheduler in /sys/block/sd*/queue/scheduler; do
    if [ -w "$scheduler" ] && grep -qw bfq "$scheduler"; then
        echo bfq > "$scheduler"
    fi
done
for shared_lock in \
    /run/lock/bristolbusbot/heavy-io.lock \
    /run/lock/bristolbusbot/editorial.lock
do
    if [ -L "$shared_lock" ] || { [ -e "$shared_lock" ] && [ ! -f "$shared_lock" ]; }; then
        echo "unsafe shared lock path: $shared_lock" >&2
        exit 1
    fi
    if [ -e "$shared_lock" ]; then
        chown "$deploy_user:$deploy_user" "$shared_lock"
        chmod 0660 "$shared_lock"
    fi
done
/usr/bin/systemd-tmpfiles --create /etc/tmpfiles.d/bristolbusbot.conf
install -o "$deploy_user" -g "$deploy_user" -m 0750 -d "$enrichment_dir/incoming"
/usr/local/libexec/bbb-enrichment-layout migrate \
    --source "$bot_migration_source" \
    --source "$site_migration_source" \
    --source "$stage" \
    --destination "$enrichment_dir" \
    --backup-config /etc/bristolbusbot/backup.json \
    --owner "$deploy_user" >/dev/null
/usr/bin/python3 /usr/local/sbin/bbb-configure-blurb-generation \
    --owner "$deploy_user"
if [ ! -e /var/lib/bristolbusbot-editorial/editorial-context.json ]; then
    install -o root -g "$deploy_user" -m 0640 \
        "$stage/editorial-context.json" \
        /var/lib/bristolbusbot-editorial/editorial-context.json
fi
/usr/bin/python3 /usr/local/libexec/bristolbusbot-editorial/editorial_context.py \
    --file /var/lib/bristolbusbot-editorial/editorial-context.json >/dev/null

/usr/bin/systemctl daemon-reload
collector_unit_after=$(collector_fingerprint)
if [ "$collector_unit_before" != "$collector_unit_after" ] || \
   ! /usr/bin/systemctl is-active --quiet bbb-collector.service; then
    /usr/bin/systemctl restart bbb-collector.service
else
    echo "Collector settings unchanged; the collector was left running."
fi
if ! wait_collector; then echo "collector health wait exhausted" >&2; exit 1; fi
/usr/bin/systemctl restart bbb-site.service
if ! wait_site; then echo "site health wait exhausted" >&2; exit 1; fi
/usr/bin/systemctl restart bbb-bot.service
if ! wait_bot; then echo "bot health wait exhausted" >&2; exit 1; fi
/usr/bin/systemctl restart bbb-tunnel.service
/usr/bin/systemctl is-active --quiet bbb-collector.service bbb-site.service bbb-bot.service bbb-tunnel.service
if ! wait_public_site; then echo "public site health wait exhausted" >&2; exit 1; fi

if [ "$social_timer_enabled" -eq 1 ]; then
    /usr/bin/systemctl start bbb-social-curation.timer
fi

/usr/bin/systemctl enable --now bbb-editorial-refresh.timer
/usr/bin/systemctl enable --now bbb-data-health.timer
/usr/bin/systemctl enable --now bbb-timing-watch.timer
/usr/bin/systemctl enable --now bbb-collector-anomaly.timer
# Publishes descriptions approved by their checks; does nothing otherwise.
/usr/bin/systemctl enable --now bbb-blurb-promote.timer
# Nightly small data export (#152). Until its deploy key is set up it records
# "store_not_configured" and the daily update says so; nothing else waits on it.
/usr/bin/systemctl enable --now bbb-daily-export.timer
for timer in "$stage/systemd"/*.timer; do
    timer_name=$(basename "$timer")
    if [ "$timer_name" = bbb-timetable-shadow.timer ] && \
       ! /usr/bin/systemctl is-enabled --quiet "$timer_name"; then
        echo "Timetable shadow timer installed but left disabled until its root-only credential is configured."
        continue
    fi
    if [ "$timer_name" = bbb-social-curation.timer ] && \
       ! /usr/bin/systemctl is-enabled --quiet "$timer_name"; then
        echo "Social curation timer installed but left disabled until shadow and attended delivery pass."
        continue
    fi
    if [ "$timer_name" = bbb-fleet-refresh.timer ] && \
       ! /usr/bin/systemctl is-enabled --quiet "$timer_name"; then
        echo "Fleet refresh timer installed but left disabled until the first guarded promotion passes."
        continue
    fi
    if [ "$timer_name" = bbb-blurb-generate.timer ] && \
       ! /usr/bin/systemctl is-enabled --quiet "$timer_name"; then
        echo "Blurb generation timer installed but left disabled until an attended pending batch passes."
        continue
    fi
    /usr/bin/systemctl is-enabled --quiet "$timer_name"
    /usr/bin/systemctl is-active --quiet "$timer_name"
done

install -o root -g root -m 0644 /dev/null "$marker"
printf '%s\n' "installed=$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$marker"
changed=0
trap - EXIT INT TERM
echo "Unified deployment layout installed; all live health checks passed."

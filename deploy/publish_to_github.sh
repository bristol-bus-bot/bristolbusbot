#!/usr/bin/env bash
# Runs on the Pi after the separate networkless rollup. Exports the static
# JSON, copies it into the public repo clone and pushes. Outbound only.
# Routine success is folded into the daily update; failures alert immediately.
# Usage:  ./publish_to_github.sh

set -euo pipefail

REMOTE_HOME="${BBB_REMOTE_HOME:-$HOME}"
AUDIT_DIR="${BBB_PIPELINE_DIR:-$REMOTE_HOME/bristolbusbot/current/pipeline}"
AUDIT_SITE_DIR="${BBB_AUDIT_SITE_DIR:-/var/lib/bristolbusbot/pipeline/audit_site}"
PENDING_INTEGRATION="${BBB_AUDIT_INTEGRATION_PENDING:-/var/lib/bristolbusbot/collector/audit_integration.pending.json}"
PUBLISHED_INTEGRATION="$AUDIT_SITE_DIR/audit_integration.json"
REPO_DIR="${BBB_AUDIT_REPO_DIR:-$REMOTE_HOME/bus-audit-repo}"
DEPLOY_KEY="${BBB_AUDIT_DEPLOY_KEY:-$REMOTE_HOME/.ssh/bus_audit_deploy}"
ASSET_DIR="$AUDIT_DIR/audit_site_assets"
PY="$AUDIT_DIR/venv/bin/python3"
NOTIFY="${BBB_NOTIFY_SCRIPT:-$REMOTE_HOME/bin/notify_slack.sh}"
PROJECT="Bristol Bus Audit"

notify() { [ -x "$NOTIFY" ] && "$NOTIFY" "$1" || true; }
trap 'notify ":rotating_light: $PROJECT: nightly publish FAILED at line $LINENO. Check journalctl -u bbb-audit-publish.service"' ERR

export GIT_SSH_COMMAND="ssh -i $DEPLOY_KEY -o IdentitiesOnly=yes"

cd "$AUDIT_DIR"

BBB_AUDIT_SITE_DIR="$AUDIT_SITE_DIR" "$PY" audit_export.py

cd "$REPO_DIR"
git pull --ff-only origin main

install -m 0644 "$AUDIT_SITE_DIR/audit_data.json" docs/audit_data.json
if [ -f "$AUDIT_SITE_DIR/audit_summary.json" ]; then
    install -m 0644 "$AUDIT_SITE_DIR/audit_summary.json" docs/audit_summary.json
fi
# Stamp the page with a fingerprint of its script and styles, so a browser
# holding an older copy of either fetches the new one with the new page.
ASSET_VERSION="$(cat "$ASSET_DIR/app.js" "$ASSET_DIR/styles.css" | sha256sum | cut -c1-12)"
sed "s/__ASSET_VERSION__/$ASSET_VERSION/g" "$ASSET_DIR/index.html" > docs/index.html
chmod 0644 docs/index.html
install -m 0644 "$ASSET_DIR/app.js" docs/app.js
install -m 0644 "$ASSET_DIR/styles.css" docs/styles.css
install -m 0644 "$ASSET_DIR/favicon.svg" docs/favicon.svg
install -m 0644 "$ASSET_DIR/places.json" docs/places.json
install -m 0644 "$ASSET_DIR/robots.txt" docs/robots.txt
install -m 0644 "$ASSET_DIR/sitemap.xml" docs/sitemap.xml
install -m 0644 "$ASSET_DIR/og-card.png" docs/og-card.png
install -d -m 0755 docs/fonts
install -m 0644 "$ASSET_DIR/fonts/overpass-latin.woff2" docs/fonts/overpass-latin.woff2
install -m 0644 "$ASSET_DIR/fonts/jetbrains-mono-latin.woff2" docs/fonts/jetbrains-mono-latin.woff2
install -m 0644 "$AUDIT_DIR/LICENSE" LICENSE
install -m 0644 "$AUDIT_DIR/AUDIT_METHODOLOGY.md" AUDIT_METHODOLOGY.md
install -m 0644 "$ASSET_DIR/README.md" README.md

# Hourly files are rebuilt whole each night, so replace the folder.
if [ -d "$AUDIT_SITE_DIR/hourly" ]; then
    rm -rf docs/hourly
    install -d -m 0755 docs/hourly
    install -m 0644 "$AUDIT_SITE_DIR"/hourly/*.json docs/hourly/
fi

if [ -d "$AUDIT_SITE_DIR/segments" ]; then
    rm -rf docs/segments
    install -d -m 0755 docs/segments
    install -m 0644 "$AUDIT_SITE_DIR"/segments/*.json docs/segments/
fi

# Dated packs are immutable by default in the generator. Copy additions and
# checked corrections, but never delete an older public pack here.
if [ -d "$AUDIT_SITE_DIR/packs" ]; then
    install -d -m 0755 docs/packs
    cp -a "$AUDIT_SITE_DIR/packs/." docs/packs/
fi

CHANGED_PATHS=(
    LICENSE README.md AUDIT_METHODOLOGY.md
    docs/audit_data.json docs/index.html docs/app.js docs/styles.css
    docs/favicon.svg docs/places.json docs/robots.txt docs/sitemap.xml
    docs/og-card.png docs/fonts
)
if [ -f docs/audit_summary.json ]; then
    CHANGED_PATHS+=(docs/audit_summary.json)
fi
if [ -d docs/packs ]; then
    CHANGED_PATHS+=(docs/packs)
fi
if [ -d docs/hourly ]; then
    CHANGED_PATHS+=(docs/hourly)
fi
if [ -d docs/segments ]; then
    CHANGED_PATHS+=(docs/segments)
fi

if [ -n "$(git status --porcelain -- "${CHANGED_PATHS[@]}")" ]; then
    git add LICENSE README.md AUDIT_METHODOLOGY.md docs/audit_data.json docs/index.html docs/app.js docs/styles.css docs/favicon.svg docs/places.json docs/robots.txt docs/sitemap.xml docs/og-card.png docs/fonts
    if [ -f docs/audit_summary.json ]; then
        git add docs/audit_summary.json
    fi
    if [ -d docs/packs ]; then
        git add docs/packs
    fi
    if [ -d docs/hourly ]; then
        git add -A docs/hourly
    fi
    if [ -d docs/segments ]; then
        git add -A docs/segments
    fi
    git commit -m "Data update $(date -u +%Y-%m-%dT%H:%MZ)"
    git push origin main
    echo "Published."
    RESULT="nightly publish OK"
else
    UNPUSHED="$(git rev-list --count origin/main..HEAD)"
    if [ "$UNPUSHED" -gt 0 ]; then
        git push origin main
        echo "Published."
        RESULT="nightly publish OK"
    else
        echo "No change, nothing to push."
        RESULT="ran OK, no data change"
    fi
fi

# Promotion happens last.  The live site therefore never exposes a pending
# integration snapshot whose corresponding audit-site push failed.
UNPUSHED="$(git rev-list --count origin/main..HEAD)"
if [ "$UNPUSHED" -ne 0 ]; then
    echo "Refusing promotion: $UNPUSHED unpushed commit(s) remain on local main." >&2
fi
[ "$UNPUSHED" -eq 0 ]
cd "$AUDIT_DIR"
"$PY" audit_promote.py \
    --input "$PENDING_INTEGRATION" --output "$PUBLISHED_INTEGRATION"
echo "$PROJECT: $RESULT."

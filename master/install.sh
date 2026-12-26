#!/usr/bin/env bash
# Installe ou met à jour dev-template-master depuis un commit de ce dépôt (sudo requis). Idempotent.
#   master/install.sh [REF]      # /etc/dev-template-master/master.env doit exister (voir master.env.example)
set -euo pipefail
cd "$(dirname "$0")/.."; ref=${1:-HEAD}; dst=/opt/dev-template-master
[[ -f /etc/dev-template-master/master.env ]] || { echo "✗ /etc/dev-template-master/master.env absent"; exit 1; }
sha=$(git rev-parse "$ref"); work=$(mktemp -d); trap 'rm -rf "$work"' EXIT
git archive "$sha" | tar -x -C "$work"
git describe --tags --always "$sha" > "$work/VERSION"
(cd "$work" && python3 -m unittest discover -s master/tests >/dev/null 2>&1) || { echo "✗ tests du master en échec"; exit 1; }
find "$work" -name __pycache__ -prune -exec rm -rf {} +
sudo rm -rf "$dst.new"; sudo cp -r "$work" "$dst.new"; sudo chown -R root:root "$dst.new"; sudo chmod -R u=rwX,go=rX "$dst.new"
sudo install -d -o ubuntu -g ubuntu -m 0750 /var/lib/dev-template-master
sudo rm -rf "$dst.old"; [[ -d $dst ]] && sudo mv -T "$dst" "$dst.old"; sudo mv -T "$dst.new" "$dst"
sudo install -m 0644 "$dst/master/dev-template-master.service" /etc/systemd/system/dev-template-master.service
printf '#!/bin/sh\nexec /usr/bin/python3 %s/master/master.py --env /etc/dev-template-master/master.env "${@:-status}"\n' "$dst" | sudo install -m 0755 /dev/stdin /usr/local/bin/dev-template-master
sudo systemctl daemon-reload; sudo systemctl enable dev-template-master.service
if systemctl is-active -q dev-template-master; then sudo systemctl restart dev-template-master; fi
echo "✓ installé : $(cat $dst/VERSION)"

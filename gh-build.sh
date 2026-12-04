#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-3-Clause
# Copyright 2026 Nitrux Latinoamericana S.C. <hello@nxos.org>

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"
export DEBIAN_FRONTEND=noninteractive

apt-get update -qq
apt-get install -y --no-install-recommends equivs git devscripts lintian
mk-build-deps --install --remove --tool "apt-get --yes --no-install-recommends" debian/control
debuild -b -uc -us

for package in "$ROOT_DIR"/../eacv2-openrc_*.deb; do
    [ -f "$package" ] || continue
    mv -- "$package" "$ROOT_DIR/"
done

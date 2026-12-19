#!/bin/bash
# Keep the already-configured QEMU network across boots without probing cloud metadata.
set -euo pipefail

[[ $EUID == 0 ]]
[[ -s /etc/netplan/50-cloud-init.yaml ]]
systemctl is-enabled --quiet systemd-networkd
systemctl is-active --quiet systemd-networkd
systemctl is-active --quiet ssh
netplan get ethernets >/dev/null
test -d /etc/cloud
install -m 644 /dev/null /etc/cloud/cloud-init.disabled
printf '%s\n' 'Cloud-init отключён на последующие загрузки постоянной QEMU.'

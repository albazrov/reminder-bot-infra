"""Add a DNS readiness check to the existing Squid LaunchAgent."""

import argparse
import plistlib
from pathlib import Path


LABEL = "org.reminderbot.pilot-squid"
SQUID = "/opt/homebrew/opt/squid/sbin/squid"
DNS_GATE = """\
until /usr/bin/grep -Eq '^nameserver[[:space:]]+' /etc/resolv.conf &&
      /usr/bin/dscacheutil -q host -a name chatgpt.com | /usr/bin/grep -q '^ip_address:'; do
    /bin/sleep 3
done
exec "$@"
"""
LAUNCH = ["/bin/sh", "-ec", DNS_GATE, "sh"]


def with_dns_gate(profile):
    if profile.get("Label") != LABEL:
        raise ValueError(f"Expected LaunchAgent {LABEL}")
    args = profile.get("ProgramArguments") or []
    if args[:len(LAUNCH)] == LAUNCH:
        return profile
    if len(args) != 4 or args[:3] != [SQUID, "-N", "-f"]:
        raise ValueError("Unexpected Squid startup command")
    return {**profile, "ProgramArguments": [*LAUNCH, *args]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    options = parser.parse_args()
    with options.source.open("rb") as source:
        profile = plistlib.load(source)
    with options.output.open("xb") as output:
        plistlib.dump(with_dns_gate(profile), output)

#!/bin/sh
# Wrapper for campaign.sh subcommands: run the subcommand and ensure the last
# stdout line is a JSON object, which the crucible engine requires of command tasks.
set -u
rc=0
sh campaign.sh "$@" || rc=$?
if [ $rc -eq 0 ]; then
    echo '{}'
else
    echo '{"status":"fail"}'
    exit $rc
fi

#!/bin/bash
# Set (or create) a SIP user's password in the running MySQL container.
# Usage: scripts/set-sip-password.sh <user> <new-password>
# Example: scripts/set-sip-password.sh 1001 'S3cret-1001'
set -euo pipefail

if [ $# -ne 2 ]; then
    echo "Usage: $0 <user> <new-password>" >&2
    exit 1
fi

user="$1"
if ! [[ "$user" =~ ^[A-Za-z0-9._-]+$ ]]; then
    echo "Invalid user name: $user" >&2
    exit 1
fi
pass="$(printf '%s' "$2" | sed -e 's/\\/\\\\/g' -e "s/'/''/g")"

docker exec -i voip-lab-mysql sh -c 'mysql --user=root --password="$MYSQL_ROOT_PASSWORD" "$MYSQL_DATABASE"' <<SQL
INSERT INTO subscriber (username, domain, password)
VALUES ('${user}', '', '${pass}')
ON DUPLICATE KEY UPDATE password = VALUES(password);
SQL
echo "Password for SIP user ${user} updated. Re-register the softphone with the new password."

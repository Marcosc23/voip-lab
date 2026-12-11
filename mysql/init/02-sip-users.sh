#!/bin/bash
# Creates the SIP test users 1001 and 1002 with the passwords from .env.
# Runs automatically (only) on the first start of the MySQL container.
set -euo pipefail

sql_escape() { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e "s/'/''/g"; }

for user in 1001 1002; do
    var="SIP_PASSWORD_${user}"
    pass="$(sql_escape "${!var}")"
    echo "voip-lab: creating SIP user ${user}"
    mysql --user=root --password="${MYSQL_ROOT_PASSWORD}" "${MYSQL_DATABASE}" <<SQL
INSERT INTO subscriber (username, domain, password)
VALUES ('${user}', '', '${pass}')
ON DUPLICATE KEY UPDATE password = VALUES(password);
SQL
done

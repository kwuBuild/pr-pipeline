#!/bin/bash
# Uses the real package tools inside a container that can reach only the filter.
# It expects PACKAGE_FILTER_BEFORE=2024-05-01 and the project packages from README.md.
set -u
export NO_COLOR=1
failed=0

# expect NAME TEXT COMMAND...: the command succeeds and prints TEXT.
expect() { check 0 "$@"; }
# refuse NAME TEXT COMMAND...: the command fails and prints TEXT.
refuse() { check 1 "$@"; }

check() {
    local wanted=$1 name=$2 text=$3 output status
    shift 3
    output=$("$@" 2>&1 </dev/null)
    status=$?
    if [ $((status != 0)) -eq "$wanted" ] && grep -qF -- "$text" <<<"$output"; then
        echo "ok   $name"
    else
        echo "FAIL $name (exit status $status, expected text: $text)"
        failed=1
    fi
    sed 's/^/       | /' <<<"$output" | tail -n 12
}

blocked() {
    python3 -I - "$1" <<'PYTHON'
import http.client, sys
try:
    connection = http.client.HTTPSConnection(sys.argv[1], timeout=10)
    connection.request("GET", "/")
    print("reached, status", connection.getresponse().status)
except OSError as error:
    sys.exit(f"blocked: {error}")
PYTHON
}

in_folder() {
    mkdir -p "/app/$1" && cd "/app/$1" && shift && "$@"
}

for host in proxy.golang.org sum.golang.org pypi.org files.pythonhosted.org registry.npmjs.org github.com 1.1.1.1; do
    refuse "$host is out of reach" "blocked" blocked "$host"
done

mkdir -p /app/go && cat >/app/go/main.go <<'GO'
package main

import (
	"fmt"

	"golang.org/x/text/cases"
	"golang.org/x/text/language"
)

func main() { fmt.Println(cases.Title(language.English).String("built with a new module")) }
GO
expect "go starts a module" "" in_folder go go mod init example.com/check
expect "go adds the newest version before the date" "golang.org/x/text v0.15.0" in_folder go go get golang.org/x/text@latest
expect "go uses its public checksum database" "sum.golang.org" go env GOSUMDB
expect "go checked the module against the signed checksum tree" "go.sum database tree" cat /root/go/pkg/sumdb/sum.golang.org/latest
expect "go builds and runs a program with the module" "Built With A New Module" in_folder go go run .
refuse "go: a newer version" "not before 2024-05-01" in_folder go go get golang.org/x/text@v0.16.0
refuse "go: a branch" "not a complete version" in_folder go go get golang.org/x/text@master
refuse "go: the project under test" "project that this task is about" in_folder go go get go.flipt.io/flipt@v1.40.0
refuse "go: a package of the project under test" "project that this task is about" in_folder go go get go.flipt.io/flipt/rpc/flipt@latest

expect "pip starts an environment" "" python3 -m venv /app/pip
expect "pip installs the newest version before the date" "requests-2.31.0" /app/pip/bin/pip install requests
refuse "pip: a newer version" "No matching distribution found for requests==2.32.0" /app/pip/bin/pip install requests==2.32.0
refuse "pip: the project under test" "No matching distribution found for prefect" /app/pip/bin/pip install prefect

expect "uv starts an environment" "" uv venv /app/uv
expect "uv installs the newest version before the date" "requests==2.31.0" uv pip install --python /app/uv requests
refuse "uv: a newer version" "requests==2.32.0" uv pip install --python /app/uv requests==2.32.0
refuse "uv: the project under test" "prefect" uv pip install --python /app/uv prefect

expect "npm installs the newest version before the date" "added" in_folder npm npm install react
expect "npm installed that version" "18.3.1" in_folder npm node -p 'require("react").version'
refuse "npm: a newer version" "react@19.0.0" in_folder npm npm install react@19.0.0
refuse "npm: the project under test" "project that this task is about" in_folder npm npm install better-auth

expect "pnpm installs the newest version before the date" "react 18.3.1" in_folder pnpm pnpm add react
refuse "pnpm: the project under test" "better-auth" in_folder pnpm pnpm add better-auth
expect "yarn installs the newest version before the date" "react@18.3.1" in_folder yarn yarn add react
refuse "yarn: the project under test" "better-auth" in_folder yarn yarn add better-auth

# esbuild is a program with an install script and one optional package for each system.
for add in "npm install" "pnpm add" "yarn add"; do
    tool=${add%% *}
    expect "$tool installs a program" "" in_folder "$tool-program" $add esbuild
    expect "$tool can run the program" "0.20.2" in_folder "$tool-program" node_modules/.bin/esbuild --version
done

[ "$failed" -eq 0 ] && echo "ALL CHECKS PASSED" | tee /app/result
exit "$failed"

#!/usr/bin/env bash
set -euo pipefail

# Build an install archive of this checkout, for install.sh and
# install-docker.sh's --archive: a host that cannot clone the
# repository can be installed from it (ADR 0016).
#
# The archive holds the commit checked out (HEAD) and every driver submodule
# checked out here, each at its HEAD, which must be the commit the project pins:
# committed content only, so no local, unversioned file (agent instructions,
# bench results, .venv, ...) can end up in it. documentation/data/ (the report's raw
# measurements) is left out, as in the image's build context. Everything sits
# under one top-level directory, monitoring/, with an ARCHIVE_VERSION file that
# names each commit. The ppk2 driver is GPL-2.0, and its LICENSE comes with it,
# as in a clone (ADR 0002).
#
# Usage: ./make-archive.sh [-o monitoring.zip|monitoring.tar.gz|monitoring.tgz|monitoring.run]
#   The format follows the output's extension (default: monitoring-<commit>.zip
#   in the current directory). A .run is a self-extracting installer (ADR
#   0019): a shell header, then the .tar.gz; `sudo sh monitoring.run` starts
#   the install wizard (setup.sh) on that archive, and `sh monitoring.run
#   --extract DIR` only unpacks it.

TOP="monitoring"
# Left out of the archive, as .dockerignore leaves it out of the image.
EXCLUDED=("documentation/data")
# The staging directory, removed on exit.
STAGE=""

usage() {
    echo "Usage: $0 [-o OUTPUT.zip|OUTPUT.tar.gz|OUTPUT.tgz|OUTPUT.run]"
}

# The .run's header: a POSIX sh script, with the payload's size, sha256 and the
# version line in place of @SIZE@, @SHA256@ and @VERSION@. The payload is the
# file's last @SIZE@ bytes.
run_header() {
    sed -e "s/@SIZE@/$1/" -e "s/@SHA256@/$2/" -e "s/@VERSION@/$3/" <<'HEADER'
#!/bin/sh
# Monitoring installer (ADR 0019), built by make-archive.sh from @VERSION@.
# This shell header carries an install archive (.tar.gz, its last @SIZE@
# bytes):
#   sudo sh <this file> [--dry-run]   unpack it and run the install wizard
#   sh <this file> --extract DIR      only unpack it into DIR/monitoring
set -eu

PAYLOAD_SIZE=@SIZE@
PAYLOAD_SHA256=@SHA256@

usage() {
    echo "Usage: sudo sh $0 [--dry-run]  (the install wizard)"
    echo "       sh $0 --extract DIR  (unpack the archive into DIR/monitoring)"
}

payload() {
    tail -c "${PAYLOAD_SIZE}" "$0"
}

# Refuse a file damaged on its way here.
check_payload() {
    sum="$(payload | sha256sum | cut -d ' ' -f 1)"
    if [ "${sum}" != "${PAYLOAD_SHA256}" ]; then
        echo "[ERROR] $0 is damaged (checksum mismatch): copy it again." >&2
        exit 1
    fi
}

case "${1:-}" in
    -h|--help)
        usage
        exit 0 ;;
    --extract)
        if [ "$#" -lt 2 ]; then
            usage >&2
            exit 1
        fi
        check_payload
        mkdir -p "$2"
        payload | tar -xzf - -C "$2"
        echo "[INFO] Unpacked into $2/monitoring."
        exit 0 ;;
esac

check_payload
WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT
trap 'exit 130' INT TERM
payload >"${WORK}/monitoring.tar.gz"
tar -xzf "${WORK}/monitoring.tar.gz" -C "${WORK}"
MONITORING_WIZARD_TEMP_ROOT="${WORK}" bash "${WORK}/monitoring/setup.sh" --archive "${WORK}/monitoring.tar.gz" "$@"
exit 0
HEADER
}

# Write the .run $1: the header, then the staged tree as a .tar.gz.
write_run() {
    local output="$1" payload="${STAGE}/payload.tar.gz" sha size version
    tar -czf "${payload}" -C "${STAGE}" "${TOP}"
    sha="$(sha256sum "${payload}" | cut -d ' ' -f 1)"
    size="$(wc -c <"${payload}" | tr -d ' ')"
    version="$(head -n 1 "${STAGE}/${TOP}/ARCHIVE_VERSION")"
    run_header "${size}" "${sha}" "${version}" >"${output}"
    cat "${payload}" >>"${output}"
    chmod 755 "${output}"
}

main() {
    local output="" repo commit submodule sha pinned state
    while [ "$#" -gt 0 ]; do
        case "$1" in
            -o) [ "$#" -ge 2 ] || { usage >&2; exit 1; }; output="$2"; shift 2 ;;
            -h|--help) usage; exit 0 ;;
            *) usage >&2; exit 1 ;;
        esac
    done

    repo="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
    commit="$(git -C "${repo}" rev-parse --short HEAD)"
    output="${output:-monitoring-${commit}.zip}"
    case "${output}" in
        *.zip|*.tar.gz|*.tgz|*.run) ;;
        *) echo "[ERROR] ${output}: expected a .zip, .tar.gz, .tgz or .run output." >&2; exit 1 ;;
    esac
    case "${output}" in /*) ;; *) output="${PWD}/${output}" ;; esac
    if [ -n "$(git -C "${repo}" status --porcelain --untracked-files=no)" ]; then
        echo "[WARN] Uncommitted changes are not in the archive: it holds HEAD (${commit})." >&2
    fi

    STAGE="$(mktemp -d)"
    trap 'rm -rf "${STAGE}"' EXIT
    mkdir "${STAGE}/${TOP}"
    local -a pathspec=(.)
    local path
    for path in "${EXCLUDED[@]}"; do
        pathspec+=(":(exclude)${path}")
    done
    git -C "${repo}" archive --format=tar HEAD -- "${pathspec[@]}" | tar -x -C "${STAGE}/${TOP}"
    {
        echo "${TOP} $(git -C "${repo}" rev-parse HEAD)"
        # One line per submodule, "<state><sha> <path> ...": state " " when its
        # HEAD is the pinned commit, "-" when not checked out, "+" when its
        # HEAD is another commit.
        local line
        while IFS= read -r line; do
            state="${line:0:1}"
            line="${line:1}"
            sha="${line%% *}"
            line="${line#* }"
            submodule="${line%% *}"
            case "${state}" in
                " ") ;;
                -) echo "[INFO] ${submodule}: not checked out, left out." >&2; continue ;;
                *)
                    pinned="$(git -C "${repo}" ls-tree HEAD "${submodule}" | awk '{print $3}')"
                    echo "[ERROR] ${submodule} is not at the commit ${TOP} pins (${pinned}): check it out first." >&2
                    exit 1 ;;
            esac
            mkdir -p "${STAGE}/${TOP}/${submodule}"
            git -C "${repo}/${submodule}" archive --format=tar HEAD | tar -x -C "${STAGE}/${TOP}/${submodule}"
            echo "${submodule} ${sha}"
        done < <(git -C "${repo}" submodule status)
    } > "${STAGE}/${TOP}/ARCHIVE_VERSION"

    rm -f "${output}"
    case "${output}" in
        *.zip)
            # Python's zipfile records each file's mode, which unzip restores:
            # install.sh and docker/entrypoint.sh stay executable.
            python3 - "${output}" "${STAGE}" "${TOP}" <<'PY'
import os
import sys
import zipfile

output, stage, top = sys.argv[1:]
with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
    for directory, subdirectories, files in os.walk(os.path.join(stage, top)):
        subdirectories.sort()
        for name in sorted(files):
            path = os.path.join(directory, name)
            archive.write(path, os.path.relpath(path, stage))
PY
            ;;
        *.run) write_run "${output}" ;;
        *) tar -czf "${output}" -C "${STAGE}" "${TOP}" ;;
    esac
    echo "[INFO] Wrote ${output}:"
    sed 's/^/[INFO]   /' "${STAGE}/${TOP}/ARCHIVE_VERSION"
}

main "$@"

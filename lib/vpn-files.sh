#!/bin/sh
# Shared helper for locating the VPN configuration to use.
#
# find_vpn_file DIR EXT NAME...
#   Prints the path of the first existing NAME inside DIR (new names first,
#   then legacy ones), otherwise the first non-hidden *.EXT file in DIR in
#   alphabetical order. Prints nothing when there is none. Always returns 0 so
#   callers running under `set -e` do not abort.
find_vpn_file() {
    _dir=$1
    _ext=$2
    shift 2
    for _name in "$@"; do
        if [ -f "$_dir/$_name" ]; then
            printf '%s\n' "$_dir/$_name"
            return 0
        fi
    done
    for _candidate in "$_dir"/*."$_ext"; do
        [ -f "$_candidate" ] || continue
        case "${_candidate##*/}" in
            .*) continue ;;
        esac
        printf '%s\n' "$_candidate"
        return 0
    done
    return 0
}

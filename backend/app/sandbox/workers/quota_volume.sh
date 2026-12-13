#!/usr/bin/env bash
# Runs on the trusted Linux VM via SSH. Container users cannot edit this namespace.
set -euo pipefail
export LC_ALL=C
umask 077

root=$1
operation=$2
scope=$3
bytes=$4
inodes=$5
budget=$6
reserve=$7
slots=$8

fail() { printf '%s\n' "$1" >&2; exit 1; }
[[ "$scope" =~ ^(run|validation|extension|download)-[1-9][0-9]{0,18}-[1-9][0-9]{0,18}(-[a-f0-9]{32})?$ ]] || fail invalid_scope
[[ $(realpath -e -- "$root") = "$root" && $(stat -c '%u:%a' -- "$root") = 0:700 ]] || fail unsafe_root
[[ $EUID = 0 ]] || fail privileged_manager_required
exec 9>"$root/.quota.lock"
flock -x -w 15 9 || fail quota_busy

allocation=$root/$scope
image=$allocation/data.ext4
volume=$allocation/volume
layout=$allocation/profile
signature="$bytes $inodes"
retired="$root/.reclaimed-$scope"
parked="$allocation/parked"

verify_mount() {
    local device options
    [[ $(findmnt -n -T "$volume" -o TARGET) = "$volume" ]] || return 1
    device=$(findmnt -n -T "$volume" -o SOURCE) || fail missing_volume_source
    options=$(findmnt -n -T "$volume" -o OPTIONS) || fail missing_volume_options
    [[ "$device" =~ ^/dev/loop[0-9]+$ ]] || fail unexpected_volume_source
    [[ $(cat "/sys/class/block/${device##*/}/loop/backing_file") = "$image" ]] || fail unexpected_backing_file
    [[ $(findmnt -n -T "$volume" -o FSTYPE) = ext4 ]] || fail unexpected_volume_filesystem
    for flag in rw nodev nosuid noexec; do
        [[ ",$options," == *",$flag,"* ]] || fail unsafe_mount_options
    done
}

verify_image() {
    [[ -f "$image" && ! -L "$image" && $(stat -c '%u:%h:%s' -- "$image") = "0:1:$bytes" ]] || fail invalid_reservation
}

verify_reservation() {
    verify_image
    local blocks
    blocks=$(stat -c '%b' -- "$image")
    (( blocks * 512 >= bytes )) || fail reservation_not_preallocated
}

validate_path() {
    [[ ! -L "$allocation" && -d "$allocation" && $(stat -c '%u:%a' -- "$allocation") = 0:700 ]] || fail bad_allocation
    [[ ! -L "$volume" && -d "$volume" ]] || fail bad_mountpoint
    [[ -f "$layout" && ! -L "$layout" && $(cat -- "$layout") = "$signature" ]] || fail allocation_profile_changed
    verify_image
}

require_unreferenced() {
    local container_ids paths path
    local -a ids
    # A stopped container with a bind mount remains a storage dependency.
    container_ids=$(docker ps -aq --no-trunc)
    if [[ -n "$container_ids" ]]; then
        readarray -t ids <<< "$container_ids"
        paths=$(docker inspect -f '{{range .Mounts}}{{println .Source}}{{end}}' "${ids[@]}")
        while IFS= read -r path; do
            [[ -z "$path" ]] && continue
            [[ "$allocation" != "$path" && "$allocation" != "$path/"* && "$path" != "$allocation/"* ]] || fail volume_still_referenced
        done <<< "$paths"
    fi
}

require_capacity() {
    local existing allocated logical reserved=0 active=0 free existing_image
    shopt -s nullglob
    for existing in "$root"/{run,validation,extension,download}-*; do
        [[ -d "$existing" && ! -L "$existing" ]] || fail invalid_quota_namespace
        if [[ "$existing" = "$root/run-"* && ! -f "$existing/parked" ]]; then
            active=$((active + 1))
        fi
        existing_image=$existing/data.ext4
        if [[ -e "$existing_image" || -L "$existing_image" ]]; then
            [[ -f "$existing_image" && ! -L "$existing_image" ]] || fail invalid_reservation
            logical=$(stat -c '%s' -- "$existing_image")
            allocated=$(( $(stat -c '%b' -- "$existing_image") * 512 ))
            if [[ ! -f "$existing/parked" ]] || (( allocated > logical )); then
                allocated=$logical
            fi
            reserved=$((reserved + allocated))
        fi
    done
    if [[ "$scope" == run-* ]]; then
        (( active < slots )) || fail active_workspace_limit
    fi
    free=$(df -P -B1 "$root" | awk 'NR == 2 {print $4}')
    [[ "$free" =~ ^[0-9]+$ ]] || fail disk_capacity_unknown
    (( reserved + $1 <= budget && free >= reserve + $1 )) || fail disk_capacity_exceeded
}

case "$operation" in
    allocate)
        [[ ! -e "$retired" ]] || fail volume_reclaimed
        if [[ ! -e "$allocation" && ! -L "$allocation" ]]; then
            require_capacity "$bytes"
            mkdir -- "$allocation"
            printf '%s\n' "$signature" > "$layout"
            mkdir -- "$volume"
            fallocate -l "$bytes" -- "$image"
            verify_reservation
            # N bounds real inode allocation. ext4 may round to filesystem geometry.
            mkfs.ext4 -q -F -N "$inodes" -m 0 -E nodiscard "$image"
            sync
        fi
        validate_path
        if [[ -f "$parked" ]]; then
            remaining=$((bytes - $(stat -c '%b' -- "$image") * 512))
            (( remaining >= 0 )) || remaining=0
            require_capacity "$remaining"
            fallocate -l "$bytes" -- "$image"
            verify_reservation
            rm -- "$parked"
            sync
        else
            verify_reservation
        fi
        if ! verify_mount; then
            [[ ! -e "$allocation/initialized" ]] || fail volume_needs_recovery
            mount -t ext4 -o loop,nosuid,nodev,noexec -- "$image" "$volume"
            verify_mount || fail volume_not_mounted
        fi
        # These leaf directories are siblings. Container users own the writable
        # leaves and never receive the filesystem root or another scope.
        for area in inputs work outputs dependencies wheels; do
            path=$volume/$area
            [[ ! -L "$path" ]] || fail unsafe_volume_layout
            if [[ ! -e "$path" ]]; then
                if [[ -e "$allocation/initialized" ]]; then fail volume_layout_missing; fi
                mkdir -- "$path"
                case "$area" in
                    inputs|wheels) chmod 0755 -- "$path" ;;
                    *) chown 65532:65532 -- "$path"; chmod 0700 -- "$path" ;;
                esac
            fi
            [[ -d "$path" ]] || fail unsafe_volume_layout
        done
        if [[ ! -e "$allocation/initialized" ]]; then
            printf '%s\n' "$scope" > "$volume/.axis-scope"
            printf '%s\n' initialized > "$allocation/initialized"
            sync
        fi
        stat -f -c '%b %S %c' -- "$volume"
        ;;
    park)
        [[ "$scope" == run-* ]] || fail invalid_operation
        if [[ ! -e "$allocation" && ! -L "$allocation" ]]; then exit 0; fi
        validate_path
        require_unreferenced
        verify_mount || fail volume_needs_recovery
        # The caller holds the Run file-operation lock and has stopped its writer.
        # Release unused backing blocks while keeping the existing retained files accessible.
        if [[ -f "$parked" && $(cat -- "$parked") = trimmed ]]; then exit 0; fi
        printf '%s\n' pending > "$parked"
        sync
        fstrim -- "$volume" || fail volume_trim_failed
        printf '%s\n' trimmed > "$parked"
        sync
        ;;
    reclaim)
        if [[ "$scope" == run-* ]]; then
            : > "$retired"
            sync
        fi
        if [[ ! -e "$allocation" && ! -L "$allocation" ]]; then exit 0; fi
        [[ -d "$allocation" && ! -L "$allocation" && $(stat -c '%u:%a' -- "$allocation") = 0:700 ]] || fail bad_allocation
        require_unreferenced
        if [[ -d "$volume" && ! -L "$volume" ]]; then
            if verify_mount; then umount -- "$volume"; fi
            rmdir -- "$volume"
        fi
        rm -f -- "$image" "$layout" "$allocation/initialized" "$parked"
        rmdir -- "$allocation"
        sync
        ;;
    *) fail invalid_operation ;;
esac

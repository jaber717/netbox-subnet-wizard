#!/bin/bash
# Public Services plugin for NetBox. Run as root on the NetBox server. Needs no internet.
#   bash install.sh                  install or update
#   bash install.sh status           what is installed, and which backups exist
#   bash install.sh off              switch it off for a short time; its data stays in the database
#   bash install.sh purge            remove it and delete its data
#   bash install.sh rollback STAMP   put the whole of NetBox back to one of the backups
# Every action that changes something stops NetBox, makes and verifies a backup first, and starts NetBox again.
set -euo pipefail
umask 022
here=$(cd "$(dirname "$0")" && pwd)
root=${NETBOX:-/opt/netbox}
nbuser=${NETBOX_USER:-netbox}
services=${NETBOX_SERVICES:-netbox netbox-rq}
store=${BACKUPS:-/var/backups/netbox-public-services}
py=$root/venv/bin/python
app=netbox_public_services
action=${1:-on}
begin="# BEGIN public-services"
end="# END public-services"

fail() { echo "FAIL: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || fail "run as root"
[ -x "$py" ] && [ -f "$root/netbox/manage.py" ] || fail "NetBox not found in $root"
case $action in on|status|off|purge|rollback) ;; *) fail "use: install.sh [status|off|purge|rollback STAMP]";; esac
cfg=$(readlink -f "$root/netbox/netbox/configuration.py")
site=$("$py" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')
mkdir -p "$store"; chmod 700 "$store"
stamp=$(date +%Y%m%d-%H%M%S)
dir=$store/$stamp
log=$store/last.log

manage() { (cd "$root/netbox" && runuser -u "$nbuser" -- "$py" manage.py "$@"); }
pg() { (cd / && runuser -u postgres -- "$@"); }
# One value from NetBox's own database settings or data, without loading any plugin model.
netbox_value() {
    (cd "$root/netbox" && runuser -u "$nbuser" -- "$py" -c '
import os, sys
sys.path.insert(0, ".")
os.environ["DJANGO_SETTINGS_MODULE"] = "netbox.settings"
from django.conf import settings
d = settings.DATABASES["default"]
if sys.argv[1] == "db":
    print(d["NAME"], d.get("HOST") or "-", d.get("PORT") or "5432")
elif sys.argv[1] == "scripts":
    print(settings.SCRIPTS_ROOT)
elif sys.argv[1] == "netbox":
    print(settings.RELEASE.version)
elif sys.argv[1] == "enabled":
    print("yes" if "netbox_public_services" in settings.PLUGINS else "no")
' "$1" 2>>"$log" | tail -1)
}
version() { "$py" -m pip show netbox-public-services 2>/dev/null | sed -n 's/^Version: //p'; }
sql() { pg psql -p "$port" -d "${2:-$name}" -XAtqc "$1"; }
count() { if [ -n "$(sql "select to_regclass('$1')")" ]; then sql "select count(*) from $1"; else echo 0; fi; }
counts() {
    for t in ipam_ipaddress ipam_prefix ipam_vrf tenancy_tenant extras_tag dcim_device core_objectchange \
             ${app}_publicservice ${app}_publicendpoint; do echo "$t $(count "$t")"; done
}
stop() { stopped=1; [ -n "${NO_RESTART:-}" ] || systemctl stop $services; }
units() {  # before anything is stopped: are these the names of the services here?
    [ -n "${NO_RESTART:-}" ] && return 0
    for s in $services; do systemctl cat "$s" >/dev/null 2>&1 || fail "there is no service '$s' here. Name yours: NETBOX_SERVICES=\"netbox netbox-rq\" bash install.sh"; done
}
# Does configuration.py enable the plugin by itself, without the block of this script?
elsewhere() {
    sed "/^$begin\$/,/^$end\$/d" "$cfg" | (cd "$root/netbox" && runuser -u "$nbuser" -- "$py" -c '
import sys
sys.path.insert(0, ".")
ns = {"__name__": "netbox.configuration", "__package__": "netbox", "__file__": sys.argv[1]}
exec(compile(sys.stdin.read(), sys.argv[1], "exec"), ns)
print("yes" if "netbox_public_services" in ns.get("PLUGINS", []) else "no")' "$cfg" 2>>"$log" | tail -1)
}
start() {
    stopped=
    [ -n "${NO_RESTART:-}" ] && return 0
    systemctl start $services
    sleep "${SETTLE:-5}"
    for s in $services; do systemctl is-active --quiet "$s" || return 1; done
}
# Write through the file, so its owner, mode, link and SELinux label stay as they are.
unblock() { sed "/^$begin\$/,/^$end\$/d" "$cfg" > "$store/new"; cat "$store/new" > "$cfg"; rm -f "$store/new"; }
relabel() { ! command -v restorecon >/dev/null || restorecon -R "$@" 2>/dev/null || true; }

connect() {
    : > "$log"; chmod 600 "$log"
    read -r name host port <<< "$(netbox_value db)"
    [ -n "${name:-}" ] || { tail -3 "$log" >&2; fail "NetBox cannot load its configuration as it is now. Nothing was changed"; }
    case $host in -|localhost|127.0.0.1|::1|/*) ;; *)
        fail "the database is on $host. This script only backs up a database on this server. See docs/INSTALL.md, 'Database on another server'";; esac
    [ "$(sql 'select 1' 2>>"$log")" = 1 ] || { tail -3 "$log" >&2; fail "cannot read the database as the postgres user. Nothing was changed"; }
}

backup() {  # everything that a rollback needs, checked before anything is changed
    mkdir -m 700 "$dir"
    cp -p "$cfg" "$dir/configuration.py"
    pg pg_dump -Fc -p "$port" "$name" > "$dir/netbox.dump" || fail "the backup failed, nothing was changed"
    # Read the whole dump back: this finds a truncated or damaged file.
    pg pg_restore -f /dev/null < "$dir/netbox.dump" || fail "the backup cannot be read back, nothing was changed"
    pg pg_restore --list < "$dir/netbox.dump" > "$dir/contents.txt"
    for t in ipam_ipaddress ipam_prefix django_migrations; do
        grep -q "TABLE DATA public $t " "$dir/contents.txt" || fail "the backup misses the table $t, nothing was changed"
    done
    counts > "$dir/counts.txt"
    (cd "$site" && ls -d "$app" "$app"-*.dist-info 2>/dev/null | tar czf "$dir/package.tgz" -T - 2>/dev/null) || true
    scripts=$(netbox_value scripts)
    if [ -f "$scripts/asset_import.py" ]; then cp -p "$scripts/asset_import.py" "$dir/asset_import.py"; echo "$scripts" > "$dir/scripts_root"; fi
    { echo "action=$action"; echo "plugin=$(version)"; echo "enabled=$(netbox_value enabled)"; echo "netbox=$(netbox_value netbox)"; } > "$dir/info"
    (cd "$dir" && sha256sum netbox.dump configuration.py package.tgz > SHA256SUMS)
    chmod -R go= "$dir"
    echo "    $dir"
}

put_back_files() {  # from backup $1: package, configuration, import script
    "$py" -m pip uninstall -q -y netbox-public-services >/dev/null 2>&1 || true
    rm -rf "${site:?}/$app"
    tar xzf "$1/package.tgz" -C "$site" 2>/dev/null || true
    relabel "$site/$app"
    cat "$1/configuration.py" > "$cfg"
    if [ -f "$1/asset_import.py" ]; then cat "$1/asset_import.py" > "$(cat "$1/scripts_root")/asset_import.py"; fi
}

undo() {  # after a failure in the middle of an installation
    local code=$?
    trap - EXIT
    if [ "$code" != 0 ] && [ -n "${changing:-}" ]; then
        put_back_files "$dir"
        echo "The previous files are back, and the database was not changed. Backup: $dir" >&2
    fi
    if [ -n "${stopped:-}" ]; then start || echo "FAIL: NetBox did not start, see: journalctl -u ${services%% *}" >&2; fi
    exit "$code"
}
confirm() {  # WORD, or CONFIRM=WORD for automation
    if [ "${CONFIRM:-}" != "$1" ]; then
        read -r -p "Type $1 to continue: " answer || true
        [ "${answer:-}" = "$1" ] || fail "not confirmed, nothing was changed"
    fi
}

# ------------------------------------------------------------------ status
connect
if [ "$action" = status ]; then
    echo "NetBox:    $(netbox_value netbox)"
    echo "Plugin:    $(version | grep . || echo 'not installed'), enabled: $(netbox_value enabled)"
    echo "Tables:    $(sql "select coalesce(max(name), 'none') from django_migrations where app = '$app'")"
    echo "Services:  $(count ${app}_publicservice), endpoints: $(count ${app}_publicendpoint)"
    echo "Backups in $store:"
    for d in "$store"/*/; do [ -f "$d/info" ] || continue
        echo "  $(basename "$d")  before '$(sed -n 's/^action=//p' "$d/info")', plugin $(sed -n 's/^plugin=//p' "$d/info" | grep . || echo none), $(du -sh "$d" | cut -f1)"
    done
    exit 0
fi
trap undo EXIT
units

# ---------------------------------------------------------------- rollback
if [ "$action" = rollback ]; then
    from=$store/${2:-}
    [ -n "${2:-}" ] && [ -f "$from/netbox.dump" ] || fail "name a backup: bash install.sh rollback STAMP. 'bash install.sh status' lists them"
    (cd "$from" && sha256sum --quiet -c SHA256SUMS) || fail "this backup is damaged, nothing was changed"
    echo "This puts the WHOLE NetBox database back to $2, together with the plugin, configuration and import script of then."
    echo "Everything that anyone entered in NetBox after that is lost. The present state is kept as a new backup, and the"
    echo "present database stays under another name."
    confirm ROLLBACK
    echo "1/5 stop NetBox"; stop
    echo "2/5 backup of the present state"; backup
    echo "3/5 database"
    old="${name}_before_$stamp"; old=${old//-/_}
    sql "select pg_terminate_backend(pid) from pg_stat_activity where datname = '$name' and pid <> pg_backend_pid()" postgres >/dev/null
    sql "alter database \"$name\" rename to \"$old\"" postgres
    if ! pg pg_restore -C -d postgres -p "$port" --exit-on-error < "$from/netbox.dump" 2>>"$log"; then
        sql "drop database if exists \"$name\"" postgres; sql "alter database \"$old\" rename to \"$name\"" postgres
        tail -3 "$log" >&2; fail "the database could not be restored, the present one is back in place"
    fi
    if ! diff <(counts) "$from/counts.txt" > "$log"; then
        cat "$log" >&2; sql "drop database \"$name\"" postgres; sql "alter database \"$old\" rename to \"$name\"" postgres
        fail "the restored database does not have the number of records of the backup, the present one is back in place"
    fi
    echo "4/5 plugin, configuration and import script"; changing=1; put_back_files "$from"
    manage check > "$log" 2>&1 || { tail -5 "$log" >&2; sql "alter database \"$name\" rename to \"${old}_failed\"" postgres
        sql "alter database \"$old\" rename to \"$name\"" postgres; fail "NetBox does not load after the rollback, the present state is back in place"; }
    manage migrate --check >> "$log" 2>&1 || echo "NOTE: some migrations are not applied, see $log"
    changing=
    echo "5/5 start NetBox"; start || fail "NetBox did not start, see: journalctl -u ${services%% *}"
    echo "PASS: back to $2. Plugin: $(version | grep . || echo none), enabled: $(netbox_value enabled)"
    echo "The replaced database is still there as $old. When you no longer need it:"
    echo "  runuser -u postgres -- dropdb $old"
    exit 0
fi

# -------------------------------------------------------------- off, purge
if [ "$action" != on ]; then
    [ "$(netbox_value enabled)" = yes ] || fail "the plugin is not enabled$([ "$action" = purge ] && echo ', enable it first to purge')"
    outside=$(elsewhere || true)
    [ -n "$outside" ] || { tail -3 "$log" >&2; fail "configuration.py could not be read without the public-services block. Nothing was changed"; }
    [ "$outside" = no ] || fail "configuration.py enables the plugin outside the public-services block, perhaps through Ansible. Remove it there first. Nothing was changed"
    used=$(count ${app}_publicendpoint)
    if [ "$action" = purge ]; then
        echo "This deletes $(count ${app}_publicservice) services and $used endpoints, with their tags, journal and contact"
        echo "assignments. IP addresses, prefixes, tenants, contacts and the changelog stay."
        confirm PURGE
    elif [ "$used" != 0 ]; then
        echo "NOTE: while it is off, NetBox cannot delete IP addresses, tenants or sites that its $used endpoints use."
    fi
    echo "1/4 stop NetBox"; stop
    echo "2/4 backup"; backup; changing=1
    echo "3/4 $action"
    unblock  # first see that NetBox loads without it, while everything can still be put back
    manage check > "$log" 2>&1 || { tail -5 "$log" >&2; fail "NetBox does not load without the plugin"; }
    if [ "$action" = purge ]; then
        cat "$dir/configuration.py" > "$cfg"
        (cd "$root/netbox" && runuser -u "$nbuser" -- env PUBLIC_SERVICES_PURGE=yes "$py" manage.py migrate "$app" zero) > "$log" 2>&1 \
            || { tail -3 "$log" >&2; fail "the tables could not be removed"; }
        changing=  # the tables are gone, so the old files must not come back
        unblock
        "$py" -m pip uninstall -q -y netbox-public-services >/dev/null 2>&1 || true
    fi
    changing=
    echo "4/4 start NetBox"; start || fail "NetBox did not start, see: journalctl -u ${services%% *}"
    echo "PASS: Public Services $action"
    exit 0
fi

# ----------------------------------------------------------------- install
wheel=$(ls "$here"/dist/netbox_public_services-*.whl 2>/dev/null | sort -V | tail -1)
[ -n "$wheel" ] || fail "no wheel in $here/dist"
if [ -f "$here/dist/SHA256SUMS" ]; then (cd "$here/dist" && sha256sum --quiet -c SHA256SUMS) || fail "the wheel is damaged"; fi
new=$(basename "$wheel" | cut -d- -f2)
nb=$(netbox_value netbox)
case $nb in 4.6.*) ;; *) fail "NetBox is $nb and this version is for 4.6";; esac
# Version 0.1 has no table for endpoints. Its data cannot be converted without guessing, so real services stop the upgrade.
if [ -z "$(sql "select to_regclass('${app}_publicendpoint')")" ] && [ "$(count ${app}_publicservice)" != 0 ]; then
    fail "version 0.1 holds $(count ${app}_publicservice) services. Nothing was changed. Export and delete them first, see docs/INSTALL.md, 'Upgrade from 0.1'"
fi
echo "1/6 stop NetBox"; stop
echo "2/6 backup"; backup; changing=1
echo "3/6 package $new"
"$py" -m pip install -q --no-index --no-deps --force-reinstall "$wheel" > "$log" 2>&1 || { tail -3 "$log" >&2; fail "pip failed"; }
relabel "$site/$app"
echo "4/6 configuration"
unblock
tail -c1 "$cfg" | read -r _ || echo >> "$cfg"
printf '%s\n' "$begin" "PLUGINS = [*(p for p in globals().get('PLUGINS', []) if p != '$app'), '$app']" "$end" >> "$cfg"
manage check > "$log" 2>&1 || { tail -5 "$log" >&2; fail "NetBox does not load with the plugin"; }
echo "5/6 tables"
manage migrate "$app" > "$log" 2>&1 || { tail -3 "$log" >&2; fail "the tables could not be made"; }
changing=  # from here on the new tables and the new files belong together
manage public_services_setup > "$log" 2>&1 || { tail -3 "$log" >&2; echo "NOTE: the tenant group, tag and contact roles could not be created. Make them in NetBox, see README.md"; }
diff <(counts | grep -v "$app\|extras_tag\|core_objectchange") <(grep -v "$app\|extras_tag\|core_objectchange" "$dir/counts.txt") \
    || fail "the number of IPAM records changed during the installation. Use: bash install.sh rollback $stamp"
echo "6/6 start NetBox"
start || fail "NetBox did not start. See: journalctl -u ${services%% *}. To go back: bash install.sh rollback $stamp"
scripts=$(netbox_value scripts)
if grep -qs "class PublicServiceImport" "$scripts/asset_import.py"; then
    echo "NOTE: the old script 'Public Service Import' does not work with this version. The plugin has its own import now."
    echo "      To remove it and keep the other scripts: bash $here/script/install.sh"
fi
echo "PASS: Public Services $(version) installed"
echo "Open: /plugins/public-services/"
echo "To go back: bash install.sh rollback $stamp"

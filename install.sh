#!/bin/bash
# Install or update the Asset Import script in NetBox. Run as root on the NetBox server:
#   bash install.sh        install or update
#   bash install.sh off    remove the script (imported devices stay)
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=${NETBOX:-/opt/netbox}
py=$root/venv/bin/python
[ "$(id -u)" = 0 ] || { echo "FAIL: run as root"; exit 1; }
[ -x "$py" ] && [ -f "$root/netbox/manage.py" ] || { echo "FAIL: NetBox not found in $root"; exit 1; }
file=$here/asset_import.py
"$py" -c 'import ast,sys; ast.parse(open(sys.argv[1], encoding="utf-8").read())' "$file" \
  || { echo "FAIL: asset_import.py is damaged"; exit 1; }
cd "$root/netbox"
runuser -u "${NETBOX_USER:-netbox}" -- env ACTION="${1:-on}" "$py" manage.py shell -c '
import os, sys
from extras.models import ScriptModule
from core.choices import ManagedFileRootPathChoices as Root
name, data = "asset_import.py", sys.stdin.buffer.read()
module = ScriptModule.objects.filter(file_root=Root.SCRIPTS, file_path=name).first()
if os.environ["ACTION"] == "off":
    if module:
        module.delete()
    print("PASS: script removed")
else:
    old = module is not None
    module = module or ScriptModule(file_root=Root.SCRIPTS, file_path=name)
    if not old and os.path.exists(module.full_path):
        sys.exit("FAIL: %s exists but NetBox does not know it" % module.full_path)
    with open(module.full_path, "wb") as f:
        f.write(data)
    module.full_clean()
    module.save()
    module = ScriptModule.objects.get(pk=module.pk)
    script = module.scripts.filter(name="AssetImport", is_executable=True).first()
    if not script:
        sys.exit("FAIL: NetBox could not load the script: %s" % module.error)
    version = data.decode().split("Version ")[1].split("\n")[0].rstrip(".")
    print("PASS: Asset Import %s %s" % (version, "updated" if old else "installed"))
    for script in module.scripts.filter(is_executable=True).order_by("name"):
        print("Open: /extras/scripts/%s/  %s" % (script.pk, script.name))
' < "$file"

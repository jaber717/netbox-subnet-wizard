#!/bin/bash
# Install or update the Asset Import scripts in NetBox. Run as root on the NetBox server:
#   bash install.sh        install or update
#   bash install.sh off    remove the scripts (imported devices stay)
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
import ast, os, sys
from extras.models import ScriptModule
from core.choices import ManagedFileRootPathChoices as Root
name, data = "asset_import.py", sys.stdin.buffer.read()
module = ScriptModule.objects.filter(file_root=Root.SCRIPTS, file_path=name).first()
if os.environ["ACTION"] == "off":
    if module:
        module.delete()
    print("PASS: scripts removed")
else:
    old = module is not None
    module = module or ScriptModule(file_root=Root.SCRIPTS, file_path=name)
    if not old and os.path.exists(module.full_path):
        sys.exit("FAIL: %s exists but NetBox does not know it" % module.full_path)
    before = open(module.full_path, "rb").read() if old and os.path.exists(module.full_path) else None
    with open(module.full_path, "wb") as f:
        f.write(data)
    module.full_clean()
    module.save()
    module = ScriptModule.objects.get(pk=module.pk)
    # Every script that the file defines must have been loaded, not only the first one.
    wanted = {c.name for c in ast.parse(data).body if isinstance(c, ast.ClassDef)
              and any(getattr(b, "id", "") == "Script" for b in c.bases)}
    found = {s.name for s in module.scripts.filter(is_executable=True)}
    if wanted - found:
        if before is not None:
            with open(module.full_path, "wb") as f:
                f.write(before)
            module.save()
        sys.exit("FAIL: NetBox could not load %s: %s" % (", ".join(sorted(wanted - found)), module.error))
    version = data.decode().split("Version ")[1].split("\n")[0].rstrip(".")
    print("PASS: Asset Import %s %s, %d scripts" % (version, "updated" if old else "installed", len(wanted)))
    for script in module.scripts.filter(is_executable=True).order_by("name"):
        print("Open: /extras/scripts/%s/  %s" % (script.pk, script.name))
' < "$file"

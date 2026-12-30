"""Asset Import: ONE raw Excel file in, a linked NetBox inventory out.

Upload the .xlsx as it is. The script finds the header row in every sheet, maps
the columns, creates whatever is missing in dependency order (site, location,
rack, manufacturer, device type, role, platform, tenant, device, management
interface, IP) and links it. One bad row never stops the others.

Leave "Commit changes" off for a preview: NetBox rolls everything back.
Needs no extra Python packages. Written for NetBox 4.6. Version 1.10.
"""

import csv
import datetime
import io
import ipaddress
import posixpath
import re
import zipfile
import zlib
from collections import Counter
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree

from django import forms
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import DatabaseError, connection, transaction
from django.utils.text import slugify

from dcim.models import (
    Device, DeviceRole, DeviceType, Interface, Location, Manufacturer, Platform, Rack, Site,
)
from extras.models import CustomField, Tag
from extras.scripts import BooleanVar, FileVar, IntegerVar, ObjectVar, Script, StringVar
from ipam.models import VLAN, VRF, IPAddress, Prefix, Role, VLANGroup
from tenancy.models import Tenant
from utilities.exceptions import AbortScript

# --------------------------------------------------------------------------
# Edit here if a column of yours is not recognised. Case, spaces, dots and
# underscores do not matter. If two columns of one sheet mean the same thing,
# the name that comes first in the list wins.
# --------------------------------------------------------------------------
COLUMNS = {
    "name": "name, hostname, host name, device name, device, asset name, system name, node, node name, "
            "اسم, الاسم, اسم الجهاز, الجهاز",
    "serial": "serial, serial number, serial no, serial num, sn, s/n, serial #, chassis serial, "
              "سيريال, السيريال, الرقم التسلسلي, رقم تسلسلي",
    "asset_tag": "asset tag, asset number, asset no, asset id, tag, tag number, tag no, barcode, "
                 "رقم الاصل, رقم الأصل",
    "site": "site, site name, data center, datacenter, data centre, dc, building, branch, "
            "الموقع, داتا سنتر, الداتا سنتر, مركز البيانات, الفرع, المبنى",
    "location": "location, room, hall, data hall, floor, zone room, area, الغرفة, القاعة, الدور",
    "rack": "rack, rack name, rack number, rack no, rack id, cabinet, الراك, راك, رقم الراك, الكبينة",
    "position": "position, rack position, u, ru, rack unit, u position, unit, start u, rack u",
    "face": "face, rack face, side",
    "u_height": "u height, height, height u, size u, units, ru size",
    "manufacturer": "manufacturer, vendor, make, brand, oem, الشركة, الشركة المصنعة, المصنع",
    "model": "model, device type, model number, model no, product, product id, pid, part number, part no, "
             "hardware model, الموديل, موديل",
    "role": "role, device role, function, category, type, asset type, device category, الدور الوظيفي, "
            "النوع, نوع الجهاز, التصنيف",
    "platform": "platform, os, operating system, os type, software, نظام التشغيل",
    "os_version": "version, os version, software version, sw version, firmware, firmware version, "
                  "current version, ios version, الاصدار, الإصدار",
    "mgmt_ip": "mgmt ip, mgmt ip address, management ip, management ip address, management address, mgmt, "
               "oob ip, عنوان الادارة, ip الادارة, primary ip, ip address, ip",
    "status": "status, state, device status, الحالة",
    "tenant": "tenant, owner, department, owned by, team, الادارة, الإدارة, المالك, القسم",
    "support_end": "support end, support expiry, warranty end, warranty expiry, warranty expiration, "
                   "warranty end date, contract end, contract expiry, support end date, "
                   "نهاية الضمان, انتهاء الضمان",
    "description": "description, desc, الوصف",
    "comments": "comments, comment, notes, note, remarks, remark, ملاحظات, ملاحظة",
}

# Columns whose header contains one of these are never read into NetBox. Compared
# without spaces or punctuation, so "User Name", "user_name" and "username" are equal.
SECRET_WORDS = ("password", "passwd", "passphrase", "passcode", "pwd", "secret", "credential", "community", "snmp",
                "username", "userid", "login", "psk", "presharedkey", "sharedkey", "apikey", "accesskey",
                "privatekey", "sshkey", "encryptionkey", "authkey", "token", "كلمة المرور", "كلمة السر",
                "الرقم السري", "اسم المستخدم", "باسورد")
# The same, when they stand as a whole word: "TACACS Key", "Management PIN".
SECRET_EXACT = ("user", "users", "pass", "pw", "key", "keys", "pin", "pins", "auth", "tacacs", "radius", "otp",
                "enable", "المستخدم", "المفتاح", "السر")

MAX_UPLOAD = 20 * 1024 * 1024
MAX_UNPACKED = 300 * 1024 * 1024
IMPORT_LOCK = 717420  # any fixed number: two imports must not run at the same time

VENDORS = {
    "Cisco": "cisco, cisco systems, cisco systems inc, cisco meraki, سيسكو",
    "Palo Alto": "palo alto, palo alto networks, paloalto, pan, paloalto networks, بالو التو",
    "Fortinet": "fortinet, fortigate, fortinet inc, فورتينت, فورتي نت",
    "F5": "f5, f5 networks, f5 inc, big-ip, bigip",
    "Juniper": "juniper, juniper networks, جونيبر",
    "Aruba": "aruba, aruba networks, hpe aruba, aruba hpe",
    "HPE": "hpe, hp, hewlett packard enterprise, hewlett packard",
    "Dell": "dell, dell emc, dell technologies, dell inc",
    "Huawei": "huawei, huawei technologies, هواوي",
    "Arista": "arista, arista networks",
    "Gigamon": "gigamon",
    "APC": "apc, schneider, schneider electric",
}

STATUSES = {
    "active": "active, up, live, production, prod, in use, online, running, operational, in service, "
              "فعال, يعمل, شغال",
    "offline": "offline, down, off, powered off, shutdown, not in use, مطفي, متوقف",
    "staged": "staged, staging, ready",
    "planned": "planned, new, ordered, مخطط",
    "inventory": "inventory, spare, stock, in stock, store, storage, warehouse, مخزون, احتياط, مستودع",
    "failed": "failed, faulty, broken, defective, rma, عطلان, تالف",
    "decommissioning": "decommissioning, decommissioned, decom, retired, eol, disposed, خارج الخدمة",
}

# Only unmistakable families: (pattern, vendor, role, platform)
MODEL_HINTS = (
    (r"^(PA-?\d{3,4}|PA-VM)", "Palo Alto", "Firewall", "PAN OS"),
    (r"^(FG-?\d|FORTIGATE)", "Fortinet", "Firewall", "Fortinet FortiOS"),
    (r"^(BIG-?IP|VIPRION)", "F5", "Load Balancer", "F5 TMOS"),
    (r"^(N[3579]K-|NEXUS)", "Cisco", None, "Cisco NX-OS"),
    (r"^(WS-C|C9[2-6]\d\d|C8[235]\d\d|ISR|ASR)", "Cisco", None, None),
)

NOT_A_DEVICE = re.compile(
    r"\b(sfp\+?|qsfp\w*|transceivers?|line ?cards?|licen[cs]es?|subscriptions?|smart ?net|support contract|"
    r"power supply|power supplies|psu|fan tray|patch cord|cables?)\b", re.I)
JUNK = {"", "-", "--", "---", "n/a", "na", "n.a", "none", "null", "nil", "tbd", "tba", "unknown", "?", "x",
        "xx", "xxx", "#n/a", "#ref!", "#value!", "not available", "لا يوجد", "غير معروف"}
JUNK_SERIAL = JUNK | {"0", "00000000", "123456", "same", "virtual", "vm"}


def norm(text):
    """Header/lookup key: lower case, punctuation and spacing ignored."""
    text = str(text).strip().lower().replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
    return re.sub(r"[\s._\-:()\[\]*]+", " ", text).strip()


def squash(text):
    return re.sub(r"[\W_]+", "", str(text).lower())


def table(mapping):
    return {norm(alias): key for key, names in mapping.items() for alias in names.split(",")}


COLUMN_LOOKUP, VENDOR_LOOKUP, STATUS_LOOKUP = table(COLUMNS), table(VENDORS), table(STATUSES)
COLUMN_RANK = {norm(alias): n for names in COLUMNS.values() for n, alias in enumerate(names.split(","))}
SECRETS = tuple(squash(norm(w)) for w in SECRET_WORDS)
SECRETS_EXACT = tuple(squash(norm(w)) for w in SECRET_EXACT)


def is_secret(title):
    spaced = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", str(title))
    words = re.split(r"[\W_\d]+", norm(spaced))
    return any(w in SECRETS_EXACT for w in words) or any(w in squash(norm(title)) for w in SECRETS)


# ------------------------------- xlsx reader ------------------------------
def local(tag):
    return tag.rsplit("}", 1)[-1]


def col_index(ref):
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group():
        n = n * 26 + ord(ch) - 64
    return n - 1


BUILTIN_FORMATS = {1: "0", 2: "0.00", 3: "#,##0", 4: "#,##0.00", **dict.fromkeys(
    (14, 15, 16, 17, 22, 27, 30, 36, 50, 57), "yyyy-mm-dd")}


def is_date_format(code):
    code = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]', "", code.split(";")[0]).lower()
    return "y" in code or ("d" in code and "m" in code)


def number_text(raw, code="", epoch=datetime.date(1899, 12, 30)):
    """The number as Excel shows it: dates, leading zeros and fixed decimals kept."""
    try:
        d = Decimal(raw)
    except InvalidOperation:
        return raw
    if is_date_format(code) and 0 < d < 2958466:
        return (epoch + datetime.timedelta(days=int(d))).isoformat()
    if re.fullmatch(r"0{2,}", code) and d == d.to_integral_value():
        return str(int(d)).zfill(len(code))
    m = re.fullmatch(r"[#,]*0\.(0+)", code)
    if m:
        return f"{d:.{len(m.group(1))}f}"
    if d == d.to_integral_value():
        return str(int(d))
    return format(Decimal(repr(float(raw))), "f")


def read_csv(raw):
    """A CSV saved by Excel: UTF-8, Unicode or Arabic Windows; comma, semicolon, tab or pipe."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1256", errors="replace")
    if "\x00" in text:
        raise ValueError("it is neither an .xlsx nor a .csv file")
    lines = [x for x in text.splitlines()[:30] if x.strip()]
    declared = re.fullmatch(r"sep=(.)", lines[0].strip()) if lines else None
    delimiter = declared.group(1) if declared else max(",;\t|", key=lambda d: sum(x.count(d) for x in lines))
    rows, remarks = {}, {}
    for number, record in enumerate(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter), 1):
        cells = {}
        for at, value in enumerate(record):
            value = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]", "", value)
            value = re.sub(r'^="(.*)"$', r"\1", value.replace("\xa0", " ").strip())
            if re.fullmatch(r"\d(\.\d+)?E\+\d+", value, re.I):
                remarks[number, at] = "lost"
            if value:
                cells[at] = value
        if cells and not (declared and number == 1):
            rows[number] = cells
    return [("CSV", rows, remarks)]


def read_file(stream):
    magic = stream.read(4)
    stream.seek(0)
    if magic[:2] == b"PK" or magic == b"\xd0\xcf\x11\xe0":
        return list(read_xlsx(stream))
    return read_csv(stream.read())


def read_xlsx(stream):
    """Yield (sheet name, {row: {column: text}}, {(row, column): remark}) per visible sheet."""
    if stream.read(4) == b"\xd0\xcf\x11\xe0":
        raise ValueError("it is password-protected, or an old .xls")
    stream.seek(0)
    if not zipfile.is_zipfile(stream):
        raise ValueError("it is not an .xlsx workbook")
    stream.seek(0)
    book = zipfile.ZipFile(stream)
    if sum(i.file_size for i in book.infolist()) > MAX_UNPACKED:
        raise ValueError("it is too large when unpacked")

    def parse(path):
        data = book.read(path)
        if b"<!DOCTYPE" in data[:2048]:
            raise ValueError("unexpected DOCTYPE in workbook")
        return ElementTree.fromstring(data)

    def text_of(node):
        return "".join(t.text or "" for t in node.iter() if local(t.tag) == "t")

    names = set(book.namelist())
    strings = []
    if "xl/sharedStrings.xml" in names:
        for si in parse("xl/sharedStrings.xml"):
            # skip phonetic runs
            for ph in [c for c in si if local(c.tag) == "rPh"]:
                si.remove(ph)
            strings.append(text_of(si))
    targets = {r.get("Id"): r.get("Target") for r in parse("xl/_rels/workbook.xml.rels")}
    formats = []
    if "xl/styles.xml" in names:
        styles = parse("xl/styles.xml")
        custom = {int(f.get("numFmtId")): f.get("formatCode", "") for f in styles.iter() if local(f.tag) == "numFmt"}
        for xfs in (x for x in styles if local(x.tag) == "cellXfs"):
            for xf in xfs:
                n = int(xf.get("numFmtId", 0))
                formats.append(custom.get(n) or BUILTIN_FORMATS.get(n, ""))
    workbook = parse("xl/workbook.xml")
    y1904 = any(local(p.tag) == "workbookPr" and p.get("date1904") in ("1", "true") for p in workbook)
    epoch = datetime.date(1904, 1, 1) if y1904 else datetime.date(1899, 12, 30)
    for sheet in (s for s in workbook.iter() if local(s.tag) == "sheet"):
        if sheet.get("state", "visible") != "visible":
            continue
        rid = next(v for k, v in sheet.attrib.items() if local(k) == "id")
        target = targets[rid]
        path = target.lstrip("/") if target.startswith("/") else posixpath.normpath("xl/" + target)
        if "worksheets" not in path or path not in names:
            continue
        root, rows, remarks, auto = parse(path), {}, {}, 0
        for row in (r for r in root.iter() if local(r.tag) == "row"):
            auto = int(row.get("r") or auto + 1)
            cells, at = {}, -1
            for c in row:
                if local(c.tag) != "c":
                    continue
                at = col_index(c.get("r")) if c.get("r") else at + 1
                kind = c.get("t", "n")
                value = next((x.text or "" for x in c if local(x.tag) == "v"), "")
                if kind == "s" and value:
                    value = strings[int(value)]
                elif kind == "inlineStr":
                    value = text_of(c)
                elif kind == "n" and value:
                    style = int(c.get("s", 0))
                    code = formats[style] if style < len(formats) else ""
                    if is_date_format(code):
                        remarks[auto, at] = "date"
                    elif len(value.split(".")[0].lstrip("-")) > 15 or "E+" in value.upper():
                        remarks[auto, at] = "long"
                    elif not code or code == "General":
                        remarks[auto, at] = "number"
                    value = number_text(value, code, epoch)
                elif kind != "s" and not value and any(local(x.tag) == "f" for x in c):
                    remarks[auto, at] = "formula"
                value = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]", "", value)
                value = value.replace("\xa0", " ").strip()
                if value:
                    cells[at] = value
            if cells:
                rows[auto] = cells
        # A merged "DC1" beside ten rows belongs to all ten rows.
        for m in (x for x in root.iter() if local(x.tag) == "mergeCell"):
            a, _, b = m.get("ref").partition(":")
            c1, c2 = col_index(a), col_index(b or a)
            r1, r2 = (int(re.search(r"\d+", x).group()) for x in (a, b or a))
            value = rows.get(r1, {}).get(c1)
            if value and c1 == c2:
                for r in range(r1 + 1, r2 + 1):
                    if r in rows:
                        rows[r].setdefault(c1, value)
        yield sheet.get("name"), rows, remarks


def find_header(rows, lookup=None, rank=None, need=("name", "serial"), least=2):
    """The row, among the first 20, that names the most known columns."""
    lookup, rank = lookup or COLUMN_LOOKUP, rank or COLUMN_RANK
    best, best_map = None, {}
    for number in sorted(rows)[:20]:
        best_of = {}
        for col, text in rows[number].items():
            key = lookup.get(norm(text))
            if key and not is_secret(text):
                best_of[key] = min(best_of.get(key, (999, 0)), (rank[norm(text)], col))
        found = {col: key for key, (_, col) in best_of.items()}
        if len(found) > len(best_map):
            best, best_map = number, found
    if len(best_map) >= least and set(need) & set(best_map.values()):
        return best, best_map
    return None, {}


def parse_date(text):
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%d-%b-%Y", "%d %b %Y", "%d-%b-%y", "%b %d, %Y"):
        try:
            return datetime.datetime.strptime(text.split("T")[0], fmt).date().isoformat()
        except ValueError:
            pass
    return None


def parse_unit(text):
    """'U10', '10', '10U' -> (10, None); '10-11' -> (10, 2 units high); else (None, None)."""
    m = re.fullmatch(r"(?:R?U)?\s*(\d+(?:\.5)?)\s*U?(?:\s*(?:-|–|to)\s*(?:R?U)?\s*(\d+)\s*U?)?", text.strip(), re.I)
    if not m:
        return None, None
    first = Decimal(m.group(1))
    if m.group(2) is None:
        return first, None
    last = Decimal(m.group(2))
    return min(first, last), abs(last - first) + 1


class WorkbookField(forms.FileField):
    """Django keeps uploads above 2.5 MB in a temp file, which NetBox cannot hand to its worker."""

    def clean(self, data, initial=None):
        upload = super().clean(data, initial)
        if upload:
            if upload.size > MAX_UPLOAD:
                raise forms.ValidationError("Over 20 MB. Remove pictures and unused sheets, or split the file.")
            if hasattr(upload, "temporary_file_path"):
                upload.seek(0)
                content = upload.read()
                upload.file.close()
                upload.file = io.BytesIO(content)
        return upload


class WorkbookVar(FileVar):
    form_field = WorkbookField


class Reject(Exception):
    """This row needs a person."""


def why(exc):
    if isinstance(exc, ValidationError):
        if hasattr(exc, "message_dict"):
            return "; ".join(f"{k}: {' '.join(v)}" for k, v in exc.message_dict.items())
        return " ".join(exc.messages)
    return str(exc).strip().splitlines()[0]


def guard(script, needed):
    """The person has the rights, and no other import is running."""
    # A script runs with full rights, so check that the person has them too.
    user = getattr(getattr(script, "request", None), "user", None)
    if user is None or not user.is_authenticated:
        raise AbortScript("This script must be run by a signed-in person, nothing was done.")
    missing = [p for p in needed if not user.has_perm(p)]
    if missing:
        raise AbortScript("Your account may not make these changes, nothing was done. Missing: " + ", ".join(missing))
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [IMPORT_LOCK])
        if not cursor.fetchone()[0]:
            raise AbortScript("Another asset import is running. Wait for it to finish, then run again.")


def prepare(script, needed, workbook):
    guard(script, needed)
    try:
        return read_file(workbook)
    except (zipfile.BadZipFile, KeyError, ValueError, csv.Error, ElementTree.ParseError) as exc:
        raise AbortScript(f"Cannot read this file: {exc}. Save it from Excel as .xlsx or .csv without a password.") from exc


class AssetImport(Script):
    class Meta:
        name = "Asset Import (one Excel file)"
        description = "Upload the raw asset .xlsx or .csv. Creates and links everything. Commit off = preview only."
        commit_default = False
        job_timeout = 3600
        fieldsets = (
            ("File", ("workbook", "only_rack", "max_rows")),
            ("When the file does not say", ("default_site", "default_role")),
            ("Behaviour", ("update_existing", "require_ip", "copy_columns")),
        )

    workbook = WorkbookVar(label="File (.xlsx or .csv)", description="The original file. All visible sheets are read.")
    only_rack = StringVar(label="Only this rack", required=False, description="Pilot run: import one rack only")
    max_rows = IntegerVar(label="Only first N rows", required=False, min_value=1)
    default_site = StringVar(label="Default site", required=False,
                             description="Used for rows with no site. Empty = such rows go to review.")
    default_role = StringVar(label="Default role", default="Unclassified")
    update_existing = BooleanVar(label="Update existing devices", default=True,
                                 description="Filled cells overwrite NetBox. Empty cells never erase anything.")
    require_ip = BooleanVar(label="Reject rows whose IP cannot be saved", default=False,
                            description="Off: the device is imported and listed as missing its management IP.")
    copy_columns = StringVar(label="Extra columns to copy to comments", required=False,
                             description="Exact headers, separated by commas, for example: PO Number, Owner. Only these "
                                         "are copied. Credential columns are refused.")

    # ----------------------------- object helpers -------------------------
    def make(self, klass, /, **values):
        obj = klass(**values)
        obj.full_clean()
        obj.save()
        self.made[klass._meta.verbose_name] += 1
        return obj

    def get(self, model, name, scope=None, **extra):
        """Find by name, ignoring case/spacing/punctuation; otherwise create."""
        scope = scope or {}
        key = (model, squash(name), tuple(sorted((k, getattr(v, "pk", v)) for k, v in scope.items())))
        if key in self.cache:
            return self.cache[key]
        obj = next((o for o in model.objects.filter(**scope) if squash(o.name) == squash(name)), None)
        if obj is None:
            values = {"name": name, **scope, **extra}
            if any(f.name == "slug" for f in model._meta.fields):
                base = slugify(name) or f"item-{zlib.crc32(name.encode())}"
                slug, n = base[:90], 2
                while model.objects.filter(slug=slug).exists():
                    slug, n = f"{base[:90]}-{n}", n + 1
                values["slug"] = slug
            obj = self.make(model, **values)
        self.cache[key] = obj
        return obj

    def device_type(self, vendor, model, height):
        wanted = {squash(model), squash(f"{vendor.name} {model}")}
        if squash(model).startswith(squash(vendor.name)):
            wanted.add(squash(model)[len(squash(vendor.name)):])
        key = (DeviceType, vendor.pk, squash(model))
        if key not in self.cache:
            obj = next((t for t in DeviceType.objects.filter(manufacturer=vendor)
                        if squash(t.model) in wanted or (t.part_number and squash(t.part_number) in wanted)), None)
            if obj is None:
                slug = slugify(f"{vendor.name} {model}")[:90]
                if DeviceType.objects.filter(slug=slug).exists():
                    slug += "-2"
                obj = self.make(DeviceType, manufacturer=vendor, model=model, slug=slug,
                                u_height=height or Decimal(1))
                if not height:
                    self.assumed.add(f"{vendor.name} {model}")
            self.cache[key] = obj
        return self.cache[key]

    def ensure_field(self, name, label, kind):
        if name in self.fields_ok:
            return
        ctype = ContentType.objects.get_for_model(Device)
        field = CustomField.objects.filter(name=name).first()
        if field is None:
            field = CustomField(name=name, label=label, type=kind)
            field.full_clean()
            field.save()
            self.made["custom field"] += 1
        elif field.type != kind:
            raise Reject(f"custom field {name} exists with type {field.type}, this script needs {kind}")
        if not field.object_types.filter(pk=ctype.pk).exists():
            field.object_types.add(ctype)
        self.fields_ok.add(name)

    def find_rack(self, name, site, location, device):
        """Two rooms may each have a rack R1, so the room decides."""
        key = (Rack, squash(name), site.pk, location.pk if location else None)
        if key in self.cache:
            return self.cache[key]
        hits = [k for k in Rack.objects.filter(site=site).select_related("location") if squash(k.name) == squash(name)]
        if location:
            hits = [k for k in hits if k.location_id == location.pk] or [k for k in hits if not k.location_id]
        elif len(hits) > 1:
            if device and device.rack in hits:
                return device.rack
            raise Reject(f"rack {name} exists in {len(hits)} rooms of {site}; the file must name the room")
        self.cache[key] = hits[0] if hits else self.make(Rack, name=name, site=site, location=location)
        return self.cache[key]

    # -------------------------------- one row -----------------------------
    def find_device(self, r, site):
        if r.get("serial"):
            hits = list(Device.objects.filter(serial__iexact=r["serial"])[:2])
            if len(hits) > 1:
                raise Reject(f"serial {r['serial']} is on more than one device in NetBox")
            if hits:
                return hits[0]
        if r.get("asset_tag"):
            hit = Device.objects.filter(asset_tag__iexact=r["asset_tag"]).first()
            if hit:
                if hit.serial and r.get("serial"):
                    raise Reject(f"asset tag {r['asset_tag']} already belongs to {hit} with serial {hit.serial}")
                return hit
        if r.get("name"):
            hits = list(Device.objects.filter(name__iexact=r["name"], site=site)[:2])
            if len(hits) > 1:
                raise Reject(f"name {r['name']} is on more than one device in {site}")
            if hits:
                hit = hits[0]
                if hit.serial and r.get("serial"):
                    raise Reject(f"name {r['name']} already exists in {site} with another serial ({hit.serial})")
                return hit
        return None

    def import_row(self, r, extra, data, warn):
        text = " ".join(r.get(k, "") for k in ("role", "model", "name", "description"))
        hit = NOT_A_DEVICE.search(" ".join(r.get(k, "") for k in ("role", "model"))) or (
            not r.get("model") and NOT_A_DEVICE.search(text))
        if hit:
            raise Reject(f"not a device ({hit.group()}): belongs in modules, inventory items or contracts")
        if not r.get("name") and not r.get("serial"):
            raise Reject("no name and no serial")

        serial = r.get("serial", "").lower()
        if serial and serial in self.seen_serials:
            raise Reject(f"serial {r['serial']} repeated in the file, first at {self.seen_serials[serial]}")

        site_name = r.get("site") or data["default_site"]
        if not site_name:
            raise Reject("no site / data center")
        site = self.get(Site, site_name)
        device = self.find_device(r, site)
        if device and not data["update_existing"]:
            return device, "unchanged"

        # vendor / type / role
        model = r.get("model", "")
        bare = re.sub(r"^(cisco|palo ?alto|fortinet|f5)\s+", "", model, flags=re.I)
        hint = next((h for h in MODEL_HINTS if re.match(h[0], bare, re.I)), (None,) * 4)
        vendor_name = r.get("manufacturer") or hint[1] or ""
        vendor_name = VENDOR_LOOKUP.get(norm(vendor_name), vendor_name)
        position, span = parse_unit(r["position"]) if r.get("position") else (None, None)
        if r.get("position") and position is None:
            warn(f"rack unit '{r['position']}' not understood, ignored")
        dtype = None
        if model and vendor_name:
            height = span
            if r.get("u_height"):
                m = re.search(r"\d+(\.5)?", r["u_height"])
                height = Decimal(m.group()) if m else span
            dtype = self.device_type(self.get(Manufacturer, vendor_name), model, height)
            if height and dtype.u_height != height:
                warn(f"file says {height}U, device type {dtype.model} is {dtype.u_height}U")
        elif device is None:
            raise Reject("no model" if not model else f"no manufacturer for model {model}")

        role = None
        if r.get("role") or device is None:
            role_name = r.get("role") or hint[2]
            if not role_name:
                role_name = data["default_role"] or "Unclassified"
                warn(f"no role, set to {role_name}")
            role = self.get(DeviceRole, role_name, color="9e9e9e")

        values = {"site": site, "device_type": dtype, "role": role, "name": r.get("name"),
                  "serial": r.get("serial"), "asset_tag": r.get("asset_tag")}
        platform = r.get("platform") or (hint[3] if device is None or not device.platform else None)
        if platform:
            # "NX-OS" in the file is the same thing as an existing "Cisco NX-OS".
            full = f"{vendor_name} {platform}"
            known = next((p for p in Platform.objects.all() if squash(p.name) == squash(full)), None)
            values["platform"] = known or self.get(Platform, platform)
        if r.get("tenant"):
            values["tenant"] = self.get(Tenant, r["tenant"])
        if r.get("description"):
            values["description"] = r["description"][:200]
        if r.get("status"):
            status = STATUS_LOOKUP.get(norm(r["status"]))
            if status:
                values["status"] = status
            else:
                warn(f"status '{r['status']}' not recognised, " + ("left as is" if device else "set to active"))

        # room / rack / unit
        location = self.get(Location, r["location"], {"site": site}) if r.get("location") else None
        rack = None
        if r.get("rack"):
            rack = self.find_rack(r["rack"], site, location, device)
            if location and not rack.location_id:
                warn(f"rack {rack} has no room in NetBox, so {location} was not set")
            location = rack.location
        if location:
            values["location"] = location
        face = None
        if rack:
            values["rack"] = rack
            face = "rear" if "rear" in r.get("face", "").lower() else "front"
        else:
            position = None
        custom = {}
        if r.get("os_version"):
            self.ensure_field("os_version", "OS Version", "text")
            custom["os_version"] = r["os_version"]
        if r.get("support_end"):
            date = parse_date(r["support_end"])
            if date:
                self.ensure_field("support_end", "Support End", "date")
                custom["support_end"] = date
            else:
                warn(f"support date '{r['support_end']}' not readable")

        # write
        new = device is None
        if new:
            device = Device(status="active")
        else:
            device.snapshot()
        before = None if new else self.fingerprint(device)
        if not new and device.site_id != site.pk:
            device.location = device.rack = device.position = None
            device.face = ""
        for field, value in values.items():
            if value not in (None, ""):
                setattr(device, field, value)
        if rack and not new and before["rack"] != rack.pk:
            # Moved to another rack: the old room and unit no longer apply.
            device.location, device.position, device.face = rack.location, None, ""
        for field, value in custom.items():
            device.custom_field_data[field] = value
        if new or not device.comments:
            notes = [r["comments"]] if r.get("comments") else []
            if extra:
                notes += ["**From the asset file**", "\n".join(f"- {k}: {v}" for k, v in extra.items())]
            if notes:
                device.comments = "\n\n".join(notes)
        if position is not None:
            old = (device.position, device.face)
            device.position, device.face = position, face
            try:
                device.full_clean()
            except ValidationError as exc:
                if not set(getattr(exc, "message_dict", {})) & {"position", "face"}:
                    raise
                device.position, device.face = old
                kept = f"kept U{old[0]}" if old[0] else "unit left empty"
                warn(f"U{position} in rack {rack} not usable ({why(exc)}); {kept}")
        device.full_clean()
        changed = new or self.fingerprint(device) != before
        if changed:
            device.save()
        if new:
            self.made["device"] += 1
            device.tags.add(self.tag)

        if r.get("mgmt_ip"):
            made = self.made.copy()
            try:
                with transaction.atomic():
                    changed = self.set_ip(device, r["mgmt_ip"], warn) or changed
            except (Reject, ValidationError, DatabaseError, ValueError) as exc:
                self.made = made
                self.ip_failed += 1
                reason = f"NO MANAGEMENT IP: {r['mgmt_ip']} not saved, {why(exc)}"
                if data["require_ip"]:
                    raise Reject(reason) from exc
                warn(reason)
            else:
                self.ip_new += self.made["IP address"] - made["IP address"]
                self.ip_ok += 1
        if serial:
            self.seen_serials[serial] = self.where
        if not new and changed:
            after = self.fingerprint(device)
            self.diff = ", ".join(k for k in after if after[k] != before[k]) or "management IP"
        return device, "created" if new else "updated" if changed else "unchanged"

    @staticmethod
    def fingerprint(d):
        fields = ("site", "location", "rack", "device_type", "role", "platform", "tenant")
        out = {f: getattr(d, f + "_id") for f in fields}
        out.update({f: str(getattr(d, f) or "") for f in
                    ("name", "serial", "asset_tag", "status", "face", "description", "comments")})
        out["position"] = float(d.position) if d.position is not None else None
        out["cf"] = {k: str(v) for k, v in d.custom_field_data.items() if v not in (None, "")}
        return out

    def set_ip(self, device, text, warn):
        text = re.split(r"[\s,;]+", text.strip())[0]
        iface = ipaddress.ip_interface(text)
        host = str(iface.ip)
        if self.seen_ips.get(host, device.pk) != device.pk:
            raise Reject("another row of the file has the same address")
        parents = Prefix.objects.filter(vrf__isnull=True, prefix__net_contains_or_equals=host)
        parent = max(parents, key=lambda p: p.prefix.prefixlen, default=None)
        ip = IPAddress.objects.filter(vrf__isnull=True, address__net_host=host).first()
        if ip and ip.assigned_object_id:
            holder = getattr(ip.assigned_object, "device", None) or ip.assigned_object
            if holder != device:
                raise Reject(f"it already belongs to {holder}")
        port = ip.assigned_object if ip and ip.assigned_object_id else None
        if port is None:
            port = (device.interfaces.filter(mgmt_only=True).first()
                    or device.interfaces.filter(name__in=("mgmt0", "mgmt", "management")).first()
                    or self.make(Interface, device=device, name="mgmt0", type="other", mgmt_only=True))
        done = bare = False
        if parent is None:
            self.no_prefix.add(str(ipaddress.ip_network(f"{host}/{24 if iface.version == 4 else 64}", strict=False)))
        if ip is None:
            length = iface.network.prefixlen
            if "/" not in text:
                length = parent.prefix.prefixlen if parent else iface.ip.max_prefixlen
                bare = not parent
            ip = self.make(IPAddress, address=f"{host}/{length}", assigned_object=port,
                           tenant=(parent.tenant if parent and parent.tenant_id else device.tenant))
            ip.tags.add(self.tag)
            done = True
        elif not ip.assigned_object_id:
            ip.snapshot()
            ip.assigned_object = port
            ip.full_clean()
            ip.save()
            done = True
        slot = f"primary_ip{ip.family}"
        if getattr(device, slot + "_id") != ip.pk:
            device.refresh_from_db()
            old = getattr(device, slot)
            device.snapshot()
            setattr(device, slot, ip)
            device.full_clean()
            device.save()
            if old:
                warn(f"management IP changed to {ip}; the old {old} is still on the device, remove it if unused")
            done = True
        self.no_mask += bare
        self.seen_ips[host] = device.pk
        return done

    # --------------------------------- run --------------------------------
    def run(self, data, commit):
        self.cache, self.made, self.fields_ok = {}, Counter(), set()
        self.seen_serials, self.seen_ips, self.assumed, self.no_mask = {}, {}, set(), 0
        self.ip_ok, self.ip_new, self.ip_failed, self.no_prefix = 0, 0, 0, set()
        self.where = self.diff = ""
        for key, value in (("default_site", ""), ("require_ip", False), ("copy_columns", "")):
            data.setdefault(key, value)
        needed = [f"dcim.{a}_{m}" for m in ("device", "interface") for a in ("add", "change")] + [
            "ipam.add_ipaddress", "ipam.change_ipaddress", "tenancy.add_tenant", "extras.add_customfield",
            "extras.add_tag"] + [f"dcim.add_{m}" for m in (
                "site", "location", "rack", "manufacturer", "devicetype", "devicerole", "platform")]
        sheets = prepare(self, needed, data["workbook"])
        self.tag = Tag.objects.filter(slug="asset-import").first() or self.make(
            Tag, name="asset-import", slug="asset-import", color="2196f3")

        result, review, notes, taken, numeric = Counter(), [], [], 0, set()
        asked, present = set(), set()
        for sheet, rows, remarks in sheets:
            head, columns = find_header(rows)
            if head is None:
                if rows:
                    self.log_warning(f"Sheet **{sheet}** skipped: no header row with a name or serial column.")
                continue
            titles = rows[head]
            secret = [c for c, t in titles.items() if is_secret(t)]
            spare = {c: t for c, t in titles.items() if c not in columns and c not in secret}
            wanted = {norm(t) for t in (data["copy_columns"] or "").split(",") if t.strip()}
            copied = {c: t for c, t in spare.items() if norm(t) in wanted}
            asked.update(wanted)
            present.update(norm(t) for t in copied.values())
            self.log_info(f"Sheet **{sheet}**, header on row {head}: " +
                          ", ".join(f"{titles[c]} → `{k}`" for c, k in sorted(columns.items())))
            twins = {c: next(titles[x] for x, k in columns.items() if k == COLUMN_LOOKUP[norm(t)])
                     for c, t in spare.items() if COLUMN_LOOKUP.get(norm(t)) in columns.values()}
            if twins:
                self.log_warning("Two columns with the same meaning, not used: " + ", ".join(
                    f"**{titles[c]}** (using **{used}**)" for c, used in twins.items()))
            if copied:
                self.log_info("Copied to comments: " + ", ".join(copied.values()))
            ignored = [t for c, t in spare.items() if c not in copied and c not in twins]
            if ignored:
                self.log_info("Not mapped, ignored: " + ", ".join(ignored))
            if secret:
                self.log_warning("Never imported (credentials): " + ", ".join(titles[c] for c in secret))

            for number in sorted(n for n in rows if n > head):
                cells = rows[number]
                r = {k: re.sub(r"\s+", " ", cells[c]) for c, k in columns.items() if c in cells
                     and cells[c].lower() not in (JUNK_SERIAL if k in ("serial", "asset_tag") else JUNK)}
                if not r or all(norm(cells.get(c, "")) == norm(titles[c]) for c in columns):
                    continue
                if r.get("serial"):
                    r["serial"] = r["serial"].replace(" ", "")
                if data.get("only_rack") and squash(r.get("rack", "")) != squash(data["only_rack"]):
                    continue
                if data.get("max_rows") and taken >= data["max_rows"]:
                    break
                taken += 1
                self.where = f"{sheet} row {number}"
                extra = {t: cells[c] for c, t in copied.items() if c in cells and cells[c].lower() not in JUNK}
                warnings, label = [], r.get("name") or r.get("serial") or "?"
                for c, k in columns.items():
                    remark = remarks.get((number, c))
                    if remark == "formula":
                        warnings.append(f"{titles[c]}: formula without a saved result, open and save the file in Excel")
                    elif remark == "long" and k in ("serial", "asset_tag", "name"):
                        warnings.append(f"{titles[c]}: long number, Excel may have changed its last digits")
                    elif remark == "lost" and k in ("serial", "asset_tag") and r.pop(k, None):
                        warnings.append(f"{titles[c]} {cells[c]} was shortened by Excel, its digits are lost; left empty")
                    elif remark == "date" and k not in ("support_end", "comments", "description"):
                        warnings.append(f"{titles[c]}: Excel turned this value into a date")
                    elif remark == "number" and k == "os_version" and "." in cells[c]:
                        numeric.add(titles[c])
                made = self.made.copy()
                try:
                    with transaction.atomic():
                        device, outcome = self.import_row(r, extra, data, warnings.append)
                except (Reject, ValidationError, DatabaseError) as exc:
                    # The savepoint undid this row, so forget what it had created.
                    self.cache.clear()
                    self.fields_ok.clear()
                    self.made = made
                    result["needs review"] += 1
                    review.append((sheet, number, r.get("name", ""), r.get("serial", ""), why(exc)))
                    self.log_failure(f"{self.where} **{label}**: {why(exc)}")
                    continue
                result[outcome] += 1
                for w in warnings:
                    notes.append((sheet, number, r.get("name", ""), r.get("serial", ""), w))
                if outcome == "updated":
                    outcome += f" ({self.diff})"
                line = f"{self.where} **{label}**: {outcome}" + ("; " + "; ".join(warnings) if warnings else "")
                (self.log_warning if warnings else self.log_success)(line, obj=device if commit else None)

        if self.assumed:
            self.log_warning("Height assumed 1U, check these new device types: " + ", ".join(sorted(self.assumed)))
        if asked - present:
            self.log_warning("Asked to copy, but refused or not in the file: " + ", ".join(sorted(asked - present)))
        if numeric:
            self.log_warning(f"Column {', '.join(sorted(numeric))} holds numbers, not text: a version 10.10 typed that "
                             "way reaches NetBox as 10.1. Format the column as Text in Excel and retype such cells.")
        if self.no_mask:
            self.log_warning(f"{self.no_mask} management IPs saved with a single-host mask: no mask in the file "
                             "and no parent prefix.")
        if self.no_prefix:
            self.log_warning("No prefix in NetBox covers these management networks. Add the prefixes first, then run "
                             "again: " + ", ".join(sorted(self.no_prefix)))
        if self.ip_ok or self.ip_failed:
            (self.log_failure if self.ip_failed else self.log_info)(
                f"Management IPs: {self.ip_ok} in place ({self.ip_new} new), **{self.ip_failed} rows NOT saved**")
        self.log_info(f"**{taken} rows** → " + ", ".join(f"{v} {k}" for k, v in result.items()))
        self.log_info("New objects: " + (", ".join(f"{v} {k}" for k, v in self.made.items()) or "none"))
        if not commit:
            self.log_warning("PREVIEW ONLY. Nothing was saved. Tick **Commit changes** to import.")

        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(("result", "sheet", "row", "name", "serial", "reason"))
        writer.writerows(("NOT IMPORTED", *x) for x in review)
        writer.writerows(("imported, check", *x) for x in notes)
        return out.getvalue()


# --------------------------------------------------------------------------
#                                 Prefixes
# --------------------------------------------------------------------------
PREFIX_COLUMNS = {
    "prefix": "prefix, subnet, cidr, network, network address, subnet address, ip subnet, ip network, "
              "network/mask, subnet/mask, ip range, range, ip address, ip, "
              "الشبكة, السبنت, عنوان الشبكة, سبنت",
    "mask": "mask, subnet mask, netmask, network mask, prefix length, length, القناع",
    "vrf": "vrf, vrf name",
    "site": "site, data center, datacenter, dc, location, الموقع, الداتا سنتر",
    "tenant": "tenant, environment, env, البيئة",
    "role": "role, prefix role, function",
    "zone": "zone, security zone, الزون",
    "vlan": "vlan, vlan id, vid, vlan no, vlan number, رقم الفلان",
    "status": "status, state, الحالة",
    "description": "description, desc, name, network name, subnet name, vlan name, purpose, usage, used for, "
                   "الوصف, الاسم, الاستخدام",
    "team": "team, owner, department, الفريق, المالك, القسم",
}
PREFIX_STATUSES = {"container": "container, summary, supernet", "active": "active, used, in use, up, فعال, مستخدم",
                   "reserved": "reserved, reserve, free, available, planned, محجوز",
                   "deprecated": "deprecated, old, retired, decommissioned"}
PREFIX_LOOKUP, PREFIX_STATUS_LOOKUP = table(PREFIX_COLUMNS), table(PREFIX_STATUSES)
PREFIX_RANK = {norm(a): n for names in PREFIX_COLUMNS.values() for n, a in enumerate(names.split(","))}


def parse_prefix(text, mask=""):
    """'10.1.1.0/24', '10.1.1.0 255.255.255.0', '10.1.1.0-10.1.1.255' or address + mask cell -> (network, exact)."""
    text = re.sub(r"\s*([/-])\s*", r"\1", text.replace("\\", "/").replace("–", "-").strip())
    if "-" in text:
        first, last = (ipaddress.ip_address(x) for x in text.split("-", 1))
        nets = list(ipaddress.summarize_address_range(first, last))
        if len(nets) != 1:
            raise ValueError("this range is not one single prefix")
        return nets[0], True
    if "/" not in text and " " in text:
        text = "/".join(text.split(None, 1))
    if "/" not in text:
        mask = mask.strip().lstrip("/")
        if not mask:
            raise ValueError("no mask")
        text = f"{text}/{mask}"
    face = ipaddress.ip_interface(text)
    return face.network, face.ip == face.network.network_address


def vlan_text(r, extra=()):
    """The description NetBox gets: 'DQ-INNER | VLAN 10 | QA Team'."""
    vlan = r.get("vlan", "")
    parts = [r.get("zone"), f"VLAN {vlan}" if vlan.isdigit() else vlan, r.get("description"), r.get("team"), *extra]
    return " | ".join(p for p in parts if p)


class PrefixImport(Script):
    class Meta:
        name = "Prefix Import (only the missing ones)"
        description = "Upload the prefix .xlsx or .csv. Adds what NetBox lacks, never changes what it has. Commit off = preview."
        commit_default = False
        job_timeout = 1800

    workbook = WorkbookVar(label="File (.xlsx or .csv)", description="The whole list. Existing prefixes are skipped.")
    vrf = ObjectVar(model=VRF, label="VRF", required=False,
                    description="For rows whose file does not name a VRF. Empty = Global.")

    def known(self, model, name):
        if model not in self.names:
            self.names[model] = {}
            for obj in model.objects.all():
                self.names[model].setdefault(squash(obj.name), obj)
        return self.names[model].get(squash(name))

    @staticmethod
    def columns_of(rows):
        head, columns = find_header(rows, PREFIX_LOOKUP, PREFIX_RANK, ("prefix",), 1)
        if head is not None:
            return head, columns
        hits = Counter(c for cells in rows.values() for c, v in cells.items()
                       if re.fullmatch(r"\d+\.\d+\.\d+\.\d+/\d+", v))
        if hits and hits.most_common(1)[0][1] >= 3:
            return 0, {hits.most_common(1)[0][0]: "prefix"}
        return None, {}

    def add(self, net, r, warn):
        extra = []
        values = {"vrf": self.default_vrf}
        if r.get("vrf") and norm(r["vrf"]) not in ("global", "default"):
            values["vrf"] = self.known(VRF, r["vrf"])
            if not values["vrf"]:
                raise Reject(f"VRF {r['vrf']} is not in NetBox")
        elif r.get("vrf"):
            values["vrf"] = None
        for key, model in (("site", Site), ("tenant", Tenant), ("role", Role)):
            if r.get(key):
                obj = self.known(model, r[key])
                if obj:
                    values["scope" if key == "site" else key] = obj
                else:
                    extra.append(r[key])
                    warn(f"{key} '{r[key]}' is not in NetBox, kept in the description")
        if "tenant" not in values:
            parents = Prefix.objects.filter(vrf=values["vrf"], prefix__net_contains=str(net), tenant__isnull=False)
            parent = max(parents, key=lambda p: p.prefix.prefixlen, default=None)
            if parent:
                values["tenant"] = parent.tenant
        if r.get("status"):
            values["status"] = PREFIX_STATUS_LOOKUP.get(norm(r["status"]), "active")
            if norm(r["status"]) not in PREFIX_STATUS_LOOKUP:
                warn(f"status '{r['status']}' not recognised, set to active")
        text = vlan_text(r, extra)
        if len(text) > 200:
            warn("description cut at 200 characters")
        prefix = Prefix(prefix=str(net), description=text[:200], **values)
        prefix.full_clean()
        prefix.save()
        prefix.tags.add(self.tag)
        return prefix

    def run(self, data, commit):
        self.names, self.default_vrf = {}, data.get("vrf")
        sheets = prepare(self, ["ipam.add_prefix", "extras.add_tag"], data["workbook"])
        self.tag = Tag.objects.filter(slug="prefix-import").first()
        if not self.tag:
            self.tag = Tag(name="prefix-import", slug="prefix-import", color="4caf50")
            self.tag.full_clean()
            self.tag.save()
        existing = {}
        for p in Prefix.objects.select_related("vrf"):
            existing.setdefault(str(p.prefix.cidr), []).append(p.vrf)
        self.log_info("NetBox has now: " + (", ".join(f"{n} in {v}" for v, n in Counter(
            str(v or "Global") for vrfs in existing.values() for v in vrfs).items()) or "no prefixes"))

        seen, rows_out, count, skipped = {}, [], Counter(), 0
        for sheet, rows, _remarks in sheets:
            head, columns = self.columns_of(rows)
            if head is None:
                if rows:
                    self.log_warning(f"Sheet **{sheet}** skipped: no prefix or subnet column found.")
                continue
            titles = rows.get(head, {})
            if head:
                self.log_info(f"Sheet **{sheet}**, header on row {head}: " +
                              ", ".join(f"{titles[c]} → `{k}`" for c, k in sorted(columns.items())))
                other = [t for c, t in titles.items() if c not in columns]
                if other:
                    self.log_info("Not used: " + ", ".join(other))
            else:
                self.log_warning(f"Sheet **{sheet}** has no header row, only the prefix column is used.")
            for number in sorted(n for n in rows if n > head):
                r = {k: re.sub(r"\s+", " ", rows[number][c]) for c, k in columns.items()
                     if c in rows[number] and rows[number][c].lower() not in JUNK}
                if not r.get("prefix"):
                    skipped += 1
                    continue
                where, warnings = f"{sheet} row {number}", []
                try:
                    net, exact = parse_prefix(r["prefix"], r.get("mask", ""))
                except ValueError as exc:
                    count["to review"] += 1
                    rows_out.append(("NOT ADDED", sheet, number, r["prefix"], str(exc)))
                    self.log_failure(f"{where} **{r['prefix']}**: {exc}")
                    continue
                named = r.get("vrf") or self.default_vrf
                key = (str(net), squash(named) if named else "")
                if key in seen:
                    count["repeated in the file"] += 1
                    rows_out.append(("repeated", sheet, number, str(net), f"first at {seen[key]}"))
                    continue
                seen[key] = where
                vrfs = existing.get(str(net), [])
                names = {squash(v.name) if v else "" for v in vrfs}
                wanted = "" if not named or norm(named) in ("global", "default") else squash(named)
                if vrfs and (not named or wanted in names):
                    count["already in NetBox"] += 1
                    continue
                if not exact:
                    warnings.append(f"file says {r['prefix']}, which is a host address; added as {net}")
                try:
                    with transaction.atomic():
                        prefix = self.add(net, r, warnings.append)
                except (Reject, ValidationError, DatabaseError) as exc:
                    count["to review"] += 1
                    rows_out.append(("NOT ADDED", sheet, number, str(net), why(exc)))
                    self.log_failure(f"{where} **{net}**: {why(exc)}")
                    continue
                count["added"] += 1
                rows_out.append(("added", sheet, number, str(net), "; ".join([prefix.description, *warnings])))
                line = f"{where} **{net}**: added, {prefix.description or 'no description'}"
                (self.log_warning if warnings else self.log_success)(
                    "; ".join([line, *warnings]), obj=prefix if commit else None)
        if skipped:
            self.log_info(f"{skipped} rows without a prefix were ignored.")
        self.log_info("**Result**: " + (", ".join(f"{v} {k}" for k, v in count.items()) or "nothing found"))
        if not commit:
            self.log_warning("PREVIEW ONLY. Nothing was saved. Tick **Commit changes** to add them.")
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(("result", "sheet", "row", "prefix", "detail"))
        writer.writerows(rows_out)
        return out.getvalue()


class PrefixCheck(Script):
    class Meta:
        name = "Prefix Check (read only)"
        description = "Finds duplicate, overlapping and mistyped prefixes. Changes nothing, with or without Commit."
        commit_default = False
        job_timeout = 900

    workbook = WorkbookVar(label="File (.xlsx or .csv)", required=False,
                           description="Optional: your prefix list, to compare it with NetBox.")

    def report(self, kind, title, lines, log):
        """One heading with a count, then one line per finding."""
        if not lines:
            self.log_success(f"**{title}**: none")
            return
        log(f"**{title}**: {len(lines)}")
        for prefix, detail in lines:
            log(f"{prefix}: {detail}")
            self.rows.append((kind, prefix, re.sub(r"[*`]", "", detail)))

    def run(self, data, commit):
        self.rows = []
        user = getattr(getattr(self, "request", None), "user", None)
        if user and not user.has_perm("ipam.view_prefix"):
            raise AbortScript("Your account may not view prefixes.")
        prefixes = list(Prefix.objects.select_related("vrf"))
        groups = {}
        for p in prefixes:
            groups.setdefault(p.vrf, []).append((ipaddress.ip_network(str(p.prefix.cidr)), p))
        self.log_info("Checked: " + (", ".join(f"{len(v)} in {k or 'Global'}" for k, v in groups.items()) or "nothing"))

        def say(p):
            return p.description or "no description"

        # 1. the same prefix twice in one VRF
        twice = []
        for vrf, items in groups.items():
            for net, n in Counter(net for net, _ in items).items():
                if n > 1:
                    twice.append((str(net), f"{n} times in {vrf or 'Global'}: "
                                  + " / ".join(say(p) for x, p in items if x == net)))
        self.report("DUPLICATE", "1. Same prefix entered twice", twice, self.log_failure)

        # 2. a prefix inside another one that is not a container
        inside = {}
        for items in groups.values():
            stack = []
            for net, p in sorted(items, key=lambda x: (x[0].version, x[0].network_address, x[0].prefixlen)):
                while stack and not (stack[-1][0].version == net.version and net.subnet_of(stack[-1][0])):
                    stack.pop()
                if stack and stack[-1][0] != net and stack[-1][1].status != "container":
                    inside.setdefault(stack[-1][1].pk, (stack[-1][1], []))[1].append((net, p))
                stack.append((net, p))
        self.report("OVERLAP", "2. Subnets inside a prefix that is not a Container", [
            (str(parent.prefix), f"({say(parent)}) holds " + ", ".join(f"{net} ({say(p)})" for net, p in children))
            for parent, children in inside.values()], self.log_warning)

        # 3. one VLAN name on two different prefixes: usually a typing mistake
        names = {}
        for p in prefixes:
            for part in p.description.split(";"):
                m = re.search(r"\bVLAN\s*(\d+)\s*\|\s*(.+)$", part.strip(), re.I)
                if m:
                    names.setdefault((m.group(1), squash(m.group(2))), {})[p.pk] = p
        pairs = {}
        for found in names.values():
            if len({str(p.prefix) for p in found.values()}) > 1:
                pairs[tuple(sorted(found))] = found
        self.report("SAME VLAN AND NAME", "3. Same VLAN and name on different prefixes", [
            (" and ".join(str(p.prefix) for p in found.values()), " / ".join(dict.fromkeys(
                say(p) for p in found.values()))) for found in pairs.values()], self.log_warning)

        # 4. address space that is not private
        shared = ipaddress.ip_network("100.64.0.0/10")
        public = [(net, p) for items in groups.values() for net, p in items
                  if not net.is_private and not (net.version == 4 and net.subnet_of(shared))]
        self.report("PUBLIC", "4. Public address space, confirm that it is yours", [
            (str(net), say(p)) for net, p in public
            if not any(o != net and o.version == net.version and net.subnet_of(o) for o, _ in public)], self.log_warning)

        # 5. against the file
        if data.get("workbook"):
            try:
                sheets = read_file(data["workbook"])
            except (zipfile.BadZipFile, KeyError, ValueError, csv.Error, ElementTree.ParseError) as exc:
                raise AbortScript(f"Cannot read this file: {exc}.") from exc
            listed, unread = {}, []
            for sheet, rows, _remarks in sheets:
                head, columns = PrefixImport.columns_of(rows)
                back = {k: c for c, k in columns.items()}
                for number in sorted(n for n in rows if head is not None and n > head):
                    value = rows[number].get(back["prefix"], "")
                    if value.lower() in JUNK:
                        continue
                    try:
                        net = parse_prefix(value, rows[number].get(back.get("mask"), ""))[0]
                        listed.setdefault(net, number)
                    except ValueError as exc:
                        unread.append((value, f"row {number}: {exc}"))
            if not listed:
                raise AbortScript("No prefix column was found in this file.")
            have = {net for items in groups.values() for net, _ in items}
            extra = []
            for items in groups.values():
                for net, p in sorted(items, key=lambda x: (x[0].version, x[0])):
                    if net in listed:
                        continue
                    same = [f for f in listed if f.version == net.version and f.network_address == net.network_address]
                    near = [f for f in listed if f.version == net.version and f.overlaps(net)]
                    if same:
                        note = "**DIFFERENT MASK**, the file has " + ", ".join(f"{f} (row {listed[f]})" for f in same)
                    elif any(net.subnet_of(f) for f in near):
                        note = "inside " + ", ".join(f"{f} (row {listed[f]})" for f in near) + " of the file"
                    elif near:
                        note = f"covers {len(near)} prefixes of the file"
                    else:
                        note = "nothing like it in the file"
                    extra.append((str(net), f"{note}. NetBox: {say(p)}, {p.status}"))
            self.report("NOT IN FILE", "5. In NetBox, not in the file", extra, self.log_warning)
            self.report("NOT IN NETBOX", "6. In the file, not in NetBox", [
                (str(f), f"row {n}") for f, n in listed.items() if f not in have], self.log_failure)
            if unread:
                self.report("UNREADABLE", "7. Rows of the file that could not be read", unread, self.log_failure)
        self.log_info("**Summary**: " + (", ".join(f"{n} {k}" for k, n in Counter(
            k for k, *_ in self.rows).items()) or "no findings") + ". Nothing was changed.")
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(("finding", "prefix", "detail"))
        writer.writerows(self.rows)
        return out.getvalue()


class VlanMatch(Script):
    """Reads 'ZONE | VLAN 101 | NAME ; ZONE2 | VLAN 101 | NAME' from each prefix description."""

    class Meta:
        name = "VLAN Match (link each subnet to its VLAN)"
        description = ("Reads the VLAN from each prefix description, creates missing VLANs in a group per zone, and links "
                       "them. Commit off = preview.")
        commit_default = False
        job_timeout = 1800

    workbook = WorkbookVar(label="File (.xlsx or .csv)", required=False,
                           description="Your prefix list. Used for prefixes whose description in NetBox has no VLAN.")
    fill = BooleanVar(label="Fill empty descriptions", default=False,
                      description="Prefixes with no description at all take the one from the file.")

    def from_file(self, workbook):
        """{network: description} of the file."""
        try:
            sheets = read_file(workbook)
        except (zipfile.BadZipFile, KeyError, ValueError, csv.Error, ElementTree.ParseError) as exc:
            raise AbortScript(f"Cannot read this file: {exc}.") from exc
        texts = {}
        for _sheet, rows, _remarks in sheets:
            head, columns = PrefixImport.columns_of(rows)
            for number in sorted(n for n in rows if head is not None and n > head):
                r = {k: re.sub(r"\s+", " ", rows[number][c]) for c, k in columns.items()
                     if c in rows[number] and rows[number][c].lower() not in JUNK}
                try:
                    texts.setdefault(parse_prefix(r.get("prefix", ""), r.get("mask", ""))[0], vlan_text(r))
                except ValueError:
                    continue
        if not texts:
            raise AbortScript("No prefix column was found in this file.")
        return texts

    @staticmethod
    def read(description):
        """-> list of (zone, vid, name) in the order written."""
        found = []
        for entry in description.split(";"):
            parts = [x.strip() for x in entry.split("|")]
            at = next((i for i, x in enumerate(parts) if re.fullmatch(r"VLAN\s*\d+", x, re.I)), None)
            if at is not None:
                name = " | ".join(x for x in parts[at + 1:] if x)
                found.append((parts[at - 1] if at else "", int(re.search(r"\d+", parts[at]).group()), name))
        return found

    def group(self, zone):
        key = squash(zone)
        if key not in self.groups:
            slug, n = slugify(zone)[:90] or f"zone-{zlib.crc32(zone.encode())}", 2
            while VLANGroup.objects.filter(slug=slug).exists():
                slug, n = f"{slugify(zone)[:90]}-{n}", n + 1
            obj = VLANGroup(name=zone, slug=slug)
            obj.full_clean()
            obj.save()
            self.groups[key] = obj
            self.made["VLAN groups"] += 1
        return self.groups[key]

    def vlan(self, zone, vid, name, warn):
        if not 1 <= vid <= 4094:
            raise Reject(f"VLAN {vid} is not a valid number")
        group = self.group(zone)
        vlan = VLAN.objects.filter(group=group, vid=vid).first()
        if vlan:
            base = re.sub(rf"-{vid}$", "", vlan.name)
            if name and squash(name) not in (squash(vlan.name), squash(base)):
                warn(f"VLAN {vid} in {zone} has two names: '{vlan.name}' (kept) and '{name}'")
            return vlan
        title = (name or f"VLAN-{vid}")[:58]
        if VLAN.objects.filter(group=group, name=title).exists():
            title = f"{title}-{vid}"  # one name on several VLANs; NetBox wants names unique in a group
        vlan = VLAN(group=group, vid=vid, name=title, status="active")
        vlan.full_clean()
        vlan.save()
        vlan.tags.add(self.tag)
        self.made["VLANs"] += 1
        return vlan

    def run(self, data, commit):
        guard(self, ["ipam.add_vlan", "ipam.add_vlangroup", "ipam.change_prefix", "extras.add_tag"])
        self.made = Counter()
        self.groups = {squash(g.name): g for g in VLANGroup.objects.all()}
        self.tag = Tag.objects.filter(slug="vlan-match").first()
        if not self.tag:
            self.tag = Tag(name="vlan-match", slug="vlan-match", color="ff9800")
            self.tag.full_clean()
            self.tag.save()
        texts = self.from_file(data["workbook"]) if data.get("workbook") else {}
        count, rows, without, users = Counter(), [], [], {}
        for prefix in Prefix.objects.select_related("vlan", "vlan__group"):
            found, source = self.read(prefix.description), ""
            text = texts.get(ipaddress.ip_network(str(prefix.prefix.cidr)), "")
            if not found and not prefix.vlan_id:
                found = self.read(text)
                source = "VLAN from the file" if found else ""
            if data.get("fill") and text and not prefix.description:
                prefix.snapshot()
                prefix.description = text[:200]
                prefix.full_clean()
                prefix.save()
                count["descriptions filled"] += 1
            if not found:
                if prefix.vlan_id:
                    count["already linked"] += 1
                else:
                    without.append(prefix)
                continue
            warnings, made, groups = [], self.made.copy(), dict(self.groups)
            try:
                with transaction.atomic():
                    if any(not zone for zone, _, _ in found):
                        raise Reject("the description has a VLAN but no zone before it")
                    vlans = list(dict.fromkeys(self.vlan(*x, warnings.append) for x in found))
                    if prefix.vlan_id and prefix.vlan not in vlans:
                        raise Reject(f"already linked to {prefix.vlan} in {prefix.vlan.group or 'no group'}, left as is")
                    outcome = "already linked"
                    if not prefix.vlan_id:
                        prefix.snapshot()
                        prefix.vlan = vlans[0]
                        prefix.full_clean()
                        prefix.save()
                        outcome = "linked"
            except (Reject, ValidationError, DatabaseError) as exc:
                self.made, self.groups = made, groups
                count["to review"] += 1
                rows.append(("TO REVIEW", prefix.prefix, "", "", why(exc)))
                self.log_failure(f"**{prefix.prefix}**: {why(exc)}")
                continue
            for v in vlans:
                users.setdefault(v, []).append(str(prefix.prefix))
            count[outcome] += 1
            main = prefix.vlan
            also = [f"{v.vid} in {v.group}" for v in vlans if v != main]
            note = "; ".join(([source] if source else []) + ([f"also VLAN {', '.join(also)}"] if also else []) + warnings)
            rows.append((outcome, prefix.prefix, f"{main.vid} {main.name}", main.group, note))
            if outcome == "linked" or warnings:
                (self.log_warning if warnings else self.log_success)(
                    f"**{prefix.prefix}** → VLAN {main.vid} {main.name} ({main.group})" + (f"; {note}" if note else ""),
                    obj=prefix if commit else None)
        many = {v: p for v, p in users.items() if len(p) > 1}
        if many:
            self.log_warning(f"**One VLAN with several subnets**: {len(many)}. Normal for a secondary subnet, "
                             "otherwise a mistake.")
            for v, p in many.items():
                self.log_warning(f"VLAN {v.vid} {v.name} ({v.group}): {', '.join(p)}")
                rows.append(("SEVERAL SUBNETS", ", ".join(p), f"{v.vid} {v.name}", v.group, ""))
        if without:
            self.log_info(f"**No VLAN found**: {len(without)}")
            for p in without:
                known = ipaddress.ip_network(str(p.prefix.cidr)) in texts
                where = "" if not texts else ", in the file without a VLAN" if known else ", not in the file"
                self.log_info(f"{p.prefix}: {p.description or 'no description'}{where}")
                rows.append(("no VLAN", p.prefix, "", "", (p.description or "no description") + where))
            count["without a VLAN"] = len(without)
        self.log_info("New: " + (", ".join(f"{n} {k}" for k, n in self.made.items()) or "nothing"))
        self.log_info("**Result**: " + ", ".join(f"{n} {k}" for k, n in count.items()))
        if not commit:
            self.log_warning("PREVIEW ONLY. Nothing was saved. Tick **Commit changes** to link them.")
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(("result", "prefix", "vlan", "group", "note"))
        writer.writerows(rows)
        return out.getvalue()

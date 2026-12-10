"""Storage destinations and portable metadata for Case delivery exports."""

import ipaddress
import json
import re
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from case_impact import TYPES
from reporting import current_report, pdf_report_path, report_filename
from mip import mip_archive_name

DESTINATIONS = {
    "pdf": ("completion_pdf_folder", "PDF report destination"),
    "mip": ("completion_mip_folder", "Standard MIP destination"),
}


def initialize(connection):
    if "delivery_exports" not in {row[1] for row in connection.execute("PRAGMA table_info(cases)")}:
        connection.execute("ALTER TABLE cases ADD COLUMN delivery_exports TEXT NOT NULL DEFAULT '{}'")


def track_sync(connection):
    connection.executescript("""
        CREATE TRIGGER IF NOT EXISTS sync_dirty_delivery_exports
        AFTER UPDATE OF delivery_exports ON cases
        BEGIN INSERT OR IGNORE INTO sync_dirty VALUES(NEW.id); END;
    """)


def is_web_destination(value):
    return value.lower().startswith(("http://", "https://"))


def normalize_destination(value):
    value = value.strip(" ")
    if not value:
        return ""
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("A destination cannot contain control characters.")
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", value) and not re.match(r"^[A-Za-z]:", value):
        if not is_web_destination(value):
            raise ValueError("Use an HTTP or HTTPS URL, a network share, or a filesystem path.")
        return normalize_web_destination(value)
    if value.startswith("\\\\") and not re.match(r"^\\\\[^\\/]+\\[^\\/]+(?:[\\/]|$)", value):
        raise ValueError(r"Enter a network share with both a server and share name, such as \\server\share.")
    return value


def normalize_web_destination(value):
    guidance = (
        "Use a direct HTTP or HTTPS base URL without credentials, a query string, or a fragment. "
        "Use %23 for a literal # in the URL path."
    )
    if any(char in value for char in ("?", "#", "\\")):
        raise ValueError(guidance)
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        port = parsed.port
        if parsed.netloc.startswith("["):
            if not re.fullmatch(r"\[[^\]]+\](?::[0-9]+)?", parsed.netloc):
                raise ValueError()
            host = f"[{ipaddress.IPv6Address(host)}]"
        else:
            host = host.encode("idna").decode("ascii")
            if not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?", host):
                raise ValueError()
        if parsed.username is not None or parsed.netloc.endswith(":"):
            raise ValueError()
    except (UnicodeError, ValueError):
        raise ValueError(guidance) from None

    for segment in unquote(parsed.path).split("/"):
        if segment in (".", "..") or "\\" in segment or any(ord(char) < 32 or ord(char) == 127 for char in segment):
            raise ValueError("Use a direct web destination path without dot segments or escaped control characters.")
    path = re.sub(r"%(?![0-9a-fA-F]{2})", "%25", parsed.path.rstrip("/"))
    path = quote(path, safe="/%!$&'()*+,;=:@")
    return urlunsplit((parsed.scheme, host + (f":{port}" if port is not None else ""), path, "", ""))


def folders(connection):
    settings = dict(connection.execute("SELECT name,value FROM site_settings WHERE name IN (?,?)",
                                       tuple(name for name, _ in DESTINATIONS.values())))
    return {kind: settings.get(name, "") for kind, (name, _) in DESTINATIONS.items()}


def append_filename(destination, filename):
    if is_web_destination(destination):
        return destination.rstrip("/") + "/" + quote(filename, safe="")
    if re.fullmatch(r"[A-Za-z]:", destination):
        return destination + filename  # A bare drive denotes its current directory.
    first_separator = re.search(r"[\\/]", destination)
    if destination.startswith("\\\\") or (":" in destination[:2] and first_separator is None):
        separator = "\\"
    else:
        separator = first_separator.group() if first_separator else "/"
    # Only backslash-style paths treat both slashes as trailing separators.
    trailing = "\\/" if separator == "\\" else "/"
    return destination.rstrip(trailing) + separator + filename


def export_metadata(value):
    if not isinstance(value, dict) or not set(value) <= DESTINATIONS.keys():
        raise ValueError("Invalid Case delivery export metadata.")
    for kind, entry in value.items():
        suffix = ".pdf" if kind == "pdf" else ".zip"
        extra = "digest" if kind == "pdf" else "include_samples"
        if not isinstance(entry, dict) or set(entry) != {"filename", "inputs", extra}:
            raise ValueError("Invalid Case delivery export record.")
        name = entry["filename"]
        if (
            not isinstance(name, str) or len(name) > 300 or not name.endswith(suffix)
            or any(char in name for char in "/\\") or any(ord(char) < 32 for char in name)
        ):
            raise ValueError("Invalid Case delivery export filename.")
        hashes = [entry["inputs"]]
        if kind == "pdf":
            hashes.append(entry["digest"])
        elif type(entry["include_samples"]) is not bool:
            raise ValueError("Invalid Case delivery export sample option.")
        if any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value) for value in hashes):
            raise ValueError("Invalid Case delivery export fingerprint.")
    return value


def recorded(c):
    return export_metadata(json.loads(c["delivery_exports"]))


def save_export(connection, c, kind, entry):
    metadata = recorded(c)
    if entry is None:
        metadata.pop(kind, None)
    else:
        metadata[kind] = entry
    connection.execute("UPDATE cases SET delivery_exports=? WHERE id=?",
                       (json.dumps(export_metadata(metadata)), c["id"]))


def input_fingerprint(snapshot, c, root, kind, include_samples=False):
    from case_sync import digest, fingerprint
    # Closing a Case changes stage/history without changing delivery inputs.
    snapshot = dict(snapshot)
    snapshot["case"] = {key: value for key, value in snapshot["case"].items()
                        if key not in ("delivery_exports", "stage")}
    snapshot["case"]["number"] = c["number"]
    snapshot["records"] = {key: value for key, value in snapshot["records"].items() if key != "history"}
    if kind == "pdf":
        snapshot.pop("records")
        snapshot["case"].pop("report_path")
        outputs = {current_report(c, root), pdf_report_path(current_report(c, root)).as_posix(), "reports/indicators-of-compromise.md"}
        snapshot["files"] = {rel: value for rel, value in snapshot["files"].items() if rel not in outputs}
    if include_samples:
        from standard_package import selected_files
        snapshot["samples"] = {
            rel: digest(path) for rel, path in selected_files(c, root, include_samples=True).items()
            if rel.startswith("samples/")
        }
    return fingerprint(snapshot)


def summary(connection, c, root, snapshot):
    number = c["number"]
    if c["external_system"] and c["external_number"]:
        number += f' | {c["external_system"]}: {c["external_number"]}'
    impact = "Unknown / not assessed"
    if c["impact_confirmed"]:
        excerpt = " ".join(c["impact_summary"].split())
        if len(excerpt) > 240:
            excerpt = excerpt[:239].rstrip() + "…"
        impact = f'{TYPES[c["impact_type"]]} — {excerpt}'
    elif c["impact_no_known"]:
        impact = "No known impact"

    artifact = pdf_report_path(current_report(c, root))
    expected = {
        "pdf": (artifact.name if c["report_path"] or (root / artifact).is_file()
                else pdf_report_path(report_filename(c)).name),
        "mip": mip_archive_name(c, "standard", False) + ".zip",
    }
    destinations = folders(connection)
    metadata = recorded(c)
    saved_snapshot = snapshot() if metadata else None
    lines = [
        "=== MARE CASE COMPLETION NOTICE ===",
        f"Case number: {number}",
        f'Case title: {c["name"]}',
        f"Impact: {impact}",
        f'TLP: {c["tlp"]}',
    ]
    notices = []
    links = []
    for kind, label in (("pdf", "PDF Report"), ("mip", "MIP Package")):
        entry = metadata.get(kind)
        destination = destinations[kind]
        filename = entry["filename"] if entry else expected[kind]
        if destination:
            try:
                destination = normalize_destination(destination)
            except ValueError:
                destinations[kind] = destination = ""
        location = append_filename(destination, filename) if destination else "Not configured"
        lines.append(f"{label}: {location}")
        if is_web_destination(destination):
            links.append((label, location))
        if not entry:
            notices.append(f"{label} uses an expected filename. No successful export is recorded.")
        elif (
            entry["inputs"] != input_fingerprint(saved_snapshot, c, root, kind, entry.get("include_samples", False))
            or (kind == "pdf" and (artifact.name != filename
                                   or saved_snapshot["files"].get(artifact.as_posix()) != entry["digest"]))
        ):
            notices.append(f"{label} refers to an older export. Regeneration may be required.")
    return {"text": "\n".join(lines), "notices": notices, "links": links, "ready": all(destinations.values())}

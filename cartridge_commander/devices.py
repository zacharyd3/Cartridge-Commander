"""Work out which device node is the changer, the tape drive and the drive's
generic (sg) device, so they needn't be named in settings.

Docker only gives a container the devices it is told to, but /sys describes
all of the server's hardware.  So the nodes in /dev are matched to /sys by
device number (their names may be symlinks' or anything else), and hardware
the server has but the container wasn't given can be named in the logs.
"""

import os
import re
import stat
from typing import Any, Dict, List, Optional, Tuple

_PDT_TAPE, _PDT_CHANGER = "1", "8"      # SCSI peripheral device types

ROLES = {"changer": "tape changer", "tape": "tape drive", "sg": "tape drive's generic device"}


def _read(path: str) -> str:
    try:
        with open(path) as f:
            return f.read().replace("\0", "").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def _natural(name: str) -> List[Any]:
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", name)]


def _nodes(dev: str) -> Dict[str, str]:
    """{"major:minor": path} of the character devices in /dev."""
    out: Dict[str, str] = {}
    try:
        names = sorted(os.listdir(dev), key=_natural)
    except OSError:
        return out
    for name in names:
        path = os.path.join(dev, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        if stat.S_ISCHR(st.st_mode):
            out.setdefault(f"{os.major(st.st_rdev)}:{os.minor(st.st_rdev)}", path)
    return out


def scan(sys_class: str = "/sys/class", dev: str = "/dev") -> List[Dict[str, Any]]:
    """Every SCSI device on the server: its role (None if not tape hardware),
    host name, SCSI address, model, and its node here (None if not passed in)."""
    nodes = _nodes(dev)
    out = []
    for cls, pattern in (("scsi_generic", r"sg\d+"), ("scsi_tape", r"nst\d+")):
        base = os.path.join(sys_class, cls)
        try:
            names = sorted((n for n in os.listdir(base) if re.fullmatch(pattern, n)), key=_natural)
        except OSError:
            continue
        for name in names:
            d = os.path.join(base, name)
            pdt = _read(f"{d}/device/type")
            role = ("tape" if cls == "scsi_tape"
                    else {_PDT_CHANGER: "changer", _PDT_TAPE: "sg"}.get(pdt))
            number = _read(f"{d}/dev")
            out.append({
                "role": role, "name": name, "number": number, "node": nodes.get(number),
                "address": os.path.basename(os.path.realpath(f"{d}/device")),
                "model": f"{_read(f'{d}/device/vendor')} {_read(f'{d}/device/model')}".strip(),
            })
    return out


def _library(found: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """The one device for each role.  Devices the container has come first, and
    the drive is the one at the changer's own SCSI target, if there is one."""
    out: Dict[str, Dict[str, Any]] = {}

    def pick(role: str, near: Optional[str]) -> None:
        cands = [f for f in found if f["role"] == role]
        if cands:
            out[role] = min(cands, key=lambda f: (f["node"] is None, near is not None and not near_match(f, near)))

    def near_match(f: Dict[str, Any], addr: str) -> bool:
        return f["address"] == addr or f["address"].rsplit(":", 1)[0] == addr

    pick("changer", None)
    changer = out.get("changer")
    pick("tape", changer["address"].rsplit(":", 1)[0] if changer else None)
    tape = out.get("tape")
    pick("sg", tape["address"] if tape else None)
    # Health data from some other drive would be worse than none.
    if tape and out.get("sg") and out["sg"]["address"] != tape["address"]:
        del out["sg"]
    return out


def resolve(settings: Dict[str, Tuple[str, str, str]], sys_class: str = "/sys/class",
            dev: str = "/dev") -> Tuple[Dict[str, str], List[str], List[str]]:
    """Pick the path for each role.

    ``settings`` maps role to (variable name, its value, default path).  An
    empty value or "auto" means detect; "none" turns it off.  A path that is
    set is used unless it is missing or is some other kind of device while the
    right one was found.  Returns (paths, notes, problems) to be logged.
    """
    found = scan(sys_class, dev)
    library = _library(found)
    by_number = {f["number"]: f for f in found}
    paths: Dict[str, str] = {}
    notes: List[str] = []
    problems: List[str] = []
    for role, (var, value, default) in settings.items():
        value = value.strip()
        what = ROLES[role]
        hw = library.get(role)
        node = hw["node"] if hw else None
        if value.lower() == "none":
            paths[role] = ""
            continue
        if value and value.lower() != "auto":
            actual = None
            try:
                st = os.stat(value)
                actual = by_number.get(f"{os.major(st.st_rdev)}:{os.minor(st.st_rdev)}")
                wrong = bool(actual and actual["role"] != role)
                why = f"is a different device ({actual['model'] or 'unknown'})" if wrong else ""
            except OSError:
                wrong, why = True, "does not exist in the container"
            if not wrong or not node:
                paths[role] = value
                if wrong and hw:
                    problems.append(_not_passed(hw, what))
                continue
            problems.append(f"{var}={value!r} {why}; using {node} ({hw['model']}) instead. "
                            f"{var} can be removed: the {what} is found automatically.")
            paths[role] = node
            continue
        if node:
            paths[role] = node
            notes.append(f"Found the {what}: {node} ({hw['model']}).")
        elif default and os.path.exists(default):
            paths[role] = default
        else:
            paths[role] = ""
            if hw and role != "sg":
                problems.append(_not_passed(hw, what))
            elif role != "sg":
                problems.append(f"No {what} found on this server. Check that the library is powered on and "
                                f"connected, then restart the container (or set {var} to its path).")
    return paths, notes, problems


def _not_passed(hw: Dict[str, Any], what: str) -> str:
    return (f"The {what} ({hw['model']}) is /dev/{hw['name']} on this server, but the container was not given "
            f"it. Add a Device entry for /dev/{hw['name']} and click Apply.")

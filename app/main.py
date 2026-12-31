import logging
import logging.handlers as _lh
import os
import smtplib
import threading
import time
import urllib.request
from contextlib import asynccontextmanager
from datetime import datetime
from email.message import EmailMessage

import sqlalchemy as sa
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from database import get_db, get_setting, init_db, set_setting
from sqlalchemy.orm import aliased as _aliased
from models import Device, DeviceIPHistory, DeviceMAC, DevicePort, Notification, PortLink, Room, ScanRun, Setting, SwitchPort, TopologyPosition, Wlan
from scanner import get_network_range, scan_network

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

APP_VERSION = 29

_scan_lock  = threading.Lock()
_scan_state: dict = {"running": False, "started_at": None}
_scheduler  = BackgroundScheduler(daemon=True)

_VALID_PORT_TYPES = {"RJ45", "SFP+"}
_VALID_SPEEDS     = {"10M", "100M", "1G", "2.5G", "10G", "25G", "40G", "100G"}


# ── notifications ──────────────────────────────────────────────────────────────

def _create_notification(ntype: str, title: str, body: str | None = None) -> None:
    try:
        with get_db() as db:
            db.add(Notification(
                type=ntype,
                title=title[:255],
                body=body[:2000] if body else None,
                created_at=datetime.utcnow(),
            ))
            db.flush()
            old_ids = db.execute(
                sa.select(Notification.id)
                .order_by(Notification.created_at.desc())
                .offset(200)
            ).scalars().all()
            if old_ids:
                db.execute(sa.delete(Notification).where(Notification.id.in_(old_ids)))
    except Exception:
        pass


_notif_tl = threading.local()


class _DBNotifHandler(logging.Handler):
    """Captures WARNING/ERROR log records from the main logger into the notifications table."""
    def emit(self, record: logging.LogRecord) -> None:
        if getattr(_notif_tl, "active", False):
            return
        _notif_tl.active = True
        try:
            ntype = "error" if record.levelno >= logging.ERROR else "warning"
            msg   = record.getMessage()
            body: str | None = None
            if record.exc_info:
                import traceback as _tb
                body = "".join(_tb.format_exception(*record.exc_info))
            _create_notification(ntype, msg[:255], body)
        except Exception:
            pass
        finally:
            _notif_tl.active = False


def _norm_mac(mac: str | None) -> str | None:
    if not mac:
        return None
    digits = mac.strip().lower().replace(":", "").replace("-", "").replace(".", "")
    if len(digits) != 12 or not all(c in "0123456789abcdef" for c in digits):
        raise ValueError(f"Invalid MAC address: {mac!r}")
    return ":".join(digits[i:i+2] for i in range(0, 12, 2))


def _send_new_device_email(new_devices: list[dict]) -> None:
    host     = get_setting("smtp_host", "")
    port     = int(get_setting("smtp_port", "587") or 587)
    user     = get_setting("smtp_user", "")
    password = get_setting("smtp_password", "")
    from_    = get_setting("smtp_from", "") or user or "netviewmyhome@localhost"
    to_      = get_setting("smtp_to", "")
    tls      = get_setting("smtp_tls", "true").lower() == "true"

    if not host or not to_:
        raise ValueError("smtp_host and smtp_to must be configured")

    n = len(new_devices)
    subject = f"NetViewMyHome: {n} new device{'s' if n != 1 else ''} discovered"
    lines = [f"{n} new device{'s' if n != 1 else ''} discovered on your network:\n"]
    for d in new_devices:
        lines.append(f"  IP:       {d.get('ip_address', '—')}")
        if d.get("hostname"):
            lines.append(f"  Hostname: {d['hostname']}")
        if d.get("mac_address"):
            lines.append(f"  MAC:      {d['mac_address']}")
        if d.get("vendor"):
            lines.append(f"  Vendor:   {d['vendor']}")
        lines.append("")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"]    = from_
    msg["To"]      = to_
    msg.set_content("\n".join(lines))

    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=10) as smtp:
            if user and password:
                smtp.login(user, password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=10) as smtp:
            if tls:
                smtp.starttls()
            if user and password:
                smtp.login(user, password)
            smtp.send_message(msg)
    logger.info("New device notification sent to %s (%d device(s))", to_, n)


def _send_ip_change_email(changes: list[dict]) -> None:
    try:
        host     = get_setting("smtp_host", "")
        port     = int(get_setting("smtp_port", "587") or 587)
        user     = get_setting("smtp_user", "")
        password = get_setting("smtp_password", "")
        from_    = get_setting("smtp_from", "") or user or "netviewmyhome@localhost"
        to_      = get_setting("smtp_to", "")
        tls      = get_setting("smtp_tls", "true").lower() == "true"

        if not host or not to_:
            logger.warning("IP change email skipped: smtp_host or smtp_to not configured")
            return

        n = len(changes)
        subject = f"NetViewMyHome: {n} device IP change{'s' if n != 1 else ''} detected"
        lines = [f"{n} device{'s' if n != 1 else ''} changed IP address:\n"]
        for c in changes:
            label = c.get("name") or c.get("mac_address") or "unknown"
            lines.append(f"  Device:  {label}")
            lines.append(f"  Old IP:  {c['old_ip'] or '—'}")
            lines.append(f"  New IP:  {c['new_ip']}")
            if c.get("mac_address"):
                lines.append(f"  MAC:     {c['mac_address']}")
            lines.append("")

        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"]    = from_
        msg["To"]      = to_
        msg.set_content("\n".join(lines))

        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=10) as smtp:
                if user and password:
                    smtp.login(user, password)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=10) as smtp:
                if tls:
                    smtp.starttls()
                if user and password:
                    smtp.login(user, password)
                smtp.send_message(msg)
        logger.info("IP change notification sent to %s (%d change(s))", to_, n)
    except Exception:
        logger.exception("Failed to send IP change email")


def _lookup_vendor(mac: str) -> str | None:
    """Query macvendors.com for the vendor of a MAC address. Returns None on failure."""
    try:
        url = f"https://api.macvendors.com/{urllib.request.quote(mac)}"
        req = urllib.request.Request(url, headers={"Accept": "text/plain"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status == 200:
                return resp.read().decode().strip() or None
    except Exception:
        pass
    return None


def _fill_missing_vendors() -> None:
    """Look up vendor via macvendors.com for devices that have a MAC and haven't been looked up yet."""
    with get_db() as db:
        devices = db.execute(
            sa.select(Device).where(
                Device.mac_address.isnot(None),
                Device.vendor_looked_up.is_(False),
            )
        ).scalars().all()
        ids_macs = [(d.id, d.mac_address) for d in devices]

    for device_id, mac in ids_macs:
        vendor = _lookup_vendor(mac)
        with get_db() as db:
            d = db.get(Device, device_id)
            if d:
                if vendor:
                    d.vendor = vendor
                d.vendor_looked_up = True
        if vendor:
            logger.info("Vendor lookup: device %d (%s) → %s", device_id, mac, vendor)
        time.sleep(0.6)  # stay under macvendors.com free-tier rate limit (2 req/s)


def _record_ip_history(db, device_id: int, ip_address: str, changed_at: datetime) -> None:
    db.add(DeviceIPHistory(device_id=device_id, ip_address=ip_address, changed_at=changed_at))
    db.flush()
    rows = db.execute(
        sa.select(DeviceIPHistory)
        .where(DeviceIPHistory.device_id == device_id)
        .order_by(DeviceIPHistory.changed_at.desc())
    ).scalars().all()
    for old in rows[5:]:
        db.delete(old)


def _run_scan() -> None:
    if not _scan_lock.acquire(blocking=False):
        logger.info("Scan already running — skipping")
        return

    _scan_state["running"] = True
    _scan_state["started_at"] = datetime.utcnow()
    scan_id: int | None = None

    try:
        with get_db() as db:
            run = ScanRun(started_at=_scan_state["started_at"], status="running")
            db.add(run)
            db.flush()
            scan_id = run.id

        nr = get_setting("network_range") or None
        ps = get_setting("port_scan_enabled", "true").lower() == "true"
        devices, network_range = scan_network(network_range=nr, port_scan=ps)
        now = datetime.utcnow()

        new_devices: list[dict] = []
        ip_changes:  list[dict] = []

        with get_db() as db:
            db.execute(
                sa.update(Device).values(is_online=False)
                .where(sa.or_(Device.is_switch == False, Device.ip_address.isnot(None)))  # noqa: E712
            )

            for d in devices:
                mac = d["mac_address"]
                ip  = d["ip_address"]
                existing = None

                # MAC is the stable UID (DB-enforced unique) — look up by MAC first
                if mac:
                    existing = db.execute(
                        sa.select(Device).where(Device.mac_address == mac).limit(1)
                    ).scalar_one_or_none()

                # Fall back to IP lookup (handles devices without MAC)
                if not existing:
                    existing = db.execute(
                        sa.select(Device).where(Device.ip_address == ip)
                    ).scalar_one_or_none()

                if existing:
                    # Detect IP change
                    if existing.ip_address != ip:
                        old_ip = existing.ip_address
                        logger.info(
                            "IP change detected: device %s (MAC %s) %s → %s",
                            existing.id, mac or existing.mac_address, old_ip, ip,
                        )
                        # If another device holds the new IP, clear it first
                        conflict = db.execute(
                            sa.select(Device).where(Device.ip_address == ip, Device.id != existing.id)
                        ).scalar_one_or_none()
                        if conflict:
                            conflict.ip_address = None
                            db.flush()
                        existing.ip_address = ip
                        _record_ip_history(db, existing.id, ip, now)
                        if old_ip:
                            ip_changes.append({
                                "name": existing.name or existing.hostname,
                                "mac_address": mac or existing.mac_address,
                                "old_ip": old_ip,
                                "new_ip": ip,
                            })
                    existing.is_online = True
                    existing.last_seen = now
                    existing.scan_count += 1
                    existing.open_ports = d["open_ports"]
                    old_mac = existing.mac_address
                    if mac:
                        existing.mac_address = mac
                        _upsert_device_mac(db, existing.id, mac, "wired")
                    if d["hostname"]:
                        existing.hostname = d["hostname"]
                    # nmap derives the vendor from the MAC it saw at this IP.
                    # When a device temporarily holds another device's IP (or a
                    # lease moves between devices), blindly adopting the scan
                    # vendor stamps the wrong label onto the record — and if
                    # nmap's OUI database doesn't know the real MAC, the wrong
                    # value sticks forever. So: on a MAC change, adopt nmap's
                    # vendor only when present and clear it otherwise, letting
                    # the macvendors.com backfill (_fill_missing_vendors)
                    # re-derive the correct one. With an unchanged MAC, never
                    # clobber an existing vendor with an empty scan result.
                    if mac and old_mac and mac != old_mac:
                        existing.vendor = d["vendor"] or None
                        if not d["vendor"]:
                            existing.vendor_looked_up = False
                    elif d["vendor"] and not existing.vendor:
                        existing.vendor = d["vendor"]
                else:
                    new_dev = Device(
                        ip_address=ip,
                        mac_address=mac,
                        hostname=d["hostname"],
                        vendor=d["vendor"],
                        os_info=d["os_info"],
                        is_online=True,
                        open_ports=d["open_ports"],
                        first_seen=now,
                        last_seen=now,
                        scan_count=1,
                    )
                    db.add(new_dev)
                    db.flush()
                    if mac:
                        _upsert_device_mac(db, new_dev.id, mac, "wired")
                    new_devices.append(d)

            online = len([d for d in devices if d["is_online"]])
            finished = datetime.utcnow()
            db.execute(
                sa.update(ScanRun)
                .where(ScanRun.id == scan_id)
                .values(
                    finished_at=finished,
                    status="completed",
                    network_range=network_range,
                    devices_found=len(devices),
                    devices_online=online,
                    duration_seconds=(finished - _scan_state["started_at"]).total_seconds(),
                )
            )

        for change in ip_changes:
            _create_notification(
                "ip_change",
                f"IP change: {change['name'] or change['mac_address'] or 'unknown'}",
                f"{change['old_ip']} → {change['new_ip']}",
            )
        for d in new_devices:
            _create_notification(
                "new_device",
                f"New device: {d['ip_address']}",
                f"Hostname: {d['hostname'] or '—'}   MAC: {d['mac_address'] or '—'}",
            )

        notify_new = get_setting("notify_new_device", "false")
        notify_ip  = get_setting("notify_ip_change",  "false")
        logger.info(
            "Scan complete: %d new device(s), %d IP change(s) — "
            "notify_new_device=%r notify_ip_change=%r",
            len(new_devices), len(ip_changes), notify_new, notify_ip,
        )

        if new_devices and notify_new.lower() == "true":
            threading.Thread(
                target=lambda: _send_new_device_email(new_devices),
                daemon=True, name="email-notify",
            ).start()

        if ip_changes:
            if notify_ip.lower() == "true":
                threading.Thread(
                    target=lambda c=ip_changes: _send_ip_change_email(c),
                    daemon=True, name="email-ip-change",
                ).start()
            else:
                logger.warning(
                    "IP change email suppressed: notify_ip_change=%r "
                    "(enable in Settings → Email Notifications and click Save)",
                    notify_ip,
                )

    except Exception as exc:
        logger.exception("Scan failed")
        if scan_id:
            try:
                with get_db() as db:
                    db.execute(
                        sa.update(ScanRun)
                        .where(ScanRun.id == scan_id)
                        .values(
                            finished_at=datetime.utcnow(),
                            status="failed",
                            error_message=str(exc)[:500],
                        )
                    )
            except Exception:
                pass
    finally:
        _scan_state["running"] = False
        _scan_lock.release()


LOG_FILE = os.environ.get("LOG_FILE", "/tmp/netview.log")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()

    _fh = _lh.RotatingFileHandler(
        LOG_FILE, maxBytes=4 * 1024 * 1024, backupCount=1, encoding="utf-8"
    )
    _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(_fh)

    _db_notif_handler = _DBNotifHandler()
    _db_notif_handler.setLevel(logging.WARNING)
    logging.getLogger("main").addHandler(_db_notif_handler)

    interval = int(get_setting("scan_interval", os.environ.get("SCAN_INTERVAL", "300")))
    _scheduler.add_job(_run_scan, "interval", seconds=interval, id="network_scan")
    _scheduler.start()

    threading.Thread(target=_run_scan, daemon=True, name="initial-scan").start()

    yield

    _scheduler.shutdown(wait=False)


app = FastAPI(title="NetViewMyHome", lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse("static/index.html")


# ── stats ─────────────────────────────────────────────────────────────────────

@app.get("/api/stats")
def api_stats():
    with get_db() as db:
        total = db.execute(sa.select(sa.func.count(Device.id))).scalar_one()
        online = db.execute(
            sa.select(sa.func.count(Device.id)).where(
                sa.or_(
                    Device.is_online.is_(True),
                    sa.and_(Device.is_switch == True, Device.ip_address.is_(None))  # noqa: E712
                )
            )
        ).scalar_one()
        last_scan = db.execute(
            sa.select(ScanRun)
            .where(ScanRun.status == "completed")
            .order_by(ScanRun.finished_at.desc())
            .limit(1)
        ).scalar_one_or_none()

        return {
            "total_devices": total,
            "online_devices": online,
            "offline_devices": total - online,
            "scan_running": _scan_state["running"],
            "scan_started_at": _scan_state["started_at"],
            "network_range": get_network_range(),
            "last_scan": _scan_to_dict(last_scan),
        }


# ── devices ───────────────────────────────────────────────────────────────────

def _upsert_device_mac(db, device_id: int, mac: str, type_: str) -> None:
    """Insert MAC into device_macs if not already present; never overrides existing type."""
    existing = db.execute(
        sa.select(DeviceMAC).where(DeviceMAC.mac_address == mac)
    ).scalar_one_or_none()
    if not existing:
        db.add(DeviceMAC(device_id=device_id, mac_address=mac, type=type_))
        db.flush()


def _device_macs(db, device_id: int) -> list:
    return db.execute(
        sa.select(DeviceMAC)
        .where(DeviceMAC.device_id == device_id)
        .order_by(DeviceMAC.id)
    ).scalars().all()


def _device_wlans(db, device_id: int) -> list:
    return db.execute(
        sa.select(Wlan).where(Wlan.device_id == device_id).order_by(Wlan.band, Wlan.ssid)
    ).scalars().all()


def _device_ip_history(db, device_id: int) -> list:
    return db.execute(
        sa.select(DeviceIPHistory)
        .where(DeviceIPHistory.device_id == device_id)
        .order_by(DeviceIPHistory.changed_at.desc())
        .limit(5)
    ).scalars().all()


def _device_ports(db, device_id: int) -> list:
    """Returns list of (SwitchPort, Device[switch], DevicePort) for the given device."""
    SwDev = _aliased(Device)
    return db.execute(
        sa.select(SwitchPort, SwDev, DevicePort)
        .join(PortLink, PortLink.port_a_id == SwitchPort.id)
        .join(DevicePort, DevicePort.id == PortLink.dev_port_id)
        .join(SwDev, SwDev.id == SwitchPort.switch_id)
        .where(DevicePort.device_id == device_id)
        .order_by(SwDev.ip_address, SwitchPort.port_number)
    ).all()


@app.get("/api/devices/duplicates")
def api_device_duplicates():
    """Return groups of devices that share the same MAC address."""
    with get_db() as db:
        # Collect all (device_id, mac) from device_macs
        mac_rows = db.execute(sa.select(DeviceMAC)).scalars().all()
        # Also cover devices.mac_address not yet in device_macs
        dev_rows = db.execute(
            sa.select(Device).where(Device.mac_address.isnot(None))
        ).scalars().all()

        mac_to_ids: dict[str, set[int]] = {}
        for m in mac_rows:
            mac_to_ids.setdefault(m.mac_address, set()).add(m.device_id)
        for d in dev_rows:
            mac_to_ids.setdefault(d.mac_address, set()).add(d.id)

        dup_macs = {mac: ids for mac, ids in mac_to_ids.items() if len(ids) > 1}
        if not dup_macs:
            return []

        all_ids = {did for ids in dup_macs.values() for did in ids}
        devices = {d.id: d for d in db.execute(
            sa.select(Device).where(Device.id.in_(all_ids))
        ).scalars().all()}
        rooms = _rooms_dict(db)

        return [
            {
                "mac_address": mac,
                "devices": [
                    {
                        "id": devices[did].id,
                        "name": devices[did].name,
                        "hostname": devices[did].hostname,
                        "ip_address": devices[did].ip_address,
                        "vendor": devices[did].vendor,
                        "is_online": devices[did].is_online,
                        "room": rooms.get(devices[did].room_id),
                    }
                    for did in sorted(ids) if did in devices
                ],
            }
            for mac, ids in sorted(dup_macs.items())
        ]


@app.get("/api/devices")
def api_devices():
    with get_db() as db:
        from sqlalchemy.dialects.postgresql import INET
        devices = db.execute(
            sa.select(Device)
            .order_by(sa.nullslast(sa.cast(Device.ip_address, INET)))
        ).scalars().all()
        # fetch all connections in one query and group by device
        SwDev = _aliased(Device)
        conn_rows = db.execute(
            sa.select(SwitchPort, SwDev, DevicePort)
            .join(PortLink, PortLink.port_a_id == SwitchPort.id)
            .join(DevicePort, DevicePort.id == PortLink.dev_port_id)
            .join(SwDev, SwDev.id == SwitchPort.switch_id)
        ).all()
        conns: dict[int, list] = {}
        for sp, sw, dp in conn_rows:
            conns.setdefault(dp.device_id, []).append((sp, sw, dp))
        wlan_rows = db.execute(sa.select(Wlan)).scalars().all()
        wlans_by_device: dict[int, list] = {}
        for w in wlan_rows:
            wlans_by_device.setdefault(w.device_id, []).append(w)
        hist_rows = db.execute(
            sa.select(DeviceIPHistory).order_by(DeviceIPHistory.device_id, DeviceIPHistory.changed_at.desc())
        ).scalars().all()
        hist_by_device: dict[int, list] = {}
        for h in hist_rows:
            bucket = hist_by_device.setdefault(h.device_id, [])
            if len(bucket) < 5:
                bucket.append(h)
        mac_rows = db.execute(
            sa.select(DeviceMAC).order_by(DeviceMAC.device_id, DeviceMAC.id)
        ).scalars().all()
        macs_by_device: dict[int, list] = {}
        for m in mac_rows:
            macs_by_device.setdefault(m.device_id, []).append(m)
        rooms = _rooms_dict(db)
        return [_device_to_dict(dev, conns.get(dev.id, []), rooms, wlans_by_device.get(dev.id, []), hist_by_device.get(dev.id, []), macs_by_device.get(dev.id, [])) for dev in devices]


@app.get("/api/devices/{device_id}")
def api_device(device_id: int):
    with get_db() as db:
        dev = db.get(Device, device_id)
        if not dev:
            raise HTTPException(status_code=404, detail="Device not found")
        return _device_to_dict(dev, _device_ports(db, device_id), _rooms_dict(db), _device_wlans(db, device_id), macs=_device_macs(db, device_id))


@app.post("/api/devices/{target_id}/merge/{source_id}")
def api_merge_devices(target_id: int, source_id: int):
    """Merge source into target: all data moved to target, source deleted."""
    if target_id == source_id:
        raise HTTPException(status_code=422, detail="Cannot merge a device with itself")
    with get_db() as db:
        target = db.get(Device, target_id)
        source = db.get(Device, source_id)
        if not target:
            raise HTTPException(status_code=404, detail="Target device not found")
        if not source:
            raise HTTPException(status_code=404, detail="Source device not found")

        # MACs: move source MACs to target (skip if already claimed elsewhere)
        for m in db.execute(sa.select(DeviceMAC).where(DeviceMAC.device_id == source_id)).scalars().all():
            conflict = db.execute(
                sa.select(DeviceMAC).where(DeviceMAC.mac_address == m.mac_address, DeviceMAC.device_id != source_id)
            ).scalar_one_or_none()
            if not conflict:
                m.device_id = target_id

        # IP history: reassign all rows
        db.execute(
            sa.update(DeviceIPHistory).where(DeviceIPHistory.device_id == source_id).values(device_id=target_id)
        )

        # WLANs: reassign
        db.execute(sa.update(Wlan).where(Wlan.device_id == source_id).values(device_id=target_id))

        # Device ports: reassign (PortLinks cascade via FK)
        db.execute(sa.update(DevicePort).where(DevicePort.device_id == source_id).values(device_id=target_id))

        # Switch ports: if source is a switch, reassign its ports to target
        db.execute(sa.update(SwitchPort).where(SwitchPort.switch_id == source_id).values(switch_id=target_id))

        # parent_id references
        db.execute(
            sa.update(Device).where(Device.parent_id == source_id).values(parent_id=target_id)
        )

        # Topology positions: delete source node position (target keeps its own)
        for nid in (f"sw_{source_id}", f"dev_{source_id}"):
            pos = db.get(TopologyPosition, nid)
            if pos:
                db.delete(pos)

        # Scalar fields: target wins if set, else take source's value
        if not target.name and source.name:
            target.name = source.name
        if not target.hostname and source.hostname:
            target.hostname = source.hostname
        if not target.vendor and source.vendor:
            target.vendor = source.vendor
        if not target.mac_address and source.mac_address:
            src_mac = source.mac_address
            source.mac_address = None
            db.flush()
            target.mac_address = src_mac
        if target.first_seen and source.first_seen:
            target.first_seen = min(target.first_seen, source.first_seen)
        target.scan_count += source.scan_count

        # IP: if target has no IP, take source's (clear source first to avoid UNIQUE clash)
        if not target.ip_address and source.ip_address:
            src_ip = source.ip_address
            source.ip_address = None
            db.flush()
            target.ip_address = src_ip

        db.flush()
        db.delete(source)
        db.flush()

        rooms = _rooms_dict(db)
        return _device_to_dict(target, _device_ports(db, target_id), rooms, _device_wlans(db, target_id),
                               macs=_device_macs(db, target_id))


@app.delete("/api/devices/{device_id}", status_code=204)
def api_delete_device(device_id: int):
    with get_db() as db:
        dev = db.get(Device, device_id)
        if not dev:
            raise HTTPException(status_code=404, detail="Device not found")
        db.delete(dev)


class DeviceUpdate(BaseModel):
    name: str | None = None
    vendor: str | None = None
    is_switch: bool | None = None
    is_virtual: bool | None = None
    parent_id: int | None = None
    is_wireless: bool | None = None
    is_access_point: bool | None = None
    room_id: int | None = None


@app.patch("/api/devices/{device_id}")
def api_update_device(device_id: int, body: DeviceUpdate):
    with get_db() as db:
        d = db.get(Device, device_id)
        if not d:
            raise HTTPException(status_code=404, detail="Device not found")
        if "name" in body.model_fields_set:
            d.name = body.name.strip() if body.name and body.name.strip() else None
        if "vendor" in body.model_fields_set:
            d.vendor = body.vendor.strip() if body.vendor and body.vendor.strip() else None
            if not d.vendor:
                d.vendor_looked_up = False
        if "is_switch" in body.model_fields_set:
            d.is_switch = bool(body.is_switch)
        if "is_virtual" in body.model_fields_set:
            d.is_virtual = bool(body.is_virtual)
            if not d.is_virtual:
                d.parent_id = None
        if "is_wireless" in body.model_fields_set:
            d.is_wireless = bool(body.is_wireless)
        if "is_access_point" in body.model_fields_set:
            d.is_access_point = bool(body.is_access_point)
        if "parent_id" in body.model_fields_set:
            if body.parent_id is not None:
                parent = db.get(Device, body.parent_id)
                if not parent:
                    raise HTTPException(status_code=404, detail="Parent device not found")
                if parent.is_virtual:
                    raise HTTPException(status_code=422, detail="Parent cannot itself be virtual")
                if body.parent_id == device_id:
                    raise HTTPException(status_code=422, detail="Device cannot be its own parent")
            d.parent_id = body.parent_id
        if "room_id" in body.model_fields_set:
            d.room_id = body.room_id
        db.flush()
        rooms = _rooms_dict(db)
        return _device_to_dict(d, _device_ports(db, device_id), rooms, _device_wlans(db, device_id), macs=_device_macs(db, device_id))


@app.post("/api/devices/{device_id}/vendor-lookup")
def api_vendor_lookup(device_id: int):
    with get_db() as db:
        d = db.get(Device, device_id)
        if not d:
            raise HTTPException(status_code=404, detail="Device not found")
        if not d.mac_address:
            raise HTTPException(status_code=422, detail="Device has no MAC address")
        vendor = _lookup_vendor(d.mac_address)
        if vendor:
            d.vendor = vendor
        d.vendor_looked_up = True
        db.flush()
        rooms = _rooms_dict(db)
        return _device_to_dict(d, _device_ports(db, device_id), rooms, _device_wlans(db, device_id), macs=_device_macs(db, device_id))


@app.post("/api/vendor-lookup-all", status_code=202)
def api_vendor_lookup_all():
    """Trigger a background vendor lookup for all devices not yet looked up."""
    threading.Thread(target=_fill_missing_vendors, daemon=True, name="vendor-lookup-all").start()
    return {"status": "started"}


# ── device MACs ───────────────────────────────────────────────────────────────

class DeviceMACCreate(BaseModel):
    mac_address: str
    type: str = "wired"  # 'wired' | 'wireless'


class DeviceMACUpdate(BaseModel):
    type: str


@app.get("/api/devices/{device_id}/macs")
def api_list_device_macs(device_id: int):
    with get_db() as db:
        if not db.get(Device, device_id):
            raise HTTPException(status_code=404, detail="Device not found")
        return [{"id": m.id, "mac_address": m.mac_address, "type": m.type}
                for m in _device_macs(db, device_id)]


@app.post("/api/devices/{device_id}/macs", status_code=201)
def api_add_device_mac(device_id: int, body: DeviceMACCreate):
    if body.type not in ("wired", "wireless"):
        raise HTTPException(status_code=422, detail="type must be 'wired' or 'wireless'")
    mac = _norm_mac(body.mac_address)
    if not mac:
        raise HTTPException(status_code=422, detail="Invalid MAC address")
    with get_db() as db:
        if not db.get(Device, device_id):
            raise HTTPException(status_code=404, detail="Device not found")
        conflict = db.execute(
            sa.select(DeviceMAC).where(DeviceMAC.mac_address == mac)
        ).scalar_one_or_none()
        if conflict:
            if conflict.device_id == device_id:
                raise HTTPException(status_code=409, detail="MAC already on this device")
            raise HTTPException(status_code=409, detail="MAC belongs to another device")
        dm = DeviceMAC(device_id=device_id, mac_address=mac, type=body.type)
        db.add(dm)
        db.flush()
        return {"id": dm.id, "mac_address": dm.mac_address, "type": dm.type}


@app.patch("/api/devices/{device_id}/macs/{mac_id}")
def api_update_device_mac(device_id: int, mac_id: int, body: DeviceMACUpdate):
    if body.type not in ("wired", "wireless"):
        raise HTTPException(status_code=422, detail="type must be 'wired' or 'wireless'")
    with get_db() as db:
        dm = db.get(DeviceMAC, mac_id)
        if not dm or dm.device_id != device_id:
            raise HTTPException(status_code=404, detail="MAC not found")
        dm.type = body.type
        return {"id": dm.id, "mac_address": dm.mac_address, "type": dm.type}


@app.delete("/api/devices/{device_id}/macs/{mac_id}", status_code=204)
def api_delete_device_mac(device_id: int, mac_id: int):
    with get_db() as db:
        dm = db.get(DeviceMAC, mac_id)
        if not dm or dm.device_id != device_id:
            raise HTTPException(status_code=404, detail="MAC not found")
        db.delete(dm)


# ── device ports (interfaces) ─────────────────────────────────────────────────

class DevicePortCreate(BaseModel):
    label: str


@app.get("/api/devices/{device_id}/device-ports")
def api_list_device_ports(device_id: int):
    with get_db() as db:
        if not db.get(Device, device_id):
            raise HTTPException(status_code=404, detail="Device not found")
        ports = db.execute(
            sa.select(DevicePort).where(DevicePort.device_id == device_id)
            .order_by(DevicePort.label)
        ).scalars().all()
        return [{"id": p.id, "label": p.label} for p in ports]


@app.post("/api/devices/{device_id}/device-ports", status_code=201)
def api_create_device_port(device_id: int, body: DevicePortCreate):
    with get_db() as db:
        if not db.get(Device, device_id):
            raise HTTPException(status_code=404, detail="Device not found")
        lbl = body.label.strip()
        if not lbl:
            raise HTTPException(status_code=422, detail="Label is required")
        dp = DevicePort(device_id=device_id, label=lbl)
        db.add(dp)
        db.flush()
        return {"id": dp.id, "label": dp.label}


@app.delete("/api/devices/{device_id}/device-ports/{dp_id}", status_code=204)
def api_delete_device_port(device_id: int, dp_id: int):
    with get_db() as db:
        dp = db.get(DevicePort, dp_id)
        if not dp or dp.device_id != device_id:
            raise HTTPException(status_code=404, detail="Device port not found")
        db.delete(dp)


class DeviceConnectionCreate(BaseModel):
    dev_port_id:   int
    switch_port_id: int


@app.put("/api/devices/{device_id}/port")
def api_connect_device_port(device_id: int, body: DeviceConnectionCreate):
    with get_db() as db:
        if not db.get(Device, device_id):
            raise HTTPException(status_code=404, detail="Device not found")
        dp = db.get(DevicePort, body.dev_port_id)
        if not dp or dp.device_id != device_id:
            raise HTTPException(status_code=404, detail="Device port not found")
        sp = db.get(SwitchPort, body.switch_port_id)
        if not sp:
            raise HTTPException(status_code=404, detail="Switch port not found")
        # each port appears in at most one link
        if db.execute(sa.select(PortLink).where(PortLink.port_a_id == body.switch_port_id)).scalar_one_or_none():
            raise HTTPException(status_code=409, detail="Switch port already in use")
        if db.execute(sa.select(PortLink).where(PortLink.dev_port_id == body.dev_port_id)).scalar_one_or_none():
            raise HTTPException(status_code=409, detail="Device interface already connected")
        db.add(PortLink(port_a_id=body.switch_port_id, dev_port_id=body.dev_port_id))
        db.flush()
        return _device_to_dict(db.get(Device, device_id), _device_ports(db, device_id), _rooms_dict(db), _device_wlans(db, device_id), macs=_device_macs(db, device_id))


@app.delete("/api/devices/{device_id}/ports/{port_id}", status_code=204)
def api_disconnect_device_port(device_id: int, port_id: int):
    """Disconnect a switch port from this device (port_id = switch_port_id)."""
    with get_db() as db:
        lnk = db.execute(
            sa.select(PortLink)
            .join(DevicePort, DevicePort.id == PortLink.dev_port_id)
            .where(
                PortLink.port_a_id == port_id,
                DevicePort.device_id == device_id,
            )
        ).scalar_one_or_none()
        if not lnk:
            raise HTTPException(status_code=404, detail="Connection not found")
        db.delete(lnk)


# ── wlans ─────────────────────────────────────────────────────────────────────

_VALID_BANDS = {"2.4", "5", "6"}


class WlanCreate(BaseModel):
    ssid: str
    band: str


class WlanUpdate(BaseModel):
    ssid: str | None = None
    band: str | None = None


@app.get("/api/devices/{device_id}/wlans")
def api_list_wlans(device_id: int):
    with get_db() as db:
        if not db.get(Device, device_id):
            raise HTTPException(status_code=404, detail="Device not found")
        return [{"id": w.id, "ssid": w.ssid, "band": w.band} for w in _device_wlans(db, device_id)]


@app.post("/api/devices/{device_id}/wlans", status_code=201)
def api_create_wlan(device_id: int, body: WlanCreate):
    ssid = body.ssid.strip()
    if not ssid:
        raise HTTPException(status_code=422, detail="ssid must not be empty")
    if body.band not in _VALID_BANDS:
        raise HTTPException(status_code=422, detail=f"band must be one of {sorted(_VALID_BANDS)}")
    with get_db() as db:
        dev = db.get(Device, device_id)
        if not dev:
            raise HTTPException(status_code=404, detail="Device not found")
        if not dev.is_access_point:
            raise HTTPException(status_code=422, detail="Device is not an access point")
        w = Wlan(device_id=device_id, ssid=ssid, band=body.band)
        db.add(w)
        db.flush()
        return {"id": w.id, "ssid": w.ssid, "band": w.band}


@app.patch("/api/devices/{device_id}/wlans/{wlan_id}")
def api_update_wlan(device_id: int, wlan_id: int, body: WlanUpdate):
    with get_db() as db:
        w = db.get(Wlan, wlan_id)
        if not w or w.device_id != device_id:
            raise HTTPException(status_code=404, detail="WLAN not found")
        if "ssid" in body.model_fields_set:
            ssid = (body.ssid or "").strip()
            if not ssid:
                raise HTTPException(status_code=422, detail="ssid must not be empty")
            w.ssid = ssid
        if "band" in body.model_fields_set:
            if body.band not in _VALID_BANDS:
                raise HTTPException(status_code=422, detail=f"band must be one of {sorted(_VALID_BANDS)}")
            w.band = body.band
        db.flush()
        return {"id": w.id, "ssid": w.ssid, "band": w.band}


@app.delete("/api/devices/{device_id}/wlans/{wlan_id}", status_code=204)
def api_delete_wlan(device_id: int, wlan_id: int):
    with get_db() as db:
        w = db.get(Wlan, wlan_id)
        if not w or w.device_id != device_id:
            raise HTTPException(status_code=404, detail="WLAN not found")
        db.delete(w)


# ── rooms ─────────────────────────────────────────────────────────────────────

@app.get("/api/rooms")
def api_get_rooms():
    with get_db() as db:
        rooms = db.execute(sa.select(Room).order_by(Room.name)).scalars().all()
        return [{"id": r.id, "name": r.name} for r in rooms]


class RoomCreate(BaseModel):
    name: str


@app.post("/api/rooms", status_code=201)
def api_create_room(body: RoomCreate):
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Name required")
    with get_db() as db:
        existing = db.execute(
            sa.select(Room).where(Room.name == name)
        ).scalar_one_or_none()
        if existing:
            return {"id": existing.id, "name": existing.name}
        r = Room(name=name)
        db.add(r)
        db.flush()
        return {"id": r.id, "name": r.name}


@app.delete("/api/rooms/{room_id}", status_code=204)
def api_delete_room(room_id: int):
    with get_db() as db:
        r = db.get(Room, room_id)
        if r:
            db.delete(r)


# ── unified port links ────────────────────────────────────────────────────────

class PortLinkCreate(BaseModel):
    device_a_id:     int
    switch_port_a_id: int | None = None
    device_b_id:     int
    switch_port_b_id: int | None = None


def _port_already_linked(db, sp_id: int) -> bool:
    return db.execute(
        sa.select(PortLink).where(
            sa.or_(PortLink.port_a_id == sp_id, PortLink.port_b_id == sp_id)
        )
    ).scalar_one_or_none() is not None


def _dev_port_already_linked(db, dp_id: int) -> bool:
    return db.execute(
        sa.select(PortLink).where(
            sa.or_(PortLink.dev_port_id == dp_id, PortLink.dev_port_id_b == dp_id)
        )
    ).scalar_one_or_none() is not None


@app.get("/api/devices/{device_id}/connections")
def api_device_connections(device_id: int):
    """All port connections for a device (all link types)."""
    with get_db() as db:
        if not db.get(Device, device_id):
            raise HTTPException(status_code=404, detail="Device not found")
        result = []

        # switch port → this device's DevicePort
        for lnk, sp, dp in db.execute(
            sa.select(PortLink, SwitchPort, DevicePort)
            .join(DevicePort, DevicePort.id == PortLink.dev_port_id)
            .join(SwitchPort, SwitchPort.id == PortLink.port_a_id)
            .where(DevicePort.device_id == device_id)
        ).all():
            other_sw = db.get(Device, sp.switch_id)
            result.append({
                "link_id": lnk.id,
                "other_device_id": sp.switch_id,
                "other_device_label": _sw_label(other_sw) if other_sw else "?",
                "other_device_is_switch": other_sw.is_switch if other_sw else False,
                "port_label": sp.label or f"Port {sp.port_number}",
                "port_type": sp.port_type,
                "speed": sp.speed,
            })

        # dev-dev links where this device is side A
        for lnk, dp_a in db.execute(
            sa.select(PortLink, DevicePort)
            .join(DevicePort, DevicePort.id == PortLink.dev_port_id)
            .where(
                DevicePort.device_id == device_id,
                PortLink.dev_port_id_b.isnot(None),
                PortLink.port_a_id.is_(None),
            )
        ).all():
            dp_b = db.get(DevicePort, lnk.dev_port_id_b)
            other = db.get(Device, dp_b.device_id) if dp_b else None
            result.append({
                "link_id": lnk.id,
                "other_device_id": other.id if other else None,
                "other_device_label": _dev_label(other) if other else "?",
                "other_device_is_switch": other.is_switch if other else False,
                "port_label": None, "port_type": None, "speed": None,
            })

        # dev-dev links where this device is side B
        for lnk, dp_b in db.execute(
            sa.select(PortLink, DevicePort)
            .join(DevicePort, DevicePort.id == PortLink.dev_port_id_b)
            .where(
                DevicePort.device_id == device_id,
                PortLink.port_a_id.is_(None),
            )
        ).all():
            dp_a = db.get(DevicePort, lnk.dev_port_id)
            other = db.get(Device, dp_a.device_id) if dp_a else None
            result.append({
                "link_id": lnk.id,
                "other_device_id": other.id if other else None,
                "other_device_label": _dev_label(other) if other else "?",
                "other_device_is_switch": other.is_switch if other else False,
                "port_label": None, "port_type": None, "speed": None,
            })

        return result


@app.post("/api/port-link", status_code=201)
def api_create_port_link(body: PortLinkCreate):
    with get_db() as db:
        dev_a = db.get(Device, body.device_a_id)
        dev_b = db.get(Device, body.device_b_id)
        if not dev_a: raise HTTPException(404, "Device A not found")
        if not dev_b: raise HTTPException(404, "Device B not found")
        if dev_a.id == dev_b.id: raise HTTPException(422, "Cannot link a device to itself")

        sp_a = sp_b = dp_a = dp_b = None

        if body.switch_port_a_id is not None:
            sp_a = db.get(SwitchPort, body.switch_port_a_id)
            if not sp_a or sp_a.switch_id != dev_a.id:
                raise HTTPException(404, "Port A not found on device A")
            if _port_already_linked(db, sp_a.id):
                raise HTTPException(409, "Port A is already connected")
        elif not dev_a.is_switch:
            dp_a = db.execute(
                sa.select(DevicePort).where(DevicePort.device_id == dev_a.id)
            ).scalars().first()
            if not dp_a:
                dp_a = DevicePort(device_id=dev_a.id, label="Port")
                db.add(dp_a)
                db.flush()
            if _dev_port_already_linked(db, dp_a.id):
                raise HTTPException(409, "Device A already has a connection")
        else:
            raise HTTPException(422, "switch_port_a_id required for switch device A")

        if body.switch_port_b_id is not None:
            sp_b = db.get(SwitchPort, body.switch_port_b_id)
            if not sp_b or sp_b.switch_id != dev_b.id:
                raise HTTPException(404, "Port B not found on device B")
            if _port_already_linked(db, sp_b.id):
                raise HTTPException(409, "Port B is already connected")
        elif not dev_b.is_switch:
            dp_b = db.execute(
                sa.select(DevicePort).where(DevicePort.device_id == dev_b.id)
            ).scalars().first()
            if not dp_b:
                dp_b = DevicePort(device_id=dev_b.id, label="Port")
                db.add(dp_b)
                db.flush()
            if _dev_port_already_linked(db, dp_b.id):
                raise HTTPException(409, "Device B already has a connection")
        else:
            raise HTTPException(422, "switch_port_b_id required for switch device B")

        if sp_a and sp_b:
            lnk = PortLink(port_a_id=sp_a.id, port_b_id=sp_b.id)
        elif sp_a and dp_b:
            lnk = PortLink(port_a_id=sp_a.id, dev_port_id=dp_b.id)
        elif dp_a and sp_b:
            lnk = PortLink(port_a_id=sp_b.id, dev_port_id=dp_a.id)
        elif dp_a and dp_b:
            lnk = PortLink(dev_port_id=dp_a.id, dev_port_id_b=dp_b.id)
        else:
            raise HTTPException(422, "Invalid port combination")

        db.add(lnk)
        db.flush()
        return {"id": lnk.id}


@app.delete("/api/port-link/{link_id}", status_code=204)
def api_delete_port_link(link_id: int):
    with get_db() as db:
        lnk = db.get(PortLink, link_id)
        if not lnk:
            raise HTTPException(status_code=404, detail="Link not found")
        db.delete(lnk)


# ── settings ──────────────────────────────────────────────────────────────────

class SettingsUpdate(BaseModel):
    scan_interval: int | None = None
    port_scan_enabled: bool | None = None
    network_range: str | None = None
    notify_new_device: bool | None = None
    notify_ip_change:  bool | None = None
    smtp_host: str | None = None
    smtp_port: int | None = None
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_from: str | None = None
    smtp_to: str | None = None
    smtp_tls: bool | None = None


@app.get("/api/settings")
def api_get_settings():
    with get_db() as db:
        rows = db.execute(sa.select(Setting)).scalars().all()
        return {r.key: r.value for r in rows}


@app.put("/api/settings")
def api_put_settings(body: SettingsUpdate):
    if body.scan_interval is not None:
        if body.scan_interval < 30:
            raise HTTPException(status_code=422, detail="scan_interval must be >= 30 seconds")
        set_setting("scan_interval", str(body.scan_interval))
        _scheduler.reschedule_job("network_scan", trigger="interval", seconds=body.scan_interval)

    if body.port_scan_enabled is not None:
        set_setting("port_scan_enabled", "true" if body.port_scan_enabled else "false")

    if body.network_range is not None:
        set_setting("network_range", body.network_range.strip())

    if body.notify_new_device is not None:
        set_setting("notify_new_device", "true" if body.notify_new_device else "false")

    if body.notify_ip_change is not None:
        set_setting("notify_ip_change", "true" if body.notify_ip_change else "false")

    str_fields = ("smtp_host", "smtp_user", "smtp_password", "smtp_from", "smtp_to")
    for field in str_fields:
        val = getattr(body, field)
        if val is not None:
            set_setting(field, val.strip())

    if body.smtp_port is not None:
        set_setting("smtp_port", str(body.smtp_port))

    if body.smtp_tls is not None:
        set_setting("smtp_tls", "true" if body.smtp_tls else "false")

    return {"status": "ok"}


@app.post("/api/settings/test-email")
def api_test_email():
    try:
        _send_new_device_email([{
            "ip_address": "192.168.1.1",
            "hostname": "test-device.local",
            "mac_address": "aa:bb:cc:dd:ee:ff",
            "vendor": "Test (NetViewMyHome configuration check)",
        }])
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return {"status": "ok"}


# ── log ───────────────────────────────────────────────────────────────────────

@app.get("/api/log")
def api_get_log(lines: int = 500):
    try:
        with open(LOG_FILE, encoding="utf-8", errors="replace") as f:
            content = f.readlines()
        return {"content": "".join(content[-lines:])}
    except FileNotFoundError:
        return {"content": ""}


@app.get("/api/log/download")
def api_download_log():
    if not os.path.exists(LOG_FILE):
        raise HTTPException(status_code=404, detail="Log file not found")
    return FileResponse(LOG_FILE, filename="netview.log", media_type="text/plain")


# ── notifications ─────────────────────────────────────────────────────────────

@app.get("/api/notifications")
def api_get_notifications():
    with get_db() as db:
        rows = db.execute(
            sa.select(Notification).order_by(Notification.created_at.desc()).limit(100)
        ).scalars().all()
        unread = sum(1 for r in rows if r.read_at is None)
        return {
            "unread": unread,
            "items": [
                {
                    "id": r.id,
                    "type": r.type,
                    "title": r.title,
                    "body": r.body,
                    "created_at": r.created_at.isoformat(),
                    "read": r.read_at is not None,
                }
                for r in rows
            ],
        }


@app.post("/api/notifications/read-all")
def api_notif_read_all():
    with get_db() as db:
        db.execute(
            sa.update(Notification)
            .where(Notification.read_at.is_(None))
            .values(read_at=datetime.utcnow())
        )
    return {"status": "ok"}


@app.delete("/api/notifications")
def api_notif_clear():
    with get_db() as db:
        db.execute(sa.delete(Notification))
    return {"status": "ok"}


# ── scan ──────────────────────────────────────────────────────────────────────

@app.post("/api/scan")
def api_scan(background_tasks: BackgroundTasks):
    if _scan_state["running"]:
        return {"status": "already_running", "started_at": _scan_state["started_at"]}
    background_tasks.add_task(_run_scan)
    return {"status": "started"}


@app.get("/api/scan/status")
def api_scan_status():
    return {
        "running": _scan_state["running"],
        "started_at": _scan_state["started_at"],
    }


@app.get("/api/scan/history")
def api_scan_history():
    with get_db() as db:
        rows = db.execute(
            sa.select(ScanRun).order_by(ScanRun.started_at.desc()).limit(50)
        ).scalars().all()
        return [_scan_to_dict(r) for r in rows]


# ── switches ──────────────────────────────────────────────────────────────────

class SwitchCreate(BaseModel):
    ip_address:  str | None = None
    mac_address: str | None = None
    name:        str | None = None


@app.get("/api/switches")
def api_list_switches():
    with get_db() as db:
        rows = db.execute(
            sa.select(Device).where(Device.is_switch == True)  # noqa: E712
            .order_by(Device.ip_address.nullslast(), Device.mac_address)
        ).scalars().all()
        dev_ids = [d.id for d in rows]
        counts: dict[int, int] = {}
        if dev_ids:
            for sw_id, cnt in db.execute(
                sa.select(SwitchPort.switch_id, sa.func.count(SwitchPort.id))
                .where(SwitchPort.switch_id.in_(dev_ids))
                .group_by(SwitchPort.switch_id)
            ).all():
                counts[sw_id] = cnt
        return [_switch_to_dict(d, counts.get(d.id, 0)) for d in rows]


@app.post("/api/switches", status_code=201)
def api_add_switch(body: SwitchCreate):
    ip   = body.ip_address.strip()  if body.ip_address  else None
    name = body.name.strip()        if body.name        else None
    try:
        mac = _norm_mac(body.mac_address) if body.mac_address else None
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if not ip and not mac and not name:
        raise HTTPException(status_code=422,
                            detail="At least one of ip_address, mac_address, or name is required")
    with get_db() as db:
        dev = None
        if ip:
            dev = db.execute(sa.select(Device).where(Device.ip_address == ip)).scalar_one_or_none()
        if not dev and mac:
            dev = db.execute(sa.select(Device).where(Device.mac_address == mac)).scalar_one_or_none()
        if dev:
            dev.is_switch = True
            if name and not dev.name:
                dev.name = name
        else:
            dev = Device(
                ip_address=ip, mac_address=mac, name=name,
                is_switch=True, is_online=False, open_ports=[],
                first_seen=datetime.utcnow(), last_seen=datetime.utcnow(), scan_count=0,
            )
            db.add(dev)
        db.flush()
        count = db.execute(
            sa.select(sa.func.count(SwitchPort.id)).where(SwitchPort.switch_id == dev.id)
        ).scalar_one()
        return _switch_to_dict(dev, count)


@app.delete("/api/switches/{switch_id}", status_code=204)
def api_delete_switch(switch_id: int):
    with get_db() as db:
        dev = db.get(Device, switch_id)
        if not dev or not dev.is_switch:
            raise HTTPException(status_code=404, detail="Switch not found")
        pos = db.get(TopologyPosition, f"sw_{switch_id}")
        if pos:
            db.delete(pos)
        if dev.ip_address is None and dev.scan_count == 0:
            db.delete(dev)  # purely manual entry — delete device too
        else:
            dev.is_switch = False
            db.execute(sa.delete(SwitchPort).where(SwitchPort.switch_id == switch_id))


@app.patch("/api/switches/{switch_id}")
def api_update_switch(switch_id: int, body: SwitchCreate):
    ip   = body.ip_address.strip()  if body.ip_address  else None
    name = body.name.strip()        if body.name        else None
    try:
        mac = _norm_mac(body.mac_address) if body.mac_address else None
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    with get_db() as db:
        dev = db.get(Device, switch_id)
        if not dev or not dev.is_switch:
            raise HTTPException(status_code=404, detail="Switch not found")
        if mac:
            conflict = db.execute(
                sa.select(Device).where(Device.mac_address == mac, Device.id != switch_id)
            ).scalar_one_or_none()
            if conflict:
                raise HTTPException(status_code=409, detail=f"MAC {mac} is already used by another device")
        dev.ip_address  = ip
        dev.mac_address = mac
        dev.name        = name
        db.flush()
        count = db.execute(
            sa.select(sa.func.count(SwitchPort.id)).where(SwitchPort.switch_id == switch_id)
        ).scalar_one()
        return _switch_to_dict(dev, count)


# ── switch ports ──────────────────────────────────────────────────────────────

class PortCreate(BaseModel):
    port_number: int
    port_type: str = "RJ45"
    speed: str = "1G"
    label: str | None = None


class PortUpdate(BaseModel):
    port_type: str | None = None
    speed: str | None = None
    label: str | None = None


@app.get("/api/switches/{switch_id}/ports")
def api_list_ports(switch_id: int):
    with get_db() as db:
        sw = db.get(Device, switch_id)
        if not sw or not sw.is_switch:
            raise HTTPException(status_code=404, detail="Switch not found")

        rows = db.execute(
            sa.select(SwitchPort, Device, PortLink)
            .outerjoin(PortLink, sa.and_(
                PortLink.port_a_id == SwitchPort.id, PortLink.dev_port_id.isnot(None)
            ))
            .outerjoin(DevicePort, DevicePort.id == PortLink.dev_port_id)
            .outerjoin(Device, Device.id == DevicePort.device_id)
            .where(SwitchPort.switch_id == switch_id)
            .order_by(SwitchPort.port_number)
        ).all()

        port_ids = [p.id for p, d, l in rows]

        # Bulk-fetch switch-to-switch links where any of these ports appear
        sw_links = db.execute(
            sa.select(PortLink).where(
                sa.and_(
                    sa.or_(PortLink.port_a_id.in_(port_ids), PortLink.port_b_id.in_(port_ids)),
                    PortLink.port_b_id.isnot(None),
                )
            )
        ).scalars().all()

        sw_link_by_port: dict[int, tuple] = {}
        other_port_ids: set[int] = set()
        for lnk in sw_links:
            if lnk.port_a_id in port_ids:
                sw_link_by_port[lnk.port_a_id] = (lnk, lnk.port_b_id)
                other_port_ids.add(lnk.port_b_id)
            if lnk.port_b_id in port_ids:
                sw_link_by_port[lnk.port_b_id] = (lnk, lnk.port_a_id)
                other_port_ids.add(lnk.port_a_id)

        other_ports: dict[int, SwitchPort] = {}
        if other_port_ids:
            for op in db.execute(
                sa.select(SwitchPort).where(SwitchPort.id.in_(other_port_ids))
            ).scalars().all():
                other_ports[op.id] = op

        other_switch_ids = {op.switch_id for op in other_ports.values()}
        other_switches: dict[int, Device] = {}
        if other_switch_ids:
            for osw in db.execute(
                sa.select(Device).where(Device.id.in_(other_switch_ids))
            ).scalars().all():
                other_switches[osw.id] = osw

        result = []
        for p, d, dev_lnk in rows:
            link_id = dev_lnk.id if dev_lnk else None
            conn_dev = d
            if not conn_dev and p.id in sw_link_by_port:
                lnk_sw, other_port_id = sw_link_by_port[p.id]
                link_id = lnk_sw.id
                op = other_ports.get(other_port_id)
                if op:
                    conn_dev = other_switches.get(op.switch_id)
            result.append(_port_to_dict(p, sw, conn_dev, link_id))
        return result


@app.post("/api/switches/{switch_id}/ports", status_code=201)
def api_add_port(switch_id: int, body: PortCreate):
    with get_db() as db:
        sw = db.get(Device, switch_id)
        if not sw or not sw.is_switch:
            raise HTTPException(status_code=404, detail="Switch not found")
        if body.port_type not in _VALID_PORT_TYPES:
            raise HTTPException(status_code=422, detail=f"port_type must be one of {sorted(_VALID_PORT_TYPES)}")
        if body.speed not in _VALID_SPEEDS:
            raise HTTPException(status_code=422, detail=f"speed must be one of {sorted(_VALID_SPEEDS)}")
        port = SwitchPort(
            switch_id=switch_id,
            port_number=body.port_number,
            port_type=body.port_type,
            speed=body.speed,
            label=body.label,
        )
        db.add(port)
        db.flush()
        return _port_to_dict(port, sw, None)


@app.patch("/api/switches/{switch_id}/ports/{port_id}")
def api_update_port(switch_id: int, port_id: int, body: PortUpdate):
    with get_db() as db:
        sw = db.get(Device, switch_id)
        if not sw or not sw.is_switch:
            raise HTTPException(status_code=404, detail="Switch not found")
        port = db.get(SwitchPort, port_id)
        if not port or port.switch_id != switch_id:
            raise HTTPException(status_code=404, detail="Port not found")

        fields = body.model_fields_set if hasattr(body, "model_fields_set") else body.__fields_set__

        if "port_type" in fields and body.port_type is not None:
            if body.port_type not in _VALID_PORT_TYPES:
                raise HTTPException(status_code=422, detail=f"port_type must be one of {sorted(_VALID_PORT_TYPES)}")
            port.port_type = body.port_type
        if "speed" in fields and body.speed is not None:
            if body.speed not in _VALID_SPEEDS:
                raise HTTPException(status_code=422, detail=f"speed must be one of {sorted(_VALID_SPEEDS)}")
            port.speed = body.speed
        if "label" in fields:
            port.label = body.label

        db.flush()
        lnk = db.execute(
            sa.select(PortLink).where(
                PortLink.port_a_id == port_id, PortLink.dev_port_id.isnot(None)
            )
        ).scalar_one_or_none()
        dev = None
        if lnk:
            dp = db.get(DevicePort, lnk.dev_port_id)
            dev = db.get(Device, dp.device_id) if dp else None
        return _port_to_dict(port, sw, dev)


@app.delete("/api/switches/{switch_id}/ports/{port_id}", status_code=204)
def api_delete_port(switch_id: int, port_id: int):
    with get_db() as db:
        port = db.get(SwitchPort, port_id)
        if not port or port.switch_id != switch_id:
            raise HTTPException(status_code=404, detail="Port not found")
        db.delete(port)


# ── all ports (for dropdowns) ─────────────────────────────────────────────────

@app.get("/api/ports")
def api_all_ports():
    with get_db() as db:
        SwDev = _aliased(Device)
        rows = db.execute(
            sa.select(SwitchPort, SwDev, Device)
            .join(SwDev, SwDev.id == SwitchPort.switch_id)
            .outerjoin(PortLink, sa.and_(
                PortLink.port_a_id == SwitchPort.id, PortLink.dev_port_id.isnot(None)
            ))
            .outerjoin(DevicePort, DevicePort.id == PortLink.dev_port_id)
            .outerjoin(Device, Device.id == DevicePort.device_id)
            .order_by(SwDev.ip_address, SwitchPort.port_number)
        ).all()
        return [_port_to_dict(p, s, d) for p, s, d in rows]


# ── topology (manual) ─────────────────────────────────────────────────────────

@app.get("/api/topology")
def api_topology():
    with get_db() as db:
        switch_devs = db.execute(
            sa.select(Device).where(Device.is_switch == True)  # noqa: E712
        ).scalars().all()

        ports_with_devices = db.execute(
            sa.select(SwitchPort, Device)
            .join(PortLink, sa.and_(
                PortLink.port_a_id == SwitchPort.id,
                PortLink.dev_port_id.isnot(None),
            ))
            .join(DevicePort, DevicePort.id == PortLink.dev_port_id)
            .join(Device, Device.id == DevicePort.device_id)
        ).all()

        sw_links = db.execute(
            sa.select(PortLink).where(PortLink.port_b_id.isnot(None))
        ).scalars().all()

        link_port_ids = {lnk.port_a_id for lnk in sw_links} | {lnk.port_b_id for lnk in sw_links}
        ports_by_id: dict[int, SwitchPort] = {}
        if link_port_ids:
            for p in db.execute(
                sa.select(SwitchPort).where(SwitchPort.id.in_(link_port_ids))
            ).scalars().all():
                ports_by_id[p.id] = p

        rooms = _rooms_dict(db)
        sw_device_ids = {sw.id for sw in switch_devs}
        nodes: list[dict] = []
        edges: list[dict] = []
        seen: set[str] = set()

        for sw in switch_devs:
            nid = f"sw_{sw.id}"
            nodes.append({
                "id": nid, "type": "switch",
                "label": _sw_label(sw),
                "ip": sw.ip_address, "mac": sw.mac_address,
                "hostname": sw.hostname, "vendor": sw.vendor,
                "name": sw.name, "room": rooms.get(sw.room_id),
                "is_online": True if not sw.ip_address else sw.is_online,
                "is_access_point": sw.is_access_point,
            })
            seen.add(nid)

        # Buffer switch→switch port edges so we can deduplicate them before
        # adding switch_link edges (which take precedence for the same pair).
        sw_port_edges: dict[frozenset, dict] = {}

        for port, dev in ports_with_devices:
            if dev.is_virtual:
                continue
            src = f"sw_{port.switch_id}"
            if src not in seen:
                continue

            if dev.id in sw_device_ids:
                tgt = f"sw_{dev.id}"
                if src == tgt:
                    continue
                key = frozenset([src, tgt])
                lbl = port.label or f"Port {port.port_number}"
                if key not in sw_port_edges:
                    sw_port_edges[key] = {
                        "source": src, "target": tgt,
                        "port_a": lbl, "port_a_type": port.port_type, "speed_a": port.speed,
                        "type": "switch_link",
                    }
                else:
                    e = sw_port_edges[key]
                    e["port_b"] = lbl
                    e["port_b_type"] = port.port_type
                    e["speed_b"] = port.speed
            else:
                tgt = f"dev_{dev.id}"
                if tgt not in seen:
                    nodes.append({
                        "id": tgt, "type": "device",
                        "label": _dev_label(dev),
                        "ip": dev.ip_address, "mac": dev.mac_address,
                        "hostname": dev.hostname, "vendor": dev.vendor,
                        "name": dev.name, "is_online": True if (dev.is_switch and not dev.ip_address) else dev.is_online,
                        "is_wireless": dev.is_wireless,
                        "is_access_point": dev.is_access_point,
                        "room": rooms.get(dev.room_id),
                    })
                    seen.add(tgt)
                edges.append({
                    "source": src, "target": tgt,
                    "port": port.label or f"Port {port.port_number}",
                    "port_type": port.port_type,
                    "speed": port.speed,
                    "type": "port",
                })

        sw_link_pairs: set[frozenset] = set()
        for lnk in sw_links:
            pa_l = ports_by_id.get(lnk.port_a_id)
            pb_l = ports_by_id.get(lnk.port_b_id)
            if not pa_l or not pb_l:
                continue
            src = f"sw_{pa_l.switch_id}"
            tgt = f"sw_{pb_l.switch_id}"
            if src not in seen or tgt not in seen:
                continue
            sw_link_pairs.add(frozenset([src, tgt]))
            pa = ports_by_id.get(lnk.port_a_id)
            pb = ports_by_id.get(lnk.port_b_id)
            edges.append({
                "source": src, "target": tgt,
                "port_a": pa.label or f"Port {pa.port_number}" if pa else "?",
                "port_b": pb.label or f"Port {pb.port_number}" if pb else "?",
                "port_a_type": pa.port_type if pa else "",
                "port_b_type": pb.port_type if pb else "",
                "speed_a": pa.speed if pa else "",
                "speed_b": pb.speed if pb else "",
                "type": "switch_link",
            })

        for key, edge in sw_port_edges.items():
            if key not in sw_link_pairs:
                edges.append(edge)

        # Device-to-device direct links
        dev_links = db.execute(
            sa.select(PortLink, DevicePort)
            .join(DevicePort, DevicePort.id == PortLink.dev_port_id)
            .where(PortLink.port_a_id.is_(None), PortLink.dev_port_id_b.isnot(None))
        ).all()
        for lnk, dp_a in dev_links:
            dp_b = db.get(DevicePort, lnk.dev_port_id_b)
            if not dp_b:
                continue
            dev_a = db.get(Device, dp_a.device_id)
            dev_b = db.get(Device, dp_b.device_id)
            if not dev_a or not dev_b or dev_a.is_virtual or dev_b.is_virtual:
                continue
            src = f"dev_{dev_a.id}"
            tgt = f"dev_{dev_b.id}"
            for _d, _nid in [(dev_a, src), (dev_b, tgt)]:
                if _nid not in seen:
                    nodes.append({
                        "id": _nid, "type": "device",
                        "label": _dev_label(_d),
                        "ip": _d.ip_address, "mac": _d.mac_address,
                        "hostname": _d.hostname, "vendor": _d.vendor,
                        "name": _d.name, "is_online": True if (_d.is_switch and not _d.ip_address) else _d.is_online,
                        "is_wireless": _d.is_wireless,
                        "is_access_point": _d.is_access_point,
                        "room": rooms.get(_d.room_id),
                    })
                    seen.add(_nid)
            edges.append({"source": src, "target": tgt, "type": "device_link"})

        # Always include wireless and AP devices even without a switch port connection
        wireless_devs = db.execute(
            sa.select(Device).where(
                sa.and_(
                    sa.or_(Device.is_wireless == True, Device.is_access_point == True),  # noqa: E712
                    Device.is_virtual == False,  # noqa: E712
                )
            )
        ).scalars().all()
        for dev in wireless_devs:
            nid = f"dev_{dev.id}"
            if nid not in seen and f"sw_{dev.id}" not in seen:
                nodes.append({
                    "id": nid, "type": "device",
                    "label": _dev_label(dev),
                    "ip": dev.ip_address, "mac": dev.mac_address,
                    "hostname": dev.hostname, "vendor": dev.vendor,
                    "name": dev.name, "is_online": True if (dev.is_switch and not dev.ip_address) else dev.is_online,
                    "is_wireless": dev.is_wireless,
                    "is_access_point": dev.is_access_point,
                    "room": rooms.get(dev.room_id),
                })
                seen.add(nid)

        # Attach virtual devices as children of their parent device node
        virtual_devs = db.execute(
            sa.select(Device).where(
                sa.and_(Device.is_virtual == True, Device.parent_id.isnot(None))  # noqa: E712
            )
        ).scalars().all()
        vchildren: dict[int, list] = {}
        for vd in virtual_devs:
            vchildren.setdefault(vd.parent_id, []).append({
                "id": vd.id,
                "label": _dev_label(vd),
                "ip": vd.ip_address,
                "is_online": vd.is_online,
            })
        for node in nodes:
            if node["type"] == "device":
                dev_id = int(node["id"][4:])  # strip "dev_"
                kids = vchildren.get(dev_id)
                if kids:
                    node["virtual_children"] = kids

        # Embed saved positions so the frontend can pin nodes immediately
        saved = {r.node_id: (r.x, r.y) for r in
                 db.execute(sa.select(TopologyPosition)).scalars().all()}
        for node in nodes:
            pos = saved.get(node["id"])
            if pos:
                node["x"], node["y"] = pos

    return {"nodes": nodes, "edges": edges}


# ── topology positions ────────────────────────────────────────────────────────

class TopoPositionUpdate(BaseModel):
    node_id: str
    x: float
    y: float


@app.post("/api/topology/positions", status_code=204)
def api_save_topo_position(body: TopoPositionUpdate):
    with get_db() as db:
        row = db.get(TopologyPosition, body.node_id)
        if row:
            row.x, row.y = body.x, body.y
        else:
            db.add(TopologyPosition(node_id=body.node_id, x=body.x, y=body.y))


@app.delete("/api/topology/positions/{node_id}", status_code=204)
def api_delete_topo_position(node_id: str):
    with get_db() as db:
        row = db.get(TopologyPosition, node_id)
        if row:
            db.delete(row)


@app.get("/api/version")
def api_version():
    return {"version": APP_VERSION}


# ── helpers ───────────────────────────────────────────────────────────────────

def _switch_to_dict(s: Device, port_count: int = 0) -> dict:
    return {
        "id": s.id,
        "ip_address": s.ip_address,
        "mac_address": s.mac_address,
        "name": s.name,
        "port_count": port_count,
    }


def _sw_label(sw: Device) -> str:
    return sw.name or sw.ip_address or sw.mac_address or f"Switch {sw.id}"


def _dev_label(d: Device) -> str:
    return d.name or d.hostname or d.ip_address or d.mac_address or f"Device {d.id}"


def _port_to_dict(p: SwitchPort, sw: Device, dev: Device | None, link_id: int | None = None) -> dict:
    return {
        "id": p.id,
        "switch_id": p.switch_id,
        "switch_name": _sw_label(sw),
        "switch_ip": sw.ip_address,
        "port_number": p.port_number,
        "label": p.label,
        "port_type": p.port_type,
        "speed": p.speed,
        "link_id": link_id,
        "device_id": dev.id if dev else None,
        "device_label": _dev_label(dev) if dev else None,
        "device_is_switch": dev.is_switch if dev else False,
    }


def _rooms_dict(db) -> dict[int, str]:
    return {r.id: r.name for r in db.execute(sa.select(Room)).scalars().all()}


def _device_to_dict(d: Device, ports: list | None = None, rooms: dict | None = None, wlans: list | None = None, ip_history: list | None = None, macs: list | None = None) -> dict:
    return {
        "id": d.id,
        "ip_address": d.ip_address,
        "name": d.name,
        "mac_address": d.mac_address,
        "hostname": d.hostname,
        "vendor": d.vendor,
        "os_info": d.os_info,
        "is_online": True if (d.is_switch and not d.ip_address) else d.is_online,
        "open_ports": d.open_ports or [],
        "response_time": d.response_time,
        "first_seen": d.first_seen.isoformat() if d.first_seen else None,
        "last_seen": d.last_seen.isoformat() if d.last_seen else None,
        "scan_count": d.scan_count,
        "is_switch": d.is_switch,
        "is_virtual": d.is_virtual,
        "parent_id": d.parent_id,
        "is_wireless": d.is_wireless,
        "is_access_point": d.is_access_point,
        "room_id": d.room_id,
        "room": rooms.get(d.room_id) if (rooms is not None and d.room_id) else None,
        "switch_ports": [
            {
                "id": p.id,
                "dev_port_id": dp.id,
                "dev_port_label": dp.label,
                "switch_id": sw.id,
                "switch_name": _sw_label(sw),
                "switch_ip": sw.ip_address,
                "port_number": p.port_number,
                "label": p.label,
                "port_type": p.port_type,
                "speed": p.speed,
            }
            for p, sw, dp in (ports or [])
        ],
        "wlans": [{"id": w.id, "ssid": w.ssid, "band": w.band} for w in (wlans or [])],
        "ip_history": [
            {"ip_address": h.ip_address, "changed_at": h.changed_at.isoformat()}
            for h in (ip_history or [])
        ],
        "macs": [
            {"id": m.id, "mac_address": m.mac_address, "type": m.type}
            for m in (macs or [])
        ],
    }



def _scan_to_dict(s: ScanRun | None) -> dict | None:
    if s is None:
        return None
    return {
        "id": s.id,
        "started_at": s.started_at.isoformat() if s.started_at else None,
        "finished_at": s.finished_at.isoformat() if s.finished_at else None,
        "status": s.status,
        "network_range": s.network_range,
        "devices_found": s.devices_found,
        "devices_online": s.devices_online,
        "duration_seconds": s.duration_seconds,
        "error_message": s.error_message,
    }

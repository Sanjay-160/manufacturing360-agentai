"""AG-06 machine reports built from stored records only: machine view, health report, daily health summary and
utilisation report. Used by the API (routes/hub.py) and by the Maintenance Agent's daily summary job."""
from datetime import datetime, timedelta

from sqlalchemy import func, inspect as sa_inspect, select

from agents.maintenance_agent import availability, config, cycle_stats, open_tickets, source_label
from services.dashboard import latest_risks
from services.db import iso, utcnow
from services.models import (
    DowntimeRecord, Machine, MachineEvent, MachineReading, MachineStatus, SensorReading,
)

ALL_SENSORS = {"temperature", "vibration", "current", "pressure"}


def to_dict(obj, exclude=()):
    data = {}
    for column in sa_inspect(obj).mapper.column_attrs:
        if column.key in exclude:
            continue
        value = getattr(obj, column.key)
        data[column.key] = iso(value) if isinstance(value, datetime) else value
    return data


def machine_view(session, machine, risks):
    status = session.get(MachineStatus, machine.id)
    sensors = {}
    for tag in machine.sensors:
        reading = session.scalars(select(SensorReading).where(SensorReading.machine_id == machine.id, SensorReading.tag == tag)
                                  .order_by(SensorReading.observed_at.desc()).limit(1)).first()
        limit = machine.thresholds.get(tag, {})
        sensors[tag] = None if reading is None else {
            "value": reading.value, "unit": reading.unit, "at": iso(reading.observed_at), "limits": limit,
            "source": source_label(reading.source, reading.is_simulated),
            "out_of_limit": bool(("max" in limit and reading.value > limit["max"]) or ("min" in limit and reading.value < limit["min"])),
            "stale": status is not None and status.state == "UNKNOWN"}
    downtime_today = session.scalars(select(DowntimeRecord).where(
        DowntimeRecord.machine_id == machine.id, DowntimeRecord.started_at >= utcnow().replace(hour=0, minute=0, second=0))).all()
    risk = risks.get(machine.id)
    return {**to_dict(machine), "state": status.state if status else "UNKNOWN",
            "reported_state": status.reported_state if status else None,
            "state_since": iso(status.state_since) if status else None,
            "last_heartbeat": iso(status.last_heartbeat) if status else None,
            "cycle_time_s": status.cycle_time_s if status and status.state != "UNKNOWN" else None,
            "utilization_pct": status.utilization_pct if status and status.state != "UNKNOWN" else None,
            "operating_hours": status.operating_hours if status else None,
            "current_batch_id": status.current_batch_id if status else None,
            "sensor_values": sensors,
            "sensors_not_installed": sorted(ALL_SENSORS - set(machine.sensors)),
            "downtime_today_min": round(sum(((d.ended_at or utcnow()) - d.started_at).total_seconds() for d in downtime_today) / 60, 1),
            "risk_level": risk.level if risk else None, "risk_score": risk.score if risk else None,
            "state_source": source_label(status.source, status.is_simulated) if status else None,
            "last_updated": iso(max((t for t in (status.updated_at, status.last_heartbeat) if t), default=None)) if status else None,
            "availability": availability(session, machine.id)}


def health_report(session):
    """OUT-MN-07 machine health summary. Gaps are listed, never filled with invented values (UAT-MN-02)."""
    now = utcnow()
    risks = latest_risks(session)
    out = []
    for m in session.scalars(select(Machine).order_by(Machine.id)).all():
        view = machine_view(session, m, risks)
        r = risks.get(m.id)
        week = session.scalars(select(DowntimeRecord).where(DowntimeRecord.machine_id == m.id, DowntimeRecord.planned.is_(False),
                                                            DowntimeRecord.started_at >= now - timedelta(days=7))).all()
        gaps = []
        if view["sensors_not_installed"]:
            gaps.append(f"Not installed: {', '.join(view['sensors_not_installed'])}")
        if view["state"] == "UNKNOWN":
            gaps.append("No current heartbeat - live values withheld")
        if r and r.missing_data:
            gaps.extend(r.missing_data)
        out.append({"machine_id": m.id, "name": m.name, "state": view["state"], "availability": view["availability"],
                    "risk_level": view["risk_level"], "risk_score": view["risk_score"],
                    "risk_explanation": r.explanation if r else None, "factors": r.factors if r else [],
                    "data_completeness_pct": r.completeness_pct if r else None,
                    "open_tickets": [t.ticket_no for t in open_tickets(session, m.id)],
                    "unplanned_downtime_7d_h": round(sum(((d.ended_at or now) - d.started_at).total_seconds() for d in week) / 3600, 2),
                    "cycle": cycle_stats(session, m, now - timedelta(hours=1), now),
                    "sensor_values": view["sensor_values"], "data_gaps": list(dict.fromkeys(gaps)),
                    "is_simulated": m.is_simulated})
    return {"generated_at": iso(now), "machines": out}


def health_summary(report, day):
    """Daily health summary (trigger: daily health summary) - counts and the machines that need attention."""
    machines = report["machines"]
    states = {s: sum(1 for m in machines if m["state"] == s) for s in ("RUN", "IDLE", "DOWN", "UNKNOWN")}
    risk = {lvl: sum(1 for m in machines if m["risk_level"] == lvl) for lvl in ("Critical", "High", "Medium", "Low")}
    attention = []
    for m in machines:
        reasons = []
        if m["state"] == "DOWN":
            reasons.append("Machine down")
        if m["state"] == "UNKNOWN":
            reasons.append("State unknown - no current heartbeat")
        if m["risk_level"] in {"High", "Critical"}:
            reasons.append(f"Predictive risk {m['risk_level']} ({m['risk_score']:.0f})")
        if m["open_tickets"]:
            reasons.append(f"Open ticket(s): {', '.join(m['open_tickets'])}")
        if reasons:
            attention.append({"machine_id": m["machine_id"], "name": m["name"], "reasons": reasons})
    downtime = round(sum(m["unplanned_downtime_7d_h"] for m in machines), 1)
    with_gaps = sum(1 for m in machines if m["data_gaps"])
    headline = (f"{day}: {states['RUN']} of {len(machines)} machines running, {states['DOWN']} down, {states['UNKNOWN']} unknown; "
                f"{risk['High'] + risk['Critical']} at high/critical risk; {len(attention)} need attention")
    return {"day": day, "generated_at": report["generated_at"], "headline": headline, "states": states, "risk_levels": risk,
            "unplanned_downtime_7d_h": downtime, "machines_with_data_gaps": with_gaps, "attention": attention,
            "machines": machines, "is_simulated": any(m.get("is_simulated") for m in machines)}


def _overlap_seconds(start, end, w_start, w_end):
    return max(0.0, (min(end, w_end) - max(start, w_start)).total_seconds())


def utilisation_report(session, days=7):
    """OUT-MN-02 utilisation report. Availability = window time minus recorded downtime; utilisation comes from the
    live MES / IoT value or the average of manual / imported readings. A machine with no data in the window is
    reported as 'no data', never as 100 %."""
    now = utcnow()
    start = now - timedelta(days=days)
    window_s = days * 86400
    floor = float(config(session, "utilisation_floor_pct", 60))
    rows = []
    for m in session.scalars(select(Machine).where(Machine.active.is_(True)).order_by(Machine.id)).all():
        status = session.get(MachineStatus, m.id)
        downtime = session.scalars(select(DowntimeRecord).where(
            DowntimeRecord.machine_id == m.id, DowntimeRecord.started_at < now,
            (DowntimeRecord.ended_at.is_(None)) | (DowntimeRecord.ended_at > start))).all()
        planned_s = sum(_overlap_seconds(d.started_at, d.ended_at or now, start, now) for d in downtime if d.planned)
        unplanned_s = sum(_overlap_seconds(d.started_at, d.ended_at or now, start, now) for d in downtime if not d.planned)
        stops = session.scalar(select(func.count()).select_from(MachineEvent).where(
            MachineEvent.machine_id == m.id, MachineEvent.event_type == "STOP", MachineEvent.occurred_at >= start)) or 0
        readings = session.execute(select(func.count(), func.avg(MachineReading.utilisation_pct)).where(
            MachineReading.machine_id == m.id, MachineReading.observed_at >= start)).one()
        reading_count, reading_avg = readings[0] or 0, readings[1]
        live = status is not None and status.state != "UNKNOWN" and status.utilization_pct is not None
        heartbeat_in_window = bool(status and status.last_heartbeat and status.last_heartbeat >= start)
        has_data = heartbeat_in_window or reading_count > 0 or stops > 0 or bool(downtime)
        if live:
            utilisation, basis = round(status.utilization_pct, 1), source_label(status.source, status.is_simulated)
        elif reading_avg is not None:
            utilisation, basis = round(float(reading_avg), 1), f"Average of {reading_count} manual / imported reading(s)"
        else:
            utilisation, basis = None, None
        scheduled_s = window_s - planned_s
        gaps = []
        if not has_data:
            gaps.append("No machine data in this period")
        if utilisation is None:
            gaps.append("Utilisation not reported (state unknown or no reading)")
        rows.append({
            "machine_id": m.id, "name": m.name, "line": m.line, "state": status.state if status else "UNKNOWN",
            "utilisation_pct": utilisation, "utilisation_basis": basis,
            "availability_pct": round(100 * (scheduled_s - unplanned_s) / scheduled_s, 1) if has_data and scheduled_s > 0 else None,
            "planned_downtime_h": round(planned_s / 3600, 2), "unplanned_downtime_h": round(unplanned_s / 3600, 2),
            "stop_events": stops, "readings": reading_count,
            "below_floor": utilisation is not None and utilisation < floor,
            "data_gaps": gaps, "is_simulated": m.is_simulated})
    measured = [r["utilisation_pct"] for r in rows if r["utilisation_pct"] is not None]
    available = [r["availability_pct"] for r in rows if r["availability_pct"] is not None]
    return {"generated_at": iso(now), "days": days, "from": iso(start), "to": iso(now), "floor_pct": floor,
            "summary": {"machines": len(rows), "measured": len(measured),
                        "avg_utilisation_pct": round(sum(measured) / len(measured), 1) if measured else None,
                        "avg_availability_pct": round(sum(available) / len(available), 1) if available else None,
                        "below_floor": sum(1 for r in rows if r["below_floor"]),
                        "unplanned_downtime_h": round(sum(r["unplanned_downtime_h"] for r in rows), 1),
                        "no_data": sum(1 for r in rows if "No machine data in this period" in r["data_gaps"])},
            "machines": rows}

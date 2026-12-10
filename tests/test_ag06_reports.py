"""AG-06 report gaps closed: breakdown anniversary / pattern trigger, automatic daily health summary and the
utilisation report (OUT-MN-02)."""
from datetime import timedelta
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select

from routes.hub import install
from routes.quality import create_app
from services.db import utcnow
from services.models import AgentConfiguration, BreakdownHistory, Machine, Notification, PreventiveMaintenance
from test_hub import API, HubCase


class BreakdownPatternTests(HubCase):
    def add_history(self, machine, code, days_ago):
        now = utcnow()
        with self.hub.db.session() as session:
            for n, days in enumerate(days_ago):
                session.add(BreakdownHistory(record_key=f"T-{machine}-{code}-{n}", machine_id=machine, failure_code=code,
                                             description="test", started_at=now - timedelta(days=days),
                                             ended_at=now - timedelta(days=days) + timedelta(hours=2)))

    def pm(self, machine):
        with self.hub.db.session() as session:
            return [(p.dedupe_key, p.basis, p.status) for p in session.scalars(select(PreventiveMaintenance).where(
                PreventiveMaintenance.machine_id == machine, PreventiveMaintenance.source == "AG-06 breakdown pattern")).all()]

    def run_check(self):
        with self.hub.db.session() as session:
            return self.hub.maintenance.breakdown_patterns(session, "test")

    def test_anniversary_of_last_years_breakdown_recommends_check(self):
        self.add_history("VMC-01", "SPINDLE-BEARING", [362])
        self.run_check()
        rows = self.pm("VMC-01")
        self.assertEqual(len(rows), 1)
        self.assertIn("Anniversary", rows[0][1][0])
        self.assertEqual(rows[0][2], "Pending Approval")          # recommendation only - supervisor decides
        with self.hub.db.session() as session:
            self.assertTrue(session.scalar(select(Notification.id).where(
                Notification.recipient == "Maintenance", Notification.title.like("Breakdown pattern on VMC-01%"))))

    def test_steady_repeat_interval_is_flagged_once(self):
        self.add_history("VMC-02", "COOLANT", [31, 21, 11])     # every 10 days -> next one about a day from now
        self.run_check()
        self.run_check()                                           # second run must not duplicate
        rows = self.pm("VMC-02")
        self.assertEqual(len(rows), 1)
        self.assertIn("about every 10 days", rows[0][1][0])
        self.assertIn("could be", rows[0][1][0])                   # stated as a possibility, not a fact

    def test_irregular_or_old_history_is_not_a_pattern(self):
        self.add_history("VMC-02", "TOOLING", [60, 55, 5])         # gaps 5 and 50 days: not steady
        self.add_history("VMC-01", "HYD", [200])                   # single breakdown, not an anniversary
        self.run_check()
        self.assertEqual(self.pm("VMC-02"), [])
        self.assertEqual(self.pm("VMC-01"), [])


class DailyHealthSummaryTests(HubCase):
    def setUp(self):
        super().setUp()
        self.client = self.enterContext(TestClient(install(
            create_app(self.quality_service, tokens={}), settings=self.settings, start_workers=False,
            hub_factory=lambda s, q: self.hub)))

    def summary(self, now):
        with self.hub.db.session() as session:
            return self.hub.maintenance.daily_health_summary(session, "test", now=now)

    def test_summary_is_generated_once_a_day_and_sent(self):
        self.cycles(1)
        now = utcnow().replace(hour=8)
        with self.hub.db.session() as session:                    # the cycle may already have made today's summary
            session.query(AgentConfiguration).filter(AgentConfiguration.key.like("health_summary:%")).delete(synchronize_session=False)
        self.assertIsNone(self.summary(now.replace(hour=0)))       # before the configured hour: nothing yet
        first = self.summary(now)
        self.assertIsNotNone(first)
        self.assertIsNone(self.summary(now))                       # once per day
        with self.hub.db.session() as session:
            machines = session.query(Machine).count()
        self.assertEqual(sum(first["states"].values()), machines)
        listed = self.client.get(f"{API}/maintenance/reports/health/daily").json()
        self.assertEqual(listed[0]["day"], now.date().isoformat())
        self.assertNotIn("machines", listed[0])
        full = self.client.get(f"{API}/maintenance/reports/health/daily", params={"day": now.date().isoformat()}).json()
        self.assertEqual(len(full["machines"]), machines)
        self.assertEqual(self.client.get(f"{API}/maintenance/reports/health/daily", params={"day": "2000-01-01"}).status_code, 404)
        with self.hub.db.session() as session:
            sent = {n.recipient for n in session.scalars(select(Notification).where(
                Notification.ref_type == "health_summary")).all()}
        self.assertEqual(sent, {"Maintenance", "Production", "Management"})


    def test_no_summary_right_after_a_restart(self):
        self.cycles(1)                                             # agent just started: data may not be fresh yet
        with self.hub.db.session() as session:
            self.assertFalse(session.query(AgentConfiguration).filter(AgentConfiguration.key.like("health_summary:%")).count())


class UtilisationReportTests(HubCase):
    def setUp(self):
        super().setUp()
        self.client = self.enterContext(TestClient(install(
            create_app(self.quality_service, tokens={}), settings=self.settings, start_workers=False,
            hub_factory=lambda s, q: self.hub)))

    def test_report_covers_active_machines_without_inventing_values(self):
        self.cycles(1)
        response = self.client.get(f"{API}/maintenance/reports/utilisation", params={"days": 7})
        self.assertEqual(response.status_code, 200)
        report = response.json()
        with self.hub.db.session() as session:
            active = session.query(Machine).filter(Machine.active.is_(True)).count()
        self.assertEqual(len(report["machines"]), active)
        for row in report["machines"]:
            for key in ("utilisation_pct", "availability_pct"):
                if row[key] is not None:
                    self.assertTrue(0 <= row[key] <= 100, (row["machine_id"], key, row[key]))
            if row["utilisation_pct"] is None:
                self.assertTrue(row["data_gaps"])                 # missing value is explained, not filled in
            self.assertEqual(row["below_floor"], row["utilisation_pct"] is not None and row["utilisation_pct"] < report["floor_pct"])
        self.assertEqual(self.client.get(f"{API}/maintenance/reports/utilisation", params={"days": 0}).status_code, 422)


if __name__ == "__main__":
    unittest.main()

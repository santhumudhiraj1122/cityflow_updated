import json
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from cityflow_api.app import create_app


class CityFlowApiTests(unittest.TestCase):
    def setUp(self):
        with patch.dict(os.environ, {"CITYFLOW_RESPONDER_USERS": ""}):
            self.client = TestClient(create_app("sqlite+pysqlite:///:memory:"))

    def test_create_and_list_incident(self):
        response = self.client.post(
            "/api/incidents",
            json={
                "title": "Road obstruction",
                "location": "Test junction",
                "severity": "medium",
                "details": "Blocked lane",
                "lat": 17.4,
                "lng": 78.4,
            },
        )

        self.assertEqual(response.status_code, 201)
        created = response.json()
        self.assertEqual(created["reportCount"], 1)
        self.assertEqual(created["lat"], 17.4)
        self.assertEqual(self.client.get("/api/incidents").json()[0]["id"], created["id"])

    def test_coordinates_must_be_provided_together(self):
        response = self.client.post(
            "/api/incidents",
            json={
                "title": "Road obstruction",
                "location": "Test junction",
                "severity": "medium",
                "lat": 17.4,
            },
        )

        self.assertEqual(response.status_code, 422)

    def test_confirmation_is_idempotent_per_browser(self):
        created = self.client.post(
            "/api/incidents",
            json={
                "title": "Pothole",
                "location": "Test street",
                "severity": "low",
            },
        ).json()
        url = f"/api/incidents/{created['id']}/confirm"

        first = self.client.post(url, json={"voter_id": "test-browser-id-0001"})
        duplicate = self.client.post(url, json={"voter_id": "test-browser-id-0001"})

        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["reportCount"], 2)
        self.assertEqual(duplicate.status_code, 409)

    def test_config_reports_sqlite_mode(self):
        response = self.client.get("/api/config")

        self.assertEqual(
            response.json(),
            {"storage_mode": "sqlite", "responder_portal_enabled": False},
        )

    def test_incident_routing_assigns_roles_by_report_type(self):
        examples = (
            ("Traffic jam", ["police"]),
            ("Vehicle collision", ["police", "ambulance", "hospital"]),
            ("Fire", ["fire", "ambulance", "hospital"]),
            ("Medical emergency", ["ambulance", "hospital"]),
        )
        for title, expected_roles in examples:
            with self.subTest(title=title):
                response = self.client.post(
                    "/api/incidents",
                    json={"title": title, "location": "Test junction", "severity": "critical"},
                )
                self.assertEqual(response.status_code, 201)
                self.assertEqual(
                    [assignment["role"] for assignment in response.json()["responseAssignments"]],
                    expected_roles,
                )

    def test_responder_auth_visibility_and_assigned_role_status_updates(self):
        police_token = "police-demo-token-" + ("p" * 40)
        fire_token = "fire-demo-token-" + ("f" * 40)
        accounts = json.dumps({
            "police-demo": {"role": "police", "token": police_token},
            "fire-demo": {"role": "fire", "token": fire_token},
        })
        with patch.dict(os.environ, {"CITYFLOW_RESPONDER_USERS": accounts}):
            client = TestClient(create_app("sqlite+pysqlite:///:memory:"))
            collision = client.post(
                "/api/incidents",
                json={"title": "Vehicle collision", "location": "Main road", "severity": "critical"},
            ).json()
            fire = client.post(
                "/api/incidents",
                json={"title": "Fire", "location": "Market street", "severity": "critical"},
            ).json()

            self.assertEqual(client.get("/api/responder/incidents").status_code, 401)
            login = client.post(
                "/api/responder/auth",
                json={"username": "police-demo", "token": police_token},
            )
            self.assertEqual(login.status_code, 200)
            headers = {"Authorization": f"Bearer {police_token}"}

            visible_reports = client.get("/api/responder/incidents", headers=headers)
            self.assertEqual(visible_reports.status_code, 200)
            self.assertEqual(len(visible_reports.json()), 2)

            wrong_role = client.patch(
                f"/api/responder/incidents/{fire['id']}/status",
                headers=headers,
                json={"status": "acknowledged"},
            )
            self.assertEqual(wrong_role.status_code, 403)

            updated = client.patch(
                f"/api/responder/incidents/{collision['id']}/status",
                headers=headers,
                json={"status": "en_route", "note": "Unit responding"},
            )
            self.assertEqual(updated.status_code, 200)
            public_incident = client.get("/api/incidents").json()
            public_collision = next(item for item in public_incident if item["id"] == collision["id"])
            police_assignment = next(
                item for item in public_collision["responseAssignments"] if item["role"] == "police"
            )
            self.assertEqual(police_assignment["status"], "en_route")
            self.assertNotIn("note", police_assignment)

    def test_responder_endpoints_fail_closed_without_accounts(self):
        self.assertEqual(self.client.get("/api/responder/incidents").status_code, 503)


if __name__ == "__main__":
    unittest.main()

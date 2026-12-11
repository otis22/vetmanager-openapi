import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import sync_openapi_routes as job


class SyncRouteFieldsTest(unittest.TestCase):
    path = "/rest/api/example/{ID}"
    route = {"method": "GET", "path": "/rest/api/example/{id}"}

    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.artifact = directory / "routes.json"
        self.summary = directory / "summary.md"
        self.spec_json = directory / "openapi.json"
        self.spec_yaml = directory / "openapi.yaml"
        exclusions = directory / "excluded_routes.md"
        exclusions.touch()
        self.enterContext(patch.multiple(
            job.reconcile, OPENAPI_JSON=self.spec_json, OPENAPI_YAML=self.spec_yaml,
            EXCLUDED_ROUTES_FILE=exclusions,
        ))
        self.enterContext(patch.dict(os.environ, {
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "VETMANAGER_DEVTR6_BASE_URL": "https://demo.example.test",
            "VETMANAGER_REST_API_KEY": "test-key",
        }))
        self.enterContext(patch.object(job, "check_demo", return_value=True))
        spec = {
            "openapi": "3.0.0",
            "info": {"title": "OpenAPI sync test"},
            "paths": {
                "/rest/api/example": {"get": job.new_operation("GET", "/rest/api/example", [])},
                self.path: {"get": job.new_operation("GET", self.path, ["publishedField"])},
            },
        }
        job.reconcile.write_json(self.spec_json, spec)
        job.reconcile.write_yaml(self.spec_yaml, spec)

    def sync_route(self, route):
        self.artifact.write_text(json.dumps({"routes": [route]}), encoding="utf-8")
        job.sync(self.artifact)
        spec = job.reconcile.read_json(self.spec_json)
        self.assertEqual(spec, job.reconcile.yaml.safe_load(self.spec_yaml.read_text(encoding="utf-8")))
        return spec["paths"][self.path]["get"]

    def test_omitted_fields_preserve_published_metadata(self):
        before = (self.spec_json.read_bytes(), self.spec_yaml.read_bytes())
        operation = self.sync_route(self.route)
        self.assertEqual(operation["x-vetmanager-route-fields"], ["publishedField"])
        self.assertEqual(before, (self.spec_json.read_bytes(), self.spec_yaml.read_bytes()))

    def test_missing_operation_is_reported_without_rewriting_spec(self):
        before = (self.spec_json.read_bytes(), self.spec_yaml.read_bytes())

        self.sync_route(dict(self.route, path="/rest/api/Example/{id}"))

        summary = self.summary.read_text(encoding="utf-8")
        self.assertIn("- <code>GET /rest/api/example</code>", summary)
        self.assertNotIn("GET /rest/api/example/{id}", summary)
        self.assertEqual(before, (self.spec_json.read_bytes(), self.spec_yaml.read_bytes()))

    def test_explicit_fields_update_the_published_path(self):
        operation = self.sync_route(dict(self.route, fields=["approvedField"]))
        self.assertEqual(operation["x-vetmanager-route-fields"], ["approvedField"])
        self.assertEqual(operation["parameters"][0]["name"], "ID")

    def test_pr_body_and_run_summary_list_added_updated_and_missing_operations(self):
        body = self.artifact.with_name("pr.md")
        self.artifact.write_text(json.dumps({"routes": [
            dict(self.route, path="/rest/api/Example/{id}", fields=["approvedField"]),
            {"method": "GET", "path": "/rest/api/newExample"},
        ]}), encoding="utf-8")

        job.sync(self.artifact, body)

        report = body.read_text(encoding="utf-8")
        self.assertEqual(report, self.summary.read_text(encoding="utf-8"))
        self.assertIn("Добавленные операции (1)\n\n- <code>GET /rest/api/newExample</code>", report)
        self.assertIn("Операции с изменёнными полями (1)\n\n- <code>GET /rest/api/example/{id}</code>", report)
        self.assertIn("отсутствующие в routes.json (1)\n\n- <code>GET /rest/api/example</code>", report)
        self.assertIn("/rest/api/example", job.reconcile.read_json(self.spec_json)["paths"])

    def test_explicit_empty_fields_clear_published_metadata(self):
        operation = self.sync_route(dict(self.route, fields=[]))
        self.assertNotIn("x-vetmanager-route-fields", operation)

    def test_null_fields_are_invalid(self):
        with self.assertRaisesRegex(ValueError, "недопустимый маршрут или поле"):
            self.sync_route(dict(self.route, fields=None))

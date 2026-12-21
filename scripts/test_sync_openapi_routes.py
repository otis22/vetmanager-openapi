import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import sync_openapi_routes as sync


class SyncRoutesTest(unittest.TestCase):
    def test_explicit_and_custom_routes_follow_export_match_types(self):
        explicit = "/rest/api/report-ai-job/{id}/data"
        upper = "/rest/api/report-ai-job/{id}/DATA"
        phone = "/rest/api/VmLink/personalAccountLinkByPhone/{phone}"
        spec = {
            "openapi": "3.0.3", "info": {"title": "Test"},
            "paths": {
                "/rest/api/pet": {"get": sync.new_operation("GET", "/rest/api/pet", [])},
                explicit: {"get": sync.new_operation("GET", explicit, [])},
                phone: {"get": sync.new_operation("GET", phone, [])},
            },
        }
        routes = {"routes": [
            {"method": "GET", "path": upper, "match": "explicit", "fields": ["upper"]},
            {"method": "GET", "path": explicit, "match": "explicit", "fields": ["lower"]},
            {"method": "GET", "path": phone, "match": "custom"},
            {"method": "GET", "path": "/rest/api/vmLink/PERSONALACCOUNTLINKBYPHONE/{phone}",
             "match": "custom", "fields": ["result"]},
        ]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            spec_path, yaml_path, routes_path = root / "spec.json", root / "spec.yaml", root / "routes.json"
            spec_path.write_text(json.dumps(spec), encoding="utf-8")
            yaml_path.write_text(json.dumps(spec), encoding="utf-8")
            routes_path.write_text(json.dumps(routes), encoding="utf-8")
            with (
                mock.patch.dict(os.environ, VETMANAGER_DEVTR6_BASE_URL="https://example.test",
                                VETMANAGER_REST_API_KEY="test"),
                mock.patch.multiple(sync.reconcile, OPENAPI_JSON=spec_path, OPENAPI_YAML=yaml_path),
                mock.patch.object(sync.reconcile, "load_excluded_routes", return_value={}),
                mock.patch.object(sync, "check_demo", return_value=True),
                mock.patch.object(sync, "write_summary"),
            ):
                sync.sync(routes_path)
                routes_path.write_text(json.dumps({"routes": [{"method": "GET", "path": explicit}]}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "не содержит match"):
                    sync.sync(routes_path)
            result = json.loads(spec_path.read_text(encoding="utf-8"))["paths"]
            self.assertEqual(set(result), {"/rest/api/pet", explicit, upper, phone})
            self.assertEqual(result[explicit]["get"]["x-vetmanager-route-fields"], ["lower"])
            self.assertEqual(result[upper]["get"]["x-vetmanager-route-fields"], ["upper"])
            self.assertEqual(result[phone]["get"]["x-vetmanager-route-fields"], ["result"])
            self.assertEqual(result[upper]["get"]["parameters"][0]["schema"]["type"], "integer")

    def test_new_phone_is_string(self):
        operation = sync.new_operation("GET", "/rest/api/VmLink/byPhone/{phone}", [])
        self.assertEqual(operation["parameters"][0]["schema"]["type"], "string")

    def test_ambiguous_custom_alias_is_rejected(self):
        candidates = {"GET /rest/api/a/action/{phone}", "GET /rest/api/a/Action/{phone}"}
        with self.assertRaisesRegex(ValueError, "Ambiguous route"):
            sync.reconcile.matching_route("GET /rest/api/a/ACTION/{phone}", candidates, "custom")


class PublishedSyncRouteFieldsTest(unittest.TestCase):
    path = "/rest/api/example/{ID}"
    route = {"method": "GET", "path": "/rest/api/example/{id}", "match": "controller"}

    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.artifact = directory / "routes.json"
        self.summary = directory / "summary.md"
        self.spec_json = directory / "openapi.json"
        self.spec_yaml = directory / "openapi.yaml"
        exclusions = directory / "excluded_routes.md"
        exclusions.touch()
        self.enterContext(mock.patch.multiple(
            sync.reconcile, OPENAPI_JSON=self.spec_json, OPENAPI_YAML=self.spec_yaml,
            EXCLUDED_ROUTES_FILE=exclusions,
        ))
        self.enterContext(mock.patch.dict(os.environ, {
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "VETMANAGER_DEVTR6_BASE_URL": "https://demo.example.test",
            "VETMANAGER_REST_API_KEY": "test-key",
        }))
        self.enterContext(mock.patch.object(sync, "check_demo", return_value=True))
        spec = {
            "openapi": "3.0.0",
            "info": {"title": "OpenAPI sync test"},
            "paths": {
                "/rest/api/example": {"get": sync.new_operation("GET", "/rest/api/example", [])},
                self.path: {"get": sync.new_operation("GET", self.path, ["publishedField"])},
            },
        }
        sync.reconcile.write_json(self.spec_json, spec)
        sync.reconcile.write_yaml(self.spec_yaml, spec)

    def sync_route(self, route):
        self.artifact.write_text(json.dumps({"routes": [route]}), encoding="utf-8")
        sync.sync(self.artifact)
        spec = sync.reconcile.read_json(self.spec_json)
        self.assertEqual(spec, sync.reconcile.yaml.safe_load(self.spec_yaml.read_text(encoding="utf-8")))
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
            {"method": "GET", "path": "/rest/api/newExample", "match": "controller"},
        ]}), encoding="utf-8")

        sync.sync(self.artifact, body)

        report = body.read_text(encoding="utf-8")
        self.assertEqual(report, self.summary.read_text(encoding="utf-8"))
        self.assertIn("Добавленные операции (1)\n\n- <code>GET /rest/api/newExample</code>", report)
        self.assertIn("Операции с изменёнными полями (1)\n\n- <code>GET /rest/api/example/{id}</code>", report)
        self.assertIn("отсутствующие в routes.json (1)\n\n- <code>GET /rest/api/example</code>", report)
        self.assertIn("/rest/api/example", sync.reconcile.read_json(self.spec_json)["paths"])

    def test_explicit_empty_fields_clear_published_metadata(self):
        operation = self.sync_route(dict(self.route, fields=[]))
        self.assertNotIn("x-vetmanager-route-fields", operation)

    def test_null_fields_are_invalid(self):
        with self.assertRaisesRegex(ValueError, "недопустимый маршрут или поле"):
            self.sync_route(dict(self.route, fields=None))


if __name__ == "__main__":
    unittest.main()

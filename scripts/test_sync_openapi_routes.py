import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import sync_openapi_routes as sync


GET_CONTRACT = {
    "summary": "Example operation",
    "responses": {"200": {
        "description": "Successful response",
        "content": {"application/json": {"schema": {"type": "object"}}},
    }},
}


def existing_operation(method, path, fields):
    return sync.new_operation(method, path, fields, GET_CONTRACT)


class SyncRoutesTest(unittest.TestCase):
    def test_demo_requires_useful_payload(self):
        for payload, expected in (
            ({}, False),
            ({"error": True}, False),
            ({"is_error": True, "message": "Access error"}, False),
            ({"is_error": False, "data": []}, True),
            ({"success": True}, False),
            ({"success": True, "data": None}, False),
            ({"success": False, "data": {}}, False),
            ({"success": True, "data": {"totalCount": 0}}, True),
            ({"totalCount": 0}, True),
            ([], True),
            (b'{"success":true,"data":', False),
            (b"\xff", False),
        ):
            with self.subTest(payload=payload), mock.patch.object(sync, "build_opener") as opener:
                body = io.BytesIO(payload if isinstance(payload, bytes) else json.dumps(payload).encode())
                body.headers = mock.Mock()
                body.headers.get_content_type.return_value = "application/json"
                opener.return_value.open.return_value = body
                self.assertEqual(sync.check_demo("/rest/api/pet/count", "https://example.test", "key"), expected)

    def test_explicit_and_custom_routes_follow_export_match_types(self):
        explicit = "/rest/api/report-ai-job/{id}/data"
        upper = "/rest/api/report-ai-job/{id}/DATA"
        phone = "/rest/api/VmLink/personalAccountLinkByPhone/{phone}"
        spec = {
            "openapi": "3.0.3", "info": {"title": "Test"},
            "paths": {
                "/rest/api/pet": {"get": existing_operation("GET", "/rest/api/pet", [])},
                explicit: {"get": existing_operation("GET", explicit, [])},
                phone: {"get": existing_operation("GET", phone, [])},
            },
        }
        routes = {"routes": [
            {"method": "GET", "path": upper, "match": "explicit", "fields": ["upper"],
             "contract": GET_CONTRACT},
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
        operation = existing_operation("GET", "/rest/api/VmLink/byPhone/{phone}", [])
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
                "/rest/api/example": {"get": existing_operation("GET", "/rest/api/example", [])},
                self.path: {"get": existing_operation("GET", self.path, ["publishedField"])},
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
            {"method": "GET", "path": "/rest/api/newExample", "match": "controller",
             "contract": GET_CONTRACT},
        ]}), encoding="utf-8")

        sync.sync(self.artifact, body)

        report = body.read_text(encoding="utf-8")
        self.assertEqual(report, self.summary.read_text(encoding="utf-8"))
        self.assertIn("Добавленные операции (1)\n\n- <code>GET /rest/api/newExample</code>", report)
        self.assertIn("Операции с изменённым контрактом или полями (1)\n\n- <code>GET /rest/api/example/{id}</code>",
                      report)
        self.assertIn("отсутствующие в routes.json (1)\n\n- <code>GET /rest/api/example</code>", report)
        self.assertIn("/rest/api/example", sync.reconcile.read_json(self.spec_json)["paths"])

    def test_new_operations_require_contract_and_report_failed_demo(self):
        new_post = "/rest/api/newPost"
        new_get = "/rest/api/newGet"
        unconfirmed = "/rest/api/unconfirmed"
        self.artifact.write_text(json.dumps({"routes": [
            self.route,
            {"method": "POST", "path": new_post, "match": "controller",
             "contract": dict(GET_CONTRACT, requestBody={
                 "content": {"application/json": {"schema": {"type": "array", "items": {"type": "string"}}}},
             })},
            {"method": "GET", "path": new_get, "match": "controller"},
            {"method": "GET", "path": unconfirmed, "match": "controller", "contract": GET_CONTRACT},
        ]}), encoding="utf-8")
        sync.check_demo.side_effect = lambda path, *_: path != unconfirmed

        sync.sync(self.artifact)

        paths = sync.reconcile.read_json(self.spec_json)["paths"]
        operation = paths[new_post]["post"]
        self.assertEqual(operation["requestBody"]["content"]["application/json"]["schema"]["type"], "array")
        self.assertIn("schema", operation["responses"]["200"]["content"]["application/json"])
        self.assertNotIn(new_get, paths)
        self.assertNotIn(unconfirmed, paths)
        report = self.summary.read_text(encoding="utf-8")
        self.assertIn(f"не подтверждённые демо-стендом (1)\n\n- <code>GET {unconfirmed}</code>", report)
        self.assertIn(f"без утверждённого контракта (1)\n\n- <code>GET {new_get}</code>", report)

    def test_only_approved_contract_creates_operation(self):
        path = "/rest/api/new"
        operation = {"method": "GET", "path": path, "match": "explicit"}
        self.artifact.write_text(json.dumps({"routes": [operation]}), encoding="utf-8")
        sync.sync(self.artifact)
        self.assertNotIn(path, sync.reconcile.read_json(self.spec_json)["paths"])

        payload = {"routes": [dict(operation, contract=GET_CONTRACT)]}
        self.artifact.write_text(json.dumps(payload), encoding="utf-8")
        sync.sync(self.artifact)
        self.assertEqual(sync.reconcile.read_json(self.spec_json)["paths"][path]["get"]["summary"],
                         GET_CONTRACT["summary"])

    def test_incompatible_export_fails_before_demo_or_spec_changes(self):
        before = (self.spec_json.read_bytes(), self.spec_yaml.read_bytes())
        for document in (
            {"operations": [self.route]},
            {"routes": [self.route], "operations": [self.route]},
        ):
            self.artifact.write_text(json.dumps(document), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Неподдерживаемый формат"):
                sync.sync(self.artifact)
        sync.check_demo.assert_not_called()
        self.assertEqual(before, (self.spec_json.read_bytes(), self.spec_yaml.read_bytes()))

    def test_invalid_contract_is_rejected(self):
        for method, contract, expected in (
            ("GET", {"summary": "Missing schema", "responses": {"200": {"description": "OK"}}}, "успешного ответа"),
            ("POST", GET_CONTRACT, "схема запроса"),
        ):
            with self.subTest(method=method):
                self.artifact.write_text(json.dumps({"routes": [
                    {"method": method, "path": "/rest/api/new", "match": "controller", "contract": contract},
                ]}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, expected):
                    sync.sync(self.artifact)

    def test_existing_stub_receives_contract_and_keeps_operation_id_and_path_parameter(self):
        spec = sync.reconcile.read_json(self.spec_json)
        stub = spec["paths"][self.path]["get"]
        stub["responses"] = {"default": {"description": "Ответ Vetmanager API"}}
        sync.reconcile.write_json(self.spec_json, spec)
        sync.reconcile.write_yaml(self.spec_yaml, spec)
        contract = dict(GET_CONTRACT, summary="Approved details", parameters=[])

        updated = self.sync_route(dict(self.route, contract=contract))

        self.assertEqual(updated["operationId"], stub["operationId"])
        self.assertEqual(updated["parameters"], stub["parameters"])
        self.assertEqual(updated["responses"], contract["responses"])
        self.assertEqual(updated["summary"], contract["summary"])

    def test_contract_uses_published_path_parameter_spelling(self):
        contract = dict(GET_CONTRACT, parameters=[{"in": "path", "name": "id", "schema": {"type": "string"}}])

        updated = self.sync_route(dict(self.route, contract=contract))

        self.assertEqual(updated["parameters"], [
            {"in": "path", "name": "ID", "required": True, "schema": {"type": "string"}},
        ])

    def test_explicit_empty_fields_clear_published_metadata(self):
        operation = self.sync_route(dict(self.route, fields=[]))
        self.assertNotIn("x-vetmanager-route-fields", operation)

    def test_null_fields_are_invalid(self):
        with self.assertRaisesRegex(ValueError, "недопустимый маршрут или поле"):
            self.sync_route(dict(self.route, fields=None))


if __name__ == "__main__":
    unittest.main()

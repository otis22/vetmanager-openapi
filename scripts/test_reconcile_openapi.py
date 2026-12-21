import unittest

from reconcile_openapi import ensure_path_parameter, merge_endpoint_sources


class PathParameterTest(unittest.TestCase):
    def test_explicit_routes_with_different_case_remain_distinct(self):
        lower = "GET /rest/api/report-ai-job/{id}/data"
        upper = "GET /rest/api/report-ai-job/{id}/DATA"
        for published, backend in ((lower, upper), (upper, lower)):
            with self.subTest(published=published):
                rows = merge_endpoint_sources(
                    ("openapi", {published: {}}),
                    ("extjs", {backend: {"source": "extjs_explicit_route"}}),
                    excluded_routes={},
                )
                self.assertEqual({row["key"]: row["status"] for row in rows}, {
                    published: "openapi_only", backend: "extjs_only_candidate",
                })

    def test_custom_action_matches_case_before_path_parameter(self):
        published = "GET /rest/api/VmLink/PERSONALACCOUNTLINKBYPHONE/{phone}"
        backend = "GET /rest/api/vmLink/personalAccountLinkByPhone/{phone}"
        rows = merge_endpoint_sources(
            ("openapi", {published: {}}),
            ("extjs", {backend: {"source": "extjs_custom_rest"}}),
            excluded_routes={},
        )
        self.assertEqual([(row["key"], row["status"]) for row in rows], [(published, "confirmed")])

    def test_new_path_parameter_types(self):
        for name, schema_type in (("phone", "string"), ("id", "integer"), ("clientId", "integer")):
            with self.subTest(name=name):
                operation = {}
                ensure_path_parameter(operation, name)
                self.assertEqual(operation["parameters"], [{
                    "name": name,
                    "in": "path",
                    "required": True,
                    "schema": {"type": schema_type},
                }])

    def test_preserves_existing_path_parameter_schema(self):
        schema = {"type": "string", "minLength": 1}
        operation = {"parameters": [{"name": "phone", "in": "path", "schema": schema.copy()}]}

        ensure_path_parameter(operation, "phone")

        self.assertEqual(operation["parameters"], [{
            "name": "phone", "in": "path", "required": True, "schema": schema,
        }])


if __name__ == "__main__":
    unittest.main()

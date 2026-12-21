#!/usr/bin/env python3
"""Обновляет публичную спецификацию по экспорту из GitLab."""

import argparse
from hashlib import sha256
from html import escape
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import reconcile_openapi as reconcile
from validate_openapi import validate_structure


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check_demo(path, base_url, api_key):
    request = Request(
        base_url + path + "?limit=1",
        headers={"X-REST-API-KEY": api_key, "Accept": "application/json"},
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=10) as response:
            if response.headers.get_content_type() != "application/json":
                return False
            payload = json.loads(response.read(1024 * 1024))
            return isinstance(payload, list) or isinstance(payload, dict) and payload.get("success") is not False
    except HTTPError as error:
        if error.code == 404:
            return False
        raise


def new_operation(method, path, fields):
    route_id = sha256(f"{method} {path}".encode()).hexdigest()[:16]
    operation = {
        "operationId": f"vetmanager_{method.lower()}_{route_id}",
        "summary": f"{method} {path}",
        "responses": {"default": {"description": "Ответ Vetmanager API"}},
    }
    for field in re.findall(r"\{([A-Za-z0-9_]+)\}", path):
        reconcile.ensure_path_parameter(operation, field)
    if fields:
        operation["x-vetmanager-route-fields"] = fields
    return operation


def write_summary(summary_path, added, updated, missing):
    sections = (
        ("Добавленные операции", added),
        ("Операции с изменёнными полями", updated),
        ("Операции Swagger, отсутствующие в routes.json", missing),
    )
    lines = []
    for title, operations in sections:
        lines.extend((f"## {title} ({len(operations)})", ""))
        lines.extend(f"- <code>{escape(key)}</code>" for key in sorted(operations))
        lines.append("")
    if missing:
        lines.append("Операции, отсутствующие в экспорте, сохранены до ручной проверки.")
    summary = "\n".join(lines) + "\n"
    if summary_path:
        summary_path.write_text(summary, encoding="utf-8")
    if step_summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(step_summary).open("a", encoding="utf-8") as output:
            output.write(summary)


def sync(routes_path, summary_path=None):
    base_url = os.environ["VETMANAGER_DEVTR6_BASE_URL"].rstrip("/")
    demo_url = urlsplit(base_url)
    if demo_url.scheme != "https" or not demo_url.hostname or demo_url.username or demo_url.query or demo_url.fragment:
        raise ValueError("Укажите URL демо-стенда с HTTPS")
    api_key = os.environ["VETMANAGER_REST_API_KEY"]
    if not api_key.strip():
        raise ValueError("Укажите VETMANAGER_REST_API_KEY для демо-стенда")

    spec = reconcile.read_json(reconcile.OPENAPI_JSON)
    if spec != reconcile.yaml.safe_load(reconcile.OPENAPI_YAML.read_text(encoding="utf-8-sig")):
        raise ValueError("Исходные YAML и JSON OpenAPI различаются")
    excluded = reconcile.load_excluded_routes(reconcile.EXCLUDED_ROUTES_FILE)
    known = reconcile.collect_openapi(spec, "openapi")
    exported = reconcile.read_json(routes_path)["routes"]
    if not exported:
        raise ValueError("Экспорт маршрутов пуст")

    # Демо-стенд проверяем только безопасными GET к уже документированным маршрутам.
    demo_routes = sorted({row["path"] for row in known.values() if row["method"] == "GET"
                          and "{" not in row["path"] and row["path"].startswith("/rest/api/")})
    if not any(check_demo(path, base_url, api_key) for path in demo_routes[:8]):
        raise ValueError("Демо-стенд не подтвердил ни одного документированного GET")

    added = set()
    updated = set()
    exported_keys = set()
    seen = {}
    for route in exported:
        method, path = route["method"].upper(), route["path"]
        fields = route.get("fields", [])
        if method.lower() not in reconcile.HTTP_METHODS or not re.fullmatch(
            r"/rest/api/(?:[A-Za-z0-9_-]+|\{[A-Za-z0-9_]+\})(?:/(?:[A-Za-z0-9_-]+|\{[A-Za-z0-9_]+\}))*",
            path,
        ) or not isinstance(fields, list) or any(
            not isinstance(field, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", field)
            for field in fields
        ):
            raise ValueError("Экспорт содержит недопустимый маршрут или поле")
        fields = sorted(set(fields) - set(re.findall(r"\{([A-Za-z0-9_]+)\}", path)))
        key = reconcile.endpoint_key(method, path)
        if "match" not in route:
            raise ValueError("Экспорт не содержит match. Обновите экспортёр routes.json.")
        kind = route["match"]
        if reconcile.matching_route(key, excluded, kind):
            continue
        published_key = reconcile.matching_route(key, known, kind)
        target = published_key or key
        signature = tuple(fields) if "fields" in route else None
        if target in seen:
            previous = seen[target]
            if signature is None or signature == previous:
                continue
            if previous is not None:
                raise ValueError(f"Конфликт полей маршрута: {target}")
        seen[target] = signature
        exported_keys.add(target)
        if published_key:
            if "fields" not in route:
                continue
            item = spec["paths"][known[published_key]["path"]][method.lower()]
            if item is not None and item.get("x-vetmanager-route-fields", []) != fields:
                if fields:
                    item["x-vetmanager-route-fields"] = fields
                else:
                    item.pop("x-vetmanager-route-fields", None)
                updated.add(published_key)
            continue
        if method == "GET" and "{" not in path and not check_demo(path, base_url, api_key):
            print(f"Демо-стенд не подтвердил {method} {path}")
            continue
        spec["paths"].setdefault(path, {})[method.lower()] = new_operation(method, path, fields)
        known[key] = {"path": path, "method": method}
        added.add(key)

    if added or updated:
        errors = []
        validate_structure(spec, errors)
        if errors:
            raise ValueError("\n".join(errors))
        reconcile.write_json(reconcile.OPENAPI_JSON, spec)
        reconcile.write_yaml(reconcile.OPENAPI_YAML, spec)

    missing = [key for key in known if key not in exported_keys]
    write_summary(summary_path, added, updated, missing)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("routes", type=Path)
    parser.add_argument("--summary", type=Path)
    arguments = parser.parse_args()
    sync(arguments.routes, arguments.summary)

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
            try:
                payload = json.loads(response.read(1024 * 1024))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return False
            if isinstance(payload, list):
                return True
            if not isinstance(payload, dict) or not payload or payload.get("error") or payload.get("is_error"):
                return False
            return "success" not in payload or (
                payload["success"] is True and isinstance(payload.get("data"), (dict, list))
            )
    except HTTPError as error:
        if error.code == 404:
            return False
        raise


CONTRACT_KEYS = {"summary", "description", "tags", "parameters", "responses", "requestBody"}


def has_content_schema(content):
    return isinstance(content, dict) and any(
        isinstance(media, dict) and isinstance(media.get("schema"), dict) and media["schema"]
        for media in content.values()
    )


def validate_contract(method, path, contract):
    if not isinstance(contract, dict) or set(contract) - CONTRACT_KEYS:
        raise ValueError(f"{method} {path}: недопустимый контракт")
    summary = contract.get("summary")
    parameters = contract.get("parameters", [])
    if not isinstance(summary, str) or not summary.strip() or not isinstance(parameters, list) or any(
        not isinstance(parameter, dict) for parameter in parameters
    ):
        raise ValueError(f"{method} {path}: недопустимый заголовок или параметры контракта")
    responses = contract.get("responses")
    if not isinstance(responses, dict) or not any(
        re.fullmatch(r"2[0-9]{2}", status) and isinstance(response, dict)
        and has_content_schema(response.get("content"))
        for status, response in responses.items()
    ):
        raise ValueError(f"{method} {path}: нужна схема успешного ответа")
    body = contract.get("requestBody")
    if (method in {"POST", "PUT", "PATCH"} and "requestBody" not in contract) or (
        body is not None and (not isinstance(body, dict) or not has_content_schema(body.get("content")))
    ):
        raise ValueError(f"{method} {path}: нужна схема запроса или явный requestBody: null")


def with_contract(operation, path, contract):
    result = dict(operation)
    path_fields = re.findall(r"\{([A-Za-z0-9_]+)\}", path)
    if "parameters" in contract:
        path_names = {name.lower(): name for name in path_fields}
        parameters = []
        explicit_paths = set()
        for parameter in contract["parameters"]:
            if parameter.get("in") == "path":
                name = path_names.get(parameter.get("name", "").lower())
                if name is None:
                    raise ValueError(f"{path}: параметр отсутствует в пути")
                parameter = dict(parameter, name=name)
                explicit_paths.add(name)
            parameters.append(parameter)
        parameters.extend(
            parameter for parameter in operation.get("parameters", [])
            if parameter.get("in") == "path" and parameter["name"] not in explicit_paths
        )
        contract = dict(contract, parameters=parameters)
    for key, value in contract.items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = value
    if "parameters" in result:
        result["parameters"] = [dict(parameter) for parameter in result["parameters"]]
    for field in path_fields:
        reconcile.ensure_path_parameter(result, field)
    return result


def new_operation(method, path, fields, contract):
    route_id = sha256(f"{method} {path}".encode()).hexdigest()[:16]
    operation = with_contract({"operationId": f"vetmanager_{method.lower()}_{route_id}"}, path, contract)
    if fields:
        operation["x-vetmanager-route-fields"] = fields
    return operation


def write_summary(summary_path, added, updated, missing, unconfirmed, undocumented):
    sections = (
        ("Добавленные операции", added),
        ("Операции с изменённым контрактом или полями", updated),
        ("Операции Swagger, отсутствующие в routes.json", missing),
        ("Операции, не подтверждённые демо-стендом", unconfirmed),
        ("Операции без утверждённого контракта", undocumented),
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


def read_export(routes_path):
    document = reconcile.read_json(routes_path)
    if not isinstance(document, dict) or set(document) != {"routes"}:
        raise ValueError("Неподдерживаемый формат routes.json")
    operations = document["routes"]
    if not isinstance(operations, list) or not operations:
        raise ValueError("Экспорт маршрутов пуст или повреждён")
    return operations


def sync(routes_path, summary_path=None):
    exported = read_export(routes_path)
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
    # Демо-стенд проверяем только безопасными GET к уже документированным маршрутам.
    demo_routes = sorted({row["path"] for row in known.values() if row["method"] == "GET"
                          and "{" not in row["path"] and row["path"].startswith("/rest/api/")})
    if not any(check_demo(path, base_url, api_key) for path in demo_routes[:8]):
        raise ValueError("Демо-стенд не подтвердил ни одного документированного GET")

    added = set()
    updated = set()
    unconfirmed = set()
    undocumented = set()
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
        contract = route.get("contract")
        signature = (tuple(fields) if "fields" in route else None, contract)
        if target in seen:
            previous = seen[target]
            if signature == (None, None) or signature == previous:
                continue
            if previous != (None, None):
                raise ValueError(f"Конфликт метаданных маршрута: {target}")
        seen[target] = signature
        exported_keys.add(target)
        if contract is not None:
            validate_contract(method, path, contract)
        if published_key:
            published_path = known[published_key]["path"]
            item = spec["paths"][published_path][method.lower()]
            if item is None:
                continue
            updated_item = with_contract(item, published_path, contract) if contract else dict(item)
            if "fields" in route:
                if fields:
                    updated_item["x-vetmanager-route-fields"] = fields
                else:
                    updated_item.pop("x-vetmanager-route-fields", None)
            if updated_item != item:
                spec["paths"][published_path][method.lower()] = updated_item
                updated.add(published_key)
            continue
        if contract is None:
            undocumented.add(key)
            continue
        if method == "GET" and "{" not in path and not check_demo(path, base_url, api_key):
            print(f"Демо-стенд не подтвердил {method} {path}")
            unconfirmed.add(key)
            continue
        spec["paths"].setdefault(path, {})[method.lower()] = new_operation(method, path, fields, contract)
        known[key] = {"path": path, "method": method}
        undocumented.discard(key)
        added.add(key)

    if added or updated:
        errors = []
        validate_structure(spec, errors)
        if errors:
            raise ValueError("\n".join(errors))
        reconcile.write_json(reconcile.OPENAPI_JSON, spec)
        reconcile.write_yaml(reconcile.OPENAPI_YAML, spec)

    missing = [key for key in known if key not in exported_keys]
    write_summary(summary_path, added, updated, missing, unconfirmed, undocumented)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("routes", type=Path)
    parser.add_argument("--summary", type=Path)
    arguments = parser.parse_args()
    sync(arguments.routes, arguments.summary)

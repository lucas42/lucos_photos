"""Every route refuses requests without valid credentials, unless it's listed as public (lucas42/lucos_photos#741)."""

import re

from fastapi.routing import iter_route_contexts
from fastapi.websockets import WebSocketDisconnect
from starlette.routing import Mount, WebSocketRoute

from app.auth import AITHNE_LOGIN_URL
from app.main import app

# (method, path) pairs which anyone may call
PUBLIC_ROUTES = {
    ("GET", "/_info"),  # lucos monitoring calls it without credentials
    ("GET", "/healthcheck"),  # says only that the server is up
    # FastAPI's generated API docs: they describe the routes, which this public repo already does
    ("GET", "/openapi.json"),
    ("HEAD", "/openapi.json"),
    ("GET", "/docs"),
    ("HEAD", "/docs"),
    ("GET", "/docs/oauth2-redirect"),
    ("HEAD", "/docs/oauth2-redirect"),
    ("GET", "/redoc"),
    ("HEAD", "/redoc"),
    ("MOUNT", ""),  # static files (stylesheet, scripts and icons), none of which hold user data
}

# "Basic validkey" is a valid key under a scheme which isn't accepted
CREDENTIALS = [{}, {"Authorization": "Basic validkey"}, {"Authorization": "Bearer wrongkey"}, {"Authorization": "key wrongkey"}]


def route_calls():
    for route in iter_route_contexts(app.routes):
        original = route.original_route
        if isinstance(original, Mount):
            yield "MOUNT", original.path
        elif isinstance(original, WebSocketRoute):
            yield "WEBSOCKET", route.path
        else:
            for method in sorted(route.methods):
                yield method, route.path


def refusal_problem(client, method, path, headers):
    """Returns None if the request was refused, otherwise what happened instead."""
    url = re.sub(r"\{[^}]+\}", "00000000-0000-4000-8000-000000000000", path)
    try:
        if method == "WEBSOCKET":
            try:
                with client.websocket_connect(url, headers=headers):
                    return "connected"
            except WebSocketDisconnect as closed:
                return None if closed.code in (4401, 4403) else f"closed with {closed.code}"
        response = client.request(method, url, headers=headers, follow_redirects=False)
    except Exception as error:
        return f"raised {error!r}"
    if response.status_code in (401, 403):
        return None
    if response.is_redirect and response.headers["location"].startswith(AITHNE_LOGIN_URL):
        return None
    return str(response.status_code)


def test_every_route_which_is_not_public_refuses_bad_credentials(client):
    calls = list(route_calls())
    assert len(calls) > len(PUBLIC_ROUTES), "no routes found"
    problems = [
        f"{method} {path or '(mount at /)'} with {headers.get('Authorization', 'no credentials')}: {problem}"
        for method, path in calls
        if (method, path) not in PUBLIC_ROUTES
        for headers in CREDENTIALS
        if (problem := refusal_problem(client, method, path, headers))
    ]
    assert not problems, "\n".join(problems)


def test_public_routes_all_exist():
    assert not PUBLIC_ROUTES - set(route_calls())

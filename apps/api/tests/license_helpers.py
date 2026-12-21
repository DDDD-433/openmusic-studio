"""Shared helpers for explicit license acceptance in API tests."""

from __future__ import annotations

from fastapi.testclient import TestClient

from openmusic import main


def accept_model_license(
    client: TestClient, model_id: str, project_id: str | None = None
) -> None:
    model = main.find_model(model_id)
    if main.snapshot_incomplete(model):
        return
    if project_id is None:
        projects = client.get("/api/projects").json()["items"]
        project_id = projects[0]["id"] if projects else client.post(
            "/api/projects", json={"name": "Tests"}
        ).json()["id"]
    digest = main.snapshot_digest(model)
    response = client.post(
        f"/api/models/{model_id}/accept-license",
        json={"license_hash": digest, "project_id": project_id, "confirmed": True},
    )
    if response.status_code != 200:
        raise AssertionError(f"accept-license failed for {model_id}: {response.text}")
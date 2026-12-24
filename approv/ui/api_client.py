"""HTTP client wrapper for the ApproV API."""

from __future__ import annotations

import requests
from typing import Any


class ApprovClient:
    def __init__(self, base_url: str = "http://localhost:8000"):
        self.base_url = base_url.rstrip("/")
        self.token: str | None = None

    def _headers(self) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    @staticmethod
    def _check(resp) -> None:
        """Raise with the server's explanation rather than only the status code."""
        if resp.ok:
            return
        try:
            detail = resp.json()["detail"]
        except (ValueError, KeyError, TypeError):
            detail = resp.text
        raise requests.HTTPError(f"{resp.status_code}: {detail}", response=resp)

    def copy_pending(self) -> bool:
        return self._get("/health").get("unconfirmed", False)

    def _get(self, path: str, params: dict | None = None) -> dict | list:
        resp = requests.get(f"{self.base_url}{path}", headers=self._headers(), params=params)
        self._check(resp)
        return resp.json()

    def _post(self, path: str, json_data: dict | None = None) -> dict:
        resp = requests.post(f"{self.base_url}{path}", headers=self._headers(), json=json_data)
        if resp.status_code == 422:
            data = resp.json()
            if "detail" in data and isinstance(data["detail"], dict) and "validation_errors" in data["detail"]:
                raise ValidationError(data["detail"]["validation_errors"])
        self._check(resp)
        return resp.json()

    def _put(self, path: str, json_data: dict | None = None) -> dict:
        resp = requests.put(f"{self.base_url}{path}", headers=self._headers(), json=json_data)
        self._check(resp)
        return resp.json()

    # --- Setup ---

    def get_setup(self) -> dict:
        return self._get("/setup")

    def run_setup(self, data: dict) -> dict:
        resp = requests.post(f"{self.base_url}/setup", json=data)
        if not resp.ok:
            raise RuntimeError(resp.json().get("detail", resp.text))
        return resp.json()

    # --- Auth ---

    def login(self, username: str, password: str) -> dict:
        resp = requests.post(
            f"{self.base_url}/auth/login",
            json={"username": username, "password": password},
        )
        self._check(resp)
        data = resp.json()
        self.token = data["access_token"]
        return data

    def get_me(self) -> dict:
        return self._get("/auth/me")

    def auth_config(self) -> dict:
        return self._get("/auth/config")

    def sso_login(self, id_token: str) -> dict:
        data = self._post("/auth/sso", {"id_token": id_token})
        self.token = data["access_token"]
        return data

    # --- Workflows ---

    def start_workflow(self, wf_def_id: int) -> dict:
        return self._post("/workflows/", {"wf_def_id": wf_def_id})

    def get_workflow(self, instance_id: int) -> dict:
        return self._get(f"/workflows/{instance_id}")

    def submit_action(
        self, instance_id: int, action: str, field_values: dict, task_id: int | None = None
    ) -> dict:
        return self._post(
            f"/workflows/{instance_id}/action",
            {"action": action, "field_values": field_values, "task_id": task_id},
        )

    def cancel_workflow(self, instance_id: int) -> dict:
        return self._post(f"/workflows/{instance_id}/cancel")

    def get_audit_trail(self, instance_id: int) -> list:
        return self._get(f"/workflows/{instance_id}/audit")

    def get_diagram(self, instance_id: int) -> str:
        return self._get(f"/workflows/{instance_id}/diagram")["diagram"]

    def get_agent_runs(self, instance_id: int) -> list:
        return self._get(f"/workflows/{instance_id}/agent-runs")

    def draft_workflow(self, prompt: str, model: dict | None = None) -> dict:
        return self._post("/admin/definitions/draft", {"prompt": prompt, "model": model})

    def ask(self, question: str, as_of: str | None = None) -> dict:
        return self._post("/reports/ask", {"question": question, "as_of": as_of})

    def add_comment(self, instance_id: int, text: str) -> dict:
        return self._post(f"/workflows/{instance_id}/comments", {"text": text})

    def get_attachments(self, instance_id: int) -> list:
        return self._get(f"/workflows/{instance_id}/attachments")

    def add_attachment(self, instance_id: int, name: str, content: bytes) -> dict:
        resp = requests.post(
            f"{self.base_url}/workflows/{instance_id}/attachments",
            headers={"Authorization": f"Bearer {self.token}"}, files={"file": (name, content)},
        )
        self._check(resp)
        return resp.json()

    def download_attachment(self, instance_id: int, attachment_id: int) -> bytes:
        resp = requests.get(
            f"{self.base_url}/workflows/{instance_id}/attachments/{attachment_id}", headers=self._headers()
        )
        self._check(resp)
        return resp.content

    def remove_attachment(self, instance_id: int, attachment_id: int) -> dict:
        return self._delete(f"/workflows/{instance_id}/attachments/{attachment_id}")

    def _delete(self, path: str) -> dict:
        resp = requests.delete(f"{self.base_url}{path}", headers=self._headers())
        self._check(resp)
        return resp.json()

    # --- Reports ---

    def reports(self) -> dict:
        return self._get("/reports")

    def run_report(self, sql: str, as_of: str | None = None) -> dict:
        return self._post("/reports/run", {"sql": sql, "as_of": as_of})

    def export_report(self, sql: str, format: str, as_of: str | None = None) -> bytes:
        body = {"sql": sql, "as_of": as_of, "format": format}
        resp = requests.post(f"{self.base_url}/reports/run", headers=self._headers(), json=body)
        self._check(resp)
        return resp.content

    def save_report(self, name: str, description: str, sql: str) -> dict:
        return self._post("/reports", {"name": name, "description": description, "sql": sql})

    def delete_report(self, report_id: int) -> dict:
        return self._delete(f"/reports/{report_id}")

    # --- Operations ---

    def health(self) -> dict:
        return self._get("/admin/health")

    def restore_drill(self) -> dict:
        return self._post("/admin/db/drill")

    def retention(self) -> list:
        return self._get("/admin/retention")

    def preview_retention(self, wf_def_id: int, days: int) -> dict:
        return self._get(f"/admin/retention/{wf_def_id}", {"days": days})

    def set_retention(self, wf_def_id: int, days: int | None) -> dict:
        return self._put(f"/admin/retention/{wf_def_id}", {"days": days})

    # --- Inbox ---

    def claim_task(self, task_id: int) -> dict:
        return self._post(f"/tasks/{task_id}/claim")

    def release_task(self, task_id: int) -> dict:
        return self._post(f"/tasks/{task_id}/release")

    def reassign_task(self, task_id: int, user_id: int) -> dict:
        return self._post(f"/tasks/{task_id}/reassign", {"user_id": user_id})

    def get_open_tasks(self) -> list:
        return self._get("/tasks/open")

    def get_people(self) -> list:
        return self._get("/tasks/people")

    def get_delegations(self) -> list:
        return self._get("/tasks/delegations")

    def add_delegation(self, data: dict) -> dict:
        return self._post("/tasks/delegations", data)

    def end_delegation(self, delegation_id: int) -> dict:
        return self._delete(f"/tasks/delegations/{delegation_id}")

    # --- Designer ---

    def check_definition(self, workflow_yaml: str, form_yaml: str) -> dict:
        return self._post("/admin/definitions/check", {"workflow_yaml": workflow_yaml, "form_yaml": form_yaml})

    def test_definition(self, workflow_yaml: str, form_yaml: str, values: dict) -> dict:
        return self._post(
            "/admin/definitions/test",
            {"workflow_yaml": workflow_yaml, "form_yaml": form_yaml, "values": values},
        )

    def get_lists(self) -> list:
        return self._get("/admin/lists")

    def save_list(self, name: str, items: list[str]) -> dict:
        return self._put("/admin/lists", {"name": name, "items": items})

    # --- Forms ---

    def get_form_spec(self, instance_id: int, task_id: int | None = None) -> dict:
        params = {"task_id": task_id} if task_id is not None else None
        return self._get(f"/forms/{instance_id}", params=params)

    # --- Tasks ---

    def get_pending_tasks(self) -> list:
        return self._get("/tasks/pending")

    def get_past_workflows(self, limit: int = 50, offset: int = 0) -> list:
        return self._get("/tasks/history", params={"limit": limit, "offset": offset})

    def get_all_tasks(self, limit: int = 50, offset: int = 0) -> list:
        return self._get("/tasks/all", params={"limit": limit, "offset": offset})

    # --- Admin: Workflow Definitions ---

    def get_workflow_definitions(self) -> list:
        return self._get("/admin/workflow-definitions")

    def get_workflow_definition(self, wf_def_id: int) -> dict:
        return self._get(f"/admin/workflow-definitions/{wf_def_id}")

    def create_workflow_definition(self, data: dict) -> dict:
        return self._post("/admin/workflow-definitions", data)

    def update_workflow_definition(self, wf_def_id: int, data: dict) -> dict:
        return self._put(f"/admin/workflow-definitions/{wf_def_id}", data)

    # --- Admin: templates and jobs ---

    def get_templates(self) -> list:
        return self._get("/admin/templates")

    def install_template(self, key: str) -> dict:
        return self._post(f"/admin/templates/{key}")

    def get_jobs(self, status: str = "failed") -> list:
        return self._get("/admin/jobs", params={"status": status})

    def retry_job(self, job_id: int) -> dict:
        return self._post(f"/admin/jobs/{job_id}/retry")

    def skip_job(self, job_id: int) -> dict:
        return self._post(f"/admin/jobs/{job_id}/skip")

    # --- Admin: Users ---

    def get_users(self) -> list:
        return self._get("/admin/users")

    def create_user(self, data: dict) -> dict:
        return self._post("/admin/users", data)

    def update_user(self, user_id: int, data: dict) -> dict:
        return self._put(f"/admin/users/{user_id}", data)

    def set_workflow_roles(self, user_id: int, assignments: list[dict]) -> dict:
        return self._put(f"/admin/users/{user_id}/workflow-roles", {"assignments": assignments})

    # --- Admin: access ---

    def get_role_mappings(self) -> list:
        return self._get("/admin/role-mappings")

    def create_role_mapping(self, data: dict) -> dict:
        return self._post("/admin/role-mappings", data)

    def delete_role_mapping(self, mapping_id: int) -> None:
        resp = requests.delete(f"{self.base_url}/admin/role-mappings/{mapping_id}", headers=self._headers())
        self._check(resp)

    def explain_access(self, instance_id: int, user_id: int) -> dict:
        return self._get(f"/admin/access/{instance_id}", params={"user_id": user_id})

    def verify_audit(self) -> dict:
        return self._get("/admin/audit/verify")

    # --- Admin: Roles ---

    def get_roles(self) -> list:
        return self._get("/admin/roles")

    def create_role(self, data: dict) -> dict:
        return self._post("/admin/roles", data)

    # --- Admin: Database ---

    def backup_db(self) -> dict:
        return self._post("/admin/db/backup")

    def export_db(self) -> bytes:
        resp = requests.get(f"{self.base_url}/admin/db/export", headers=self._headers())
        self._check(resp)
        return resp.content


class ValidationError(Exception):
    """Raised when server-side validation fails."""

    def __init__(self, errors: dict[str, str]):
        self.errors = errors
        super().__init__(f"Validation errors: {errors}")

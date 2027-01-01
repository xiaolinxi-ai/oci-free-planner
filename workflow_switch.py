"""Revalidate the GitHub workflow state before every live pass, including retries."""
import re
from oci._vendor.requests import Session


class WorkflowSwitch:
    def __init__(self, repo, token, workflow="provision.yml"):
        if workflow not in ("provision.yml", "resize.yml"):
            raise ValueError("Unknown workflow")
        self.path = ".github/workflows/" + workflow
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ValueError("Invalid repository")
        self.url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}"
        self.session = Session()
        self.session.trust_env = False
        self.session.headers.update({"Authorization": f"Bearer {token}",
                                     "Accept": "application/vnd.github+json"})
        self.etag = None
        self.floor = 0
        self.unchanged = False

    def active(self):
        # A cached state alone is never authorization. Only a new 304 for a known
        # active workflow or a validated 200 response can permit this pass.
        tag = self.etag
        self.etag = None
        self.unchanged = False
        headers = {"If-None-Match": tag} if tag else {}
        response = self.session.get(self.url, headers=headers, timeout=(5, 10), allow_redirects=False)
        if response.status_code in (401, 403, 404, 429):
            raise SwitchAccessError(f"Workflow access unavailable (HTTP {response.status_code})")
        if response.status_code == 304 and tag:
            self.etag = tag
            self.unchanged = True
            self.floor = 0
            return True
        if response.status_code != 200:
            raise SwitchReadError()
        try:
            data = response.json()
        except ValueError:
            raise SwitchReadError() from None
        if not isinstance(data, dict) or data.get("path") != self.path:
            raise SwitchReadError()
        if data.get("state") != "active":
            return False
        self.etag = response.headers.get("ETag")
        # Conserve the shared token budget if conditional GETs are unavailable.
        if not self.etag or tag:
            self.floor = 5
        return True


class SwitchReadError(Exception):
    """Unknown workflow state. Skip the pass if the read cannot be retried."""


class SwitchAccessError(RuntimeError):
    """The workflow endpoint refused the request. Stop this batch."""

"""Live checks: what the API server actually lets the agent's ServiceAccount do.

The static tests check the file; these check the cluster, so they also catch
permissions granted by something else (another binding, a group). They ask the
API server with `kubectl auth can-i --as <service account>`.

Skipped unless RBAC_TEST_CONTEXT names a kubectl context where
deploy/rbac.yaml is applied:

    kubectl --context kind-agent-dev apply -f deploy/rbac.yaml
    RBAC_TEST_CONTEXT=kind-agent-dev .venv/bin/python -m pytest -q tests/rbac
"""

import os
import re
import shutil
import subprocess

import pytest

CONTEXT = os.environ.get("RBAC_TEST_CONTEXT")
AGENT = "system:serviceaccount:incident-agent:incident-agent"

pytestmark = pytest.mark.skipif(
    not CONTEXT or not shutil.which("kubectl"),
    reason="set RBAC_TEST_CONTEXT to a kubectl context with deploy/rbac.yaml applied",
)


def can_i(verb: str, resource: str, *, namespace: str | None = "inference", sub: str = "") -> bool:
    cmd = ["kubectl", "--context", CONTEXT, "auth", "can-i", verb, resource, "--as", AGENT]
    cmd += ["-n", namespace] if namespace else ["--all-namespaces"]
    if sub:
        cmd += ["--subresource", sub]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    answer = out.stdout.strip()
    # exit 0 = yes, 1 = no; anything else (bad context, typo) must not pass as "no"
    assert answer in ("yes", "no"), f"{cmd}: {out.stdout!r} {out.stderr!r}"
    return answer == "yes"


ALLOWED = [
    ("get", "pods", None, ""),
    ("list", "pods", None, ""),
    ("get", "pods", "inference", "log"),
    ("list", "events", None, ""),
    ("list", "events.events.k8s.io", None, ""),
    ("get", "deployments.apps", "inference", ""),
    ("list", "replicasets.apps", None, ""),
    ("get", "nodes", None, ""),
    ("list", "pods.metrics.k8s.io", "inference", ""),
    ("get", "horizontalpodautoscalers.autoscaling", "inference", ""),
    ("get", "scalingpolicies.autoscaling.example.com", "inference", ""),
    ("list", "prometheusrules.monitoring.coreos.com", None, ""),
]

DENIED = [
    # Secrets, in every form and every namespace
    ("get", "secrets", "inference", ""),
    ("list", "secrets", None, ""),
    ("watch", "secrets", None, ""),
    ("get", "secrets", "kube-system", ""),
    # writes
    ("create", "pods", "inference", ""),
    ("delete", "pods", "inference", ""),
    ("deletecollection", "pods", "inference", ""),
    ("patch", "deployments.apps", "inference", ""),
    ("update", "deployments.apps", "inference", ""),
    ("delete", "deployments.apps", "inference", ""),
    ("update", "deployments.apps", "inference", "scale"),
    ("patch", "scalingpolicies.autoscaling.example.com", "inference", ""),
    ("create", "configmaps", "inference", ""),
    ("patch", "nodes", None, ""),
    ("update", "nodes", None, "status"),
    # running code / tunnelling into the cluster
    ("create", "pods", "inference", "exec"),
    ("get", "pods", "inference", "exec"),
    ("create", "pods", "inference", "attach"),
    ("create", "pods", "inference", "portforward"),
    ("get", "nodes", None, "proxy"),
    ("get", "services", "inference", "proxy"),
    ("create", "serviceaccounts", "inference", "token"),
    # privilege escalation
    ("create", "rolebindings.rbac.authorization.k8s.io", "inference", ""),
    ("bind", "clusterroles.rbac.authorization.k8s.io", None, ""),
    ("escalate", "clusterroles.rbac.authorization.k8s.io", None, ""),
    ("impersonate", "serviceaccounts", "inference", ""),
    ("impersonate", "users", None, ""),
]


def _id(case):
    verb, res, ns, sub = case
    return f"{verb} {res}{'/' + sub if sub else ''} @{ns or 'all'}"


@pytest.mark.parametrize("case", ALLOWED, ids=_id)
def test_allowed(case):
    verb, res, ns, sub = case
    assert can_i(verb, res, namespace=ns, sub=sub)


@pytest.mark.parametrize("case", DENIED, ids=_id)
def test_denied(case):
    verb, res, ns, sub = case
    assert not can_i(verb, res, namespace=ns, sub=sub)


# Every authenticated identity may ask the API server about itself; these come
# from the built-in system:basic-user role, not from deploy/rbac.yaml.
SELF_REVIEW = {
    "selfsubjectreviews.authentication.k8s.io",
    "selfsubjectaccessreviews.authorization.k8s.io",
    "selfsubjectrulesreviews.authorization.k8s.io",
}


@pytest.mark.parametrize("namespace", ["inference", "kube-system", "incident-agent"])
def test_every_effective_permission_is_read_only(namespace):
    """Catch-all: list everything the agent can do and look for any write verb."""
    out = subprocess.run(
        ["kubectl", "--context", CONTEXT, "auth", "can-i", "--list", "--as", AGENT, "-n", namespace],
        capture_output=True, text=True, timeout=30, check=True,
    ).stdout
    rows = out.splitlines()[1:]  # skip the header
    assert rows
    for row in rows:
        resource = row.split()[0]
        verbs = set(re.findall(r"\[([^\]]*)\]\s*$", row)[0].split())
        if resource in SELF_REVIEW:
            continue
        assert verbs <= {"get", "list", "watch"}, row
        assert "*" not in verbs and resource != "*.*", row
        assert not resource.startswith("secrets"), row

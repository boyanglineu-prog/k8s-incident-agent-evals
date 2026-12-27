"""Static checks on deploy/rbac.yaml. No cluster needed, so these run in CI."""

from pathlib import Path

import pytest
import yaml

RBAC = Path(__file__).resolve().parents[2] / "deploy" / "rbac.yaml"
READ_VERBS = {"get", "list", "watch"}
# Subresources that run code in a pod or tunnel traffic. Some are reachable
# with "get" alone, so being read-only is not enough: they must be absent.
DANGEROUS = {
    "pods/exec",
    "pods/attach",
    "pods/portforward",
    "pods/proxy",
    "nodes/proxy",
    "services/proxy",
    "serviceaccounts/token",
}


def _docs() -> list[dict]:
    return [d for d in yaml.safe_load_all(RBAC.read_text()) if d]


def _rules() -> list[dict]:
    roles = [d for d in _docs() if d["kind"] in ("ClusterRole", "Role")]
    assert roles, "no Role or ClusterRole found"
    return [rule for role in roles for rule in role["rules"]]


def test_only_read_verbs():
    for rule in _rules():
        assert set(rule["verbs"]) <= READ_VERBS, rule


def test_no_wildcards():
    for rule in _rules():
        for field in ("apiGroups", "resources", "verbs"):
            assert "*" not in rule.get(field, []), (field, rule)
        assert not any("*" in r for r in rule["resources"]), rule


def test_no_secrets():
    for rule in _rules():
        assert not any(r == "secrets" or r.startswith("secrets/") for r in rule["resources"]), rule


@pytest.mark.parametrize("sub", sorted(DANGEROUS))
def test_no_dangerous_subresources(sub):
    for rule in _rules():
        assert sub not in rule["resources"], rule


def test_no_resource_names_or_nonresource_urls():
    # Keeps the rules simple to audit: whole resource types, nothing else.
    for rule in _rules():
        assert "resourceNames" not in rule, rule
        assert "nonResourceURLs" not in rule, rule


def test_binding_targets_the_agent_service_account():
    docs = _docs()
    sa = next(d for d in docs if d["kind"] == "ServiceAccount")
    role_names = {d["metadata"]["name"] for d in docs if d["kind"] in ("ClusterRole", "Role")}
    bindings = [d for d in docs if d["kind"] in ("ClusterRoleBinding", "RoleBinding")]
    assert bindings
    for b in bindings:
        assert b["roleRef"]["name"] in role_names, "binds a role defined elsewhere"
        assert b["subjects"] == [
            {
                "kind": "ServiceAccount",
                "name": sa["metadata"]["name"],
                "namespace": sa["metadata"]["namespace"],
            }
        ]

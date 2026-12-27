"""Agent versions: a behaviour change must come with a new version label."""

from agent.tools import TOOL_CLASSES, build_tools
from agent.tools.prometheus_query import Prometheus
from agent.version import AGENT_VERSION, KNOWN, fingerprint, record_version


def test_fingerprint_is_pinned_for_the_current_version():
    # Failing here means the prompt, a tool's name/description/schema/budget, the report
    # tool or the spine changed. That is a new agent: bump AGENT_VERSION and add its
    # fingerprint to KNOWN (never edit an old entry; the baseline is measured as v0).
    assert KNOWN.get(AGENT_VERSION) == fingerprint(), f"bump AGENT_VERSION; new fingerprint {fingerprint()}"


def test_versions_have_distinct_fingerprints():
    assert len(set(KNOWN.values())) == len(KNOWN)


def test_fingerprinted_classes_are_the_tools_the_agent_gets():
    tools = build_tools(None, Prometheus("http://unused.invalid"))  # type: ignore[arg-type]
    assert [t.name for t in tools] == [c.name for c in TOOL_CLASSES]


def test_records_before_versioning_are_the_baseline():
    assert record_version({"kind": "agent"}) == "v0"
    assert record_version({"kind": "agent", "version": "v1"}) == "v1"

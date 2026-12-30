"""The fault library format: library.yaml (ground truth) and manifests/ (how to inject).

library.yaml holds one entry per fault (docs/design.md §5): its class, tier, the alert
it must produce, and the ground truth the judge grades against. The injection
itself lives in manifests/<id>.yaml, applied on top of the healthy baseline
and fully undone by cleanup.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agent.tools.fields import Duration, K8sName

FAULTS_DIR = Path(__file__).resolve().parent
LIBRARY = FAULTS_DIR / "library.yaml"

# docs/design.md §5 "Starting fault classes", plus negatives (benign cases).
FaultClass = Literal[
    "resource_exhaustion",
    "scheduling",
    "config",
    "probes",
    "networking",
    "deploy_correlated",
    "multi_cause",
    "benign",
]
Difficulty = Literal["easy", "medium", "hard"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# ---------- manifests/<id>.yaml ----------

class ObjectRef(Strict):
    kind: Literal["Deployment", "Service", "ScalingPolicy", "HorizontalPodAutoscaler", "ConfigMap",
                  "RoleBinding", "Role", "ClusterRoleBinding", "ClusterRole"]
    namespace: K8sName | None = None
    name: K8sName

    @property
    def resource(self) -> str:
        return {
            "ScalingPolicy": "scalingpolicies.autoscaling.example.com",
            "HorizontalPodAutoscaler": "horizontalpodautoscalers.autoscaling",
        }.get(self.kind, self.kind.lower())

    def __str__(self) -> str:
        return f"{self.kind} {self.namespace + '/' if self.namespace else ''}{self.name}"


class Patch(Strict):
    target: ObjectRef
    type: Literal["strategic", "merge", "json"] = "strategic"
    patch: dict[str, Any] | list[dict[str, Any]]


class RolloutRestart(Strict):
    type: Literal["rollout_restart"]
    target: ObjectRef


class Scale(Strict):
    type: Literal["scale"]
    target: ObjectRef
    replicas: int = Field(ge=0, le=5)


class DeletePods(Strict):
    type: Literal["delete_pods"]
    namespace: K8sName
    selector: str


class Taint(Strict):
    type: Literal["taint"]
    node: K8sName
    taint: str = Field(pattern=r"^[a-z0-9./-]+=[A-Za-z0-9._-]*:(NoSchedule|PreferNoSchedule|NoExecute)$")


class Cordon(Strict):
    type: Literal["cordon"]
    node: K8sName


class Load(Strict):
    """Synthetic load against a patient Service, from a Job in the probe namespace."""

    type: Literal["load"]
    service: Literal["sentiment-api", "model-server"]
    concurrency: int = Field(ge=1, le=32)
    duration: Duration


class Sleep(Strict):
    type: Literal["sleep"]
    duration: Duration


Action = Annotated[
    RolloutRestart | Scale | DeletePods | Taint | Cordon | Load | Sleep,
    Field(discriminator="type"),
]


class Manifest(Strict):
    patches: list[Patch] = []
    # Objects the fault changes only indirectly (e.g. a controller rescales a
    # Deployment because its policy was patched). Snapshotted after the
    # patches' targets and restored after them on cleanup.
    snapshot: list[ObjectRef] = []
    # New objects; each gets the fault label and is deleted on cleanup.
    create: list[dict[str, Any]] = []
    actions: list[Action] = []

    @field_validator("create")
    @classmethod
    def _namespaced(cls, objs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for o in objs:
            if not o.get("kind") or not (o.get("metadata") or {}).get("name"):
                raise ValueError("created objects need kind and metadata.name")
        return objs

    @model_validator(mode="after")
    def _not_empty(self) -> Manifest:
        if not (self.patches or self.create or self.actions):
            raise ValueError("a manifest must change something")
        return self


# ---------- library.yaml ----------

class AlertSpec(Strict):
    """The alert the fault must produce: the investigation's input."""

    name: str
    # Labels the alert must carry (subset match), e.g. {namespace: inference}.
    match: dict[str, str] = {}
    # Captured once pending or firing for this long, not after the rule's
    # `for` (15m for most default rules): its labels are final by then.
    min_active: Duration = "60s"
    timeout: Duration = "10m"


class GroundTruth(Strict):
    root_cause: str
    signals: list[str] = Field(min_length=1)
    required_evidence: list[str] = Field(min_length=1)


class Fault(Strict):
    id: str = Field(pattern=r"^[a-z0-9-]+-[0-9]{3}$")
    fault_class: FaultClass = Field(alias="class")
    difficulty: Difficulty
    # What the injection does, for humans and the judge; never shown to the agent.
    description: str
    inject: str
    alert: AlertSpec
    ground_truth: GroundTruth
    # Added after the agent was tuned and never used to tune it: reported apart from the rest.
    held_out: bool = False
    # The first agent version changed because of this held-out fault: from that version
    # on it is no longer unseen, and Stage 3 reports it apart from the unseen ones.
    tuned_from: str | None = None

    @property
    def negative(self) -> bool:
        return self.fault_class == "benign"

    def manifest(self) -> Manifest:
        return load_manifest(FAULTS_DIR / self.inject)

    @model_validator(mode="after")
    def _manifest_path(self) -> Fault:
        if self.inject != f"manifests/{self.id}.yaml":
            raise ValueError(f"inject must be manifests/{self.id}.yaml")
        return self


class Library(Strict):
    faults: list[Fault]

    @model_validator(mode="after")
    def _unique(self) -> Library:
        ids = [f.id for f in self.faults]
        dupes = {i for i in ids if ids.count(i) > 1}
        if dupes:
            raise ValueError(f"duplicate fault ids: {sorted(dupes)}")
        return self

    def get(self, fault_id: str) -> Fault:
        for f in self.faults:
            if f.id == fault_id:
                return f
        raise KeyError(f"no fault {fault_id!r}; see `python -m faults list`")


def load_manifest(path: Path) -> Manifest:
    return Manifest.model_validate(yaml.safe_load(path.read_text()) or {})


def load_library(path: Path = LIBRARY) -> Library:
    return Library.model_validate(yaml.safe_load(path.read_text()))

"""Agent settings, read from AGENT_* environment variables."""

from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

CsvList = Annotated[list[str], NoDecode]


class AgentSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AGENT_", extra="ignore")

    # Namespaces the tools may read: the closed enum in every tool schema.
    # The agent's own namespace is left out on purpose (it must not
    # investigate itself, and its logs would contain its own prompts).
    namespaces: CsvList = ["inference", "monitoring", "scaler-controller-system", "kube-system"]

    prometheus_url: str = "http://monitoring-kube-prometheus-prometheus.monitoring.svc:9090"

    # Unset: in-cluster config (the pod's ServiceAccount). Set: a kubeconfig
    # context, for running on the laptop against kind.
    kube_context: str | None = None
    # Run as another identity via Kubernetes impersonation, e.g.
    # system:serviceaccount:incident-agent:incident-agent. Lets laptop runs
    # (evals, debugging) use the agent's read-only RBAC instead of the
    # kubeconfig's admin rights.
    kube_impersonate: str | None = None

    # Per-request timeout for the Kubernetes and Prometheus APIs.
    request_timeout_s: float = Field(10.0, gt=0)

    # The model. Any OpenAI-compatible chat completions endpoint: llama.cpp or
    # vLLM (self-hosted), or a hosted API. No default: which model drives the
    # agent is a decision, not something to fall back to silently.
    llm_base_url: str | None = None  # e.g. http://127.0.0.1:8080/v1
    llm_model: str | None = None
    llm_api_key: SecretStr | None = None
    llm_timeout_s: float = Field(120.0, gt=0)

    # baseline: Stage 3's naive agent (only the turn cap). robust: Stage 4's
    # retries, caps and duplicate-call handling (agent/loop.py Limits.robust).
    policy: Literal["baseline", "robust"] = "robust"
    max_steps: int = Field(15, ge=1, le=50)
    max_output_tokens: int = Field(1500, ge=100, le=8000)
    # The model's prices, for $/run and the cost cap (enforced only when both are set).
    llm_usd_per_mtok_in: float | None = Field(None, ge=0)
    llm_usd_per_mtok_out: float | None = Field(None, ge=0)
    max_cost_usd: float = Field(0.50, gt=0)

    @field_validator("namespaces", mode="before")
    @classmethod
    def _split_csv(cls, v: object) -> object:
        if isinstance(v, str):
            return [part.strip() for part in v.split(",") if part.strip()]
        return v


def limits_from(settings: AgentSettings):
    """The run limits these settings describe (the worker and evals both use this)."""
    from agent.loop import Limits

    common = {"max_steps": settings.max_steps, "max_output_tokens": settings.max_output_tokens,
              "usd_per_mtok_in": settings.llm_usd_per_mtok_in, "usd_per_mtok_out": settings.llm_usd_per_mtok_out}
    if settings.policy == "baseline":
        return Limits(**common)
    return Limits.robust(max_cost_usd=settings.max_cost_usd, **common)

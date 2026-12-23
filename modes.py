"""Setup modes (Open, Custom, Developer, Regulated) and locked policy enforcement.

One codebase: every protection is a setting, and a mode is a preset of settings.
Open, Custom, and Developer restrict nothing permanently. Regulated locks
administrative controls and isolates its workspace.
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from config import DATA_DIR


class SetupMode(str, Enum):
    OPEN = "open"
    CUSTOM = "custom"
    DEVELOPER = "developer"
    REGULATED = "regulated"


MODE_DESCRIPTIONS: dict[SetupMode, tuple[str, str]] = {
    SetupMode.OPEN: (
        "Open (Default)",
        "Free, local-first assistant with sensible defaults. Any model, optional cloud/tools, "
        "approval before risky actions (you can turn it off), and zero sign-up.",
    ),
    SetupMode.CUSTOM: (
        "Custom",
        "Expose every model, tool, trust, and sandbox setting in the UI and config file "
        "to tailor BuddyAI exactly to your workflow.",
    ),
    SetupMode.DEVELOPER: (
        "Developer",
        "Local OpenAI-compatible API (localhost + token), CLI, per-step traces, dry-run mocks, "
        "hot-swap testing, and pack export.",
    ),
    SetupMode.REGULATED: (
        "Regulated (Clinics / Defense)",
        "Admin-locked controls: offline only (no cloud/outbound network), allowlisted non-Chinese "
        "models, evidence-linked output, named sign-off, hash-chained audit trail, isolated workspace.",
    ),
}


@dataclass(frozen=True)
class AllowlistedModel:
    model_id: str
    publisher: str
    country_of_origin: str
    license: str
    sha256: str


# Default non-Chinese model families for defense / regulated allowlists (verify SHA-256 per install).
REGULATED_DEFAULT_ALLOWLIST: tuple[AllowlistedModel, ...] = (
    AllowlistedModel("gpt-oss:20b", "OpenAI", "US", "Apache-2.0", "verify-on-install"),
    AllowlistedModel("gemma3:4b", "Google", "US", "Gemma-Terms", "verify-on-install"),
    AllowlistedModel("nemotron-mini:4b", "NVIDIA", "US", "NVIDIA-Open-Model", "verify-on-install"),
    AllowlistedModel("granite3.2:2b", "IBM", "US", "Apache-2.0", "verify-on-install"),
)

FORBIDDEN_REGULATED_FAMILIES = ("deepseek",)


@dataclass
class ModePolicy:
    mode: SetupMode = SetupMode.OPEN
    models_policy: str = "any"                # "any" | "hot_swap" | "admin_allowlist"
    network_cloud_allowed: bool = True
    plugins_policy: str = "any"               # "any" | "any_unsigned_local" | "signed_tested_only"
    approval_mode: str = "on_adjustable"      # "on_adjustable" | "per_tool" | "mockable" | "named_signoff_locked"
    earned_trust_enabled: bool = True
    earned_trust_adjustable: bool = True
    audit_trail_mode: str = "optional"        # "optional" | "full_traces" | "required"
    sandboxing_enforced: bool = False
    sandbox_adjustable: bool = True
    require_evidence_links: bool = False
    allow_auto_downloads: bool = True
    locked_by_admin: bool = False

    def is_model_allowed(self, model_id: str, allowlist: list[str] | None = None) -> tuple[bool, str]:
        low = (model_id or "").strip().lower()
        if self.mode == SetupMode.REGULATED:
            if any(bad in low for bad in FORBIDDEN_REGULATED_FAMILIES):
                return False, f"Model '{model_id}' is blocked in Regulated mode."
            allowed = set(allowlist or [m.model_id for m in REGULATED_DEFAULT_ALLOWLIST])
            bare = low.removesuffix(":latest")
            if not any(a.lower().removesuffix(":latest") == bare for a in allowed):
                return False, f"Model '{model_id}' is not on the Regulated admin allowlist."
        return True, ""


def preset_for(mode: SetupMode) -> ModePolicy:
    if mode == SetupMode.CUSTOM:
        return ModePolicy(
            mode=SetupMode.CUSTOM,
            models_policy="any",
            network_cloud_allowed=True,
            plugins_policy="any",
            approval_mode="per_tool",
            earned_trust_enabled=True,
            earned_trust_adjustable=True,
            audit_trail_mode="optional",
            sandboxing_enforced=False,
            sandbox_adjustable=True,
        )
    if mode == SetupMode.DEVELOPER:
        return ModePolicy(
            mode=SetupMode.DEVELOPER,
            models_policy="hot_swap",
            network_cloud_allowed=True,
            plugins_policy="any_unsigned_local",
            approval_mode="mockable",
            earned_trust_enabled=True,
            earned_trust_adjustable=True,
            audit_trail_mode="full_traces",
            sandboxing_enforced=False,
            sandbox_adjustable=True,
        )
    if mode == SetupMode.REGULATED:
        return ModePolicy(
            mode=SetupMode.REGULATED,
            models_policy="admin_allowlist",
            network_cloud_allowed=False,
            plugins_policy="signed_tested_only",
            approval_mode="named_signoff_locked",
            earned_trust_enabled=False,
            earned_trust_adjustable=False,
            audit_trail_mode="required",
            sandboxing_enforced=True,
            sandbox_adjustable=False,
            require_evidence_links=True,
            allow_auto_downloads=False,
            locked_by_admin=True,
        )
    return ModePolicy(mode=SetupMode.OPEN)


MODE_FILE = DATA_DIR / "mode_config.json"


class ModeManager:
    """Persists active mode, enforces Regulated locks, and isolates Regulated workspaces."""

    def __init__(self, config_path: Path = MODE_FILE, data_root: Path = DATA_DIR) -> None:
        self.config_path = config_path
        self.data_root = data_root
        self.load_error = ""          # why the saved mode could not be read; the network stays off until it is fixed
        self._state = self._load()

    def _load(self) -> dict[str, Any]:
        try:
            if self.config_path.is_file():
                data = json.loads(self.config_path.read_text(encoding="utf-8"))
                SetupMode(str(data.get("mode", SetupMode.OPEN.value)).lower())
                return data
        except Exception as e:
            # Falling back to Open here would silently unlock a Regulated PC.
            self.load_error = (f"The saved setup mode could not be read ({type(e).__name__}), so Buddy stays offline. "
                               "Choose a setup mode again in Settings.")
        return {
            "mode": SetupMode.OPEN.value,
            "setup_wizard_done": False,
            "warned_protections": [],
            "custom_overrides": {},
            "admin_allowlist": [m.model_id for m in REGULATED_DEFAULT_ALLOWLIST],
        }

    def _save(self) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state, indent=2), encoding="utf-8")
        os.replace(tmp, self.config_path)      # an interrupted write must not leave half a policy behind

    def chosen_regulated(self) -> bool:
        """Regulated by the saved choice or environment, leaving out what an administrator policy adds."""
        return SetupMode.REGULATED.value in (self._state.get("mode"), (os.environ.get("JARVIS_MODE") or "").lower())

    @property
    def mode(self) -> SetupMode:
        import net_policy

        saved = self._state.get("mode", SetupMode.OPEN.value)
        # An environment variable may choose a mode, but never lift a Regulated lock.
        if SetupMode.REGULATED.value in (saved, net_policy.current().mode):
            return SetupMode.REGULATED
        raw = net_policy.current().mode or os.environ.get("JARVIS_MODE") or saved
        try:
            return SetupMode(str(raw).lower())
        except ValueError:
            return SetupMode.OPEN

    def wizard_done(self) -> bool:
        return bool(self._state.get("setup_wizard_done", False))

    def mark_wizard_done(self) -> None:
        self._state["setup_wizard_done"] = True
        self._save()

    def workspace_dir(self, mode: SetupMode | None = None) -> Path:
        """Regulated mode uses a completely separate workspace; nothing crosses over."""
        m = mode or self.mode
        if m == SetupMode.REGULATED:
            p = self.data_root / "workspaces" / "regulated"
        else:
            p = self.data_root / "workspaces" / "standard"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def policy(self) -> ModePolicy:
        pol = preset_for(self.mode)
        if self.mode in (SetupMode.OPEN, SetupMode.CUSTOM, SetupMode.DEVELOPER):
            overrides = self._state.get("custom_overrides") or {}
            for k, v in overrides.items():
                if hasattr(pol, k) and k not in ("mode", "locked_by_admin"):
                    setattr(pol, k, v)
        return pol

    def set_mode(self, new_mode: SetupMode, *, admin_authorized: bool = False) -> tuple[bool, str]:
        if self.mode == SetupMode.REGULATED and new_mode != SetupMode.REGULATED and not admin_authorized:
            return False, "Regulated mode is locked by an administrator. Admin authorization is required to leave."
        import net_policy

        required = net_policy.current().mode
        if required and new_mode.value != required:
            return False, f"Your administrator requires {required} mode on this PC."
        self._state["mode"] = new_mode.value
        self._state["setup_wizard_done"] = True
        if new_mode == SetupMode.REGULATED:
            self._state["custom_overrides"] = {}
        self._save()
        self.load_error = ""
        self.workspace_dir(new_mode)
        if self is globals().get("mode_manager"):
            net_policy.reload()
        return True, f"Switched to {MODE_DESCRIPTIONS[new_mode][0]} mode."

    def set_protection_override(self, key: str, value: Any) -> tuple[bool, str]:
        """Allow Open/Custom/Developer users to adjust protections (warn once); block in Regulated."""
        pol = self.policy()
        if pol.locked_by_admin:
            return False, f"Setting '{key}' is locked in Regulated mode and cannot be weakened."
        if not hasattr(pol, key):
            return False, f"Unknown setting: {key}"
        overrides = dict(self._state.get("custom_overrides") or {})
        overrides[key] = value
        self._state["custom_overrides"] = overrides
        warned = list(self._state.get("warned_protections") or [])
        warning = ""
        if key not in warned and value in (False, "off", "disabled"):
            warned.append(key)
            self._state["warned_protections"] = warned
            warning = (
                f"Heads up: turning off '{key}' reduces automatic safety checks. "
                "BuddyAI will respect your choice."
            )
        self._save()
        return True, warning or f"Updated '{key}'."

    def can_export_user_data(self) -> tuple[bool, str]:
        if self.mode == SetupMode.REGULATED:
            return False, "Standard user export is blocked in Regulated mode so regulated data never leaks out."
        return True, ""

    def summary(self) -> dict[str, Any]:
        pol = self.policy()
        return {
            "mode": self.mode.value,
            "label": MODE_DESCRIPTIONS[self.mode][0],
            "workspace": str(self.workspace_dir()),
            "policy": asdict(pol),
        }


mode_manager = ModeManager()

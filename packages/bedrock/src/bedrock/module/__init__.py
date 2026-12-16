"""Public Bedrock module runtime API."""

from __future__ import annotations

from .check import DependencyCheckResult, DependencyViolation, ViolationRule, check_dependencies
from .entities import AppConfig, ModuleLifecycleState, ModuleManifest
from .exc import (
    AppRegistryNotReady,
    DuplicateModuleError,
    InvalidManifestError,
    InvalidModuleCallableError,
    ModuleAsyncRequiredError,
    ModuleDependencyError,
    ModuleFailure,
    ModuleLifecycleError,
    ModuleStartupRollbackError,
)
from .manifest import build_app_config, load_bootstrap, load_manifest, load_models
from .registry import ModuleRegistry, apps

__all__ = [
    "AppConfig",
    "AppRegistryNotReady",
    "DependencyCheckResult",
    "DependencyViolation",
    "DuplicateModuleError",
    "InvalidManifestError",
    "InvalidModuleCallableError",
    "ModuleAsyncRequiredError",
    "ModuleDependencyError",
    "ModuleFailure",
    "ModuleLifecycleError",
    "ModuleLifecycleState",
    "ModuleManifest",
    "ModuleRegistry",
    "ModuleStartupRollbackError",
    "ViolationRule",
    "apps",
    "build_app_config",
    "check_dependencies",
    "load_bootstrap",
    "load_manifest",
    "load_models",
]

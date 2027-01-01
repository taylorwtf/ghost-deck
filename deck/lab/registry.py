"""Declarative governance registry for all Ghost Deck experimental lab packages.

Every subpackage under ``deck/lab/`` MUST be registered here with:
- Its package name under ``deck/lab/<package>/``
- Its runtime directory slug under ``/data/local/lab/<runtime_slug>/``
- Its opt-in environment variable (or ``None`` for manual CLI-only packages)
- Its package-level default runtime directory attribute name
- Its graduation gate module and evaluator entry point (``evaluate_all_gates``)

Guardrails:
- OFFLINE-FIRST: Python 3 standard library only; zero external dependencies.
- ZERO-MOCK: Registry metadata never synthesizes telemetry or pass verdicts.
"""

from __future__ import annotations

import dataclasses
import importlib
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple, Union

try:
    from deck.lab.runtime import lab_runtime_dir
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.abspath(__file__))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from runtime import lab_runtime_dir  # type: ignore

LAB_ROOT = Path(__file__).resolve().parent
_REPO_ROOT = LAB_ROOT.parent.parent


def _ensure_repo_root_on_sys_path() -> None:
    repo_str = str(_REPO_ROOT)
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)


@dataclasses.dataclass(frozen=True)
class LabPackageSpec:
    """Governance metadata for a single experimental package under ``deck/lab/``."""

    package: str
    runtime_slug: str
    opt_in_env: Optional[str]
    default_out_dir_attr: str
    gates_module: str
    gates_entrypoint: str = "evaluate_all_gates"

    @property
    def package_module(self) -> str:
        return f"deck.lab.{self.package}"

    @property
    def package_dir(self) -> Path:
        return LAB_ROOT / self.package

    @property
    def gates_file(self) -> Path:
        return self.package_dir / "gates.py"

    def resolve_runtime_dir(
        self,
        *,
        runtime_root: Optional[Union[str, Path]] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> Path:
        """Resolve this package's runtime directory under ``runtime_root`` or default."""
        if runtime_root is not None:
            return Path(runtime_root) / self.runtime_slug
        return lab_runtime_dir(self.runtime_slug, create=False, env=env)

    def resolve_default_out_dir(self) -> Path:
        """Import the package and return its declared default runtime output path."""
        _ensure_repo_root_on_sys_path()
        mod = importlib.import_module(self.package_module)
        raw = getattr(mod, self.default_out_dir_attr)
        return Path(raw)

    def load_gates_module(self) -> Any:
        """Import and return this package's ``gates.py`` module."""
        _ensure_repo_root_on_sys_path()
        return importlib.import_module(self.gates_module)

    def get_gates_evaluator(self) -> Callable[..., Dict[str, Any]]:
        """Return the callable ``evaluate_all_gates`` entry point."""
        mod = self.load_gates_module()
        fn = getattr(mod, self.gates_entrypoint)
        if not callable(fn):
            raise TypeError(
                f"{self.gates_module}.{self.gates_entrypoint} is not callable"
            )
        return fn

    def evaluate_gates(
        self,
        out_dir: Optional[Union[str, Path]] = None,
        *,
        runtime_root: Optional[Union[str, Path]] = None,
    ) -> Dict[str, Any]:
        """Evaluate graduation gates for this package."""
        evaluator = self.get_gates_evaluator()
        if out_dir is not None:
            target_dir = Path(out_dir)
        elif runtime_root is not None:
            target_dir = self.resolve_runtime_dir(runtime_root=runtime_root)
        else:
            target_dir = self.resolve_default_out_dir()
        return evaluator(target_dir)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "package": self.package,
            "runtime_slug": self.runtime_slug,
            "opt_in_env": self.opt_in_env,
            "default_out_dir_attr": self.default_out_dir_attr,
            "gates_module": self.gates_module,
            "gates_entrypoint": self.gates_entrypoint,
        }


LAB_PACKAGE_REGISTRY: Tuple[LabPackageSpec, ...] = (
    LabPackageSpec(
        package="chronometer",
        runtime_slug="chronometer",
        opt_in_env="DECK_LAB_CHRONOMETER",
        default_out_dir_attr="DEFAULT_OUT_DIR",
        gates_module="deck.lab.chronometer.gates",
    ),
    LabPackageSpec(
        package="gnss_probe",
        runtime_slug="gnss_probe",
        opt_in_env="DECK_LAB_GNSS_PROBE",
        default_out_dir_attr="DEFAULT_OUT_DIR",
        gates_module="deck.lab.gnss_probe.gates",
    ),
    LabPackageSpec(
        package="kernel_tier1",
        runtime_slug="kernel_tier1",
        opt_in_env="DECK_LAB_KERNEL_TIER1",
        default_out_dir_attr="DEFAULT_OUT_DIR",
        gates_module="deck.lab.kernel_tier1.gates",
    ),
    LabPackageSpec(
        package="mainline_probe",
        runtime_slug="mainline_probe",
        opt_in_env="DECK_LAB_MAINLINE_PROBE",
        default_out_dir_attr="DEFAULT_OUT_DIR",
        gates_module="deck.lab.mainline_probe.gates",
    ),
    LabPackageSpec(
        package="modem_ctrl_probe",
        runtime_slug="modem_ctrl_probe",
        opt_in_env="DECK_LAB_MODEM_PROBE",
        default_out_dir_attr="DEFAULT_OUT_DIR",
        gates_module="deck.lab.modem_ctrl_probe.gates",
    ),
    LabPackageSpec(
        package="net_mesh_probe",
        runtime_slug="net_mesh_probe",
        opt_in_env="DECK_LAB_NET_MESH_PROBE",
        default_out_dir_attr="DEFAULT_RUNTIME_DIR",
        gates_module="deck.lab.net_mesh_probe.gates",
    ),
    LabPackageSpec(
        package="optical_probe",
        runtime_slug="optical_probe",
        opt_in_env="DECK_LAB_OPTICAL_PROBE",
        default_out_dir_attr="DEFAULT_RUNTIME_DIR",
        gates_module="deck.lab.optical_probe.gates",
    ),
    LabPackageSpec(
        package="power_profile",
        runtime_slug="power_profile",
        opt_in_env="DECK_LAB_POWER_PROFILE",
        default_out_dir_attr="DEFAULT_OUT_DIR",
        gates_module="deck.lab.power_profile.gates",
    ),
    LabPackageSpec(
        package="rfmap",
        runtime_slug="rfmap",
        opt_in_env="DECK_LAB_RFMAP",
        default_out_dir_attr="DEFAULT_OUT_DIR",
        gates_module="deck.lab.rfmap.gates",
    ),
    LabPackageSpec(
        package="rtl_sdr",
        runtime_slug="rtl_sdr",
        opt_in_env=None,
        default_out_dir_attr="DEFAULT_OUT_DIR",
        gates_module="deck.lab.rtl_sdr.gates",
    ),
    LabPackageSpec(
        package="sensor_probe",
        runtime_slug="sensor_probe",
        opt_in_env=None,
        default_out_dir_attr="DEFAULT_LAB_DIR",
        gates_module="deck.lab.sensor_probe.gates",
    ),
    LabPackageSpec(
        package="ultrasonic_modem",
        runtime_slug="ultrasonic_modem",
        opt_in_env="DECK_LAB_ULTRASONIC_MODEM",
        default_out_dir_attr="DEFAULT_OUT_DIR",
        gates_module="deck.lab.ultrasonic_modem.gates",
    ),
    LabPackageSpec(
        package="vault_sentinel",
        runtime_slug="vault_sentinel",
        opt_in_env="DECK_LAB_VAULT_SENTINEL",
        default_out_dir_attr="DEFAULT_OUT_DIR",
        gates_module="deck.lab.vault_sentinel.gates",
    ),
)

LAB_PACKAGES_BY_NAME: Dict[str, LabPackageSpec] = {
    spec.package: spec for spec in LAB_PACKAGE_REGISTRY
}


def discover_lab_packages(lab_root: Path = LAB_ROOT) -> Tuple[str, ...]:
    """Return sorted subpackage names discovered under ``deck/lab/``."""
    return tuple(
        sorted(
            entry.name
            for entry in lab_root.iterdir()
            if entry.is_dir()
            and not entry.name.startswith("_")
            and (entry / "__init__.py").is_file()
        )
    )


def get_package_spec(package: str) -> LabPackageSpec:
    """Return the registered ``LabPackageSpec`` for ``package`` or raise ``KeyError``."""
    if package not in LAB_PACKAGES_BY_NAME:
        raise KeyError(
            f"Unknown lab package {package!r}; registered: "
            f"{', '.join(sorted(LAB_PACKAGES_BY_NAME))}"
        )
    return LAB_PACKAGES_BY_NAME[package]


def iter_lab_packages() -> Tuple[LabPackageSpec, ...]:
    """Return all registered lab package specifications in canonical order."""
    return LAB_PACKAGE_REGISTRY


__all__ = [
    "LAB_PACKAGES_BY_NAME",
    "LAB_PACKAGE_REGISTRY",
    "LAB_ROOT",
    "LabPackageSpec",
    "discover_lab_packages",
    "get_package_spec",
    "iter_lab_packages",
]

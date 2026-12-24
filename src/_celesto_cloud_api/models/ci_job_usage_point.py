from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, BinaryIO, TextIO, TYPE_CHECKING, Generator

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from typing import cast


T = TypeVar("T", bound="CIJobUsagePoint")


@_attrs_define
class CIJobUsagePoint:
    """
    Attributes:
        observed_at (str):
        cpu_percent (float | None):
        memory_used_mb (int | None):
    """

    observed_at: str
    cpu_percent: float | None
    memory_used_mb: int | None
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        observed_at = self.observed_at

        cpu_percent: float | None
        cpu_percent = self.cpu_percent

        memory_used_mb: int | None
        memory_used_mb = self.memory_used_mb

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "observed_at": observed_at,
                "cpu_percent": cpu_percent,
                "memory_used_mb": memory_used_mb,
            }
        )

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        d = dict(src_dict)
        observed_at = d.pop("observed_at")

        def _parse_cpu_percent(data: object) -> float | None:
            if data is None:
                return data
            return cast(float | None, data)

        cpu_percent = _parse_cpu_percent(d.pop("cpu_percent"))

        def _parse_memory_used_mb(data: object) -> int | None:
            if data is None:
                return data
            return cast(int | None, data)

        memory_used_mb = _parse_memory_used_mb(d.pop("memory_used_mb"))

        ci_job_usage_point = cls(
            observed_at=observed_at,
            cpu_percent=cpu_percent,
            memory_used_mb=memory_used_mb,
        )

        ci_job_usage_point.additional_properties = d
        return ci_job_usage_point

    @property
    def additional_keys(self) -> list[str]:
        return list(self.additional_properties.keys())

    def __getitem__(self, key: str) -> Any:
        return self.additional_properties[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self.additional_properties[key] = value

    def __delitem__(self, key: str) -> None:
        del self.additional_properties[key]

    def __contains__(self, key: str) -> bool:
        return key in self.additional_properties

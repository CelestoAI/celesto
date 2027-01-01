from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, BinaryIO, TextIO, TYPE_CHECKING, Generator

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from ..types import UNSET, Unset
from typing import cast
from typing import Literal, cast

if TYPE_CHECKING:
    from ..models.usage_range_error_response_errors_type_0_item import (
        UsageRangeErrorResponseErrorsType0Item,
    )


T = TypeVar("T", bound="UsageRangeErrorResponse")


@_attrs_define
class UsageRangeErrorResponse:
    """A refused ``/usage/spend`` or ``/usage/ci`` request, as the app's exception handlers send it.

    A range the service refuses (``to`` before ``from``, or more than 92 days)
    has a sentence in ``detail`` and no ``errors``. A ``from`` or ``to`` that
    is not a date has ``detail`` "Validation error" and per-field ``errors``.
    FastAPI's default 422 schema (a list in ``detail``) matches neither.

        Attributes:
            detail (str):
            status_code (Literal[422]):
            errors (list[UsageRangeErrorResponseErrorsType0Item] | None | Unset):
    """

    detail: str
    status_code: Literal[422]
    errors: list[UsageRangeErrorResponseErrorsType0Item] | None | Unset = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        from ..models.usage_range_error_response_errors_type_0_item import (
            UsageRangeErrorResponseErrorsType0Item,
        )  # noqa: PLC0415

        detail = self.detail

        status_code = self.status_code

        errors: list[dict[str, Any]] | None | Unset
        if isinstance(self.errors, Unset):
            errors = UNSET
        elif isinstance(self.errors, list):
            errors = []
            for errors_type_0_item_data in self.errors:
                errors_type_0_item = errors_type_0_item_data.to_dict()
                errors.append(errors_type_0_item)

        else:
            errors = self.errors

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "detail": detail,
                "status_code": status_code,
            }
        )
        if errors is not UNSET:
            field_dict["errors"] = errors

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.usage_range_error_response_errors_type_0_item import (
            UsageRangeErrorResponseErrorsType0Item,
        )  # noqa: PLC0415

        d = dict(src_dict)
        detail = d.pop("detail")

        status_code = cast(Literal[422], d.pop("status_code"))
        if status_code != 422:
            raise ValueError(f"status_code must match const 422, got '{status_code}'")

        def _parse_errors(
            data: object,
        ) -> list[UsageRangeErrorResponseErrorsType0Item] | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, list):
                    raise TypeError()
                errors_type_0 = []
                _errors_type_0 = data
                for errors_type_0_item_data in _errors_type_0:
                    errors_type_0_item = (
                        UsageRangeErrorResponseErrorsType0Item.from_dict(
                            errors_type_0_item_data
                        )
                    )

                    errors_type_0.append(errors_type_0_item)

                return errors_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(
                list[UsageRangeErrorResponseErrorsType0Item] | None | Unset, data
            )

        errors = _parse_errors(d.pop("errors", UNSET))

        usage_range_error_response = cls(
            detail=detail,
            status_code=status_code,
            errors=errors,
        )

        usage_range_error_response.additional_properties = d
        return usage_range_error_response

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

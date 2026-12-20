"""Read-only workspace billing commands."""

from typing import Literal

from celesto.billing import Billing
from celesto.cli.output import emit_error, emit_success, render_error
from celesto.exceptions import CloudAPIError, CloudOperationError


def run(action: Literal["balance", "rates", "auto-topup"], *, json_output: bool) -> int:
    command = f"billing.{action}"
    try:
        if action == "rates":
            rates = Billing.rates()
            if json_output:
                return emit_success(command, {"rates": [r.model_dump(mode="json") for r in rates]})
            print("Size              USD/hour")
            for rate in rates:
                print(f"{rate.id:<16}  {rate.hourly_rate_usd}")
        elif action == "balance":
            balance = Billing.balance()
            if json_output:
                return emit_success(command, balance.model_dump(mode="json"))
            amount = balance.prepaid_credit_remaining_usd
            credit = f"${amount}" if balance.available and amount is not None else "unavailable"
            print(f"Prepaid credit: {credit} ({balance.state})")
            print("Includes recorded usage. Future runtime and retries are not reserved.")
        else:
            settings = Billing.auto_topup()
            if json_output:
                return emit_success(command, settings.model_dump(mode="json"))
            print("Auto top-up:", "on" if settings.enabled else "off")
            if settings.paused_reason:
                print(f"Paused: {settings.paused_reason}")
            print(f"Add ${settings.amount_usd} below ${settings.threshold_usd}")
            print(
                f"Automatic purchases this month (UTC): ${settings.month_charged_usd}"
                f" of ${settings.monthly_limit_usd}. Manual purchases are excluded."
            )
            if settings.monthly_limit_reached:
                print("The next automatic purchase would exceed the monthly limit.")
        return 0
    except (CloudAPIError, CloudOperationError, ValueError) as exc:
        if isinstance(exc, ValueError):
            code = "not_logged_in"
            message = "Your Celesto login is missing or invalid. Run 'celesto auth login'."
        else:
            code = exc.code
            message = str(exc)
            if isinstance(exc, CloudAPIError) and (
                exc.status_code == 401 or code == "api_key_endpoint_not_allowed"
            ):
                message += (
                    " Set CELESTO_API_KEY to the dashboard's default key or unset it"
                    " and run 'celesto auth login'."
                )
        if json_output:
            return emit_error(command, code, message)
        render_error(message)
        return 1

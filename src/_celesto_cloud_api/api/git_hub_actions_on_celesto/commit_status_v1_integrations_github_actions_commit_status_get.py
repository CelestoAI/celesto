from http import HTTPStatus
from typing import Any, cast
from urllib.parse import quote

import httpx

from ...client import AuthenticatedClient, Client
from ...types import Response, UNSET
from ... import errors

from ...models.commit_status_v1_integrations_github_actions_commit_status_get_response_commit_status_v1_integrations_github_actions_commit_status_get import (
    CommitStatusV1IntegrationsGithubActionsCommitStatusGetResponseCommitStatusV1IntegrationsGithubActionsCommitStatusGet,
)
from ...models.http_validation_error import HTTPValidationError
from ...types import UNSET, Unset
from typing import cast


def _get_kwargs(
    *,
    repository: str,
    sha: None | str | Unset = UNSET,
    pull_request: int | None | Unset = UNSET,
    target: None | str | Unset = UNSET,
    branch: None | str | Unset = UNSET,
    x_current_organization: str | Unset = UNSET,
) -> dict[str, Any]:
    headers: dict[str, Any] = {}
    if not isinstance(x_current_organization, Unset):
        headers["x-current-organization"] = x_current_organization

    params: dict[str, Any] = {}

    params["repository"] = repository

    json_sha: None | str | Unset
    if isinstance(sha, Unset):
        json_sha = UNSET
    else:
        json_sha = sha
    params["sha"] = json_sha

    json_pull_request: int | None | Unset
    if isinstance(pull_request, Unset):
        json_pull_request = UNSET
    else:
        json_pull_request = pull_request
    params["pull_request"] = json_pull_request

    json_target: None | str | Unset
    if isinstance(target, Unset):
        json_target = UNSET
    else:
        json_target = target
    params["target"] = json_target

    json_branch: None | str | Unset
    if isinstance(branch, Unset):
        json_branch = UNSET
    else:
        json_branch = branch
    params["branch"] = json_branch

    params = {k: v for k, v in params.items() if v is not UNSET and v is not None}

    _kwargs: dict[str, Any] = {
        "method": "get",
        "url": "/v1/integrations/github/actions/commit-status",
        "params": params,
    }

    _kwargs["headers"] = headers
    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> (
    CommitStatusV1IntegrationsGithubActionsCommitStatusGetResponseCommitStatusV1IntegrationsGithubActionsCommitStatusGet
    | HTTPValidationError
    | None
):
    if response.status_code == 200:
        response_200 = CommitStatusV1IntegrationsGithubActionsCommitStatusGetResponseCommitStatusV1IntegrationsGithubActionsCommitStatusGet.from_dict(
            response.json()
        )

        return response_200

    if response.status_code == 422:
        response_422 = HTTPValidationError.from_dict(response.json())

        return response_422

    if client.raise_on_unexpected_status:
        raise errors.UnexpectedStatus(response.status_code, response.content)
    else:
        return None


def _build_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> Response[
    CommitStatusV1IntegrationsGithubActionsCommitStatusGetResponseCommitStatusV1IntegrationsGithubActionsCommitStatusGet
    | HTTPValidationError
]:
    return Response(
        status_code=HTTPStatus(response.status_code),
        content=response.content,
        headers=response.headers,
        parsed=_parse_response(client=client, response=response),
    )


def sync_detailed(
    *,
    client: AuthenticatedClient | Client,
    repository: str,
    sha: None | str | Unset = UNSET,
    pull_request: int | None | Unset = UNSET,
    target: None | str | Unset = UNSET,
    branch: None | str | Unset = UNSET,
    x_current_organization: str | Unset = UNSET,
) -> Response[
    CommitStatusV1IntegrationsGithubActionsCommitStatusGetResponseCommitStatusV1IntegrationsGithubActionsCommitStatusGet
    | HTTPValidationError
]:
    """Commit Status

     Whether the required checks passed for one exact commit, read from GitHub.

    `verdict` is passed, failed, pending, no_run, permission_denied or
    indeterminate. It describes CI only, never a deployment.

    Args:
        repository (str): The repository, as OWNER/REPO.
        sha (None | str | Unset): The full 40-character commit SHA to check.
        pull_request (int | None | Unset): Instead of sha: a pull request number, resolved to one
            commit by target.
        target (None | str | Unset): With pull_request: head (its current head commit) or merged
            (the commit its merge created).
        branch (None | str | Unset): Branch whose required checks apply. Defaults to the pull
            request's base or the default branch.
        x_current_organization (str | Unset): Current organization ID

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[CommitStatusV1IntegrationsGithubActionsCommitStatusGetResponseCommitStatusV1IntegrationsGithubActionsCommitStatusGet | HTTPValidationError]
    """

    kwargs = _get_kwargs(
        repository=repository,
        sha=sha,
        pull_request=pull_request,
        target=target,
        branch=branch,
        x_current_organization=x_current_organization,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    *,
    client: AuthenticatedClient | Client,
    repository: str,
    sha: None | str | Unset = UNSET,
    pull_request: int | None | Unset = UNSET,
    target: None | str | Unset = UNSET,
    branch: None | str | Unset = UNSET,
    x_current_organization: str | Unset = UNSET,
) -> (
    CommitStatusV1IntegrationsGithubActionsCommitStatusGetResponseCommitStatusV1IntegrationsGithubActionsCommitStatusGet
    | HTTPValidationError
    | None
):
    """Commit Status

     Whether the required checks passed for one exact commit, read from GitHub.

    `verdict` is passed, failed, pending, no_run, permission_denied or
    indeterminate. It describes CI only, never a deployment.

    Args:
        repository (str): The repository, as OWNER/REPO.
        sha (None | str | Unset): The full 40-character commit SHA to check.
        pull_request (int | None | Unset): Instead of sha: a pull request number, resolved to one
            commit by target.
        target (None | str | Unset): With pull_request: head (its current head commit) or merged
            (the commit its merge created).
        branch (None | str | Unset): Branch whose required checks apply. Defaults to the pull
            request's base or the default branch.
        x_current_organization (str | Unset): Current organization ID

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        CommitStatusV1IntegrationsGithubActionsCommitStatusGetResponseCommitStatusV1IntegrationsGithubActionsCommitStatusGet | HTTPValidationError
    """

    return sync_detailed(
        client=client,
        repository=repository,
        sha=sha,
        pull_request=pull_request,
        target=target,
        branch=branch,
        x_current_organization=x_current_organization,
    ).parsed


async def asyncio_detailed(
    *,
    client: AuthenticatedClient | Client,
    repository: str,
    sha: None | str | Unset = UNSET,
    pull_request: int | None | Unset = UNSET,
    target: None | str | Unset = UNSET,
    branch: None | str | Unset = UNSET,
    x_current_organization: str | Unset = UNSET,
) -> Response[
    CommitStatusV1IntegrationsGithubActionsCommitStatusGetResponseCommitStatusV1IntegrationsGithubActionsCommitStatusGet
    | HTTPValidationError
]:
    """Commit Status

     Whether the required checks passed for one exact commit, read from GitHub.

    `verdict` is passed, failed, pending, no_run, permission_denied or
    indeterminate. It describes CI only, never a deployment.

    Args:
        repository (str): The repository, as OWNER/REPO.
        sha (None | str | Unset): The full 40-character commit SHA to check.
        pull_request (int | None | Unset): Instead of sha: a pull request number, resolved to one
            commit by target.
        target (None | str | Unset): With pull_request: head (its current head commit) or merged
            (the commit its merge created).
        branch (None | str | Unset): Branch whose required checks apply. Defaults to the pull
            request's base or the default branch.
        x_current_organization (str | Unset): Current organization ID

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[CommitStatusV1IntegrationsGithubActionsCommitStatusGetResponseCommitStatusV1IntegrationsGithubActionsCommitStatusGet | HTTPValidationError]
    """

    kwargs = _get_kwargs(
        repository=repository,
        sha=sha,
        pull_request=pull_request,
        target=target,
        branch=branch,
        x_current_organization=x_current_organization,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    *,
    client: AuthenticatedClient | Client,
    repository: str,
    sha: None | str | Unset = UNSET,
    pull_request: int | None | Unset = UNSET,
    target: None | str | Unset = UNSET,
    branch: None | str | Unset = UNSET,
    x_current_organization: str | Unset = UNSET,
) -> (
    CommitStatusV1IntegrationsGithubActionsCommitStatusGetResponseCommitStatusV1IntegrationsGithubActionsCommitStatusGet
    | HTTPValidationError
    | None
):
    """Commit Status

     Whether the required checks passed for one exact commit, read from GitHub.

    `verdict` is passed, failed, pending, no_run, permission_denied or
    indeterminate. It describes CI only, never a deployment.

    Args:
        repository (str): The repository, as OWNER/REPO.
        sha (None | str | Unset): The full 40-character commit SHA to check.
        pull_request (int | None | Unset): Instead of sha: a pull request number, resolved to one
            commit by target.
        target (None | str | Unset): With pull_request: head (its current head commit) or merged
            (the commit its merge created).
        branch (None | str | Unset): Branch whose required checks apply. Defaults to the pull
            request's base or the default branch.
        x_current_organization (str | Unset): Current organization ID

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        CommitStatusV1IntegrationsGithubActionsCommitStatusGetResponseCommitStatusV1IntegrationsGithubActionsCommitStatusGet | HTTPValidationError
    """

    return (
        await asyncio_detailed(
            client=client,
            repository=repository,
            sha=sha,
            pull_request=pull_request,
            target=target,
            branch=branch,
            x_current_organization=x_current_organization,
        )
    ).parsed

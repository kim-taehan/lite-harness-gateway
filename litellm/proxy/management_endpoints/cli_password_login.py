"""
CLI login with a LiteLLM username and password.

An air-gapped proxy often has no SSO provider, so ``litellm-proxy login`` would have nowhere to send
the browser. Instead ``/sso/key/generate`` serves a password form, and a correct password completes
the same CLI flow an SSO callback would: the browser then confirms the verification code exactly as
after SSO. Set ``CLI_SSO_PASSWORD_LOGIN`` to use the form even when SSO is configured.

This lives outside ``ui_sso.py`` so an upstream sync only has to merge the few lines that call it.
"""

import os
import secrets
from collections.abc import Mapping
from html import escape
from typing import Final, cast

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from litellm._logging import verbose_proxy_logger
from litellm.caching.dual_cache import DualCache
from litellm.proxy._types import CommonProxyErrors, LiteLLM_UserTable, ProxyException
from litellm.proxy.management_endpoints.sso.saml_sso import SAMLAuthHandler
from litellm.proxy.management_endpoints.ui_sso import (
    _cli_sso_session_teams,  # pyright: ignore[reportPrivateUsage]  # the CLI SSO flow helpers are shared with ui_sso
    _get_cli_sso_flow_or_raise,  # pyright: ignore[reportPrivateUsage,reportUnknownVariableType]  # shared CLI SSO flow helper; upstream types the flow as a bare dict
    _hash_cli_sso_secret,  # pyright: ignore[reportPrivateUsage]  # the CLI SSO flow helpers are shared with ui_sso
    _render_cli_sso_verification_page,  # pyright: ignore[reportPrivateUsage]  # the CLI SSO flow helpers are shared with ui_sso
    _set_cli_sso_flow,  # pyright: ignore[reportPrivateUsage,reportUnknownVariableType]  # shared CLI SSO flow helper; upstream types the flow as a bare dict
    fetch_cli_sso_team_details,
)
from litellm.proxy.utils import get_custom_url
from litellm.repositories.user_repository import UserRepository
from litellm.secret_managers.main import get_secret_bool

router: Final = APIRouter()

_SSO_CLIENT_ID_ENV_VARS: Final = ("MICROSOFT_CLIENT_ID", "GOOGLE_CLIENT_ID", "GENERIC_CLIENT_ID")


def _sso_configured() -> bool:
    from litellm.proxy.proxy_server import (
        user_custom_ui_sso_sign_in_handler,  # pyright: ignore[reportAny]  # proxy_server sets this global from config untyped
    )

    return (
        any(os.getenv(name) is not None for name in _SSO_CLIENT_ID_ENV_VARS)
        or SAMLAuthHandler.is_saml_configured()
        or user_custom_ui_sso_sign_in_handler is not None
    )


def cli_password_login_enabled() -> bool:
    """CLI logins fall back to LiteLLM username/password when no SSO provider is configured,
    or always when CLI_SSO_PASSWORD_LOGIN is set."""
    return get_secret_bool("CLI_SSO_PASSWORD_LOGIN") is True or not _sso_configured()


def _password_login_url(request: Request, login_id: str | None) -> str:
    return get_custom_url(request_base_url=str(request.base_url), route=f"sso/cli/password/{login_id}")


def cli_password_login_page(request: Request, login_id: str | None) -> HTMLResponse | None:
    """The password form for a CLI login, or ``None`` when the login should go to the SSO provider."""
    if not cli_password_login_enabled():
        return None
    return HTMLResponse(
        content=_render_password_login_page(action_url=_password_login_url(request, login_id)),
        status_code=200,
    )


def _render_password_login_page(action_url: str, error: str | None = None) -> str:
    error_html: Final = f'<p class="error">{escape(error)}</p>' if error else ""
    return f"""
    <!doctype html>
    <html>
      <head>
        <title>LiteLLM CLI Login</title>
        <style>
          body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
            margin: 0;
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            background: #f8fafc;
            color: #0f172a;
          }}
          main {{
            width: min(420px, calc(100vw - 32px));
            background: #ffffff;
            border: 1px solid #e2e8f0;
            border-radius: 8px;
            padding: 28px;
            box-shadow: 0 12px 32px rgba(15, 23, 42, 0.08);
          }}
          h1 {{ font-size: 22px; margin: 0 0 12px; }}
          p {{ line-height: 1.5; margin: 0 0 18px; color: #334155; }}
          p.error {{ color: #b91c1c; }}
          label {{ display: block; font-weight: 600; margin: 12px 0 8px; }}
          input {{
            box-sizing: border-box;
            width: 100%;
            padding: 12px;
            border: 1px solid #cbd5e1;
            border-radius: 6px;
            font-size: 16px;
          }}
          button {{
            margin-top: 16px;
            width: 100%;
            padding: 12px;
            border: 0;
            border-radius: 6px;
            background: #0f172a;
            color: #ffffff;
            font-weight: 600;
            cursor: pointer;
          }}
        </style>
      </head>
      <body>
        <main>
          <h1>Sign in to LiteLLM</h1>
          <p>Sign in with your LiteLLM account to finish this CLI login.</p>{error_html}
          <form method="post" action="{escape(action_url, quote=True)}">
            <label for="username">Email</label>
            <input id="username" name="username" type="email" autocomplete="username" required autofocus />
            <label for="password">Password</label>
            <input id="password" name="password" type="password" autocomplete="current-password" required />
            <button type="submit">Continue</button>
          </form>
        </main>
      </body>
    </html>
    """


def _complete_cli_flow(
    request: Request,
    login_id: str,
    flow: Mapping[str, object],
    session_data: Mapping[str, object],
    cache: DualCache,
) -> HTMLResponse:
    """Marks the CLI flow signed in and asks the browser for the verification code, the same steps
    ``ui_sso`` takes after an SSO callback."""
    browser_complete_token: Final = secrets.token_urlsafe(32)
    _set_cli_sso_flow(
        login_id=login_id,
        cache=cache,
        flow={
            **flow,
            "session_data": dict(session_data),
            "sso_complete": True,
            "browser_complete_token_hash": _hash_cli_sso_secret(browser_complete_token),
        },
    )
    verbose_proxy_logger.info(
        "Stored CLI password login session for user: %s, teams: %s",
        session_data.get("user_id"),
        session_data.get("teams"),
    )
    return HTMLResponse(
        content=_render_cli_sso_verification_page(
            verify_url=get_custom_url(request_base_url=str(request.base_url), route=f"sso/cli/complete/{login_id}"),
            browser_complete_token=browser_complete_token,
        ),
        status_code=200,
    )


@router.post("/sso/cli/password/{login_id}", tags=["experimental"], include_in_schema=False)
async def cli_sso_password_login(request: Request, login_id: str) -> HTMLResponse:
    from litellm.proxy import proxy_server
    from litellm.proxy.auth.login_throttle import LoginThrottle
    from litellm.proxy.auth.login_utils import authenticate_user
    from litellm.proxy.proxy_server import cli_sso_session_cache, master_key, prisma_client, redis_usage_cache

    settings: Final = cast(Mapping[str, object], proxy_server.general_settings)
    flow: Final = cast(dict[str, object], _get_cli_sso_flow_or_raise(login_id=login_id, cache=cli_sso_session_cache))
    if prisma_client is None:
        raise HTTPException(status_code=500, detail=CommonProxyErrors.db_not_connected_error.value)

    action_url: Final = _password_login_url(request, login_id)
    form: Final = await request.form()
    try:
        login_result: Final = await authenticate_user(
            username=str(form.get("username") or ""),
            password=str(form.get("password") or ""),
            master_key=master_key,
            prisma_client=prisma_client,
            throttle=LoginThrottle.from_request(request, settings, redis_usage_cache),
            general_settings=settings,
        )
    except ProxyException as exc:
        return HTMLResponse(
            content=_render_password_login_page(action_url=action_url, error=exc.message),
            status_code=int(exc.code),
            headers=exc.headers,
        )
    if login_result.password_reset_required:
        return HTMLResponse(
            content=_render_password_login_page(
                action_url=action_url,
                error="This password must be changed before it can be used. Change it in the Admin UI, then sign in again.",
            ),
            status_code=403,
        )

    user_row: Final = cast(
        LiteLLM_UserTable | None,
        await UserRepository(prisma_client).table.find_unique(where={"user_id": login_result.user_id}),
    )
    teams: Final = user_row.teams if user_row is not None else []
    team_details: Final = await fetch_cli_sso_team_details(prisma_client=prisma_client, teams=teams)
    if team_details is None:
        raise HTTPException(
            status_code=500,
            detail="Could not resolve team model grants for this login. Please try again",
        )
    return _complete_cli_flow(
        request=request,
        login_id=login_id,
        flow=flow,
        session_data={
            "user_id": login_result.user_id,
            "user_role": login_result.user_role,
            "models": cast(list[str], user_row.models) if user_row is not None else [],
            "user_email": login_result.user_email,
            "teams": _cli_sso_session_teams(team_details),
            "team_details": [detail.model_dump() for detail in team_details],
            "attribution_metadata": None,
        },
        cache=cli_sso_session_cache,
    )

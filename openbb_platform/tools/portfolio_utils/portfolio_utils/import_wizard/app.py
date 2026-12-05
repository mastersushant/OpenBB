"""FastAPI service for the document import wizard (#1488).

Run: ``uvicorn portfolio_utils.import_wizard.app:app --port 6140``.

Configuration (environment):

* ``IMPORT_WIZARD_EVIDENCE_DIR``  evidence store root (required; the compose
  service bind-mounts ``/mnt/data2/openbb-evidence`` at ``/evidence``).
* ``IMPORT_WIZARD_PUBLISH_TARGET`` ``sandbox`` (default: SQLite in
  ``staging/``) or ``mysql`` (live; also needs
  ``IMPORT_WIZARD_MYSQL_DATABASE`` and the DB_* settings).
* ``IMPORT_WIZARD_MAX_BYTES``     upload size limit (default 10 MiB).
* ``IMPORT_WIZARD_TOKEN_FILE`` / ``IMPORT_WIZARD_TOKEN``  bearer token. Every
  route except ``/health``, ``/widgets.json`` and ``/apps.json`` requires
  ``Authorization: Bearer <token>``; with no token configured they answer
  503 (fail closed).
* ``IMPORT_WIZARD_ALLOWED_ORIGINS`` CORS origins (comma separated).

Besides the wizard's own widgets, the app serves two advisor widgets over the
accepted Fidelity history (#1495): ``GET /advisor/income/monthly``
(``pm_pf_income``) and ``GET /advisor/equity_comp/vesting``
(``adv_plan_vesting``), plus their ``/options/owners`` and
``/options/accounts`` choices. They sit behind the same token gate, as do
the tax widgets (#1506): ``GET /pm/tax/gains_budget`` (``pm_tx_kpis``) and
``GET /pm/tax/harvest_candidates`` (``pm_tx_tlh``), previews only, and the
tax-year widgets (#1505): ``GET /advisor/tax/{status,compare,missing,
brackets,payments,contributions}`` (``adv_tax_*``), a rough estimate that is
not tax or filing advice. Goals and
projections (#1504): ``GET /advisor/goals``, ``/advisor/goal_progress``,
``/advisor/retirement_projection``, ``/pm/goal_fan``, ``/pm/goal_success``.

No access log, and the app logs ids, states, counts and hashes only.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import logging
import os
from datetime import date
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse

from portfolio_utils.pm.rebalance import ConfigError as PMConfigError
from portfolio_utils.pm.widgets import render as pm_render

from . import (
    IMPORTER_VERSION,
    advisor_accounts,
    advisor_reads,
    networth,
    tax_estimate,
    tax_lots,
)
from .cli_api import register as register_cli_api
from .config_widgets import readout
from .evidence_widgets import build_router as build_evidence_router
from .importers import FACT_TABLES
from .intake_routes import register as register_intake
from .publish import SqlTarget, mysql_target, sandbox_target
from .report_routes import register as register_reports
from .service import UploadRequest, Wizard, WizardError
from .store import EvidenceStore, StoreError, check_upload_id
from .validate import Limits
from .widgets import (
    apps_manifest,
    duplicate_rows,
    history_rows,
    preview_rows,
    quarantine_rows,
    render_wizard,
    widgets_manifest,
)

LOG = logging.getLogger("portfolio_utils.import_wizard")

TOKEN_ENV = "IMPORT_WIZARD_TOKEN"  # noqa: S105  # nosec B105 - env var name
TOKEN_FILE_ENV = "IMPORT_WIZARD_TOKEN_FILE"  # noqa: S105  # nosec B105
OPEN_PATHS = frozenset({"/health", "/widgets.json", "/apps.json"})


def configured_token() -> str:
    """Return the bearer token (file wins, read per request), or ``""``."""
    path = os.environ.get(TOKEN_FILE_ENV, "").strip()
    if path:
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            LOG.warning("%s is set but the file cannot be read", TOKEN_FILE_ENV)
            return ""
    return os.environ.get(TOKEN_ENV, "").strip()


def build_target(root: Path) -> SqlTarget:
    """Return the publish target (sandbox unless the owner switched it)."""
    kind = os.environ.get("IMPORT_WIZARD_PUBLISH_TARGET", "sandbox").strip().lower()
    if kind == "mysql":
        return mysql_target(os.environ.get("IMPORT_WIZARD_MYSQL_DATABASE", "").strip())
    if kind != "sandbox":
        raise RuntimeError("IMPORT_WIZARD_PUBLISH_TARGET must be sandbox or mysql")
    path = os.environ.get("IMPORT_WIZARD_SANDBOX_DB", "").strip() or str(
        root / "staging" / "sandbox-publish.sqlite"
    )
    return sandbox_target(path)


def register_goal_routes(api: FastAPI, get_wizard: Any) -> None:
    """Goals, funding and projections (#1504, AC-13); projections, not advice."""

    def goal_view(view: str, request: Request) -> Any:
        params = {k: v for k, v in request.query_params.items() if isinstance(v, str)}
        try:
            return pm_render(get_wizard().target, view, params)
        except ValueError as exc:
            raise HTTPException(422, {"message": str(exc)}) from exc

    @api.get("/advisor/goals")
    def advisor_goals(request: Request) -> Any:
        """Goals, funding and projections (#1504, AC-13); not advice."""
        return goal_view("goals", request)

    @api.get("/advisor/goal_progress")
    def advisor_goal_progress(request: Request) -> Any:
        """Funded % per goal (#1504, AC-13)."""
        return goal_view("goal_progress", request)

    @api.get("/advisor/retirement_projection")
    def advisor_retirement_projection(request: Request) -> Any:
        """Retirement goal P10/P50/P90 fan (#1504, AC-13); not advice."""
        return goal_view("retirement_projection", request)


def create_app(wizard: Wizard | None = None) -> FastAPI:
    """Build the app (tests pass their own wizard)."""
    app = FastAPI(
        title="Import wizard", docs_url=None, redoc_url=None, openapi_url=None
    )
    origins = [
        o.strip()
        for o in os.environ.get("IMPORT_WIZARD_ALLOWED_ORIGINS", "").split(",")
        if o.strip()
    ]
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type"],
        )
    state: dict[str, Any] = {"wizard": wizard}

    @app.exception_handler(HTTPException)
    async def http_error(_request: Request, exc: HTTPException) -> JSONResponse:
        # Workspace forms show ``message`` in their toast.
        detail = exc.detail
        message = detail.get("message") if isinstance(detail, dict) else str(detail)
        return JSONResponse({"message": message, "detail": detail}, exc.status_code)

    def get_wizard() -> Wizard:
        if state["wizard"] is None:
            root = os.environ.get("IMPORT_WIZARD_EVIDENCE_DIR", "").strip()
            if not root:
                raise HTTPException(503, "evidence store is not configured")
            limits = Limits(
                max_bytes=int(
                    os.environ.get("IMPORT_WIZARD_MAX_BYTES", str(10 * 1024 * 1024))
                )
            )
            store = EvidenceStore(root)
            store.ensure()
            state["wizard"] = Wizard(store, build_target(Path(root)), limits)
        return state["wizard"]

    @app.middleware("http")
    async def token_gate(request: Request, call_next):  # type: ignore[no-untyped-def]
        if request.method == "OPTIONS" or request.url.path in OPEN_PATHS:
            return await call_next(request)
        expected = configured_token()
        if not expected:
            return JSONResponse({"detail": "import wizard token not configured"}, 503)
        scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            supplied.strip().encode(), expected.encode()
        ):
            return JSONResponse({"detail": "authorized connection required"}, 403)
        return await call_next(request)

    @app.get("/health")
    def health() -> dict[str, Any]:
        try:
            wiz = get_wizard()
            ready = wiz.store.ready()
            target = wiz.target.name.split(":", 1)[0]
        except (HTTPException, OSError, RuntimeError):
            ready, target = False, "unconfigured"
        body = {
            "status": "ok" if ready else "degraded",
            "evidence_store": ready,
            "publish_target": target,
            "importer_version": IMPORTER_VERSION,
            "token_gate": bool(configured_token()),
        }
        if not ready:
            raise HTTPException(503, body)
        return body

    @app.get("/widgets.json")
    def widgets_json() -> JSONResponse:
        return JSONResponse(widgets_manifest())

    @app.get("/apps.json")
    def apps_json() -> JSONResponse:
        return JSONResponse(apps_manifest())

    def selected_state(upload_id: str) -> dict[str, Any] | None:
        wiz = get_wizard()
        upload_id = (upload_id or "").strip() or wiz.latest_pending()
        if not upload_id:
            states = wiz.store.list_states()
            return states[0] if states else None
        try:
            return wiz.store.load_state(check_upload_id(upload_id))
        except StoreError:
            return None

    @app.get("/options/uploads")
    def upload_options() -> list[dict[str, str]]:
        out = [{"label": "Newest waiting for review", "value": ""}]
        for s in get_wizard().store.list_states()[:50]:
            out.append(
                {
                    "label": f'{s["upload_id"]} · {s["institution"]} {s["doc_type"]} · {s["state"]}',
                    "value": s["upload_id"],
                }
            )
        return out

    @app.get("/w/wizard", response_class=HTMLResponse)
    def wizard_widget(upload_id: str = "") -> HTMLResponse:
        wiz = get_wizard()
        return HTMLResponse(
            render_wizard(wiz.store.list_states(), selected_state(upload_id))
        )

    @app.get("/w/preview")
    def preview_widget(upload_id: str = "") -> list[dict[str, Any]]:
        return preview_rows(selected_state(upload_id))

    app.include_router(build_evidence_router(lambda: get_wizard().store))

    @app.get("/w/history")
    def history_widget() -> list[dict[str, Any]]:
        return history_rows(get_wizard().store.list_receipts())

    def account_context(
        snapshot_date: str, as_of: str, account: str
    ) -> tuple[Wizard, advisor_accounts.Snapshot, str]:
        wiz = get_wizard()
        day = advisor_accounts.parse_as_of(snapshot_date or as_of)
        scope = (account or "").strip()[:100]
        return wiz, advisor_accounts.load_snapshot(wiz.target, day, scope), scope

    def recon_rows(wiz: Wizard, day: Any, scope: str) -> list[dict[str, Any]] | None:
        if not wiz.store.ready():
            return None
        return advisor_accounts.reconciliation_rows(
            wiz.target, wiz.store.list_receipts(), scope, day
        )

    @app.get("/options/accounts")
    def account_options() -> list[dict[str, str]]:
        """Register labels (#1492), then masked labels of imported data (#1495)."""
        target = get_wizard().target
        snap = advisor_accounts.load_snapshot(target, advisor_accounts.parse_as_of(""))
        labels = [a.label for a in snap.register]
        try:
            labels += [o["value"] for o in advisor_reads.account_options(target)[1:]]
        except Exception as exc:  # pylint: disable=broad-except
            LOG.warning("account options unavailable: %s", type(exc).__name__)
        return [{"label": "All accounts", "value": ""}] + [
            {"label": label, "value": label} for label in dict.fromkeys(labels)
        ]

    @app.get("/advisor/accounts/health")
    def accounts_health(
        snapshot_date: str = "", as_of: str = "", account: str = ""
    ) -> list[dict[str, Any]]:
        wiz, snap, scope = account_context(snapshot_date, as_of, account)
        rows = recon_rows(wiz, snap.as_of, scope)
        return advisor_accounts.health_cards(
            snap, None if rows is None else advisor_accounts.break_count(rows)
        )

    @app.get("/advisor/accounts/coverage")
    def accounts_coverage(
        snapshot_date: str = "", as_of: str = "", account: str = ""
    ) -> str:
        return advisor_accounts.coverage_markdown(
            account_context(snapshot_date, as_of, account)[1]
        )

    @app.get("/advisor/accounts/reconciliation")
    def accounts_reconciliation(
        snapshot_date: str = "", as_of: str = "", account: str = ""
    ) -> list[dict[str, Any]]:
        wiz, snap, scope = account_context(snapshot_date, as_of, account)
        rows = recon_rows(wiz, snap.as_of, scope)
        if rows is None:
            raise HTTPException(503, "evidence store is not ready")
        return rows

    @app.get("/advisor/accounts/refresh_log")
    def accounts_refresh_log(account: str = "") -> list[dict[str, Any]]:
        return advisor_accounts.refresh_log_rows(
            get_wizard().store, (account or "").strip()[:100]
        )

    @app.get("/advisor/networth/kpis")
    def networth_kpis(
        as_of: str = "", household_id: str = "", account_scope: str = "all"
    ) -> list[dict[str, Any]]:
        """Net worth, liquid cash, invested, liabilities, savings rate (#1496)."""
        day = advisor_accounts.parse_as_of(as_of)
        try:
            result = networth.compute(
                get_wizard().target, day, household_id[:64], account_scope
            )
        except ValueError as exc:
            raise HTTPException(422, {"message": str(exc)}) from exc
        return networth.kpi_cards(result)

    @app.get("/advisor/networth/history")
    def networth_history(
        as_of: str = "",
        household_id: str = "",
        account_scope: str = "all",
        months: int = 12,
    ) -> dict[str, Any]:
        """Month-end net worth for the last ``months`` months (#1496)."""
        day = advisor_accounts.parse_as_of(as_of)
        try:
            results = networth.history(
                get_wizard().target, day, months, household_id[:64], account_scope
            )
        except ValueError as exc:
            raise HTTPException(422, {"message": str(exc)}) from exc
        return networth.history_figure(results)

    @app.get("/w/quarantine")
    def quarantine_widget() -> list[dict[str, Any]]:
        return quarantine_rows(get_wizard().store.list_quarantine())

    @app.get("/pm/config/{view}")
    def config_view(view: str, request: Request) -> Any:
        """Owner configuration readouts (#1493); the version in force at as_of."""
        params = {k: v for k, v in request.query_params.items() if isinstance(v, str)}
        try:
            return readout(get_wizard().target, view, params)
        except KeyError as exc:
            raise HTTPException(404, {"message": "unknown view"}) from exc
        except ValueError as exc:
            raise HTTPException(422, {"message": str(exc)}) from exc

    @app.get("/pm/{view}")
    def pm_view(view: str, request: Request) -> Any:
        """Bucket rollup views (#1500, AC-09) over positions and owner config."""
        params = {k: v for k, v in request.query_params.items() if isinstance(v, str)}
        try:
            return pm_render(get_wizard().target, view, params)
        except KeyError as exc:
            raise HTTPException(404, {"message": "unknown view"}) from exc
        except PMConfigError as exc:
            # A bad owner input (e.g. a non-numeric tax_input): fail closed.
            raise HTTPException(503, {"message": str(exc)}) from exc
        except ValueError as exc:
            raise HTTPException(422, {"message": str(exc)}) from exc

    @app.get("/advisor/target_drift")
    def target_drift_view(request: Request) -> Any:
        """Household asset-class mix vs the owner's targets (#1501, AC-10)."""
        params = {k: v for k, v in request.query_params.items() if isinstance(v, str)}
        try:
            return pm_render(get_wizard().target, "target_drift", params)
        except ValueError as exc:
            raise HTTPException(422, {"message": str(exc)}) from exc

    register_goal_routes(app, get_wizard)

    @app.get("/w/duplicates")
    def duplicates_widget() -> list[dict[str, Any]]:
        return duplicate_rows(get_wizard().store.list_states())

    # -- Advisor widgets over the accepted Fidelity history (#1495) ---------
    def read_target() -> SqlTarget:
        return get_wizard().target

    @app.get("/options/owners")
    def owners_options() -> list[dict[str, str]]:
        """Owners of uploads and receipts (#1498) and of imported data (#1495)."""
        store = get_wizard().store
        owners = {s.get("owner", "") for s in store.list_states()}
        owners |= {r.get("owner", "") for r in store.list_receipts()}
        try:
            owners |= {o["value"] for o in advisor_reads.owner_options(read_target())}
        except Exception as exc:  # pylint: disable=broad-except
            LOG.warning("owner options unavailable: %s", type(exc).__name__)
        return [{"label": "All owners", "value": ""}] + [
            {"label": o, "value": o} for o in sorted(owners - {""})
        ]

    @app.get("/advisor/income/monthly")
    def income_monthly(
        owner: str = "",
        account: str = "",
        snapshot_date: str = "",
        group_by: str = "",
    ) -> dict[str, Any]:
        return advisor_reads.income_monthly(
            read_target(),
            owner=owner.strip(),
            account=account.strip(),
            as_of=advisor_reads.parse_as_of(snapshot_date),
            group_by=group_by.strip(),
        )

    @app.get("/advisor/equity_comp/vesting")
    def equity_vesting(
        owner: str = "", account: str = "", snapshot_date: str = ""
    ) -> list[dict[str, Any]]:
        return advisor_reads.vesting_schedule(
            read_target(),
            owner=owner.strip(),
            account=account.strip(),
            as_of=advisor_reads.parse_as_of(snapshot_date),
        )

    # -- Tax lots and harvesting (#1506, AC-15); preview only ----------------
    def tax_params(
        owner: str, account: str, snapshot_date: str, household_id: str
    ) -> dict[str, Any]:
        return {
            "owner": owner.strip(),
            "account": account.strip(),
            "as_of": advisor_reads.parse_as_of(snapshot_date),
            "household": household_id.strip(),
        }

    @app.get("/pm/tax/gains_budget")
    def tax_gains_budget(
        owner: str = "",
        account: str = "",
        snapshot_date: str = "",
        household_id: str = "",
    ) -> list[dict[str, Any]]:
        return tax_lots.gains_budget(
            read_target(), **tax_params(owner, account, snapshot_date, household_id)
        )

    @app.get("/pm/tax/harvest_candidates")
    def tax_harvest_candidates(
        owner: str = "",
        account: str = "",
        snapshot_date: str = "",
        household_id: str = "",
        group_by: str = "",
    ) -> list[dict[str, Any]]:
        return tax_lots.harvest_candidates(
            read_target(),
            **tax_params(owner, account, snapshot_date, household_id),
            group_by=group_by.strip(),
        )

    register_intake(app, get_wizard)
    # -- Tax year status, estimate and contributions (#1505, AC-14) ---------
    def tax_year_route(name: str) -> None:
        fn = getattr(tax_estimate, name)

        def handler(
            owner: str = "",
            account: str = "",
            snapshot_date: str = "",
            household_id: str = "",
        ) -> list[dict[str, Any]]:
            return fn(
                read_target(),
                **tax_params(owner, account, snapshot_date, household_id),
            )

        app.add_api_route(
            f"/advisor/tax/{name}", handler, methods=["GET"], name=f"tax_{name}"
        )

    for route in tax_estimate.ROUTES:
        tax_year_route(route)
    register_reports(app, get_wizard)
    register_cli_api(app, get_wizard)

    async def json_body(request: Request, limit: int) -> dict[str, Any]:
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            raise HTTPException(413, {"message": "upload larger than the limit"})
        raw = await request.body()
        if len(raw) > limit:
            raise HTTPException(413, {"message": "upload larger than the limit"})
        try:
            body = json.loads(raw or b"{}")
        except ValueError as exc:
            raise HTTPException(400, {"message": "invalid JSON"}) from exc
        if not isinstance(body, dict):
            raise HTTPException(400, {"message": "invalid JSON"})
        return body

    @app.post("/upload")
    async def upload(request: Request, background: BackgroundTasks) -> dict[str, str]:
        wiz = get_wizard()
        body = await json_body(request, wiz.limits.max_bytes * 4 // 3 + 65536)
        institution, _, doc_type = str(body.get("document") or "").partition(":")
        file_field = body.get("file")
        try:
            meta = json.loads(file_field) if isinstance(file_field, str) else file_field
            if not isinstance(meta, dict) or not meta.get("data"):
                raise ValueError("no file")
            data = base64.b64decode(str(meta["data"]), validate=True)
            as_of = _parse_date(body.get("as_of"))
            req = UploadRequest(
                institution=institution,
                doc_type=doc_type,
                filename=str(meta.get("name") or ""),
                data=data,
                owner=str(body.get("owner") or ""),
                account_label=str(body.get("account_label") or ""),
                as_of=as_of,
            )
            upload_id = wiz.submit(req)
        except (ValueError, binascii.Error, WizardError) as exc:
            message = (
                str(exc) if isinstance(exc, WizardError) else "choose a file to upload"
            )
            raise HTTPException(422, {"message": message}) from exc
        background.add_task(wiz.process, upload_id)
        return {
            "message": f"{upload_id} queued: validating now",
            "upload_id": upload_id,
        }

    @app.post("/decide")
    async def decide(request: Request) -> dict[str, str]:
        wiz = get_wizard()
        body = await json_body(request, 65536)
        params = (
            body.get("widget_params")
            if isinstance(body.get("widget_params"), dict)
            else {}
        )
        upload_id = str(params.get("upload_id") or body.get("upload_id") or "").strip()
        upload_id = upload_id or wiz.latest_pending()
        if not upload_id:
            raise HTTPException(409, {"message": "nothing is waiting for review"})
        try:
            if body.get("accept") and not body.get("reject"):
                receipt = wiz.accept(upload_id)
                tables = receipt.get("tables", {})
                published = sum(
                    tables.get(t, {}).get("inserted", 0) for t in FACT_TABLES
                )
                return {
                    "message": f"{upload_id} accepted: {published} rows published "
                    f"to {receipt.get('target', '?')}; receipt written"
                }
            if body.get("reject") and not body.get("accept"):
                wiz.reject(upload_id)
                return {"message": f"{upload_id} rejected and quarantined"}
        except (WizardError, StoreError) as exc:
            raise HTTPException(409, {"message": str(exc)}) from exc
        raise HTTPException(422, {"message": "choose accept or reject"})

    return app


def _parse_date(value: Any) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError as exc:
        raise WizardError("as-of date is not a date") from exc


app = create_app()

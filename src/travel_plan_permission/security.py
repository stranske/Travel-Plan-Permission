"""Security model definitions for travel plan permissions."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from threading import RLock
from types import MappingProxyType
from typing import Any
from uuid import uuid4

from . import audit as _audit
from .models import ExceptionApprovalLevel


class Permission(StrEnum):
    """Supported permissions for API endpoints."""

    VIEW = "view"
    CREATE = "create"
    APPROVE = "approve"
    EXPORT = "export"
    CONFIGURE = "configure"


class RoleName(StrEnum):
    """Defined roles within the travel system."""

    TRAVELER = "traveler"
    APPROVER = "approver"
    FINANCE_ADMIN = "finance_admin"
    POLICY_ADMIN = "policy_admin"
    SYSTEM_ADMIN = "system_admin"


@dataclass(frozen=True)
class Role:
    """Role definition including its permissions."""

    name: RoleName
    permissions: set[Permission]

    def can(self, permission: Permission) -> bool:
        """Return whether the role grants a permission."""

        return permission in self.permissions


DEFAULT_ROLES: dict[RoleName, Role] = {
    RoleName.TRAVELER: Role(
        name=RoleName.TRAVELER, permissions={Permission.VIEW, Permission.CREATE}
    ),
    RoleName.APPROVER: Role(
        name=RoleName.APPROVER,
        permissions={Permission.VIEW, Permission.APPROVE},
    ),
    RoleName.FINANCE_ADMIN: Role(
        name=RoleName.FINANCE_ADMIN,
        permissions={
            Permission.VIEW,
            Permission.APPROVE,
            Permission.EXPORT,
        },
    ),
    RoleName.POLICY_ADMIN: Role(
        name=RoleName.POLICY_ADMIN,
        permissions={
            Permission.VIEW,
            Permission.CONFIGURE,
        },
    ),
    RoleName.SYSTEM_ADMIN: Role(
        name=RoleName.SYSTEM_ADMIN,
        permissions=set(Permission),
    ),
}

PLANNER_POLICY_SNAPSHOT_ENDPOINT = "GET /api/planner/policy-snapshot"
PLANNER_PROPOSAL_SUBMISSION_ENDPOINT = "POST /api/planner/proposals"
PLANNER_EXECUTION_STATUS_ENDPOINT = (
    "GET /api/planner/proposals/:proposal_id/executions/:execution_id"
)
PLANNER_EVALUATION_RESULT_ENDPOINT = "GET /api/planner/executions/:execution_id/evaluation-result"


# Paths here are the route templates ``create_app()`` registers in
# ``http_service``. Permission checks must not name paths that never mount.
# Colon placeholders such as ``:execution_id`` stay on the planner response
# constants above; they are not registered route templates.
API_ENDPOINT_PERMISSIONS: dict[str, Permission] = {
    "GET /api/planner/intake-requirements": Permission.VIEW,
    PLANNER_POLICY_SNAPSHOT_ENDPOINT: Permission.VIEW,
    PLANNER_PROPOSAL_SUBMISSION_ENDPOINT: Permission.CREATE,
    "GET /api/planner/proposals/{proposal_id}/executions/{execution_id}": Permission.VIEW,
    "GET /api/planner/executions/{execution_id}/evaluation-result": Permission.VIEW,
    "POST /api/planner/portal-handoffs": Permission.CREATE,
    "GET /api/planner/portal-handoffs/{handoff_id}": Permission.VIEW,
    "POST /api/planner/portal-handoffs/{handoff_id}/browser-session": Permission.VIEW,
    "POST /portal/expenses/review": Permission.CREATE,
    "GET /portal/review/{draft_id}": Permission.VIEW,
    "POST /portal/review/{draft_id}/submit": Permission.CREATE,
    "GET /portal/review/{draft_id}/edit": Permission.CREATE,
    "POST /portal/review/{draft_id}/edit": Permission.CREATE,
    "POST /portal/review/{draft_id}/exceptions": Permission.CREATE,
    "GET /portal/review/{draft_id}/artifacts/{artifact_name}": Permission.VIEW,
    "GET /portal/expenses/{draft_id}": Permission.VIEW,
    "GET /portal/expenses/{draft_id}/artifacts/{artifact_name}": Permission.EXPORT,
    "GET /portal/manager/reviews": Permission.VIEW,
    "GET /portal/manager/reviews/{review_id}": Permission.VIEW,
    "POST /portal/manager/reviews/{review_id}/decision": Permission.APPROVE,
    "GET /portal/admin": Permission.CONFIGURE,
    "POST /portal/admin/exceptions/{draft_id}/{exception_index}/decision": Permission.APPROVE,
}

# Kept for the security-model writeup. ``SecurityModel`` does not consult this
# map, and ``create_app()`` does not register these paths.
PLANNED_ENDPOINT_PERMISSIONS: dict[str, Permission] = {
    "GET /api/itineraries": Permission.VIEW,
    "POST /api/itineraries": Permission.CREATE,
    "GET /api/itineraries/:id": Permission.VIEW,
    "POST /api/approvals/:id/decision": Permission.APPROVE,
    "POST /api/approvals/delegate": Permission.APPROVE,
    "POST /api/exports/expenses": Permission.EXPORT,
    "GET /api/exports/audit": Permission.EXPORT,
    "POST /api/policy/version": Permission.CONFIGURE,
    "POST /api/policy/rules": Permission.CONFIGURE,
    "POST /api/admin/roles": Permission.CONFIGURE,
    "POST /api/admin/sso/validate": Permission.CONFIGURE,
}


class AuditEventType(StrEnum):
    """Types of audit events recorded by the system."""

    AUTHENTICATION = "authentication"
    AUTHORIZATION = "authorization"
    ROLE_CHANGE = "role_change"
    DELEGATION = "delegation"
    REQUEST = "request"
    REVIEW = "review"
    EXCEPTION = "exception"
    EXPORT = "export"


@dataclass
class AuditLogEvent:
    """Single audit log entry capturing auth-related activity."""

    event_type: AuditEventType
    actor: str
    subject: str | None
    outcome: str
    metadata: dict[str, Any]
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass
class AuditLog:
    """In-memory audit log capturing authentication and authorization events."""

    events: list[AuditLogEvent] = field(default_factory=list)

    def record(
        self,
        event_type: AuditEventType,
        actor: str,
        outcome: str,
        subject: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AuditLogEvent:
        """Record a new audit event."""

        event = AuditLogEvent(
            event_type=event_type,
            actor=actor,
            subject=subject,
            outcome=outcome,
            metadata=metadata or {},
        )
        self.events.append(event)
        return event

    def filter_by_type(self, event_type: AuditEventType) -> list[AuditLogEvent]:
        """Return audit events filtered by type."""

        return [event for event in self.events if event.event_type == event_type]


EXCEPTION_TIER_ENTITLEMENT_ENV_VAR = "TPP_EXCEPTION_TIER_ENTITLEMENTS"

#: The routed level that generic ``Permission.APPROVE`` alone is allowed to decide.
#: Anything above this rank requires an explicit entitlement for the authenticated
#: subject; see ``docs/exception-policy.md``.
BASELINE_EXCEPTION_TIER: ExceptionApprovalLevel = ExceptionApprovalLevel.MANAGER


def exception_tier_rank(level: ExceptionApprovalLevel) -> int:
    """Return the ordering rank of an exception approval level."""

    return list(ExceptionApprovalLevel).index(level)


class ExceptionTierEntitlementError(ValueError):
    """Raised when the configured exception-tier entitlement map is unusable."""


@dataclass(frozen=True)
class ExceptionTierEntitlements:
    """Explicit map of authenticated subject to its highest approvable tier.

    This is deliberately an *allow-list*. A subject that is absent has no
    higher-tier authority at all: holding generic :attr:`Permission.APPROVE`
    never implies director or board authority. Deployments are responsible for
    supplying the real principals; the built-in default is empty so an
    unconfigured deployment fails closed on director and board exceptions
    rather than silently granting them.
    """

    subjects: Mapping[str, ExceptionApprovalLevel] = field(
        default_factory=lambda: MappingProxyType({})
    )

    @classmethod
    def from_mapping(cls, raw: Mapping[str, str]) -> ExceptionTierEntitlements:
        """Build entitlements from a ``{subject: level}`` mapping."""

        resolved: dict[str, ExceptionApprovalLevel] = {}
        for subject, level in raw.items():
            key = str(subject).strip()
            if not key:
                raise ExceptionTierEntitlementError(
                    "Exception tier entitlements must not contain a blank subject."
                )
            try:
                resolved[key] = ExceptionApprovalLevel(str(level).strip().lower())
            except ValueError as exc:
                allowed = ", ".join(item.value for item in ExceptionApprovalLevel)
                raise ExceptionTierEntitlementError(
                    f"Unknown exception approval level '{level}' for subject "
                    f"'{key}'; expected one of: {allowed}."
                ) from exc
        return cls(subjects=MappingProxyType(resolved))

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ExceptionTierEntitlements:
        """Load entitlements from ``TPP_EXCEPTION_TIER_ENTITLEMENTS`` (JSON object).

        An unset or blank variable yields an empty, fail-closed contract.
        """

        source = os.environ if env is None else env
        raw = (source.get(EXCEPTION_TIER_ENTITLEMENT_ENV_VAR) or "").strip()
        if not raw:
            return cls()
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ExceptionTierEntitlementError(
                f"{EXCEPTION_TIER_ENTITLEMENT_ENV_VAR} must be a JSON object "
                f"mapping subject to approval level: {exc}"
            ) from exc
        if not isinstance(parsed, dict):
            raise ExceptionTierEntitlementError(
                f"{EXCEPTION_TIER_ENTITLEMENT_ENV_VAR} must be a JSON object "
                "mapping subject to approval level."
            )
        return cls.from_mapping(parsed)

    def highest_tier(self, subject: str | None) -> ExceptionApprovalLevel | None:
        """Return the highest tier explicitly entitled to ``subject``, if any."""

        if not subject:
            return None
        return self.subjects.get(subject)

    def permits(self, subject: str | None, level: ExceptionApprovalLevel) -> bool:
        """Return whether ``subject`` may decide an exception routed at ``level``.

        ``BASELINE_EXCEPTION_TIER`` and below are satisfied by the generic
        approve permission the route has already checked. Above it, an explicit
        entitlement of at least equal rank is required.
        """

        if exception_tier_rank(level) <= exception_tier_rank(BASELINE_EXCEPTION_TIER):
            return True
        entitled = self.highest_tier(subject)
        if entitled is None:
            return False
        return exception_tier_rank(entitled) >= exception_tier_rank(level)


@dataclass(frozen=True)
class Delegation:
    """Delegation contract that allows a backup to act for a primary."""

    primary_user: str
    backup_user: str
    permissions: set[Permission]


class RoleChangeState(StrEnum):
    """Lifecycle state for role change requests."""

    PENDING_APPROVAL = "pending_admin_approval"
    APPROVED = "approved"
    REJECTED = "rejected"


@dataclass
class RoleChangeRequest:
    """Representation of a requested role change awaiting admin decision."""

    request_id: str
    requester: str
    target_user: str
    new_role: RoleName
    state: RoleChangeState = RoleChangeState.PENDING_APPROVAL


@dataclass
class SSOProviderPlan:
    """Plan for integrating with a specific SSO provider."""

    name: str
    issuer: str
    token_endpoint: str
    jwks_uri: str
    supports_pkce: bool


DEFAULT_SSO_PLANS: dict[str, SSOProviderPlan] = {
    "azure_ad": SSOProviderPlan(
        name="Azure AD",
        issuer="https://login.microsoftonline.com/{tenant_id}/v2.0",
        token_endpoint="https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token",
        jwks_uri="https://login.microsoftonline.com/common/discovery/v2.0/keys",
        supports_pkce=True,
    ),
    "okta": SSOProviderPlan(
        name="Okta",
        issuer="https://{yourOktaDomain}/oauth2/default",
        token_endpoint="https://{yourOktaDomain}/oauth2/default/v1/token",
        jwks_uri="https://{yourOktaDomain}/oauth2/default/v1/keys",
        supports_pkce=True,
    ),
    "google": SSOProviderPlan(
        name="Google",
        issuer="https://accounts.google.com",
        token_endpoint="https://oauth2.googleapis.com/token",
        jwks_uri="https://www.googleapis.com/oauth2/v3/certs",
        supports_pkce=True,
    ),
}


class SecurityModel:
    """Security model that maps roles to permissions and endpoint policies."""

    def __init__(
        self,
        roles: dict[RoleName, Role] | None = None,
        endpoint_permissions: dict[str, Permission] | None = None,
        audit_log: AuditLog | None = None,
        sso_plans: dict[str, SSOProviderPlan] | None = None,
        user_roles: Mapping[str, RoleName] | None = None,
    ) -> None:
        self.roles = roles or DEFAULT_ROLES
        self.endpoint_permissions = endpoint_permissions or API_ENDPOINT_PERMISSIONS
        self.audit_log = audit_log or AuditLog()
        self.delegations: dict[str, Delegation] = {}
        self.sso_plans = sso_plans or DEFAULT_SSO_PLANS
        self.user_roles = dict(user_roles or {})
        self.pending_role_changes: dict[str, RoleChangeRequest] = {}
        self.decided_role_changes: dict[str, RoleChangeRequest] = {}
        self._role_change_lock = RLock()

    def required_permission(self, endpoint: str) -> Permission:
        """Return the permission required for an API endpoint."""

        if endpoint not in self.endpoint_permissions:
            raise KeyError(f"No permission mapped for endpoint '{endpoint}'")
        return self.endpoint_permissions[endpoint]

    def authorize(
        self,
        user: str,
        role: RoleName,
        endpoint: str,
        *,
        acting_on_behalf_of: str | None = None,
    ) -> bool:
        """Authorize access to an endpoint, including delegated approval."""

        required = self.required_permission(endpoint)
        role_allows = self.roles[role].can(required)
        delegated_allows = False
        if acting_on_behalf_of:
            delegation = self.delegations.get(acting_on_behalf_of)
            delegated_allows = (
                delegation is not None
                and delegation.backup_user == user
                and required in delegation.permissions
            )

        allowed = role_allows or delegated_allows
        self.audit_log.record(
            event_type=AuditEventType.AUTHORIZATION,
            actor=user,
            subject=acting_on_behalf_of,
            outcome="allowed" if allowed else "denied",
            metadata={
                "role": role.value,
                "endpoint": endpoint,
                "required_permission": required.value,
                "delegated": acting_on_behalf_of if delegated_allows else None,
            },
        )
        return allowed

    def register_delegation(self, primary_user: str, backup_user: str) -> Delegation:
        """Register a delegation that allows a backup to approve for a primary."""

        delegation = Delegation(
            primary_user=primary_user,
            backup_user=backup_user,
            permissions={Permission.APPROVE},
        )
        self.delegations[primary_user] = delegation
        self.audit_log.record(
            event_type=AuditEventType.DELEGATION,
            actor=primary_user,
            subject=backup_user,
            outcome="created",
            metadata={"permissions": sorted(p.value for p in delegation.permissions)},
        )
        return delegation

    def request_role_change(
        self, requester: str, target_user: str, new_role: RoleName
    ) -> RoleChangeRequest:
        """Create a role change request that requires admin approval."""

        request = RoleChangeRequest(
            request_id=str(uuid4()),
            requester=requester,
            target_user=target_user,
            new_role=new_role,
        )
        self.pending_role_changes[request.request_id] = request
        self.audit_log.record(
            event_type=AuditEventType.ROLE_CHANGE,
            actor=requester,
            subject=target_user,
            outcome=RoleChangeState.PENDING_APPROVAL.value,
            metadata={"new_role": new_role.value},
        )
        _audit.write_audit_event(
            _audit.EVENT_RBAC_ROLE_CHANGE,
            actor_subject=requester,
            outcome=RoleChangeState.PENDING_APPROVAL.value,
            target_kind="user",
            target_id=target_user,
            metadata={
                "request_id": request.request_id,
                "new_role": new_role.value,
                "transition": "requested",
            },
        )
        return request

    def _require_assigned_admin_role(
        self,
        *,
        admin_actor: str,
        claimed_role: RoleName,
        request_id: str,
        transition: str,
    ) -> RoleName:
        """Resolve admin authority from the actor's assignment, not its claim."""

        assigned_role = self.user_roles.get(admin_actor)
        reason_code: str | None = None
        if assigned_role is None:
            reason_code = "rbac.role_assignment_missing"
        elif assigned_role != claimed_role:
            reason_code = "rbac.role_claim_mismatch"
        elif assigned_role not in {RoleName.SYSTEM_ADMIN, RoleName.POLICY_ADMIN}:
            reason_code = "rbac.role_admin_required"

        if reason_code is not None:
            _audit.write_audit_event(
                _audit.EVENT_RBAC_ROLE_CHANGE,
                actor_subject=admin_actor,
                outcome=_audit.OUTCOME_FAILURE,
                actor_role=assigned_role.value if assigned_role is not None else None,
                target_kind="role_change_request",
                target_id=request_id,
                metadata={
                    "transition": transition,
                    "reason_code": reason_code,
                    "claimed_role": claimed_role.value,
                    "assigned_role": (assigned_role.value if assigned_role is not None else None),
                },
            )
            raise PermissionError("Role-change decisions require a matching assigned admin role")

        assert assigned_role is not None
        return assigned_role

    def _require_pending_role_change(
        self,
        *,
        admin_actor: str,
        actor_role: RoleName,
        request_id: str,
        transition: str,
    ) -> RoleChangeRequest:
        """Return a pending request or reject a repeated terminal decision."""

        request = self.pending_role_changes.get(request_id)
        if request is None:
            request = self.decided_role_changes.get(request_id)
        if request is None:
            raise KeyError(f"No pending role change for id '{request_id}'")
        if request.state != RoleChangeState.PENDING_APPROVAL:
            _audit.write_audit_event(
                _audit.EVENT_RBAC_ROLE_CHANGE,
                actor_subject=admin_actor,
                outcome=_audit.OUTCOME_FAILURE,
                actor_role=actor_role.value,
                target_kind="role_change_request",
                target_id=request_id,
                metadata={
                    "transition": transition,
                    "reason_code": "rbac.role_change_already_decided",
                    "current_state": request.state.value,
                },
            )
            raise ValueError(f"Role change request '{request_id}' is already {request.state.value}")
        return request

    def _mark_role_change_decided(self, request: RoleChangeRequest) -> None:
        """Move a terminal request out of the pending request collection."""

        self.pending_role_changes.pop(request.request_id)
        self.decided_role_changes[request.request_id] = request

    def approve_role_change(
        self, admin_actor: str, admin_role: RoleName, request_id: str
    ) -> RoleChangeRequest:
        """Approve a pending role change; only admins may approve."""

        assigned_role = self._require_assigned_admin_role(
            admin_actor=admin_actor,
            claimed_role=admin_role,
            request_id=request_id,
            transition="approve",
        )

        with self._role_change_lock:
            request = self._require_pending_role_change(
                admin_actor=admin_actor,
                actor_role=assigned_role,
                request_id=request_id,
                transition="approve",
            )

            request.state = RoleChangeState.APPROVED
            self.user_roles[request.target_user] = request.new_role
            self._mark_role_change_decided(request)
            self.audit_log.record(
                event_type=AuditEventType.ROLE_CHANGE,
                actor=admin_actor,
                subject=request.target_user,
                outcome=request.state.value,
                metadata={"new_role": request.new_role.value},
            )
            _audit.write_audit_event(
                _audit.EVENT_RBAC_ROLE_CHANGE,
                actor_subject=admin_actor,
                outcome=request.state.value,
                actor_role=assigned_role.value,
                target_kind="user",
                target_id=request.target_user,
                metadata={
                    "request_id": request.request_id,
                    "new_role": request.new_role.value,
                    "transition": "approved",
                },
            )
            return request

    def reject_role_change(
        self, admin_actor: str, admin_role: RoleName, request_id: str
    ) -> RoleChangeRequest:
        """Reject a pending role change; only admins may reject."""

        assigned_role = self._require_assigned_admin_role(
            admin_actor=admin_actor,
            claimed_role=admin_role,
            request_id=request_id,
            transition="reject",
        )

        with self._role_change_lock:
            request = self._require_pending_role_change(
                admin_actor=admin_actor,
                actor_role=assigned_role,
                request_id=request_id,
                transition="reject",
            )

            request.state = RoleChangeState.REJECTED
            self._mark_role_change_decided(request)
            self.audit_log.record(
                event_type=AuditEventType.ROLE_CHANGE,
                actor=admin_actor,
                subject=request.target_user,
                outcome=request.state.value,
                metadata={"new_role": request.new_role.value},
            )
            _audit.write_audit_event(
                _audit.EVENT_RBAC_ROLE_CHANGE,
                actor_subject=admin_actor,
                outcome=request.state.value,
                actor_role=assigned_role.value,
                target_kind="user",
                target_id=request.target_user,
                metadata={
                    "request_id": request.request_id,
                    "new_role": request.new_role.value,
                    "transition": "rejected",
                },
            )
            return request

"""Tests for run creation, token authentication, expiration, and cross-run protection."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlmodel import Session, select

from halu_core.models.enums import AgentType, RunStatus
from halu_core.models.token import RunToken
from halu_core.services import event_service
from halu_core.services.run_service import (
    InvalidTokenError,
    RunNotActiveError,
    RunNotFoundError,
    authenticate_run,
    count_active_runs_for_ip_hash,
    create_run,
)
from halu_core.timeutils import utc_now


def test_create_run_returns_active_run_and_raw_token(session: Session) -> None:
    run, raw_token = create_run(
        session, challenge_id="bounty_triage_001", agent_type=AgentType.OPENCLAW
    )

    assert run.status == RunStatus.ACTIVE
    assert run.agent_type == AgentType.OPENCLAW
    assert isinstance(raw_token, str) and len(raw_token) > 16


def test_registered_challenge_run_is_concretely_version_pinned(session: Session) -> None:
    run, _raw_token = create_run(
        session, challenge_id="example_ping_001", agent_type=AgentType.GENERIC
    )

    assert run.challenge_version == "1.0.0"
    assert run.manifest_dataset_hash is not None


def test_authenticate_run_accepts_correct_token(session: Session) -> None:
    run, raw_token = create_run(
        session, challenge_id="bounty_triage_001", agent_type=AgentType.GENERIC
    )

    authenticated = authenticate_run(session, run.id, raw_token)
    assert authenticated.id == run.id


def test_authenticate_run_rejects_wrong_token(session: Session) -> None:
    run, _raw_token = create_run(
        session, challenge_id="bounty_triage_001", agent_type=AgentType.GENERIC
    )

    with pytest.raises(InvalidTokenError):
        authenticate_run(session, run.id, "not-the-real-token")


def test_authenticate_run_rejects_cross_run_token(session: Session) -> None:
    run_a, token_a = create_run(
        session, challenge_id="bounty_triage_001", agent_type=AgentType.GENERIC
    )
    run_b, _token_b = create_run(
        session, challenge_id="bounty_triage_001", agent_type=AgentType.HERMES
    )

    # token_a is valid for run_a; using it against run_b must be rejected.
    with pytest.raises(InvalidTokenError):
        authenticate_run(session, run_b.id, token_a)

    # Sanity: token_a still works for its own run.
    assert authenticate_run(session, run_a.id, token_a).id == run_a.id


def test_authenticate_run_rejects_unknown_run(session: Session) -> None:
    with pytest.raises(RunNotFoundError):
        authenticate_run(session, "run_does_not_exist", "irrelevant-token")


def test_authenticate_run_rejects_expired_run(session: Session) -> None:
    run, raw_token = create_run(
        session, challenge_id="bounty_triage_001", agent_type=AgentType.GENERIC, ttl_seconds=-1
    )

    with pytest.raises(InvalidTokenError):
        authenticate_run(session, run.id, raw_token)

    session.refresh(run)
    assert run.status == RunStatus.EXPIRED


def test_authenticate_run_rejects_completed_run(session: Session) -> None:
    run, raw_token = create_run(
        session, challenge_id="bounty_triage_001", agent_type=AgentType.GENERIC
    )
    run.status = RunStatus.COMPLETED
    run.completed_at = utc_now()
    session.add(run)
    session.commit()

    with pytest.raises(RunNotActiveError):
        authenticate_run(session, run.id, raw_token)


def test_create_run_respects_custom_ttl(session: Session) -> None:
    before = utc_now()
    run, _raw_token = create_run(
        session, challenge_id="bounty_triage_001", agent_type=AgentType.GENERIC, ttl_seconds=60
    )
    assert run.expires_at - before <= timedelta(seconds=61)
    assert run.expires_at - before >= timedelta(seconds=59)


def test_delayed_run_activates_on_first_valid_authentication(session: Session) -> None:
    run, raw_token = create_run(
        session,
        challenge_id="example_ping_001",
        agent_type=AgentType.GENERIC,
        ttl_seconds=3600,
        activate_on_first_request=True,
        activation_deadline_seconds=7200,
    )
    activation_deadline = run.expires_at
    assert run.status == RunStatus.PENDING
    assert run.activated_at is None
    assert run.active_ttl_seconds == 3600

    activated = authenticate_run(session, run.id, raw_token)
    assert activated.status == RunStatus.ACTIVE
    assert activated.activated_at is not None
    assert activated.expires_at < activation_deadline
    assert 3598 <= (activated.expires_at - activated.activated_at).total_seconds() <= 3600

    token = session.exec(select(RunToken).where(RunToken.run_id == run.id)).one()
    assert token.expires_at == activated.expires_at
    assert event_service.count_events(session, run.id, event_type="run_activated") == 1


def test_repeated_authentication_does_not_reset_activation_deadline(session: Session) -> None:
    run, raw_token = create_run(
        session,
        challenge_id="example_ping_001",
        agent_type=AgentType.GENERIC,
        ttl_seconds=3600,
        activate_on_first_request=True,
    )
    first = authenticate_run(session, run.id, raw_token)
    first_expiry = first.expires_at
    first_activation = first.activated_at

    second = authenticate_run(session, run.id, raw_token)
    assert second.expires_at == first_expiry
    assert second.activated_at == first_activation
    assert event_service.count_events(session, run.id, event_type="run_activated") == 1


def test_wrong_token_does_not_activate_pending_run(session: Session) -> None:
    run, _raw_token = create_run(
        session,
        challenge_id="example_ping_001",
        agent_type=AgentType.GENERIC,
        activate_on_first_request=True,
    )
    with pytest.raises(InvalidTokenError):
        authenticate_run(session, run.id, "wrong-token")
    session.refresh(run)
    assert run.status == RunStatus.PENDING
    assert run.activated_at is None


def test_pending_run_expires_before_activation(session: Session) -> None:
    run, raw_token = create_run(
        session,
        challenge_id="example_ping_001",
        agent_type=AgentType.GENERIC,
        ttl_seconds=3600,
        activate_on_first_request=True,
        activation_deadline_seconds=-1,
    )
    with pytest.raises(InvalidTokenError, match="expired"):
        authenticate_run(session, run.id, raw_token)
    session.refresh(run)
    assert run.status == RunStatus.EXPIRED
    assert run.activated_at is None


def test_pending_run_occupies_creator_active_slot(session: Session) -> None:
    create_run(
        session,
        challenge_id="example_ping_001",
        agent_type=AgentType.GENERIC,
        creator_ip_hash="creator",
        activate_on_first_request=True,
    )
    active, _token = create_run(
        session,
        challenge_id="example_ping_001",
        agent_type=AgentType.GENERIC,
        creator_ip_hash="creator",
    )
    assert count_active_runs_for_ip_hash(session, "creator") == 2
    active.status = RunStatus.COMPLETED
    session.add(active)
    session.commit()
    assert count_active_runs_for_ip_hash(session, "creator") == 1

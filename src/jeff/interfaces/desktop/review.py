"""Render the immutable daemon approval facts without recomputing the digest."""

from datetime import UTC, datetime

from jeff.application.execution import FreshExecutionView


def review_summary(view: FreshExecutionView) -> str:
    """Summarize the target and expiry without substituting for the full manifest."""
    profile = view.manifest.profile
    try:
        expiry = datetime.fromtimestamp(view.expires_at_ms / 1000, UTC).isoformat(
            timespec="milliseconds"
        )
    except (OverflowError, OSError, ValueError):
        expiry = f"{view.expires_at_ms} ms since Unix epoch"
    return (
        f"Project: {view.canonical_root}\nProject ID: {view.project_id}\n"
        f"Target: Docker · {profile.environment} · {profile.platform}\n"
        f"Engine: {profile.engine_id}\nImage: {profile.image_id}\n"
        f"Toolchain: {profile.toolchain}\nApproval ID: {view.approval_id}\n"
        f"Manifest digest: {view.manifest_digest}\nExpires: {expiry}"
    )

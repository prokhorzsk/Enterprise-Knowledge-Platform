"""Functions that work across tenants, with the rights of the schema owner.

docs/data-model.md, "Functions that work across tenants". Each runs with the rights of
its owner, ekp_owner, to whom Row-Level Security does not apply, and only the role named
in the GRANT may call it. `search_path` is fixed, so a
caller cannot substitute objects of its own; pg_temp comes last for the same reason.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-30
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SIGNATURES = (
    "authenticate(bytea)",
    "check_sources(uuid[])",
    "index_status(text)",
    "claim_document(integer, interval)",
    "recover_expired_leases()",
    "purge_deleted_documents(integer)",
    "requeue_outdated_documents(text, integer)",
)

FUNCTIONS = """
CREATE FUNCTION authenticate(p_token_hash bytea)
RETURNS TABLE (user_id uuid, tenant_id uuid, role text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT u.id, u.tenant_id, u.role
    FROM access_tokens t
    JOIN users u ON u.id = t.user_id
    WHERE t.token_hash = p_token_hash
      AND t.revoked_at IS NULL
      AND t.expires_at > now()
      AND u.disabled_at IS NULL
$$;

-- Returns one row per requested chunk: 'ok', 'unavailable' or 'foreign'.
CREATE FUNCTION check_sources(p_chunk_ids uuid[])
RETURNS TABLE (chunk_id uuid, result text)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    IF current_tenant_id() IS NULL THEN
        RAISE EXCEPTION 'tenant context is not set';
    END IF;
    RETURN QUERY
        SELECT s.id,
               CASE
                   WHEN c.tenant_id <> current_tenant_id() THEN 'foreign'
                   WHEN d.status = 'ready' AND d.deleted_at IS NULL THEN 'ok'
                   ELSE 'unavailable'
               END
        FROM unnest(p_chunk_ids) AS s (id)
        LEFT JOIN chunks c ON c.id = s.id
        LEFT JOIN documents d ON d.id = c.document_id;
END
$$;

CREATE FUNCTION index_status(p_model text)
RETURNS TABLE (outdated bigint, unfinished bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT count(*) FILTER (WHERE d.status = 'ready' AND d.embedding_model <> p_model),
           count(*) FILTER (WHERE d.status IN ('queued', 'processing'))
    FROM documents d
    WHERE d.deleted_at IS NULL
$$;

-- Takes the oldest queued document, unless p_max_active documents are being processed.
CREATE FUNCTION claim_document(p_max_active integer, p_time_limit interval)
RETURNS TABLE (document_id uuid, tenant_id uuid, format text, lease_token uuid)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    v_now timestamptz;
BEGIN
    PERFORM pg_advisory_xact_lock(2, 0);
    v_now := clock_timestamp();  -- read after waiting for the lock
    IF (SELECT count(*) FROM documents d
        WHERE d.status = 'processing'
          AND d.lease_expires_at > v_now) >= p_max_active THEN
        RETURN;
    END IF;
    RETURN QUERY
        UPDATE documents d
        SET status = 'processing',
            lease_token = gen_random_uuid(),
            lease_expires_at = v_now + least(interval '60 seconds', p_time_limit),
            processing_deadline = v_now + p_time_limit
        WHERE d.id = (
            SELECT q.id FROM documents q
            WHERE q.status = 'queued' AND q.deleted_at IS NULL
            ORDER BY q.created_at
            LIMIT 1
            FOR NO KEY UPDATE SKIP LOCKED
        )
        RETURNING d.id, d.tenant_id, d.format, d.lease_token;
END
$$;

-- A lease that reached the processing deadline means that the time limit was used up.
-- Any other expired lease is an interruption.
CREATE FUNCTION recover_expired_leases()
RETURNS TABLE (document_id uuid, tenant_id uuid, new_status text)
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    UPDATE documents d
    SET interruptions = d.interruptions + 1,
        status = CASE WHEN d.lease_expires_at >= d.processing_deadline
                        OR d.interruptions + 1 >= 3 THEN 'failed' ELSE 'queued' END,
        failure_code = CASE WHEN d.lease_expires_at >= d.processing_deadline THEN 'time_limit_exceeded'
                            WHEN d.interruptions + 1 >= 3 THEN 'processing_interrupted' END,
        finished_at = CASE WHEN d.lease_expires_at >= d.processing_deadline
                             OR d.interruptions + 1 >= 3 THEN clock_timestamp() END,
        lease_token = NULL,
        lease_expires_at = NULL
    WHERE d.id IN (
        SELECT e.id FROM documents e
        WHERE e.status = 'processing'
          AND e.lease_expires_at <= clock_timestamp()
          AND e.deleted_at IS NULL
        FOR NO KEY UPDATE SKIP LOCKED
    )
    RETURNING d.id, d.tenant_id, d.status
$$;

-- Removes marked documents. Files and chunks go with them by cascade.
CREATE FUNCTION purge_deleted_documents(p_limit integer)
RETURNS bigint
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    WITH removed AS (
        DELETE FROM documents d
        WHERE d.id IN (
            SELECT e.id FROM documents e
            WHERE e.deleted_at IS NOT NULL
              AND (e.lease_expires_at IS NULL OR e.lease_expires_at <= clock_timestamp())
            ORDER BY e.deleted_at
            LIMIT p_limit
            FOR UPDATE SKIP LOCKED
        )
        RETURNING d.id
    )
    SELECT count(*) FROM removed
$$;

-- Returns outdated documents to the queue, but only into free places.
CREATE FUNCTION requeue_outdated_documents(p_model text, p_queue_limit integer)
RETURNS bigint
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
DECLARE
    v_tenant uuid;
    v_free   bigint;
    v_ids    uuid[];
    v_total  bigint := 0;
BEGIN
    FOR v_tenant IN
        SELECT DISTINCT d.tenant_id FROM documents d
        WHERE d.status = 'ready' AND d.deleted_at IS NULL AND d.embedding_model <> p_model
        ORDER BY d.tenant_id
    LOOP
        PERFORM pg_advisory_xact_lock(1, hashtext(v_tenant::text));
        SELECT p_queue_limit - count(*) INTO v_free FROM documents d
        WHERE d.tenant_id = v_tenant
          AND d.status IN ('queued', 'processing') AND d.deleted_at IS NULL;

        SELECT array_agg(p.id) INTO v_ids FROM (
            SELECT d.id FROM documents d
            WHERE d.tenant_id = v_tenant AND d.status = 'ready'
              AND d.deleted_at IS NULL AND d.embedding_model <> p_model
            ORDER BY d.created_at
            LIMIT greatest(v_free, 0)
            FOR NO KEY UPDATE
        ) p;

        DELETE FROM chunks c WHERE c.document_id = ANY (v_ids);
        UPDATE documents d
        SET status = 'queued', embedding_model = NULL, interruptions = 0, finished_at = NULL
        WHERE d.id = ANY (v_ids);
        v_total := v_total + coalesce(cardinality(v_ids), 0);
    END LOOP;
    RETURN v_total;
END
$$;
"""

# The default privileges of 0002 already keep PUBLIC from calling new functions. Revoking
# again does not depend on them, and changes nothing when they are in place.
REVOKE_FROM_PUBLIC = f"REVOKE ALL ON FUNCTION {', '.join(SIGNATURES)} FROM PUBLIC;"

GRANTS = """
GRANT EXECUTE ON FUNCTION authenticate(bytea), check_sources(uuid[]) TO ekp_api;
GRANT EXECUTE ON FUNCTION index_status(text) TO ekp_api, ekp_operator;
GRANT EXECUTE ON FUNCTION claim_document(integer, interval), recover_expired_leases(),
    purge_deleted_documents(integer) TO ekp_worker;
GRANT EXECUTE ON FUNCTION requeue_outdated_documents(text, integer) TO ekp_operator;
"""


def upgrade() -> None:
    op.execute(FUNCTIONS)
    op.execute(REVOKE_FROM_PUBLIC)
    op.execute(GRANTS)


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {', '.join(SIGNATURES)}")

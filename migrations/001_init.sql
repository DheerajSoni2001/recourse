-- All money is stored in integer paise. No floats anywhere.
CREATE TABLE payments (
  id             uuid PRIMARY KEY,
  customer_id    text NOT NULL,
  merchant_id    text NOT NULL,
  amount_paise   bigint NOT NULL CHECK (amount_paise > 0),
  refunded_paise bigint NOT NULL DEFAULT 0,
  delivery_status text NOT NULL CHECK (delivery_status IN ('pending','delivered','lost','returned')),
  captures       int NOT NULL DEFAULT 1 CHECK (captures >= 1), -- times the card was charged
  created_at     timestamptz NOT NULL DEFAULT now(),
  -- Last line of defence: the database itself refuses an over-refund.
  CHECK (refunded_paise BETWEEN 0 AND amount_paise * captures)
);

CREATE TABLE disputes (
  id             uuid PRIMARY KEY,
  payment_id     uuid NOT NULL REFERENCES payments(id),
  customer_id    text NOT NULL,
  reason         text NOT NULL CHECK (reason IN ('not_delivered','duplicate_charge','returned','damaged','other')),
  message        text NOT NULL,
  amount_paise   bigint NOT NULL CHECK (amount_paise > 0),
  status         text NOT NULL DEFAULT 'investigating'
                 CHECK (status IN ('investigating','pending_review','refunded','rejected')),
  created_at     timestamptz NOT NULL DEFAULT now(),
  resolved_at    timestamptz
);
-- At most one open dispute per payment, enforced under concurrency.
CREATE UNIQUE INDEX one_open_dispute ON disputes(payment_id) WHERE status IN ('investigating','pending_review');
CREATE INDEX disputes_customer ON disputes(customer_id, created_at DESC);
CREATE INDEX disputes_review ON disputes(created_at) WHERE status = 'pending_review';

CREATE TABLE decisions (
  dispute_id   uuid PRIMARY KEY REFERENCES disputes(id),
  provider     text NOT NULL,
  action       text NOT NULL CHECK (action IN ('refund','reject','escalate')),
  confidence   real NOT NULL,
  rationale    text NOT NULL,
  clauses      text[] NOT NULL,
  guard_reasons text[] NOT NULL, -- empty means the policy guard allowed automation
  evidence     jsonb NOT NULL,
  created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ledger_entries (
  id           bigserial PRIMARY KEY,
  txn_id       uuid NOT NULL,
  account      text NOT NULL,
  amount_paise bigint NOT NULL CHECK (amount_paise <> 0), -- debit positive, credit negative
  created_at   timestamptz NOT NULL DEFAULT now(),
  UNIQUE (txn_id, account)
);
CREATE FUNCTION ledger_balanced() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF (SELECT sum(amount_paise) FROM ledger_entries WHERE txn_id = NEW.txn_id) <> 0 THEN
    RAISE EXCEPTION 'ledger transaction % is not balanced', NEW.txn_id;
  END IF;
  RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER ledger_must_balance AFTER INSERT ON ledger_entries
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ledger_balanced();
CREATE FUNCTION forbid_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION '% is append-only', TG_TABLE_NAME; END $$;
CREATE TRIGGER ledger_append_only BEFORE UPDATE OR DELETE ON ledger_entries
  FOR EACH ROW EXECUTE FUNCTION forbid_change();

CREATE TABLE audit_log (
  id bigserial PRIMARY KEY, dispute_id uuid NOT NULL, actor text NOT NULL,
  event text NOT NULL, detail jsonb NOT NULL DEFAULT '{}', created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX audit_dispute ON audit_log(dispute_id, id);
CREATE TRIGGER audit_append_only BEFORE UPDATE OR DELETE ON audit_log
  FOR EACH ROW EXECUTE FUNCTION forbid_change();

CREATE TABLE outbox (
  id uuid PRIMARY KEY, seq bigserial, topic text NOT NULL, key text NOT NULL,
  payload jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), published_at timestamptz
);
CREATE INDEX outbox_unpublished ON outbox(seq) WHERE published_at IS NULL;

CREATE TABLE processed_events (event_id uuid PRIMARY KEY, processed_at timestamptz NOT NULL DEFAULT now());

CREATE TABLE idempotency_keys (
  customer_id text NOT NULL, key text NOT NULL, request_hash text NOT NULL, dispute_id uuid NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (customer_id, key)
);

CREATE TABLE policy_clauses (
  id text PRIMARY KEY, body text NOT NULL,
  search tsvector GENERATED ALWAYS AS (to_tsvector('english', body)) STORED
);
CREATE INDEX policy_search ON policy_clauses USING gin(search);

-- Supabase/PostgreSQL schema; the app supports PostgreSQL via DATABASE_URL.
CREATE SCHEMA IF NOT EXISTS pcms;
SET search_path TO pcms, public, extensions;

CREATE EXTENSION IF NOT EXISTS pgcrypto;

DO $$
DECLARE
  existing_users_id_type text;
BEGIN
  SELECT format_type(attribute.atttypid, attribute.atttypmod)
  INTO existing_users_id_type
  FROM pg_attribute attribute
  WHERE attribute.attrelid = to_regclass('pcms.users')
    AND attribute.attname = 'id'
    AND NOT attribute.attisdropped;

  IF existing_users_id_type IS NOT NULL AND existing_users_id_type <> 'bigint' THEN
    RAISE EXCEPTION
      'Existing pcms.users.id has type %, but PCMS requires bigint',
      existing_users_id_type
      USING HINT = 'PCMS tables are isolated in the pcms schema. Do not change auth.users or public.users.';
  END IF;
END $$;

CREATE TABLE IF NOT EXISTS roles (
  name text PRIMARY KEY CHECK (name IN ('OPERATIONS MANAGER','ACCOUNTANT','CASHIER'))
);
INSERT INTO roles(name) VALUES
  ('OPERATIONS MANAGER'), ('ACCOUNTANT'), ('CASHIER')
ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS users (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  auth_user_id uuid UNIQUE,
  email text UNIQUE NOT NULL,
  password_hash text NOT NULL,
  full_name text NOT NULL,
  role text NOT NULL REFERENCES roles(name),
  active smallint NOT NULL DEFAULT 1,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS business_centers (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  code text UNIQUE NOT NULL,
  name text NOT NULL,
  active smallint NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS petty_cash_funds (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  fund_code text UNIQUE NOT NULL,
  fund_name text NOT NULL,
  business_center_id bigint NOT NULL REFERENCES business_centers(id),
  assigned_cashier_id bigint REFERENCES users(id),
  authorized_amount numeric(18,2) NOT NULL CHECK (authorized_amount > 0),
  current_balance numeric(18,2) NOT NULL CHECK(current_balance >= 0),
  beginning_balance numeric(18,2) NOT NULL DEFAULT 0,
  approved_by bigint REFERENCES users(id),
  date_established date NOT NULL DEFAULT CURRENT_DATE,
  status text NOT NULL DEFAULT 'Active',
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS expense_categories (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  name text UNIQUE NOT NULL,
  active smallint NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS cash_vouchers (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  control_number text UNIQUE NOT NULL,
  fund_id bigint NOT NULL REFERENCES petty_cash_funds(id),
  business_center_id bigint REFERENCES business_centers(id),
  transaction_date date NOT NULL,
  requestor text NOT NULL,
  department text NOT NULL,
  payee text NOT NULL,
  category_id bigint NOT NULL REFERENCES expense_categories(id),
  particulars text NOT NULL,
  reference_number text,
  amount_requested numeric(18,2) NOT NULL CHECK (amount_requested > 0),
  amount_approved numeric(18,2),
  amount_released numeric(18,2),
  payment_method text NOT NULL DEFAULT 'Cash',
  prepared_by bigint NOT NULL REFERENCES users(id),
  reviewed_by bigint REFERENCES users(id),
  approved_by bigint REFERENCES users(id),
  released_by bigint REFERENCES users(id),
  received_by text,
  status text NOT NULL,
  remarks text,
  subject_to_adjustment smallint NOT NULL DEFAULT 0,
  verification_token text UNIQUE,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CHECK(amount_approved IS NULL OR (amount_approved > 0 AND amount_approved <= amount_requested)),
  CHECK(amount_released IS NULL OR (amount_approved IS NOT NULL AND amount_released > 0 AND amount_released <= amount_approved))
);

CREATE TABLE IF NOT EXISTS voucher_status_history (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  voucher_id bigint NOT NULL REFERENCES cash_vouchers(id),
  status text NOT NULL,
  remarks text,
  actor_id bigint NOT NULL REFERENCES users(id),
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS petty_cash_replenishments (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  control_number text UNIQUE NOT NULL,
  fund_id bigint NOT NULL REFERENCES petty_cash_funds(id),
  request_date date NOT NULL,
  requested_amount numeric(18,2) NOT NULL CHECK (requested_amount > 0),
  approved_amount numeric(18,2),
  received_amount numeric(18,2),
  prepared_by bigint NOT NULL REFERENCES users(id),
  initiated_by bigint REFERENCES users(id),
  initiation_type text NOT NULL DEFAULT 'CASHIER_INITIATED',
  initiation_date timestamptz,
  reviewed_by bigint REFERENCES users(id),
  approved_by bigint REFERENCES users(id),
  approval_date timestamptz,
  approval_remarks text NOT NULL DEFAULT '',
  received_by bigint REFERENCES users(id),
  receipt_date timestamptz,
  validated_by bigint REFERENCES users(id),
  validation_date timestamptz,
  management_initiated smallint NOT NULL DEFAULT 0,
  source_type text NOT NULL DEFAULT 'OTHERS',
  source_particulars text NOT NULL DEFAULT '',
  source_reference text,
  source_date date,
  payment_reference text,
  received_at timestamptz,
  status text NOT NULL,
  remarks text,
  created_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE petty_cash_replenishments
  ADD COLUMN IF NOT EXISTS approved_amount numeric(18,2),
  ADD COLUMN IF NOT EXISTS initiated_by bigint REFERENCES users(id),
  ADD COLUMN IF NOT EXISTS initiation_type text NOT NULL DEFAULT 'CASHIER_INITIATED',
  ADD COLUMN IF NOT EXISTS initiation_date timestamptz,
  ADD COLUMN IF NOT EXISTS approval_date timestamptz,
  ADD COLUMN IF NOT EXISTS approval_remarks text NOT NULL DEFAULT '',
  ADD COLUMN IF NOT EXISTS received_by bigint REFERENCES users(id),
  ADD COLUMN IF NOT EXISTS receipt_date timestamptz,
  ADD COLUMN IF NOT EXISTS validated_by bigint REFERENCES users(id),
  ADD COLUMN IF NOT EXISTS validation_date timestamptz,
  ADD COLUMN IF NOT EXISTS management_initiated smallint NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS source_type text NOT NULL DEFAULT 'OTHERS',
  ADD COLUMN IF NOT EXISTS source_particulars text NOT NULL DEFAULT '',
  ADD COLUMN IF NOT EXISTS source_reference text,
  ADD COLUMN IF NOT EXISTS source_date date;

DO $$
DECLARE
  timestamp_column text;
  timestamp_type text;
  amount_column text;
  amount_type text;
  management_type text;
BEGIN
  FOREACH timestamp_column IN ARRAY ARRAY[
    'initiation_date',
    'approval_date',
    'received_at',
    'receipt_date',
    'validation_date'
  ] LOOP
    SELECT data_type
    INTO timestamp_type
    FROM information_schema.columns
    WHERE table_schema='pcms'
      AND table_name='petty_cash_replenishments'
      AND column_name=timestamp_column;

    IF timestamp_type IN ('text','character varying','character') THEN
      EXECUTE format(
        $sql$ALTER TABLE pcms.petty_cash_replenishments
         ALTER COLUMN %I TYPE timestamptz
         USING NULLIF(BTRIM(%I::text), '')::timestamptz$sql$,
        timestamp_column,
        timestamp_column
      );
    END IF;
  END LOOP;

  FOREACH amount_column IN ARRAY ARRAY[
    'requested_amount',
    'approved_amount',
    'received_amount'
  ] LOOP
    SELECT data_type
    INTO amount_type
    FROM information_schema.columns
    WHERE table_schema='pcms'
      AND table_name='petty_cash_replenishments'
      AND column_name=amount_column;

    IF amount_type IN ('text','character varying','character') THEN
      EXECUTE format(
        $sql$ALTER TABLE pcms.petty_cash_replenishments
         ALTER COLUMN %I TYPE numeric(18,2)
         USING NULLIF(BTRIM(%I::text), '')::numeric(18,2)$sql$,
        amount_column,
        amount_column
      );
    END IF;
  END LOOP;

  SELECT data_type
  INTO management_type
  FROM information_schema.columns
  WHERE table_schema='pcms'
    AND table_name='petty_cash_replenishments'
    AND column_name='management_initiated';

  IF management_type='boolean' THEN
    EXECUTE
      $sql$ALTER TABLE pcms.petty_cash_replenishments
       ALTER COLUMN management_initiated TYPE smallint
       USING CASE WHEN management_initiated THEN 1 ELSE 0 END$sql$;
  ELSIF management_type IN ('text','character varying','character') THEN
    EXECUTE
      $sql$ALTER TABLE pcms.petty_cash_replenishments
       ALTER COLUMN management_initiated TYPE smallint
       USING CASE WHEN LOWER(BTRIM(management_initiated)) IN ('1', 'true', 't') THEN 1 ELSE 0 END$sql$;
  END IF;
END
$$;

CREATE TABLE IF NOT EXISTS petty_cash_liquidations (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  control_number text UNIQUE NOT NULL,
  fund_id bigint NOT NULL REFERENCES petty_cash_funds(id),
  period_start date,
  period_end date,
  liquidation_date date NOT NULL,
  beginning_balance numeric(18,2) NOT NULL,
  total_replenishments numeric(18,2) NOT NULL,
  total_disbursements numeric(18,2) NOT NULL,
  ending_balance numeric(18,2) NOT NULL,
  actual_cash_count numeric(18,2),
  cash_variance numeric(18,2),
  variance_explanation text,
  prepared_by bigint NOT NULL REFERENCES users(id),
  checked_by bigint REFERENCES users(id),
  validated_by bigint REFERENCES users(id),
  status text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS cash_ledger (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  fund_id bigint NOT NULL REFERENCES petty_cash_funds(id),
  transaction_date date NOT NULL,
  transaction_type text NOT NULL,
  reference_type text,
  reference_id bigint,
  reference_number text,
  debit numeric(18,2) NOT NULL DEFAULT 0,
  credit numeric(18,2) NOT NULL DEFAULT 0,
  balance_after numeric(18,2) NOT NULL,
  actor_id bigint NOT NULL REFERENCES users(id),
  remarks text,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE(reference_type, reference_id),
  CHECK(debit >= 0 AND credit >= 0),
  CHECK((debit > 0 AND credit = 0) OR (credit > 0 AND debit = 0))
);

CREATE TABLE IF NOT EXISTS documents (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  voucher_id bigint REFERENCES cash_vouchers(id),
  category text NOT NULL,
  original_name text NOT NULL,
  stored_name text NOT NULL,
  mime_type text,
  uploaded_by bigint NOT NULL REFERENCES users(id),
  verified smallint NOT NULL DEFAULT 0,
  version integer NOT NULL DEFAULT 1,
  file_size bigint,
  storage_path text,
  verification_status text NOT NULL DEFAULT 'Pending Verification',
  verification_remarks text,
  created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE documents
  ADD COLUMN IF NOT EXISTS replenishment_id bigint REFERENCES petty_cash_replenishments(id);

CREATE TABLE IF NOT EXISTS audit_logs (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  actor_id bigint REFERENCES users(id),
  action text NOT NULL,
  entity_type text NOT NULL,
  entity_id text,
  before_data text,
  after_data text,
  ip_address text,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS notifications (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  recipient_id bigint NOT NULL REFERENCES users(id),
  notification_key text NOT NULL UNIQUE,
  category text NOT NULL,
  title text NOT NULL,
  message text NOT NULL,
  entity_type text,
  entity_id text,
  created_at timestamptz NOT NULL DEFAULT now(),
  read_at timestamptz
);
CREATE INDEX IF NOT EXISTS idx_notifications_recipient_read_created
  ON notifications(recipient_id,read_at,id);

CREATE TABLE IF NOT EXISTS permissions (
  name text PRIMARY KEY,
  description text NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS role_permissions (
  role_name text NOT NULL REFERENCES roles(name),
  permission_name text NOT NULL REFERENCES permissions(name),
  PRIMARY KEY(role_name, permission_name)
);

CREATE TABLE IF NOT EXISTS user_profiles (
  user_id bigint PRIMARY KEY REFERENCES users(id),
  department text,
  phone text,
  title text,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS user_fund_assignments (
  user_id bigint NOT NULL REFERENCES users(id),
  fund_id bigint NOT NULL REFERENCES petty_cash_funds(id),
  assigned_by bigint NOT NULL REFERENCES users(id),
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY(user_id, fund_id)
);

CREATE TABLE IF NOT EXISTS user_business_center_assignments (
  user_id bigint NOT NULL REFERENCES users(id),
  business_center_id bigint NOT NULL REFERENCES business_centers(id),
  assigned_by bigint NOT NULL REFERENCES users(id),
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY(user_id, business_center_id)
);

CREATE TABLE IF NOT EXISTS petty_cash_fund_assignments (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  fund_id bigint NOT NULL REFERENCES petty_cash_funds(id),
  user_id bigint NOT NULL REFERENCES users(id),
  assigned_by bigint NOT NULL REFERENCES users(id),
  active smallint NOT NULL DEFAULT 1,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE(fund_id,user_id)
);

CREATE TABLE IF NOT EXISTS system_settings (
  setting_key text PRIMARY KEY,
  setting_value text NOT NULL,
  updated_by bigint REFERENCES users(id),
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS approval_limits (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  business_center_id bigint REFERENCES business_centers(id),
  expense_category_id bigint REFERENCES expense_categories(id),
  minimum_amount numeric(18,2) NOT NULL DEFAULT 0,
  maximum_amount numeric(18,2),
  requires_override smallint NOT NULL DEFAULT 0,
  created_by bigint NOT NULL REFERENCES users(id),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CHECK(maximum_amount IS NULL OR maximum_amount >= minimum_amount)
);

CREATE TABLE IF NOT EXISTS fund_adjustments (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  control_number text UNIQUE NOT NULL,
  fund_id bigint NOT NULL REFERENCES petty_cash_funds(id),
  old_authorized_amount numeric(18,2) NOT NULL,
  new_authorized_amount numeric(18,2) NOT NULL CHECK(new_authorized_amount > 0),
  reason text NOT NULL,
  requested_by bigint NOT NULL REFERENCES users(id),
  authorized_by bigint REFERENCES users(id),
  status text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS cash_voucher_items (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  voucher_id bigint NOT NULL REFERENCES cash_vouchers(id),
  description text NOT NULL,
  quantity numeric(18,4) NOT NULL DEFAULT 1 CHECK(quantity > 0),
  unit_cost numeric(18,2) NOT NULL CHECK(unit_cost >= 0),
  line_total numeric(18,2) NOT NULL CHECK(line_total >= 0)
);

CREATE TABLE IF NOT EXISTS cash_disbursements (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  voucher_id bigint NOT NULL UNIQUE REFERENCES cash_vouchers(id),
  amount numeric(18,2) NOT NULL CHECK(amount > 0),
  released_by bigint NOT NULL REFERENCES users(id),
  received_by text NOT NULL,
  released_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS voucher_approvals (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  voucher_id bigint NOT NULL REFERENCES cash_vouchers(id),
  actor_id bigint NOT NULL REFERENCES users(id),
  action text NOT NULL,
  remarks text,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS adjustments (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  control_number text UNIQUE NOT NULL,
  voucher_id bigint NOT NULL REFERENCES cash_vouchers(id),
  original_amount numeric(18,2),
  adjusted_amount numeric(18,2) NOT NULL CHECK(adjusted_amount > 0),
  reason text NOT NULL,
  requested_by bigint NOT NULL REFERENCES users(id),
  authorized_by bigint REFERENCES users(id),
  status text NOT NULL,
  prior_status text,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS document_versions (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  document_id bigint NOT NULL REFERENCES documents(id),
  version integer NOT NULL CHECK(version > 0),
  stored_name text NOT NULL,
  original_name text NOT NULL,
  file_size bigint NOT NULL CHECK(file_size >= 0),
  mime_type text NOT NULL,
  uploaded_by bigint NOT NULL REFERENCES users(id),
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE(document_id,version)
);

CREATE TABLE IF NOT EXISTS document_verifications (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  document_id bigint NOT NULL REFERENCES documents(id),
  verifier_id bigint NOT NULL REFERENCES users(id),
  status text NOT NULL,
  remarks text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS document_requirements (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  transaction_type text NOT NULL,
  expense_category_id bigint REFERENCES expense_categories(id),
  minimum_amount numeric(18,2) NOT NULL DEFAULT 0,
  maximum_amount numeric(18,2),
  document_category text NOT NULL,
  requirement text NOT NULL CHECK(requirement IN ('Mandatory','Optional','Not Applicable')),
  business_center_id bigint REFERENCES business_centers(id),
  active smallint NOT NULL DEFAULT 1,
  updated_by bigint NOT NULL REFERENCES users(id),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CHECK(maximum_amount IS NULL OR maximum_amount >= minimum_amount)
);

CREATE TABLE IF NOT EXISTS replenishment_items (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  replenishment_id bigint NOT NULL REFERENCES petty_cash_replenishments(id),
  voucher_id bigint NOT NULL REFERENCES cash_vouchers(id),
  amount numeric(18,2) NOT NULL CHECK(amount > 0),
  UNIQUE(replenishment_id,voucher_id)
);

CREATE TABLE IF NOT EXISTS replenishment_approvals (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  replenishment_id bigint NOT NULL REFERENCES petty_cash_replenishments(id),
  actor_id bigint NOT NULL REFERENCES users(id),
  action text NOT NULL,
  remarks text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS replenishment_receipts (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  replenishment_id bigint NOT NULL UNIQUE REFERENCES petty_cash_replenishments(id),
  received_amount numeric(18,2) NOT NULL CHECK(received_amount > 0),
  received_by bigint NOT NULL REFERENCES users(id),
  payment_reference text,
  document_id bigint REFERENCES documents(id),
  received_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS liquidation_items (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  liquidation_id bigint NOT NULL REFERENCES petty_cash_liquidations(id),
  voucher_id bigint NOT NULL UNIQUE REFERENCES cash_vouchers(id),
  amount numeric(18,2) NOT NULL CHECK(amount > 0)
);

CREATE TABLE IF NOT EXISTS liquidation_approvals (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  liquidation_id bigint NOT NULL REFERENCES petty_cash_liquidations(id),
  actor_id bigint NOT NULL REFERENCES users(id),
  action text NOT NULL,
  remarks text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS cash_counts (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  fund_id bigint NOT NULL REFERENCES petty_cash_funds(id),
  liquidation_id bigint REFERENCES petty_cash_liquidations(id),
  count_total numeric(18,2) NOT NULL CHECK(count_total >= 0),
  performed_by bigint NOT NULL REFERENCES users(id),
  verified_by bigint REFERENCES users(id),
  remarks text,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS cash_count_denominations (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  cash_count_id bigint NOT NULL REFERENCES cash_counts(id),
  denomination numeric(18,2) NOT NULL CHECK(denomination > 0),
  quantity integer NOT NULL CHECK(quantity >= 0),
  line_total numeric(18,2) NOT NULL CHECK(line_total >= 0)
);

CREATE TABLE IF NOT EXISTS cash_reconciliations (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  control_number text UNIQUE NOT NULL,
  fund_id bigint NOT NULL REFERENCES petty_cash_funds(id),
  period_start date NOT NULL,
  period_end date NOT NULL,
  authorized_fund numeric(18,2) NOT NULL,
  beginning_cash numeric(18,2) NOT NULL,
  replenishments numeric(18,2) NOT NULL,
  disbursements numeric(18,2) NOT NULL,
  ending_book_balance numeric(18,2) NOT NULL,
  actual_cash numeric(18,2) NOT NULL,
  accountable_advances numeric(18,2) NOT NULL,
  eligible_unreplenished_expenses numeric(18,2) NOT NULL,
  shortage numeric(18,2) NOT NULL,
  overage numeric(18,2) NOT NULL,
  variance_explanation text,
  accounting_policy text NOT NULL,
  prepared_by bigint NOT NULL REFERENCES users(id),
  reviewed_by bigint REFERENCES users(id),
  status text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  CHECK(period_end >= period_start),
  CHECK(accounting_policy IN ('imprest','cash_on_hand'))
);

CREATE TABLE IF NOT EXISTS cash_advances (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  control_number text UNIQUE NOT NULL,
  fund_id bigint NOT NULL REFERENCES petty_cash_funds(id),
  requestor text NOT NULL,
  department text NOT NULL,
  purpose text NOT NULL,
  amount_requested numeric(18,2) NOT NULL CHECK(amount_requested > 0),
  amount_approved numeric(18,2),
  amount_released numeric(18,2),
  approved_by bigint REFERENCES users(id),
  prepared_by bigint NOT NULL REFERENCES users(id),
  released_by bigint REFERENCES users(id),
  status text NOT NULL,
  due_date date,
  created_at timestamptz NOT NULL DEFAULT now(),
  CHECK(amount_approved IS NULL OR amount_approved > 0),
  CHECK(amount_released IS NULL OR amount_released > 0)
);

CREATE TABLE IF NOT EXISTS cash_advance_liquidations (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  advance_id bigint NOT NULL REFERENCES cash_advances(id),
  expense_amount numeric(18,2) NOT NULL CHECK(expense_amount > 0),
  receipts_submitted smallint NOT NULL DEFAULT 0,
  verified_by bigint REFERENCES users(id),
  remarks text NOT NULL,
  status text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS cash_advance_returns (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  advance_id bigint NOT NULL REFERENCES cash_advances(id),
  amount numeric(18,2) NOT NULL CHECK(amount > 0),
  received_by bigint NOT NULL REFERENCES users(id),
  received_at timestamptz NOT NULL DEFAULT now(),
  ledger_entry_id bigint REFERENCES cash_ledger(id)
);

CREATE TABLE IF NOT EXISTS ledger_reversals (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  original_ledger_id bigint NOT NULL UNIQUE REFERENCES cash_ledger(id),
  reversal_ledger_id bigint NOT NULL UNIQUE REFERENCES cash_ledger(id),
  reason text NOT NULL,
  authorized_by bigint NOT NULL REFERENCES users(id),
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS financial_adjustments (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  control_number text UNIQUE NOT NULL,
  fund_id bigint NOT NULL REFERENCES petty_cash_funds(id),
  source_type text NOT NULL,
  source_id bigint NOT NULL,
  amount numeric(18,2) NOT NULL,
  reason text NOT NULL,
  requested_by bigint NOT NULL REFERENCES users(id),
  authorized_by bigint REFERENCES users(id),
  ledger_entry_id bigint REFERENCES cash_ledger(id),
  status text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS transaction_overrides (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  control_number text UNIQUE NOT NULL,
  transaction_type text NOT NULL,
  transaction_id bigint NOT NULL,
  override_type text NOT NULL,
  original_value text,
  proposed_value text,
  reason text NOT NULL,
  requested_by bigint NOT NULL REFERENCES users(id),
  authorized_by bigint REFERENCES users(id),
  status text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS override_approvals (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  override_id bigint NOT NULL REFERENCES transaction_overrides(id),
  actor_id bigint NOT NULL REFERENCES users(id),
  action text NOT NULL,
  remarks text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS control_number_sequences (
  prefix text NOT NULL,
  year integer NOT NULL,
  last_number bigint NOT NULL DEFAULT 0 CHECK(last_number >= 0),
  PRIMARY KEY(prefix,year)
);

CREATE OR REPLACE FUNCTION next_control_number(p_prefix text)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
  v_year integer := EXTRACT(YEAR FROM now())::integer;
  v_number bigint;
BEGIN
  IF p_prefix IS NULL OR btrim(p_prefix) = '' THEN
    RAISE EXCEPTION 'A control-number prefix is required';
  END IF;
  INSERT INTO control_number_sequences(prefix,year,last_number)
  VALUES (p_prefix,v_year,1)
  ON CONFLICT(prefix,year) DO UPDATE
    SET last_number = control_number_sequences.last_number + 1
  RETURNING last_number INTO v_number;
  RETURN p_prefix || '-' || v_year::text || '-' || lpad(v_number::text,6,'0');
END;
$$;

CREATE OR REPLACE FUNCTION post_cash_ledger(
  p_fund_id bigint,
  p_transaction_type text,
  p_reference_type text,
  p_reference_id bigint,
  p_reference_number text,
  p_debit numeric,
  p_credit numeric,
  p_actor_id bigint,
  p_remarks text DEFAULT ''
)
RETURNS TABLE(ledger_id bigint,balance_after numeric)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
  v_balance numeric(18,2);
  v_after numeric(18,2);
BEGIN
  IF p_debit IS NULL OR p_credit IS NULL OR p_debit < 0 OR p_credit < 0
     OR (p_debit > 0 AND p_credit > 0) OR (p_debit = 0 AND p_credit = 0) THEN
    RAISE EXCEPTION 'Ledger entries must be one-directional positive movements';
  END IF;
  SELECT f.current_balance INTO v_balance
  FROM petty_cash_funds f
  WHERE f.id = p_fund_id
  FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'Petty cash fund % does not exist', p_fund_id;
  END IF;
  v_after := v_balance + p_debit - p_credit;
  IF v_after < 0 THEN
    RAISE EXCEPTION 'Ledger posting would make the fund balance negative';
  END IF;
  INSERT INTO cash_ledger(
    fund_id,transaction_date,transaction_type,reference_type,reference_id,
    reference_number,debit,credit,balance_after,actor_id,remarks
  ) VALUES (
    p_fund_id,current_date,p_transaction_type,p_reference_type,p_reference_id,
    p_reference_number,p_debit,p_credit,v_after,p_actor_id,COALESCE(p_remarks,'')
  )
  RETURNING id INTO ledger_id;
  UPDATE petty_cash_funds SET current_balance=v_after WHERE id=p_fund_id;
  balance_after := v_after;
  RETURN NEXT;
END;
$$;

REVOKE ALL ON FUNCTION next_control_number(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION post_cash_ledger(bigint,text,text,bigint,text,numeric,numeric,bigint,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION next_control_number(text) TO service_role;
GRANT EXECUTE ON FUNCTION post_cash_ledger(bigint,text,text,bigint,text,numeric,numeric,bigint,text) TO service_role;

CREATE TABLE IF NOT EXISTS login_history (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  user_id bigint REFERENCES users(id),
  email text NOT NULL,
  success smallint NOT NULL,
  ip_address inet,
  user_agent text,
  created_at timestamptz NOT NULL DEFAULT now()
);

UPDATE petty_cash_replenishments r
SET initiated_by=COALESCE(r.initiated_by,r.prepared_by),
    initiation_date=COALESCE(r.initiation_date,r.request_date::timestamptz),
    initiation_type=CASE
      WHEN r.management_initiated=1 OR (SELECT u.role FROM users u WHERE u.id=r.prepared_by)='OPERATIONS MANAGER' THEN 'MANAGEMENT_INITIATED'
      WHEN (SELECT u.role FROM users u WHERE u.id=r.prepared_by)='ACCOUNTANT' THEN 'ACCOUNTANT_INITIATED'
      ELSE 'CASHIER_INITIATED'
    END,
    management_initiated=CASE
      WHEN (SELECT u.role FROM users u WHERE u.id=r.prepared_by)='OPERATIONS MANAGER' THEN 1
      ELSE r.management_initiated END,
    approved_amount=CASE
      WHEN r.approved_amount IS NULL AND r.status IN ('Approved','Received','Pending Validation','Posted')
      THEN r.requested_amount ELSE r.approved_amount END,
    received_by=COALESCE(r.received_by,(
      SELECT rr.received_by FROM replenishment_receipts rr WHERE rr.replenishment_id=r.id
    )),
    receipt_date=COALESCE(r.receipt_date,r.received_at),
    approval_date=COALESCE(r.approval_date,(
      SELECT ra.created_at FROM replenishment_approvals ra
      WHERE ra.replenishment_id=r.id AND ra.action='Approved'
      ORDER BY ra.id DESC LIMIT 1
    ));
ALTER TABLE petty_cash_replenishments ALTER COLUMN initiated_by SET NOT NULL;
UPDATE petty_cash_replenishments r
SET status=CASE WHEN EXISTS (
  SELECT 1 FROM cash_ledger l
  WHERE l.reference_type='replenishment' AND l.reference_id=r.id
) THEN 'Posted' ELSE 'Pending Validation' END
WHERE r.status='Received';
UPDATE petty_cash_replenishments
SET status='Submitted'
WHERE status='Pending Approval';
UPDATE petty_cash_replenishments
SET status='Returned',
    approval_remarks=CASE WHEN approval_remarks='' THEN
      'Please complete the source particulars and supporting documents required by the current replenishment workflow.'
      ELSE approval_remarks END
WHERE status IN ('Draft','Submitted','Approved')
  AND trim(coalesce(source_particulars,''))='';

CREATE INDEX IF NOT EXISTS idx_vouchers_fund_status ON cash_vouchers(fund_id,status);
CREATE INDEX IF NOT EXISTS idx_ledger_fund_date ON cash_ledger(fund_id,transaction_date,id);
CREATE INDEX IF NOT EXISTS idx_documents_voucher ON documents(voucher_id,category);
CREATE INDEX IF NOT EXISTS idx_documents_replenishment ON documents(replenishment_id,category);
CREATE INDEX IF NOT EXISTS idx_audit_created_at ON audit_logs(created_at);
CREATE INDEX IF NOT EXISTS idx_login_history_email_attempt ON login_history(email,success,created_at);
CREATE INDEX IF NOT EXISTS idx_cash_advances_fund_status ON cash_advances(fund_id,status);
CREATE INDEX IF NOT EXISTS idx_replenishments_fund_status ON petty_cash_replenishments(fund_id,status);
CREATE INDEX IF NOT EXISTS idx_replenishments_initiator_date ON petty_cash_replenishments(initiated_by,initiation_date,status);

CREATE OR REPLACE FUNCTION current_app_role()
RETURNS text
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$
  SELECT u.role
  FROM pcms.users u
  WHERE u.auth_user_id = auth.uid()
    AND u.active = 1
  LIMIT 1;
$$;

CREATE OR REPLACE FUNCTION current_app_user_id()
RETURNS bigint
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$
  SELECT u.id
  FROM pcms.users u
  WHERE u.auth_user_id = auth.uid()
    AND u.active = 1
  LIMIT 1;
$$;

CREATE OR REPLACE FUNCTION is_pcms_manager()
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$ SELECT current_app_role() = 'OPERATIONS MANAGER'; $$;

CREATE OR REPLACE FUNCTION is_pcms_accountant()
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$ SELECT current_app_role() = 'ACCOUNTANT'; $$;

CREATE OR REPLACE FUNCTION is_pcms_cashier()
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$ SELECT current_app_role() = 'CASHIER'; $$;

CREATE OR REPLACE FUNCTION pcms_fund_accessible(p_fund_id bigint)
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$
  SELECT CASE
    WHEN current_app_role() IN ('OPERATIONS MANAGER','ACCOUNTANT') THEN true
    WHEN current_app_role() = 'CASHIER' THEN EXISTS (
      SELECT 1
      FROM pcms.users u
      JOIN pcms.petty_cash_funds f ON f.id = p_fund_id
      WHERE u.auth_user_id = auth.uid()
        AND u.active = 1
        AND u.role = 'CASHIER'
        AND (
          f.assigned_cashier_id = u.id
          OR EXISTS (
            SELECT 1 FROM pcms.user_fund_assignments ufa
            WHERE ufa.user_id = u.id AND ufa.fund_id = f.id
          )
          OR EXISTS (
            SELECT 1 FROM pcms.petty_cash_fund_assignments pfa
            WHERE pfa.user_id = u.id AND pfa.fund_id = f.id AND pfa.active = 1
          )
        )
    )
    ELSE false
  END;
$$;

-- Enable RLS on every application table so no PCMS data is exposed through Supabase clients.
ALTER TABLE roles ENABLE ROW LEVEL SECURITY;
ALTER TABLE users ENABLE ROW LEVEL SECURITY;
ALTER TABLE business_centers ENABLE ROW LEVEL SECURITY;
ALTER TABLE petty_cash_funds ENABLE ROW LEVEL SECURITY;
ALTER TABLE expense_categories ENABLE ROW LEVEL SECURITY;
ALTER TABLE permissions ENABLE ROW LEVEL SECURITY;
ALTER TABLE role_permissions ENABLE ROW LEVEL SECURITY;
ALTER TABLE user_profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE user_fund_assignments ENABLE ROW LEVEL SECURITY;
ALTER TABLE user_business_center_assignments ENABLE ROW LEVEL SECURITY;
ALTER TABLE petty_cash_fund_assignments ENABLE ROW LEVEL SECURITY;
ALTER TABLE system_settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE approval_limits ENABLE ROW LEVEL SECURITY;
ALTER TABLE fund_adjustments ENABLE ROW LEVEL SECURITY;
ALTER TABLE cash_vouchers ENABLE ROW LEVEL SECURITY;
ALTER TABLE voucher_status_history ENABLE ROW LEVEL SECURITY;
ALTER TABLE voucher_approvals ENABLE ROW LEVEL SECURITY;
ALTER TABLE cash_voucher_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE cash_disbursements ENABLE ROW LEVEL SECURITY;
ALTER TABLE adjustments ENABLE ROW LEVEL SECURITY;
ALTER TABLE document_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE document_verifications ENABLE ROW LEVEL SECURITY;
ALTER TABLE document_requirements ENABLE ROW LEVEL SECURITY;
ALTER TABLE petty_cash_replenishments ENABLE ROW LEVEL SECURITY;
ALTER TABLE replenishment_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE replenishment_approvals ENABLE ROW LEVEL SECURITY;
ALTER TABLE replenishment_receipts ENABLE ROW LEVEL SECURITY;
ALTER TABLE petty_cash_liquidations ENABLE ROW LEVEL SECURITY;
ALTER TABLE liquidation_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE liquidation_approvals ENABLE ROW LEVEL SECURITY;
ALTER TABLE cash_counts ENABLE ROW LEVEL SECURITY;
ALTER TABLE cash_count_denominations ENABLE ROW LEVEL SECURITY;
ALTER TABLE cash_ledger ENABLE ROW LEVEL SECURITY;
ALTER TABLE documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE cash_reconciliations ENABLE ROW LEVEL SECURITY;
ALTER TABLE cash_advances ENABLE ROW LEVEL SECURITY;
ALTER TABLE cash_advance_liquidations ENABLE ROW LEVEL SECURITY;
ALTER TABLE cash_advance_returns ENABLE ROW LEVEL SECURITY;
ALTER TABLE ledger_reversals ENABLE ROW LEVEL SECURITY;
ALTER TABLE financial_adjustments ENABLE ROW LEVEL SECURITY;
ALTER TABLE transaction_overrides ENABLE ROW LEVEL SECURITY;
ALTER TABLE override_approvals ENABLE ROW LEVEL SECURITY;
ALTER TABLE control_number_sequences ENABLE ROW LEVEL SECURITY;
ALTER TABLE login_history ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit_logs ENABLE ROW LEVEL SECURITY;
ALTER TABLE notifications ENABLE ROW LEVEL SECURITY;

-- Exactly three roles remain in use. Managers receive full access.
DO $$
DECLARE
  policy_row record;
BEGIN
  FOR policy_row IN
    SELECT schemaname, tablename, policyname
    FROM pg_policies
    WHERE schemaname='pcms'
      AND left(policyname,5)='pcms_'
  LOOP
    EXECUTE format(
      'DROP POLICY %I ON %I.%I',
      policy_row.policyname,
      policy_row.schemaname,
      policy_row.tablename
    );
  END LOOP;
END
$$;

CREATE POLICY pcms_roles_manager_read ON roles FOR SELECT USING (is_pcms_manager());
CREATE POLICY pcms_users_manager_all ON users
  FOR ALL USING (is_pcms_manager())
  WITH CHECK (is_pcms_manager());
CREATE POLICY pcms_users_self_read ON users
  FOR SELECT USING (auth_user_id = auth.uid());

CREATE POLICY pcms_centers_manager_all ON business_centers
  FOR ALL USING (is_pcms_manager())
  WITH CHECK (is_pcms_manager());
CREATE POLICY pcms_categories_manager_all ON expense_categories
  FOR ALL USING (is_pcms_manager())
  WITH CHECK (is_pcms_manager());
CREATE POLICY pcms_centers_accountant_read ON business_centers
  FOR SELECT USING (is_pcms_accountant());
CREATE POLICY pcms_centers_cashier_assigned ON business_centers
  FOR SELECT USING (
    is_pcms_cashier()
    AND EXISTS (
      SELECT 1 FROM pcms.petty_cash_funds f
      WHERE f.business_center_id = business_centers.id
        AND pcms_fund_accessible(f.id)
    )
  );
CREATE POLICY pcms_categories_accountant_read ON expense_categories
  FOR SELECT USING (is_pcms_accountant());
CREATE POLICY pcms_categories_cashier_read ON expense_categories
  FOR SELECT USING (is_pcms_cashier());

-- Petty cash funds: managers and accountants have accounting access; cashiers only see assigned funds.
CREATE POLICY pcms_funds_manager_all ON petty_cash_funds
  FOR ALL USING (is_pcms_manager())
  WITH CHECK (is_pcms_manager());
CREATE POLICY pcms_funds_accountant_read ON petty_cash_funds
  FOR SELECT USING (is_pcms_accountant());
CREATE POLICY pcms_funds_cashier_assigned ON petty_cash_funds
  FOR SELECT USING (
    is_pcms_cashier() AND pcms_fund_accessible(petty_cash_funds.id)
  );

-- Vouchers: accountants may prepare/review; cashiers only access assigned-fund vouchers.
CREATE POLICY pcms_vouchers_manager_all ON cash_vouchers
  FOR ALL USING (is_pcms_manager())
  WITH CHECK (is_pcms_manager());
CREATE POLICY pcms_vouchers_accountant_all ON cash_vouchers
  FOR SELECT USING (is_pcms_accountant());
CREATE POLICY pcms_vouchers_cashier_assigned ON cash_vouchers
  FOR SELECT USING (is_pcms_cashier() AND pcms_fund_accessible(cash_vouchers.fund_id));

CREATE POLICY pcms_voucher_history_manager_all ON voucher_status_history
  FOR ALL USING (is_pcms_manager())
  WITH CHECK (is_pcms_manager());
CREATE POLICY pcms_voucher_history_accountant_read ON voucher_status_history
  FOR SELECT USING (is_pcms_accountant());
CREATE POLICY pcms_voucher_history_cashier_assigned ON voucher_status_history
  FOR SELECT USING (
    is_pcms_cashier()
    AND EXISTS (
      SELECT 1 FROM cash_vouchers v
      WHERE v.id = voucher_status_history.voucher_id
        AND pcms_fund_accessible(v.fund_id)
    )
  );

-- Replenishments, liquidations, ledger entries, documents, and audit logs use the same fund boundary.
CREATE POLICY pcms_replenishments_manager_all ON petty_cash_replenishments
  FOR ALL USING (is_pcms_manager())
  WITH CHECK (is_pcms_manager());
CREATE POLICY pcms_replenishments_accountant_all ON petty_cash_replenishments
  FOR SELECT USING (is_pcms_accountant());
CREATE POLICY pcms_replenishments_cashier_assigned ON petty_cash_replenishments
  FOR SELECT USING (
    is_pcms_cashier() AND pcms_fund_accessible(petty_cash_replenishments.fund_id)
  );

CREATE POLICY pcms_liquidations_manager_all ON petty_cash_liquidations
  FOR ALL USING (is_pcms_manager())
  WITH CHECK (is_pcms_manager());
CREATE POLICY pcms_liquidations_accountant_read ON petty_cash_liquidations
  FOR SELECT USING (is_pcms_accountant());
CREATE POLICY pcms_liquidations_cashier_assigned ON petty_cash_liquidations
  FOR SELECT USING (
    is_pcms_cashier() AND pcms_fund_accessible(petty_cash_liquidations.fund_id)
  );

CREATE POLICY pcms_ledger_manager_all ON cash_ledger
  FOR ALL USING (is_pcms_manager())
  WITH CHECK (is_pcms_manager());
CREATE POLICY pcms_ledger_accountant_read ON cash_ledger
  FOR SELECT USING (is_pcms_accountant());
CREATE POLICY pcms_ledger_cashier_assigned ON cash_ledger
  FOR SELECT USING (
    is_pcms_cashier() AND pcms_fund_accessible(cash_ledger.fund_id)
  );

CREATE POLICY pcms_documents_manager_all ON documents
  FOR ALL USING (is_pcms_manager())
  WITH CHECK (is_pcms_manager());
CREATE POLICY pcms_documents_accountant_all ON documents
  FOR SELECT USING (is_pcms_accountant());
CREATE POLICY pcms_documents_cashier_assigned ON documents
  FOR SELECT USING (
    is_pcms_cashier()
    AND (
      EXISTS (
        SELECT 1 FROM cash_vouchers v
        WHERE v.id = documents.voucher_id
          AND pcms_fund_accessible(v.fund_id)
      )
      OR EXISTS (
        SELECT 1 FROM petty_cash_replenishments r
        WHERE r.id = documents.replenishment_id
          AND pcms_fund_accessible(r.fund_id)
      )
    )
  );

CREATE POLICY pcms_audit_manager_read ON audit_logs
  FOR SELECT USING (is_pcms_manager());
CREATE POLICY pcms_audit_accountant_read ON audit_logs
  FOR SELECT USING (is_pcms_accountant());
CREATE POLICY pcms_notifications_recipient_read ON notifications
  FOR SELECT USING (recipient_id=current_app_user_id());
CREATE POLICY pcms_notifications_recipient_update ON notifications
  FOR UPDATE USING (recipient_id=current_app_user_id())
  WITH CHECK (recipient_id=current_app_user_id());

CREATE POLICY pcms_permissions_manager_read ON permissions
  FOR SELECT USING (is_pcms_manager());
CREATE POLICY pcms_role_permissions_manager_all ON role_permissions
  FOR ALL USING (is_pcms_manager()) WITH CHECK (is_pcms_manager());
CREATE POLICY pcms_role_permissions_self_read ON role_permissions
  FOR SELECT USING (role_name = current_app_role());

CREATE POLICY pcms_profiles_manager_all ON user_profiles
  FOR ALL USING (is_pcms_manager()) WITH CHECK (is_pcms_manager());
CREATE POLICY pcms_profiles_self_read ON user_profiles
  FOR SELECT USING (user_id = current_app_user_id());
CREATE POLICY pcms_user_fund_assignments_manager_all ON user_fund_assignments
  FOR ALL USING (is_pcms_manager()) WITH CHECK (is_pcms_manager());
CREATE POLICY pcms_user_fund_assignments_self_read ON user_fund_assignments
  FOR SELECT USING (user_id = current_app_user_id());
CREATE POLICY pcms_user_center_assignments_manager_all ON user_business_center_assignments
  FOR ALL USING (is_pcms_manager()) WITH CHECK (is_pcms_manager());
CREATE POLICY pcms_user_center_assignments_self_read ON user_business_center_assignments
  FOR SELECT USING (user_id = current_app_user_id());
CREATE POLICY pcms_fund_assignments_manager_all ON petty_cash_fund_assignments
  FOR ALL USING (is_pcms_manager()) WITH CHECK (is_pcms_manager());
CREATE POLICY pcms_fund_assignments_self_read ON petty_cash_fund_assignments
  FOR SELECT USING (user_id = current_app_user_id());

CREATE POLICY pcms_settings_manager_all ON system_settings
  FOR ALL USING (is_pcms_manager()) WITH CHECK (is_pcms_manager());
CREATE POLICY pcms_approval_limits_manager_all ON approval_limits
  FOR ALL USING (is_pcms_manager()) WITH CHECK (is_pcms_manager());
CREATE POLICY pcms_approval_limits_accountant_read ON approval_limits
  FOR SELECT USING (is_pcms_accountant());
CREATE POLICY pcms_fund_adjustments_manager_read ON fund_adjustments
  FOR SELECT USING (is_pcms_manager());
CREATE POLICY pcms_fund_adjustments_accountant_read ON fund_adjustments
  FOR SELECT USING (is_pcms_accountant());

CREATE POLICY pcms_voucher_approvals_fund_read ON voucher_approvals
  FOR SELECT USING (
    EXISTS (
      SELECT 1 FROM pcms.cash_vouchers v
      WHERE v.id = voucher_approvals.voucher_id AND pcms_fund_accessible(v.fund_id)
    )
  );
CREATE POLICY pcms_voucher_items_fund_read ON cash_voucher_items
  FOR SELECT USING (
    EXISTS (
      SELECT 1 FROM pcms.cash_vouchers v
      WHERE v.id = cash_voucher_items.voucher_id AND pcms_fund_accessible(v.fund_id)
    )
  );
CREATE POLICY pcms_disbursements_fund_read ON cash_disbursements
  FOR SELECT USING (
    EXISTS (
      SELECT 1 FROM pcms.cash_vouchers v
      WHERE v.id = cash_disbursements.voucher_id AND pcms_fund_accessible(v.fund_id)
    )
  );
CREATE POLICY pcms_adjustments_fund_read ON adjustments
  FOR SELECT USING (
    EXISTS (
      SELECT 1 FROM pcms.cash_vouchers v
      WHERE v.id = adjustments.voucher_id AND pcms_fund_accessible(v.fund_id)
    )
  );

CREATE POLICY pcms_document_versions_manager_read ON document_versions
  FOR SELECT USING (is_pcms_manager());
CREATE POLICY pcms_document_versions_accountant_read ON document_versions
  FOR SELECT USING (is_pcms_accountant());
CREATE POLICY pcms_document_versions_cashier_assigned ON document_versions
  FOR SELECT USING (
    EXISTS (
      SELECT 1 FROM pcms.documents d
      JOIN pcms.cash_vouchers v ON v.id = d.voucher_id
      WHERE d.id = document_versions.document_id AND pcms_fund_accessible(v.fund_id)
    )
  );
CREATE POLICY pcms_document_verifications_manager_read ON document_verifications
  FOR SELECT USING (is_pcms_manager());
CREATE POLICY pcms_document_verifications_accountant_read ON document_verifications
  FOR SELECT USING (is_pcms_accountant());
CREATE POLICY pcms_document_verifications_cashier_assigned ON document_verifications
  FOR SELECT USING (
    EXISTS (
      SELECT 1 FROM pcms.documents d
      JOIN pcms.cash_vouchers v ON v.id = d.voucher_id
      WHERE d.id = document_verifications.document_id AND pcms_fund_accessible(v.fund_id)
    )
  );
CREATE POLICY pcms_document_requirements_manager_all ON document_requirements
  FOR ALL USING (is_pcms_manager()) WITH CHECK (is_pcms_manager());
CREATE POLICY pcms_document_requirements_accountant_read ON document_requirements
  FOR SELECT USING (is_pcms_accountant());

CREATE POLICY pcms_replenishment_items_fund_read ON replenishment_items
  FOR SELECT USING (
    EXISTS (
      SELECT 1 FROM pcms.petty_cash_replenishments r
      WHERE r.id = replenishment_items.replenishment_id AND pcms_fund_accessible(r.fund_id)
    )
  );
CREATE POLICY pcms_replenishment_approvals_fund_read ON replenishment_approvals
  FOR SELECT USING (
    EXISTS (
      SELECT 1 FROM pcms.petty_cash_replenishments r
      WHERE r.id = replenishment_approvals.replenishment_id AND pcms_fund_accessible(r.fund_id)
    )
  );
CREATE POLICY pcms_replenishment_receipts_fund_read ON replenishment_receipts
  FOR SELECT USING (
    EXISTS (
      SELECT 1 FROM pcms.petty_cash_replenishments r
      WHERE r.id = replenishment_receipts.replenishment_id AND pcms_fund_accessible(r.fund_id)
    )
  );
CREATE POLICY pcms_liquidation_items_fund_read ON liquidation_items
  FOR SELECT USING (
    EXISTS (
      SELECT 1 FROM pcms.petty_cash_liquidations l
      WHERE l.id = liquidation_items.liquidation_id AND pcms_fund_accessible(l.fund_id)
    )
  );
CREATE POLICY pcms_liquidation_approvals_fund_read ON liquidation_approvals
  FOR SELECT USING (
    EXISTS (
      SELECT 1 FROM pcms.petty_cash_liquidations l
      WHERE l.id = liquidation_approvals.liquidation_id AND pcms_fund_accessible(l.fund_id)
    )
  );
CREATE POLICY pcms_cash_counts_fund_read ON cash_counts
  FOR SELECT USING (pcms_fund_accessible(cash_counts.fund_id));
CREATE POLICY pcms_count_denominations_fund_read ON cash_count_denominations
  FOR SELECT USING (
    EXISTS (
      SELECT 1 FROM pcms.cash_counts c
      WHERE c.id = cash_count_denominations.cash_count_id AND pcms_fund_accessible(c.fund_id)
    )
  );

CREATE POLICY pcms_cash_reconciliations_manager_read ON cash_reconciliations
  FOR SELECT USING (is_pcms_manager());
CREATE POLICY pcms_cash_reconciliations_accountant_read ON cash_reconciliations
  FOR SELECT USING (is_pcms_accountant());
CREATE POLICY pcms_cash_advances_fund_read ON cash_advances
  FOR SELECT USING (pcms_fund_accessible(cash_advances.fund_id));
CREATE POLICY pcms_advance_liquidations_fund_read ON cash_advance_liquidations
  FOR SELECT USING (
    EXISTS (
      SELECT 1 FROM pcms.cash_advances a
      WHERE a.id = cash_advance_liquidations.advance_id AND pcms_fund_accessible(a.fund_id)
    )
  );
CREATE POLICY pcms_advance_returns_fund_read ON cash_advance_returns
  FOR SELECT USING (
    EXISTS (
      SELECT 1 FROM pcms.cash_advances a
      WHERE a.id = cash_advance_returns.advance_id AND pcms_fund_accessible(a.fund_id)
    )
  );
CREATE POLICY pcms_ledger_reversals_manager_read ON ledger_reversals
  FOR SELECT USING (is_pcms_manager());
CREATE POLICY pcms_ledger_reversals_accountant_read ON ledger_reversals
  FOR SELECT USING (is_pcms_accountant());
CREATE POLICY pcms_ledger_reversals_cashier_read ON ledger_reversals
  FOR SELECT USING (
    EXISTS (
      SELECT 1 FROM pcms.cash_ledger l
      WHERE l.id = ledger_reversals.original_ledger_id AND pcms_fund_accessible(l.fund_id)
    )
  );
CREATE POLICY pcms_financial_adjustments_fund_read ON financial_adjustments
  FOR SELECT USING (pcms_fund_accessible(financial_adjustments.fund_id));

CREATE POLICY pcms_overrides_manager_read ON transaction_overrides
  FOR SELECT USING (is_pcms_manager());
CREATE POLICY pcms_overrides_accountant_read ON transaction_overrides
  FOR SELECT USING (is_pcms_accountant());
CREATE POLICY pcms_override_approvals_manager_read ON override_approvals
  FOR SELECT USING (is_pcms_manager());
CREATE POLICY pcms_override_approvals_accountant_read ON override_approvals
  FOR SELECT USING (is_pcms_accountant());
CREATE POLICY pcms_sequences_manager_read ON control_number_sequences
  FOR SELECT USING (is_pcms_manager());
CREATE POLICY pcms_login_history_manager_read ON login_history
  FOR SELECT USING (is_pcms_manager());

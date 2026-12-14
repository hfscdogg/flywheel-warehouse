-- stg_qbo__vendor_credits — latest record per QuickBooks Online vendor credit.
-- Grain: one row per vendor_credit_id.
-- Source: raw_qbo.vendorcredit (append-only; payload = full QBO v3 record).
--
-- Added 2026-12-14. QuickBooks' balance sheet A/P is open bills LESS the
-- vendor credits not yet applied to a bill; the warehouse had only the
-- bills, so its A/P ran high (Stacy's reconciliation of Dec 13).
CREATE OR REPLACE TABLE staging.stg_qbo__vendor_credits
OPTIONS (description = """
QuickBooks vendor credits, one row per credit: money a vendor owes us back, usually applied against a later bill. balance is the part not yet applied; open bills (stg_qbo__bills.balance) less open vendor credits is the accounts payable QuickBooks shows on its balance sheet. Credits deleted in QuickBooks are left out. Amounts USD, positive.
""")
AS
WITH latest AS (
  SELECT payload, _source_id, _loaded_at
  FROM raw_qbo.vendorcredit
  WHERE _source_id IS NOT NULL
  QUALIFY ROW_NUMBER() OVER (
    PARTITION BY _source_id
    ORDER BY _modified_at DESC NULLS LAST, _loaded_at DESC
  ) = 1
  -- Newest version is a deletion tombstone: the record is gone from QBO.
  AND IFNULL(JSON_VALUE(payload, '$.status'), '') != 'Deleted'
)
SELECT
  _source_id                                                  AS vendor_credit_id,
  JSON_VALUE(payload, '$.DocNumber')                          AS doc_number,
  SAFE_CAST(JSON_VALUE(payload, '$.TxnDate') AS DATE)         AS txn_date,
  JSON_VALUE(payload, '$.VendorRef.value')                    AS vendor_id,
  JSON_VALUE(payload, '$.VendorRef.name')                     AS vendor_name,
  SAFE_CAST(JSON_VALUE(payload, '$.TotalAmt') AS NUMERIC)     AS total_amount,
  SAFE_CAST(JSON_VALUE(payload, '$.Balance') AS NUMERIC)      AS balance,
  JSON_VALUE(payload, '$.PrivateNote')                        AS memo,
  SAFE_CAST(JSON_VALUE(payload, '$.MetaData.CreateTime') AS TIMESTAMP)      AS created_at,
  SAFE_CAST(JSON_VALUE(payload, '$.MetaData.LastUpdatedTime') AS TIMESTAMP) AS modified_at,
  _loaded_at                                                  AS loaded_at
FROM latest;

ALTER TABLE staging.stg_qbo__vendor_credits ALTER COLUMN vendor_credit_id
  SET OPTIONS (description = "QuickBooks vendor credit id; the key.");
ALTER TABLE staging.stg_qbo__vendor_credits ALTER COLUMN doc_number
  SET OPTIONS (description = "The vendor's credit memo number as entered.");
ALTER TABLE staging.stg_qbo__vendor_credits ALTER COLUMN txn_date
  SET OPTIONS (description = "Credit date.");
ALTER TABLE staging.stg_qbo__vendor_credits ALTER COLUMN vendor_id
  SET OPTIONS (description = "Vendor giving the credit; joins to stg_qbo__vendors.");
ALTER TABLE staging.stg_qbo__vendor_credits ALTER COLUMN vendor_name
  SET OPTIONS (description = "Vendor display name.");
ALTER TABLE staging.stg_qbo__vendor_credits ALTER COLUMN total_amount
  SET OPTIONS (description = "Credit total, USD, positive.");
ALTER TABLE staging.stg_qbo__vendor_credits ALTER COLUMN balance
  SET OPTIONS (description = "Part of the credit not yet applied to a bill, USD. Subtract from open bill balances to get A/P as QuickBooks reports it.");
ALTER TABLE staging.stg_qbo__vendor_credits ALTER COLUMN memo
  SET OPTIONS (description = "Memo (private note) on the credit, as entered.");
ALTER TABLE staging.stg_qbo__vendor_credits ALTER COLUMN created_at
  SET OPTIONS (description = "When the record was created in the source system (UTC).");
ALTER TABLE staging.stg_qbo__vendor_credits ALTER COLUMN modified_at
  SET OPTIONS (description = "When the record was last changed in the source system (UTC).");
ALTER TABLE staging.stg_qbo__vendor_credits ALTER COLUMN loaded_at
  SET OPTIONS (description = "When this record was last loaded into the warehouse (UTC).");

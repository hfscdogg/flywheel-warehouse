-- stg_qbo__deleted — every QuickBooks record the warehouse once held that has
-- since been deleted in QuickBooks, with what it last looked like.
-- Grain: one row per (entity, record_id).
-- Source: every raw_qbo entity table. A deletion lands there as a tombstone
-- (payload.status = 'Deleted'), from the nightly change data capture or a
-- --reconcile-deletes run (pipelines/qbo/ingest.py). Every other stg_qbo__
-- model drops a record whose newest version is a tombstone; this is where
-- they went, so a total that moved can be explained.
CREATE OR REPLACE TABLE staging.stg_qbo__deleted
OPTIONS (description = """
QuickBooks records deleted in QuickBooks after the warehouse loaded them: bills, vendor credits, invoices, payments, estimates, purchase orders, purchases, and the rare list record (customer, vendor, item, account) that is truly removed. One row per record, with what it last looked like before deletion. The other stg_qbo__ tables already leave these out; read this to see what was removed and why a total changed. A voided transaction is NOT here: voiding keeps the record with a zero balance.
""")
AS
WITH raw AS (
  SELECT 'Bill' AS entity, payload, _source_id, _modified_at, _loaded_at FROM raw_qbo.bill
  UNION ALL
  SELECT 'VendorCredit' AS entity, payload, _source_id, _modified_at, _loaded_at FROM raw_qbo.vendorcredit
  UNION ALL
  SELECT 'Invoice' AS entity, payload, _source_id, _modified_at, _loaded_at FROM raw_qbo.invoice
  UNION ALL
  SELECT 'Payment' AS entity, payload, _source_id, _modified_at, _loaded_at FROM raw_qbo.payment
  UNION ALL
  SELECT 'Estimate' AS entity, payload, _source_id, _modified_at, _loaded_at FROM raw_qbo.estimate
  UNION ALL
  SELECT 'PurchaseOrder' AS entity, payload, _source_id, _modified_at, _loaded_at FROM raw_qbo.purchaseorder
  UNION ALL
  SELECT 'Purchase' AS entity, payload, _source_id, _modified_at, _loaded_at FROM raw_qbo.purchase
  UNION ALL
  SELECT 'Customer' AS entity, payload, _source_id, _modified_at, _loaded_at FROM raw_qbo.customer
  UNION ALL
  SELECT 'Vendor' AS entity, payload, _source_id, _modified_at, _loaded_at FROM raw_qbo.vendor
  UNION ALL
  SELECT 'Item' AS entity, payload, _source_id, _modified_at, _loaded_at FROM raw_qbo.item
  UNION ALL
  SELECT 'Account' AS entity, payload, _source_id, _modified_at, _loaded_at FROM raw_qbo.account
),
versions AS (
  SELECT
    entity, _source_id, payload, _modified_at, _loaded_at,
    IFNULL(JSON_VALUE(payload, '$.status'), '') = 'Deleted' AS is_tombstone,
    ROW_NUMBER() OVER (
      PARTITION BY entity, _source_id
      ORDER BY _modified_at DESC NULLS LAST, _loaded_at DESC
    ) AS rn
  FROM raw
  WHERE _source_id IS NOT NULL
),
gone AS (
  SELECT entity, _source_id, _modified_at AS deleted_at,
         JSON_VALUE(payload, '$._flywheel_deleted_by') AS found_by
  FROM versions
  WHERE rn = 1 AND is_tombstone
),
last_seen AS (
  SELECT entity, _source_id, payload
  FROM versions
  WHERE NOT is_tombstone
  QUALIFY ROW_NUMBER() OVER (PARTITION BY entity, _source_id ORDER BY rn) = 1
)
SELECT
  g.entity                                                          AS entity,
  g._source_id                                                      AS record_id,
  g.deleted_at                                                      AS deleted_at,
  g.found_by                                                        AS found_by,
  JSON_VALUE(s.payload, '$.DocNumber')                              AS doc_number,
  SAFE_CAST(JSON_VALUE(s.payload, '$.TxnDate') AS DATE)             AS txn_date,
  COALESCE(JSON_VALUE(s.payload, '$.VendorRef.name'),
           JSON_VALUE(s.payload, '$.CustomerRef.name'),
           JSON_VALUE(s.payload, '$.EntityRef.name'),
           JSON_VALUE(s.payload, '$.DisplayName'),
           JSON_VALUE(s.payload, '$.Name'))                         AS name,
  SAFE_CAST(JSON_VALUE(s.payload, '$.TotalAmt') AS NUMERIC)         AS total_amount,
  SAFE_CAST(JSON_VALUE(s.payload, '$.Balance') AS NUMERIC)          AS last_balance,
  JSON_VALUE(s.payload, '$.PrivateNote')                            AS memo
FROM gone AS g
LEFT JOIN last_seen AS s USING (entity, _source_id);

ALTER TABLE staging.stg_qbo__deleted ALTER COLUMN entity
  SET OPTIONS (description = "QuickBooks record type: Bill, VendorCredit, Invoice, Payment, Estimate, PurchaseOrder, Purchase, Customer, Vendor, Item or Account.");
ALTER TABLE staging.stg_qbo__deleted ALTER COLUMN record_id
  SET OPTIONS (description = "QuickBooks id of the deleted record (bill_id, invoice_id and so on in the other stg_qbo__ tables).");
ALTER TABLE staging.stg_qbo__deleted ALTER COLUMN deleted_at
  SET OPTIONS (description = "When it was deleted (UTC) if change data capture saw it; otherwise when a reconcile run found it missing, which can be long after the deletion.");
ALTER TABLE staging.stg_qbo__deleted ALTER COLUMN found_by
  SET OPTIONS (description = "How the warehouse learned of the deletion: cdc (nightly change data capture) or reconcile (a lookup of every record by id).");
ALTER TABLE staging.stg_qbo__deleted ALTER COLUMN doc_number
  SET OPTIONS (description = "Doc number the record last had (vendor invoice number for a bill). Null for list records.");
ALTER TABLE staging.stg_qbo__deleted ALTER COLUMN txn_date
  SET OPTIONS (description = "Transaction date the record last had. Null for list records.");
ALTER TABLE staging.stg_qbo__deleted ALTER COLUMN name
  SET OPTIONS (description = "Vendor or customer on the transaction, or the list record's own name.");
ALTER TABLE staging.stg_qbo__deleted ALTER COLUMN total_amount
  SET OPTIONS (description = "Total the transaction last had, USD.");
ALTER TABLE staging.stg_qbo__deleted ALTER COLUMN last_balance
  SET OPTIONS (description = "Open balance it last had before deletion, USD: what used to be counted as owed (bill) or receivable (invoice) and no longer is.");
ALTER TABLE staging.stg_qbo__deleted ALTER COLUMN memo
  SET OPTIONS (description = "Memo (private note) the record last had.");

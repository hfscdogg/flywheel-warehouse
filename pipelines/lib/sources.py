"""Per-source settings — code as config, reviewed like everything else.

A client on different sources edits DATASETS_RAW in client.env; a source
missing there is skipped by its pipeline. Entity lists here are the Flywheel
defaults and grow as marts need more inputs.
"""

ZOHO = {
    # Zoho CRM REST API. v2 record endpoints return full records without a
    # fields param and honor If-Modified-Since for incremental pulls.
    "api_version": "v2",
    "default_accounts_host": "accounts.zoho.com",  # .eu/.in/... per data center
    # Events is the API name of the Meetings module. Technicians log the hours
    # they work as meetings on a deal ("Duration (Man Hrs)"); Zoho CRM, not
    # D-Tools, is where hours worked live.
    "modules": ["Leads", "Contacts", "Accounts", "Deals", "Events", "Cases"],
    "id_field": "id",
    "modified_field": "Modified_Time",
    "page_size": 200,
}

ZOHO_BILLING = {
    # Zoho Billing (formerly Zoho Subscriptions) REST API v1. Same OAuth
    # refresh-token flow as Zoho CRM but a DIFFERENT scope family
    # (ZohoSubscriptions.*), so it gets its own client/refresh-token secrets;
    # the token response's api_domain pins the data center.
    # Every call needs the org header X-com-zoho-subscriptions-organizationid
    # (ZOHO_BILLING_ORG_ID env var).
    # List endpoints paginate with page/per_page and report continuation via
    # page_context.has_more_page; each entity wraps its list under its own
    # plural key and carries its own id field.
    # Full pull every run: the whole subscription book is small (~2k rows),
    # and it keeps cancelled/expired records in sync, which a modified-time
    # incremental would miss.
    "api_path": "billing/v1",
    "org_header": "X-com-zoho-subscriptions-organizationid",
    "entities": [
        {"name": "subscriptions", "path": "subscriptions",
         "list_key": "subscriptions", "id_field": "subscription_id"},
        {"name": "customers", "path": "customers",
         "list_key": "customers", "id_field": "customer_id"},
    ],
    "modified_field": "last_modified_time",
    "page_size": 200,
}

DTOOLS = {
    # D-Tools Cloud API, verified against the live API reference
    # (https://dtcloudapi.d-tools.cloud/apidocs/index.html, linked from
    # https://docs.d-tools.cloud/en/collections/7640732-cloud-api-documentation).
    # Auth is TWO headers: the account's API key in X-API-Key, PLUS a fixed
    # Basic Authorization value D-Tools publishes in its public docs ("this is
    # the only one that works"), shared across all tenants.
    # BOTH are read from Secret Manager at run time, like every other source's
    # credentials, and neither is written here. The Basic value being public
    # is an argument about its blast radius, not a reason to hold a
    # credential in the repo: it still authenticates a request, it still ends
    # up in every clone and every fork of this history, and the one place it
    # cannot be rotated from is a source file. Secret names, not secrets.
    # Endpoints are RPC-style (/api/v1/<Entity>/Get<Entities>). List
    # endpoints paginate with page/pageSize (server default 20) and wrap the
    # list under an entity-named key ('opportunities', 'projects') plus a
    # total count — hence per-entity list_key. GetQuotes is the exception
    # (verified live): it REQUIRES opportunityId (400 without it, despite the
    # spec marking it optional) and returns a bare array, so quotes are
    # fetched per opportunity id (per_opportunity).
    # Full pull every run (small data volumes); incremental can come later.
    "base_url": "https://dtcloudapi.d-tools.cloud",
    "api_key_secret": "flywheel-dtools-api-key",
    "auth_basic_secret": "flywheel-dtools-auth-basic",
    "entities": [
        {"name": "opportunities", "path": "/api/v1/Opportunities/GetOpportunities",
         "list_key": "opportunities"},
        # Projects before quotes: quotes are one call per opportunity, the
        # long phase, and a stall there should not cost the projects load.
        {"name": "projects", "path": "/api/v1/Projects/GetProjects",
         "list_key": "projects"},
        {"name": "quotes", "path": "/api/v1/Quotes/GetQuotes",
         "per_opportunity": True},
    ],
    "id_field": "id",
    "modified_field": "modifiedDate",
    "page_size": 20,
}

DTOOLS_V2 = {
    # D-Tools Cloud API v2 (https://dtools.mintlify.app, OpenAPI
    # /api-reference/openapi.v2.json), read 2026-09-25. Separate from DTOOLS
    # above: a different host, a different auth, and the only D-Tools API
    # that exposes cost. v1's list endpoints carry no cost field at all, which
    # is why kpi_project_margin has had no margin.
    #
    # Auth is Microsoft Entra External ID, DELEGATED ("DirectAPI" public
    # client): a person signs in once as the D-Tools service user by device
    # code (python -m pipelines.dtools.signin), the refresh token goes straight
    # to Secret Manager, and each run trades it for an access token. Entra may
    # hand back a new refresh token on any refresh; it is written back before
    # anything else can fail, exactly as QBO's is. There is no client secret:
    # the client id is D-Tools' public app id. Tenant, client id, scope and
    # account id are per-environment values D-Tools issues; they are not
    # secret and live in client.env (DTOOLS_V2_*), not here.
    #
    # VERIFY on the first live run: every shape below is from the spec, none
    # observed. Staging models wait for that run's payloads (read by probe).
    "base_url_default": "https://api.d-tools.cloud/api/v2",
    "refresh_secret": "flywheel-dtools-v2-refresh-token",
    # D-Tools (2026-09-30): pageSize tops out at 500; no rate limit on reads
    # yet but one is coming, so stay under 4-5 concurrent requests and back
    # off on 429. The ingest makes one request at a time, and web.session()
    # retries 429 with backoff and honors Retry-After.
    "page_size": 100,
    # Changed-since lists whose rows need a per-id GET for the fields that
    # matter: a project's cost and margin sit on its proposal data, a purchase
    # order's unitCost and projectId on its products.
    "projects": {"list_path": "/projects", "list_key": "projects",
                 "total_key": "totalProjects",
                 "detail_path": "/projects/{id}/proposal/data",
                 # IncludeSummary carries cost/margin; the labor summary
                 # splits labor cost by labor type.
                 "detail_params": {"IncludeSummary": "true",
                                   "IncludeLaborSummary": "true"},
                 # The proposal info is the only place a project's quote
                 # number appears, and the quote number is the only key
                 # D-Tools shares with Zoho CRM (a deal's QB_Estimate_Num).
                 "info_path": "/projects/{id}/proposal"},
    "purchase_orders": {"list_path": "/purchase-orders",
                        "list_key": "purchaseOrders",
                        "total_key": "totalPurchaseOrders",
                        "detail_path": "/purchase-orders/{id}"},
    # A project's billing: the invoices (payment requests) sent from D-Tools
    # and its change orders, one GET each per project (spec read 2026-11-20:
    # GET /projects/{id}/invoices and /projects/{id}/change-orders, both a
    # V2ListResponse with an `items` array and no paging or changed-since
    # parameter). An invoice carries number, status, amount, tax, totalAmount,
    # paidAmount, paidDate, dueDate, billingDate, sharedOn, viewedOn and the
    # accounting system's integrationNumber; its paymentPaymentTerms lines
    # name the change order each part bills. There is no separate list of
    # payment transactions and no log of emails sent.
    #
    # Nothing documented says a paid invoice moves its project's
    # modifiedDate, so the changed-since list cannot be trusted to surface a
    # payment. pipelines/dtools/v2.py due_for_sweep decides which projects
    # are asked again each night; recheck_days is how long the quietest
    # project (completed, unchanged, nothing owed) waits between looks.
    #
    # VERIFY on the first live run, as above: shapes are from the spec.
    "billing": {"invoices_path": "/projects/{id}/invoices",
                "change_orders_path": "/projects/{id}/change-orders",
                "items_key": "items",
                "recheck_days": 7},
    # No time entries: D-Tools records hours sold, not hours worked. Hours
    # worked are Zoho CRM meetings (ZOHO["modules"], Events).
}

ALARMDOTCOM = {
    # Alarm.com Partner Portal Web API (https://alarmadmin.alarm.com/PartnerApi,
    # reference at /PartnerApi/help/docs/v1/, read 2026-11-04). Auth is an
    # OAuth password grant on /AdminApiAccess/token (see the ingest's Token).
    # There is no bulk customer read: GET /v1/customers lists the ids a rep
    # can see (filtered by searchParameters.dealerId), and GET
    # /v1/customers/{id} returns one full CustomerModel. GET on
    # /v1/dealers/{id}/customers, the intro page's example, answers 405.
    # Rep permissions gate visibility: properties a rep cannot see come back
    # null rather than erroring.
    "token_url": "https://alarmadmin.alarm.com/AdminApiAccess/token",
    "base_url": "https://alarmadmin.alarm.com/PartnerApi",
    "api_version": "v1",
    "entities": [
        {"name": "customers", "id_field": "customerId"},
    ],
    "modified_field": None,  # no modified timestamp documented; full pull
    "page_size": 100,        # ids per list page; the maximum is not documented
    "pause_s": 0.1,          # between per-customer reads; no rate limit is documented
}

QBO = {
    # QuickBooks Online v3 query API, incremental on MetaData.LastUpdatedTime.
    "base_url": "https://quickbooks.api.intuit.com",
    "token_url": "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer",
    "minorversion": "75",
    # Purchase is money out that is not a vendor bill: card charges, checks,
    # cash. Without it, spend by account only sees what was invoiced to us.
    # VendorCredit (2026-12-14): an unapplied vendor credit lowers A/P on
    # QuickBooks' balance sheet, so open bills alone overstate what we owe.
    "entities": [
        "Customer", "Vendor", "Item", "Account",
        "Estimate", "Invoice", "Bill", "Payment", "PurchaseOrder", "Purchase",
        "VendorCredit",
    ],
    "id_field": "Id",
    "modified_field": "MetaData.LastUpdatedTime",
    "page_size": 1000,
}

ISOLVED = {
    # iSolved, the payroll and time system Livewire reaches through Dominion
    # Payroll: who clocked how many hours, by day and pay item. The same REST
    # API the weekly utilization email reads (hfscdogg/forecast-utilization,
    # deluge/fetch_isolved_timecards.dg, verified live 2026-08-14).
    # Auth is an OAuth client-credentials grant: POST /api/token with the
    # client id and secret as HTTP Basic.
    # Timecards: GET /api/clients/{client}/legals/{legal}/timecardData with
    # startDate/endDate as full datetimes and a page parameter; the list
    # comes back under "results", one record per employee
    # (employeeFirstName, employeeLastName, timecardData[] of day records,
    # each with payItems[] of payItemName and payItemHours).
    # The client and legal ids in the path are identifiers the payroll
    # provider issues, not secrets; they live in client.env (ISOLVED_*).
    #
    # Pulled ONE DAY PER REQUEST, so the day a record belongs to is the day
    # that was asked for: the name of the date field inside a day record was
    # never written down, and a guess there would file hours under the wrong
    # day without failing.
    #
    # VERIFY on the first live run: the page parameter's first value (0 or
    # 1) and whether a one-day window returns only that day. The ingest
    # tolerates either paging; the window is checked by comparing a week's
    # hours with the utilization email's Hours Worked.
    "default_base_url": "https://dominionpayroll.net/rest",
    "token_path": "/api/token",
    "timecard_path": "/api/clients/{client}/legals/{legal}/timecardData",
    # timecards: one row per employee per day pulled. timecard_days: one row
    # per day pulled, so staging can tell a day whose timecards were all
    # removed from a day that was not asked for.
    "entities": [{"name": "timecards"}, {"name": "timecard_days"}],
    # A timecard can be corrected until its pay period is processed, so each
    # night re-pulls this many days back. Five weeks covers a two-week pay
    # period and its corrections.
    "lookback_days": 35,
    "batch_days": 31,   # days landed per load, so a long backfill keeps its progress
    "max_pages": 20,    # per day; a whole company's day fits in one or two
    "pause_s": 0.1,     # between requests; no rate limit is documented
}

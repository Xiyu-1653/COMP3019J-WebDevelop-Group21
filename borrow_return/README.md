# Borrowing and returns

This package provides the services used by the shared Flask desk routes. Run commands from the repository root.

## Run locally

Install the dependencies in the existing Python environment.

```powershell
python -m pip install -r requirements.txt
```

Configure DATABASE_URL in the root .env file, following .env.example. All modules use common/db.py and the same database connection. The existing DB_HOST, DB_PORT, DB_USER, DB_PASSWORD and DB_NAME environment variables are also supported. DATABASE_URL takes priority.

For the previously prepared local demo database, set the following in PowerShell. Enter the local MySQL credentials in the prompt.

```powershell
$credential = Get-Credential -UserName root -Message "Enter local MySQL credentials"
$env:DB_HOST = "127.0.0.1"
$env:DB_PORT = "3306"
$env:DB_USER = $credential.UserName
$env:DB_PASSWORD = $credential.GetNetworkCredential().Password
$env:DB_NAME = "knowbook_c_demo"
python -m flask --app app run --debug
```

Open http://127.0.0.1:5000/ and select Circulation desk. The home page shows connected for borrowing and returns. The desk is available at /desk.

Use the existing project schema and seed data. Running scripts/init_db.py resets the configured database, so use it only when a reset is intended.

## Service interface

- reader_desk_context(reader_id, query) loads searchable copies and personal active loans.
- admin.load_records(...) loads the librarian list with filters and pagination.
- borrow(reader_id, barcode, librarian_id) validates borrowing eligibility and commits the loan and copy changes together.
- return_copy(barcode, reader_id=None, loan_id=None) closes the loan, assigns the item to the first waiting reservation if present, and commits all changes together. It returns the reservation ID, or None when no reader is waiting.

The shared routes in app/blueprints/desk.py call these functions. The desk page uses app/templates/desk/index.html and extends the shared base template.

## Demonstration

Readers can borrow from a title's copy table or search on Desk. The administrator
Desk opens the all-reader loan list immediately. Use its assisted-borrowing button
with an exact username or reader ID and barcode; use Return for reader on a loan
row. Both types of return keep reader history and copy availability consistent.
Readers with overdue loans or unpaid fees must resolve both blocks before borrowing.

## Reader renewals

Readers open My loans to see their current and past loans. Renewal services and queries are in borrow_return/renewal.py, adapted from the login branch's account implementation. The live page template is app/templates/account/loans.html.

A reader can renew their own open loan once, up to and including the due time, when no reservation is waiting for that title. The server checks these conditions again on submission. It extends the existing due date by the reader category's normal borrowing period: 14, 30 or 60 days. The loan's renewal_count becomes 1.

The copy and loan are locked during renewal to serialize competing return and renewal operations. The conditional update also rejects already renewed, returned or expired loans.

## Overdue fees

Each overdue loan receives a single fixed charge from system_config.overdue_fee_amount (5.00 in the seed data). The charge is not a daily rate. An open loan is overdue when due_at is earlier than the current database time. A returned loan qualifies when returned_at is later than due_at.

Returning an item generates any missing overdue charges for that copy in the same transaction as the return and reservation allocation. Librarians can also open Overdue and select Generate overdue fees to process all missing charges, including unreturned overdue loans. There is no scheduled background task.

The database's unique (loan_id, reason) key prevents duplicate overdue fees. Existing amounts and paid/cancelled statuses are preserved. No schema change is needed for the project's current schema.

Readers see their own records through My loans > Fee history. Fees are generated on late return or the librarian's generation action. Librarians can record offline payment on the Overdue and fees page.

## Reader self-service desk

All reader categories can open Desk from the navigation. Search by title keyword,
full title, author or exact barcode, then borrow an available physical copy.
The desk lists only the signed-in reader's active loans with Return buttons.
Borrower identity comes from the session; readers cannot return other readers' loans.
The librarian desk and overdue administration retain their existing behavior.

### Existing database upgrade

Apply `database/04_self_service.sql` once to each existing database, without resetting
or reseeding it. This makes `loan.librarian_id` nullable: NULL records a self-service
checkout; librarian-assisted loans still record the librarian ID. New installations
already have this definition in `database/01_schema.sql`.

The database configured for this development session was upgraded on 2026-11-27.
Other team databases need the same migration before using self-service checkout.

### Concurrency verification

Checkout locks the physical copy with `SELECT ... FOR UPDATE`, validates reader
eligibility under the reader lock, and commits loan creation and copy status together.
The existing unique open-loan constraint provides a second database safeguard.
Active-loan eligibility queries use locking reads so a concurrent checkout by the same
reader cannot validate limits against an older transaction snapshot.
Return checks ownership while holding the copy lock, then closes the loan, generates
fees and allocates any waiting reservation in the existing transaction.

Run the existing suite with `python -m unittest discover -v`.
For a real database contention test after applying the migration:

```powershell
$env:RUN_CIRCULATION_DB_TESTS = '1'
python -m unittest tests.test_circulation_concurrency -v
Remove-Item Env:RUN_CIRCULATION_DB_TESTS
```

This test creates two temporary readers and one title/copy, races their checkouts,
checks that exactly one succeeds, checks return ownership, and deletes its fixture
rows in cleanup. Run against a development database.

## Checkout integration and offline fee settlement

`borrow_return/collection.py` provides reservation checkout using the ordinary
borrowing eligibility checks: category periods, distinct-title limits, overdue
loans and unpaid fees. It accepts an existing ready reservation and verifies its
collection deadline and reserved copy. The reservation module's existing service
entry point delegates checkout here; cancellation and expiration stay unchanged.
The legacy loan_days argument is accepted but ignored. The signed-in librarian
and the reader category determine the checkout identity and period.

Reservation creation, queue management and reservation pages remain owned by the
reservation module. No new reservation buttons or creation service are included.
The existing /desk/collect endpoint now requires CSRF and uses session identity;
the reservation owner can connect a confirmation form to it using reservation_id
and csrf_token. Neither librarian_id nor loan_days should be submitted.

Overdue and fees offers Confirm offline payment for unpaid overdue fees. This
records payment already received outside the website; it is not online payment.
Existing amounts and records are retained. Repeated confirmation is harmless and
cancelled fees cannot be paid. Paying does not remove a separate overdue-loan block.

No dependency installation or database migration is needed.

```powershell
python -m unittest tests.test_circulation_actions tests.test_borrow_return tests.test_reservations tests.test_routes tests.test_account -v
$env:RUN_CIRCULATION_DB_TESTS = '1'
python -m unittest tests.test_circulation_workflow tests.test_circulation_concurrency -v
Remove-Item Env:RUN_CIRCULATION_DB_TESTS
```

The workflow integration test prepares an existing ready reservation as a fixture,
checks failed checkout preserves it, records payment, and checks category-based
collection and return. Fixture rows are deleted in finally. Use a development DB.

## Librarian desk: all loan records

The librarian /desk landing page now lists all readers' loans, newest first,
with reader username/ID, book title, barcode, borrowed/due/returned dates and status.
The schema currently has username rather than a separate student full-name field;
the desk displays that existing account identity and supports all reader categories.
An open loan displays Not returned. Status is Returned for closed loans, Overdue
for open past-due loans, otherwise Borrowed. Records have 20-row pagination and
reader, book/barcode and status filters.

The collapsed assisted-checkout form accepts an exact username or numeric reader
ID plus barcode. Exact username takes precedence if an account name is numeric.
It invokes the same borrowing service and category limits as the previous desk.
The Return for reader action binds a loan_id and rechecks it under the copy lock,
so a stale action cannot close a subsequent loan of the same copy. Return still
uses the existing overdue-fee and reservation-allocation transaction.
Both new admin actions require librarian access and CSRF tokens. Changes appear
in the existing reader loan views on their next request; no separate data copy or
push notification is required. Reader Desk and title-page checkout stay available.
No database migration or new dependency is required.

Test the desk with `python -m unittest tests.test_admin_desk -v`.
The opt-in workflow integration test also checks an assisted loan in the reader's
active list, then an assisted return in the reader's history and administrator list.


## Reliability and method guide

All Desk POST actions require a session CSRF token. Reader return forms include a
loan_id as well as a barcode. The route requires a positive loan_id; the service
checks the owner and current loan under the copy lock. An old form cannot close a
later loan, even when the same person re-borrows the same copy.

The due-time rule is consistent: a loan is overdue only when due_at < NOW(). At
the exact deadline it is still on time and may be renewed. A return at that exact
time receives no overdue fee. Database time is the source of truth.

Methods to explain in a presentation:

- service._lock_reader: serialize simultaneous checkouts for the same reader.
- service._lock_copy: serialize operations on the same physical copy.
- service._issue_loan: check borrowing rules, insert a loan and mark its copy borrowed.
- service.return_copy: verify ownership/loan ID, close a loan, allocate reservations,
  generate fees and commit these changes together.
- transactions.transaction: supply a connection/cursor and explicitly roll back any
  failed write. A lock conflict becomes DatabaseBusyError; other database failures
  become DatabaseResultUnknownError. Successful operations explicitly commit in
  their own service, so the commit point stays easy to see.
- desk._show_write_error: display business/busy/uncertain errors consistently and
  keep unexpected technical details in server logs.

There are no automatic write retries. After a rolled-back deadlock or lock timeout,
the user can retry. After a disconnect or uncertain commit, the user must refresh
loans/records to check whether the action succeeded before submitting again.
The old barcode-first administrator desk query helpers have been removed.

```powershell
python -m unittest tests.test_circulation_protection tests.test_routes tests.test_borrow_return tests.test_admin_desk tests.test_title_checkout tests.test_circulation_actions tests.test_account tests.test_reservations -v
$env:RUN_CIRCULATION_DB_TESTS = '1'
python -m unittest tests.test_circulation_races tests.test_circulation_workflow tests.test_circulation_concurrency -v
Remove-Item Env:RUN_CIRCULATION_DB_TESTS
```

Real-database tests use temporary fixture rows and clean them up. They cover one
copy contested by two readers, one reader near the borrowing limit, simultaneous
returns, a stale return after re-borrowing, renewal racing return, rollback after
fee generation fails, a real lock timeout followed by a successful retry, and the
exact due-time boundary. These tests are not a large-user load benchmark.

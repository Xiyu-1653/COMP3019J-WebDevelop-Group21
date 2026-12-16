# Know Book

COMP3019J Group 21 library management website.

The database lives in this repository as SQL files. After the team points `DATABASE_URL` at **one shared MySQL instance**, every member sees the same records.

## Database files

| File | Purpose |
|------|---------|
| `database/01_schema.sql` | Tables, keys, checks, indexes, triggers |
| `database/02_seed.sql` | Demo users, 8 starter titles, copies, loans, reservations, fees |
| `database/03_books.sql` | Extra 100 titles (id 9–108) and 210 copies; `cover_url` is `/static/covers/{isbn}.jpg` |
| `app/static/covers/` | Cover image files served by the Flask app |
| `scripts/init_db.py` | Creates/resets the database from those files |
| `scripts/fetch_books.py` | Regenerates `03_books.sql` from Open Library (optional) |

## Shared MySQL (recommended for the team)

1. Create one MySQL 8 database that all four members can reach (module server, Aiven, Railway, or similar).
2. Copy `.env.example` to `.env` and set the same URL for everyone:

   ```
   DATABASE_URL=mysql+pymysql://USER:PASSWORD@HOST:3306/knowbook
   ```

   Do not commit `.env`.
3. One member initialises the schema and sample data:

   ```
   pip install -r requirements.txt
   python scripts/init_db.py
   ```

Running `init_db.py` again drops Know Book tables and reloads the sample data.

For an existing database without `user.graduation_date`, run
`database/05_graduation.sql` once instead of resetting the database.
Set the expected date in MySQL for each student, for example:

```sql
UPDATE user SET graduation_date = '2027-06-30'
WHERE username = 'example_student' AND reader_category IN ('undergraduate', 'postgraduate');
```

My Library shows a reminder from 30 days before graduation. New loans and
renewals stop 14 days before graduation; earlier transactions cannot set a
due time later than 23:59:59 on graduation day (database time). Changing the
date does not rewrite existing loans. Staff and students with no date retain
the normal rules.

## Demo accounts

Password for every seed account: `KnowBook123`

| Username | Role | Notes |
|----------|------|--------|
| `librarian` | librarian | Desk and inventory |
| `alice` | undergraduate | Current loan; waiting in an Algorithms queue |
| `bob` | postgraduate | Overdue loan and unpaid fee |
| `carol` | teaching staff | Current 60-day loan |
| `dave` | undergraduate | Reserved copy waiting for collection |
| `eve` | undergraduate | Current loan on Algorithms |
| `grad20` | postgraduate | Graduation in 20 days at setup; a 30-day loan is capped at graduation |
| `grad10` | undergraduate | Graduation in 10 days at setup; checkout and renewal are closed |

These are fixed dates relative to the day the demo accounts are created.
On an existing local demo database, use the graduation demo INSERT in
`database/02_seed.sql` once after migration. Do not rerun the entire seed file.

## Run the website

There is one Flask application. From the repository root:

```powershell
pip install -r requirements.txt
python -m flask --app app run --debug
```

Open http://127.0.0.1:5000/

`app/blueprints/` handles HTTP routes. `app/services/` holds catalogue, circulation, reservation and account rules. `app/db.py` is the only database connection entry. Templates live under `app/templates/`, and CSS, JavaScript and covers live under `app/static/`.

## Pages
|------|--------|
| Home | `/` |
| Login | `/login` |
| My Library (reader landing page) | `/my` |
| Catalogue | `/catalogue` |
| Title | `/title/<id>` |
| My loans | `/my/loans` |
| My reservations | `/my/reservations` |
| My reviews | `/my/reviews` |
| Book reviews | `/titles/<id>/reviews` |
| Account settings | `/my/settings` |
| Desk | `/desk` |
| Overdue | `/desk/overdue` |
| Inventory | `/inventory` |

Readers now land on **My Library** after signing in, unless they were opening a
protected page (the original path and search filters are preserved). Librarians
still land on the desk. My Library shows current loans, loans due within three
days, overdue loans, unexpired ready reservations and unpaid fees. Its summary
is read-only and uses the MySQL clock; refresh to see changes from another user.
Self-service borrowing and returns keep their existing routes and rules.

Sessions expire after **60 minutes of inactivity**. Set a long, random
`SECRET_KEY` in `.env` and use the same key for all processes serving one site.
Without a configured key, local development uses a random process key; restarting
the server then signs users out. Demo credentials belong in this README rather
than the public login form.

The account loan page and renewal action use `borrow_return/renewal.py` as the
single source of renewal rules. Account pages always obtain the reader ID from
the signed-in session rather than request parameters.

### Reader account interactions

- `/my` highlights overdue books, approaching due dates, collection deadlines
  and outstanding fees, linking to the existing account and reservation pages.
- `/my/notices` lists the signed-in reader's notices with pagination. Readers
  can mark one or all notices as read. The navigation badge refreshes on page
  load, after these actions, and when the reader returns to the browser tab.
  It does not poll in the background.
- Following a notice opens an account-owned reservation summary that reloads
  the latest status. Past collection deadlines are displayed as expired without
  changing reservation or copy records. Queue transitions remain owned by the
  reservation module.
- Renewal uses the existing circulation service. JavaScript adds an in-progress
  state and updates the displayed due date after success. If the write result
  cannot be confirmed, the reader is prompted to refresh rather than retry
  blindly. Regular form submission also works without JavaScript.
- Account notice and renewal forms include session-bound CSRF tokens. The same
  token protects login, logout, password changes and review writes. Fee
  history adds status filters and desk payment guidance; it does not change fees.
- Login supports showing/hiding the password and prevents repeated submission
  while signing in. No registration or online payment workflow is introduced.
- `/titles/<id>/reviews` lists ratings and comments for one book. A reader can
  create one review per book, then edit or delete only that review. `/my/reviews`
  lists the signed-in reader's own reviews.
- `/my/settings` shows the signed-in user's username, role, reader category and
  account creation time, and can replace the password. The new password is stored
  as a hash. There is no online payment.

Account regression tests (no database writes):

```powershell
python -m unittest tests.test_account tests.test_account_entry tests.test_account_interactions tests.test_routes tests.test_reviews tests.test_account_settings -v
python -m unittest discover -s tests -v

Real MySQL contention tests for accounts are off unless both of these are set,
and the URL must name a different database from the demo `knowbook` database:

```powershell
$env:RUN_ACCOUNT_DB_TESTS = "1"
$env:ACCOUNT_TEST_DATABASE_URL = "mysql+pymysql://USER:PASSWORD@127.0.0.1:3306/knowbook_account_test"
python -m unittest tests.test_account_concurrency -v
```
```

## Connect a feature branch to main

`main` is only the website shell: routes, navigation and placeholders. Git branches cannot call each other at runtime. To see your module inside the shared site, **merge `main` into your branch**. Do not merge your branch into `main` until the module is ready.

```powershell
git checkout YOUR_BRANCH
git pull origin YOUR_BRANCH
git merge main
```

If GitHub `main` is newer than your local `main`, update `main` first:

```powershell
git checkout main
git pull origin main
git checkout YOUR_BRANCH
git merge main
```

Then run the same app as everyone else. Do not start a second Flask app.

```powershell


```

Open http://127.0.0.1:5000/ . The home page shows **connected** next to a module when its package is present on this branch. Other modules stay as placeholders.

| Branch | Package the shell imports | Used by |
|--------|---------------------------|---------|
| `catalogue` | `catalogue/queries.py` | `/catalogue`, `/title/<id>` |
| `Borrow_Return` | `borrow_return/service.py` | `/desk` |
| `feature/reservation-inventory` | `reservation_management/` | `/my/reservations` |

### Catalogue

Keep `catalogue/queries.py` (and `common/db.py`). The shell calls `get_all_titles`, `get_title`, `get_copies_for_title` and `count_titles`. Do not run `flask --app catalogue.app`.

### Borrowing and return

Remove any standalone `borrow_return.app` Flask server. On `Borrow_Return` add:

```python
# borrow_return/__init__.py  (can be empty)
# borrow_return/service.py

def desk_context():
    """Return a dict for the desk page, e.g. copy, readers, loans."""

def borrow(reader_id, barcode):
    """Issue the copy or raise an exception."""

def return_copy(barcode):
    """Return the copy or raise an exception."""
```

`POST /desk/borrow` and `POST /desk/return` call these functions.

### Reservations

Reservation rules live in `app/services/reservation_queue.py`,
`app/services/reservation_allocation.py`,
`app/services/reservation_collection.py` and
`app/services/reservation_expiration.py`.

Run the daily reservation check to expire uncollected holds, pass the copy to the next reader and create 24-hour reminders:

```powershell
python scripts/expire_reservations.py
```

Schedule it once a day at 23:00 with cron, a systemd timer or Windows Task
Scheduler. The run expires every ready reservation whose deadline date is
today or earlier, including a deadline later the same evening (for example
23:30). The script works from the repository root and does not need Flask
running.

After a database change on `main` (for example `title.cover_url`), merge `main` into your branch and reload the sample data:

```powershell
python scripts/init_db.py
```

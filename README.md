# EventHub

![Tests](https://github.com/DemonJay11/EventHub/actions/workflows/tests.yml/badge.svg)

A backend API for a simplified event ticketing platform, built with Django and Django REST Framework. Users can browse events, reserve seats and cancel reservations.

## How to run

Requires Python 3.12 or newer.

```bash
python -m venv venv
venv\Scripts\activate          # macOS/Linux: source venv/bin/activate
pip install -r requirements.txt
copy .env.example .env         # macOS/Linux: cp .env.example .env
python manage.py migrate
python manage.py createsuperuser   # creates a staff account
python manage.py runserver
```

The API is at `http://127.0.0.1:8000/api/`. Every request is logged in the terminal, for example `POST /api/reservations/ - 201 - 0.02s`.

### Settings

These are read from environment variables, or from the `.env` file, which Git ignores:

| Name | What it does |
|---|---|
| `DEBUG` | `1` shows detailed errors. Off by default |
| `SECRET_KEY` | Signs sessions and other data. Required when `DEBUG` is off; the app won't start without it |
| `ALLOWED_HOSTS` | Domains the site is served from, separated by commas. Required when `DEBUG` is off |

The copied `.env` is enough to run the project locally. Never deploy with `DEBUG` on.

Run the tests with:

```bash
python manage.py test
```

GitHub Actions also runs them on every push and pull request.

### API documentation

With the server running, open `http://127.0.0.1:8000/api/docs/` to browse and try every endpoint (the page needs an internet connection). To use the endpoints that need a login, click **Authorize** and enter `Token <your token>`. The raw OpenAPI schema is at `/api/schema/`.

## Accounts and permissions

| | Not logged in | Logged in | Staff |
|---|---|---|---|
| Browse events | Yes | Yes | Yes |
| Create, edit and delete events | No (401) | No (403) | Yes |
| Make reservations | No (401) | Yes | Yes |
| View, edit, cancel and delete reservations | No (401) | Own only | Own only |

Asking for someone else's reservation returns 404, so the API doesn't reveal that it exists. This applies to staff too; they can see every reservation in the admin site.

There is no sign-up endpoint. The account from `createsuperuser` is staff; add ordinary users at `http://127.0.0.1:8000/admin/`.

To log in, send a username and password to `POST /api/token/`:

```json
{ "username": "priya", "password": "your-password" }
```

Each IP address gets 5 login attempts a minute, shared between the API and the admin site. After that, logins return 429 until the minute has passed.

Then send the token from the response as a header with every other request:

```
Authorization: Token <your token>
```

A token works for 24 hours, set by `TOKEN_LIFETIME` in `settings.py`. After that, requests that send it return 401 until you log in again. Each login issues a new token and cancels the previous one, so an account has one working token at a time.

## Endpoints

### Login

| Method | URL | What it does |
|---|---|---|
| POST | `/api/token/` | Exchange a username and password for a token. Returns 429 after 5 attempts in a minute |

### Events

| Method | URL | What it does |
|---|---|---|
| GET | `/api/events/` | List events, ordered by date (20 per page) |
| GET | `/api/events/?status=upcoming` | Filter by status (`upcoming`, `ongoing`, `completed`, `cancelled`) |
| GET | `/api/events/?venue=bangalore` | Filter by venue (partial match, case-insensitive) |
| POST | `/api/events/` | Create an event (staff only) |
| GET | `/api/events/{id}/` | Get one event, including `reservations_count` (confirmed only) |
| PUT / PATCH | `/api/events/{id}/` | Update an event (staff only) |
| DELETE | `/api/events/{id}/` | Delete an event and its reservations (staff only) |

### Reservations

| Method | URL | What it does |
|---|---|---|
| GET | `/api/reservations/` | List your reservations, newest first (20 per page) |
| GET | `/api/reservations/?event_id=1` | List your reservations for one event |
| POST | `/api/reservations/` | Reserve seats; deducts them from the event. Returns 400 if too few seats are left, or the event is completed, cancelled or in the past |
| GET | `/api/reservations/{id}/` | Get one reservation |
| PUT / PATCH | `/api/reservations/{id}/` | Update the attendee's name or email |
| POST | `/api/reservations/{id}/cancel/` | Cancel a reservation and return its seats. No body needed. Returns 400 if already cancelled or the event is over |
| DELETE | `/api/reservations/{id}/` | Delete a reservation; returns its seats if it was still confirmed. A confirmed reservation can't be deleted once the event is over |

### Pagination

Both list endpoints return 20 records per page. Use `?page=2` for the next page; it can be combined with the filters, for example `/api/events/?status=upcoming&page=2`. The records are in `results`:

```json
{
  "count": 21,
  "next": "http://127.0.0.1:8000/api/events/?page=2",
  "previous": null,
  "results": []
}
```

`results` is shortened here. A page that doesn't exist returns 404.

### Example

`POST /api/reservations/`

```json
{
  "event": 1,
  "attendee_name": "Priya Sharma",
  "attendee_email": "priya@example.com",
  "seats_reserved": 2
}
```

If only one seat is left, the response is `400 Bad Request`:

```json
{ "non_field_errors": ["Only 1 seat(s) available."] }
```

## Design decision: a booking's event and seat count cannot be edited

`ModelViewSet` allows PUT and PATCH on reservations by default. Seats are deducted only when a reservation is created, so changing `seats_reserved` or `event` afterwards would leave `available_seats` wrong. For example, editing a booking from 2 seats to 5 would take no extra seats from the event.

The API therefore rejects those changes with a 400 and asks the user to cancel and book again. The alternative was to work out the difference on each update, but that repeats the availability checks in a second place. With this rule, seats are taken only when booking and returned only when cancelling or deleting.

## Simultaneous bookings

Two people can try to book the last seat at the same moment. Booking, editing, cancelling and deleting a reservation each run inside `transaction.atomic()`, lock the event row with `select_for_update()`, and check the current seat count or status again before changing anything. Editing an event takes the same lock, so it cannot undo a booking's seat deduction. Only one of the two bookings succeeds; the other gets a 400.

SQLite has no row locks, so `settings.py` sets `transaction_mode` to `IMMEDIATE`, which makes write transactions wait for each other.

## Booking rules

- Events can be booked up to and including their date, while their status is `upcoming` or `ongoing`.
- An event is over once its date has passed or its status is `completed`. After that, its confirmed reservations can't be cancelled or deleted through the API. Staff can still correct them in the admin site.
- Reservations for a cancelled event can still be cancelled.
- Dates are compared in the project's time zone, `TIME_ZONE` in `settings.py`, which is UTC.

## Available seats

`available_seats` is read-only in the API. A new event starts with every seat available, and after that the number is always `total_seats` minus the seats in confirmed reservations. If a request sends `available_seats`, the value is ignored.

Changing `total_seats` updates `available_seats` to match. A total lower than the seats already booked is rejected with a 400.

The admin site follows the same rules. Reservations can't be added there, and only the attendee's details and account can be edited. To free the seats, delete a reservation or use the "Cancel selected reservations" action.

## Postman

Import `EventHub.postman_collection.json`, set the collection's `username` and `password` variables to a staff account, and run the requests in order. Request 0 logs in and saves the token for the others. The event has 3 seats, so request 5 succeeds (201), request 6 overbooks (400) and request 8 cancels.

### Screenshots

The event in these screenshots has 3 seats. The account and token were made for the screenshots in a temporary database and no longer exist.

**Login (200 OK)**

![Login](screenshots/login-200.jpg)

**Successful reservation (201 Created)**

![Successful reservation](screenshots/reservation-success-201.jpg)

**Overbooking failure (400 Bad Request)**

![Overbooking failure](screenshots/overbooking-failure-400.jpg)

**Successful cancellation (200 OK)**

![Successful cancellation](screenshots/cancellation-success-200.jpg)

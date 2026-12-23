# EventHub

A backend API for a simplified event ticketing platform, built with Django and Django REST Framework. Users can browse events, reserve seats and cancel reservations.

## How to run

Requires Python 3.12 or newer.

```bash
python -m venv venv
venv\Scripts\activate          # macOS/Linux: source venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py runserver
```

The API is at `http://127.0.0.1:8000/api/`. Every request is logged in the terminal, for example `POST /api/reservations/ - 201 - 0.02s`.

Run the tests with:

```bash
python manage.py test
```

## Endpoints

### Events

| Method | URL | What it does |
|---|---|---|
| GET | `/api/events/` | List events, ordered by date (20 per page) |
| GET | `/api/events/?status=upcoming` | Filter by status (`upcoming`, `ongoing`, `completed`, `cancelled`) |
| GET | `/api/events/?venue=bangalore` | Filter by venue (partial match, case-insensitive) |
| POST | `/api/events/` | Create an event |
| GET | `/api/events/{id}/` | Get one event, including `reservations_count` (confirmed only) |
| PUT / PATCH | `/api/events/{id}/` | Update an event |
| DELETE | `/api/events/{id}/` | Delete an event and its reservations |

### Reservations

| Method | URL | What it does |
|---|---|---|
| GET | `/api/reservations/` | List reservations, newest first (20 per page) |
| GET | `/api/reservations/?event_id=1` | List reservations for one event |
| POST | `/api/reservations/` | Reserve seats; deducts them from the event. Returns 400 if too few seats are left or the event is completed or cancelled |
| GET | `/api/reservations/{id}/` | Get one reservation |
| PUT / PATCH | `/api/reservations/{id}/` | Update the attendee's name or email |
| POST | `/api/reservations/{id}/cancel/` | Cancel a reservation and return its seats. No body needed. Returns 400 if already cancelled |
| DELETE | `/api/reservations/{id}/` | Delete a reservation; returns its seats if it was still confirmed |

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

Two people can try to book the last seat at the same moment. Booking, cancelling and deleting a reservation each run inside `transaction.atomic()`, lock the event row with `select_for_update()`, and check the current seat count or status again before changing anything. Editing an event takes the same lock, so it cannot undo a booking's seat deduction. Only one of the two bookings succeeds; the other gets a 400.

SQLite has no row locks, so `settings.py` sets `transaction_mode` to `IMMEDIATE`, which makes write transactions wait for each other.

**Note:** `available_seats` can be set directly when editing an event, and PUT requires it. The API saves the value it is given, so use PATCH without `available_seats` to change other details.

## Postman

Import `EventHub.postman_collection.json` and run the requests in order. The event has 3 seats, so request 5 succeeds (201), request 6 overbooks (400) and request 8 cancels.

### Screenshots

The event in these screenshots has 3 seats.

**Successful reservation (201 Created)**

![Successful reservation](screenshots/reservation-success-201.jpg)

**Overbooking failure (400 Bad Request)**

![Overbooking failure](screenshots/overbooking-failure-400.jpg)

**Successful cancellation (200 OK)**

![Successful cancellation](screenshots/cancellation-success-200.jpg)

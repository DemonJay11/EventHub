from datetime import date
from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase, APITransactionTestCase

from .models import Event, Reservation
from .serializers import ReservationSerializer
from .views import ReservationViewSet


def make_event(**overrides):
    fields = {
        'title': 'PyCon India',
        'venue': 'NIMHANS Convention Centre, Bangalore',
        'date': date(2027, 9, 20),
        'total_seats': 10,
        'available_seats': 10,
        'status': 'upcoming',
    }
    fields.update(overrides)
    return Event.objects.create(**fields)


class EventApiTests(APITestCase):
    def payload(self, **overrides):
        data = {
            'title': 'PyCon India',
            'venue': 'Bangalore',
            'date': '2027-09-20',
            'total_seats': 500,
            'available_seats': 500,
            'status': 'upcoming',
        }
        data.update(overrides)
        return data

    def test_create_event(self):
        response = self.client.post('/api/events/', self.payload(), format='json')

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['reservations_count'], 0)
        self.assertEqual(Event.objects.get().available_seats, 500)

    def test_create_rejects_more_available_than_total_seats(self):
        response = self.client.post(
            '/api/events/', self.payload(available_seats=501), format='json')

        self.assertEqual(response.status_code, 400)
        self.assertEqual(Event.objects.count(), 0)

    def test_list_returns_all_events_ordered_by_date(self):
        make_event(title='Later', date=date(2027, 12, 1))
        make_event(title='Sooner', date=date(2027, 1, 1))

        response = self.client.get('/api/events/')

        self.assertEqual([e['title'] for e in response.data['results']], ['Sooner', 'Later'])

    def test_filter_by_status(self):
        make_event(title='Open')
        make_event(title='Done', status='completed')

        response = self.client.get('/api/events/', {'status': 'completed'})

        self.assertEqual([e['title'] for e in response.data['results']], ['Done'])

    def test_filter_by_partial_venue_ignoring_case(self):
        make_event(title='South', venue='Town Hall, Bangalore')
        make_event(title='West', venue='Town Hall, Mumbai')

        response = self.client.get('/api/events/', {'venue': 'mumbai'})

        self.assertEqual([e['title'] for e in response.data['results']], ['West'])

    def test_reservations_count_ignores_cancelled_reservations(self):
        event = make_event()
        for status in ('confirmed', 'confirmed', 'cancelled'):
            Reservation.objects.create(
                event=event, attendee_name='A', attendee_email='a@example.com',
                seats_reserved=1, status=status)

        response = self.client.get(f'/api/events/{event.id}/')

        self.assertEqual(response.data['reservations_count'], 2)

    def test_patch_available_seats_within_existing_total(self):
        event = make_event()

        response = self.client.patch(
            f'/api/events/{event.id}/', {'available_seats': 5}, format='json')

        self.assertEqual(response.status_code, 200)

    def test_patch_total_seats_below_existing_available_is_rejected(self):
        event = make_event()

        response = self.client.patch(
            f'/api/events/{event.id}/', {'total_seats': 5}, format='json')

        self.assertEqual(response.status_code, 400)


class ReservationApiTests(APITestCase):
    def reserve(self, event, seats=2):
        return self.client.post('/api/reservations/', {
            'event': event.id,
            'attendee_name': 'Priya Sharma',
            'attendee_email': 'priya@example.com',
            'seats_reserved': seats,
        }, format='json')

    def assertAvailable(self, event, seats):
        event.refresh_from_db()
        self.assertEqual(event.available_seats, seats)

    def test_reserving_deducts_seats(self):
        event = make_event()

        response = self.reserve(event, seats=2)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['status'], 'confirmed')
        self.assertAvailable(event, 8)

    def test_last_seats_can_be_reserved(self):
        event = make_event(available_seats=2)

        self.assertEqual(self.reserve(event, seats=2).status_code, 201)
        self.assertAvailable(event, 0)

    def test_overbooking_is_rejected_and_changes_nothing(self):
        event = make_event(available_seats=1)

        response = self.reserve(event, seats=2)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(), {'non_field_errors': ['Only 1 seat(s) available.']})
        self.assertEqual(Reservation.objects.count(), 0)
        self.assertAvailable(event, 1)

    def test_zero_seats_is_rejected(self):
        response = self.reserve(make_event(), seats=0)

        self.assertEqual(response.status_code, 400)
        self.assertIn('seats_reserved', response.data)

    def test_only_upcoming_and_ongoing_events_accept_reservations(self):
        for status, expected in [('upcoming', 201), ('ongoing', 201),
                                 ('completed', 400), ('cancelled', 400)]:
            with self.subTest(status=status):
                event = make_event(status=status)
                self.assertEqual(self.reserve(event).status_code, expected)

    def test_cancel_restores_seats(self):
        event = make_event()
        reservation_id = self.reserve(event, seats=3).data['id']

        response = self.client.post(f'/api/reservations/{reservation_id}/cancel/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['status'], 'cancelled')
        self.assertEqual(Reservation.objects.get().status, 'cancelled')
        self.assertAvailable(event, 10)

    def test_cancelling_twice_restores_seats_only_once(self):
        event = make_event()
        url = f"/api/reservations/{self.reserve(event, seats=3).data['id']}/cancel/"
        self.client.post(url)

        response = self.client.post(url)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'error': 'Already cancelled.'})
        self.assertAvailable(event, 10)

    def test_filter_by_event_id(self):
        first, second = make_event(), make_event()
        self.reserve(first)
        wanted = self.reserve(second).data['id']

        response = self.client.get('/api/reservations/', {'event_id': second.id})

        self.assertEqual([r['id'] for r in response.data['results']], [wanted])

    def test_non_numeric_event_id_is_rejected(self):
        response = self.client.get('/api/reservations/', {'event_id': 'abc'})

        self.assertEqual(response.status_code, 400)

    def test_patch_attendee_name_works_even_when_sold_out(self):
        event = make_event(available_seats=2)
        reservation_id = self.reserve(event, seats=2).data['id']

        response = self.client.patch(
            f'/api/reservations/{reservation_id}/',
            {'attendee_name': 'Asha'}, format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['attendee_name'], 'Asha')
        self.assertAvailable(event, 0)

    def test_event_and_seats_cannot_change_after_booking(self):
        event, other = make_event(), make_event()
        reservation_id = self.reserve(event, seats=2).data['id']

        for change in ({'seats_reserved': 5}, {'event': other.id}):
            with self.subTest(change=change):
                response = self.client.patch(
                    f'/api/reservations/{reservation_id}/', change, format='json')
                self.assertEqual(response.status_code, 400)
        self.assertAvailable(event, 8)

    def test_deleting_confirmed_reservation_restores_seats(self):
        event = make_event()
        reservation_id = self.reserve(event, seats=2).data['id']

        response = self.client.delete(f'/api/reservations/{reservation_id}/')

        self.assertEqual(response.status_code, 204)
        self.assertAvailable(event, 10)

    def test_deleting_cancelled_reservation_does_not_restore_twice(self):
        event = make_event()
        reservation_id = self.reserve(event, seats=2).data['id']
        self.client.post(f'/api/reservations/{reservation_id}/cancel/')

        self.client.delete(f'/api/reservations/{reservation_id}/')

        self.assertAvailable(event, 10)


class PaginationTests(APITestCase):
    def test_events_are_split_into_pages_of_20(self):
        for _ in range(21):
            make_event()

        first = self.client.get('/api/events/').data
        second = self.client.get(first['next']).data

        self.assertEqual((first['count'], len(first['results'])), (21, 20))
        self.assertEqual(len(second['results']), 1)
        self.assertIsNone(second['next'])

    def test_reservations_are_split_into_pages_of_20(self):
        event = make_event()
        for _ in range(21):
            Reservation.objects.create(
                event=event, attendee_name='A', attendee_email='a@example.com',
                seats_reserved=1)

        response = self.client.get('/api/reservations/', {'page': 2})

        self.assertEqual(response.data['count'], 21)
        self.assertEqual(len(response.data['results']), 1)

    def test_next_link_keeps_the_filter(self):
        for _ in range(21):
            make_event(status='completed')
        make_event(status='upcoming')

        first = self.client.get('/api/events/', {'status': 'completed'}).data
        second = self.client.get(first['next']).data

        self.assertEqual(first['count'], 21)
        self.assertEqual([e['status'] for e in second['results']], ['completed'])

    def test_events_on_the_same_date_are_ordered_by_id(self):
        # Without a tie-breaker, an event could show up on two pages or on none.
        first, second = make_event(), make_event()
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get('/api/events/')

        self.assertEqual([e['id'] for e in response.data['results']], [first.id, second.id])
        self.assertTrue(any(
            'ORDER BY "events_event"."date" ASC, "events_event"."id" ASC' in q['sql']
            for q in queries))


class SimultaneousRequestTests(APITestCase):
    """Replay what a request sees when another one finishes midway through it."""

    def setUp(self):
        self.event = make_event(total_seats=2, available_seats=2)

    def reservation(self):
        serializer = ReservationSerializer(data={
            'event': self.event.id,
            'attendee_name': 'Priya Sharma',
            'attendee_email': 'priya@example.com',
            'seats_reserved': 2,
        })
        serializer.is_valid(raise_exception=True)
        return serializer

    def assertAvailable(self, seats):
        self.event.refresh_from_db()
        self.assertEqual(self.event.available_seats, seats)

    def test_seats_taken_after_validation_are_not_sold_again(self):
        first, second = self.reservation(), self.reservation()
        first.save()

        with self.assertRaises(ValidationError) as error:
            second.save()

        self.assertEqual(
            error.exception.detail, {'non_field_errors': ['Only 0 seat(s) available.']})
        self.assertEqual(Reservation.objects.count(), 1)
        self.assertAvailable(0)

    def test_event_cancelled_after_validation_cannot_be_booked(self):
        serializer = self.reservation()
        Event.objects.update(status='cancelled')

        with self.assertRaises(ValidationError):
            serializer.save()

    def test_overlapping_cancels_restore_seats_once(self):
        self.reservation().save()
        stale = Reservation.objects.get()
        url = f'/api/reservations/{stale.id}/cancel/'
        self.client.post(url)

        with mock.patch.object(ReservationViewSet, 'get_object', return_value=stale):
            response = self.client.post(url)

        self.assertEqual(response.status_code, 400)
        self.assertAvailable(2)

    def test_delete_overlapping_cancel_restores_seats_once(self):
        self.reservation().save()
        stale = Reservation.objects.get()
        self.client.post(f'/api/reservations/{stale.id}/cancel/')

        with mock.patch.object(ReservationViewSet, 'get_object', return_value=stale):
            self.client.delete(f'/api/reservations/{stale.id}/')

        self.assertEqual(Reservation.objects.count(), 0)
        self.assertAvailable(2)


class EventEditLockTests(APITransactionTestCase):
    def test_edit_starts_its_transaction_before_reading_the_event(self):
        # Reading first would let a booking land before the save, which writes
        # every field and so would put the old seat count back.
        event = make_event()
        requests = [
            ('patch', {'title': 'New title'}),
            ('put', {'title': 'New title', 'venue': 'Bangalore', 'date': '2027-09-20',
                     'total_seats': 10, 'available_seats': 10}),
        ]
        for method, data in requests:
            with self.subTest(method=method):
                with CaptureQueriesContext(connection) as queries:
                    response = getattr(self.client, method)(
                        f'/api/events/{event.id}/', data, format='json')

                self.assertEqual(response.status_code, 200)
                self.assertEqual(queries[0]['sql'], 'BEGIN IMMEDIATE')


class RequestLoggingMiddlewareTests(APITestCase):
    def test_logs_method_path_status_and_duration(self):
        with self.assertLogs('events.middleware', level='INFO') as logs:
            self.client.get('/api/events/')

        self.assertRegex(
            logs.records[0].getMessage(),
            r'^GET /api/events/ - 200 - \d+\.\d{2}s$')

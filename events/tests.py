import os
import runpy
from io import StringIO
from datetime import date, timedelta
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.db import connection
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase, APITransactionTestCase

from .models import Event, Reservation
from .serializers import ReservationSerializer
from .views import ReservationViewSet


def make_event(**overrides):
    fields = {
        'title': 'PyCon India',
        'venue': 'NIMHANS Convention Centre, Bangalore',
        'date': timezone.localdate() + timedelta(days=30),
        'total_seats': 10,
        'available_seats': 10,
        'status': 'upcoming',
    }
    fields.update(overrides)
    return Event.objects.create(**fields)


# Django's normal password hashing is slow on purpose; tests don't need that.
fast_passwords = override_settings(
    PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])


def make_user(username='priya', **fields):
    return User.objects.create_user(username, **fields)


class EventApiTests(APITestCase):
    def setUp(self):
        self.client.force_authenticate(make_user('staff', is_staff=True))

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

    def test_new_event_starts_with_every_seat_available(self):
        sent = self.payload(available_seats=900)
        not_sent = self.payload()
        del not_sent['available_seats']

        for data in (sent, not_sent):
            with self.subTest(available_seats=data.get('available_seats')):
                response = self.client.post('/api/events/', data, format='json')
                self.assertEqual(response.status_code, 201)
                self.assertEqual(response.data['available_seats'], 500)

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

    def event_with_4_of_10_seats_booked(self):
        event = make_event(available_seats=6)
        # The cancelled reservation's seats are free again, so they don't count.
        for seats, status in ((3, 'confirmed'), (1, 'confirmed'), (5, 'cancelled')):
            Reservation.objects.create(
                event=event, attendee_name='A', attendee_email='a@example.com',
                seats_reserved=seats, status=status)
        return event

    def test_available_seats_cannot_be_set_by_hand(self):
        event = self.event_with_4_of_10_seats_booked()
        url = f'/api/events/{event.id}/'

        for method, data in (('patch', {'available_seats': 10}),
                             ('put', self.payload(total_seats=10, available_seats=10))):
            with self.subTest(method=method):
                response = getattr(self.client, method)(url, data, format='json')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data['available_seats'], 6)

    def test_changing_total_seats_updates_available_seats(self):
        event = self.event_with_4_of_10_seats_booked()

        for total, available in ((12, 8), (4, 0)):
            with self.subTest(total=total):
                response = self.client.patch(
                    f'/api/events/{event.id}/', {'total_seats': total}, format='json')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data['available_seats'], available)

    def test_total_seats_cannot_drop_below_booked_seats(self):
        event = self.event_with_4_of_10_seats_booked()

        response = self.client.patch(
            f'/api/events/{event.id}/', {'total_seats': 3}, format='json')

        self.assertEqual(response.status_code, 400)
        self.assertIn('total_seats', response.data)
        event.refresh_from_db()
        self.assertEqual((event.total_seats, event.available_seats), (10, 6))


class ReservationApiTests(APITestCase):
    def setUp(self):
        self.client.force_authenticate(make_user())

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


class AccessTests(APITestCase):
    def setUp(self):
        cache.clear()  # forget login attempts made by other tests
        self.event = make_event()
        self.owner = make_user('owner')
        self.other = make_user('other')
        self.staff = make_user('staff', is_staff=True)
        self.booking = {
            'event': self.event.id,
            'attendee_name': 'Priya Sharma',
            'attendee_email': 'priya@example.com',
            'seats_reserved': 2,
        }

    def book_as(self, user):
        self.client.force_authenticate(user)
        response = self.client.post('/api/reservations/', self.booking, format='json')
        self.assertEqual(response.status_code, 201)
        return f"/api/reservations/{response.data['id']}/"

    @fast_passwords
    def test_token_from_login_can_be_used_to_book(self):
        self.owner.set_password('test-pass-123')
        self.owner.save()
        login = self.client.post(
            '/api/token/', {'username': 'owner', 'password': 'test-pass-123'}, format='json')
        self.assertEqual(login.status_code, 200)

        response = self.client.post(
            '/api/reservations/', self.booking, format='json',
            headers={'Authorization': f"Token {login.data['token']}"})

        self.assertEqual(response.status_code, 201)
        self.assertEqual(Reservation.objects.get().user, self.owner)

    @fast_passwords
    def test_wrong_password_gets_no_token(self):
        self.owner.set_password('test-pass-123')
        self.owner.save()
        response = self.client.post(
            '/api/token/', {'username': 'owner', 'password': 'wrong'}, format='json')

        self.assertEqual(response.status_code, 400)

    def test_anyone_can_browse_events(self):
        for url in ('/api/events/', f'/api/events/{self.event.id}/'):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_only_staff_can_change_events(self):
        url = f'/api/events/{self.event.id}/'
        new_event = {'title': 'New', 'venue': 'Pune', 'date': '2027-01-01',
                     'total_seats': 5, 'available_seats': 5}
        # DELETE comes last because staff really do delete the event.
        requests = [('post', '/api/events/', new_event, 201), ('put', url, new_event, 200),
                    ('patch', url, {'title': 'New'}, 200), ('delete', url, None, 204)]
        for method, path, data, staff_status in requests:
            for user, expected in [(None, 401), (self.other, 403), (self.staff, staff_status)]:
                with self.subTest(method=method, user=str(user)):
                    self.client.force_authenticate(user)
                    response = getattr(self.client, method)(path, data, format='json')
                    self.assertEqual(response.status_code, expected)

    def test_reservations_require_login(self):
        url = self.book_as(self.owner)
        self.client.force_authenticate(None)

        for method, path in [('get', '/api/reservations/'), ('post', '/api/reservations/'),
                             ('get', url), ('patch', url), ('delete', url),
                             ('post', url + 'cancel/')]:
            with self.subTest(method=method, path=path):
                self.assertEqual(getattr(self.client, method)(path).status_code, 401)

    def test_list_shows_only_own_reservations(self):
        self.book_as(self.owner)
        self.book_as(self.other)
        self.client.force_authenticate(self.owner)

        for params in ({}, {'event_id': self.event.id}):
            with self.subTest(params=params):
                results = self.client.get('/api/reservations/', params).data['results']
                owners = [Reservation.objects.get(id=r['id']).user for r in results]
                self.assertEqual(owners, [self.owner])

    def test_someone_elses_reservation_is_out_of_reach(self):
        url = self.book_as(self.owner)

        for user in (self.other, self.staff):
            self.client.force_authenticate(user)
            for method, path in [('get', url), ('patch', url), ('delete', url),
                                 ('post', url + 'cancel/')]:
                with self.subTest(user=user.username, method=method, path=path):
                    self.assertEqual(getattr(self.client, method)(path).status_code, 404)

        self.event.refresh_from_db()
        self.assertEqual(self.event.available_seats, 8)
        self.assertEqual(Reservation.objects.get().status, 'confirmed')

    def test_booking_cannot_be_made_in_another_users_name(self):
        self.booking['user'] = self.other.id
        self.book_as(self.owner)

        self.assertEqual(Reservation.objects.get().user, self.owner)

    def test_removing_an_account_keeps_its_bookings(self):
        self.book_as(self.owner)

        self.owner.delete()

        self.assertIsNone(Reservation.objects.get().user)


class RealWorldRuleTests(APITestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.user = make_user()
        self.client.force_authenticate(self.user)

    def reserve(self, event):
        return self.client.post('/api/reservations/', {
            'event': event.id, 'attendee_name': 'Priya', 'attendee_email': 'priya@example.com',
            'seats_reserved': 1}, format='json')

    def booking_on(self, event):
        return Reservation.objects.create(
            event=event, attendee_name='A', attendee_email='a@example.com',
            seats_reserved=2, user=self.user)

    def test_past_events_cannot_be_booked(self):
        event = make_event(date=self.today - timedelta(days=1))

        response = self.reserve(event)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {
            'non_field_errors': ['Cannot reserve seats for an event that has already taken place.']})
        event.refresh_from_db()
        self.assertEqual(event.available_seats, 10)

    def test_events_can_be_booked_on_the_day(self):
        self.assertEqual(self.reserve(make_event(date=self.today)).status_code, 201)

    def test_bookings_cannot_be_cancelled_or_deleted_once_the_event_is_over(self):
        for over in ({'date': self.today - timedelta(days=1)}, {'status': 'completed'}):
            event = make_event(available_seats=8, **over)
            url = f'/api/reservations/{self.booking_on(event).id}/'
            for method, path in (('post', url + 'cancel/'), ('delete', url)):
                with self.subTest(over=over, method=method):
                    response = getattr(self.client, method)(path)
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json(), {'error': 'This event is already over.'})
            event.refresh_from_db()
            self.assertEqual(event.available_seats, 8)
            self.assertEqual(event.reservations.get().status, 'confirmed')

    def test_bookings_for_a_cancelled_event_can_still_be_cancelled(self):
        booking = self.booking_on(make_event(available_seats=8, status='cancelled'))

        response = self.client.post(f'/api/reservations/{booking.id}/cancel/')

        self.assertEqual(response.status_code, 200)

    def test_unknown_status_filter_is_rejected(self):
        response = self.client.get('/api/events/', {'status': 'upcomming'})

        self.assertEqual(response.status_code, 400)
        self.assertIn('status', response.data)


class EventListQueryTests(APITestCase):
    def test_number_of_queries_does_not_grow_with_the_number_of_events(self):
        for bookings in range(3):
            event = make_event(title=str(bookings))
            for status in ['confirmed'] * bookings + ['cancelled']:
                Reservation.objects.create(
                    event=event, attendee_name='A', attendee_email='a@example.com',
                    seats_reserved=1, status=status)

        # One to count the events for pagination, one to fetch the page.
        with self.assertNumQueries(2):
            response = self.client.get('/api/events/')

        self.assertEqual(
            [(e['title'], e['reservations_count']) for e in response.data['results']],
            [('0', 0), ('1', 1), ('2', 2)])


class ApiDocsTests(APITestCase):
    def schema(self):
        return self.client.get('/api/schema/', {'format': 'json'}).json()

    def test_docs_page_opens_without_logging_in(self):
        self.assertContains(self.client.get('/api/docs/'), 'EventHub')

    def test_schema_is_valid_and_has_no_gaps(self):
        call_command('spectacular', '--validate', '--fail-on-warn', stdout=StringIO())

    def test_schema_describes_filters_login_and_cancel(self):
        paths = self.schema()['paths']
        def query_names(path):
            return {p['name'] for p in paths[path]['get']['parameters'] if p['in'] == 'query'}

        self.assertEqual(query_names('/api/events/'), {'status', 'venue', 'page'})
        self.assertEqual(query_names('/api/reservations/'), {'event_id', 'page'})
        self.assertNotIn('requestBody', paths['/api/reservations/{id}/cancel/']['post'])
        self.assertIn('429', paths['/api/token/']['post']['responses'])


@fast_passwords
class LoginLimitTests(APITestCase):
    def setUp(self):
        cache.clear()
        user = make_user('admin', is_staff=True, is_superuser=True)
        user.set_password('test-pass-123')
        user.save()

    def api_login(self, password='wrong', **extra):
        return self.client.post(
            '/api/token/', {'username': 'admin', 'password': password}, format='json', **extra)

    def admin_login(self, password='wrong'):
        return self.client.post(
            '/admin/login/', {'username': 'admin', 'password': password}, format='multipart')

    def test_sixth_api_login_in_a_minute_is_refused_even_with_the_right_password(self):
        self.assertEqual([self.api_login().status_code for _ in range(5)], [400] * 5)

        response = self.api_login('test-pass-123')

        self.assertEqual(response.status_code, 429)
        self.assertNotIn('token', response.data)
        self.assertIn('Retry-After', response.headers)

    def test_admin_login_shares_the_limit(self):
        for _ in range(3):
            self.api_login()
        self.assertEqual([self.admin_login().status_code for _ in range(2)], [200] * 2)

        response = self.admin_login('test-pass-123')

        self.assertEqual(response.status_code, 429)
        self.assertIn('Retry-After', response.headers)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_faking_the_forwarded_address_does_not_avoid_the_limit(self):
        codes = [self.api_login(HTTP_X_FORWARDED_FOR=f'10.0.0.{i}').status_code for i in range(6)]

        self.assertEqual(codes, [400] * 5 + [429])

    def test_other_addresses_are_not_affected(self):
        for _ in range(6):
            self.api_login()

        response = self.api_login('test-pass-123', REMOTE_ADDR='192.0.2.1')

        self.assertEqual(response.status_code, 200)

    def test_opening_the_admin_login_page_is_not_an_attempt(self):
        for _ in range(6):
            self.assertEqual(self.client.get('/admin/login/').status_code, 200)

        self.assertEqual(self.admin_login('test-pass-123').status_code, 302)


@fast_passwords
class TokenExpiryTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = make_user()
        self.user.set_password('test-pass-123')
        self.user.save()

    def login(self, **extra):
        response = self.client.post(
            '/api/token/', {'username': 'priya', 'password': 'test-pass-123'},
            format='json', **extra)
        self.assertEqual(response.status_code, 200)
        return response.data['token']

    def status_with(self, token):
        return self.client.get(
            '/api/reservations/', HTTP_AUTHORIZATION=f'Token {token}').status_code

    def age_token(self, **age):
        Token.objects.update(created=timezone.now() - timedelta(**age))

    def test_token_works_for_24_hours(self):
        token = self.login()

        self.age_token(hours=23, minutes=59)
        self.assertEqual(self.status_with(token), 200)

        self.age_token(hours=24)
        self.assertEqual(self.status_with(token), 401)

    def test_login_gives_a_new_token_and_cancels_the_old_one(self):
        old = self.login()

        new = self.login()

        self.assertEqual((self.status_with(old), self.status_with(new)), (401, 200))

    def test_can_log_in_while_still_sending_an_expired_token(self):
        expired = self.login()
        self.age_token(days=2)

        new = self.login(HTTP_AUTHORIZATION=f'Token {expired}')

        self.assertEqual(self.status_with(new), 200)


class PaginationTests(APITestCase):
    def setUp(self):
        self.user = make_user()
        self.client.force_authenticate(self.user)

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
                seats_reserved=1, user=self.user)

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


class AdminSiteTests(APITestCase):
    def setUp(self):
        self.client.force_login(make_user('admin', is_staff=True, is_superuser=True))
        self.event = make_event(available_seats=6)
        self.three, self.one = [
            Reservation.objects.create(
                event=self.event, attendee_name='A', attendee_email='a@example.com',
                seats_reserved=seats) for seats in (3, 1)]

    def post(self, path, data):
        return self.client.post(f'/admin/events/{path}', data, format='multipart')

    def event_form(self, **changes):
        return {'title': 'PyCon', 'venue': 'Pune', 'date': '2027-01-01',
                'total_seats': 10, 'status': 'upcoming', **changes}

    def assertAvailable(self, seats):
        self.event.refresh_from_db()
        self.assertEqual(self.event.available_seats, seats)

    def test_new_event_starts_with_every_seat_available(self):
        self.post('event/add/', self.event_form(title='New', total_seats=50, available_seats=7))

        self.assertEqual(Event.objects.get(title='New').available_seats, 50)

    def test_available_seats_cannot_be_typed_in(self):
        self.post(f'event/{self.event.id}/change/',
                  self.event_form(title='Renamed', available_seats=10))

        self.assertAvailable(6)
        self.assertEqual(self.event.title, 'Renamed')

    def test_changing_total_seats_updates_available_seats(self):
        self.post(f'event/{self.event.id}/change/', self.event_form(total_seats=12))

        self.assertAvailable(8)

    def test_total_seats_cannot_drop_below_booked_seats(self):
        response = self.post(f'event/{self.event.id}/change/', self.event_form(total_seats=3))

        self.assertContains(response, 'Cannot be less than the 4 seat(s) already booked.')
        self.assertAvailable(6)

    def test_reservations_cannot_be_added(self):
        self.assertEqual(self.client.get('/admin/events/reservation/add/').status_code, 403)

    def test_only_attendee_details_of_a_reservation_can_be_edited(self):
        self.post(f'reservation/{self.three.id}/change/', {
            'attendee_name': 'Asha', 'attendee_email': 'asha@example.com', 'user': '',
            'event': make_event().id, 'seats_reserved': 1, 'status': 'cancelled'})

        self.three.refresh_from_db()
        self.assertEqual(
            (self.three.attendee_name, self.three.event, self.three.seats_reserved,
             self.three.status),
            ('Asha', self.event, 3, 'confirmed'))
        self.assertAvailable(6)

    def test_deleting_one_reservation_restores_its_seats(self):
        self.post(f'reservation/{self.three.id}/delete/', {'post': 'yes'})

        self.assertEqual(Reservation.objects.get(), self.one)
        self.assertAvailable(9)

    def test_deleting_selected_reservations_restores_their_seats(self):
        self.post('reservation/', {
            'action': 'delete_selected', 'post': 'yes',
            '_selected_action': [self.three.id, self.one.id]})

        self.assertEqual(Reservation.objects.count(), 0)
        self.assertAvailable(10)

    def test_cancelling_selected_reservations_restores_their_seats_once(self):
        for _ in range(2):
            self.post('reservation/', {
                'action': 'cancel_selected', '_selected_action': [self.three.id]})

        self.three.refresh_from_db()
        self.assertEqual(self.three.status, 'cancelled')
        self.assertAvailable(9)


class SimultaneousRequestTests(APITestCase):
    """Replay what a request sees when another one finishes midway through it."""

    def setUp(self):
        self.event = make_event(total_seats=2, available_seats=2)
        self.user = make_user()
        self.client.force_authenticate(self.user)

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
        self.reservation().save(user=self.user)
        stale = Reservation.objects.get()
        url = f'/api/reservations/{stale.id}/cancel/'
        self.client.post(url)

        with mock.patch.object(ReservationViewSet, 'get_object', return_value=stale):
            response = self.client.post(url)

        self.assertEqual(response.status_code, 400)
        self.assertAvailable(2)

    def test_edit_overlapping_cancel_stays_cancelled(self):
        self.reservation().save(user=self.user)
        stale = Reservation.objects.get()
        url = f'/api/reservations/{stale.id}/'
        self.client.post(url + 'cancel/')

        with mock.patch.object(ReservationViewSet, 'get_object', return_value=stale):
            response = self.client.patch(url, {'attendee_name': 'Asha'}, format='json')

        self.assertEqual(response.data['status'], 'cancelled')
        reservation = Reservation.objects.get()
        self.assertEqual((reservation.status, reservation.attendee_name), ('cancelled', 'Asha'))
        self.assertAvailable(2)

    def test_delete_overlapping_cancel_restores_seats_once(self):
        self.reservation().save(user=self.user)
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
        self.client.force_authenticate(make_user('staff', is_staff=True))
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


class EnvironmentSettingsTests(SimpleTestCase):
    def load(self, **env):
        # Blank values stop a developer's own .env file from filling them in.
        env = {'SECRET_KEY': '', 'DEBUG': '', 'ALLOWED_HOSTS': '', **env}
        with mock.patch.dict(os.environ, env):
            return runpy.run_path(settings.BASE_DIR / 'eventhub' / 'settings.py')

    def test_values_come_from_the_environment(self):
        loaded = self.load(
            SECRET_KEY='from-env', DEBUG='1', ALLOWED_HOSTS='example.com, www.example.com')

        self.assertEqual(loaded['SECRET_KEY'], 'from-env')
        self.assertIs(loaded['DEBUG'], True)
        self.assertEqual(loaded['ALLOWED_HOSTS'], ['example.com', 'www.example.com'])

    def test_debug_is_off_unless_turned_on(self):
        for value in ('', '0', 'false'):
            with self.subTest(value=value):
                self.assertIs(self.load(SECRET_KEY='x', DEBUG=value)['DEBUG'], False)

    def test_refuses_to_start_without_a_key_when_debug_is_off(self):
        with self.assertRaises(ImproperlyConfigured):
            self.load()

    def test_debug_works_without_a_key(self):
        self.assertTrue(self.load(DEBUG='1')['SECRET_KEY'])


class RequestLoggingMiddlewareTests(APITestCase):
    def test_logs_method_path_status_and_duration(self):
        with self.assertLogs('events.middleware', level='INFO') as logs:
            self.client.get('/api/events/')

        self.assertRegex(
            logs.records[0].getMessage(),
            r'^GET /api/events/ - 200 - \d+\.\d{2}s$')

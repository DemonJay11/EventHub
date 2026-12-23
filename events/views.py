from math import ceil

from django.contrib import admin
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import (
    OpenApiParameter, OpenApiResponse, extend_schema, extend_schema_view)
from rest_framework import viewsets
from rest_framework.authtoken.models import Token
from rest_framework.authtoken.views import ObtainAuthToken
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .models import Event, Reservation
from .permissions import IsStaffOrReadOnly
from .serializers import EventSerializer, LoginResponseSerializer, ReservationSerializer
from .throttles import LoginRateThrottle


class LoginView(ObtainAuthToken):
    # Ignore any token sent along, so an expired one can't block logging in.
    authentication_classes = []
    throttle_classes = [LoginRateThrottle]

    @extend_schema(
        summary='Log in',
        description='Exchange a username and password for a token that works for 24 hours. '
                    'Send it as `Authorization: Token <token>`.',
        responses={
            200: LoginResponseSerializer,
            400: OpenApiResponse(description='Wrong username or password.'),
            429: OpenApiResponse(description='Too many attempts. Wait a minute.'),
        })
    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.validated_data['user']
        # Always issue a new token, so logging in never extends a leaked one.
        # The lock stops two logins at once from both creating a token.
        with transaction.atomic():
            User.objects.select_for_update().get(pk=user.pk)
            Token.objects.filter(user=user).delete()
            token = Token.objects.create(user=user)
        return Response({'token': token.key})


def admin_login(request):
    """The admin login page, sharing the API login's limit on attempts."""
    if request.method == 'POST':
        throttle = LoginRateThrottle()
        if not throttle.allow_request(request, view=None):
            return HttpResponse(
                'Too many login attempts. Please wait a minute and try again.',
                status=429, headers={'Retry-After': ceil(throttle.wait() or 60)})
    return admin.site.login(request)


# Both lists are ordered by id last, so records that tie on date or time keep
# the same place from page to page.

@extend_schema_view(list=extend_schema(parameters=[
    OpenApiParameter('status', enum=[value for value, _ in Event.STATUS_CHOICES]),
    OpenApiParameter('venue', description='Part of the venue name, in any case.'),
]))
class EventViewSet(viewsets.ModelViewSet):
    serializer_class = EventSerializer
    permission_classes = [IsStaffOrReadOnly]

    def get_queryset(self):
        queryset = Event.objects.order_by('date', 'id')
        status_param = self.request.query_params.get('status')
        venue_param = self.request.query_params.get('venue')
        if status_param:
            if status_param not in dict(Event.STATUS_CHOICES):
                raise ValidationError(
                    {'status': f"Must be one of: {', '.join(dict(Event.STATUS_CHOICES))}."})
            queryset = queryset.filter(status=status_param)
        if venue_param:
            queryset = queryset.filter(venue__icontains=venue_param)
        if self.action == 'list':
            queryset = queryset.annotate(confirmed_count=Count(
                'reservations', filter=Q(reservations__status='confirmed')))
        if self.action in ('update', 'partial_update'):
            queryset = queryset.select_for_update()
        return queryset

    # Saving an event writes every field, so hold the lock from read to save or
    # a booking made in between would lose its seat deduction. PATCH also runs this.
    @transaction.atomic
    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)


@extend_schema_view(list=extend_schema(parameters=[
    OpenApiParameter('event_id', int, description='Only reservations for this event.'),
]))
class ReservationViewSet(viewsets.ModelViewSet):
    serializer_class = ReservationSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Reservation.objects.none()  # building the API docs, so there is no user
        # Other people's reservations are left out, so asking for one gives a 404.
        queryset = Reservation.objects.filter(
            user=self.request.user).order_by('-created_at', '-id')
        event_id = self.request.query_params.get('event_id')
        if event_id:
            if not event_id.isdecimal():
                raise ValidationError({'event_id': 'Must be a number.'})
            queryset = queryset.filter(event_id=event_id)
        return queryset

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    def lock(self, reservation):
        """Lock the event, then re-read the reservation in case it just changed."""
        event = get_object_or_404(Event.objects.select_for_update(), pk=reservation.event_id)
        return event, get_object_or_404(Reservation, pk=reservation.pk)

    def restore_seats(self, event, reservation):
        if event.status == 'completed' or event.is_past():
            raise ValidationError({'error': 'This event is already over.'})
        event.available_seats += reservation.seats_reserved
        event.save()

    @extend_schema(
        summary='Cancel a reservation', request=None,
        responses={
            200: ReservationSerializer,
            400: OpenApiResponse(description='Already cancelled, or the event is over.'),
        })
    @action(detail=True, methods=['post'])
    @transaction.atomic
    def cancel(self, request, pk=None):
        event, reservation = self.lock(self.get_object())
        if reservation.status == 'cancelled':
            return Response({'error': 'Already cancelled.'}, status=400)
        self.restore_seats(event, reservation)
        reservation.status = 'cancelled'
        reservation.save()
        return Response(self.get_serializer(reservation).data)

    @transaction.atomic
    def perform_update(self, serializer):
        # Save onto the re-read reservation, or a cancellation made meanwhile
        # would be turned back to confirmed.
        _, serializer.instance = self.lock(serializer.instance)
        serializer.save()

    @transaction.atomic
    def perform_destroy(self, instance):
        event, reservation = self.lock(instance)
        if reservation.status == 'confirmed':
            self.restore_seats(event, reservation)
        reservation.delete()

from django.db import transaction
from django.db.models import Sum
from rest_framework import serializers

from .models import Event, Reservation


class EventSerializer(serializers.ModelSerializer):
    reservations_count = serializers.SerializerMethodField()

    class Meta:
        model = Event
        fields = ['id', 'title', 'venue', 'date', 'total_seats',
                  'available_seats', 'status', 'created_at', 'reservations_count']
        read_only_fields = ['available_seats', 'created_at']

    def get_reservations_count(self, obj):
        return obj.reservations.filter(status='confirmed').count()

    # available_seats always equals total_seats minus the seats in confirmed
    # reservations, so the API works it out instead of accepting it.

    def booked_seats(self):
        confirmed = self.instance.reservations.filter(status='confirmed')
        return confirmed.aggregate(seats=Sum('seats_reserved', default=0))['seats']

    def validate_total_seats(self, value):
        if self.instance and value < self.booked_seats():
            raise serializers.ValidationError(
                f'Cannot be less than the {self.booked_seats()} seat(s) already booked.')
        return value

    def create(self, validated_data):
        return super().create(
            {**validated_data, 'available_seats': validated_data['total_seats']})

    def update(self, instance, validated_data):
        if 'total_seats' in validated_data:
            instance.available_seats = validated_data['total_seats'] - self.booked_seats()
        return super().update(instance, validated_data)


class ReservationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Reservation
        fields = ['id', 'event', 'attendee_name', 'attendee_email',
                  'seats_reserved', 'status', 'created_at']
        read_only_fields = ['status', 'created_at']

    def validate_seats_reserved(self, value):
        if value < 1:
            raise serializers.ValidationError('Must reserve at least 1 seat.')
        return value

    def validate(self, data):
        if self.instance:
            # Seats were already deducted, so changing these would make the
            # event's available_seats wrong.
            for field in ('event', 'seats_reserved'):
                if field in data and data[field] != getattr(self.instance, field):
                    raise serializers.ValidationError(
                        {field: 'Cannot be changed. Cancel and book again instead.'}
                    )
            return data

        self.check_bookable(data['event'], data['seats_reserved'])
        return data

    def check_bookable(self, event, seats):
        if event.status not in ('upcoming', 'ongoing'):
            raise serializers.ValidationError(
                {'non_field_errors': [f'Cannot reserve seats for a {event.status} event.']}
            )
        if seats > event.available_seats:
            raise serializers.ValidationError(
                {'non_field_errors': [f'Only {event.available_seats} seat(s) available.']}
            )

    @transaction.atomic
    def create(self, validated_data):
        # Lock the event and check again: another booking may have taken the
        # seats since validate() ran.
        event = Event.objects.select_for_update().get(pk=validated_data['event'].pk)
        self.check_bookable(event, validated_data['seats_reserved'])
        event.available_seats -= validated_data['seats_reserved']
        event.save()
        return Reservation.objects.create(**{**validated_data, 'event': event})

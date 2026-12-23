from django import forms
from django.contrib import admin
from django.db import transaction

from .models import Event, Reservation


class EventForm(forms.ModelForm):
    def clean_total_seats(self):
        total = self.cleaned_data['total_seats']
        if self.instance.pk:
            # Django runs the whole edit in one transaction, so this lock keeps
            # bookings out until the event is saved.
            booked = Event.objects.select_for_update().get(pk=self.instance.pk).booked_seats()
            if total < booked:
                raise forms.ValidationError(
                    f'Cannot be less than the {booked} seat(s) already booked.')
        return total


@admin.register(Event)
class EventAdmin(admin.ModelAdmin):
    form = EventForm
    list_display = ['title', 'venue', 'date', 'status', 'total_seats', 'available_seats']
    readonly_fields = ['available_seats']

    def save_model(self, request, obj, form, change):
        obj.recount_available_seats()
        super().save_model(request, obj, form, change)


@admin.register(Reservation)
class ReservationAdmin(admin.ModelAdmin):
    """Follows the API's rules: once booked, the event and seats are fixed."""

    list_display = ['attendee_name', 'event', 'seats_reserved', 'status', 'user']
    readonly_fields = ['event', 'seats_reserved', 'status']
    actions = ['cancel_selected']

    def has_add_permission(self, request):
        return False

    def save_model(self, request, obj, form, change):
        # Write only what was edited, so a cancellation made meanwhile is kept.
        obj.save(update_fields=form.changed_data)

    @admin.action(description='Cancel selected reservations', permissions=['change'])
    def cancel_selected(self, request, queryset):
        self.change_and_recount(queryset, lambda chosen: chosen.update(status='cancelled'))
        self.message_user(request, 'The selected reservations are cancelled.')

    def delete_model(self, request, obj):
        self.delete_queryset(request, Reservation.objects.filter(pk=obj.pk))

    def delete_queryset(self, request, queryset):
        self.change_and_recount(queryset, lambda chosen: chosen.delete())

    @transaction.atomic
    def change_and_recount(self, queryset, change):
        """Lock the events, change their reservations, then recount free seats."""
        event_ids = set(queryset.values_list('event_id', flat=True))
        events = list(Event.objects.select_for_update().filter(pk__in=event_ids).order_by('pk'))
        change(queryset)
        for event in events:
            event.recount_available_seats()
            event.save()

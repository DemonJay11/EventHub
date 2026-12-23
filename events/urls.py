from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import EventViewSet, LoginView, ReservationViewSet

router = DefaultRouter()
router.register(r'events', EventViewSet, basename='event')
router.register(r'reservations', ReservationViewSet, basename='reservation')

urlpatterns = [
    path('token/', LoginView.as_view()),
    *router.urls,
]

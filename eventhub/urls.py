from django.contrib import admin
from django.urls import include, path

from events.views import admin_login

urlpatterns = [
    path('admin/login/', admin_login),  # must come before admin.site.urls
    path('admin/', admin.site.urls),
    path('api/', include('events.urls')),
]
